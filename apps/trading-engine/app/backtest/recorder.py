"""Periodic market snapshot recorder (bid/ask/spread plus optional order-book context).

The snapshot callable returns a dict ``{bid, ask, spread?, orderbookImbalance?, whaleWalls?,
ts?}`` or ``None`` when no quote is available. Missing order-book fields are stored as NULL and
backtests then mark the order book ``unavailable`` for those timestamps.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from app.backtest.storage import MarketStore

logger = logging.getLogger("nyxholm.backtest.recorder")

SnapshotFn = Callable[[], dict[str, Any] | None | Awaitable[dict[str, Any] | None]]
MIN_INTERVAL = 60
MAX_INTERVAL = 300


class SnapshotRecorder:
    def __init__(
        self,
        store: MarketStore,
        snapshot_fn: SnapshotFn,
        *,
        symbol_fn: Callable[[], str],
        account_key: str = "default",
        interval_seconds: int = 60,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._store = store
        self._snapshot_fn = snapshot_fn
        self._symbol_fn = symbol_fn
        self._account_key = account_key
        self.interval_seconds = min(MAX_INTERVAL, max(MIN_INTERVAL, int(interval_seconds)))
        self._clock = clock
        self._task: asyncio.Task[None] | None = None
        self.recorded = 0
        self.errors = 0

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def record_once(self) -> dict[str, Any] | None:
        result = self._snapshot_fn()
        row = await result if inspect.isawaitable(result) else result
        if not row or row.get("bid") is None or row.get("ask") is None:
            return None
        payload = {
            "ts": int(row.get("ts") or self._clock()),
            "bid": float(row["bid"]),
            "ask": float(row["ask"]),
            "spread": float(row["spread"])
            if row.get("spread") is not None
            else float(row["ask"]) - float(row["bid"]),
            "orderbookImbalance": row.get("orderbookImbalance"),
            "whaleWalls": row.get("whaleWalls"),
        }
        self._store.insert_snapshot(self._account_key, self._symbol_fn(), payload)
        self.recorded += 1
        return payload

    async def _loop(self) -> None:
        while True:
            try:
                await self.record_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # a bad tick must not kill the recorder
                self.errors += 1
                logger.exception("backtest_snapshot_record_failed")
            await asyncio.sleep(self.interval_seconds)

    def start(self) -> None:
        if not self.running:
            self._task = asyncio.create_task(self._loop(), name="backtest-snapshot-recorder")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
