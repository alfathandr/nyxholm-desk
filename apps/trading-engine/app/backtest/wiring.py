"""Runtime wiring for the Backtrade Lab: market store, LLM gate, service, recorder, candle sync.

Owned by ``TradingRuntime`` (``runtime.backtest``). ``market.db`` is separate from
``trading.db`` and is never touched by Reset Season. The recorder and the 15 minute candle sync
start with the runtime and stop with it. Candle sync needs a connected Exness REST client; in
demo mode without credentials it is skipped.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.ai.client import invoke_ai_detailed
from app.backtest.recorder import SnapshotRecorder
from app.backtest.replay import PriorityGate
from app.backtest.service import BacktestService
from app.backtest.storage import MarketStore
from app.backtest.sync import CandleSync, SyncReport, exness_candle_fetcher
from app.instruments import normalize_instrument

if TYPE_CHECKING:
    from app.runtime import TradingRuntime

logger = logging.getLogger("nyxholm.backtest.wiring")

SYNC_TIMEFRAMES: tuple[str, ...] = ("M1", "M5", "M15", "H1", "H4")
SYNC_INTERVAL_SECONDS = 15 * 60
BACKFILL_DAYS = 30
SNAPSHOT_INTERVAL_SECONDS = 60
DEFAULT_ACCOUNT_KEY = "default"


class SyncRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbol: str | None = None
    days: int = Field(default=BACKFILL_DAYS, ge=1, le=366)


class BacktestWiring:
    def __init__(
        self,
        rt: TradingRuntime,
        *,
        sync_interval_seconds: float = SYNC_INTERVAL_SECONDS,
        snapshot_interval_seconds: int = SNAPSHOT_INTERVAL_SECONDS,
    ) -> None:
        self._rt = rt
        self.store = MarketStore(rt.settings.data_dir / "market.db")
        self.gate = PriorityGate()
        self.service = BacktestService(
            self.store,
            llm_invoke=self._llm_invoke,
            priority=self.gate,
            max_concurrent_runs=1,
        )
        self.recorder = SnapshotRecorder(
            self.store,
            self._snapshot,
            symbol_fn=lambda: rt.market_data.instrument,
            account_key=DEFAULT_ACCOUNT_KEY,
            interval_seconds=snapshot_interval_seconds,
        )
        self.sync_interval_seconds = sync_interval_seconds
        self._sync_task: asyncio.Task[None] | None = None
        self._sync_lock = asyncio.Lock()
        self._first_sync_done = False
        self.last_sync: dict[str, Any] | None = None

    # -- LLM bridge -----------------------------------------------------------------------------

    async def _llm_invoke(self, *, role: str, system_prompt: str, payload: Any) -> dict[str, Any]:
        """Replay agent call through the shared AI client (Gateway advise, task role routed)."""
        user_payload = payload if isinstance(payload, str) else json.dumps(payload, default=str)
        meta = await invoke_ai_detailed(
            self._rt.settings,
            system_prompt,
            user_payload,
            temperature=0.0,
            task_role=role,
        )
        usage = meta.get("usage") or {}
        return {
            "content": meta["content"],
            "model": meta.get("modelName"),
            "usage": {
                "inputTokens": usage.get("input") or 0,
                "outputTokens": usage.get("output") or 0,
            },
        }

    # -- snapshots ------------------------------------------------------------------------------

    def _snapshot(self) -> dict[str, Any] | None:
        tick = self._rt.market_data.latest_tick
        if tick is None:
            return None
        return {
            "ts": int(tick.observed_at.timestamp()),
            "bid": float(tick.bid),
            "ask": float(tick.ask),
            "spread": float(tick.spread_price),
        }

    # -- candle sync ----------------------------------------------------------------------------

    def _broker_symbol(self, canon: str) -> str:
        rt = self._rt
        mapped = rt._symbol_map.get(canon)
        if mapped:
            return str(mapped)
        spec = getattr(getattr(rt.real, "rest", None), "instrument_spec", None)
        spec_symbol = getattr(spec, "instrument", None)
        if spec_symbol and normalize_instrument(str(spec_symbol)) == canon:
            return str(spec_symbol)
        return canon

    async def sync_now(
        self, *, symbol: str | None = None, days: int = BACKFILL_DAYS
    ) -> dict[str, Any]:
        """Pull candles for the active (or given) instrument; resumes from the last stored bar."""
        rt = self._rt
        if rt.real is None:
            return {"status": "skipped", "reason": "no_exness_credentials", "reports": []}
        canon = normalize_instrument(symbol or rt.market_data.instrument)
        async with self._sync_lock:
            fetch = exness_candle_fetcher(rt.real.rest, self._broker_symbol(canon))
            syncer = CandleSync(self.store, fetch, account_key=DEFAULT_ACCOUNT_KEY)
            now = int(time.time())
            reports: list[SyncReport] = await syncer.sync_all(
                canon, now - days * 86400, now, SYNC_TIMEFRAMES
            )
        self._first_sync_done = True
        self.last_sync = {
            "status": "ok",
            "symbol": canon,
            "finishedAt": now,
            "reports": [r.to_dict() for r in reports],
        }
        return self.last_sync

    async def _sync_loop(self) -> None:
        while True:
            try:
                days = BACKFILL_DAYS if not self._first_sync_done else 2
                await self.sync_now(days=days)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("backtest_candle_sync_failed")
            await asyncio.sleep(self.sync_interval_seconds)

    # -- lifecycle ------------------------------------------------------------------------------

    @property
    def running(self) -> bool:
        return self.recorder.running or (self._sync_task is not None and not self._sync_task.done())

    def start(self) -> None:
        self.recorder.start()
        if self._sync_task is None or self._sync_task.done():
            self._sync_task = asyncio.create_task(self._sync_loop(), name="backtest-candle-sync")

    async def stop(self) -> None:
        await self.recorder.stop()
        if self._sync_task is not None:
            self._sync_task.cancel()
            try:
                await self._sync_task
            except asyncio.CancelledError:
                pass
            self._sync_task = None


class LazyBacktestService:
    """Resolve the runtime's service per request (the runtime may be created in the lifespan)."""

    def __init__(self, app: Any) -> None:
        self._app = app

    def __getattr__(self, name: str) -> Any:
        return getattr(self._app.state.runtime.backtest.service, name)


def build_sync_router(app: Any) -> APIRouter:
    router = APIRouter(prefix="/v1/trading/backtest", tags=["backtest"])

    @router.post("/sync")
    async def sync(body: SyncRequest | None = None) -> dict[str, Any]:
        wiring: BacktestWiring = app.state.runtime.backtest
        req = body or SyncRequest()
        try:
            return await wiring.sync_now(symbol=req.symbol, days=req.days)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    return router
