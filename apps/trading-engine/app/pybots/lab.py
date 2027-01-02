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
    from app.pybots.evaluate import Costs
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
    costs: Costs | None = None,
    every: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Every M1 close in ``lo..hi``. ``managed`` also runs the bot's own exit rules (BE+, trailing,
    partial, time stop); without it a trade ends at its first SL or TP. ``costs`` are taken off each
    trade, and ``every`` receives all trades, where the answer only holds the last ones."""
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
        if costs is not None:
            _charge(trade, costs, cs)
        trade["openedAt"] = datetime.fromtimestamp(now, UTC).isoformat()
        wib_open = datetime.fromtimestamp(now + 7 * 3600, UTC)
        mc_key, _ = _classify_market_condition(regime)
        vol_key, _ = _classify_volatility(regime)
        trade["marketCondition"] = mc_key
        trade["volatility"] = vol_key
        trade["session"] = regime.session or "OFF_HOURS"
        trade["hourWib"] = wib_open.hour
        trade["dayOfWeekWib"] = wib_open.weekday()
        trades.append(trade)
        closed_ts = m1[min(end_i, len(m1)) - 1].t + 60.0
        trade["closedAt"] = datetime.fromtimestamp(closed_ts, UTC).isoformat()
        closes.insert(0, {"side": sig.side, "exit": trade["outcome"], "ts": closed_ts})
        i = max(end_i, i + 1)
    if every is not None:
        every.extend(trades)
    return _summarise(trades, skips)


def _charge(trade: dict[str, Any], costs: Costs, cs: float) -> None:
    """Commission of the whole position, and the slippage of what was left when the stop was hit."""
    volume = float(trade["volume"])
    fees = costs.commission(volume)
    slip = 0.0
    if trade["outcome"] == "sl":
        # A bar that opened past the stop already filled worse than the stop.
        more = max(0.0, costs.stop_slippage - float(trade.get("gap") or 0.0))
        slip = more * float(trade.get("exitVolume") or volume) * cs
    gross = float(trade["pnlUsd"])
    risk = abs(float(trade["entry"]) - float(trade["stopLoss"])) * volume * cs
    trade["grossPnlUsd"] = gross
    trade["commissionUsd"] = round(fees, 4)
    trade["slippageUsd"] = round(slip, 4)
    trade["pnlUsd"] = round(gross - fees - slip, 4)
    if risk > 0:
        trade["rMultiple"] = round(float(trade["rMultiple"]) - (fees + slip) / risk, 4)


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
    outcome, exit_px, why, j, gap = "open", sig.entry, "", start, 0.0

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
            gap = (pos["stop_loss"] - exit_px) * d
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
            "exitVolume": pos["volume"],
            "gap": gap,
        },
        j + 1,
    )


_DAY_LABELS = ["Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu"]
_SESSION_LABELS = {
    "ASIA": "Asia",
    "LONDON": "London",
    "LONDON_NY_OVERLAP": "Overlap London-NY",
    "NEW_YORK": "New York",
    "OFF_HOURS": "Di luar sesi utama",
}
_MARKET_LABELS = {
    "squeeze": "Kompresi (Squeeze)",
    "trending_strong": "Trending kuat (ADX >= 25)",
    "trending_moderate": "Trending sedang (ADX 18-25)",
    "ranging": "Sideways / Ranging (ADX < 18)",
    "unknown": "Tidak terklasifikasi",
}
_VOLATILITY_LABELS = {
    "high": "Volatilitas tinggi",
    "normal": "Volatilitas normal",
    "low": "Volatilitas rendah",
    "unknown": "Tidak terklasifikasi",
}
_SIDE_LABELS = {"buy": "Buy", "sell": "Sell"}
_OUTCOME_LABELS = {
    "tp": "Kena TP",
    "sl": "Kena SL",
    "bot": "Ditutup bot",
    "timeout": "Batas waktu",
    "open": "Masih terbuka",
}


def _classify_market_condition(reg: RegimeSnapshot) -> tuple[str, str]:
    if reg.squeezeM15 is True:
        return "squeeze", _MARKET_LABELS["squeeze"]
    if reg.adxM15 is not None:
        if reg.adxM15 >= 25:
            return "trending_strong", _MARKET_LABELS["trending_strong"]
        if reg.adxM15 >= 18:
            return "trending_moderate", _MARKET_LABELS["trending_moderate"]
        return "ranging", _MARKET_LABELS["ranging"]
    return "unknown", _MARKET_LABELS["unknown"]


def _classify_volatility(reg: RegimeSnapshot) -> tuple[str, str]:
    ratio = reg.atrRatioM15 if reg.atrRatioM15 is not None else reg.atrRatioM5
    if ratio is None:
        return "unknown", _VOLATILITY_LABELS["unknown"]
    if ratio >= 1.3:
        return "high", _VOLATILITY_LABELS["high"]
    if ratio >= 0.75:
        return "normal", _VOLATILITY_LABELS["normal"]
    return "low", _VOLATILITY_LABELS["low"]


def _bucket_for(key: str, label: str, items: list[dict[str, Any]]) -> dict[str, Any]:
    nets = [float(t.get("pnlUsd", 0.0)) for t in items]
    rs = [float(t.get("rMultiple", 0.0)) for t in items]
    n = len(items)
    wins = len([x for x in nets if x > 0])
    losses = len([x for x in nets if x < 0])
    gross_win = sum(x for x in nets if x > 0)
    gross_loss = abs(sum(x for x in nets if x < 0))
    net_pnl = round(sum(nets), 2)
    return {
        "key": key,
        "label": label,
        "trades": n,
        "wins": wins,
        "losses": losses,
        "winRate": round(wins / n, 4) if n else None,
        "netPnlUsd": net_pnl,
        "avgPnlUsd": round(sum(nets) / n, 2) if n else None,
        "expectancyR": round(sum(rs) / n, 4) if n else None,
        "profitFactor": (
            round(gross_win / gross_loss, 4) if gross_win > 0 and gross_loss > 0 else None
        ),
        "sufficientSample": n >= 5,
    }


def _group_stats(
    trades: list[dict[str, Any]],
    key_fn: Callable[[dict[str, Any]], Any],
    label_fn: Callable[[Any], str],
    *,
    order: list[Any] | None = None,
) -> list[dict[str, Any]]:
    groups: dict[Any, list[dict[str, Any]]] = {}
    for t in trades:
        k = key_fn(t)
        groups.setdefault(k, []).append(t)
    keys = [k for k in order if k in groups] if order is not None else sorted(groups.keys())
    return [_bucket_for(str(k), label_fn(k), groups[k]) for k in keys]


def _pick_extreme(buckets: list[dict[str, Any]], *, best: bool) -> dict[str, Any] | None:
    if not buckets:
        return None
    usable = [b for b in buckets if b["trades"] >= 3]
    pool = usable if usable else buckets

    def score(b: dict[str, Any]) -> tuple[float, float, int]:
        wr = b["winRate"] if b["winRate"] is not None else 0.0
        pnl = b["netPnlUsd"]
        return (wr, pnl, b["trades"])

    chosen = max(pool, key=score) if best else min(pool, key=score)
    return {
        "key": chosen["key"],
        "label": chosen["label"],
        "trades": chosen["trades"],
        "winRate": chosen["winRate"],
        "netPnlUsd": chosen["netPnlUsd"],
        "expectancyR": chosen["expectancyR"],
        "lowSample": chosen["trades"] < 5,
    }


def _pct_text(wr: float | None) -> str:
    if wr is None:
        return "-"
    return f"{wr * 100:.0f}%"


def _analyse_replay(trades: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not trades:
        return None

    by_market = _group_stats(
        trades,
        lambda t: t.get("marketCondition") or "unknown",
        lambda k: _MARKET_LABELS.get(str(k), str(k)),
        order=["trending_strong", "trending_moderate", "ranging", "squeeze", "unknown"],
    )
    by_volatility = _group_stats(
        trades,
        lambda t: t.get("volatility") or "unknown",
        lambda k: _VOLATILITY_LABELS.get(str(k), str(k)),
        order=["low", "normal", "high", "unknown"],
    )
    by_session = _group_stats(
        trades,
        lambda t: t.get("session") or "OFF_HOURS",
        lambda k: _SESSION_LABELS.get(str(k), str(k)),
        order=["ASIA", "LONDON", "LONDON_NY_OVERLAP", "NEW_YORK", "OFF_HOURS"],
    )
    by_day = _group_stats(
        trades,
        lambda t: int(t.get("dayOfWeekWib", 0)),
        lambda k: _DAY_LABELS[int(k)] if 0 <= int(k) < 7 else str(k),
        order=list(range(7)),
    )
    by_hour = _group_stats(
        trades,
        lambda t: int(t.get("hourWib", 0)),
        lambda k: f"{int(k):02d}:00",
        order=list(range(24)),
    )
    by_side = _group_stats(
        trades,
        lambda t: str(t.get("side") or "buy"),
        lambda k: _SIDE_LABELS.get(str(k), str(k)),
        order=["buy", "sell"],
    )
    by_outcome = _group_stats(
        trades,
        lambda t: str(t.get("outcome") or "open"),
        lambda k: _OUTCOME_LABELS.get(str(k), str(k)),
        order=["tp", "bot", "sl", "timeout", "open"],
    )

    mins = [int(t.get("heldMinutes", 0)) for t in trades]
    win_mins = [int(t.get("heldMinutes", 0)) for t in trades if float(t.get("pnlUsd", 0)) > 0]
    loss_mins = [int(t.get("heldMinutes", 0)) for t in trades if float(t.get("pnlUsd", 0)) < 0]
    mfes = [float(t.get("mfeR", 0.0)) for t in trades]
    maes = [float(t.get("maeR", 0.0)) for t in trades]

    max_win = max_loss = cur_win = cur_loss = 0
    for t in trades:
        p = float(t.get("pnlUsd", 0.0))
        if p > 0:
            cur_win += 1
            cur_loss = 0
            max_win = max(max_win, cur_win)
        elif p < 0:
            cur_loss += 1
            cur_win = 0
            max_loss = max(max_loss, cur_loss)
        else:
            cur_win = 0
            cur_loss = 0

    best_market = _pick_extreme(by_market, best=True)
    worst_market = _pick_extreme(by_market, best=False) if len(by_market) > 1 else None
    best_vol = _pick_extreme(by_volatility, best=True)
    best_session = _pick_extreme(by_session, best=True)
    best_day = _pick_extreme(by_day, best=True)
    worst_day = _pick_extreme(by_day, best=False) if len(by_day) > 1 else None
    best_side = _pick_extreme(by_side, best=True)

    pos_hours = [b for b in by_hour if (b["winRate"] or 0) > 0]
    hour_pool = [b for b in pos_hours if b["trades"] >= 2] or pos_hours
    hour_pool.sort(key=lambda b: (b["winRate"] or 0.0, b["netPnlUsd"], b["trades"]), reverse=True)
    best_hours = [
        {
            "key": b["key"],
            "label": b["label"],
            "trades": b["trades"],
            "winRate": b["winRate"],
            "netPnlUsd": b["netPnlUsd"],
            "expectancyR": b["expectancyR"],
            "lowSample": b["trades"] < 5,
        }
        for b in hour_pool[:3]
    ]

    notes: list[str] = []
    if best_market:
        tag = " (sampel kecil)" if best_market["lowSample"] else ""
        notes.append(
            f"Kondisi market terbaik: {best_market['label']} "
            f"dengan win rate {_pct_text(best_market['winRate'])} "
            f"dari {best_market['trades']} trade{tag}."
        )
    if worst_market and worst_market["key"] != (best_market or {}).get("key"):
        notes.append(
            f"Kondisi market terlemah: {worst_market['label']} "
            f"dengan win rate {_pct_text(worst_market['winRate'])} "
            f"dari {worst_market['trades']} trade."
        )
    if best_session:
        notes.append(
            f"Sesi terkuat: {best_session['label']} ({_pct_text(best_session['winRate'])}, "
            f"{best_session['trades']} trade, PnL {best_session['netPnlUsd']:+.2f})."
        )
    if best_day:
        notes.append(
            f"Hari terbaik (WIB): {best_day['label']} "
            f"({_pct_text(best_day['winRate'])}, {best_day['trades']} trade)."
        )
    if best_hours:
        hrs = ", ".join(h["label"] for h in best_hours)
        notes.append(f"Jam paling produktif (WIB): {hrs}.")
    if best_side and len(by_side) > 1:
        notes.append(
            f"Arah dominan: {best_side['label']} "
            f"({_pct_text(best_side['winRate'])}, {best_side['trades']} trade)."
        )
    if len(trades) < 20:
        notes.append(
            f"Total hanya {len(trades)} trade. "
            "Tambah rentang hari atau instrumen lain sebelum menjadikannya patokan."
        )

    return {
        "byMarketCondition": by_market,
        "byVolatility": by_volatility,
        "bySession": by_session,
        "byDayOfWeek": by_day,
        "byHourWib": by_hour,
        "bySide": by_side,
        "byOutcome": by_outcome,
        "holding": {
            "avgMinutes": round(sum(mins) / len(mins), 1) if mins else 0.0,
            "avgWinMinutes": round(sum(win_mins) / len(win_mins), 1) if win_mins else None,
            "avgLossMinutes": round(sum(loss_mins) / len(loss_mins), 1) if loss_mins else None,
            "avgMfeR": round(sum(mfes) / len(mfes), 3) if mfes else 0.0,
            "avgMaeR": round(sum(maes) / len(maes), 3) if maes else 0.0,
            "maxWinStreak": max_win,
            "maxLossStreak": max_loss,
        },
        "highlights": {
            "bestMarketCondition": best_market,
            "worstMarketCondition": worst_market,
            "bestVolatility": best_vol,
            "bestSession": best_session,
            "bestDayOfWeek": best_day,
            "worstDayOfWeek": worst_day,
            "bestHoursWib": best_hours,
            "bestSide": best_side,
            "notes": notes,
        },
    }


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
        "analytics": _analyse_replay(trades),
        "sample": trades[-50:],
        "durationOk": True,
        "generatedAt": (datetime.now(UTC) + timedelta(0)).isoformat(),
    }
