"""MarketDataHub: quotes, tick ring buffers and multi-timeframe candles for the Python bots.

The engine streams live ticks (WebSocket) for the *active* instrument only. For it the hub keeps
a 300 s tick ring buffer fed by the runtime tick listener and reads candles from the active
adapter (Exness). Other instruments are read through REST (M1-close quotes and
candle history) when a real account is connected, kept in the runtime's per-instrument quote
book; they have no tick stream, so tick-based signals are unavailable for them. bots
execute on them with that instrument's own quote.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from app.instruments import get_instrument_profile, normalize_instrument
from app.pybots.indicators import Bar, median_or_none

if TYPE_CHECKING:
    from app.domain import TickSnapshot

logger = logging.getLogger("nyxholm.pybots.market")

TIMEFRAMES = ("M1", "M5", "M15", "H1", "H4")
TF_SECONDS = {"M1": 60, "M5": 300, "M15": 900, "H1": 3600, "H4": 14400}
_CANDLE_TTL = {"M1": 8.0, "M5": 20.0, "M15": 45.0, "H1": 120.0, "H4": 300.0}
TICK_BUFFER_SECONDS = 300.0
SPREAD_HISTORY_SECONDS = 3600.0


@dataclass(frozen=True, slots=True)
class Quote:
    instrument: str
    bid: float
    ask: float
    observed_at: float  # unix seconds
    point_digits: int
    live: bool  # True = WebSocket tick of the active instrument
    tick: Any = None  # the TickSnapshot behind a live quote (for execution)

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2.0

    @property
    def spread(self) -> float:
        return max(self.ask - self.bid, 0.0)

    def age_ms(self, now: float | None = None) -> int:
        return int(max((now if now is not None else time.time()) - self.observed_at, 0.0) * 1000)


def parse_bar_ts(raw: Any) -> int:
    """Unix seconds of a candle time (epoch s/ms or ISO)."""
    return _parse_ts(raw)


def _parse_ts(raw: Any) -> int:
    if isinstance(raw, (int, float)):
        v = float(raw)
        return int(v / 1000 if v > 1e12 else v)
    s = str(raw).strip()
    if s.isdigit():
        return _parse_ts(int(s))
    return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())


def parse_bars(raw: list[dict[str, Any]]) -> list[Bar]:
    """Candles of the Exness API, oldest first; rows it sent incomplete are left out."""
    by_t: dict[int, Bar] = {}
    for c in raw:
        try:
            t = _parse_ts(c.get("time") if "time" in c else c.get("timestamp"))
            by_t[t] = Bar(
                t,
                float(c["open"]),
                float(c["high"]),
                float(c["low"]),
                float(c["close"]),
                float(c.get("volume") or c.get("tickVolume") or 0.0),
            )
        except (KeyError, TypeError, ValueError):
            continue
    return [by_t[t] for t in sorted(by_t)]


class _InstrumentFeed:
    def __init__(self) -> None:
        self.ticks: deque[tuple[float, float, float]] = deque()  # (ts, bid, ask)
        self.spreads: deque[tuple[float, float]] = deque()  # (ts, spread)
        self.last_quote: Quote | None = None


class MarketDataHub:
    def __init__(self, runtime: Any) -> None:
        self._rt = runtime
        self._feeds: dict[str, _InstrumentFeed] = {}
        self._candles: dict[tuple[str, str], tuple[float, list[Bar]]] = {}
        self._candle_buckets: dict[tuple[str, str], int] = {}
        self._asked: dict[tuple[str, str], int] = {}  # how many candles the cached read asked for
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}

    # -- feed -----------------------------------------------------------------------------------

    def _feed(self, instrument: str) -> _InstrumentFeed:
        canon = normalize_instrument(instrument)
        if canon not in self._feeds:
            self._feeds[canon] = _InstrumentFeed()
        return self._feeds[canon]

    def on_tick(self, tick: TickSnapshot) -> None:
        """Runtime tick listener (active instrument)."""
        try:
            canon = normalize_instrument(tick.instrument)
            ts = tick.observed_at.timestamp()
            bid = float(tick.bid)
            ask = float(tick.ask)
        except Exception:  # pragma: no cover - defensive
            return
        self.record_quote(Quote(canon, bid, ask, ts, tick.point_digits, live=True, tick=tick))

    def record_quote(self, q: Quote) -> None:
        feed = self._feed(q.instrument)
        feed.last_quote = q
        if q.live:
            feed.ticks.append((q.observed_at, q.bid, q.ask))
        feed.spreads.append((q.observed_at, q.spread))
        cutoff = q.observed_at - TICK_BUFFER_SECONDS
        while feed.ticks and feed.ticks[0][0] < cutoff:
            feed.ticks.popleft()
        s_cut = q.observed_at - SPREAD_HISTORY_SECONDS
        while feed.spreads and feed.spreads[0][0] < s_cut:
            feed.spreads.popleft()

    def active_instrument(self) -> str:
        return normalize_instrument(self._rt.market_data.instrument)

    async def quote(self, instrument: str) -> Quote | None:
        canon = normalize_instrument(instrument)
        if canon == self.active_instrument():
            tick = self._rt.market_data.latest_tick
            if tick is None or normalize_instrument(tick.instrument) != canon:
                return None
            q = Quote(
                canon,
                float(tick.bid),
                float(tick.ask),
                tick.observed_at.timestamp(),
                tick.point_digits,
                live=True,
                tick=tick,
            )
            feed = self._feed(canon)
            if feed.last_quote is None or feed.last_quote.observed_at < q.observed_at:
                self.record_quote(q)
            return q
        return await self._rest_quote(canon)

    async def _rest_quote(self, canon: str) -> Quote | None:
        """Quote of a non-active instrument from the runtime's per-instrument book, polled from
        Exness REST when a real account offers the symbol. The quote time is the real data time
        (never the fetch time), so a stale quote stays stale and execution refuses it."""
        refresh = getattr(self._rt, "refresh_instrument_quote", None)
        lookup = getattr(self._rt, "quote_for_instrument", None)
        tick = None
        if callable(refresh):
            try:
                tick = await refresh(canon)
            except Exception as exc:
                logger.debug("quote poll %s failed: %s", canon, exc)
                tick = None
        if tick is None and callable(lookup):
            tick = lookup(canon)
        if tick is None or normalize_instrument(tick.instrument) != canon:
            return None
        q = Quote(
            canon,
            float(tick.bid),
            float(tick.ask),
            tick.observed_at.timestamp(),
            tick.point_digits or get_instrument_profile(canon).point_digits,
            live=tick.source == "exness_ws",
            tick=tick,
        )
        feed = self._feed(canon)
        if feed.last_quote is None or feed.last_quote.observed_at < q.observed_at:
            self.record_quote(q)
        elif feed.last_quote.observed_at == q.observed_at:
            return feed.last_quote
        return q

    def tick_mids(
        self, instrument: str, window_sec: float, now: float | None = None
    ) -> list[float]:
        feed = self._feed(instrument)
        t = now if now is not None else time.time()
        return [(b + a) / 2.0 for ts, b, a in feed.ticks if ts >= t - window_sec]

    def extremes(self, instrument: str, side: str, since: float) -> tuple[float, float] | None:
        """(highest, lowest) price a ``side`` position could have closed at in the ticks after
        ``since``: the moves between two management cycles."""
        i = 1 if side == "buy" else 2
        px = [t[i] for t in self._feed(instrument).ticks if t[0] > since]
        return (max(px), min(px)) if px else None

    def median_spread(self, instrument: str, *, min_samples: int = 1) -> float | None:
        spreads = [s for _, s in self._feed(instrument).spreads]
        if len(spreads) < min_samples:
            return None
        return median_or_none(spreads)

    # -- candles --------------------------------------------------------------------------------

    async def candles(self, instrument: str, timeframe: str, count: int = 200) -> list[Bar]:
        canon = normalize_instrument(instrument)
        key = (canon, timeframe)
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            cached = self._candles.get(key)
            if cached is not None and cached[0] == float("inf"):
                return cached[1][-count:]
            now_m = time.monotonic()
            tf_sec = TF_SECONDS[timeframe]
            cur_bucket = int(time.time()) // tf_sec
            if (
                cached is not None
                and now_m - cached[0] < _CANDLE_TTL[timeframe]
                and self._asked.get(key, 0) >= count
                and self._candle_buckets.get(key) == cur_bucket
            ):
                return cached[1][-count:]
            try:
                bars = await self._fetch(canon, timeframe, count)
            except Exception as exc:
                logger.debug("candles %s %s failed: %s", canon, timeframe, exc)
                bars = cached[1] if cached is not None else []
            if bars:
                self._candles[key] = (time.monotonic(), bars)
                self._candle_buckets[key] = int(time.time()) // tf_sec
                self._asked[key] = count
            return bars[-count:]

    async def _fetch(self, canon: str, timeframe: str, count: int) -> list[Bar]:
        if canon == self.active_instrument():
            resp = await self._rt.active_adapter().get_candles(timeframe, count=count)
            return [
                Bar(
                    int(c.time),
                    float(c.open),
                    float(c.high),
                    float(c.low),
                    float(c.close),
                    float(c.volume) if c.volume else 0.0,
                )
                for c in resp.items
            ]
        real = getattr(self._rt, "real", None)
        broker_symbol = (getattr(self._rt, "_symbol_map", {}) or {}).get(canon)
        if real is None or broker_symbol is None:
            return []
        now = datetime.now(UTC)
        tf_sec = TF_SECONDS[timeframe]
        pad = 48 * 3600 // tf_sec  # weekend padding
        frm = now - timedelta(seconds=tf_sec * min(count + pad, 1000))
        raw = await real.rest.get_candles(
            broker_symbol, timeframe, from_ts=frm, to_ts=now, price_type="bid"
        )
        return parse_bars(raw)[-count:]

    def seed_candles(self, instrument: str, timeframe: str, bars: list[Bar]) -> None:
        """Test seam: pin candles for an instrument/timeframe."""
        self._candles[(normalize_instrument(instrument), timeframe)] = (float("inf"), list(bars))
