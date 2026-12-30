"""Layer 1 Quant Pre-Filter for XAU/USD (M15 / H1 technical indicators & structure).

Computes lightweight, zero-dependency technical indicators:
- EMA 20 / 50 / 200
- Wilder RSI 14
- Wilder ATR 14
- Candle structure (bullish/bearish engulfing, rejection pin bar, swing breakout, EMA pullback)

Layer 2 AI evaluation is triggered ONLY when Layer 1 confirms a valid XAU/USD setup
with acceptable spread and quote freshness, keeping token usage strictly bounded.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Literal

from app.domain import TickSnapshot, fmt_price
from app.indicator_settings import IndicatorSettings, SweepFilter, get_indicator_settings
from app.instruments import get_instrument_profile
from app.schemas.trading import Timeframe, TradingCandle, TradingDailyPivot, TradingSide

TrendBias = Literal["bullish", "bearish", "ranging"]

FVG_MIN_SIZE_USD: dict[Timeframe, Decimal] = {
    "M1": Decimal("0.30"),
    "M5": Decimal("0.50"),
    "M15": Decimal("1.00"),
    "H1": Decimal("1.50"),
    "H4": Decimal("2.00"),
}


@dataclass(frozen=True, slots=True)
class FairValueGap:
    """Active (unfilled) 3-candle Fair Value Gap with Consequent Encroachment (50% midpoint)."""

    side: Literal["bullish", "bearish"]
    low: Decimal
    high: Decimal
    ce: Decimal
    size_usd: Decimal
    bars_ago: int
    formed_at: int = 0
    status: Literal["fresh", "mitigated_50"] = "fresh"

    def to_dict(self, point_digits: int = 2) -> dict[str, object]:
        return {
            "side": self.side,
            "low": fmt_price(self.low, point_digits),
            "high": fmt_price(self.high, point_digits),
            "ce": fmt_price(self.ce, point_digits),
            "sizeUsd": fmt_price(self.size_usd, point_digits),
            "barsAgo": self.bars_ago,
            "formedAt": self.formed_at,
            "status": self.status,
        }

    def to_chart_dict(self, point_digits: int = 2) -> dict[str, object]:
        round_digits = max(3, point_digits)
        return {
            "side": self.side,
            "low": round(float(self.low), round_digits),
            "high": round(float(self.high), round_digits),
            "midpoint": round(float(self.ce), round_digits),
            "formedAt": self.formed_at,
            "status": self.status,
        }


@dataclass(frozen=True, slots=True)
class TimeframeIndicators:
    timeframe: Timeframe
    bars_count: int
    last_close: Decimal | None
    ema_20: Decimal | None
    ema_50: Decimal | None
    ema_200: Decimal | None
    rsi_14: Decimal | None
    atr_14: Decimal | None
    trend_bias: TrendBias
    candle_structure: str
    ema20_slope: Decimal | None = None
    distance_from_ema20_usd: Decimal | None = None
    swing_high: Decimal | None = None
    swing_low: Decimal | None = None
    next_resistance: Decimal | None = None
    next_support: Decimal | None = None
    range_position_pct: Decimal | None = None
    momentum_streak: int = 0
    last_body_ratio: Decimal | None = None
    nearest_bullish_fvg: FairValueGap | None = None
    nearest_bearish_fvg: FairValueGap | None = None
    vwap: Decimal | None = None
    distance_from_vwap_usd: Decimal | None = None
    bb_upper: Decimal | None = None
    bb_lower: Decimal | None = None
    bb_width_usd: Decimal | None = None
    bb_percent_b: Decimal | None = None
    macd_hist: Decimal | None = None
    macd_state: str | None = None
    candle_patterns: list[str] = field(default_factory=list)
    active_fvgs: list[dict[str, object]] = field(default_factory=list)
    rvol: Decimal | None = None
    volume_state: str | None = None
    point_digits: int = 2
    adx: Decimal | None = None
    periods: dict[str, object] = field(default_factory=dict)

    def to_dict(self, point_digits: int | None = None) -> dict[str, object]:
        d = self.point_digits if point_digits is None else point_digits
        return {
            "timeframe": self.timeframe,
            "barsCount": self.bars_count,
            "lastClose": fmt_price(self.last_close, d) if self.last_close is not None else None,
            "ema20": fmt_price(self.ema_20, d) if self.ema_20 is not None else None,
            "ema50": fmt_price(self.ema_50, d) if self.ema_50 is not None else None,
            "ema200": fmt_price(self.ema_200, d) if self.ema_200 is not None else None,
            "ema20Slope": (
                f"{self.ema20_slope:+.{d}f}" if self.ema20_slope is not None else None
            ),
            "distanceFromEma20Usd": (
                f"{self.distance_from_ema20_usd:+.{d}f}"
                if self.distance_from_ema20_usd is not None
                else None
            ),
            "vwap": fmt_price(self.vwap, d) if self.vwap is not None else None,
            "distanceFromVwapUsd": (
                f"{self.distance_from_vwap_usd:+.{d}f}"
                if self.distance_from_vwap_usd is not None
                else None
            ),
            "rsi14": f"{self.rsi_14:.2f}" if self.rsi_14 is not None else None,
            "atr14": fmt_price(self.atr_14, d) if self.atr_14 is not None else None,
            "bbUpper": fmt_price(self.bb_upper, d) if self.bb_upper is not None else None,
            "bbLower": fmt_price(self.bb_lower, d) if self.bb_lower is not None else None,
            "bbWidthUsd": (
                fmt_price(self.bb_width_usd, d) if self.bb_width_usd is not None else None
            ),
            "bbPercentB": f"{self.bb_percent_b:.1f}" if self.bb_percent_b is not None else None,
            "macdHist": f"{self.macd_hist:+.{d}f}" if self.macd_hist is not None else None,
            "macdState": self.macd_state,
            "swingHigh": fmt_price(self.swing_high, d) if self.swing_high is not None else None,
            "swingLow": fmt_price(self.swing_low, d) if self.swing_low is not None else None,
            "nextResistance": (
                fmt_price(self.next_resistance, d) if self.next_resistance is not None else None
            ),
            "nextSupport": (
                fmt_price(self.next_support, d) if self.next_support is not None else None
            ),
            "rangePositionPct": (
                f"{self.range_position_pct:.1f}" if self.range_position_pct is not None else None
            ),
            "momentumStreak": self.momentum_streak,
            "lastBodyRatio": (
                f"{self.last_body_ratio:.2f}" if self.last_body_ratio is not None else None
            ),
            "rvol": round(float(self.rvol), 2) if self.rvol is not None else None,
            "volumeState": self.volume_state,
            "nearestBullishFvg": (
                self.nearest_bullish_fvg.to_dict(point_digits=d)
                if self.nearest_bullish_fvg is not None
                else None
            ),
            "nearestBearishFvg": (
                self.nearest_bearish_fvg.to_dict(point_digits=d)
                if self.nearest_bearish_fvg is not None
                else None
            ),
            "activeFvgs": list(self.active_fvgs),
            "trendBias": self.trend_bias,
            "candleStructure": self.candle_structure,
            "candlePatterns": list(self.candle_patterns),
            "adx": f"{self.adx:.1f}" if self.adx is not None else None,
            "periods": dict(self.periods),
        }


@dataclass(frozen=True, slots=True)
class QuantSignal:
    triggered: bool
    direction: TradingSide | None
    setup_name: str
    confidence: float
    suggested_entry: Decimal | None
    suggested_sl: Decimal | None
    suggested_tp: Decimal | None
    m15: TimeframeIndicators
    h1: TimeframeIndicators
    reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        d = self.m15.point_digits
        return {
            "triggered": self.triggered,
            "direction": self.direction,
            "setupName": self.setup_name,
            "confidence": round(self.confidence, 3),
            "suggestedEntry": (
                fmt_price(self.suggested_entry, d) if self.suggested_entry is not None else None
            ),
            "suggestedSl": (
                fmt_price(self.suggested_sl, d) if self.suggested_sl is not None else None
            ),
            "suggestedTp": (
                fmt_price(self.suggested_tp, d) if self.suggested_tp is not None else None
            ),
            "reasons": list(self.reasons),
            "m15": self.m15.to_dict(point_digits=d),
            "h1": self.h1.to_dict(point_digits=d),
        }


def _parse_positive_volume(raw: str | None) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(str(raw).strip())
    except (ValueError, TypeError):
        return None
    if not math.isfinite(val) or val <= 0.0:
        return None
    return Decimal(str(val))


def compute_volume_metrics(
    candles: Sequence[TradingCandle], lookback: int = 20
) -> tuple[Decimal | None, str | None]:
    """Compute relative tick volume (RVOL) and discrete volume regime on the last candle."""
    if lookback <= 0 or len(candles) < 2:
        return None, None
    last_vol = _parse_positive_volume(candles[-1].volume)
    if last_vol is None:
        return None, None
    prior_window = candles[-(lookback + 1) : -1]
    prior_vols = [
        v for c in prior_window if (v := _parse_positive_volume(c.volume)) is not None
    ]
    if not prior_vols:
        return None, None
    avg_prior = sum(prior_vols, Decimal("0")) / Decimal(len(prior_vols))
    if avg_prior <= 0:
        return None, None
    rvol = last_vol / avg_prior
    if rvol >= Decimal("2.0"):
        state = "climax_spike"
    elif rvol >= Decimal("1.3"):
        state = "high"
    elif rvol >= Decimal("0.7"):
        state = "normal"
    else:
        state = "low"
    return rvol, state


def compute_ema(values: Sequence[Decimal], period: int) -> Decimal | None:
    """Compute Exponential Moving Average using SMA seed and k = 2 / (period + 1)."""
    if period <= 0 or len(values) < period:
        return None
    sma = sum(values[:period], Decimal("0")) / Decimal(period)
    k = Decimal("2") / Decimal(period + 1)
    one_minus_k = Decimal("1") - k
    ema = sma
    for val in values[period:]:
        ema = (val * k) + (ema * one_minus_k)
    return ema


def compute_rsi(closes: Sequence[Decimal], period: int = 14) -> Decimal | None:
    """Compute Wilder's Relative Strength Index (0..100)."""
    if period <= 0 or len(closes) < period + 1:
        return None
    gains: list[Decimal] = []
    losses: list[Decimal] = []
    for i in range(1, len(closes)):
        delta = closes[i] - closes[i - 1]
        gains.append(delta if delta > 0 else Decimal("0"))
        losses.append(-delta if delta < 0 else Decimal("0"))

    avg_gain = sum(gains[:period], Decimal("0")) / Decimal(period)
    avg_loss = sum(losses[:period], Decimal("0")) / Decimal(period)
    p = Decimal(period)
    p_minus_1 = Decimal(period - 1)
    for g, loss in zip(gains[period:], losses[period:], strict=True):
        avg_gain = (avg_gain * p_minus_1 + g) / p
        avg_loss = (avg_loss * p_minus_1 + loss) / p

    if avg_loss == 0:
        return Decimal("100") if avg_gain > 0 else Decimal("50")
    rs = avg_gain / avg_loss
    return Decimal("100") - (Decimal("100") / (Decimal("1") + rs))


def compute_atr(candles: Sequence[TradingCandle], period: int = 14) -> Decimal | None:
    """Compute Wilder's Average True Range over OHLC candles."""
    if period <= 0 or len(candles) < period + 1:
        return None
    trs: list[Decimal] = []
    for i in range(1, len(candles)):
        high = Decimal(candles[i].high)
        low = Decimal(candles[i].low)
        prev_close = Decimal(candles[i - 1].close)
        tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
        trs.append(tr)

    atr = sum(trs[:period], Decimal("0")) / Decimal(period)
    p = Decimal(period)
    p_minus_1 = Decimal(period - 1)
    for tr in trs[period:]:
        atr = (atr * p_minus_1 + tr) / p
    return atr


def compute_adx(candles: Sequence[TradingCandle], period: int = 14) -> Decimal | None:
    """Wilder's Average Directional Index (0..100); needs at least ``2 * period`` bars."""
    n = len(candles)
    if period <= 0 or n < 2 * period + 1:
        return None
    zero = Decimal("0")
    trs: list[Decimal] = []
    plus_dm: list[Decimal] = []
    minus_dm: list[Decimal] = []
    for i in range(1, n):
        h, lo = Decimal(candles[i].high), Decimal(candles[i].low)
        ph, pl = Decimal(candles[i - 1].high), Decimal(candles[i - 1].low)
        pc = Decimal(candles[i - 1].close)
        up, down = h - ph, pl - lo
        plus_dm.append(up if up > down and up > 0 else zero)
        minus_dm.append(down if down > up and down > 0 else zero)
        trs.append(max(h - lo, abs(h - pc), abs(lo - pc)))
    p = Decimal(period)
    tr_s = sum(trs[:period], zero)
    pdm_s = sum(plus_dm[:period], zero)
    mdm_s = sum(minus_dm[:period], zero)
    dxs: list[Decimal] = []
    for idx in range(period, len(trs) + 1):
        if idx > period:
            tr_s = tr_s - tr_s / p + trs[idx - 1]
            pdm_s = pdm_s - pdm_s / p + plus_dm[idx - 1]
            mdm_s = mdm_s - mdm_s / p + minus_dm[idx - 1]
        if tr_s <= 0:
            dxs.append(zero)
            continue
        pdi = Decimal("100") * pdm_s / tr_s
        mdi = Decimal("100") * mdm_s / tr_s
        total = pdi + mdi
        dxs.append(Decimal("100") * abs(pdi - mdi) / total if total > 0 else zero)
    if len(dxs) < period:
        return None
    adx = sum(dxs[:period], zero) / p
    for dx in dxs[period:]:
        adx = (adx * (p - 1) + dx) / p
    return adx


def _fractal_swings(
    candles: Sequence[TradingCandle], wing: int = 2
) -> tuple[list[tuple[int, Decimal]], list[tuple[int, Decimal]]]:
    """Return (swing_highs, swing_lows) as (index, price) using a symmetric fractal."""
    highs_out: list[tuple[int, Decimal]] = []
    lows_out: list[tuple[int, Decimal]] = []
    n = len(candles)
    for i in range(wing, n - wing):
        h, lo = Decimal(candles[i].high), Decimal(candles[i].low)
        neigh = [j for j in range(i - wing, i + wing + 1) if j != i]
        if all(h > Decimal(candles[j].high) for j in neigh[:wing]) and all(
            h >= Decimal(candles[j].high) for j in neigh[wing:]
        ):
            highs_out.append((i, h))
        if all(lo < Decimal(candles[j].low) for j in neigh[:wing]) and all(
            lo <= Decimal(candles[j].low) for j in neigh[wing:]
        ):
            lows_out.append((i, lo))
    return highs_out, lows_out


def compute_trend_bias(
    candles: Sequence[TradingCandle],
    ema_periods: Sequence[int] = (20, 50, 200),
) -> TrendBias:
    """Trend context from EMA fast/mid relation, fast-EMA slope and swing structure.

    Score in [-3, +3]: bullish at >= 2, bearish at <= -2, otherwise ranging.
    """
    if len(candles) < 8:
        return "ranging"
    closes = [Decimal(c.close) for c in candles]
    last = closes[-1]
    fast_p, mid_p = int(ema_periods[0]), int(ema_periods[1])
    fast = compute_ema(closes, fast_p)
    mid = compute_ema(closes, mid_p)
    score = 0
    if fast is not None and mid is not None:
        if last > mid and fast > mid:
            score += 1
        elif last < mid and fast < mid:
            score -= 1
    elif fast is not None:
        score += 1 if last > fast else (-1 if last < fast else 0)
    if fast is not None and len(closes) >= fast_p + 3:
        prev = compute_ema(closes[:-3], fast_p)
        if prev is not None:
            score += 1 if fast > prev else (-1 if fast < prev else 0)
    sh, sl = _fractal_swings(candles[-80:])
    if len(sh) >= 2 and len(sl) >= 2:
        hh, hl = sh[-1][1] > sh[-2][1], sl[-1][1] > sl[-2][1]
        lh, ll = sh[-1][1] < sh[-2][1], sl[-1][1] < sl[-2][1]
        if hh and hl:
            score += 1
        elif lh and ll:
            score -= 1
    if score >= 2:
        return "bullish"
    if score <= -2:
        return "bearish"
    return "ranging"


SWEEP_LOOKBACK = 20
SWEEP_MIN_WICK_ATR = Decimal("0.50")
SWEEP_MIN_WICK_RANGE = Decimal("0.50")


def sweep_trend_context(
    side: Literal["bullish", "bearish"],
    h1_trend: TrendBias | None,
    m15_trend: TrendBias | None,
) -> Literal["trend_aligned", "counter_trend"]:
    """A sweep is counter-trend if H1 opposes it, or M15 opposes it while H1 is not with it."""
    want: TrendBias = side
    opposite: TrendBias = "bearish" if side == "bullish" else "bullish"
    if h1_trend == opposite:
        return "counter_trend"
    if m15_trend == opposite and h1_trend != want:
        return "counter_trend"
    return "trend_aligned"


def classify_sweep(
    candles: Sequence[TradingCandle],
    atr14: Decimal | None = None,
    *,
    h1_trend: TrendBias | None = None,
    m15_trend: TrendBias | None = None,
    lookback: int = SWEEP_LOOKBACK,
) -> dict[str, object] | None:
    """Detect a genuine liquidity sweep on the last bar and tag its trend context.

    The bar's wick must take out an unmitigated prior fractal swing high/low, close back
    inside (below/above that level), and carry a rejection wick of at least 0.5 ATR and 50%
    of the bar range. Merely printing a new high in a trend does not qualify.
    """
    if len(candles) < 6:
        return None
    eff_atr = atr14 if (atr14 is not None and atr14 > 0) else compute_atr(candles, 14)
    if eff_atr is None or eff_atr <= 0:
        return None
    bar = candles[-1]
    o, h, lo, c = (Decimal(bar.open), Decimal(bar.high), Decimal(bar.low), Decimal(bar.close))
    full_range = h - lo
    if full_range <= 0:
        return None
    window = list(candles[-(lookback + 1) : -1])
    swing_highs, swing_lows = _fractal_swings(window)
    # The window extreme is range liquidity (equal highs/lows rarely form strict fractals).
    if len(window) >= 5:
        hi_idx = max(range(len(window)), key=lambda k: (Decimal(window[k].high), k))
        lo_idx = min(range(len(window)), key=lambda k: (Decimal(window[k].low), -k))
        swing_highs.append((hi_idx, Decimal(window[hi_idx].high)))
        swing_lows.append((lo_idx, Decimal(window[lo_idx].low)))
    upper_wick = h - max(o, c)
    lower_wick = min(o, c) - lo

    def _unmitigated_high(idx: int, level: Decimal) -> bool:
        return all(Decimal(b.high) <= level for b in window[idx + 1 :])

    def _unmitigated_low(idx: int, level: Decimal) -> bool:
        return all(Decimal(b.low) >= level for b in window[idx + 1 :])

    side: Literal["bullish", "bearish"] | None = None
    level: Decimal | None = None
    wick = Decimal("0")
    taken_high = [
        lv for i, lv in swing_highs if h > lv and c < lv and _unmitigated_high(i, lv)
    ]
    taken_low = [lv for i, lv in swing_lows if lo < lv and c > lv and _unmitigated_low(i, lv)]
    bear_ok = (
        bool(taken_high)
        and upper_wick >= eff_atr * SWEEP_MIN_WICK_ATR
        and upper_wick >= full_range * SWEEP_MIN_WICK_RANGE
    )
    bull_ok = (
        bool(taken_low)
        and lower_wick >= eff_atr * SWEEP_MIN_WICK_ATR
        and lower_wick >= full_range * SWEEP_MIN_WICK_RANGE
    )
    if bear_ok and (not bull_ok or upper_wick >= lower_wick):
        side, level, wick = "bearish", max(taken_high), upper_wick
    elif bull_ok:
        side, level, wick = "bullish", min(taken_low), lower_wick
    if side is None or level is None:
        return None
    return {
        "side": side,
        "level": level,
        "wickAtr": float(wick / eff_atr),
        "trendContext": sweep_trend_context(side, h1_trend, m15_trend),
    }


def resample_candles(
    candles: Sequence[TradingCandle], bucket_seconds: int
) -> list[TradingCandle]:
    """Aggregate candles into ``bucket_seconds`` buckets (open of first, close of last)."""
    out: list[TradingCandle] = []
    cur: list[TradingCandle] = []
    cur_bucket: int | None = None

    def flush() -> None:
        if not cur:
            return
        out.append(
            TradingCandle(
                time=(cur[0].time // bucket_seconds) * bucket_seconds,
                open=cur[0].open,
                high=str(max(Decimal(x.high) for x in cur)),
                low=str(min(Decimal(x.low) for x in cur)),
                close=cur[-1].close,
            )
        )

    for cndl in sorted(candles, key=lambda x: x.time):
        b = cndl.time // bucket_seconds
        if cur_bucket is not None and b != cur_bucket:
            flush()
            cur = []
        cur_bucket = b
        cur.append(cndl)
    flush()
    return out


def sweep_allowed(trend_context: str, sweep_filter: SweepFilter) -> bool:
    """Whether a sweep with this trend context is emitted as an AI signal under the filter."""
    return sweep_filter == "all" or trend_context == "trend_aligned"


def detect_candle_patterns(
    candles: Sequence[TradingCandle],
    timeframe: Timeframe | None = None,
    atr14: Decimal | None = None,
    *,
    instrument: str = "XAUUSD",
    h1_trend: TrendBias | None = None,
    m15_trend: TrendBias | None = None,
    sweep_filter: SweepFilter = "trend_aligned",
    tweezer_enabled: bool = True,
) -> list[str]:
    """Return ALL matching candlestick patterns on the last closed bar (unmasked).

    Liquidity sweeps follow the strict definition of :func:`classify_sweep`. When the H1/M15
    trend is not supplied the sweep is judged against the bars' own trend. Counter-trend
    sweeps are dropped from the AI tags under ``trend_aligned`` and replaced by a
    ``counter_trend_*_sweep`` flag under ``muted_counter_trend``.
    """
    if len(candles) < 2:
        return []
    profile = get_instrument_profile(instrument)
    prev = candles[-2]
    curr = candles[-1]
    p_open, p_high, p_low, p_close = (
        Decimal(prev.open),
        Decimal(prev.high),
        Decimal(prev.low),
        Decimal(prev.close),
    )
    c_open, c_high, c_low, c_close = (
        Decimal(curr.open),
        Decimal(curr.high),
        Decimal(curr.low),
        Decimal(curr.close),
    )
    body = abs(c_close - c_open)
    full_range = c_high - c_low
    upper_wick = c_high - max(c_open, c_close)
    lower_wick = min(c_open, c_close) - c_low
    patterns: list[str] = []

    # 1. Liquidity Sweep (wick takes out an unmitigated swing, closes back inside, trend-tagged)
    own_trend = compute_trend_bias(candles) if h1_trend is None and m15_trend is None else None
    sweep = classify_sweep(
        candles,
        atr14,
        h1_trend=h1_trend if h1_trend is not None else own_trend,
        m15_trend=m15_trend if m15_trend is not None else own_trend,
    )
    if sweep is not None:
        sweep_name = f"{sweep['side']}_liquidity_sweep"
        if sweep_allowed(str(sweep["trendContext"]), sweep_filter):
            patterns.append(sweep_name)
        elif sweep_filter == "muted_counter_trend":
            patterns.append(f"counter_trend_{sweep_name}")

    # 2. Momentum Displacement (strong Marubozu-style bar >= 75% body and >= 1.2x ATR)
    if (
        full_range > 0
        and body >= full_range * Decimal("0.75")
        and atr14 is not None
        and atr14 > 0
        and full_range >= atr14 * Decimal("1.20")
    ):
        if c_close > c_open:
            patterns.append("bullish_displacement")
        elif c_close < c_open:
            patterns.append("bearish_displacement")

    # 3. Engulfing patterns
    if p_close < p_open and c_close > c_open and c_open <= p_close and c_close >= p_open:
        patterns.append("bullish_engulfing")
    if p_close > p_open and c_close < c_open and c_open >= p_close and c_close <= p_open:
        patterns.append("bearish_engulfing")

    # 4. Tweezer Bottom / Tweezer Top (M5+ double rejection with color flip & strong close)
    prev_range = p_high - p_low
    if tweezer_enabled and timeframe != "M1" and full_range > 0 and prev_range > 0:
        tol = (
            max(profile.tweezer_floor, atr14 * Decimal("0.12"))
            if atr14 is not None and atr14 > 0
            else profile.tweezer_floor
        )
        prev_body = abs(p_close - p_open)
        if prev_body >= prev_range * Decimal("0.25") and body >= full_range * Decimal("0.30"):
            if (
                p_close < p_open
                and c_close > c_open
                and abs(c_low - p_low) <= tol
                and c_close >= c_low + full_range * Decimal("0.55")
            ):
                patterns.append("bullish_tweezer_bottom")
            if (
                p_close > p_open
                and c_close < c_open
                and abs(c_high - p_high) <= tol
                and c_close <= c_high - full_range * Decimal("0.55")
            ):
                patterns.append("bearish_tweezer_top")

    # 5. Inside Bar compression (high/low contained inside prior bar)
    if c_high <= p_high and c_low >= p_low and prev_range > 0:
        patterns.append("inside_bar")

    # 6. Rejection pin bars (Hammer / Shooting Star)
    if full_range > 0:
        min_body = max(body, profile.pin_min_body)
        if lower_wick >= min_body * Decimal("2") and upper_wick <= full_range * Decimal("0.25"):
            patterns.append("bullish_pin_bar")
        if upper_wick >= min_body * Decimal("2") and lower_wick <= full_range * Decimal("0.25"):
            patterns.append("bearish_pin_bar")

    # 7. 3-bar higher-high / lower-low momentum continuation
    if len(candles) >= 3:
        prev2 = candles[-3]
        if c_close > p_high and p_close >= Decimal(prev2.close):
            patterns.append("bullish_breakout")
        if c_close < p_low and p_close <= Decimal(prev2.close):
            patterns.append("bearish_breakout")

    if not patterns:
        if c_close > c_open:
            patterns.append("bullish_close")
        elif c_close < c_open:
            patterns.append("bearish_close")
        else:
            patterns.append("doji")

    return patterns


def detect_candle_structure(
    candles: Sequence[TradingCandle],
    *,
    atr14: Decimal | None = None,
    timeframe: Timeframe | None = None,
    instrument: str = "XAUUSD",
) -> str:
    """Classify recent candlestick structure on closed bars (high-signal patterns first)."""
    patterns = detect_candle_patterns(
        candles, timeframe=timeframe, atr14=atr14, instrument=instrument
    )
    return patterns[0] if patterns else "insufficient_bars"


def detect_recent_pattern_markers(
    candles: Sequence[TradingCandle],
    timeframe: Timeframe | None = None,
    atr14: Decimal | None = None,
    lookback: int = 30,
    *,
    instrument: str = "XAUUSD",
    h1_trend: TrendBias | None = None,
    m15_trend: TrendBias | None = None,
    sweep_filter: SweepFilter = "trend_aligned",
    tweezer_enabled: bool = True,
) -> list[dict[str, object]]:
    """Return recent tweezer and liquidity sweep markers, capped at 6.

    Sweeps carry ``trendContext`` (``trend_aligned`` or ``counter_trend``) and ``muted``.
    Counter-trend sweeps are omitted under ``trend_aligned`` and flagged ``muted`` under
    ``muted_counter_trend``.
    """
    if len(candles) < 2 or lookback <= 0:
        return []
    profile = get_instrument_profile(instrument)
    round_digits = max(3, profile.point_digits)
    eff_atr = atr14 if (atr14 is not None and atr14 > 0) else compute_atr(candles, 14)
    if h1_trend is None and m15_trend is None:
        h1_trend = m15_trend = compute_trend_bias(candles)
    start_idx = max(1, len(candles) - lookback)
    markers: list[dict[str, object]] = []
    for i in range(start_idx, len(candles)):
        sub = candles[max(0, i - 11) : i + 1]
        pats = detect_candle_patterns(
            sub,
            timeframe=timeframe,
            atr14=eff_atr,
            instrument=instrument,
            tweezer_enabled=tweezer_enabled,
        )
        curr = candles[i]
        prev = candles[i - 1]
        sweep = classify_sweep(
            candles[max(0, i - SWEEP_LOOKBACK - 1) : i + 1],
            eff_atr,
            h1_trend=h1_trend,
            m15_trend=m15_trend,
        )
        if "bullish_tweezer_bottom" in pats:
            markers.append(
                {
                    "time": int(curr.time),
                    "price": round(float(min(Decimal(prev.low), Decimal(curr.low))), round_digits),
                    "kind": "tweezer_bottom",
                    "side": "buy",
                    "label": "Tweezer Bottom",
                }
            )
        if "bearish_tweezer_top" in pats:
            markers.append(
                {
                    "time": int(curr.time),
                    "price": round(
                        float(max(Decimal(prev.high), Decimal(curr.high))), round_digits
                    ),
                    "kind": "tweezer_top",
                    "side": "sell",
                    "label": "Tweezer Top",
                }
            )
        if sweep is not None and (
            sweep_filter == "muted_counter_trend"
            or sweep_allowed(str(sweep["trendContext"]), sweep_filter)
        ):
            bullish = sweep["side"] == "bullish"
            counter = sweep["trendContext"] == "counter_trend"
            muted = counter and sweep_filter == "muted_counter_trend"
            markers.append(
                {
                    "time": int(curr.time),
                    "price": round(
                        float(Decimal(curr.low) if bullish else Decimal(curr.high)), round_digits
                    ),
                    "kind": "bullish_sweep" if bullish else "bearish_sweep",
                    "side": "buy" if bullish else "sell",
                    "label": ("Bull Sweep" if bullish else "Bear Sweep")
                    + (" (counter-trend)" if muted else ""),
                    "trendContext": sweep["trendContext"],
                    "muted": muted,
                }
            )
    return markers[-6:]


def _collect_active_fvgs(
    timeframe: Timeframe,
    candles: Sequence[TradingCandle],
    *,
    lookback: int = 40,
    instrument: str = "XAUUSD",
) -> tuple[list[FairValueGap], list[FairValueGap], Decimal | None]:
    """Collect active bullish and bearish FVGs sorted by proximity to last_close."""
    if len(candles) < 3:
        return [], [], None
    profile = get_instrument_profile(instrument)
    window = candles[-lookback:]
    n = len(window)
    last_close = Decimal(window[-1].close)
    default_fvg = profile.fvg_min_size.get("M5", Decimal("0.50"))
    min_size = profile.fvg_min_size.get(timeframe, default_fvg)

    bull_candidates: list[FairValueGap] = []
    bear_candidates: list[FairValueGap] = []

    for i in range(2, n):
        c0_high = Decimal(window[i - 2].high)
        c0_low = Decimal(window[i - 2].low)
        c2_low = Decimal(window[i].low)
        c2_high = Decimal(window[i].high)
        bars_ago = (n - 1) - i
        formed_at = int(window[i].time)

        # Bullish FVG: gap between candle[i-2].high and candle[i].low
        if c2_low > c0_high and (c2_low - c0_high) >= min_size:
            gap_low = c0_high
            gap_high = c2_low
            ce = (gap_low + gap_high) / Decimal("2")
            invalidated = any(Decimal(window[j].close) < gap_low for j in range(i + 1, n))
            if not invalidated and last_close >= gap_low:
                mitigated = any(Decimal(window[j].low) <= ce for j in range(i + 1, n))
                bull_candidates.append(
                    FairValueGap(
                        side="bullish",
                        low=gap_low,
                        high=gap_high,
                        ce=ce,
                        size_usd=gap_high - gap_low,
                        bars_ago=bars_ago,
                        formed_at=formed_at,
                        status="mitigated_50" if mitigated else "fresh",
                    )
                )

        # Bearish FVG: gap between candle[i].high and candle[i-2].low
        if c2_high < c0_low and (c0_low - c2_high) >= min_size:
            gap_low = c2_high
            gap_high = c0_low
            ce = (gap_low + gap_high) / Decimal("2")
            invalidated = any(Decimal(window[j].close) > gap_high for j in range(i + 1, n))
            if not invalidated and last_close <= gap_high:
                mitigated = any(Decimal(window[j].high) >= ce for j in range(i + 1, n))
                bear_candidates.append(
                    FairValueGap(
                        side="bearish",
                        low=gap_low,
                        high=gap_high,
                        ce=ce,
                        size_usd=gap_high - gap_low,
                        bars_ago=bars_ago,
                        formed_at=formed_at,
                        status="mitigated_50" if mitigated else "fresh",
                    )
                )

    bull_candidates.sort(key=lambda g: (abs(last_close - g.ce), g.bars_ago))
    bear_candidates.sort(key=lambda g: (abs(last_close - g.ce), g.bars_ago))
    return bull_candidates, bear_candidates, last_close


def detect_active_fvgs(
    timeframe: Timeframe,
    candles: Sequence[TradingCandle],
    *,
    lookback: int = 40,
    instrument: str = "XAUUSD",
) -> tuple[FairValueGap | None, FairValueGap | None]:
    """Detect nearest active (unfilled) bullish and bearish Fair Value Gaps + CE (50%)."""
    bull_candidates, bear_candidates, _ = _collect_active_fvgs(
        timeframe, candles, lookback=lookback, instrument=instrument
    )
    nearest_bull = bull_candidates[0] if bull_candidates else None
    nearest_bear = bear_candidates[0] if bear_candidates else None
    return nearest_bull, nearest_bear


def _active_fvg_chart_list(
    timeframe: Timeframe,
    candles: Sequence[TradingCandle],
    *,
    lookback: int = 40,
    max_per_side: int = 3,
    instrument: str = "XAUUSD",
) -> list[dict[str, object]]:
    profile = get_instrument_profile(instrument)
    bull_candidates, bear_candidates, last_close = _collect_active_fvgs(
        timeframe, candles, lookback=lookback, instrument=instrument
    )
    if last_close is None:
        return []
    combined = bull_candidates[:max_per_side] + bear_candidates[:max_per_side]
    combined.sort(key=lambda g: (abs(last_close - g.ce), g.bars_ago))
    return [g.to_chart_dict(point_digits=profile.point_digits) for g in combined]


def _compute_ema_series(values: Sequence[Decimal], period: int) -> list[Decimal]:
    if period <= 0 or len(values) < period:
        return []
    sma = sum(values[:period], Decimal("0")) / Decimal(period)
    k = Decimal("2") / Decimal(period + 1)
    one_minus_k = Decimal("1") - k
    out = [sma]
    ema = sma
    for val in values[period:]:
        ema = (val * k) + (ema * one_minus_k)
        out.append(ema)
    return out


def compute_macd(
    closes: Sequence[Decimal],
    *,
    instrument: str = "XAUUSD",
) -> tuple[Decimal | None, str | None]:
    """Compute MACD (12, 26, 9) histogram and momentum expansion/fading phase."""
    if len(closes) < 35:
        return None, None
    profile = get_instrument_profile(instrument)
    ema12 = _compute_ema_series(closes, 12)
    ema26 = _compute_ema_series(closes, 26)
    offset = 26 - 12
    macd_series = [ema12[i + offset] - ema26[i] for i in range(len(ema26))]
    sig_series = _compute_ema_series(macd_series, 9)
    if len(sig_series) < 2:
        return None, None
    hist_curr = macd_series[-1] - sig_series[-1]
    hist_prev = macd_series[-2] - sig_series[-2]
    eps = profile.macd_eps
    if hist_curr > eps:
        state = "bullish_expanding" if hist_curr >= hist_prev else "bullish_fading"
    elif hist_curr < -eps:
        state = "bearish_expanding" if hist_curr <= hist_prev else "bearish_fading"
    else:
        state = "flat"
    return hist_curr, state


def compute_bollinger(
    closes: Sequence[Decimal], period: int = 20, mult: Decimal = Decimal("2")
) -> tuple[Decimal | None, Decimal | None, Decimal | None, Decimal | None]:
    """Compute Bollinger Bands (20, 2): (upper, lower, width_usd, percent_b)."""
    if len(closes) < period:
        return None, None, None, None
    window = closes[-period:]
    p_dec = Decimal(period)
    mean = sum(window, Decimal("0")) / p_dec
    variance = sum(((x - mean) * (x - mean) for x in window), Decimal("0")) / p_dec
    std = variance.sqrt()
    upper = mean + mult * std
    lower = mean - mult * std
    width = upper - lower
    pct_b = (
        ((closes[-1] - lower) / width * Decimal("100"))
        if width > Decimal("0")
        else Decimal("50")
    )
    return upper, lower, width, pct_b


def compute_session_vwap(
    timeframe: Timeframe,
    candles: Sequence[TradingCandle],
    *,
    instrument: str = "XAUUSD",
    anchor_utc_seconds: int = 0,
) -> Decimal | None:
    """Compute session typical-price VWAP; the session restarts daily at ``anchor_utc_seconds``."""
    if not candles or timeframe == "H4":
        return None
    profile = get_instrument_profile(instrument)
    min_range = Decimal("0.05") if profile.symbol == "XAUUSD" else profile.zone_eps
    day_bucket = (candles[-1].time - anchor_utc_seconds) // 86400
    session_bars = [c for c in candles if ((c.time - anchor_utc_seconds) // 86400) == day_bucket]
    if not session_bars:
        return None
    total_tp_weight = Decimal("0")
    total_weight = Decimal("0")
    three = Decimal("3")
    for c in session_bars:
        h, lo, cl = Decimal(c.high), Decimal(c.low), Decimal(c.close)
        tp = (h + lo + cl) / three
        vol = _parse_positive_volume(c.volume)
        # Weight by actual tick volume when available, else activity range proxy
        w = vol if vol is not None else max(h - lo, min_range)
        total_tp_weight += tp * w
        total_weight += w
    return (total_tp_weight / total_weight) if total_weight > Decimal("0") else None


def find_unmitigated_swing_levels(
    candles: Sequence[TradingCandle],
    last_close: Decimal | None,
    *,
    swing_high: Decimal | None = None,
    swing_low: Decimal | None = None,
) -> tuple[Decimal | None, Decimal | None]:
    """Find nearest unmitigated 5-bar fractal swing resistance (> close) & support (< close).

    A fractal high/low is invalidated (mitigated) as soon as any subsequent bar's wick trades
    beyond it, preventing already-swept levels (e.g. $3597.04 after a wick to $3595.62) from
    being misreported as active barriers. Falls back to the true 20-bar swing extreme rather
    than ordinary adjacent candle highs/lows.
    """
    n = len(candles)
    if last_close is None or n < 5:
        return None, None
    highs = [Decimal(c.high) for c in candles]
    lows = [Decimal(c.low) for c in candles]

    resistances: list[Decimal] = []
    supports: list[Decimal] = []
    for i in range(2, n - 2):
        h_i = highs[i]
        if (
            h_i > last_close
            and h_i >= highs[i - 1]
            and h_i >= highs[i - 2]
            and h_i >= highs[i + 1]
            and h_i >= highs[i + 2]
            and all(highs[j] <= h_i for j in range(i + 1, n))
        ):
            resistances.append(h_i)

        l_i = lows[i]
        if (
            l_i < last_close
            and l_i <= lows[i - 1]
            and l_i <= lows[i - 2]
            and l_i <= lows[i + 1]
            and l_i <= lows[i + 2]
            and all(lows[j] >= l_i for j in range(i + 1, n))
        ):
            supports.append(l_i)

    next_res = min(resistances) if resistances else None
    if next_res is None and swing_high is not None and swing_high > last_close:
        next_res = swing_high

    next_sup = max(supports) if supports else None
    if next_sup is None and swing_low is not None and swing_low < last_close:
        next_sup = swing_low

    return next_res, next_sup


def analyze_timeframe(
    timeframe: Timeframe,
    candles: Sequence[TradingCandle],
    *,
    instrument: str = "XAUUSD",
    settings: IndicatorSettings | None = None,
    h1_trend: TrendBias | None = None,
    m15_trend: TrendBias | None = None,
) -> TimeframeIndicators:
    """Compute EMA fast/mid/slow, VWAP, BB, MACD, RSI, ATR, ADX, volume, FVG/CE and patterns.

    Periods, VWAP anchor, tweezer toggle and the sweep filter come from the persisted
    indicator settings (defaults 20/50/200, 14, WIB midnight). ``ema_20``/``ema_50``/``ema_200``
    hold the fast/mid/slow EMA; the actual periods are echoed in ``periods``.
    """
    cfg = settings or get_indicator_settings()
    ema_fast, ema_mid, ema_slow = cfg.ema_periods
    profile = get_instrument_profile(instrument)
    closes = [Decimal(c.close) for c in candles]
    last_close = closes[-1] if closes else None
    ema20 = compute_ema(closes, ema_fast)
    ema20_prev3 = compute_ema(closes[:-3], ema_fast) if len(closes) >= ema_fast + 3 else None
    ema20_slope = (
        (ema20 - ema20_prev3) if ema20 is not None and ema20_prev3 is not None else None
    )
    distance_from_ema20 = (
        (last_close - ema20) if last_close is not None and ema20 is not None else None
    )
    ema50 = compute_ema(closes, ema_mid)
    ema200 = compute_ema(closes, ema_slow)
    rsi14 = compute_rsi(closes, cfg.rsi_period)
    atr14 = compute_atr(candles, cfg.atr_period)
    adx = compute_adx(candles, cfg.adx_period)
    vwap = (
        compute_session_vwap(
            timeframe,
            candles,
            instrument=instrument,
            anchor_utc_seconds=cfg.vwap_anchor_utc_seconds,
        )
        if cfg.vwap_enabled
        else None
    )
    dist_vwap = (last_close - vwap) if last_close is not None and vwap is not None else None
    bb_upper, bb_lower, bb_width, bb_pct_b = compute_bollinger(closes, 20)
    macd_hist, macd_state = compute_macd(closes, instrument=instrument)
    patterns = detect_candle_patterns(
        candles,
        timeframe=timeframe,
        atr14=atr14,
        instrument=instrument,
        h1_trend=h1_trend,
        m15_trend=m15_trend,
        sweep_filter=cfg.sweep_filter,
        tweezer_enabled=cfg.tweezer_enabled,
    )
    structure = patterns[0] if patterns else "insufficient_bars"
    nearest_bull_fvg, nearest_bear_fvg = detect_active_fvgs(
        timeframe, candles, instrument=instrument
    )
    active_fvgs = _active_fvg_chart_list(timeframe, candles, instrument=instrument)
    rvol, volume_state = compute_volume_metrics(candles, lookback=20)

    swing_window = candles[-20:] if candles else []
    swing_high = max((Decimal(c.high) for c in swing_window), default=None)
    swing_low = min((Decimal(c.low) for c in swing_window), default=None)
    next_res, next_sup = find_unmitigated_swing_levels(
        candles, last_close, swing_high=swing_high, swing_low=swing_low
    )
    range_position_pct: Decimal | None = None
    if (
        last_close is not None
        and swing_high is not None
        and swing_low is not None
        and swing_high > swing_low
    ):
        range_position_pct = ((last_close - swing_low) / (swing_high - swing_low)) * Decimal("100")

    momentum_streak = 0
    for c in reversed(candles[-10:]):
        co, cc = Decimal(c.open), Decimal(c.close)
        if cc > co:
            if momentum_streak < 0:
                break
            momentum_streak += 1
        elif cc < co:
            if momentum_streak > 0:
                break
            momentum_streak -= 1
        else:
            break

    last_body_ratio: Decimal | None = None
    if candles:
        lc = candles[-1]
        full_rng = Decimal(lc.high) - Decimal(lc.low)
        if full_rng > 0:
            last_body_ratio = abs(Decimal(lc.close) - Decimal(lc.open)) / full_rng

    trend: TrendBias = "ranging"
    if last_close is not None and ema20 is not None and ema50 is not None:
        if last_close > ema50 and ema20 > ema50:
            if ema200 is None or last_close >= ema200:
                trend = "bullish"
        elif last_close < ema50 and ema20 < ema50:
            if ema200 is None or last_close <= ema200:
                trend = "bearish"
    elif last_close is not None and ema20 is not None:
        if last_close > ema20:
            trend = "bullish"
        elif last_close < ema20:
            trend = "bearish"

    return TimeframeIndicators(
        timeframe=timeframe,
        bars_count=len(candles),
        last_close=last_close,
        ema_20=ema20,
        ema_50=ema50,
        ema_200=ema200,
        rsi_14=rsi14,
        atr_14=atr14,
        trend_bias=trend,
        candle_structure=structure,
        ema20_slope=ema20_slope,
        distance_from_ema20_usd=distance_from_ema20,
        swing_high=swing_high,
        swing_low=swing_low,
        next_resistance=next_res,
        next_support=next_sup,
        range_position_pct=range_position_pct,
        momentum_streak=momentum_streak,
        last_body_ratio=last_body_ratio,
        nearest_bullish_fvg=nearest_bull_fvg,
        nearest_bearish_fvg=nearest_bear_fvg,
        vwap=vwap,
        distance_from_vwap_usd=dist_vwap,
        bb_upper=bb_upper,
        bb_lower=bb_lower,
        bb_width_usd=bb_width,
        bb_percent_b=bb_pct_b,
        macd_hist=macd_hist,
        macd_state=macd_state,
        candle_patterns=patterns,
        active_fvgs=active_fvgs,
        rvol=rvol,
        volume_state=volume_state,
        point_digits=profile.point_digits,
        adx=adx,
        periods={
            "ema": [ema_fast, ema_mid, ema_slow],
            "atr": cfg.atr_period,
            "rsi": cfg.rsi_period,
            "adx": cfg.adx_period,
            "vwapAnchorWib": cfg.vwap_anchor,
            "sweepFilter": cfg.sweep_filter,
        },
    )


def compute_fibonacci_pivots(
    candles: Sequence[TradingCandle],
    *,
    now: datetime,
    instrument: str = "XAUUSD",
) -> TradingDailyPivot | None:
    """Calculate the daily pivot from the previous completed UTC trading day."""
    profile = get_instrument_profile(instrument)
    d = profile.point_digits
    day_seconds = 86400
    today = int(now.timestamp()) // day_seconds
    completed = sorted((c for c in candles if c.time // day_seconds < today), key=lambda c: c.time)
    if not completed:
        return None
    day = completed[-1].time // day_seconds
    prior = [c for c in completed if c.time // day_seconds == day]
    # Require history reaching past the source day, so a truncated window cannot
    # supply its high and low. Gaps for market closures need no synthetic bars.
    if completed[0].time // day_seconds == day:
        return None

    hi = max(Decimal(c.high) for c in prior)
    lo = min(Decimal(c.low) for c in prior)
    cl = Decimal(prior[-1].close)
    p = (hi + lo + cl) / Decimal(3)
    rng = hi - lo
    return TradingDailyPivot(
        sourceDay=datetime.fromtimestamp(day * day_seconds, UTC).date().isoformat(),
        p=fmt_price(p, d),
        r1=fmt_price(p + rng * Decimal("0.382"), d),
        r2=fmt_price(p + rng * Decimal("0.618"), d),
        r3=fmt_price(p + rng, d),
        s1=fmt_price(p - rng * Decimal("0.382"), d),
        s2=fmt_price(p - rng * Decimal("0.618"), d),
        s3=fmt_price(p - rng, d),
    )


class QuantPreFilter:
    """Deterministic Layer 1 filter gating Layer 2 AI evaluations."""

    def __init__(
        self,
        *,
        min_bars: int = 25,
        sl_atr_multiplier: Decimal = Decimal("1.5"),
        tp_atr_multiplier: Decimal = Decimal("3.0"),
        min_sl_distance: Decimal | None = None,
        instrument: str = "XAUUSD",
    ) -> None:
        self.min_bars = min_bars
        self.sl_atr_multiplier = sl_atr_multiplier
        self.tp_atr_multiplier = tp_atr_multiplier
        self._explicit_min_sl_distance = min_sl_distance
        self.min_sl_distance = (
            min_sl_distance
            if min_sl_distance is not None
            else get_instrument_profile(instrument).min_sl_distance
        )

    def evaluate(
        self,
        *,
        m15_candles: Sequence[TradingCandle],
        h1_candles: Sequence[TradingCandle],
        quote: TickSnapshot | None,
        max_spread_usd: Decimal | None = None,
        max_spread_points: Decimal | None = None,
        max_quote_age_ms: int,
        instrument: str = "XAUUSD",
    ) -> QuantSignal:
        profile = get_instrument_profile(instrument)
        m15 = analyze_timeframe("M15", m15_candles, instrument=instrument)
        h1 = analyze_timeframe("H1", h1_candles, instrument=instrument)
        reasons: list[str] = []

        if quote is None:
            return QuantSignal(
                triggered=False,
                direction=None,
                setup_name="no_quote",
                confidence=0.0,
                suggested_entry=None,
                suggested_sl=None,
                suggested_tp=None,
                m15=m15,
                h1=h1,
                reasons=["no_live_quote"],
            )

        point_scale = Decimal("10") ** profile.point_digits
        eff_max_spread_usd = (
            max_spread_usd
            if max_spread_usd is not None
            else (
                (max_spread_points / point_scale)
                if max_spread_points is not None
                else profile.default_max_spread
            )
        )
        if quote.age_ms() > max_quote_age_ms:
            reasons.append(f"quote_stale:{quote.age_ms()}ms>{max_quote_age_ms}ms")
        if quote.spread_usd > eff_max_spread_usd:
            reasons.append(
                f"spread_too_wide:{profile.format_quote_amount(quote.spread_usd)}"
                f">{profile.format_quote_amount(eff_max_spread_usd)}"
            )
        if m15.bars_count < self.min_bars:
            reasons.append(f"m15_bars_insufficient:{m15.bars_count}<{self.min_bars}")
        if h1.bars_count < self.min_bars:
            reasons.append(f"h1_bars_insufficient:{h1.bars_count}<{self.min_bars}")

        if reasons or m15.rsi_14 is None or m15.atr_14 is None or m15.ema_20 is None:
            return QuantSignal(
                triggered=False,
                direction=None,
                setup_name="prefilter_blocked",
                confidence=0.0,
                suggested_entry=None,
                suggested_sl=None,
                suggested_tp=None,
                m15=m15,
                h1=h1,
                reasons=reasons or ["indicators_warming_up"],
            )

        atr = m15.atr_14
        if atr <= 0:
            return QuantSignal(
                triggered=False,
                direction=None,
                setup_name="flat_volatility",
                confidence=0.0,
                suggested_entry=None,
                suggested_sl=None,
                suggested_tp=None,
                m15=m15,
                h1=h1,
                reasons=["zero_atr"],
            )

        rsi = m15.rsi_14
        bullish_structures = {
            "bullish_liquidity_sweep",
            "bullish_displacement",
            "bullish_engulfing",
            "bullish_pin_bar",
            "bullish_breakout",
            "bullish_close",
        }
        bearish_structures = {
            "bearish_liquidity_sweep",
            "bearish_displacement",
            "bearish_engulfing",
            "bearish_pin_bar",
            "bearish_breakout",
            "bearish_close",
        }

        direction: TradingSide | None = None
        setup_name = "no_confluence"
        confidence = 0.0

        # Bullish confluence: H1 bullish + M15 bullish/pullback + non-overbought RSI + bullish bar
        if (
            h1.trend_bias == "bullish"
            and m15.trend_bias == "bullish"
            and Decimal("40") <= rsi <= Decimal("68")
            and m15.candle_structure in bullish_structures
        ):
            direction = "buy"
            setup_name = f"h1_m15_bullish_{m15.candle_structure}"
            confidence = 0.72 if m15.candle_structure != "bullish_close" else 0.62
            reasons.append("h1_m15_uptrend_aligned")
            reasons.append(f"m15_rsi_zone:{rsi:.1f}")
            reasons.append(f"m15_structure:{m15.candle_structure}")
        # Bearish confluence: H1 bearish + M15 bearish/pullback + non-oversold RSI + bearish bar
        elif (
            h1.trend_bias == "bearish"
            and m15.trend_bias == "bearish"
            and Decimal("32") <= rsi <= Decimal("60")
            and m15.candle_structure in bearish_structures
        ):
            direction = "sell"
            setup_name = f"h1_m15_bearish_{m15.candle_structure}"
            confidence = 0.72 if m15.candle_structure != "bearish_close" else 0.62
            reasons.append("h1_m15_downtrend_aligned")
            reasons.append(f"m15_rsi_zone:{rsi:.1f}")
            reasons.append(f"m15_structure:{m15.candle_structure}")
        # Mean-reversion reversal at RSI extremes with strong reversal candle
        elif rsi <= Decimal("30") and m15.candle_structure in {
            "bullish_liquidity_sweep",
            "bullish_engulfing",
            "bullish_pin_bar",
        }:
            direction = "buy"
            setup_name = f"rsi_oversold_{m15.candle_structure}"
            confidence = 0.66
            reasons.append(f"m15_rsi_oversold:{rsi:.1f}")
            reasons.append(f"m15_reversal:{m15.candle_structure}")
        elif rsi >= Decimal("70") and m15.candle_structure in {
            "bearish_liquidity_sweep",
            "bearish_engulfing",
            "bearish_pin_bar",
        }:
            direction = "sell"
            setup_name = f"rsi_overbought_{m15.candle_structure}"
            confidence = 0.66
            reasons.append(f"m15_rsi_overbought:{rsi:.1f}")
            reasons.append(f"m15_reversal:{m15.candle_structure}")

        if direction is None:
            return QuantSignal(
                triggered=False,
                direction=None,
                setup_name=setup_name,
                confidence=0.0,
                suggested_entry=None,
                suggested_sl=None,
                suggested_tp=None,
                m15=m15,
                h1=h1,
                reasons=[
                    f"h1_bias:{h1.trend_bias}",
                    f"m15_bias:{m15.trend_bias}",
                    f"m15_rsi:{rsi:.1f}",
                    f"m15_structure:{m15.candle_structure}",
                ],
            )

        eff_min_sl_distance = (
            self._explicit_min_sl_distance
            if self._explicit_min_sl_distance is not None
            else profile.min_sl_distance
        )
        sl_dist = max(atr * self.sl_atr_multiplier, eff_min_sl_distance)
        tp_dist = max(atr * self.tp_atr_multiplier, sl_dist * Decimal("1.8"))
        if direction == "buy":
            entry = quote.ask
            sl = entry - sl_dist
            tp = entry + tp_dist
        else:
            entry = quote.bid
            sl = entry + sl_dist
            tp = entry - tp_dist

        return QuantSignal(
            triggered=True,
            direction=direction,
            setup_name=setup_name,
            confidence=confidence,
            suggested_entry=entry,
            suggested_sl=sl,
            suggested_tp=tp,
            m15=m15,
            h1=h1,
            reasons=reasons,
        )


def compute_session_liquidity_levels(
    h1_candles: Sequence[TradingCandle],
    now: datetime,
    *,
    instrument: str = "XAUUSD",
) -> dict[str, str | None]:
    """Compute Asia, London, NY High/Low, and Previous Day High/Low from closed H1 bars."""
    if not h1_candles:
        return {}

    profile = get_instrument_profile(instrument)
    now_utc = now.astimezone(UTC)
    today = now_utc.date()
    by_day: dict[object, list[tuple[int, Decimal, Decimal]]] = {}
    digits = profile.point_digits
    for c in h1_candles:
        for raw_val in (c.high, c.low):
            s_val = str(raw_val).strip()
            if "." in s_val:
                frac_len = len(s_val.split(".", 1)[1])
                if frac_len > digits:
                    digits = min(5, frac_len)
        dt = datetime.fromtimestamp(c.time, tz=UTC)
        by_day.setdefault(dt.date(), []).append((dt.hour, Decimal(c.high), Decimal(c.low)))

    prev_days = sorted(d for d in by_day if d < today)
    prev_day = prev_days[-1] if prev_days else None

    out: dict[str, str | None] = {}
    if prev_day is not None:
        bars = by_day[prev_day]
        out["prevDayHigh"] = fmt_price(max(h for _, h, _ in bars), digits)
        out["prevDayLow"] = fmt_price(min(lo for _, _, lo in bars), digits)

    asia_day = today if any(0 <= hr < 8 for hr, _, _ in by_day.get(today, [])) else prev_day
    if asia_day is not None:
        asia_bars = [b for b in by_day.get(asia_day, []) if 0 <= b[0] < 8]
        if asia_bars:
            out["asiaHigh"] = fmt_price(max(h for _, h, _ in asia_bars), digits)
            out["asiaLow"] = fmt_price(min(lo for _, _, lo in asia_bars), digits)

    london_day = today if any(8 <= hr < 14 for hr, _, _ in by_day.get(today, [])) else prev_day
    if london_day is not None:
        london_bars = [b for b in by_day.get(london_day, []) if 8 <= b[0] < 14]
        if london_bars:
            out["londonHigh"] = fmt_price(max(h for _, h, _ in london_bars), digits)
            out["londonLow"] = fmt_price(min(lo for _, _, lo in london_bars), digits)

    ny_day = today if any(13 <= hr < 21 for hr, _, _ in by_day.get(today, [])) else prev_day
    if ny_day is not None:
        ny_bars = [b for b in by_day.get(ny_day, []) if 13 <= b[0] < 21]
        if ny_bars:
            out["nyHigh"] = fmt_price(max(h for _, h, _ in ny_bars), digits)
            out["nyLow"] = fmt_price(min(lo for _, _, lo in ny_bars), digits)

    return out


def _evaluate_zone_status(
    side: Literal["bsl", "ssl"],
    level: Decimal,
    subsequent: Sequence[TradingCandle],
    *,
    eps: Decimal | None = None,
) -> Literal["untested", "swept_rejected", "broken"]:
    eff_eps = eps if eps is not None else Decimal("0.02")
    swept = False
    for c in subsequent:
        c_high = Decimal(c.high)
        c_low = Decimal(c.low)
        c_close = Decimal(c.close)
        if side == "bsl":
            if c_close > level + eff_eps:
                return "broken"
            if c_high > level + eff_eps and c_close <= level + eff_eps:
                swept = True
        else:
            if c_close < level - eff_eps:
                return "broken"
            if c_low < level - eff_eps and c_close >= level - eff_eps:
                swept = True
    return "swept_rejected" if swept else "untested"


def _cluster_fractals(
    points: Sequence[tuple[int, Decimal]],
    tol: Decimal,
) -> list[list[tuple[int, Decimal]]]:
    clusters: list[list[tuple[int, Decimal]]] = []
    for idx, price in points:
        placed = False
        for cl in clusters:
            if idx - cl[-1][0] < 2:
                continue
            prices = [p for _, p in cl] + [price]
            if max(prices) - min(prices) <= tol:
                cl.append((idx, price))
                placed = True
                break
        if not placed:
            clusters.append([(idx, price)])
    return [cl for cl in clusters if len(cl) >= 2]


def _session_subsequent_candles(
    candles: Sequence[TradingCandle],
    kind: str,
) -> Sequence[TradingCandle]:
    if not candles or candles[-1].time < 946684800:
        return candles
    last_dt = datetime.fromtimestamp(candles[-1].time, tz=UTC)
    today = last_dt.date()
    today_start = int(datetime(today.year, today.month, today.day, tzinfo=UTC).timestamp())
    prev_day_ts: int | None = None
    day_dates = sorted({datetime.fromtimestamp(c.time, tz=UTC).date() for c in candles})
    prev_dates = [d for d in day_dates if d < today]
    if prev_dates:
        pd = prev_dates[-1]
        prev_day_ts = int(datetime(pd.year, pd.month, pd.day, tzinfo=UTC).timestamp())

    if kind in ("pdh", "pdl"):
        return [c for c in candles if c.time >= today_start]
    if kind in ("asia_high", "asia_low"):
        has_today_asia = any(
            today_start <= c.time < today_start + 8 * 3600 for c in candles
        )
        start = today_start if has_today_asia else (prev_day_ts if prev_day_ts else today_start)
        return [c for c in candles if c.time >= start]
    if kind in ("london_high", "london_low"):
        has_today_london = any(
            today_start + 8 * 3600 <= c.time < today_start + 14 * 3600 for c in candles
        )
        start = (
            today_start + 8 * 3600
            if has_today_london
            else (prev_day_ts + 8 * 3600 if prev_day_ts else today_start)
        )
        return [c for c in candles if c.time >= start]
    if kind in ("ny_high", "ny_low"):
        has_today_ny = any(
            today_start + 13 * 3600 <= c.time < today_start + 21 * 3600 for c in candles
        )
        start = (
            today_start + 13 * 3600
            if has_today_ny
            else (prev_day_ts + 13 * 3600 if prev_day_ts else today_start + 13 * 3600)
        )
        return [c for c in candles if c.time >= start]
    return candles


def detect_liquidity_zones(
    candles: Sequence[TradingCandle],
    atr14: Decimal | None = None,
    session_liquidity: dict[str, str | None] | None = None,
    *,
    instrument: str = "XAUUSD",
) -> list[dict[str, object]]:
    """Detect active Equal Highs/Lows and session liquidity pools, pruning broken zones."""
    if not candles:
        return []
    profile = get_instrument_profile(instrument)
    round_digits = max(3, profile.point_digits)
    eps = profile.zone_eps
    pad = float(profile.zone_pad)
    last_close = Decimal(candles[-1].close)
    eff_atr = (
        atr14
        if (atr14 is not None and atr14 > 0)
        else (compute_atr(candles, 14) or profile.fallback_atr)
    )
    tol = max(profile.liquidity_tol_floor, Decimal("0.25") * eff_atr)
    window = candles[-min(len(candles), 120) :]
    n = len(window)
    zones: list[dict[str, object]] = []

    if n >= 5:
        highs = [Decimal(c.high) for c in window]
        lows = [Decimal(c.low) for c in window]
        frac_highs: list[tuple[int, Decimal]] = []
        frac_lows: list[tuple[int, Decimal]] = []
        for i in range(2, n - 2):
            h_i = highs[i]
            if (
                h_i >= highs[i - 1]
                and h_i >= highs[i - 2]
                and h_i >= highs[i + 1]
                and h_i >= highs[i + 2]
                and not (frac_highs and i - frac_highs[-1][0] == 1 and h_i == frac_highs[-1][1])
            ):
                frac_highs.append((i, h_i))
            l_i = lows[i]
            if (
                l_i <= lows[i - 1]
                and l_i <= lows[i - 2]
                and l_i <= lows[i + 1]
                and l_i <= lows[i + 2]
                and not (frac_lows and i - frac_lows[-1][0] == 1 and l_i == frac_lows[-1][1])
            ):
                frac_lows.append((i, l_i))

        for cl in _cluster_fractals(frac_highs, tol):
            level = max(p for _, p in cl)
            last_idx = max(idx for idx, _ in cl)
            status = _evaluate_zone_status("bsl", level, window[last_idx + 1 :], eps=eps)
            if status == "broken":
                continue
            z_low = min(float(p) for _, p in cl)
            z_high = max(float(p) for _, p in cl)
            if z_low == z_high:
                z_low = float(level) - pad
                z_high = float(level) + pad
            zones.append(
                {
                    "kind": "eqh",
                    "side": "bsl",
                    "price": round(float(level), round_digits),
                    "zoneLow": round(z_low, round_digits),
                    "zoneHigh": round(z_high, round_digits),
                    "status": status,
                    "label": "EQH",
                    "touchCount": len(cl),
                }
            )

        for cl in _cluster_fractals(frac_lows, tol):
            level = min(p for _, p in cl)
            last_idx = max(idx for idx, _ in cl)
            status = _evaluate_zone_status("ssl", level, window[last_idx + 1 :], eps=eps)
            if status == "broken":
                continue
            z_low = min(float(p) for _, p in cl)
            z_high = max(float(p) for _, p in cl)
            if z_low == z_high:
                z_low = float(level) - pad
                z_high = float(level) + pad
            zones.append(
                {
                    "kind": "eql",
                    "side": "ssl",
                    "price": round(float(level), round_digits),
                    "zoneLow": round(z_low, round_digits),
                    "zoneHigh": round(z_high, round_digits),
                    "status": status,
                    "label": "EQL",
                    "touchCount": len(cl),
                }
            )

    if session_liquidity:
        session_specs: tuple[tuple[tuple[str, ...], str, Literal["bsl", "ssl"], str], ...] = (
            (("prevDayHigh", "pdh"), "pdh", "bsl", "PDH"),
            (("prevDayLow", "pdl"), "pdl", "ssl", "PDL"),
            (("asiaHigh", "asia_high"), "asia_high", "bsl", "Asia High"),
            (("asiaLow", "asia_low"), "asia_low", "ssl", "Asia Low"),
            (("londonHigh", "london_high"), "london_high", "bsl", "London High"),
            (("londonLow", "london_low"), "london_low", "ssl", "London Low"),
            (("nyHigh", "ny_high"), "ny_high", "bsl", "NY High"),
            (("nyLow", "ny_low"), "ny_low", "ssl", "NY Low"),
        )
        for keys, kind, side, label in session_specs:
            raw_val: str | None = None
            for k in keys:
                if session_liquidity.get(k) is not None:
                    raw_val = session_liquidity[k]
                    break
            if raw_val is None:
                continue
            try:
                level = Decimal(str(raw_val).strip())
            except (InvalidOperation, ValueError, TypeError):
                continue
            if not level.is_finite() or level <= 0:
                continue
            sub = _session_subsequent_candles(window, kind)
            status = _evaluate_zone_status(side, level, sub, eps=eps)
            if status == "broken":
                continue
            lvl_f = float(level)
            zones.append(
                {
                    "kind": kind,
                    "side": side,
                    "price": round(lvl_f, round_digits),
                    "zoneLow": round(lvl_f - pad, round_digits),
                    "zoneHigh": round(lvl_f + pad, round_digits),
                    "status": status,
                    "label": label,
                    "touchCount": 1,
                }
            )

    zones.sort(
        key=lambda z: (
            abs(Decimal(str(z["price"])) - last_close),
            0 if z["status"] == "untested" else 1,
        )
    )
    return zones[:8]


@dataclass(frozen=True, slots=True)
class _SessionVolumeProfile:
    poc: Decimal
    vah: Decimal
    val: Decimal
    poc_volume_share_pct: Decimal


def _price_to_bin_index(price: Decimal, bin_size: Decimal) -> int:
    return int((price / bin_size).to_integral_value(rounding=ROUND_HALF_UP))


def _compute_session_profile(
    bars: Sequence[TradingCandle],
    *,
    bin_size: Decimal,
    value_area_pct: Decimal,
    min_range_fallback: Decimal = Decimal("0.05"),
) -> _SessionVolumeProfile | None:
    if not bars or bin_size <= Decimal("0") or value_area_pct <= Decimal("0"):
        return None

    bin_volumes: dict[int, Decimal] = {}
    raw_total_vol = Decimal("0")
    total_tp_vol = Decimal("0")
    day_high: Decimal | None = None
    day_low: Decimal | None = None
    three = Decimal("3")

    for c in bars:
        raw_h = Decimal(c.high)
        raw_l = Decimal(c.low)
        hi = max(raw_h, raw_l)
        lo = min(raw_h, raw_l)
        cl = Decimal(c.close)
        vol = _parse_positive_volume(c.volume)
        eff_vol = vol if vol is not None else max(hi - lo, min_range_fallback)
        if eff_vol <= Decimal("0"):
            continue

        day_high = hi if day_high is None else max(day_high, hi)
        day_low = lo if day_low is None else min(day_low, lo)
        tp = (hi + lo + cl) / three
        total_tp_vol += tp * eff_vol
        raw_total_vol += eff_vol

        lo_idx = _price_to_bin_index(lo, bin_size)
        hi_idx = _price_to_bin_index(hi, bin_size)
        if hi_idx < lo_idx:
            lo_idx, hi_idx = hi_idx, lo_idx
        span = hi_idx - lo_idx + 1
        per_bin = eff_vol / Decimal(span)
        for idx in range(lo_idx, hi_idx + 1):
            bin_volumes[idx] = bin_volumes.get(idx, Decimal("0")) + per_bin

    if not bin_volumes or raw_total_vol <= Decimal("0") or day_high is None or day_low is None:
        return None

    total_bin_vol = sum(bin_volumes.values(), Decimal("0"))
    if total_bin_vol <= Decimal("0"):
        return None

    session_vwap = total_tp_vol / raw_total_vol
    session_mid = (day_high + day_low) / Decimal("2")
    last_close = Decimal(bars[-1].close)

    poc_idx = min(
        bin_volumes,
        key=lambda idx: (
            -bin_volumes[idx],
            abs(Decimal(idx) * bin_size - session_vwap),
            abs(Decimal(idx) * bin_size - session_mid),
            abs(Decimal(idx) * bin_size - last_close),
            idx,
        ),
    )
    poc_vol = bin_volumes[poc_idx]

    min_idx = min(bin_volumes)
    max_idx = max(bin_volumes)
    if (max_idx - min_idx) <= 50000:
        grid_indices = list(range(min_idx, max_idx + 1))
    else:
        grid_indices = sorted(bin_volumes)

    vols = [bin_volumes.get(idx, Decimal("0")) for idx in grid_indices]
    pos = grid_indices.index(poc_idx)
    lo_pos = pos
    hi_pos = pos
    cum_vol = vols[pos]
    target_vol = total_bin_vol * min(value_area_pct, Decimal("1"))
    eps = total_bin_vol * Decimal("1e-12")
    n = len(grid_indices)

    while (cum_vol + eps) < target_vol and (lo_pos > 0 or hi_pos < n - 1):
        up_count = min(2, (n - 1) - hi_pos)
        dn_count = min(2, lo_pos)
        up_sum = sum(vols[hi_pos + 1 : hi_pos + 1 + up_count], Decimal("0"))
        dn_sum = sum(vols[lo_pos - dn_count : lo_pos], Decimal("0"))

        if up_count == 0 and dn_count == 0:
            break
        if up_count == 0:
            take_up = False
        elif dn_count == 0:
            take_up = True
        elif up_sum > dn_sum:
            take_up = True
        elif dn_sum > up_sum:
            take_up = False
        else:
            adj_up = vols[hi_pos + 1]
            adj_dn = vols[lo_pos - 1]
            if adj_up != adj_dn:
                take_up = adj_up > adj_dn
            else:
                up_dist = abs(Decimal(grid_indices[hi_pos + 1]) * bin_size - session_vwap)
                dn_dist = abs(Decimal(grid_indices[lo_pos - 1]) * bin_size - session_vwap)
                take_up = up_dist <= dn_dist

        if take_up:
            for _ in range(up_count):
                if (cum_vol + eps) >= target_vol:
                    break
                hi_pos += 1
                cum_vol += vols[hi_pos]
        else:
            for _ in range(dn_count):
                if (cum_vol + eps) >= target_vol:
                    break
                lo_pos -= 1
                cum_vol += vols[lo_pos]

    while lo_pos < pos and vols[lo_pos] <= Decimal("0"):
        lo_pos += 1
    while hi_pos > pos and vols[hi_pos] <= Decimal("0"):
        hi_pos -= 1

    poc_price = Decimal(poc_idx) * bin_size
    vah_price = Decimal(grid_indices[hi_pos]) * bin_size
    val_price = Decimal(grid_indices[lo_pos]) * bin_size
    share_pct = (poc_vol / total_bin_vol) * Decimal("100")
    return _SessionVolumeProfile(
        poc=poc_price,
        vah=vah_price,
        val=val_price,
        poc_volume_share_pct=share_pct,
    )


def compute_volume_profile(
    candles: Sequence[TradingCandle],
    *,
    now: datetime | None = None,
    bin_size: Decimal | None = None,
    value_area_pct: Decimal = Decimal("0.70"),
    h1_candles: Sequence[TradingCandle] | None = None,
    instrument: str = "XAUUSD",
) -> dict[str, object] | None:
    """Compute UTC Session Volume Profile (POC, VAH, VAL) and prior-day Naked POC (pPOC)."""
    profile = get_instrument_profile(instrument)
    eff_bin_size = bin_size if bin_size is not None else profile.volume_profile_bin
    if not candles or eff_bin_size <= Decimal("0") or value_area_pct <= Decimal("0"):
        return None
    round_digits = max(3, profile.point_digits)
    dist_digits = profile.point_digits
    min_range_fallback = Decimal("0.05") if profile.symbol == "XAUUSD" else profile.zone_eps

    day_seconds = 86400
    ordered = sorted(candles, key=lambda c: c.time)
    by_day: dict[int, list[TradingCandle]] = {}
    for c in ordered:
        by_day.setdefault(c.time // day_seconds, []).append(c)

    last_day = ordered[-1].time // day_seconds
    if now is not None:
        today = int(now.astimezone(UTC).timestamp()) // day_seconds
        current_day = today if by_day.get(today) else last_day
    else:
        current_day = last_day

    session_bars = by_day.get(current_day, [])
    if len(session_bars) < 3:
        return None

    cur_profile = _compute_session_profile(
        session_bars,
        bin_size=eff_bin_size,
        value_area_pct=value_area_pct,
        min_range_fallback=min_range_fallback,
    )
    if cur_profile is None:
        return None

    h1_by_day: dict[int, list[TradingCandle]] = {}
    if h1_candles:
        for c in sorted(h1_candles, key=lambda x: x.time):
            h1_by_day.setdefault(c.time // day_seconds, []).append(c)

    prior_days_c = sorted(d for d in by_day if d < current_day)
    prev_bars: list[TradingCandle] = []
    if prior_days_c:
        cand_prev = by_day[prior_days_c[-1]]
        if len(cand_prev) >= 3:
            prev_bars = cand_prev
        else:
            h1_prior_days = sorted(d for d in h1_by_day if d < current_day)
            if h1_prior_days and len(h1_by_day[h1_prior_days[-1]]) > len(cand_prev):
                prev_bars = h1_by_day[h1_prior_days[-1]]
            else:
                prev_bars = cand_prev
    elif h1_by_day:
        h1_prior_days = sorted(d for d in h1_by_day if d < current_day)
        if h1_prior_days:
            prev_bars = h1_by_day[h1_prior_days[-1]]

    prev_profile = (
        _compute_session_profile(
            prev_bars,
            bin_size=eff_bin_size,
            value_area_pct=value_area_pct,
            min_range_fallback=min_range_fallback,
        )
        if prev_bars
        else None
    )

    prev_day_poc: float | None = None
    prev_day_vah: float | None = None
    prev_day_val: float | None = None
    prev_day_poc_naked = False
    if prev_profile is not None:
        prev_day_poc = round(float(prev_profile.poc), round_digits)
        prev_day_vah = round(float(prev_profile.vah), round_digits)
        prev_day_val = round(float(prev_profile.val), round_digits)
        session_start = session_bars[0].time
        early_today_bars = [
            c for c in h1_by_day.get(current_day, []) if c.time < session_start
        ]
        touch_bars = [*early_today_bars, *session_bars]
        prev_day_poc_naked = not any(
            min(Decimal(c.low), Decimal(c.high))
            <= prev_profile.poc
            <= max(Decimal(c.low), Decimal(c.high))
            for c in touch_bars
        )

    last_close = Decimal(session_bars[-1].close)
    if abs(last_close - cur_profile.poc) <= eff_bin_size:
        price_position = "at_poc"
    elif last_close > cur_profile.vah:
        price_position = "above_vah"
    elif last_close < cur_profile.val:
        price_position = "below_val"
    else:
        price_position = "inside_va"

    distance_from_poc_usd = round(float(last_close - cur_profile.poc), dist_digits)
    value_area_width_usd = round(
        float(max(Decimal("0"), cur_profile.vah - cur_profile.val)), dist_digits
    )
    poc_share_pct = round(
        float(
            min(
                Decimal("100"),
                max(Decimal("0"), cur_profile.poc_volume_share_pct),
            )
        ),
        2,
    )
    source_day = datetime.fromtimestamp(current_day * day_seconds, UTC).date().isoformat()

    return {
        "poc": round(float(cur_profile.poc), round_digits),
        "vah": round(float(cur_profile.vah), round_digits),
        "val": round(float(cur_profile.val), round_digits),
        "prevDayPoc": prev_day_poc,
        "prevDayVah": prev_day_vah,
        "prevDayVal": prev_day_val,
        "prevDayPocNaked": prev_day_poc_naked,
        "pricePosition": price_position,
        "distanceFromPocUsd": distance_from_poc_usd,
        "valueAreaWidthUsd": value_area_width_usd,
        "pocVolumeSharePct": poc_share_pct,
        "sourceDay": source_day,
    }


def _session_for_chart(
    now: datetime,
) -> Literal["ASIA", "LONDON", "LONDON_NY_OVERLAP", "NEW_YORK", "OFF_HOURS"]:
    h = now.astimezone(UTC).hour
    if 12 <= h < 16:
        return "LONDON_NY_OVERLAP"
    if 7 <= h < 12:
        return "LONDON"
    if 16 <= h < 21:
        return "NEW_YORK"
    if 0 <= h < 7:
        return "ASIA"
    return "OFF_HOURS"


def _build_market_context(
    candles: Sequence[TradingCandle],
    h1_trend: TrendBias | None,
    m15_trend: TrendBias | None,
    cfg: IndicatorSettings,
    ref_now: datetime,
) -> dict[str, object]:
    own_trend = compute_trend_bias(candles, cfg.ema_periods)
    adx_val = compute_adx(candles, cfg.adx_period)
    rvol_val, vol_state = compute_volume_metrics(candles, 20)
    if adx_val is not None and adx_val >= Decimal("25") and own_trend == "bullish":
        regime: Literal["trending_bull", "trending_bear", "ranging"] = "trending_bull"
    elif adx_val is not None and adx_val >= Decimal("25") and own_trend == "bearish":
        regime = "trending_bear"
    else:
        regime = "ranging"
    return {
        "h1Trend": h1_trend,
        "m15Trend": m15_trend,
        "ownTrend": own_trend,
        "adx": round(float(adx_val), 2) if adx_val is not None else None,
        "rvol": round(float(rvol_val), 2) if rvol_val is not None else None,
        "volumeState": vol_state,
        "session": _session_for_chart(ref_now),
        "regime": regime,
    }


def build_chart_structures(
    candles: Sequence[TradingCandle],
    timeframe: Timeframe,
    h1_candles: Sequence[TradingCandle] | None = None,
    *,
    now: datetime | None = None,
    instrument: str = "XAUUSD",
    m15_candles: Sequence[TradingCandle] | None = None,
    settings: IndicatorSettings | None = None,
) -> dict[str, object]:
    """Build active chart structure overlays (FVGs, liquidity zones, pattern markers, VP).

    Honours the persisted indicator settings so the chart and the AI context agree.
    """
    cfg = settings or get_indicator_settings()
    if not candles:
        return {
            "fvgs": [],
            "liquidityZones": [],
            "patternMarkers": [],
            "volumeProfile": None,
            "marketContext": None,
        }
    atr14 = compute_atr(candles, cfg.atr_period)
    fvgs = _active_fvg_chart_list(
        timeframe, candles, lookback=40, max_per_side=3, instrument=instrument
    )
    h1_src = h1_candles if h1_candles is not None else (candles if timeframe == "H1" else [])
    ref_now = now or datetime.fromtimestamp(candles[-1].time, tz=UTC)
    session_liq = (
        compute_session_liquidity_levels(h1_src, ref_now, instrument=instrument)
        if h1_src
        else None
    )
    liquidity_zones = (
        detect_liquidity_zones(
            candles, atr14=atr14, session_liquidity=session_liq, instrument=instrument
        )
        if cfg.liquidity_zones_enabled
        else []
    )
    ema_periods = cfg.ema_periods
    if timeframe == "H1":
        h1_trend = compute_trend_bias(candles, ema_periods)
    else:
        h1_trend = compute_trend_bias(h1_src, ema_periods) if h1_src else None
    if timeframe == "M15":
        m15_trend = compute_trend_bias(candles, ema_periods)
    elif timeframe in ("M1", "M5"):
        m15_src = list(m15_candles) if m15_candles else resample_candles(candles, 900)
        m15_trend = compute_trend_bias(m15_src, ema_periods) if m15_src else None
    elif m15_candles:
        m15_trend = compute_trend_bias(m15_candles, ema_periods)
    else:
        m15_trend = None
    pattern_markers = detect_recent_pattern_markers(
        candles,
        timeframe=timeframe,
        atr14=atr14,
        lookback=30,
        instrument=instrument,
        h1_trend=h1_trend,
        m15_trend=m15_trend,
        sweep_filter=cfg.sweep_filter,
        tweezer_enabled=cfg.tweezer_enabled,
    )
    volume_profile = (
        compute_volume_profile(
            candles,
            now=ref_now,
            h1_candles=h1_src if h1_src else None,
            instrument=instrument,
            value_area_pct=Decimal(cfg.value_area_pct) / Decimal(100),
        )
        if cfg.volume_profile_enabled
        else None
    )
    market_context = _build_market_context(candles, h1_trend, m15_trend, cfg, ref_now)
    return {
        "fvgs": fvgs,
        "liquidityZones": liquidity_zones,
        "patternMarkers": pattern_markers,
        "volumeProfile": volume_profile,
        "marketContext": market_context,
    }
