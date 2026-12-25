"""Lightweight OHLC bar type, timeframe helpers and resampling for the backtest engine.

Bars are float based for speed. ``ts`` is the UTC epoch of the bar open; a bar is only
known (closed) at ``ts + tf_seconds``. The conversion to ``TradingCandle`` (Decimal strings
used by ``app.bot.quant``) is cached per bar so quant functions can be reused cheaply.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from app.schemas.trading import TradingCandle

TF = Literal["M1", "M5", "M15", "H1", "H4"]
TIMEFRAMES: tuple[TF, ...] = ("M1", "M5", "M15", "H1", "H4")
TF_SECONDS: dict[str, int] = {"M1": 60, "M5": 300, "M15": 900, "H1": 3600, "H4": 14400}
WIB_OFFSET = 7 * 3600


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

    def shifted_candle(self, offset: int, digits: int = 5) -> TradingCandle:
        """Candle with ``time`` shifted by ``offset`` seconds (WIB-day reuse of UTC-day helpers)."""
        base = self.candle(digits)
        return TradingCandle(
            time=base.time + offset,
            open=base.open,
            high=base.high,
            low=base.low,
            close=base.close,
            volume=base.volume,
        )


def parse_epoch(raw: Any) -> int:
    """Accept epoch seconds/milliseconds, ISO strings or datetimes and return epoch seconds."""
    if isinstance(raw, datetime):
        dt = raw if raw.tzinfo else raw.replace(tzinfo=UTC)
        return int(dt.timestamp())
    if isinstance(raw, int | float):
        val = int(raw)
        return val // 1000 if val > 10_000_000_000 else val
    text = str(raw).strip()
    if text.lstrip("-").isdigit():
        return parse_epoch(int(text))
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return parse_epoch(dt)


def bar_from_mapping(row: Mapping[str, Any]) -> Bar:
    """Normalize a provider/Exness candle dict into a ``Bar``.

    Accepted keys: ``time``|``timestamp``|``ts_open``; ``open/high/low/close`` (or o/h/l/c);
    ``volume``|``tick_volume``; ``spread`` in price units (optional).
    """
    raw_ts = next((row[k] for k in ("ts_open", "time", "timestamp", "t") if k in row), None)
    if raw_ts is None:
        raise ValueError("candle row has no time field")

    def num(*keys: str) -> float:
        for k in keys:
            if k in row and row[k] is not None:
                return float(row[k])
        raise ValueError(f"candle row missing {keys[0]}")

    vol = row.get("tick_volume", row.get("volume"))
    spread = row.get("spread")
    bar = Bar(
        ts=parse_epoch(raw_ts),
        o=num("open", "o"),
        h=num("high", "h"),
        lo=num("low", "l", "lo"),
        c=num("close", "c"),
        volume=float(vol) if vol not in (None, "") else 0.0,
        spread=float(spread) if spread not in (None, "") else None,
    )
    if bar.h < max(bar.o, bar.c) or bar.lo > min(bar.o, bar.c) or bar.h < bar.lo:
        raise ValueError(f"inconsistent OHLC at ts={bar.ts}")
    return bar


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


def complete_frames(frames: Mapping[str, Iterable[Bar]]) -> dict[str, list[Bar]]:
    """Return sorted bars for every timeframe, deriving missing ones from the finest available.

    Derived higher-TF bars keep the bucket open as ``ts``; the cursor only reveals them once
    ``ts + tf`` has passed, so a partially built last bucket is never visible early.
    """
    out: dict[str, list[Bar]] = {}
    for tf in TIMEFRAMES:
        rows = sorted(frames.get(tf, ()) or (), key=lambda b: b.ts)
        out[tf] = rows
    for i, tf in enumerate(TIMEFRAMES):
        if out[tf]:
            continue
        finer = next((out[f] for f in reversed(TIMEFRAMES[:i]) if out[f]), None)
        if finer:
            out[tf] = resample(finer, TF_SECONDS[tf])
    return out


def wib_hour(ts: int) -> int:
    return ((ts + WIB_OFFSET) % 86400) // 3600


def wib_day(ts: int) -> int:
    """Integer WIB day index (days since epoch in WIB)."""
    return (ts + WIB_OFFSET) // 86400


SESSION_NAMES: tuple[str, ...] = ("asia", "london", "newyork", "off")


def wib_session(ts: int) -> str:
    """WIB session label: asia 06-14, london 14-19, newyork 19-04, off 04-06 (WIB clock)."""
    h = wib_hour(ts)
    if 6 <= h < 14:
        return "asia"
    if 14 <= h < 19:
        return "london"
    if h >= 19 or h < 4:
        return "newyork"
    return "off"
