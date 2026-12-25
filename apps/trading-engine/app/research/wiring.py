"""Runtime wiring for the AI Daily Research Journal.

``ResearchWiring`` is created in the FastAPI lifespan (``app.main``) once the runtime exists:

* opens its own SQLite connection to ``trading.db`` (the research tables live next to the ledger
  so Reset Season can archive them) and builds :class:`ResearchJournalService`;
* routes the LLM call through ``app.ai.client`` with task role ``daily_research_journal``;
* builds the day context: paired trades (``ledger.pairing`` via the MCP provider), desk events
  from the Gateway and a per-session candle summary;
* exposes itself as ``runtime.research`` so the strategy assembly (Layer 4 playbook) and the MCP
  provider read the same service;
* points ``AutopilotDesk.playbook_rule_sink`` at ``record_self_audit``;
* runs ``run_daily`` at 23:55 WIB as a lifespan task that stops cleanly.

The research account key matches the Gateway's active account: the registry id of the active
real account, otherwise ``"default"`` (demo simulator). Same rule as the MCP provider.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from app.accounts import ENV_ACCOUNT_KEY_PREFIX
from app.ai.client import ROLE_DAILY_RESEARCH, invoke_ai_detailed
from app.instruments import normalize_instrument
from app.notifications import daily_journal_event
from app.research.journal import SESSIONS, ResearchJournalService, run_daily, session_for_hour
from app.timeutil import WIB, wib_day_bounds_utc

if TYPE_CHECKING:
    from app.runtime import TradingRuntime

logger = logging.getLogger("nyxholm.trading.research")

DEFAULT_RESEARCH_ACCOUNT_KEY = "default"
ACTIVE_ACCOUNT_ALIASES = frozenset({"", "active"})
MAX_CONTEXT_TRADES = 200
MAX_CONTEXT_EVENTS = 200
CANDLE_TIMEFRAME = "M15"
_EVENT_KEEP = (
    "id",
    "ts",
    "timestamp",
    "createdAt",
    "category",
    "severity",
    "type",
    "event",
    "title",
    "message",
    "summary",
    "symbol",
    "instrument",
    "positionId",
)
_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


def research_account_key(rt: Any) -> str:
    """Research account key of the active account (Gateway registry id, or ``default``)."""
    creds = getattr(rt, "active_credentials", None)
    if creds is not None and getattr(rt, "active_mode", None) == "real":
        key = str(getattr(creds, "account_key", "") or "")
        if key:
            return key
    return DEFAULT_RESEARCH_ACCOUNT_KEY


FOREIGN_ACCOUNT_MESSAGE = (
    "accountKey hanya boleh akun aktif atau 'active'. Data riset akun lain tidak dapat diakses "
    "dari akun ini; aktifkan akun tersebut terlebih dahulu."
)


def check_account_key(active: str, requested: str | None) -> str:
    """``active`` for an empty/``active`` request or the active key itself, else 403."""
    text = (requested or "").strip()
    if text.lower() in ACTIVE_ACCOUNT_ALIASES or text == active:
        return active
    raise HTTPException(403, FOREIGN_ACCOUNT_MESSAGE)


def _parse_dt(raw: Any) -> datetime | None:
    if not raw:
        return None
    try:
        ts = raw if isinstance(raw, datetime) else datetime.fromisoformat(str(raw))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


def _event_items(data: Any) -> list[Any]:
    """Event list from a Gateway desk events reply (``events``; ``items`` for older replies)."""
    if isinstance(data, list):
        return data
    if isinstance(data, Mapping):
        for key in ("events", "items"):
            value = data.get(key)
            if isinstance(value, list):
                return value
    return []


def resolve_account_key(rt: Any, requested: str | None) -> str:
    """Empty or ``active`` means the active account; any other account is refused (403)."""
    return check_account_key(research_account_key(rt), requested)


_DEMO_MODES = frozenset({"demo_sim", "demo"})


def _is_demo_event(ev: Mapping[str, Any]) -> bool:
    """True when a desk event says it came from the demo simulator (mode or account type)."""
    payload: Any = ev.get("structuredPayload")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            payload = None
    modes = [ev.get("mode"), payload.get("mode") if isinstance(payload, Mapping) else None]
    if any(str(m or "").strip().lower() in _DEMO_MODES for m in modes):
        return True
    return str(ev.get("accountType") or "").strip().lower() in _DEMO_MODES


def parse_journal_json(content: str) -> dict[str, Any] | None:
    """First JSON object in an LLM answer (plain, fenced, or surrounded by text)."""
    text = (content or "").strip()
    if not text:
        return None
    candidates = [text]
    candidates += _FENCE_RE.findall(text)
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        candidates.append(text[start : end + 1])
    for cand in candidates:
        try:
            data = json.loads(cand)
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    return None


def summarize_candles_by_session(
    bars: list[tuple[int, float, float, float, float]],
) -> dict[str, Any]:
    """OHLC summary per WIB session window from ``(ts, open, high, low, close)`` bars."""
    out: dict[str, Any] = {}
    for ts, o, h, lo, c in sorted(bars):
        name = session_for_hour(datetime.fromtimestamp(ts, tz=UTC).astimezone(WIB).hour)
        s = out.get(name)
        if s is None:
            out[name] = {"bars": 1, "open": o, "high": h, "low": lo, "close": c}
            continue
        s["bars"] += 1
        s["high"] = max(s["high"], h)
        s["low"] = min(s["low"], lo)
        s["close"] = c
    for s in out.values():
        s["range"] = round(s["high"] - s["low"], 5)
        s["change"] = round(s["close"] - s["open"], 5)
    return {name: out[name] for name in SESSIONS if name in out}


def _f(raw: Any) -> float | None:
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


class ResearchWiring:
    """Owns the research service, its SQLite connection and the daily close task."""

    def __init__(
        self,
        rt: TradingRuntime,
        *,
        db_path: Path | str | None = None,
        service: ResearchJournalService | None = None,
    ) -> None:
        self._rt = rt
        self._conn: sqlite3.Connection | None = None
        if service is None:
            path = str(db_path or rt.settings.db_path)
            conn = sqlite3.connect(path, timeout=10.0, check_same_thread=False)
            if path != ":memory:":
                conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout=10000;")
            self._conn = conn
            service = ResearchJournalService(
                conn, llm_invoke=self.llm_invoke, context_provider=self.context_provider
            )
        self.service = service
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    # -- identity -------------------------------------------------------------------------------

    def account_key(self) -> str:
        return research_account_key(self._rt)

    def account_keys(self) -> list[str]:
        return [self.account_key()]

    # -- read helpers used by runtime / MCP (``runtime.research``) ------------------------------

    def playbook_section_markdown(self, account_key: str | None = None) -> str:
        return self.service.playbook_section_markdown(account_key or self.account_key())

    def get_journal(self, account_key: str, wib_date: str) -> dict[str, Any] | None:
        return self.service.store.get_journal(account_key, wib_date)

    def list_journals(
        self, account_key: str, date_from: str | None = None, date_to: str | None = None
    ) -> list[dict[str, Any]]:
        return self.service.store.list_journals(account_key, date_from, date_to)

    def list_hypotheses(self, account_key: str, status: str | None = None) -> list[dict[str, Any]]:
        return self.service.store.list_hypotheses(account_key, status)

    # -- LLM bridge -----------------------------------------------------------------------------

    async def llm_invoke(
        self, *, role: str, system_prompt: str, payload: Any
    ) -> dict[str, Any] | None:
        """One ``daily_research_journal`` call. Errors propagate; the service falls back."""
        user_payload = payload if isinstance(payload, str) else json.dumps(payload, default=str)
        meta = await invoke_ai_detailed(
            self._rt.settings,
            system_prompt,
            user_payload,
            temperature=0.2,
            task_role=role or ROLE_DAILY_RESEARCH,
        )
        data = parse_journal_json(str(meta.get("content") or ""))
        if data is None:
            raise ValueError("jawaban AI jurnal riset bukan objek JSON")
        model = meta.get("routerModel") or meta.get("modelName") or meta.get("providerLabel")
        data["model"] = str(model or "llm")
        if meta.get("effort"):
            data["effortUsed"] = meta.get("effort")
        data["fallbackUsed"] = bool(meta.get("fallbackUsed", False))
        return data

    # -- context --------------------------------------------------------------------------------

    async def context_provider(self, account_key: str, wib_date: str) -> dict[str, Any]:
        notes: list[str] = []
        trades: list[dict[str, Any]] = []
        if account_key == self.account_key():
            try:
                trades = await self._paired_trades(wib_date)
            except Exception as exc:
                notes.append(f"riwayat trade tidak terbaca: {type(exc).__name__}")
                logger.warning("Jurnal riset: riwayat trade gagal dibaca: %s", exc)
        else:
            notes.append("akun tidak aktif, riwayat trade broker tidak dibaca")
        events = await self._desk_events(wib_date, account_key, notes)
        candles = await self._candles_for_day(wib_date, trades, notes)
        return {
            "trades": trades,
            "deskEvents": events,
            "candlesBySession": {**candles, **({"_notes": notes} if notes else {})},
        }

    async def _candles_for_day(
        self, wib_date: str, trades: list[dict[str, Any]], notes: list[str]
    ) -> dict[str, Any]:
        """Session candles for every instrument traded that day plus the active one.

        Shape: ``{"symbols": [...], "bySymbol": {SYMBOL: {timeframe, sessions...}}}``; the
        first symbol's summary is also kept at the top level for older readers.
        """
        active = normalize_instrument(self._rt.market_data.instrument)
        symbols: list[str] = []
        for t in trades:
            raw = t.get("instrument") or t.get("symbol")
            sym = normalize_instrument(str(raw)) if raw else ""
            if sym and sym not in symbols:
                symbols.append(sym)
        if active not in symbols:
            symbols.append(active)
        by_symbol: dict[str, Any] = {}
        for sym in symbols:
            sym_notes: list[str] = []
            summary = await self._candles_by_session(wib_date, sym_notes, symbol=sym)
            if summary:
                by_symbol[sym] = summary
            else:
                notes.append(f"candle sesi {sym} tidak tersedia")
        if not by_symbol:
            return {}
        first = next(iter(by_symbol.values()))
        return {**first, "symbols": list(by_symbol), "bySymbol": by_symbol}

    async def _paired_trades(self, wib_date: str) -> list[dict[str, Any]]:
        from app.mcp.provider import RuntimeMcpProvider

        provider = RuntimeMcpProvider(self._rt)
        data = await provider.get_paired_trade_history(
            from_wib=wib_date,
            to_wib=wib_date,
            instrument=None,
            direction=None,
            origin=None,
            session=None,
            limit=MAX_CONTEXT_TRADES,
        )
        return list(data.get("trades") or [])

    async def _desk_events(
        self, wib_date: str, account_key: str, notes: list[str]
    ) -> list[dict[str, Any]]:
        from app.mcp.provider import GatewayBridge, McpToolError

        url = self._rt.settings.gateway_ai_bridge_url
        if not url:
            notes.append("event desk tidak tersedia (Gateway bridge belum dikonfigurasi)")
            return []
        try:
            # Gateway /internal/trading/events filters on ``dateWib`` and answers ``events``.
            data = await GatewayBridge(url).desk_events(
                {"dateWib": wib_date, "limit": MAX_CONTEXT_EVENTS}
            )
        except McpToolError as exc:
            notes.append("event desk tidak terbaca")
            logger.warning("Jurnal riset: event desk gagal dibaca: %s", exc)
            return []
        items = _event_items(data)
        out: list[dict[str, Any]] = []
        for ev in items if isinstance(items, list) else []:
            if not isinstance(ev, Mapping):
                continue
            acc = ev.get("accountId") or ev.get("accountKey")
            if acc:
                if account_key == DEFAULT_RESEARCH_ACCOUNT_KEY:
                    # The demo journal never reads a real account's events: only demo events.
                    if not _is_demo_event(ev):
                        continue
                elif str(acc) != account_key:
                    continue
            out.append({k: ev[k] for k in _EVENT_KEEP if k in ev})
        return out[:MAX_CONTEXT_EVENTS]

    async def _candles_by_session(
        self, wib_date: str, notes: list[str], *, symbol: str | None = None
    ) -> dict[str, Any]:
        rt = self._rt
        start, end = wib_day_bounds_utc(wib_date)
        active = normalize_instrument(rt.market_data.instrument)
        symbol = normalize_instrument(symbol) if symbol else active
        bars: list[tuple[int, float, float, float, float]] = []
        wiring = getattr(rt, "backtest", None)
        store = getattr(wiring, "store", None)
        if store is not None:
            try:
                from app.backtest.wiring import DEFAULT_ACCOUNT_KEY as MARKET_ACCOUNT_KEY

                loaded = await asyncio.to_thread(
                    store.load_candles,
                    MARKET_ACCOUNT_KEY,
                    symbol,
                    CANDLE_TIMEFRAME,
                    int(start.timestamp()),
                    int(end.timestamp()),
                )
                bars = [(b.ts, b.o, b.h, b.lo, b.c) for b in loaded]
            except Exception as exc:
                logger.warning("Jurnal riset: candle market.db gagal dibaca: %s", exc)
        if not bars and symbol == active:
            # The broker adapter serves the active instrument only.
            try:
                resp = await rt.active_adapter().get_candles(
                    CANDLE_TIMEFRAME, count=96, start=start, end=end
                )
                for c in resp.items:
                    vals = (_f(c.open), _f(c.high), _f(c.low), _f(c.close))
                    ts = int(c.time)
                    if None in vals or not (start.timestamp() <= ts < end.timestamp()):
                        continue
                    o, h, lo, cl = vals  # type: ignore[misc]
                    bars.append((ts, o, h, lo, cl))  # type: ignore[arg-type]
            except Exception as exc:
                logger.warning("Jurnal riset: candle broker gagal dibaca: %s", exc)
        if not bars:
            notes.append("candle sesi tidak tersedia")
            return {}
        summary = summarize_candles_by_session(bars)
        return {"symbol": symbol, "timeframe": CANDLE_TIMEFRAME, **summary}

    # -- desk sink ------------------------------------------------------------------------------

    def playbook_sink(self, text: str, context: Mapping[str, Any]) -> dict[str, Any]:
        """``AutopilotDesk.playbook_rule_sink``: stores every self audit result.

        MARKET_NOISE and REGIME_MISMATCH are kept as audit records only. EXECUTION_ERROR also
        adds a temporary playbook rule that expires when the desk state machine's correction
        expires (``expiresAt``, capped at 24 jam); it never edits a strategy document.
        Older callers send no ``classification``: they mean EXECUTION_ERROR.
        """
        ctx = dict(context)
        classification = str(ctx.get("classification") or "EXECUTION_ERROR").upper()
        drop = {"accountId", "classification", "reasoning", "playbookCorrection"}
        diagnostic = {k: v for k, v in ctx.items() if k not in drop}
        correction: str | None = None
        if classification == "EXECUTION_ERROR":
            correction = str(ctx.get("playbookCorrection") or text).strip() or None
        summary = str(ctx.get("reasoning") or "").strip() or text
        return self.service.record_self_audit(
            self.account_key(),
            trigger=str(ctx.get("source") or "self_audit"),
            classification=classification,
            diagnostic=json.loads(json.dumps(diagnostic, default=str)),
            ai_summary=summary,
            playbook_correction=correction,
            expires_at=_parse_dt(ctx.get("expiresAt")),
        )

    def install(self) -> None:
        """Attach to the runtime: ``runtime.research`` and the desk playbook sink."""
        rt: Any = self._rt
        rt.research = self
        desk = getattr(getattr(rt, "autopilot", None), "desk", None)
        if desk is not None:
            desk.playbook_rule_sink = self.playbook_sink

    # -- desk event -----------------------------------------------------------------------------

    def daily_journal_payload(self, account_key: str, journal: Mapping[str, Any]) -> dict[str, Any]:
        """``daily_journal`` desk event for a stored journal (angka dari totals hari itu)."""
        rt: Any = self._rt
        wib_date = str(journal.get("wibDate") or "")
        raw = journal.get("raw") if isinstance(journal.get("raw"), Mapping) else {}
        totals = raw.get("dayTotals") if isinstance(raw.get("dayTotals"), Mapping) else {}
        trades = int(totals.get("trades") or 0)
        wins = int(totals.get("wins") or 0)
        losses = int(totals.get("losses") or 0)
        net = _f(totals.get("netPnl"))
        merged = raw.get("mergedHypothesisIds") if isinstance(raw, Mapping) else None
        n_hyp = len(merged) if isinstance(merged, list) else 0
        source = "statistik" if journal.get("model") == "deterministic" else "AI"
        if trades:
            summary = f"{trades} trade, {wins} profit, {losses} loss."
        else:
            summary = "Tidak ada trade tertutup hari ini."
        summary += f" {n_hyp} hipotesis diperbarui. Disusun oleh {source}."
        mode = str(getattr(rt, "active_mode", "") or "")
        view: dict[str, Any] = {}
        try:
            view = dict(rt.account_view())
        except Exception as exc:  # account view is best effort for the currency label
            logger.debug("Jurnal riset: account view tidak tersedia: %s", exc)
        currency = str(view.get("currency") or "") or None
        body = daily_journal_event(
            wib_date=wib_date,
            summary=summary,
            instrument=normalize_instrument(rt.market_data.instrument),
            mode=mode,
            net_pnl=f"{net:.2f}" if net is not None else None,
            currency=currency,
        )
        # Registry id only; "default" (demo) and "env:" keys let the notifier use the active id.
        if account_key not in (DEFAULT_RESEARCH_ACCOUNT_KEY, "") and not account_key.startswith(
            ENV_ACCOUNT_KEY_PREFIX
        ):
            body["accountId"] = account_key
        body["wibDate"] = wib_date
        return body

    def emit_daily_journal(self, account_key: str, journal: Mapping[str, Any]) -> None:
        """Send the ``daily_journal`` event through ``runtime.notifier`` (fire and forget)."""
        notifier = getattr(self._rt, "notifier", None)
        if notifier is None:
            return
        body = self.daily_journal_payload(account_key, journal)
        notifier.emit(body, dedupe_key=f"daily_journal:{account_key}:{body['wibDate']}")

    # -- lifecycle ------------------------------------------------------------------------------

    def _on_error(self, key: str, exc: BaseException) -> None:
        logger.warning("Jurnal riset harian gagal dibuat untuk akun %s: %s", key, exc)

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop.clear()
        self._task = asyncio.create_task(
            run_daily(
                self.service,
                self.account_keys,
                stop=self._stop,
                on_error=self._on_error,
                on_generated=self.emit_daily_journal,
            ),
            name="research-daily-journal",
        )

    async def stop(self) -> None:
        self._stop.set()
        task, self._task = self._task, None
        if task is not None:
            try:
                await asyncio.wait_for(task, timeout=5.0)
            except (TimeoutError, asyncio.CancelledError):
                task.cancel()
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning("Task jurnal riset berhenti dengan galat: %s", exc)
        rt: Any = self._rt
        if getattr(rt, "research", None) is self:
            rt.research = None
        if self._conn is not None:
            self._conn.close()
            self._conn = None


class LazyResearchService:
    """Router-facing proxy: resolves ``app.state.research.service`` per request."""

    def __init__(self, app: Any) -> None:
        self._app = app

    def _service(self) -> ResearchJournalService:
        wiring = getattr(self._app.state, "research", None)
        if wiring is None:
            raise HTTPException(503, "Jurnal riset belum siap di engine.")
        return wiring.service

    def __getattr__(self, name: str) -> Any:
        return getattr(self._service(), name)


def active_key_resolver(app: Any) -> Any:
    """``account_key_fn`` for the router: explicit key, or the runtime's active account."""

    def resolve(requested: str | None) -> str:
        rt = getattr(app.state, "runtime", None)
        if rt is None:
            return check_account_key(DEFAULT_RESEARCH_ACCOUNT_KEY, requested)
        return resolve_account_key(rt, requested)

    return resolve
