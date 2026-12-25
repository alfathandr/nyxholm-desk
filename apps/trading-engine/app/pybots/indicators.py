"""Pure, deterministic indicator math for the Python bots (floats, no I/O).

Every function takes plain sequences and returns ``None`` when there is not enough data, so a
caller can turn missing history into ``BLOCKED_NO_DATA`` instead of trading on garbage.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from statistics import median

EPS = 1e-12


@dataclass(frozen=True, slots=True)
class Bar:
    t: int  # bar open time, unix seconds (UTC)
    o: float
    h: float
    l: float  # noqa: E741 - OHLC convention
    c: float
    v: float = 0.0

    @property
    def range(self) -> float:
        return self.h - self.l

    @property
    def body(self) -> float:
        return abs(self.c - self.o)

    @property
    def upper_wick(self) -> float:
        return self.h - max(self.o, self.c)

    @property
    def lower_wick(self) -> float:
        return min(self.o, self.c) - self.l


def ema_series(values: Sequence[float], period: int) -> list[float]:
    """EMA seeded with the SMA of the first ``period`` values; empty if too short."""
    if period <= 0 or len(values) < period:
        return []
    k = 2.0 / (period + 1.0)
    seed = sum(values[:period]) / period
    out = [seed]
    for v in values[period:]:
        out.append(out[-1] + k * (v - out[-1]))
    return out


def ema(values: Sequence[float], period: int) -> float | None:
    s = ema_series(values, period)
    return s[-1] if s else None


def true_ranges(bars: Sequence[Bar]) -> list[float]:
    out: list[float] = []
    for i, b in enumerate(bars):
        if i == 0:
            out.append(b.h - b.l)
        else:
            pc = bars[i - 1].c
            out.append(max(b.h - b.l, abs(b.h - pc), abs(b.l - pc)))
    return out


def atr_series(bars: Sequence[Bar], period: int = 14) -> list[float]:
    """Wilder ATR series (first value = SMA of the first ``period`` true ranges)."""
    tr = true_ranges(bars)
    if period <= 0 or len(tr) < period + 1:
        return []
    tr = tr[1:]  # first TR has no previous close
    first = sum(tr[:period]) / period
    out = [first]
    for v in tr[period:]:
        out.append((out[-1] * (period - 1) + v) / period)
    return out


def atr(bars: Sequence[Bar], period: int = 14) -> float | None:
    s = atr_series(bars, period)
    return s[-1] if s else None


def atr_ratio(bars: Sequence[Bar], period: int = 14, baseline: int = 50) -> float | None:
    """ATR(period) / EMA(ATR, baseline); falls back to a shorter baseline on thin history."""
    s = atr_series(bars, period)
    if len(s) < 5:
        return None
    base_p = min(baseline, len(s))
    base = ema(s, base_p)
    if base is None or base <= EPS:
        return None
    return s[-1] / base


def adx(bars: Sequence[Bar], period: int = 14) -> float | None:
    """Wilder ADX."""
    n = len(bars)
    if n < period * 2 + 1:
        return None
    pdm: list[float] = []
    ndm: list[float] = []
    tr: list[float] = []
    for i in range(1, n):
        up = bars[i].h - bars[i - 1].h
        dn = bars[i - 1].l - bars[i].l
        pdm.append(up if up > dn and up > 0 else 0.0)
        ndm.append(dn if dn > up and dn > 0 else 0.0)
        pc = bars[i - 1].c
        tr.append(max(bars[i].h - bars[i].l, abs(bars[i].h - pc), abs(bars[i].l - pc)))

    def wilder(xs: list[float]) -> list[float]:
        s = [sum(xs[:period])]
        for v in xs[period:]:
            s.append(s[-1] - s[-1] / period + v)
        return s

    str_, spdm, sndm = wilder(tr), wilder(pdm), wilder(ndm)
    dx: list[float] = []
    for t, p, m in zip(str_, spdm, sndm, strict=True):
        if t <= EPS:
            dx.append(0.0)
            continue
        pdi = 100.0 * p / t
        ndi = 100.0 * m / t
        denom = pdi + ndi
        dx.append(0.0 if denom <= EPS else 100.0 * abs(pdi - ndi) / denom)
    if len(dx) < period:
        return None
    adx_v = sum(dx[:period]) / period
    for v in dx[period:]:
        adx_v = (adx_v * (period - 1) + v) / period
    return adx_v


def variance_ratio(closes: Sequence[float], q: int = 4, window: int = 120) -> float | None:
    """Lo-MacKinlay VR(q) on log returns over the last ``window`` closes.

    VR < 1: mean-reverting / antipersistent; VR > 1: trending / persistent.
    """
    xs = [c for c in closes[-(window + 1) :] if c > 0]
    if len(xs) < max(q * 4, 20) + 1 or q < 2:
        return None
    r1 = [math.log(xs[i] / xs[i - 1]) for i in range(1, len(xs))]
    mu = sum(r1) / len(r1)
    var1 = sum((r - mu) ** 2 for r in r1) / max(len(r1) - 1, 1)
    if var1 <= EPS:
        return None
    rq = [math.log(xs[i] / xs[i - q]) for i in range(q, len(xs))]
    varq = sum((r - q * mu) ** 2 for r in rq) / max(len(rq) - 1, 1)
    return varq / (q * var1)


def intraday_vwap(bars: Sequence[Bar], session_start_ts: int) -> float | None:
    """VWAP of typical price since ``session_start_ts``; equal weights when volume is absent."""
    num = 0.0
    den = 0.0
    for b in bars:
        if b.t < session_start_ts:
            continue
        w = b.v if b.v > 0 else 1.0
        num += (b.h + b.l + b.c) / 3.0 * w
        den += w
    return num / den if den > 0 else None


def rolling_std(values: Sequence[float], period: int) -> float | None:
    if len(values) < period or period < 2:
        return None
    xs = values[-period:]
    mu = sum(xs) / period
    return math.sqrt(sum((x - mu) ** 2 for x in xs) / (period - 1))


def vwap_zscore(bars: Sequence[Bar], vwap: float | None, period: int = 20) -> float | None:
    """(close - VWAP) / std(close - VWAP over the last ``period`` bars)."""
    if vwap is None or len(bars) < period:
        return None
    devs = [b.c - vwap for b in bars[-period:]]
    sd = rolling_std(devs, period)
    if sd is None or sd <= EPS:
        return None
    return devs[-1] / sd


def bollinger(
    closes: Sequence[float], period: int = 20, k: float = 2.0
) -> tuple[float, float, float] | None:
    if len(closes) < period:
        return None
    mid = sum(closes[-period:]) / period
    sd = rolling_std(closes, period) or 0.0
    return mid - k * sd, mid, mid + k * sd


def keltner(
    bars: Sequence[Bar], period: int = 20, k: float = 1.5
) -> tuple[float, float, float] | None:
    closes = [b.c for b in bars]
    mid = ema(closes, period)
    a = atr(bars, period)
    if mid is None or a is None:
        return None
    return mid - k * a, mid, mid + k * a


def squeeze_on(bars: Sequence[Bar], period: int = 20) -> bool | None:
    """Bollinger(20, 2) fully inside Keltner(20, 1.5)."""
    bb = bollinger([b.c for b in bars], period)
    kc = keltner(bars, period)
    if bb is None or kc is None:
        return None
    return bb[0] > kc[0] and bb[2] < kc[2]


def donchian(bars: Sequence[Bar], period: int = 20) -> tuple[float, float] | None:
    """(lowest low, highest high) of the ``period`` bars before the last one."""
    if len(bars) < period + 1:
        return None
    window = bars[-(period + 1) : -1]
    return min(b.l for b in window), max(b.h for b in window)


def clv(bar: Bar) -> float:
    """Close location value in [-1, 1]."""
    return ((bar.c - bar.l) - (bar.h - bar.c)) / max(bar.h - bar.l, EPS)


def body_ratio(bar: Bar) -> float:
    return bar.body / max(bar.range, EPS)


def swing_levels(
    bars: Sequence[Bar], lookback: int = 24, strength: int = 2
) -> tuple[float | None, float | None]:
    """Most recent confirmed swing high / swing low inside the lookback, excluding the last bar.

    A swing needs ``strength`` lower highs (higher lows) on both sides. Falls back to the
    window extreme when no fractal is confirmed.
    """
    if len(bars) < max(lookback, strength * 2 + 2):
        return None, None
    window = list(bars[-(lookback + 1) : -1])
    hi: float | None = None
    lo: float | None = None
    for i in range(len(window) - strength - 1, strength - 1, -1):
        b = window[i]
        left = window[i - strength : i]
        right = window[i + 1 : i + 1 + strength]
        if hi is None and all(b.h > x.h for x in left + right):
            hi = b.h
        if lo is None and all(b.l < x.l for x in left + right):
            lo = b.l
        if hi is not None and lo is not None:
            break
    if hi is None:
        hi = max(b.h for b in window)
    if lo is None:
        lo = min(b.l for b in window)
    return hi, lo


def signed_tick_imbalance(mids: Sequence[float]) -> tuple[float, int]:
    """OFI proxy for top-of-book CFD feeds: mean of +1/-1 mid changes (zero changes ignored).

    Returns ``(imbalance in [-1, 1], tick count)``.
    """
    ups = 0
    downs = 0
    for prev, cur in zip(mids, mids[1:], strict=False):
        if cur > prev:
            ups += 1
        elif cur < prev:
            downs += 1
    count = len(mids)
    return (ups - downs) / max(count, 1), count


def median_or_none(xs: Sequence[float]) -> float | None:
    return median(xs) if xs else None


def chandelier_long(
    bars: Sequence[Bar], period: int, mult: float, atr_value: float
) -> float | None:
    if len(bars) < period:
        return None
    return max(b.h for b in bars[-period:]) - mult * atr_value


def chandelier_short(
    bars: Sequence[Bar], period: int, mult: float, atr_value: float
) -> float | None:
    if len(bars) < period:
        return None
    return min(b.l for b in bars[-period:]) + mult * atr_value


def ratchet_sl(side: str, current_sl: float | None, candidate: float | None) -> float | None:
    """SL only ever moves toward profit: BUY max(), SELL min()."""
    if candidate is None:
        return current_sl
    if current_sl is None:
        return candidate
    return max(current_sl, candidate) if side == "buy" else min(current_sl, candidate)
