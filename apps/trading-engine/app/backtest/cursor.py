"""Zero look-ahead bar cursor and incremental indicator pipeline.

``BarCursor.advance_to(t)`` reveals, per timeframe, only bars whose close ``ts + tf <= t``. A
higher-TF bar therefore appears only after it has fully closed. ``IndicatorPipeline`` consumes
newly revealed bars incrementally (EMA, Wilder ATR, WIB-anchored VWAP) and calls the canonical
``app.bot.quant`` helpers on truncated, already-visible slices only (trend bias, sweep, pivots,
volume profile, liquidity zones). Nothing in this module can read past ``t``.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from app.backtest.bars import TF_SECONDS, TIMEFRAMES, WIB_OFFSET, Bar, complete_frames
from app.bot.quant import (
    classify_sweep,
    compute_fibonacci_pivots,
    compute_trend_bias,
    compute_volume_profile,
    detect_liquidity_zones,
)
from app.instruments import get_instrument_profile


class BarCursor:
    def __init__(self, frames: Mapping[str, Sequence[Bar]]) -> None:
        self._bars: dict[str, list[Bar]] = complete_frames(frames)
        self._closes: dict[str, list[int]] = {
            tf: [b.ts + TF_SECONDS[tf] for b in bars] for tf, bars in self._bars.items()
        }
        self._n: dict[str, int] = dict.fromkeys(TIMEFRAMES, 0)
        self.t: int = 0

    def advance_to(self, t: int) -> dict[str, int]:
        """Move the clock to ``t`` (monotonic). Returns newly revealed bar counts per TF."""
        if t < self.t:
            raise ValueError("BarCursor cannot move backwards")
        self.t = t
        revealed: dict[str, int] = {}
        for tf in TIMEFRAMES:
            n = bisect_right(self._closes[tf], t)
            revealed[tf] = n - self._n[tf]
            self._n[tf] = n
        return revealed

    def count(self, tf: str) -> int:
        return self._n[tf]

    def visible(self, tf: str, n: int | None = None) -> list[Bar]:
        end = self._n[tf]
        start = 0 if n is None else max(0, end - n)
        return self._bars[tf][start:end]

    def last(self, tf: str) -> Bar | None:
        n = self._n[tf]
        return self._bars[tf][n - 1] if n else None

    def bar_at(self, tf: str, index: int) -> Bar:
        if index >= self._n[tf]:
            raise IndexError("bar not visible yet")
        return self._bars[tf][index]

    def all_bars(self, tf: str) -> list[Bar]:
        """Full series for the *engine* clock (execution), never handed to strategies."""
        return self._bars[tf]

    def sub_bars(self, tf: str, start_ts: int, end_ts: int) -> list[Bar]:
        """Execution helper: bars of ``tf`` with ``start_ts <= ts < end_ts`` (engine-only)."""
        bars = self._bars[tf]
        lo = _first_index_ge(bars, start_ts)
        out: list[Bar] = []
        for b in bars[lo:]:
            if b.ts >= end_ts:
                break
            out.append(b)
        return out


def _first_index_ge(bars: list[Bar], ts: int) -> int:
    lo, hi = 0, len(bars)
    while lo < hi:
        mid = (lo + hi) // 2
        if bars[mid].ts < ts:
            lo = mid + 1
        else:
            hi = mid
    return lo


class IncEMA:
    """Matches ``quant.compute_ema``: SMA seed of the first ``period`` values, then EMA."""

    __slots__ = ("period", "k", "value", "_seed")

    def __init__(self, period: int) -> None:
        self.period = period
        self.k = 2.0 / (period + 1)
        self.value: float | None = None
        self._seed: list[float] = []

    def update(self, x: float) -> float | None:
        if self.value is None:
            self._seed.append(x)
            if len(self._seed) == self.period:
                self.value = sum(self._seed) / self.period
                self._seed = []
            return self.value
        self.value = x * self.k + self.value * (1.0 - self.k)
        return self.value


class IncATR:
    """Matches ``quant.compute_atr`` (Wilder, SMA seed over the first ``period`` true ranges)."""

    __slots__ = ("period", "value", "_prev_close", "_seed")

    def __init__(self, period: int = 14) -> None:
        self.period = period
        self.value: float | None = None
        self._prev_close: float | None = None
        self._seed: list[float] = []

    def update(self, b: Bar) -> float | None:
        if self._prev_close is None:
            self._prev_close = b.c
            return None
        pc = self._prev_close
        tr = max(b.h - b.lo, abs(b.h - pc), abs(b.lo - pc))
        self._prev_close = b.c
        if self.value is None:
            self._seed.append(tr)
            if len(self._seed) == self.period:
                self.value = sum(self._seed) / self.period
                self._seed = []
            return self.value
        self.value = (self.value * (self.period - 1) + tr) / self.period
        return self.value


class IndicatorPipeline:
    """Incremental per-TF indicators fed only by ``BarCursor`` visible bars."""

    def __init__(
        self,
        cursor: BarCursor,
        *,
        symbol: str = "XAUUSD",
        ema_periods: Sequence[int] = (20, 50, 200),
        atr_period: int = 14,
        vwap_anchor_wib_minutes: int = 0,
        trend_window: int = 120,
    ) -> None:
        self.cursor = cursor
        self.symbol = symbol
        self.profile = get_instrument_profile(symbol)
        self.digits = self.profile.point_digits
        self.ema_periods = tuple(int(p) for p in ema_periods)
        if len(self.ema_periods) < 2:
            raise ValueError("ema_periods needs at least fast and mid periods")
        self._ema: dict[str, dict[int, IncEMA]] = {
            tf: {p: IncEMA(p) for p in self.ema_periods} for tf in TIMEFRAMES
        }
        self._atr: dict[str, IncATR] = {tf: IncATR(atr_period) for tf in TIMEFRAMES}
        self._consumed: dict[str, int] = dict.fromkeys(TIMEFRAMES, 0)
        self._trend: dict[str, str] = {"M15": "ranging", "H1": "ranging", "H4": "ranging"}
        self._trend_window = trend_window
        self._vwap_anchor = vwap_anchor_wib_minutes * 60
        self._vwap_day: int | None = None
        self._vwap_num = 0.0
        self._vwap_den = 0.0
        self._lazy_cache: dict[str, tuple[int, Any]] = {}

    # ---- incremental core -----------------------------------------------------------------
    def sync(self) -> None:
        """Consume bars revealed since the last call."""
        for tf in TIMEFRAMES:
            n = self.cursor.count(tf)
            start = self._consumed[tf]
            if n == start:
                continue
            for b in self.cursor.visible(tf)[start:n]:
                for ema in self._ema[tf].values():
                    ema.update(b.c)
                self._atr[tf].update(b)
                if tf == "M5":
                    self._update_vwap(b)
            self._consumed[tf] = n
            if tf in self._trend:
                window = self.cursor.visible(tf, self._trend_window)
                self._trend[tf] = compute_trend_bias(
                    [x.candle(self.digits) for x in window], self.ema_periods
                )

    def _update_vwap(self, b: Bar) -> None:
        day = (b.ts + WIB_OFFSET - self._vwap_anchor) // 86400
        if day != self._vwap_day:
            self._vwap_day = day
            self._vwap_num = 0.0
            self._vwap_den = 0.0
        w = b.volume if b.volume > 0 else max(b.h - b.lo, float(self.profile.zone_eps))
        self._vwap_num += (b.h + b.lo + b.c) / 3.0 * w
        self._vwap_den += w

    def ema(self, tf: str, period: int) -> float | None:
        e = self._ema[tf].get(period)
        return e.value if e else None

    def atr(self, tf: str) -> float | None:
        return self._atr[tf].value

    def trend(self, tf: str) -> str:
        return self._trend.get(tf, "ranging")

    def vwap(self) -> float | None:
        return self._vwap_num / self._vwap_den if self._vwap_den > 0 else None

    # ---- quant reuse on truncated windows -------------------------------------------------
    def sweep(self, tf: str = "M5", lookback: int = 20) -> dict[str, object] | None:
        last = self.cursor.last(tf)
        atr = self.atr(tf)
        if last is None or atr is None or atr <= 0:
            return None
        rng = last.h - last.lo
        if rng <= 0:
            return None
        wick = max(last.h - max(last.o, last.c), min(last.o, last.c) - last.lo)
        if wick < 0.5 * atr or wick < 0.5 * rng:  # necessary condition of classify_sweep
            return None
        window = self.cursor.visible(tf, lookback + 1)
        return classify_sweep(
            [b.candle(self.digits) for b in window],
            Decimal(str(atr)),
            h1_trend=self.trend("H1"),  # type: ignore[arg-type]
            m15_trend=self.trend("M15"),  # type: ignore[arg-type]
            lookback=lookback,
        )

    def _cached(self, key: str, tf: str, fn: Any) -> Any:
        n = self.cursor.count(tf)
        hit = self._lazy_cache.get(key)
        if hit is not None and hit[0] == n:
            return hit[1]
        val = fn()
        self._lazy_cache[key] = (n, val)
        return val

    def daily_pivot(self) -> dict[str, Any] | None:
        """Fibonacci pivot from the previous completed WIB day (UTC helper on +7h shifted bars)."""

        def calc() -> dict[str, Any] | None:
            bars = self.cursor.visible("M15", 4 * 96)
            if not bars:
                return None
            shifted = [b.shifted_candle(WIB_OFFSET, self.digits) for b in bars]
            now = datetime.fromtimestamp(self.cursor.t + WIB_OFFSET, UTC)
            piv = compute_fibonacci_pivots(shifted, now=now, instrument=self.symbol)
            return piv.model_dump(by_alias=True) if piv else None

        return self._cached("pivot", "M15", calc)

    def volume_profile(self) -> dict[str, Any] | None:
        def calc() -> dict[str, Any] | None:
            bars = self.cursor.visible("M5", 2 * 288)
            if not bars:
                return None
            shifted = [b.shifted_candle(WIB_OFFSET, self.digits) for b in bars]
            now = datetime.fromtimestamp(self.cursor.t + WIB_OFFSET, UTC)
            vp = compute_volume_profile(shifted, now=now, instrument=self.symbol)
            return {k: vp.get(k) for k in ("poc", "vah", "val", "ppoc")} if vp else None

        return self._cached("vp", "M5", calc)

    def liquidity_zones(self) -> list[dict[str, object]]:
        def calc() -> list[dict[str, object]]:
            bars = self.cursor.visible("M15", 120)
            atr = self.atr("M15")
            return detect_liquidity_zones(
                [b.candle(self.digits) for b in bars],
                Decimal(str(atr)) if atr else None,
                instrument=self.symbol,
            )

        return self._cached("liq", "M15", calc)

    def snapshot(self, *, heavy: bool = False) -> dict[str, Any]:
        """Point-in-time indicator view at ``cursor.t`` (heavy adds VP/zones/pivot)."""

        def r(x: float | None) -> float | None:
            return None if x is None or math.isnan(x) else round(x, self.digits + 2)

        out: dict[str, Any] = {"t": self.cursor.t}
        for tf in ("M5", "M15", "H1"):
            last = self.cursor.last(tf)
            out[tf] = {
                "close": last.c if last else None,
                "atr": r(self.atr(tf)),
                "ema": {str(p): r(self.ema(tf, p)) for p in self.ema_periods},
            }
        out["trend"] = {tf: self.trend(tf) for tf in ("M15", "H1", "H4")}
        out["vwap"] = r(self.vwap())
        sweep = self.sweep()
        out["sweep"] = (
            {**sweep, "level": float(sweep["level"])} if sweep else None  # type: ignore[arg-type]
        )
        if heavy:
            out["dailyPivot"] = self.daily_pivot()
            out["volumeProfile"] = self.volume_profile()
            out["liquidityZones"] = self.liquidity_zones()[:8]
        return out


class SnapshotIndex:
    """Point-in-time lookup of recorded market snapshots (never returns rows after ``t``)."""

    def __init__(self, rows: Sequence[dict[str, Any]], max_age_seconds: int = 600) -> None:
        self._rows = sorted(rows, key=lambda r: int(r["ts"]))
        self._ts = [int(r["ts"]) for r in self._rows]
        self._max_age = max_age_seconds

    def at(self, t: int) -> dict[str, Any] | None:
        i = bisect_right(self._ts, t) - 1
        if i < 0:
            return None
        row = self._rows[i]
        return row if t - int(row["ts"]) <= self._max_age else None

    def orderbook_at(self, t: int) -> dict[str, Any] | str:
        row = self.at(t)
        if row is None or row.get("orderbookImbalance") is None:
            return "unavailable"
        return {"imbalance": row["orderbookImbalance"], "whaleWalls": row.get("whaleWalls")}
