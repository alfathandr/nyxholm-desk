"""AI Daily Research Journal service: day context, LLM journal, hypothesis lifecycle, playbook."""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
import sqlite3
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from app.research.store import ResearchStore
from app.timeutil import WIB, parse_ts, wib_date_str, wib_day_bounds_utc, wib_now

logger = logging.getLogger("nyxholm.trading.research")

ROLE = "daily_research_journal"
DETERMINISTIC_MODEL = "deterministic"

# WIB hour windows [start, end). The four windows partition the whole day.
SESSIONS: dict[str, tuple[int, int]] = {
    "asia": (6, 14),
    "london": (14, 19),
    "overlap": (19, 23),
    "ny": (23, 6),
}

CANDIDATE_MIN_APPEARED = 3
CANDIDATE_MIN_VALID_RATIO = 0.5
RETIRE_WINDOW = 10
RETIRE_MIN_SAMPLES = 5
RETIRE_FAILED_RATIO = 0.6

SYSTEM_PROMPT = """Kamu adalah analis riset harian untuk desk trading XAU/USD. Tugasmu menulis jurnal riset hari ini dari data yang diberikan.

Aturan penulisan:
- Fakta dan angka dulu. Tulis jam WIB, harga, jumlah trade, PnL, rasio.
- Tanpa motivasi, tanpa basa-basi, tanpa kalimat penutup.
- Jangan menebak data yang tidak ada di payload. Tulis "data tidak tersedia" bila perlu.
- Bahasa Indonesia, kalimat pendek, tanpa tanda pisah panjang.

Aturan hipotesis:
- Setiap hipotesis harus bisa diuji ulang: conditions berisi minimal satu syarat terukur dengan angka (level, jam WIB, ambang indikator), trigger berisi pemicu entry yang jelas, invalidation berisi syarat batal yang jelas, expectedTarget berisi target terukur.
- Hipotesis yang samar ("pasar cenderung naik") akan ditolak.
- Jika hipotesis lama muncul lagi, laporkan di observationsOnExisting dengan outcome valid, failed, atau not_seen. Jangan buat duplikat.
- Isi wins dan losses (jumlah trade menang dan kalah yang memakai hipotesis itu hari ini). Hasil campuran (ada menang dan ada kalah) tidak boleh ditulis sebagai satu hipotesis gagal tanpa rasio: tulis rasio menang/kalah di evidence, dan outcome failed hanya bila kalah lebih banyak dari menang.
- candlesBySession berisi ringkasan per instrumen yang diperdagangkan hari ini. Jangan menyimpulkan instrumen lain dari candle satu instrumen.

Keluaran: satu objek JSON saja, tanpa teks lain, dengan skema:
{"sessionMap": {"asia"|"london"|"overlap"|"ny": {"wibHours": "HH:00-HH:00", "liquiditySwept": [str], "tacticsWorked": [str], "tacticsFailed": [str]}},
 "summary": "ringkasan markdown",
 "hypotheses": [{"title": str, "conditions": [str], "trigger": str, "invalidation": str, "expectedTarget": str, "evidence": str, "outcome": "valid"|"failed", "wins": int, "losses": int}],
 "observationsOnExisting": [{"hypothesisId": str, "outcome": "valid"|"failed"|"not_seen"}]}"""  # noqa: E501

LlmInvoke = Callable[..., Any]
ContextProvider = Callable[[str, str], Any]


def _norm_words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.lower()))


def normalize_title(title: str) -> str:
    return " ".join(sorted(_norm_words(title)))


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a and not b:
        return 1.0
    return len(a & b) / len(a | b)


def _cond_words(conditions: list[str]) -> set[str]:
    out: set[str] = set()
    for c in conditions:
        out |= _norm_words(str(c))
    return out


def similar(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Same normalized title, or near-identical conditions with overlapping title words."""
    if normalize_title(a["title"]) == normalize_title(b["title"]):
        return True
    cond = _jaccard(_cond_words(a["conditions"]), _cond_words(b["conditions"]))
    title = _jaccard(_norm_words(a["title"]), _norm_words(b["title"]))
    return cond >= 0.75 and title >= 0.3


def session_for_hour(hour: int) -> str:
    for name, (start, end) in SESSIONS.items():
        if start < end:
            if start <= hour < end:
                return name
        elif hour >= start or hour < end:
            return name
    return "asia"


def _hours_label(name: str) -> str:
    s, e = SESSIONS[name]
    return f"{s:02d}:00-{e:02d}:00 WIB"


def validate_hypothesis(raw: Any) -> tuple[dict[str, Any] | None, str | None]:
    """Return (clean hypothesis, None) or (None, reason). Rejects vague, untestable entries."""
    if not isinstance(raw, dict):
        return None, "bukan objek"
    title = str(raw.get("title") or "").strip()
    trigger = str(raw.get("trigger") or "").strip()
    invalidation = str(raw.get("invalidation") or "").strip()
    target = str(raw.get("expectedTarget") or "").strip()
    conds_raw = raw.get("conditions")
    conds = (
        [str(c).strip() for c in conds_raw if str(c).strip()] if isinstance(conds_raw, list) else []
    )
    if len(title) < 5:
        return None, "judul kosong atau terlalu pendek"
    if not conds:
        return None, "conditions kosong"
    if not any(re.search(r"\d", c) for c in conds):
        return None, "conditions tidak memuat angka terukur"
    if len(trigger) < 8:
        return None, "trigger tidak jelas"
    if len(invalidation) < 8:
        return None, "invalidation tidak jelas"
    outcome = str(raw.get("outcome") or "valid").lower()
    if outcome not in ("valid", "failed"):
        outcome = "valid"
    wins, losses = _count_field(raw.get("wins")), _count_field(raw.get("losses"))
    evidence = str(raw.get("evidence") or "").strip()
    if wins and losses:
        # Mixed result: a hypothesis that won more often than it lost is not a failure, and
        # the win/loss ratio always travels with it.
        if outcome == "failed" and wins >= losses:
            outcome = "valid"
        ratio = f"Hasil campuran: menang {wins} / kalah {losses}"
        evidence = f"{ratio}. {evidence}".strip() if ratio not in evidence else evidence
    return (
        {
            "title": title,
            "conditions": conds,
            "trigger": trigger,
            "invalidation": invalidation,
            "expectedTarget": target,
            "evidence": evidence,
            "outcome": outcome,
            "wins": wins,
            "losses": losses,
        },
        None,
    )


def _count_field(raw: Any) -> int | None:
    """Non-negative trade count from the LLM, or None when absent or unusable."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def _pnl(t: dict[str, Any]) -> float:
    for k in ("netPnl", "net_pnl", "pnl", "profit"):
        if t.get(k) is not None:
            try:
                return float(t[k])
            except (TypeError, ValueError):
                return 0.0
    return 0.0


def _trade_ts(t: dict[str, Any]) -> datetime | None:
    for k in ("closedAt", "closeTime", "closed_at", "exitTime", "openedAt", "openTime"):
        ts = parse_ts(t.get(k))
        if ts:
            return ts
    return None


def session_stats(trades: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    out = {
        name: {"wibHours": _hours_label(name), "trades": 0, "wins": 0, "losses": 0, "netPnl": 0.0}
        for name in SESSIONS
    }
    for t in trades:
        ts = _trade_ts(t)
        if ts is None:
            continue
        b = out[session_for_hour(ts.astimezone(WIB).hour)]
        p = _pnl(t)
        b["trades"] += 1
        b["wins"] += 1 if p > 0 else 0
        b["losses"] += 1 if p < 0 else 0
        b["netPnl"] = round(b["netPnl"] + p, 2)
    return out


def build_day_context(
    account_key: str,
    wib_date: str,
    trades: list[dict[str, Any]],
    desk_events: list[dict[str, Any]],
    candles_by_session: dict[str, Any] | None = None,
    existing_hypotheses: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Pure payload builder for the LLM. Same inputs always give the same payload."""
    stats = session_stats(trades)
    total = len(trades)
    wins = sum(1 for t in trades if _pnl(t) > 0)
    reasons: dict[str, int] = {}
    for t in trades:
        r = str(t.get("exitReason") or "UNKNOWN")
        reasons[r] = reasons.get(r, 0) + 1
    return {
        "accountKey": account_key,
        "wibDate": wib_date,
        "sessionWindows": {n: _hours_label(n) for n in SESSIONS},
        "totals": {
            "trades": total,
            "wins": wins,
            "winrate": round(wins / total, 4) if total else None,
            "netPnl": round(sum(_pnl(t) for t in trades), 2),
            "exitReasons": reasons,
        },
        "sessionStats": stats,
        "trades": trades,
        "deskEvents": desk_events,
        "candlesBySession": candles_by_session or {},
        "existingHypotheses": [
            {
                "id": h["id"],
                "title": h["title"],
                "conditions": h["conditions"],
                "status": h["status"],
            }
            for h in (existing_hypotheses or [])
            if h["status"] != "RETIRED"
        ],
    }


def deterministic_journal(payload: dict[str, Any]) -> dict[str, Any]:
    stats = payload["sessionStats"]
    session_map = {
        name: {
            "wibHours": s["wibHours"],
            "liquiditySwept": [],
            "tacticsWorked": [],
            "tacticsFailed": [],
            "stats": {k: s[k] for k in ("trades", "wins", "losses", "netPnl")},
        }
        for name, s in stats.items()
    }
    tot = payload["totals"]
    lines = [
        f"Jurnal otomatis {payload['wibDate']} (tanpa AI, hanya statistik).",
        f"Trade: {tot['trades']}, menang: {tot['wins']}, PnL bersih: {tot['netPnl']}.",
        "",
        "| Sesi | Jam WIB | Trade | Menang | Kalah | PnL |",
        "|---|---|---|---|---|---|",
    ]
    for name, s in stats.items():
        lines.append(
            f"| {name} | {s['wibHours']} | {s['trades']} | {s['wins']} | {s['losses']} "
            f"| {s['netPnl']} |"
        )
    return {
        "sessionMap": session_map,
        "summary": "\n".join(lines),
        "hypotheses": [],
        "observationsOnExisting": [],
    }


class ResearchJournalService:
    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        llm_invoke: LlmInvoke | None = None,
        context_provider: ContextProvider | None = None,
        now_fn: Callable[[], datetime] | None = None,
        effort: str = "high",
    ) -> None:
        self.store = ResearchStore(conn)
        self.llm_invoke = llm_invoke
        self.context_provider = context_provider
        self.now_fn = now_fn or (lambda: datetime.now(UTC))
        self.effort = effort

    # ---- journal generation
    async def generate(
        self,
        account_key: str,
        wib_date: str,
        llm_invoke: LlmInvoke | None = None,
        *,
        context: dict[str, Any] | None = None,
        source: str = "auto",
    ) -> dict[str, Any]:
        ctx = context or {}
        existing = self.store.list_hypotheses(account_key)
        payload = build_day_context(
            account_key,
            wib_date,
            ctx.get("trades", []),
            ctx.get("deskEvents", []),
            ctx.get("candlesBySession"),
            existing,
        )
        invoke = llm_invoke or self.llm_invoke
        result: dict[str, Any] | None = None
        model = DETERMINISTIC_MODEL
        rejected: list[dict[str, str]] = []
        if invoke is not None:
            try:
                out = invoke(role=ROLE, system_prompt=SYSTEM_PROMPT, payload=payload)
                if inspect.isawaitable(out):
                    out = await out
                if isinstance(out, dict) and isinstance(out.get("summary"), str):
                    result = out
                    model = str(out.get("model") or "llm")
            except Exception as exc:  # LLM down must never block the journal
                logger.warning(
                    "Jurnal riset %s %s: AI gagal (%s), memakai jurnal statistik.",
                    account_key,
                    wib_date,
                    type(exc).__name__,
                )
                result = None
        if result is None:
            result = deterministic_journal(payload)
            model = DETERMINISTIC_MODEL
        now = self.now_fn()
        merged: list[dict[str, Any]] = []
        if model != DETERMINISTIC_MODEL:
            merged, rejected = self._merge(account_key, wib_date, result)
        session_map = result.get("sessionMap")
        if not isinstance(session_map, dict):
            session_map = deterministic_journal(payload)["sessionMap"]
        raw = dict(result)
        raw["rejectedHypotheses"] = rejected
        raw["mergedHypothesisIds"] = [h["id"] for h in merged]
        # Day totals from the context (same numbers for AI and deterministic journals); the
        # daily_journal desk event reads them so the WhatsApp text carries exact figures.
        raw["dayTotals"] = {
            k: payload["totals"][k] for k in ("trades", "wins", "netPnl", "winrate")
        }
        raw["dayTotals"]["losses"] = sum(1 for t in ctx.get("trades", []) if _pnl(t) < 0)
        journal = self.store.save_journal(
            account_key=account_key,
            wib_date=wib_date,
            generated_at=now,
            model=model,
            effort=(
                None
                if model == DETERMINISTIC_MODEL
                else str(result.get("effortUsed") or self.effort)
            ),
            session_map=session_map,
            summary_md=str(result.get("summary") or ""),
            raw=raw,
            source=source,
        )
        journal["hypotheses"] = merged
        return journal

    async def generate_for(
        self, account_key: str, wib_date: str, *, source: str = "auto"
    ) -> dict[str, Any]:
        context: dict[str, Any] | None = None
        if self.context_provider is not None:
            got = self.context_provider(account_key, wib_date)
            context = await got if inspect.isawaitable(got) else got
        return await self.generate(account_key, wib_date, context=context, source=source)

    # ---- hypothesis merge and lifecycle
    def _merge(
        self, account_key: str, wib_date: str, result: dict[str, Any]
    ) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
        existing = self.store.list_hypotheses(account_key)
        touched: dict[str, dict[str, Any]] = {}
        rejected: list[dict[str, str]] = []
        for raw in result.get("hypotheses") or []:
            clean, reason = validate_hypothesis(raw)
            if clean is None:
                rejected.append(
                    {
                        "title": str((raw or {}).get("title", "")) if isinstance(raw, dict) else "",
                        "reason": reason or "",
                    }
                )
                continue
            match = next((h for h in existing if similar(h, clean)), None)
            if match is None:
                match = {
                    "id": uuid.uuid4().hex,
                    "accountKey": account_key,
                    "title": clean["title"],
                    "conditions": clean["conditions"],
                    "trigger": clean["trigger"],
                    "invalidation": clean["invalidation"],
                    "expectedTarget": clean["expectedTarget"],
                    "status": "OBSERVATION",
                    "firstSeenWib": wib_date,
                    "lastSeenWib": wib_date,
                    "stats": {"appeared": 0, "valid": 0, "failed": 0, "backtest": None},
                    "history": [],
                }
                self._count(
                    match, wib_date, clean["outcome"], clean["evidence"],
                    wins=clean["wins"], losses=clean["losses"],
                )
                self.store.insert_hypothesis(match)
                existing.append(match)
            else:
                self._count(
                    match, wib_date, clean["outcome"], clean["evidence"],
                    wins=clean["wins"], losses=clean["losses"],
                )
                self._advance(match)
                self.store.update_hypothesis(match)
            touched[match["id"]] = match
        for obs in result.get("observationsOnExisting") or []:
            if not isinstance(obs, dict):
                continue
            hid = str(obs.get("hypothesisId") or "")
            outcome = str(obs.get("outcome") or "").lower()
            if hid in touched or outcome not in ("valid", "failed", "not_seen"):
                continue
            h = next((x for x in existing if x["id"] == hid), None)
            if h is None or h["status"] == "RETIRED" or outcome == "not_seen":
                continue
            self._count(h, wib_date, outcome, "")
            self._advance(h)
            self.store.update_hypothesis(h)
            touched[hid] = h
        # a newly counted hypothesis may now qualify for promotion or retirement
        for h in touched.values():
            if self._advance(h):
                self.store.update_hypothesis(h)
        return list(touched.values()), rejected

    @staticmethod
    def _count(
        h: dict[str, Any],
        wib_date: str,
        outcome: str,
        note: str,
        *,
        wins: int | None = None,
        losses: int | None = None,
    ) -> None:
        s = h["stats"]
        s["appeared"] = int(s.get("appeared", 0)) + 1
        key = "failed" if outcome == "failed" else "valid"
        s[key] = int(s.get(key, 0)) + 1
        h["lastSeenWib"] = wib_date
        entry: dict[str, Any] = {"date": wib_date, "outcome": key, "note": note}
        if wins is not None or losses is not None:
            entry["wins"] = wins or 0
            entry["losses"] = losses or 0
            s["tradeWins"] = int(s.get("tradeWins", 0)) + (wins or 0)
            s["tradeLosses"] = int(s.get("tradeLosses", 0)) + (losses or 0)
        h["history"].append(entry)

    @staticmethod
    def _set_status(h: dict[str, Any], status: str, why: str) -> None:
        h["history"].append({"event": "status", "from": h["status"], "to": status, "why": why})
        h["status"] = status

    def _advance(self, h: dict[str, Any]) -> bool:
        """Apply automatic lifecycle rules. Returns True if the status changed."""
        if h["status"] == "RETIRED":
            return False
        outcomes = [e["outcome"] for e in h["history"] if "outcome" in e][-RETIRE_WINDOW:]
        if len(outcomes) >= RETIRE_MIN_SAMPLES:
            ratio = outcomes.count("failed") / len(outcomes)
            if ratio >= RETIRE_FAILED_RATIO:
                self._set_status(
                    h, "RETIRED", f"gagal {outcomes.count('failed')} dari {len(outcomes)}"
                )
                return True
        s = h["stats"]
        if h["status"] == "OBSERVATION":
            appeared = int(s.get("appeared", 0))
            if (
                appeared >= CANDIDATE_MIN_APPEARED
                and int(s.get("valid", 0)) / appeared >= CANDIDATE_MIN_VALID_RATIO
            ):
                self._set_status(h, "CANDIDATE", f"muncul {appeared}x, valid {s.get('valid', 0)}")
                return True
        return False

    def _require(self, hyp_id: str) -> dict[str, Any]:
        h = self.store.get_hypothesis(hyp_id)
        if h is None:
            raise KeyError(hyp_id)
        return h

    def attach_backtest(self, hyp_id: str, run_id: str, metrics: dict[str, Any]) -> dict[str, Any]:
        h = self._require(hyp_id)
        if h["status"] not in ("CANDIDATE", "BACKTESTED"):
            raise ValueError("backtest hanya bisa dilampirkan pada hipotesis CANDIDATE")
        h["stats"]["backtest"] = {
            "winrate": metrics.get("winrate"),
            "pf": metrics.get("pf"),
            "runId": run_id,
        }
        if h["status"] == "CANDIDATE":
            self._set_status(h, "BACKTESTED", f"run {run_id}")
        return self.store.update_hypothesis(h)

    def propose(self, hyp_id: str) -> dict[str, Any]:
        h = self._require(hyp_id)
        if h["status"] != "BACKTESTED":
            raise ValueError("hanya hipotesis BACKTESTED yang bisa diajukan ke user")
        self._set_status(h, "PROPOSED_TO_USER", "diajukan")
        return self.store.update_hypothesis(h)

    def accept(self, hyp_id: str) -> dict[str, Any]:
        h = self._require(hyp_id)
        if h["status"] != "PROPOSED_TO_USER":
            raise ValueError("hanya hipotesis PROPOSED_TO_USER yang bisa diterima")
        self._set_status(h, "ACTIVE_PLAYBOOK", "diterima user")
        return self.store.update_hypothesis(h)

    def retire(self, hyp_id: str, why: str = "dipensiunkan user") -> dict[str, Any]:
        h = self._require(hyp_id)
        if h["status"] != "RETIRED":
            self._set_status(h, "RETIRED", why)
            self.store.update_hypothesis(h)
        return h

    # ---- self audit and playbook
    def _expiry(self, now: datetime, requested: datetime | None) -> datetime:
        day_end = wib_day_bounds_utc(wib_now(now).date())[1]
        cap = min(day_end, now + timedelta(hours=24))
        if requested is None:
            return cap
        return min(requested.astimezone(UTC), now + timedelta(hours=24))

    def record_self_audit(
        self,
        account_key: str,
        *,
        trigger: str,
        classification: str,
        diagnostic: dict[str, Any],
        ai_summary: str,
        playbook_correction: str | None = None,
        now: datetime | None = None,
        expires_at: datetime | None = None,
    ) -> dict[str, Any]:
        """Store one self audit result; a correction becomes a temporary playbook rule.

        ``expires_at`` is the expiry the desk state machine gave the correction (rolling 24 jam
        by default). It is capped at 24 jam; without it the rule ends at the WIB day close.
        """
        ts = now or self.now_fn()
        expires = self._expiry(ts, expires_at) if playbook_correction else None
        audit = self.store.insert_self_audit(
            account_key=account_key,
            ts=ts,
            trigger=trigger,
            classification=classification,
            diagnostic=diagnostic,
            ai_summary=ai_summary,
            playbook_correction=playbook_correction,
            expires_at_wib=expires.astimezone(WIB).isoformat() if expires else None,
        )
        if playbook_correction and classification != "MARKET_NOISE":
            self.add_playbook_rule(account_key, playbook_correction, "audit", expires, now=ts)
        return audit

    def add_playbook_rule(
        self,
        account_key: str,
        rule_md: str,
        source: str = "user",
        expires_at: datetime | None = None,
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        if source not in ("audit", "user"):
            raise ValueError("source harus audit atau user")
        text = rule_md.strip()
        if not text:
            raise ValueError("ruleMd kosong")
        ts = now or self.now_fn()
        return self.store.insert_rule(
            account_key=account_key,
            created_at=ts,
            expires_at=self._expiry(ts, expires_at),
            rule_md=text,
            source=source,
        )

    def remove_playbook_rule(self, rule_id: str) -> bool:
        return self.store.deactivate_rule(rule_id)

    def active_playbook(
        self, account_key: str, now: datetime | None = None
    ) -> list[dict[str, Any]]:
        ts = now or self.now_fn()
        self.store.expire_rules(account_key, ts)
        return self.store.active_rules(account_key)

    def playbook_section_markdown(self, account_key: str, now: datetime | None = None) -> str:
        rules = self.active_playbook(account_key, now)
        if not rules:
            return ""
        lines = ["## Active 24h Session Playbook", ""]
        for r in rules:
            until = parse_ts(r["expiresAt"])
            stamp = until.astimezone(WIB).strftime("%d %b %H:%M WIB") if until else "-"
            lines.append(f"- {r['ruleMd']} (sumber: {r['source']}, berlaku sampai {stamp})")
        return "\n".join(lines)


def next_run_at(now: datetime, hour: int = 23, minute: int = 55) -> datetime:
    """Next daily-close instant (UTC) at hour:minute WIB, strictly after `now`."""
    local = wib_now(now)
    target = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= local:
        target += timedelta(days=1)
    return target.astimezone(UTC)


async def run_daily(
    service: ResearchJournalService,
    account_keys: Callable[[], list[str]],
    *,
    stop: asyncio.Event | None = None,
    hour: int = 23,
    minute: int = 55,
    now_fn: Callable[[], datetime] | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    on_error: Callable[[str, BaseException], None] | None = None,
    on_generated: Callable[[str, dict[str, Any]], Any] | None = None,
) -> None:
    """Generate the journal for every account at the daily close until `stop` is set.

    ``on_generated(account_key, journal)`` runs after each stored journal (the runtime emits the
    ``daily_journal`` desk event there). A failing callback never stops the loop.
    """
    clock = now_fn or (lambda: datetime.now(UTC))
    while stop is None or not stop.is_set():
        now = clock()
        wait = max(0.0, (next_run_at(now, hour, minute) - now).total_seconds())
        if stop is None:
            await sleep(wait)
        else:
            try:
                await asyncio.wait_for(stop.wait(), timeout=wait)
                return
            except TimeoutError:
                pass
        day = wib_date_str(clock())
        for key in account_keys():
            try:
                journal = await service.generate_for(key, day, source="auto")
            except Exception as exc:  # one account must not stop the loop
                if on_error:
                    on_error(key, exc)
                continue
            if on_generated is None:
                continue
            try:
                out = on_generated(key, journal)
                if inspect.isawaitable(out):
                    await out
            except Exception as exc:  # notification failure must not stop the loop
                logger.warning("Event jurnal harian akun %s gagal dikirim: %s", key, exc)
