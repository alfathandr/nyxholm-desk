"""Pure decision logic of the three Python bots.

``evaluate_entry`` returns an ``EntrySignal`` or a ``Skip``; ``manage_position`` returns the
actions for one open position. No I/O: the orchestrator gathers data, enforces gates that are
common to all bots (stale quote, market hours, session, spread spike, sub-limits, conflicts) and
executes the result through the ExecutionBridge.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from app.pybots import indicators as ind
from app.pybots.config import EffectiveConfig
from app.pybots.indicators import Bar
from app.pybots.regime import RegimeSnapshot


@dataclass(frozen=True)
class Skip:
    reason: str
    detail: str = ""
    payload: dict[str, Any] | None = None


@dataclass(frozen=True)
class EntrySignal:
    side: str  # buy | sell
    entry: float  # reference entry (ask for buy, bid for sell)
    stop_loss: float
    take_profit: float | None
    reason: str
    bar_ts: int
    layer: int = 1
    size_ratio: float = 1.0
    risk_scale: float = 1.0  # multiplies riskPerTradeUsd (e.g. counter-trend entries)
    pyramid_group_id: str | None = None
    parent_position_id: str | None = None
    base_volume: float | None = None  # layer-2 size base (layer-1 initial volume)
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def risk_distance(self) -> float:
        return abs(self.entry - self.stop_loss)

    @property
    def rr(self) -> float | None:
        if self.take_profit is None or self.risk_distance <= 0:
            return None
        return abs(self.take_profit - self.entry) / self.risk_distance


def reverse_signal(sig: EntrySignal, spread: float | None) -> EntrySignal:
    """Mirror an entry signal: opposite side, same SL and TP distances from the new entry.

    Entry reference moves from ask to bid (or back) by the spread. Layer-2 pyramid adds are never
    reversed by callers; the stop loss stays mandatory.
    """
    from dataclasses import replace

    sp = float(spread or 0.0)
    buy = sig.side == "buy"
    entry = sig.entry - sp if buy else sig.entry + sp
    sl_dist = abs(sig.entry - sig.stop_loss)
    tp_dist = abs(sig.take_profit - sig.entry) if sig.take_profit is not None else None
    sign = 1 if not buy else -1  # new side is the opposite of the original
    sl = entry - sign * sl_dist
    tp = entry + sign * tp_dist if tp_dist is not None else None
    meta = dict(sig.meta)
    meta.update({"reversed": True, "originalSide": sig.side})
    return replace(
        sig,
        side="sell" if buy else "buy",
        entry=entry,
        stop_loss=sl,
        take_profit=tp,
        reason=f"[REVERSE] {sig.reason}",
        meta=meta,
    )


@dataclass(frozen=True)
class ManageAction:
    kind: str  # modify_sl | close | partial_close
    reason: str
    event_type: str  # SLTP_MODIFIED | TIME_STOP_EXIT | PARTIAL_CLOSE | POSITION_CLOSED
    new_sl: float | None = None
    close_fraction: float | None = None  # partial_close only
    sl_state: str | None = None
    mark_partial: bool = False


@dataclass
class StrategyContext:
    instrument: str
    cfg: EffectiveConfig
    regime: RegimeSnapshot
    now_ts: float
    positions: list[dict[str, Any]]  # this bot's open rows on this instrument
    tick_mids: list[float] = field(default_factory=list)  # bot-specific tick window
    lot_step: float = 0.01
    min_lot: float = 0.01
    # Minimal SL distance from the market the broker accepts (price units); 0 = spread only.
    min_stop_distance: float = 0.0
    point_digits: int = 5
    # Fresh quote for position management; overrides the (up to 2s cached) regime quote.
    live_bid: float | None = None
    live_ask: float | None = None
    # Closed trades of this bot and instrument, newest first: {side, exit, ts}. Only filled when
    # a filter needs it (mm_hunter directionCooldown).
    recent_closes: list[dict[str, Any]] = field(default_factory=list)

    @property
    def bid(self) -> float:
        if self.live_bid is not None:
            return float(self.live_bid)
        return float(self.regime.bid or 0.0)

    @property
    def ask(self) -> float:
        if self.live_ask is not None:
            return float(self.live_ask)
        return float(self.regime.ask or 0.0)

    @property
    def spread(self) -> float:
        if self.live_bid is not None and self.live_ask is not None:
            return max(float(self.live_ask) - float(self.live_bid), 0.0)
        return float(self.regime.spreadPrice or 0.0)

    def bars(self, tf: str) -> list[Bar]:
        return self.regime.bars.get(tf, [])


def _fmt(v: float | None, nd: int = 2) -> str:
    return "n/a" if v is None else f"{v:.{nd}f}"


def _friction(ctx: StrategyContext, tp_distance: float) -> Skip | None:
    mult = ctx.cfg.filters.minTpToSpreadMultiplier
    if ctx.spread > 0 and tp_distance < mult * ctx.spread:
        return Skip(
            "BLOCKED_SPREAD_RATIO",
            f"jarak TP {tp_distance:.5g} < {mult}x spread {ctx.spread:.5g}",
        )
    return None


# ---------------------------------------------------------------------------------------------
# MM Hunter
# ---------------------------------------------------------------------------------------------


def mm_hunter_entry(ctx: StrategyContext) -> EntrySignal | Skip:
    s = ctx.cfg.strategy
    rg = ctx.regime
    m5 = ctx.bars("M5")
    if rg.adxM15 is None or rg.vrM5 is None or rg.atrM5 is None or len(m5) < s.lookbackBars + 2:
        return Skip("BLOCKED_NO_DATA", "ADX M15 / VR M5 / ATR M5 belum cukup data")
    if rg.adxM15 > s.maxAdx:
        return Skip("BLOCKED_HOSTILE_REGIME", f"ADX M15 {rg.adxM15:.1f} > {s.maxAdx}")
    if rg.vrM5 > s.maxVarianceRatio:
        return Skip("BLOCKED_HOSTILE_REGIME", f"VR M5 {rg.vrM5:.2f} > {s.maxVarianceRatio}")
    atr5 = rg.atrM5
    swing_hi, swing_lo = ind.swing_levels(m5, s.lookbackBars)
    if swing_hi is None or swing_lo is None:
        return Skip("BLOCKED_NO_DATA", "swing M5 belum terbentuk")
    # With confirmation on, the sweep is the candle before last and m5[-1] must confirm it.
    cc = s.confirmationCandle
    bars = m5[:-1] if cc.enabled else m5
    if cc.enabled:
        swing_hi, swing_lo = ind.swing_levels(bars, s.lookbackBars)
        if swing_hi is None or swing_lo is None:
            return Skip("BLOCKED_NO_DATA", "swing M5 belum terbentuk")
    last = bars[-1]
    rng = max(last.range, ind.EPS)
    z = rg.vwapZM5
    imb = rg.tickImbalance15s

    side: str | None = None
    extreme = 0.0
    why = ""
    sweep_up = last.h - swing_hi
    sweep_dn = swing_lo - last.l
    if s.minSweepAtr * atr5 <= sweep_up <= s.maxSweepAtr * atr5 and last.c < swing_hi:
        wick = last.upper_wick / rng
        flow = z is not None and z >= s.minVwapZScore and (imb is None or imb < 0)
        if wick >= s.minWickRatio or flow:
            side, extreme = "sell", last.h
            why = (
                f"M5 bearish sweep di atas {swing_hi:.5g} (+{sweep_up / atr5:.2f} ATR) + "
                f"wick {wick:.2f} + VWAP z={_fmt(z)}"
            )
    if (
        side is None
        and s.minSweepAtr * atr5 <= sweep_dn <= s.maxSweepAtr * atr5
        and last.c > swing_lo
    ):
        wick = last.lower_wick / rng
        flow = z is not None and z <= -s.minVwapZScore and (imb is None or imb > 0)
        if wick >= s.minWickRatio or flow:
            side, extreme = "buy", last.l
            why = (
                f"M5 bullish sweep di bawah {swing_lo:.5g} (-{sweep_dn / atr5:.2f} ATR) + "
                f"wick {wick:.2f} + VWAP z={_fmt(z)}"
            )
    if side is None:
        if sweep_up > s.maxSweepAtr * atr5 or sweep_dn > s.maxSweepAtr * atr5:
            return Skip("NO_SETUP", "tembusan terlalu besar (breakout / berita), bukan sweep")
        return Skip("NO_SETUP", "tidak ada sweep + rejeksi pada candle M5 terakhir")

    bar_ts = last.t
    if cc.enabled:
        conf = m5[-1]
        if side == "sell":
            level = min(last.o, last.c) if cc.level == "body" else last.l
            confirmed = conf.c < level and conf.h <= extreme
        else:
            level = max(last.o, last.c) if cc.level == "body" else last.h
            confirmed = conf.c > level and conf.l >= extreme
        if not confirmed:
            return Skip("NO_SETUP", f"sweep {side} belum terkonfirmasi candle berikutnya")
        bar_ts = conf.t
        why += f" + konfirmasi close {conf.c:.5g}"
    final = side
    if s.reverseSignal:
        final = "buy" if side == "sell" else "sell"
    blocked = _htf_opposes(ctx, final) or _direction_cooldown(ctx, final)
    if blocked is not None:
        return blocked

    entry = ctx.ask if side == "buy" else ctx.bid
    d = 1 if side == "buy" else -1
    sl = extreme - d * s.slBufferAtr * atr5
    min_sl = s.minSlSpreadMultiplier * ctx.spread
    if (entry - sl) * d < min_sl:
        sl = entry - d * min_sl
    if (entry - sl) * d <= 0:
        return Skip("NO_SETUP", "SL berada di sisi yang salah dari entry")
    if s.targetMode == "vwap":
        tp = rg.vwap
    elif s.targetMode == "mid_range":
        tp = (swing_hi + swing_lo) / 2.0
    else:
        tp = entry + d * s.tpAtrMultiple * atr5
    if tp is None or (tp - entry) * d <= 0:
        return Skip("NO_SETUP", f"target {s.targetMode} berada di belakang entry")
    tp_dist = abs(tp - entry)
    fr = _friction(ctx, tp_dist)
    if fr is not None:
        return fr
    rr = tp_dist / abs(entry - sl)
    if rr < s.minRr:
        return Skip("NO_SETUP", f"R:R {rr:.2f} < {s.minRr}")
    return EntrySignal(
        side,
        entry,
        sl,
        tp,
        why + f", R:R {rr:.2f}",
        bar_ts,
        meta={"swingHigh": swing_hi, "swingLow": swing_lo, "sweepExtreme": extreme},
    )


def _htf_opposes(ctx: StrategyContext, side: str) -> Skip | None:
    f = ctx.cfg.strategy.requireHtfNonOpposing
    if not f.enabled:
        return None
    bars = ctx.bars(f.timeframe)
    closes = [b.c for b in bars]
    series = ind.ema_series(closes, f.emaPeriod)
    adx = ind.adx(bars)
    if len(series) < 3 or adx is None:
        return Skip("BLOCKED_NO_DATA", f"data {f.timeframe} belum cukup untuk filter HTF")
    d = 1 if side == "buy" else -1
    against = (closes[-1] - series[-1]) * d < 0 and (series[-1] - series[-3]) * d < 0
    if against and adx >= f.minAdx:
        return Skip(
            "BLOCKED_HTF_OPPOSING",
            f"{side} melawan tren {f.timeframe} (EMA{f.emaPeriod}, ADX {adx:.1f} >= {f.minAdx})",
        )
    return None


def _direction_cooldown(ctx: StrategyContext, side: str) -> Skip | None:
    s = ctx.cfg.strategy
    f = s.directionCooldown
    if not f.enabled:
        return None
    same = [c for c in ctx.recent_closes if c["side"] == side]
    streak = 0
    for c in same:
        if c["exit"] != "sl":
            break
        streak += 1
    if streak < f.afterLosses:
        return None
    since = float(same[0]["ts"])
    if ctx.now_ts - since >= f.blockBars * 300:
        return None
    if f.releaseOnStructureChange:
        m5 = ctx.bars("M5")
        before = [b for b in m5 if b.t + 300 <= since][-s.lookbackBars :]
        after = [b for b in m5 if b.t >= since]
        if before:
            if side == "sell" and any(b.c < min(x.l for x in before) for b in after):
                return None
            if side == "buy" and any(b.c > max(x.h for x in before) for b in after):
                return None
    return Skip(
        "BLOCKED_DIRECTION_COOLDOWN",
        f"{streak}x SL {side} beruntun: arah {side} dijeda maks {f.blockBars} candle M5",
    )


def _trend_against(bars: list[Bar], side: str, period: int = 20) -> bool:
    closes = [b.c for b in bars]
    series = ind.ema_series(closes, period)
    if len(series) < 3:
        return False
    falling = series[-1] < series[-3]
    if side == "buy":
        return closes[-1] < series[-1] and falling
    return closes[-1] > series[-1] and not falling


def mm_hunter_manage(ctx: StrategyContext, pos: dict[str, Any]) -> list[ManageAction]:
    s = ctx.cfg.strategy
    r = r_multiple(pos, ctx)
    held_bars = (ctx.now_ts - _ts(pos["opened_at"])) / 300.0
    if held_bars >= s.maxHoldBarsM5 and abs(r) < s.stagnantBandR:
        return [
            ManageAction(
                "close",
                f"time-decay: {held_bars:.0f} bar M5 tanpa target, R={r:.2f}",
                "TIME_STOP_EXIT",
            )
        ]
    adx = ctx.regime.adxM15
    if (
        adx is not None
        and adx >= s.abortAdxThreshold
        and _trend_against(ctx.bars("M15"), pos["side"])
    ):
        if r > 0:
            be = be_plus_price(pos, ctx, 0.5)
            if improves(pos, be) and sl_safe(pos, be, ctx):
                return [
                    ManageAction(
                        "modify_sl",
                        f"informed-flow ADX {adx:.1f}: kunci BE+",
                        "SLTP_MODIFIED",
                        new_sl=be,
                        sl_state="be_plus",
                    )
                ]
        else:
            return [ManageAction("close", f"informed-flow abort ADX {adx:.1f}", "POSITION_CLOSED")]
    if s.trailingEnabled and not ctx.cfg.management.trailEnabled:
        return _armed_trailing(ctx, pos, *_tp_progress(ctx, pos)) or []
    return []


def _tp_progress(ctx: StrategyContext, pos: dict[str, Any]) -> tuple[float, float, float]:
    """(share of the TP distance reached, TP distance, price the position would close at)."""
    open_p = float(pos["open_price"])
    tp = _rule_tp(pos)
    d = 1 if pos["side"] == "buy" else -1
    mark = ctx.bid if d > 0 else ctx.ask
    tp_dist = abs(tp - open_p) if tp else abs(open_p - float(pos["initial_sl"])) * 1.25
    return (mark - open_p) * d / max(tp_dist, ind.EPS), tp_dist, mark


# ---------------------------------------------------------------------------------------------
# Hyper Scalper
# ---------------------------------------------------------------------------------------------


def _sign(x: float) -> int:
    return 1 if x > 0 else -1 if x < 0 else 0


def htf_direction(bars: list[Bar], method: str, min_body: float, n: int) -> int:
    """Direction of the higher timeframe: +1 up, -1 down, 0 neutral/unknown (closed bars only)."""
    if not bars:
        return 0
    if method == "ema_slope":
        series = ind.ema_series([b.c for b in bars], 9)
        return _sign(series[-1] - series[-2]) if len(series) >= 2 else 0
    if method == "candle_body_majority":
        total = 0
        for b in bars[-n:]:
            if ind.body_ratio(b) >= min_body:
                total += _sign(b.c - b.o)
        return _sign(total)
    last = bars[-1]  # last_closed_candle
    return _sign(last.c - last.o) if ind.body_ratio(last) >= min_body else 0


def hs_alignment(ctx: StrategyContext, d: int) -> dict[str, Any]:
    """M5/M15 vs M1 direction relative to the signal side ``d`` (+1 buy, -1 sell)."""
    s = ctx.cfg.strategy
    htf = htf_direction(
        ctx.bars(s.htfAlignmentTimeframe),
        s.htfDirectionMethod,
        s.htfMinBodyRatio,
        s.htfMajorityBars,
    )
    m1 = ctx.bars("M1")
    m1d = _sign(m1[-1].c - m1[-1].o) if m1 else 0
    names = {1: "up", -1: "down", 0: "neutral"}
    aligned = htf == d and m1d == d
    return {
        "htfTimeframe": s.htfAlignmentTimeframe,
        "htfMethod": s.htfDirectionMethod,
        "m5Direction": names[htf] if s.htfAlignmentTimeframe == "M5" else None,
        "htfDirection": names[htf],
        "m1Direction": names[m1d],
        "signalSide": "buy" if d > 0 else "sell",
        "mode": s.htfAlignmentMode,
        "alignmentResult": "aligned" if aligned else "not_aligned",
    }


def hyper_scalper_entry(ctx: StrategyContext) -> EntrySignal | Skip:
    s = ctx.cfg.strategy
    rg = ctx.regime
    m1, m5 = ctx.bars("M1"), ctx.bars("M5")
    if not rg.liveFeed:
        return Skip("BLOCKED_NO_DATA", "scalper butuh stream tick live (instrumen aktif)")
    if rg.atrM1 is None or len(m5) < 25 or len(m1) < 15:
        return Skip("BLOCKED_NO_DATA", "ATR M1 / EMA M5 belum cukup data")
    # Spread gate first: the scalper only lives where its ATR-sized TP beats the spread.
    tp_atr = s.tpAtrMultiplier * rg.atrM1
    fr = _friction(ctx, tp_atr)
    if fr is not None:
        return fr
    imb, count = ind.signed_tick_imbalance(ctx.tick_mids)
    if count < s.minTicksInWindow:
        return Skip("NO_SETUP", f"tick {count} < {s.minTicksInWindow} dalam {s.tickWindowSec}s")
    closes5 = [b.c for b in m5]
    e9 = ind.ema_series(closes5, 9)
    e21 = ind.ema(closes5, 21)
    if len(e9) < 2 or e21 is None:
        return Skip("BLOCKED_NO_DATA", "EMA M5 belum cukup data")
    mid = (ctx.bid + ctx.ask) / 2.0
    bias = None
    if mid > e9[-1] and mid > e21 and e9[-1] > e9[-2]:
        bias = "buy"
    elif mid < e9[-1] and mid < e21 and e9[-1] < e9[-2]:
        bias = "sell"
    if bias is None:
        return Skip("NO_SETUP", "bias M5 netral")
    d = 1 if bias == "buy" else -1
    if imb * d < s.minTickImbalance:
        return Skip("NO_SETUP", f"tick imbalance {imb:+.2f} belum searah bias {bias}")
    last = m1[-1]
    if (last.c - last.o) * d <= 0:
        return Skip("NO_SETUP", "candle M1 tidak searah bias")
    br = ind.body_ratio(last)
    if br < s.minBodyRatio:
        return Skip("NO_SETUP", f"body ratio {br:.2f} < {s.minBodyRatio}")
    atr1 = rg.atrM1
    rex = last.range / max(atr1, ind.EPS)
    if not s.minRangeExpansionAtr <= rex <= s.maxRangeExpansionAtr:
        return Skip(
            "NO_SETUP",
            f"range expansion {rex:.2f} di luar {s.minRangeExpansionAtr}-{s.maxRangeExpansionAtr}",
        )
    e9m1 = ind.ema([b.c for b in m1], 9)
    if e9m1 is not None and abs(mid - e9m1) > s.maxEmaExtensionAtr * atr1:
        return Skip("NO_SETUP", f"anti-chase: {abs(mid - e9m1) / atr1:.2f} ATR dari EMA9 M1")
    align: dict[str, Any] | None = None
    risk_scale = 1.0
    if s.requireHtfAlignment and s.htfAlignmentMode != "off":
        align = hs_alignment(ctx, d)
        if align["alignmentResult"] != "aligned":
            c = s.counterTrendOverride
            why = (
                f"M5/M1 tidak searah (HTF {align['htfDirection']}, M1 {align['m1Direction']}, "
                f"sinyal {bias})"
            )
            if s.htfAlignmentMode == "strict":
                return Skip("NO_HTF_ALIGNMENT", why, align)
            fails = []
            if imb * d < c.minTickImbalance:
                fails.append(f"imbalance {imb:+.2f} < {c.minTickImbalance}")
            if rex < c.minRangeExpansionAtr:
                fails.append(f"range {rex:.2f} < {c.minRangeExpansionAtr} ATR")
            if br < c.minBodyRatio:
                fails.append(f"body {br:.2f} < {c.minBodyRatio}")
            if fails:
                return Skip(
                    "NO_HTF_ALIGNMENT",
                    f"{why}; syarat counter-trend belum terpenuhi: {', '.join(fails)}",
                    {**align, "counterTrendFailed": fails},
                )
            tp_atr *= c.tpMultiplierScale
            fr = _friction(ctx, tp_atr)
            if fr is not None:
                return Skip(
                    fr.reason, f"counter-trend: {fr.detail}", {**align, "counterTrend": True}
                )
            risk_scale = c.riskScale
            align = {**align, "counterTrend": True}
    entry = ctx.ask if bias == "buy" else ctx.bid
    sl_dist = max(s.slAtrMultiplier * atr1, s.minSlSpreadMultiplier * ctx.spread)
    sl = entry - d * sl_dist
    tp = entry + d * tp_atr
    meta: dict[str, Any] = {"tickImbalance": imb, "ticks": count, "tpDistance": tp_atr}
    if align is not None:
        meta["alignment"] = align
    return EntrySignal(
        bias,
        entry,
        sl,
        tp,
        f"M1 burst {bias.upper()} imbalance {imb:+.2f} ({count} tick), body {br:.2f}, "
        f"range {rex:.2f} ATR, bias M5 EMA9/21",
        last.t,
        risk_scale=risk_scale,
        meta=meta,
    )


def hyper_scalper_manage(ctx: StrategyContext, pos: dict[str, Any]) -> list[ManageAction]:
    s = ctx.cfg.strategy
    held = ctx.now_ts - _ts(pos["opened_at"])
    progress, tp_dist, mark = _tp_progress(ctx, pos)
    locked = pos.get("sl_state") in ("be_plus", "trailing")
    if held >= s.hardTimeStopSec and not (locked and progress >= s.beTriggerTpRatio):
        return [
            ManageAction(
                "close", f"hard time-stop {held:.0f}s (progres {progress:.2f} TP)", "TIME_STOP_EXIT"
            )
        ]
    if held >= s.softTimeStopSec and progress < s.softTimeStopMinTpRatio and not locked:
        return [
            ManageAction(
                "close",
                f"soft time-stop {held:.0f}s: momentum gagal (progres {progress:.2f} TP)",
                "TIME_STOP_EXIT",
            )
        ]
    trail = _armed_trailing(ctx, pos, progress, tp_dist, mark)
    if trail is not None:
        return trail
    if not locked and progress >= s.beTriggerTpRatio:
        be = be_plus_price(pos, ctx, s.beBufferSpreadMultiplier)
        if improves(pos, be) and sl_safe(pos, be, ctx):
            return [
                ManageAction(
                    "modify_sl",
                    f"fast profit lock BE+ pada {progress:.2f} TP",
                    "SLTP_MODIFIED",
                    new_sl=be,
                    sl_state="be_plus",
                )
            ]
    return []


def _armed_trailing(
    ctx: StrategyContext,
    pos: dict[str, Any],
    progress: float,
    tp_dist: float,
    mark: float,
) -> list[ManageAction] | None:
    """Armed Trailing Profit Lock (Hyper Scalper and MM Hunter).

    Arms once floating profit reaches ``trailingArmTpRatio`` of the TP distance (or the row is
    already ``trailing``). While armed the SL is ratcheted to lock at least
    ``trailingLockRatio * peakProfit`` from entry, never moves back, and stays at least the
    broker stop distance (max(min_stop_distance, spread)) from the market. Returns ``None`` when
    not armed so the BE+ rule can still run; ``[]`` when armed but there is nothing to move.
    """
    s = ctx.cfg.strategy
    armed = pos.get("sl_state") == "trailing"
    if not armed and progress < s.trailingArmTpRatio:
        return None
    d = 1 if pos["side"] == "buy" else -1
    open_p = float(pos["open_price"])
    best = pos.get("best_price")
    if best is None:
        peak_px = mark
    else:
        peak_px = max(float(best), mark) if d > 0 else min(float(best), mark)
    peak = (peak_px - open_p) * d
    if peak <= 0:
        return [] if armed else None
    lock_px = open_p + d * s.trailingLockRatio * peak
    stop_room = max(ctx.min_stop_distance, ctx.spread)
    limit = mark - d * stop_room
    new_sl = min(lock_px, limit) if d > 0 else max(lock_px, limit)
    # round away from the market so formatting can never push the SL inside the stop level
    q = 10**ctx.point_digits
    new_sl = (math.floor(new_sl * q) if d > 0 else math.ceil(new_sl * q)) / q
    if not improves(pos, new_sl) or not sl_safe(pos, new_sl, ctx):
        return [] if armed else None
    cur = pos.get("stop_loss")
    step = s.trailingMinStepSpreadMultiplier * ctx.spread
    if armed and cur is not None and (new_sl - float(cur)) * d < step:
        return []
    locked_usd_ratio = (new_sl - open_p) * d / max(tp_dist, ind.EPS)
    verb = "aktif" if not armed else "geser"
    return [
        ManageAction(
            "modify_sl",
            f"armed trailing {verb}: progres {progress:.2f} TP, peak {peak:.5g}, "
            f"kunci {s.trailingLockRatio:.0%} peak -> SL {new_sl:.{ctx.point_digits}f} "
            f"({locked_usd_ratio:.2f} TP terkunci)",
            "SLTP_MODIFIED",
            new_sl=new_sl,
            sl_state="trailing",
        )
    ]


# ---------------------------------------------------------------------------------------------
# Trend Runner
# ---------------------------------------------------------------------------------------------


def _had_squeeze(m15: list[Bar], lookback: int, atr_ratio_max: float) -> bool:
    for k in range(1, lookback + 1):
        prefix = m15[:-k]
        if len(prefix) < 40:
            break
        sq = ind.squeeze_on(prefix)
        ar = ind.atr_ratio(prefix)
        if sq or (ar is not None and ar < atr_ratio_max):
            return True
    return False


def _h1_room(h1: list[Bar], side: str, price: float) -> float | None:
    """Distance to the nearest H1 structure (swing extreme of the last 48 bars) in trade "
    "direction."""
    window = h1[-48:]
    if side == "buy":
        above = [b.h for b in window if b.h > price]
        return (min(above) - price) if above else None
    below = [b.l for b in window if b.l < price]
    return (price - max(below)) if below else None


def trend_runner_entry(ctx: StrategyContext) -> EntrySignal | Skip:
    s = ctx.cfg.strategy
    rg = ctx.regime
    m15, h1 = ctx.bars("M15"), ctx.bars("H1")
    if (
        rg.atrM15 is None
        or rg.atrRatioM15 is None
        or rg.vrM15 is None
        or len(m15) < s.donchianPeriod + 45
    ):
        return Skip("BLOCKED_NO_DATA", "ATR/VR M15 atau Donchian belum cukup data")
    if rg.atrRatioM15 < s.breakoutAtrRatioMin:
        return Skip(
            "BLOCKED_HOSTILE_REGIME",
            f"ATR ratio {rg.atrRatioM15:.2f} < {s.breakoutAtrRatioMin} (belum ekspansi)",
        )
    if rg.vrM15 < s.minVarianceRatio:
        return Skip("BLOCKED_HOSTILE_REGIME", f"VR M15 {rg.vrM15:.2f} < {s.minVarianceRatio}")
    if not _had_squeeze(m15, s.squeezeLookbackBars, s.squeezeAtrRatioMax):
        return Skip("NO_SETUP", "tidak ada kompresi volatilitas sebelum breakout")
    dc = ind.donchian(m15, s.donchianPeriod)
    if dc is None:
        return Skip("BLOCKED_NO_DATA", "Donchian belum cukup data")
    lo, hi = dc
    last = m15[-1]
    c = ind.clv(last)
    atr15 = rg.atrM15
    side: str | None = None
    level = 0.0
    if last.c > hi and c >= s.minClv:
        side, level = "buy", hi
    elif last.c < lo and c <= -s.minClv:
        side, level = "sell", lo
    if side is None:
        return Skip("NO_SETUP", "belum ada close M15 menembus Donchian dengan CLV kuat")
    d = 1 if side == "buy" else -1
    ext = (last.c - level) * d
    if ext > s.maxBreakoutExtensionAtr * atr15:
        return Skip("NO_SETUP", f"anti-chase: breakout {ext / atr15:.2f} ATR dari level")
    h1_ema = ind.ema([b.c for b in h1], s.h1EmaPeriod) if h1 else None
    h1_aligned = h1_ema is None or (last.c - h1_ema) * d > 0
    entry = ctx.ask if side == "buy" else ctx.bid
    room = _h1_room(h1, side, entry) if h1 else None
    if room is not None and room < s.minRoomAtr * atr15:
        return Skip("NO_SETUP", f"ruang ke struktur H1 {room / atr15:.2f} ATR < {s.minRoomAtr}")
    sl_dist = max(s.slAtrMultiplier * atr15, 3.0 * ctx.spread)
    sl = entry - d * sl_dist
    tp = entry + d * s.tpAtrMultiplier * atr15
    fr = _friction(ctx, abs(tp - entry))
    if fr is not None:
        return fr
    return EntrySignal(
        side,
        entry,
        sl,
        tp,
        f"Squeeze breakout M15 {side.upper()} Donchian {level:.5g}, CLV {c:+.2f}, "
        f"ATR ratio {rg.atrRatioM15:.2f}, VR {rg.vrM15:.2f}, H1 EMA{s.h1EmaPeriod} "
        f"{'searah' if h1_aligned else 'berlawanan (Donchian break)'}",
        last.t,
        meta={"donchianLevel": level, "clv": c, "h1Aligned": h1_aligned},
    )


def trend_runner_pyramid(ctx: StrategyContext) -> EntrySignal | Skip:
    s = ctx.cfg.strategy
    if not s.enablePyramiding:
        return Skip("NO_SETUP", "pyramiding nonaktif")
    layer1 = [p for p in ctx.positions if int(p.get("pyramid_layer") or 1) == 1]
    for p in layer1:
        group = p.get("pyramid_group_id") or p["id"]
        if any(
            q.get("pyramid_group_id") == group and int(q.get("pyramid_layer") or 1) >= 2
            for q in ctx.positions
        ):
            continue
        if not is_risk_free(p, ctx):
            return Skip("NO_SETUP", "pyramid diblok: layer-1 belum SL+ (risk-free)")
        r = r_multiple(p, ctx)
        if r < s.pyramidMinProfitR:
            return Skip("NO_SETUP", f"pyramid: profit layer-1 {r:.2f}R < {s.pyramidMinProfitR}R")
        m5 = ctx.bars("M5")
        atr5 = ctx.regime.atrM5
        atr15 = ctx.regime.atrM15
        if len(m5) < 8 or atr5 is None or atr15 is None:
            return Skip("BLOCKED_NO_DATA", "pyramid: data M5 belum cukup")
        d = 1 if p["side"] == "buy" else -1
        recent = m5[-7:-1]
        last = m5[-1]
        if d > 0:
            pullback = max(b.h for b in recent) - min(b.l for b in m5[-3:])
            cont = last.c > m5[-2].h and last.c > last.o
        else:
            pullback = max(b.h for b in m5[-3:]) - min(b.l for b in recent)
            cont = last.c < m5[-2].l and last.c < last.o
        if pullback < s.pyramidPullbackAtr * atr5 or not cont:
            return Skip("NO_SETUP", "pyramid: belum ada micro-pullback + continuation M5")
        entry = ctx.ask if d > 0 else ctx.bid
        sl = entry - d * max(s.slAtrMultiplier * atr15, 3.0 * ctx.spread)
        tp = entry + d * s.tpAtrMultiplier * atr15
        return EntrySignal(
            p["side"],
            entry,
            sl,
            tp,
            f"PYR2 continuation: layer-1 {r:.2f}R risk-free, pullback {pullback / atr5:.2f} ATR M5",
            last.t,
            layer=2,
            size_ratio=s.pyramidSizeRatio,
            pyramid_group_id=group,
            parent_position_id=p["position_id"],
            base_volume=float(p["initial_volume"]),
        )
    return Skip("NO_SETUP", "tidak ada layer-1 yang memenuhi syarat pyramid")


def trailing_candidate(ctx: StrategyContext, pos: dict[str, Any]) -> float | None:
    s = ctx.cfg.strategy
    m15 = ctx.bars("M15")
    atr15 = ctx.regime.atrM15
    if not m15 or atr15 is None:
        return None
    side = pos["side"]
    if s.trailingMode == "chandelier_atr":
        if side == "buy":
            return ind.chandelier_long(m15, s.trailingLookbackBars, s.trailingAtrMultiplier, atr15)
        return ind.chandelier_short(m15, s.trailingLookbackBars, s.trailingAtrMultiplier, atr15)
    if s.trailingMode == "donchian_midpoint":
        if len(m15) < s.donchianPeriod:
            return None
        w = m15[-s.donchianPeriod :]
        return (max(b.h for b in w) + min(b.l for b in w)) / 2.0
    vwap = ctx.regime.vwap
    if vwap is None:
        return None
    return vwap - s.vwapBandAtr * atr15 if side == "buy" else vwap + s.vwapBandAtr * atr15


def trend_runner_manage(ctx: StrategyContext, pos: dict[str, Any]) -> list[ManageAction]:
    s = ctx.cfg.strategy
    r = r_multiple(pos, ctx)
    if not int(pos.get("partial_done") or 0) and r >= s.partialTpR:
        actions: list[ManageAction] = []
        vol = float(pos["volume"])
        part = _floor_step(vol * s.partialClosePct / 100.0, ctx.lot_step)
        rest = vol - part
        if part >= ctx.min_lot and rest >= ctx.min_lot - 1e-9:
            actions.append(
                ManageAction(
                    "partial_close",
                    f"partial TP {s.partialClosePct:.0f}% pada {r:.2f}R",
                    "PARTIAL_CLOSE",
                    close_fraction=part / vol,
                    mark_partial=True,
                )
            )
        be = be_plus_price(pos, ctx, s.beBufferSpreadMultiplier)
        if improves(pos, be) and sl_safe(pos, be, ctx):
            actions.append(
                ManageAction(
                    "modify_sl",
                    f"runner BE+ setelah {r:.2f}R",
                    "SLTP_MODIFIED",
                    new_sl=be,
                    sl_state="be_plus",
                    mark_partial=True,
                )
            )
        elif not actions:
            actions.append(
                ManageAction(
                    "modify_sl", "partial stage selesai", "SLTP_MODIFIED", mark_partial=True
                )
            )
        return actions
    if int(pos.get("partial_done") or 0) or pos.get("sl_state") in ("be_plus", "trailing"):
        cand = trailing_candidate(ctx, pos)
        retry = _be_after_partial(ctx, pos, s.beBufferSpreadMultiplier)
        if retry is not None and (
            cand is None
            or (retry.new_sl - cand) * (1 if pos["side"] == "buy" else -1) >= 0  # type: ignore[operator]
        ):
            return [retry]
        cur = float(pos["stop_loss"]) if pos.get("stop_loss") is not None else None
        new = ind.ratchet_sl(pos["side"], cur, cand)
        min_step = max(ctx.spread * 0.5, 1e-9)
        if (
            new is not None
            and cur is not None
            and (new - cur) * (1 if pos["side"] == "buy" else -1) >= min_step
            and sl_safe(pos, new, ctx)
        ):
            return [
                ManageAction(
                    "modify_sl",
                    f"ratchet {s.trailingMode} SL+ {cur:.5g} -> {new:.5g}",
                    "SLTP_MODIFIED",
                    new_sl=new,
                    sl_state="trailing",
                )
            ]
    return []


# ---------------------------------------------------------------------------------------------
# Generic position management (config.management): BE+, trailing SL+, partial TP for every bot
# ---------------------------------------------------------------------------------------------


def _profit_in_unit(
    ctx: StrategyContext, pos: dict[str, Any], unit: str, profit: float
) -> float | None:
    """Express ``profit`` (price units, signed toward the trade) in r/tp_ratio/atr/usd/price."""
    if unit == "price":
        return profit
    if unit == "usd":
        return profit * float(pos["volume"]) * float(pos.get("contract_size") or 1.0)
    if unit == "atr":
        atr = ctx.regime.atrM15
        return profit / atr if atr else None
    if unit == "tp_ratio":
        tp = _rule_tp(pos)
        dist = abs(tp - float(pos["open_price"])) if tp is not None else 0.0
        return profit / dist if dist > 0 else None
    risk = abs(float(pos["open_price"]) - float(pos["initial_sl"]))
    return profit / risk if risk > 0 else None


def management_manage(ctx: StrategyContext, pos: dict[str, Any]) -> list[ManageAction]:
    """Rule set driven by ``ctx.cfg.management``; all switches default off.

    Order per cycle: partial TP, then at most one SL move (trailing wins over BE+). The SL only
    ever improves, stays a spread of room from the market (``sl_safe``) and trailing never locks
    a level worse than the entry.
    """
    m = ctx.cfg.management
    if not (m.beEnabled or m.trailEnabled or m.partialEnabled):
        return []
    d = 1 if pos["side"] == "buy" else -1
    open_p = float(pos["open_price"])
    mark = ctx.bid if d > 0 else ctx.ask
    if mark <= 0:
        return []
    profit = (mark - open_p) * d
    risk = abs(open_p - float(pos["initial_sl"]))
    actions: list[ManageAction] = []
    state = pos.get("sl_state") or "initial"

    if m.partialEnabled and not int(pos.get("partial_done") or 0) and risk > 0:
        if profit / risk >= m.partialAtR:
            vol = float(pos["volume"])
            part = _floor_step(vol * m.partialPct / 100.0, ctx.lot_step)
            if part >= ctx.min_lot and vol - part >= ctx.min_lot - 1e-9:
                actions.append(
                    ManageAction(
                        "partial_close",
                        f"partial TP {m.partialPct:.0f}% pada {profit / risk:.2f}R",
                        "PARTIAL_CLOSE",
                        close_fraction=part / vol,
                        mark_partial=True,
                    )
                )
                if m.partialMoveToBe:
                    be = be_plus_price(pos, ctx, m.beBufferSpread)
                    if improves(pos, be) and sl_safe(pos, be, ctx):
                        actions.append(
                            ManageAction(
                                "modify_sl",
                                f"BE+ setelah partial {profit / risk:.2f}R",
                                "SLTP_MODIFIED",
                                new_sl=be,
                                sl_state="be_plus",
                            )
                        )
                return actions
            # volume too small to split: mark done so we do not retry every second
            if m.beWhenPartialSkipped and m.partialMoveToBe:
                be = be_plus_price(pos, ctx, m.beBufferSpread)
                if improves(pos, be) and sl_safe(pos, be, ctx):
                    return [
                        ManageAction(
                            "modify_sl",
                            f"BE+ (partial dilewati: volume kecil) {profit / risk:.2f}R",
                            "SLTP_MODIFIED",
                            new_sl=be,
                            sl_state="be_plus",
                            mark_partial=True,
                        )
                    ]
            return [
                ManageAction(
                    "modify_sl",
                    "partial dilewati: volume kecil",
                    "SLTP_MODIFIED",
                    mark_partial=True,
                )
            ]

    if m.trailEnabled:
        armed = state == "trailing"
        arm = _profit_in_unit(ctx, pos, m.trailArmUnit, profit)
        if armed or (arm is not None and arm >= m.trailArmValue):
            trail = _generic_trailing(ctx, pos, d, open_p, mark, risk, armed)
            if trail is not None:
                return actions + [trail]

    if (
        m.partialEnabled
        and m.partialMoveToBe
        and float(pos["volume"]) < float(pos.get("initial_volume") or pos["volume"]) - 1e-9
    ):
        retry = _be_after_partial(ctx, pos, m.beBufferSpread)
        if retry is not None:
            return [retry]

    if m.beEnabled and state == "initial":
        prog = _profit_in_unit(ctx, pos, m.beTriggerUnit, profit)
        if prog is not None and prog >= m.beTriggerValue:
            be = be_plus_price(pos, ctx, m.beBufferSpread)
            if improves(pos, be) and sl_safe(pos, be, ctx):
                actions.append(
                    ManageAction(
                        "modify_sl",
                        f"BE+ pada {prog:.2f} {m.beTriggerUnit}",
                        "SLTP_MODIFIED",
                        new_sl=be,
                        sl_state="be_plus",
                    )
                )
    return actions


def _be_after_partial(
    ctx: StrategyContext, pos: dict[str, Any], buffer_mult: float
) -> ManageAction | None:
    """BE+ that belongs to a partial TP but was refused or not possible at that moment: without
    this the partial is marked done and the rest would keep its original stop."""
    if not int(pos.get("partial_done") or 0) or (pos.get("sl_state") or "initial") != "initial":
        return None
    be = be_plus_price(pos, ctx, buffer_mult)
    if not improves(pos, be) or not sl_safe(pos, be, ctx):
        return None
    return ManageAction(
        "modify_sl", "BE+ setelah partial TP", "SLTP_MODIFIED", new_sl=be, sl_state="be_plus"
    )


def _generic_trailing(
    ctx: StrategyContext,
    pos: dict[str, Any],
    d: int,
    open_p: float,
    mark: float,
    risk: float,
    armed: bool,
) -> ManageAction | None:
    m = ctx.cfg.management
    best = pos.get("best_price")
    if best is None:
        peak_px = mark
    else:
        peak_px = max(float(best), mark) if d > 0 else min(float(best), mark)
    peak = (peak_px - open_p) * d
    if peak <= 0:
        return None
    if m.trailMode == "peak_lock":
        cand = open_p + d * m.trailLockRatio * peak
    elif m.trailMode == "atr_chandelier":
        atr = ctx.regime.atrM15
        if not atr:
            return None
        cand = peak_px - d * m.trailAtrMultiplier * atr
    else:  # fixed_distance_r
        if risk <= 0:
            return None
        cand = mark - d * m.trailDistanceR * risk
    stop_room = max(ctx.min_stop_distance, ctx.spread)
    limit = mark - d * stop_room
    cand = min(cand, limit) if d > 0 else max(cand, limit)
    q = 10**ctx.point_digits
    cand = (math.floor(cand * q) if d > 0 else math.ceil(cand * q)) / q
    if (cand - open_p) * d < 0:  # never "trail" to a level worse than the entry
        return None
    if not improves(pos, cand) or not sl_safe(pos, cand, ctx):
        return None
    cur = pos.get("stop_loss")
    if armed and cur is not None and (cand - float(cur)) * d < m.trailMinStepSpread * ctx.spread:
        return None
    verb = "geser" if armed else "aktif"
    return ManageAction(
        "modify_sl",
        f"trailing {m.trailMode} {verb}: SL -> {cand:.{ctx.point_digits}f} (puncak {peak:.5g})",
        "SLTP_MODIFIED",
        new_sl=cand,
        sl_state="trailing",
    )


# ---------------------------------------------------------------------------------------------
# shared helpers
# ---------------------------------------------------------------------------------------------


def _ts(iso: str) -> float:
    from datetime import datetime

    return datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp()


def _floor_step(v: float, step: float) -> float:
    if step <= 0:
        return v
    return round(int(v / step + 1e-9) * step, 8)


def r_multiple(pos: dict[str, Any], ctx: StrategyContext) -> float:
    open_p = float(pos["open_price"])
    risk = abs(open_p - float(pos["initial_sl"]))
    if risk <= 0:
        return 0.0
    d = 1 if pos["side"] == "buy" else -1
    mark = ctx.bid if d > 0 else ctx.ask
    return (mark - open_p) * d / risk


def _rule_tp(pos: dict[str, Any]) -> float | None:
    """TP that rules measured in "share of the TP" refer to: the signal's TP, or the current one
    when it is closer. Extending or removing the TP must not postpone BE+ and trailing."""
    levels = [float(v) for v in (pos.get("initial_tp"), pos.get("take_profit")) if v is not None]
    return min(levels, key=lambda v: abs(v - float(pos["open_price"])), default=None)


def script_be_price(bot: str, ctx: StrategyContext, pos: dict[str, Any]) -> float:
    """Farthest BE+ stop this bot's active rules would set. A stop short of it does not cover
    the costs yet, so the BE+ stage is not done."""
    m = ctx.cfg.management
    buffers = [m.beBufferSpread] if m.beEnabled or m.partialEnabled else []
    if m.useBuiltInManagement:
        buffers.append(getattr(ctx.cfg.strategy, "beBufferSpreadMultiplier", 0.5))
    return be_plus_price(pos, ctx, max(buffers, default=0.0))


def be_plus_price(pos: dict[str, Any], ctx: StrategyContext, buffer_mult: float) -> float:
    d = 1 if pos["side"] == "buy" else -1
    return float(pos["open_price"]) + d * (ctx.spread + buffer_mult * ctx.spread)


def improves(pos: dict[str, Any], new_sl: float) -> bool:
    cur = pos.get("stop_loss")
    if cur is None:
        return True
    d = 1 if pos["side"] == "buy" else -1
    return (new_sl - float(cur)) * d > 0


def sl_safe(pos: dict[str, Any], new_sl: float, ctx: StrategyContext) -> bool:
    """The new SL must stay beyond the market with a spread of room (else the broker rejects).
    Exactly one spread is enough: trailing stops are clamped to that distance."""
    if pos["side"] == "buy":
        return new_sl <= ctx.bid - ctx.spread + 1e-9
    return new_sl >= ctx.ask + ctx.spread - 1e-9


def is_risk_free(pos: dict[str, Any], ctx: StrategyContext) -> bool:
    sl = pos.get("stop_loss")
    if sl is None:
        return False
    d = 1 if pos["side"] == "buy" else -1
    return (float(sl) - float(pos["open_price"])) * d >= ctx.spread * 0.999


ENTRY = {
    "mm_hunter": mm_hunter_entry,
    "hyper_scalper": hyper_scalper_entry,
    "trend_runner": trend_runner_entry,
}
MANAGE = {
    "mm_hunter": mm_hunter_manage,
    "hyper_scalper": hyper_scalper_manage,
    "trend_runner": trend_runner_manage,
}


def manage_actions(bot: str, ctx: StrategyContext, pos: dict[str, Any]) -> list[ManageAction]:
    """What the bot does with ``pos`` right now: its built-in rules first, ``management.*`` only
    when they have nothing to do. A due ``management.*`` partial TP does not wait for a built-in
    stop that moves every cycle. Shared by the live loop and the chart preview (exit_plan)."""
    built_in = MANAGE[bot](ctx, pos)
    if not ctx.cfg.management.useBuiltInManagement:
        # management.* is the single source: keep only forced exits from the bot
        built_in = [a for a in built_in if a.kind == "close"]
    if built_in and any(a.kind != "modify_sl" or a.mark_partial for a in built_in):
        return built_in
    generic = management_manage(ctx, pos)
    if not built_in:
        return generic
    return [a for a in generic if a.kind == "partial_close"] + built_in
