"""Zero-token counterfactual diagnostic for the 2x-loss auto-audit.

Given recent candles and the failed trades, it answers: were the trades against the H1/M15
trend, was the SL tight relative to ATR, did spread eat the target, and was the market choppy
(two-way whipsaw)? Pure computation, no LLM.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from app.bot.quant import compute_atr, compute_trend_bias
from app.schemas.trading import TradingCandle

SL_TIGHT_RATIO = 0.8
SPREAD_HEAVY_RATIO = 0.15
CHOPPY_CI = 61.8
WHIPSAW_HIGH = 0.55


@dataclass(slots=True)
class Bar:
    ts: int
    o: float
    h: float
    lo: float
    c: float
    volume: float = 0.0
    spread: float | None = None
    _tc: TradingCandle | None = field(default=None, repr=False, compare=False)

    def candle(self, digits: int = 5) -> TradingCandle:
        """Cached quant-compatible candle (volume kept so VWAP/VP weight by tick volume)."""
        if self._tc is None:
            self._tc = TradingCandle(
                time=self.ts,
                open=f"{self.o:.{digits}f}",
                high=f"{self.h:.{digits}f}",
                low=f"{self.lo:.{digits}f}",
                close=f"{self.c:.{digits}f}",
                volume=str(int(self.volume)) if self.volume > 0 else None,
            )
        return self._tc


def resample(bars: Sequence[Bar], tf_seconds: int) -> list[Bar]:
    """Aggregate sorted lower-TF bars into ``tf_seconds`` buckets aligned to the epoch."""
    out: list[Bar] = []
    cur: Bar | None = None
    for b in bars:
        bucket = (b.ts // tf_seconds) * tf_seconds
        if cur is None or cur.ts != bucket:
            if cur is not None:
                out.append(cur)
            cur = Bar(bucket, b.o, b.h, b.lo, b.c, b.volume, b.spread)
            continue
        if b.h > cur.h:
            cur.h = b.h
        if b.lo < cur.lo:
            cur.lo = b.lo
        cur.c = b.c
        cur.volume += b.volume
        if b.spread is not None:
            cur.spread = b.spread if cur.spread is None else max(cur.spread, b.spread)
    if cur is not None:
        out.append(cur)
    return out


def choppiness_index(bars: Sequence[Bar], n: int = 14) -> float | None:
    if len(bars) < n + 1:
        return None
    window = bars[-(n + 1) :]
    trs = [
        max(b.h - b.lo, abs(b.h - p.c), abs(b.lo - p.c))
        for p, b in zip(window, window[1:], strict=False)
    ]
    hi = max(b.h for b in window[1:])
    lo = min(b.lo for b in window[1:])
    if hi <= lo or sum(trs) <= 0:
        return None
    return 100.0 * math.log10(sum(trs) / (hi - lo)) / math.log10(n)


def whipsaw_index(bars: Sequence[Bar], atr: float | None, noise_atr: float = 0.1) -> float | None:
    """Share of meaningful close-to-close moves that reverse the previous move's direction."""
    if len(bars) < 3:
        return None
    floor = (atr or 0.0) * noise_atr
    signs = [
        1 if b.c - a.c > 0 else -1
        for a, b in zip(bars, bars[1:], strict=False)
        if abs(b.c - a.c) > floor
    ]
    if len(signs) < 2:
        return None
    flips = sum(1 for a, b in zip(signs, signs[1:], strict=False) if a != b)
    return flips / (len(signs) - 1)


def two_way_ratio(bars: Sequence[Bar], atr: float | None, k: float = 0.35) -> float | None:
    if not bars or not atr:
        return None
    both = sum(
        1 for b in bars if b.h - max(b.o, b.c) >= k * atr and min(b.o, b.c) - b.lo >= k * atr
    )
    return both / len(bars)


def _atr(bars: Sequence[Bar], digits: int) -> float | None:
    val = compute_atr([b.candle(digits) for b in bars], 14)
    return float(val) if val is not None else None


def _aligned(side: str, trend: str) -> bool | None:
    if trend == "ranging":
        return None
    return (side == "buy") == (trend == "bullish")


def run_diagnostic(
    *,
    symbol: str,
    hours: int,
    m5: Sequence[Bar],
    m15: Sequence[Bar],
    h1: Sequence[Bar],
    failed_trades: Sequence[dict[str, Any]],
    default_spread: float,
    digits: int,
) -> dict[str, Any]:
    h1_trend = compute_trend_bias([b.candle(digits) for b in h1[-120:]]) if h1 else "ranging"
    m15_trend = compute_trend_bias([b.candle(digits) for b in m15[-120:]]) if m15 else "ranging"
    atr15 = _atr(m15, digits)
    atr5 = _atr(m5, digits)
    ci = choppiness_index(m15)
    whip = whipsaw_index(m5, atr5)
    two_way = two_way_ratio(m15, atr15)
    spreads = [b.spread for b in m5 if b.spread is not None]
    spread = sum(spreads) / len(spreads) if spreads else default_spread

    trades_out: list[dict[str, Any]] = []
    flag_counts: dict[str, int] = {}
    for raw in failed_trades:
        side = str(raw.get("side", "")).lower()
        entry = float(raw["entry"] if "entry" in raw else raw["entryPrice"])
        sl_raw = raw.get("sl", raw.get("stopLoss"))
        tp_raw = raw.get("tp", raw.get("takeProfit"))
        sl = float(sl_raw) if sl_raw is not None else None
        tp = float(tp_raw) if tp_raw is not None else None
        sl_dist = abs(entry - sl) if sl is not None else None
        target = abs(tp - entry) if tp is not None else sl_dist
        sl_atr = sl_dist / atr15 if sl_dist and atr15 else None
        spread_target = spread / target if target else None
        flags: list[str] = []
        if _aligned(side, h1_trend) is False:
            flags.append("counter_trend_h1")
        if _aligned(side, m15_trend) is False:
            flags.append("counter_trend_m15")
        if sl_atr is not None and sl_atr < SL_TIGHT_RATIO:
            flags.append("sl_too_tight")
        if spread_target is not None and spread_target > SPREAD_HEAVY_RATIO:
            flags.append("spread_heavy")
        for f in flags:
            flag_counts[f] = flag_counts.get(f, 0) + 1
        trades_out.append(
            {
                "side": side,
                "entry": entry,
                "sl": sl,
                "tp": tp,
                "slDistance": sl_dist,
                "slAtrRatio": round(sl_atr, 4) if sl_atr is not None else None,
                "spreadTargetRatio": round(spread_target, 4) if spread_target is not None else None,
                "alignedH1": _aligned(side, h1_trend),
                "alignedM15": _aligned(side, m15_trend),
                "flags": flags,
            }
        )
    market_flags: list[str] = []
    if ci is not None and ci > CHOPPY_CI:
        market_flags.append("choppy_market")
    if whip is not None and whip > WHIPSAW_HIGH:
        market_flags.append("two_way_whipsaw")
    return {
        "symbol": symbol,
        "hours": hours,
        "tokens": 0,
        "bars": {"M5": len(m5), "M15": len(m15), "H1": len(h1)},
        "trend": {"H1": h1_trend, "M15": m15_trend},
        "atr": {
            "M15": round(atr15, 6) if atr15 is not None else None,
            "M5": round(atr5, 6) if atr5 is not None else None,
        },
        "spreadAvg": round(spread, 6),
        "choppinessIndex": round(ci, 4) if ci is not None else None,
        "whipsawIndex": round(whip, 4) if whip is not None else None,
        "twoWayRatio": round(two_way, 4) if two_way is not None else None,
        "failedTrades": trades_out,
        "flagCounts": flag_counts,
        "marketFlags": market_flags,
    }


__all__ = [
    "Bar",
    "choppiness_index",
    "resample",
    "run_diagnostic",
    "two_way_ratio",
    "whipsaw_index",
]
