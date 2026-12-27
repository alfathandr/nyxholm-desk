"""Replay of a bot config over past candles. It never touches a broker, a ledger or the config."""

from __future__ import annotations

import asyncio
from bisect import bisect_right
from collections.abc import Callable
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
from app.pybots.regime import RegimeSnapshot, compute_regime
from app.pybots.strategies import (
    ENTRY,
    EntrySignal,
    Skip,
    StrategyContext,
    manage_actions,
    reverse_signal,
)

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
    end = bisect_right(bars, now - TF_SECONDS[tf], key=lambda b: b.t)
    return bars[max(0, end - keep) : end]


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
    *,
    managed: bool = False,
    step: Callable[[float], None] = lambda _now: None,
) -> dict[str, Any]:
    """Every M1 close in ``lo..hi``. ``managed`` also runs the bot's own exit rules (BE+, trailing,
    partial, time stop); without it a trade ends at its first SL or TP."""
    m1 = bars["M1"]
    prof = get_instrument_profile(inst)
    windows = eff.sessions()
    trades: list[dict[str, Any]] = []
    skips: dict[str, int] = {}
    closes: list[dict[str, Any]] = []

    def look(bar: ind.Bar) -> RegimeSnapshot:
        now = bar.t + 60.0
        step(now)
        return compute_regime(
            inst,
            {tf: _slice(b, tf, now, 320) for tf, b in bars.items()},
            Quote(
                instrument=inst,
                bid=bar.c,
                ask=bar.c + spread,
                observed_at=now,
                point_digits=prof.point_digits,
                live=False,
            ),
            tick_mids=[],
            median_spread=spread,
            max_quote_age_ms=10**9,
            now=datetime.fromtimestamp(now, UTC),
        )

    i = 60
    while i < len(m1) - 1:
        bar = m1[i]
        now = bar.t + 60.0
        if now < lo or now > hi:
            i += 1
            continue
        regime = look(bar)
        minute, weekday = regime.wibMinute, regime.wibWeekday
        closed = eff.filters.blackoutWindowsWib
        if (windows and not in_windows(minute, windows, weekday)) or (
            closed and in_windows(minute, closed, weekday)
        ):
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
        if managed:
            trade, end_i = _follow(bot, eff, sig, m1, i + 1, spread, vol, cs, look)
        else:
            trade, end_i = _simulate(sig, m1, i + 1, spread, max_hold_minutes, vol, cs)
        trade["openedAt"] = datetime.fromtimestamp(now, UTC).isoformat()
        trades.append(trade)
        closed_ts = m1[min(end_i, len(m1)) - 1].t + 60.0
        trade["closedAt"] = datetime.fromtimestamp(closed_ts, UTC).isoformat()
        closes.insert(0, {"side": sig.side, "exit": trade["outcome"], "ts": closed_ts})
        i = max(end_i, i + 1)
    return _summarise(trades, skips)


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


def _follow(
    bot: str,
    eff: Any,
    sig: EntrySignal,
    m1: list[ind.Bar],
    start: int,
    spread: float,
    vol: float,
    cs: float,
    look: Callable[[ind.Bar], RegimeSnapshot],
) -> tuple[dict[str, Any], int]:
    """Hold the position bar by bar: SL and TP inside the bar, the bot's own rules at its close."""
    prof = get_instrument_profile(eff.instrument)
    d = 1 if sig.side == "buy" else -1
    ask = 0.0 if d > 0 else spread  # candles are bid; a sell closes at the ask
    risk = abs(sig.entry - sig.stop_loss)
    pos: dict[str, Any] = {
        "position_id": "uji",
        "side": sig.side,
        "open_price": sig.entry,
        "initial_sl": sig.stop_loss,
        "stop_loss": sig.stop_loss,
        "initial_tp": sig.take_profit,
        "take_profit": sig.take_profit,
        "initial_volume": vol,
        "volume": vol,
        "contract_size": cs,
        "partial_done": 0,
        "sl_state": "initial",
        "best_price": sig.entry,
        "layer": 1,
        "opened_at": datetime.fromtimestamp(m1[start].t, UTC).isoformat(),
    }
    pnl = best = worst = 0.0
    outcome, exit_px, why, j = "open", sig.entry, "", start

    def book(price: float, volume: float) -> float:
        return (price - sig.entry) * d * volume * cs

    for j in range(start, len(m1)):
        b = m1[j]
        good, bad = (b.h, b.l) if d > 0 else (b.l + ask, b.h + ask)
        best = max(best, (good - sig.entry) * d / risk)
        worst = min(worst, (bad - sig.entry) * d / risk)
        exit_px = b.c + ask
        if (bad - pos["stop_loss"]) * d <= 0:  # SL first when both are inside the same bar
            # A bar that opens past the stop fills at its open, not at the stop.
            exit_px = min(pos["stop_loss"] * d, (b.o + ask) * d) * d
            outcome = "sl"
            break
        if pos["take_profit"] is not None and (good - pos["take_profit"]) * d >= 0:
            exit_px, outcome = float(pos["take_profit"]), "tp"
            break
        pos["best_price"] = max(pos["best_price"] * d, good * d) * d
        regime = look(b)
        ctx = StrategyContext(
            instrument=eff.instrument,
            cfg=eff,
            regime=regime,
            now_ts=b.t + 60.0,
            positions=[pos],
            lot_step=float(prof.volume_step),
            min_lot=float(prof.volume_min),
            min_stop_distance=float(prof.sl_plus_buffer),
            point_digits=int(prof.point_digits),
            live_bid=b.c,
            live_ask=b.c + spread,
        )
        for action in manage_actions(bot, ctx, pos):
            if action.kind == "close":
                outcome, why = "bot", action.reason
                break
            if action.kind == "partial_close":
                part = pos["volume"] * float(action.close_fraction or 0)
                pnl += book(exit_px, part)
                pos["volume"] = round(pos["volume"] - part, 8)
            if action.new_sl is not None:
                pos["stop_loss"] = action.new_sl
            if action.sl_state:
                pos["sl_state"] = action.sl_state
            if action.mark_partial:
                pos["partial_done"] = 1
        if outcome == "bot":
            break
    pnl += book(exit_px, pos["volume"])
    return (
        {
            "side": sig.side,
            "entry": sig.entry,
            "stopLoss": sig.stop_loss,
            "takeProfit": sig.take_profit,
            "exitPrice": exit_px,
            "outcome": outcome,
            "volume": vol,
            "rMultiple": round(pnl / (risk * vol * cs), 4),
            "pnlUsd": round(pnl, 4),
            "mfeR": round(best, 3),
            "maeR": round(worst, 3),
            "heldMinutes": j - start + 1,
            "reason": sig.reason,
            "exitReason": why,
        },
        j + 1,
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
    daily: list[dict[str, Any]] = []
    for t in trades:
        day = insights.wib_iso(t["openedAt"])[:10]
        if not daily or daily[-1]["day"] != day:
            daily.append({"day": day, "trades": 0, "pnlUsd": 0.0})
        daily[-1]["trades"] += 1
        daily[-1]["pnlUsd"] = round(daily[-1]["pnlUsd"] + t["pnlUsd"], 4)
    return {
        "trades": len(trades),
        "summary": {"n": len(trades), **s},
        "outcomes": {
            k: len([t for t in trades if t["outcome"] == k])
            for k in ("tp", "sl", "timeout", "bot", "open")
        },
        "skipReasonBreakdown": dict(sorted(skips.items(), key=lambda kv: -kv[1])),
        "daily": daily,
        "sample": trades[-50:],
        "durationOk": True,
        "generatedAt": (datetime.now(UTC) + timedelta(0)).isoformat(),
    }
