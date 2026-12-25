"""Safe experiments (spec B2 whatIfBlocked, B6): virtual signals, shadow compare, backtest, presets.

Virtual signals never touch a broker, a ledger row or a bot position. Each one is a hypothetical
trade (entry, SL, TP) that is resolved against later quotes with the same SL/TP rules, so the
effect of a filter (blocked signals) or of a candidate config (experiments) can be measured.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from app.instruments import get_instrument_profile, normalize_instrument
from app.pybots import indicators as ind
from app.pybots import insights
from app.pybots.config import (
    BOT_NAMES,
    BotConfig,
    deep_merge,
    effective_config,
    in_windows,
    validate_config,
)
from app.pybots.insights import MIN_SAMPLE_DEFAULT, bucket_stats, utc_iso, wilson, with_wib
from app.pybots.market import TF_SECONDS, Quote
from app.pybots.regime import compute_regime
from app.pybots.strategies import ENTRY, EntrySignal, Skip, StrategyContext, reverse_signal

if TYPE_CHECKING:
    from app.pybots.orchestrator import PyBotsEngine

VIRTUAL_TIMEOUT_SECONDS = 4 * 3600
MAX_RUNNING_EXPERIMENTS = 5
MAX_BACKTEST_M1_BARS = 1000


# ---------------------------------------------------------------------------------------------
# virtual signals
# ---------------------------------------------------------------------------------------------


def record_blocked(
    eng: PyBotsEngine, bot: str, inst: str, mode: str, sig: EntrySignal, reason: str
) -> None:
    """Remember a signal the filters refused so its hypothetical outcome can be measured."""
    if sig.stop_loss is None or abs(sig.entry - sig.stop_loss) <= 0:
        return
    if eng.store.virtual_exists("blocked", bot, inst, sig.bar_ts, reason, ""):
        return
    eng.store.add_virtual(
        {
            "kind": "blocked",
            "bot_id": bot,
            "instrument": inst,
            "mode": mode,
            "skip_reason": reason,
            "side": sig.side,
            "entry": sig.entry,
            "sl": sig.stop_loss,
            "tp": sig.take_profit,
            "bar_ts": sig.bar_ts,
        }
    )


def resolve_virtual(eng: PyBotsEngine) -> int:
    """Advance every open virtual signal with the latest quote. Returns how many closed."""
    closed = 0
    now = time.time()
    for v in eng.store.open_virtual():
        q = eng.hub._feed(v["instrument"]).last_quote  # noqa: SLF001
        if q is None:
            continue
        d = 1 if v["side"] == "buy" else -1
        px = q.bid if v["side"] == "buy" else q.ask  # exit side of the book
        risk = abs(v["entry"] - v["sl"])
        r_now = (px - v["entry"]) * d / risk
        best, worst = max(v["best_r"], r_now), min(v["worst_r"], r_now)
        outcome: str | None = None
        exit_px = px
        if (v["side"] == "buy" and px <= v["sl"]) or (v["side"] == "sell" and px >= v["sl"]):
            outcome, exit_px = "sl", v["sl"]
        elif v["tp"] is not None and (
            (v["side"] == "buy" and px >= v["tp"]) or (v["side"] == "sell" and px <= v["tp"])
        ):
            outcome, exit_px = "tp", v["tp"]
        else:
            created = datetime.fromisoformat(str(v["created_at"]).replace("Z", "+00:00"))
            if created.tzinfo is None:
                created = created.replace(tzinfo=UTC)
            if now - created.timestamp() > VIRTUAL_TIMEOUT_SECONDS:
                outcome = "timeout"
        if outcome is None:
            if best != v["best_r"] or worst != v["worst_r"]:
                eng.store.update_virtual(v["id"], best_r=best, worst_r=worst)
            continue
        eng.store.update_virtual(
            v["id"],
            status="closed",
            outcome=outcome,
            exit_price=exit_px,
            r_multiple=round((exit_px - v["entry"]) * d / risk, 4),
            best_r=best,
            worst_r=worst,
            closed_at=datetime.now(UTC).isoformat(),
        )
        closed += 1
    return closed


def _r_stats(rs: list[float], min_sample: int) -> dict[str, Any]:
    n = len(rs)
    wins = [x for x in rs if x > 0]
    losses = [x for x in rs if x < 0]
    out: dict[str, Any] = {
        "n": n,
        "winRate": round(len(wins) / n, 4) if n else None,
        "winRateCI95": wilson(len(wins), n),
        "expectancyR": round(sum(rs) / n, 4) if n else None,
        "netR": round(sum(rs), 3),
        "profitFactor": round(sum(wins) / abs(sum(losses)), 4) if wins and losses else None,
        "sufficientSample": n >= min_sample,
        "minSample": min_sample,
    }
    if n < min_sample:
        out["note"] = f"sampel {n} < {min_sample}: jangan menyimpulkan dari angka ini"
    return out


def blocked_view(v: dict[str, Any]) -> dict[str, Any]:
    out = {
        "id": v["id"],
        "botId": v["bot_id"],
        "botName": BOT_NAMES.get(v["bot_id"], v["bot_id"]),
        "instrument": v["instrument"],
        "mode": v["mode"],
        "skipReason": v["skip_reason"],
        "side": v["side"],
        "hypotheticalEntry": v["entry"],
        "stopLoss": v["sl"],
        "takeProfit": v["tp"],
        "status": v["status"],
        "outcome": v["outcome"],
        "wouldHaveProfited": (v["r_multiple"] or 0) > 0 if v["status"] == "closed" else None,
        "rMultiple": v["r_multiple"],
        "bestR": v["best_r"],
        "worstR": v["worst_r"],
        "createdAt": v["created_at"],
        "closedAt": v["closed_at"],
    }
    return with_wib(out, "createdAt", "closedAt")


def blocked_report(
    eng: PyBotsEngine,
    *,
    bot_id: str | None,
    skip_reason: str | None,
    since: str | None,
    limit: int,
    min_sample: int,
) -> dict[str, Any]:
    rows = eng.store.virtual_rows(
        kind="blocked", bot_id=bot_id, skip_reason=skip_reason, since=since, limit=5000
    )
    groups: dict[tuple[str, str], list[float]] = {}
    open_n: dict[tuple[str, str], int] = {}
    for v in rows:
        key = (v["bot_id"], v["skip_reason"])
        if v["status"] == "closed" and v["r_multiple"] is not None:
            groups.setdefault(key, []).append(float(v["r_multiple"]))
        else:
            open_n[key] = open_n.get(key, 0) + 1
    summary = []
    for key in sorted(set(groups) | set(open_n)):
        s = _r_stats(groups.get(key, []), min_sample)
        s.update(
            {
                "botId": key[0],
                "botName": BOT_NAMES.get(key[0], key[0]),
                "skipReason": key[1],
                "unresolved": open_n.get(key, 0),
                "verdict": (
                    "belum cukup data"
                    if not s["sufficientSample"]
                    else "filter ini membuang sinyal yang untung"
                    if (s["expectancyR"] or 0) > 0
                    else "filter ini efektif (sinyal yang diblokir merugi)"
                ),
            }
        )
        summary.append(s)
    return {
        "summary": summary,
        "items": [blocked_view(v) for v in rows[:limit]],
        "note": (
            "Hasil hipotetis: entry di harga sinyal, SL/TP sinyal, tanpa manajemen posisi, "
            f"timeout {VIRTUAL_TIMEOUT_SECONDS // 3600} jam. Bukan trade nyata."
        ),
    }


# ---------------------------------------------------------------------------------------------
# experiments (shadow compare)
# ---------------------------------------------------------------------------------------------


def create_experiment(
    eng: PyBotsEngine, bot: str, name: str, patch: dict[str, Any], by: str
) -> dict[str, Any]:
    from app.pybots.orchestrator import LifecycleError

    eng._check_bot(bot)  # noqa: SLF001
    if len(eng.store.experiments(status="running")) >= MAX_RUNNING_EXPERIMENTS:
        raise LifecycleError(
            409, "too_many_experiments", f"maksimal {MAX_RUNNING_EXPERIMENTS} eksperimen berjalan"
        )
    cur = eng.config(bot)[0].model_dump()
    patch = {k: v for k, v in patch.items() if k not in ("enabled", "executionMode", "botId")}
    merged = deep_merge(cur, patch)
    merged["enabled"] = cur["enabled"]
    merged["executionMode"] = cur["executionMode"]
    validate_config(bot, merged)  # ConfigError -> 422
    eid = eng.store.add_experiment(bot, name, merged, by)
    eng.store.audit(
        bot, "EXPERIMENT", f"eksperimen {eid} '{name}' dimulai oleh {by}", payload={"id": eid}
    )
    return experiment_report(eng, eid)


def stop_experiment(eng: PyBotsEngine, eid: str, by: str) -> dict[str, Any]:
    from app.pybots.orchestrator import LifecycleError

    exp = next((e for e in eng.store.experiments() if e["id"] == eid), None)
    if exp is None:
        raise LifecycleError(404, "experiment_not_found", f"eksperimen tidak ada: {eid}")
    if eng.store.end_experiment(eid):
        eng.store.audit(exp["botId"], "EXPERIMENT", f"eksperimen {eid} dihentikan oleh {by}")
    return experiment_report(eng, eid)


def shadow_experiments(
    eng: PyBotsEngine,
    bot: str,
    inst: str,
    ctx: StrategyContext,
    active_signal: EntrySignal | Skip,
) -> None:
    """Called from the scan once per cycle: run each running experiment's candidate config on
    the SAME regime/bars as the active config and record both decisions as virtual signals."""
    exps = eng.store.experiments(bot, status="running")
    if not exps:
        return
    for exp in exps:
        try:
            cand = validate_config(bot, exp["candidate"])
            eff = effective_config(cand, inst, eng._account_profile())  # noqa: SLF001
            cooldown = getattr(eff.strategy, "directionCooldown", None)
            recent = (
                _variant_closes(eng, exp["id"], bot, inst)
                if cooldown is not None and cooldown.enabled
                else []
            )
            cctx = replace(ctx, cfg=eff, positions=[], recent_closes=recent)
            cand_signal = ENTRY[bot](cctx)
            if isinstance(cand_signal, EntrySignal) and eff.strategy.reverseSignal:
                spread = getattr(ctx.regime, "spreadPrice", None)
                cand_signal = reverse_signal(cand_signal, spread)
        except Exception as exc:  # an experiment must never break the bot cycle
            msg = f"eksperimen {exp['id']}: {type(exc).__name__}: {exc}"
            eng.store.audit(bot, "ERROR", msg[:300])
            continue
        for variant, sig in (("active", active_signal), ("candidate", cand_signal)):
            if not isinstance(sig, EntrySignal) or sig.stop_loss is None:
                continue
            if eng.store.virtual_exists("experiment", bot, inst, sig.bar_ts, variant, exp["id"]):
                continue
            eng.store.add_virtual(
                {
                    "kind": "experiment",
                    "variant": variant,
                    "experiment_id": exp["id"],
                    "bot_id": bot,
                    "instrument": inst,
                    "side": sig.side,
                    "entry": sig.entry,
                    "sl": sig.stop_loss,
                    "tp": sig.take_profit,
                    "bar_ts": sig.bar_ts,
                }
            )


def _variant_closes(
    eng: PyBotsEngine, experiment_id: str, bot: str, inst: str
) -> list[dict[str, Any]]:
    """Closed virtual trades of the candidate variant, newest first (for directionCooldown)."""
    out = []
    for v in eng.store.virtual_rows(
        kind="experiment", experiment_id=experiment_id, bot_id=bot, limit=200
    ):
        if v["variant"] != "candidate" or v["instrument"] != inst or not v["closed_at"]:
            continue
        ts = datetime.fromisoformat(str(v["closed_at"])).timestamp()
        out.append({"side": v["side"], "exit": v["outcome"], "ts": ts})
    return sorted(out, key=lambda c: -c["ts"])


def experiment_report(
    eng: PyBotsEngine, eid: str, min_sample: int = MIN_SAMPLE_DEFAULT
) -> dict[str, Any]:
    from app.pybots.orchestrator import LifecycleError

    exp = next((e for e in eng.store.experiments() if e["id"] == eid), None)
    if exp is None:
        raise LifecycleError(404, "experiment_not_found", f"eksperimen tidak ada: {eid}")
    rows = eng.store.virtual_rows(kind="experiment", experiment_id=eid, limit=5000)
    variants: dict[str, dict[str, Any]] = {}
    for variant in ("active", "candidate"):
        mine = [v for v in rows if v["variant"] == variant]
        closed = [float(v["r_multiple"]) for v in mine if v["status"] == "closed"]
        s = _r_stats(closed, min_sample)
        s["signals"] = len(mine)
        s["unresolved"] = len([v for v in mine if v["status"] != "closed"])
        variants[variant] = s
    a, c = variants["active"], variants["candidate"]
    ready = a["sufficientSample"] and c["sufficientSample"]
    cmp: dict[str, Any] = {
        "ready": ready,
        "expectancyRDelta": None,
        "winRateDelta": None,
        "profitFactorDelta": None,
        "verdict": f"belum cukup data: kedua varian butuh >= {min_sample} sinyal tertutup",
    }
    if a["n"] and c["n"]:
        cmp["expectancyRDelta"] = round((c["expectancyR"] or 0) - (a["expectancyR"] or 0), 4)
        cmp["winRateDelta"] = round((c["winRate"] or 0) - (a["winRate"] or 0), 4)
        if a["profitFactor"] is not None and c["profitFactor"] is not None:
            cmp["profitFactorDelta"] = round(c["profitFactor"] - a["profitFactor"], 4)
    if ready:
        d = cmp["expectancyRDelta"] or 0.0
        cmp["verdict"] = (
            "kandidat lebih baik" if d > 0.05 else "kandidat lebih buruk" if d < -0.05 else "setara"
        )
    out = {k: v for k, v in exp.items() if k != "candidate"}
    out["candidateConfig"] = exp["candidate"]
    out["variants"] = variants
    out["comparison"] = cmp
    out["note"] = (
        "Perbandingan pada bar dan regime yang sama, hasil hipotetis (SL/TP sinyal, tanpa "
        "manajemen posisi, timeout 4 jam). Uji di shadow dulu sebelum demo_sim/live."
    )
    return with_wib(out, "createdAt", "endedAt")


def list_experiments(eng: PyBotsEngine, bot: str | None, min_sample: int) -> dict[str, Any]:
    return {
        "items": [experiment_report(eng, e["id"], min_sample) for e in eng.store.experiments(bot)]
    }


# ---------------------------------------------------------------------------------------------
# backtest / replay
# ---------------------------------------------------------------------------------------------

LIMITATIONS = [
    "Keputusan AI Autopilot atas posisi bot tidak disimulasikan (tidak ada panggilan AI).",
    "risk.maxRiskPctOfEquity diabaikan: backtest tidak punya equity akun.",
    "Memakai candle historis yang tersedia dari broker/engine (maksimal ~1000 bar M1).",
    "Spread historis tidak tersimpan: spread konstan (assumedSpread, default 2 pip) dipakai.",
    "Tick tidak tersimpan: tickImbalance tidak tersedia, sehingga syarat berbasis tick pada "
    "hyper_scalper tidak bisa terpenuhi; hasilnya mendekati batas bawah.",
    "Tidak ada slippage, requote, atau eksekusi parsial. Jika SL dan TP kena di bar yang sama, "
    "SL dihitung lebih dulu (konservatif).",
    "Manajemen posisi (BE/trailing/partial/time-stop) tidak disimulasikan; hanya SL/TP awal "
    "dan batas waktu maxHoldMinutes.",
    "Satu posisi per run; cooldown dan batas harian tidak disimulasikan.",
]


async def backtest(
    eng: PyBotsEngine,
    bot: str,
    *,
    patch: dict[str, Any],
    instrument: str | None,
    from_ts: datetime | None,
    to_ts: datetime | None,
    assumed_spread: float | None,
    max_hold_minutes: int,
    replace_config: bool = False,
) -> dict[str, Any]:
    from app.pybots.orchestrator import LifecycleError

    eng._check_bot(bot)  # noqa: SLF001
    inst = normalize_instrument(instrument or eng.hub.active_instrument())
    cur = eng.config(bot)[0].model_dump()
    patch = {k: v for k, v in patch.items() if k not in ("enabled", "executionMode", "botId")}
    from app.pybots.config import default_config

    merged = deep_merge(default_config(bot) if replace_config else cur, patch)
    merged["enabled"], merged["executionMode"] = cur["enabled"], cur["executionMode"]
    cfg: BotConfig = validate_config(bot, merged)
    eff = effective_config(cfg, inst, eng._account_profile())  # noqa: SLF001
    counts = {"M1": MAX_BACKTEST_M1_BARS, "M5": 1000, "M15": 1000, "H1": 600, "H4": 300}
    bars = {tf: await eng.hub.candles(inst, tf, n) for tf, n in counts.items()}
    m1 = bars["M1"]
    if len(m1) < 80:
        raise LifecycleError(409, "no_history", f"candle M1 {inst} tidak cukup ({len(m1)} bar)")
    spread = assumed_spread if assumed_spread is not None else insights.pip_price(inst) * 2
    cs = eng._contract_size(inst)  # noqa: SLF001
    lo = from_ts.timestamp() if from_ts else m1[0].t
    hi = to_ts.timestamp() if to_ts else m1[-1].t + 60
    result = await asyncio.to_thread(
        _replay, bot, inst, eff, bars, lo, hi, spread, cs, max_hold_minutes, eng
    )
    result.update(
        {
            "botId": bot,
            "botName": BOT_NAMES[bot],
            "instrument": inst,
            "assumedSpread": spread,
            "candidatePatch": patch,
            "coverage": {
                "m1Bars": len(m1),
                "availableFrom": utc_iso(datetime.fromtimestamp(m1[0].t, UTC).isoformat()),
                "availableTo": utc_iso(datetime.fromtimestamp(m1[-1].t, UTC).isoformat()),
                "requestedFrom": utc_iso(datetime.fromtimestamp(lo, UTC).isoformat()),
                "requestedTo": utc_iso(datetime.fromtimestamp(hi, UTC).isoformat()),
            },
            "limitations": LIMITATIONS,
        }
    )
    return result


def _slice(bars: list[ind.Bar], tf: str, now: float, keep: int) -> list[ind.Bar]:
    sec = TF_SECONDS[tf]
    out = [b for b in bars if b.t + sec <= now]
    return out[-keep:]


def _replay(
    bot: str,
    inst: str,
    eff: Any,
    bars: dict[str, list[ind.Bar]],
    lo: float,
    hi: float,
    spread: float,
    cs: float,
    max_hold_minutes: int,
    eng: PyBotsEngine,
) -> dict[str, Any]:
    m1 = bars["M1"]
    prof = get_instrument_profile(inst)
    windows = eff.sessions()
    trades: list[dict[str, Any]] = []
    skips: dict[str, int] = {}
    closes: list[dict[str, Any]] = []
    i = 60
    while i < len(m1) - 1:
        bar = m1[i]
        now = bar.t + 60.0
        if now < lo or now > hi:
            i += 1
            continue
        raw = {tf: _slice(b, tf, now, 320) for tf, b in bars.items()}
        close = bar.c
        quote = Quote(
            instrument=inst,
            bid=close,
            ask=close + spread,
            observed_at=now,
            point_digits=prof.point_digits,
            live=False,
        )
        regime = compute_regime(
            inst,
            raw,
            quote,
            tick_mids=[],
            median_spread=spread,
            max_quote_age_ms=10**9,
            now=datetime.fromtimestamp(now, UTC),
        )
        if windows and not _in_session(regime.wibMinute, windows):
            skips["BLOCKED_SESSION"] = skips.get("BLOCKED_SESSION", 0) + 1
            i += 1
            continue
        ctx = StrategyContext(
            instrument=inst,
            cfg=eff,
            regime=regime,
            now_ts=now,
            positions=[],
            tick_mids=[],
            lot_step=float(prof.volume_step),
            min_lot=float(prof.volume_min),
            recent_closes=closes,
        )
        sig = ENTRY[bot](ctx)
        if isinstance(sig, Skip):
            skips[sig.reason] = skips.get(sig.reason, 0) + 1
            i += 1
            continue
        if getattr(eff.strategy, "reverseSignal", False):
            sig = reverse_signal(sig, regime.spreadPrice)
        adjusted = eng._apply_exit_modes(eff, sig, cs, inst, regime)  # noqa: SLF001
        if isinstance(adjusted, Skip):
            skips[adjusted.reason] = skips.get(adjusted.reason, 0) + 1
            i += 1
            continue
        sig = adjusted
        vol, _why = eng._size(eff, sig, cs, inst)  # noqa: SLF001
        if vol is None:
            skips["BLOCKED_MIN_LOT_RISK"] = skips.get("BLOCKED_MIN_LOT_RISK", 0) + 1
            i += 1
            continue
        trade, end_i = _simulate(sig, m1, i + 1, spread, max_hold_minutes, vol, cs)
        trade["openedAt"] = datetime.fromtimestamp(now, UTC).isoformat()
        trades.append(trade)
        closed_ts = m1[min(end_i, len(m1)) - 1].t + 60.0
        closes.insert(0, {"side": sig.side, "exit": trade["outcome"], "ts": closed_ts})
        i = max(end_i, i + 1)
    return _summarise(trades, skips)


def _in_session(minute: int, windows: list[str]) -> bool:
    try:
        return in_windows(minute, windows)
    except Exception:
        return True


def _simulate(
    sig: EntrySignal,
    m1: list[ind.Bar],
    start: int,
    spread: float,
    max_hold_minutes: int,
    vol: float,
    cs: float,
) -> tuple[dict[str, Any], int]:
    d = 1 if sig.side == "buy" else -1
    risk = abs(sig.entry - sig.stop_loss)
    exit_px, outcome, end_i = sig.entry, "timeout", start
    deadline = start + max_hold_minutes
    best = worst = 0.0
    for j in range(start, min(len(m1), deadline)):
        b = m1[j]
        end_i = j
        if sig.side == "buy":  # candles are bid; exit at bid
            lo_hit = b.l <= sig.stop_loss
            hi_hit = sig.take_profit is not None and b.h >= sig.take_profit
            best = max(best, (b.h - sig.entry) / risk)
            worst = min(worst, (b.l - sig.entry) / risk)
        else:  # exit at ask = bid + spread
            lo_hit = b.h + spread >= sig.stop_loss
            hi_hit = sig.take_profit is not None and b.l + spread <= sig.take_profit
            best = max(best, (sig.entry - (b.l + spread)) / risk)
            worst = min(worst, (sig.entry - (b.h + spread)) / risk)
        if lo_hit:  # SL first when both are inside the same bar
            exit_px, outcome = sig.stop_loss, "sl"
            break
        if hi_hit:
            exit_px, outcome = float(sig.take_profit), "tp"
            break
        exit_px = b.c if sig.side == "buy" else b.c + spread
    r = (exit_px - sig.entry) * d / risk
    pnl = (exit_px - sig.entry) * d * vol * cs
    return (
        {
            "side": sig.side,
            "entry": sig.entry,
            "stopLoss": sig.stop_loss,
            "takeProfit": sig.take_profit,
            "exitPrice": exit_px,
            "outcome": outcome,
            "volume": vol,
            "rMultiple": round(r, 4),
            "pnlUsd": round(pnl, 4),
            "mfeR": round(best, 3),
            "maeR": round(worst, 3),
            "heldMinutes": end_i - start + 1,
            "reason": sig.reason,
        },
        end_i + 1,
    )


def _summarise(trades: list[dict[str, Any]], skips: dict[str, int]) -> dict[str, Any]:
    rs = [t["rMultiple"] for t in trades]
    nets = [t["pnlUsd"] for t in trades]
    s = _r_stats(rs, MIN_SAMPLE_DEFAULT)
    s.update(bucket_stats(nets, MIN_SAMPLE_DEFAULT))
    s.pop("n", None)
    peak = cum = mdd = 0.0
    for n in nets:
        cum += n
        peak = max(peak, cum)
        mdd = max(mdd, peak - cum)
    s["maxDrawdownUsd"] = round(mdd, 2)
    return {
        "trades": len(trades),
        "summary": {"n": len(trades), **s},
        "outcomes": {
            k: len([t for t in trades if t["outcome"] == k]) for k in ("tp", "sl", "timeout")
        },
        "skipReasonBreakdown": dict(sorted(skips.items(), key=lambda kv: -kv[1])),
        "sample": trades[:50],
        "durationOk": True,
        "generatedAt": (datetime.now(UTC) + timedelta(0)).isoformat(),
    }


# ---------------------------------------------------------------------------------------------
# presets
# ---------------------------------------------------------------------------------------------


def save_preset(
    eng: PyBotsEngine, name: str, bot: str, patch: dict[str, Any], description: str, by: str
) -> dict[str, Any]:
    eng._check_bot(bot)  # noqa: SLF001
    patch = {k: v for k, v in patch.items() if k not in ("enabled", "executionMode", "botId")}
    cur = eng.config(bot)[0].model_dump()
    merged = deep_merge(cur, patch)
    merged["enabled"], merged["executionMode"] = cur["enabled"], cur["executionMode"]
    validate_config(bot, merged)  # reject a preset that could never be applied
    ver = eng.store.add_preset(name, bot, patch, description, by)
    eng.store.audit(bot, "PRESET", f"preset '{name}' v{ver} disimpan oleh {by}")
    return next(p for p in eng.store.presets(name, all_versions=True) if p["version"] == ver)
