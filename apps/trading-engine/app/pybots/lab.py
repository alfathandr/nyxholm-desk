"""Replay of a bot config over past candles. It never touches a broker, a ledger or the config."""

from __future__ import annotations

import asyncio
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
from app.pybots.insights import MIN_SAMPLE_DEFAULT, bucket_stats, utc_iso
from app.pybots.market import TF_SECONDS, Quote
from app.pybots.regime import compute_regime
from app.pybots.strategies import ENTRY, EntrySignal, Skip, StrategyContext, reverse_signal

if TYPE_CHECKING:
    from app.pybots.orchestrator import PyBotsEngine

MAX_BACKTEST_M1_BARS = 1000


# ---------------------------------------------------------------------------------------------
# backtest / replay
# ---------------------------------------------------------------------------------------------

LIMITATIONS = [
    "Keputusan AI Autopilot atas posisi bot tidak disimulasikan (tidak ada panggilan AI).",
    "risk.maxRiskPctOfEquity diabaikan: backtest tidak punya equity akun.",
    "Memakai candle historis yang tersedia dari broker/engine (maksimal ~1000 bar M1).",
    "Spread historis tidak tersimpan: spread konstan (assumedSpread, default 2 pip) dipakai.",
    "Tick tidak tersimpan: tickImbalance tidak tersedia, sehingga filter berbasis tick "
    "tidak ikut dihitung.",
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
    wins, losses = [x for x in rs if x > 0], [x for x in rs if x < 0]
    s = {
        "expectancyR": round(sum(rs) / len(rs), 4) if rs else None,
        "netR": round(sum(rs), 3),
        "profitFactor": round(sum(wins) / abs(sum(losses)), 4) if wins and losses else None,
        **bucket_stats(nets, MIN_SAMPLE_DEFAULT),
    }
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
