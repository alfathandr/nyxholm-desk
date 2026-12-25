"""Incremental candle sync into ``market_candles`` plus gap detection.

The provider is any async callable ``fetch(symbol, timeframe, from_ts, to_ts) -> list[dict]``
returning candle dicts (``time``/``timestamp`` epoch or ISO, ``open/high/low/close``,
``volume``/``tick_volume``, optional ``spread`` in price units). ``exness_candle_fetcher``
adapts ``ExnessRestClient.get_candles(instrument, timeframe, *, from_ts, to_ts)`` which returns
exactly that raw dict shape from ``GET /v1/market-data/accounts/{id}/candles``.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from app.backtest.bars import TF_SECONDS, Bar, bar_from_mapping
from app.backtest.storage import MarketStore
from app.instruments import get_instrument_profile

logger = logging.getLogger("nyxholm.backtest.sync")

CandleFetch = Callable[[str, str, int, int], Awaitable[list[dict[str, Any]]]]


def exness_candle_fetcher(rest_client: Any, broker_symbol: str | None = None) -> CandleFetch:
    """Adapter for ``ExnessRestClient.get_candles`` (raw REST rows, bid price)."""

    async def fetch(symbol: str, timeframe: str, from_ts: int, to_ts: int) -> list[dict[str, Any]]:
        return await rest_client.get_candles(
            broker_symbol or symbol,
            timeframe,
            from_ts=datetime.fromtimestamp(from_ts, UTC),
            to_ts=datetime.fromtimestamp(to_ts, UTC),
        )

    return fetch


@dataclass(slots=True)
class Gap:
    start_ts: int  # open ts of the last bar before the gap
    end_ts: int  # open ts of the first bar after the gap
    missing_bars: int
    kind: str  # "missing" | "market_closed"

    def to_dict(self) -> dict[str, Any]:
        return {
            "startTs": self.start_ts,
            "endTs": self.end_ts,
            "missingBars": self.missing_bars,
            "kind": self.kind,
        }


@dataclass(slots=True)
class SyncReport:
    symbol: str
    timeframe: str
    requested_from: int
    requested_to: int
    fetched_from: int | None
    inserted: int = 0
    requests: int = 0
    gaps: list[Gap] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "requestedFrom": self.requested_from,
            "requestedTo": self.requested_to,
            "fetchedFrom": self.fetched_from,
            "inserted": self.inserted,
            "requests": self.requests,
            "gaps": [g.to_dict() for g in self.gaps],
        }


def _is_market_closure(start_ts: int, end_ts: int, is_24x7: bool) -> bool:
    """Weekend (Fri evening to Sun/Mon UTC) or the daily ~1h rollover break for CFD metals/FX."""
    if is_24x7:
        return False
    s = datetime.fromtimestamp(start_ts, UTC)
    e = datetime.fromtimestamp(end_ts, UTC)
    span = end_ts - start_ts
    weekend_start = s.weekday() == 4 and s.hour >= 19 or s.weekday() == 5
    weekend_end = e.weekday() in (6, 0) and span <= 3 * 86400
    if weekend_start and weekend_end:
        return True
    return 20 <= s.hour <= 22 and span <= 3 * 3600


def find_gaps(bars: Sequence[Bar], timeframe: str, *, symbol: str = "XAUUSD") -> list[Gap]:
    tf = TF_SECONDS[timeframe]
    is_24x7 = get_instrument_profile(symbol).is_24x7
    gaps: list[Gap] = []
    for prev, cur in zip(bars, bars[1:], strict=False):
        delta = cur.ts - prev.ts
        if delta <= tf:
            continue
        missing = delta // tf - 1
        kind = "market_closed" if _is_market_closure(prev.ts, cur.ts, is_24x7) else "missing"
        gaps.append(Gap(prev.ts, cur.ts, int(missing), kind))
    return gaps


class CandleSync:
    """Pull candles from a provider and upsert them, resuming from the last stored bar."""

    def __init__(
        self,
        store: MarketStore,
        fetch: CandleFetch,
        *,
        account_key: str = "default",
        max_bars_per_request: int = 1000,
        source: str = "exness_rest",
    ) -> None:
        self._store = store
        self._fetch = fetch
        self._account_key = account_key
        self._max_bars = max(10, int(max_bars_per_request))
        self._source = source

    async def sync(
        self, symbol: str, timeframe: str, from_ts: int, to_ts: int, *, full: bool = False
    ) -> SyncReport:
        if timeframe not in TF_SECONDS:
            raise ValueError(f"unsupported timeframe {timeframe}")
        if to_ts <= from_ts:
            raise ValueError("to_ts must be after from_ts")
        tf = TF_SECONDS[timeframe]
        start = from_ts
        last = None if full else self._store.last_candle_ts(self._account_key, symbol, timeframe)
        if last is not None and last + tf > start:
            start = last + tf
        report = SyncReport(symbol, timeframe, from_ts, to_ts, start if start < to_ts else None)
        cursor = start
        chunk = self._max_bars * tf
        while cursor < to_ts:
            end = min(to_ts, cursor + chunk)
            raw = await self._fetch(symbol, timeframe, cursor, end)
            report.requests += 1
            bars: list[Bar] = []
            for row in raw or []:
                try:
                    bar = bar_from_mapping(row)
                except (ValueError, TypeError, KeyError) as exc:
                    logger.warning("backtest_sync_skip_row symbol=%s err=%s", symbol, exc)
                    continue
                if from_ts <= bar.ts < to_ts:
                    bars.append(bar)
            report.inserted += self._store.upsert_candles(
                self._account_key, symbol, timeframe, bars, source=self._source
            )
            cursor = end
        stored = self._store.load_candles(self._account_key, symbol, timeframe, from_ts, to_ts)
        report.gaps = find_gaps(stored, timeframe, symbol=symbol)
        return report

    async def sync_all(
        self,
        symbol: str,
        from_ts: int,
        to_ts: int,
        timeframes: Sequence[str] = ("M1", "M5", "M15", "H1", "H4"),
    ) -> list[SyncReport]:
        return [await self.sync(symbol, tf, from_ts, to_ts) for tf in timeframes]
