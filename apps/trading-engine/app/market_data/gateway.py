"""Unified Market-Data Gateway (Vibe-Trading pattern) for XAU/USD live ticks & candles.

Responsibilities:
- Owns the single authoritative latest TickSnapshot with explicit provenance & staleness.
- Fans out ticks to frontend WebSocket subscribers, and Layer 1 Quant filter.
- Aggregates live ticks into bounded M1 / M5 / M15 / H1 / H4 OHLC candle ring buffers.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal

from app.domain import TickSnapshot, fmt_price
from app.instruments import get_instrument_profile, note_price
from app.schemas.trading import Timeframe, TradingCandle, TradingCandlesResponse

logger = logging.getLogger(__name__)
PENDING_TICKS = 20
LISTENER_WAIT_SECONDS = 0.05

TIMEFRAME_SECONDS: dict[Timeframe, int] = {
    "M1": 60,
    "M5": 300,
    "M15": 900,
    "H1": 3600,
    "H4": 14400,
}

TickListener = Callable[[TickSnapshot], Awaitable[None]]


@dataclass(slots=True)
class _Bar:
    bucket: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    ticks: int = 1


class MarketDataGateway:
    """Single shared market-data fanout and live OHLC aggregator."""

    def __init__(self, instrument: str = "XAUUSD", max_bars: int = 1000) -> None:
        self.instrument = instrument
        self._max_bars = max_bars
        self._default_point_digits: int = get_instrument_profile(instrument).point_digits
        self._latest: TickSnapshot | None = None
        self._listeners: list[TickListener] = []
        self._queues: set[asyncio.Queue[TickSnapshot]] = set()
        self._extra_queues: set[asyncio.Queue[TickSnapshot]] = set()
        self._bars: dict[Timeframe, deque[_Bar]] = {
            tf: deque(maxlen=max_bars) for tf in TIMEFRAME_SECONDS
        }
        # The previous and the running candle of every streamed instrument, built from every
        # tick. Sockets coalesce ticks, so a browser cannot work out high and low by itself.
        self._live: dict[str, dict[Timeframe, list[_Bar]]] = {}
        self.live_epoch = time.time_ns() // 1000  # changes when the bars stop being valid
        # Ticks the listeners (bots, position guard) have not seen yet, oldest dropped first.
        self._pending: deque[TickSnapshot] = deque(maxlen=PENDING_TICKS)
        self._runner: asyncio.Task[None] | None = None

    def clear_live(self) -> None:
        """Another account prices differently: forget the running candles."""
        self._live.clear()
        self._pending.clear()  # prices of another account must not reach the bots
        self.live_epoch = max(self.live_epoch + 1, time.time_ns() // 1000)

    def _update_live(self, tick: TickSnapshot) -> None:
        ts = int(tick.source_timestamp.timestamp())
        price = tick.bid
        frames = self._live.setdefault(tick.instrument, {})
        for tf, sec in TIMEFRAME_SECONDS.items():
            bucket = (ts // sec) * sec
            bars = frames.setdefault(tf, [])
            if not bars or bucket > bars[-1].bucket:
                bars.append(_Bar(bucket=bucket, open=price, high=price, low=price, close=price))
                del bars[:-2]
                continue
            for bar in bars:
                if bar.bucket == bucket:
                    bar.high = max(bar.high, price)
                    bar.low = min(bar.low, price)
                    if bar is bars[-1]:
                        bar.close = price

    def live_bars(self, instrument: str) -> dict[str, list[list[float]]]:
        """``{timeframe: [[time, open, high, low, close], ...]}``, oldest first."""
        return {
            tf: [
                [b.bucket, float(b.open), float(b.high), float(b.low), float(b.close)]
                for b in bars
            ]
            for tf, bars in self._live.get(instrument, {}).items()
        }

    def reset(self, instrument: str, point_digits: int | None = None) -> None:
        """Switch active instrument and clear latest tick and aggregated OHLC bars."""
        self.instrument = instrument
        self._latest = None
        self._default_point_digits = (
            point_digits
            if point_digits is not None
            else get_instrument_profile(instrument).point_digits
        )
        for ring in self._bars.values():
            ring.clear()

    def seed_latest(self, tick: TickSnapshot) -> None:
        """Seed latest tick and OHLC ring buffers immediately after switching active instrument."""
        self._latest = tick
        self._update_bars(tick)

    @property
    def latest_tick(self) -> TickSnapshot | None:
        return self._latest

    @property
    def feed_source(self) -> str:
        if self._latest is None:
            return "disconnected"
        return self._latest.source

    def add_listener(self, listener: TickListener) -> None:
        self._listeners.append(listener)

    def subscribe_queue(self, maxsize: int = 64) -> asyncio.Queue[TickSnapshot]:
        q: asyncio.Queue[TickSnapshot] = asyncio.Queue(maxsize=maxsize)
        self._queues.add(q)
        return q

    def unsubscribe_queue(self, q: asyncio.Queue[TickSnapshot]) -> None:
        self._queues.discard(q)

    def subscribe_extra_queue(self, maxsize: int = 128) -> asyncio.Queue[TickSnapshot]:
        q: asyncio.Queue[TickSnapshot] = asyncio.Queue(maxsize=maxsize)
        self._extra_queues.add(q)
        return q

    def unsubscribe_extra_queue(self, q: asyncio.Queue[TickSnapshot]) -> None:
        self._extra_queues.discard(q)

    def publish_extra_tick(self, tick: TickSnapshot) -> None:
        """Non-blocking fanout for streamed non-active instrument ticks."""
        self._update_live(tick)
        for q in list(self._extra_queues):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(tick)
            except asyncio.QueueFull:
                pass

    async def publish_tick(self, tick: TickSnapshot) -> None:
        """Ingest one live tick, update OHLC buckets, and fan out to subscribers."""
        note_price(tick.instrument, tick.bid)
        self._latest = tick
        self._update_bars(tick)
        self._update_live(tick)

        for q in list(self._queues):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(tick)
            except asyncio.QueueFull:
                pass

        if not self._listeners:
            return
        self._pending.append(tick)
        if self._runner is None or self._runner.done():
            self._runner = asyncio.create_task(self._run_listeners(), name="tick-listeners")
            # Normally they finish at once. A slow database or broker call must not hold up
            # the next price, so after this short wait they carry on by themselves.
            await asyncio.wait({self._runner}, timeout=LISTENER_WAIT_SECONDS)

    async def _run_listeners(self) -> None:
        while self._pending:
            tick = self._pending.popleft()
            for listener in list(self._listeners):
                try:
                    await listener(tick)
                except Exception:
                    logger.exception("Tick listener failed")

    async def close(self) -> None:
        self._pending.clear()
        if self._runner is not None and not self._runner.done():
            self._runner.cancel()
            await asyncio.gather(self._runner, return_exceptions=True)

    def _update_bars(self, tick: TickSnapshot) -> None:
        ts = int(tick.source_timestamp.timestamp())
        price = tick.bid
        for tf, sec in TIMEFRAME_SECONDS.items():
            bucket = (ts // sec) * sec
            ring = self._bars[tf]
            if ring and ring[-1].bucket == bucket:
                bar = ring[-1]
                if price > bar.high:
                    bar.high = price
                if price < bar.low:
                    bar.low = price
                bar.close = price
                bar.ticks += 1
            elif not ring or bucket > ring[-1].bucket:
                ring.append(_Bar(bucket=bucket, open=price, high=price, low=price, close=price))

    def get_candles(self, timeframe: Timeframe, count: int = 200) -> TradingCandlesResponse:
        ring = self._bars[timeframe]
        digits = self._latest.point_digits if self._latest else self._default_point_digits
        sliced = list(ring)[-count:]
        return TradingCandlesResponse(
            instrument=self.instrument,
            timeframe=timeframe,
            source=self.feed_source,
            items=[
                TradingCandle(
                    time=b.bucket,
                    open=fmt_price(b.open, digits),
                    high=fmt_price(b.high, digits),
                    low=fmt_price(b.low, digits),
                    close=fmt_price(b.close, digits),
                    volume=str(b.ticks),
                )
                for b in sliced
            ],
        )
