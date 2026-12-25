"""Backtesting: market-data store, zero look-ahead replay, virtual broker, fast and AI modes.

Integration (wired by the runtime/router owner):

* ``store = MarketStore(settings.data_dir / "market.db")`` (separate from trading.db, never
  touched by Reset Season).
* ``service = BacktestService(store, llm_invoke=..., priority=PriorityGate())`` and
  ``app.include_router(build_backtest_router(service))``.
* ``SnapshotRecorder(store, snapshot_fn, symbol_fn=...).start()`` on startup, ``await stop()``
  on shutdown; ``CandleSync(store, exness_candle_fetcher(rest_client)).sync_all(...)``.
"""

from app.backtest.api import build_backtest_router
from app.backtest.bars import Bar
from app.backtest.broker import BrokerConfig, VirtualBroker
from app.backtest.cursor import BarCursor, IndicatorPipeline, SnapshotIndex
from app.backtest.engine import Action, BacktestEngine, EngineConfig, Strategy, StrategyContext
from app.backtest.recorder import SnapshotRecorder
from app.backtest.replay import AiReplayRunner, PriorityGate, ReplayController
from app.backtest.risk import RatchetConfig, RiskConfig
from app.backtest.service import BacktestRunParams, BacktestService
from app.backtest.storage import MarketStore, default_market_db_path
from app.backtest.sync import CandleSync, exness_candle_fetcher, find_gaps

__all__ = [
    "Action",
    "AiReplayRunner",
    "BacktestEngine",
    "BacktestRunParams",
    "BacktestService",
    "Bar",
    "BarCursor",
    "BrokerConfig",
    "CandleSync",
    "EngineConfig",
    "IndicatorPipeline",
    "MarketStore",
    "PriorityGate",
    "RatchetConfig",
    "ReplayController",
    "RiskConfig",
    "SnapshotIndex",
    "SnapshotRecorder",
    "Strategy",
    "StrategyContext",
    "VirtualBroker",
    "build_backtest_router",
    "default_market_db_path",
    "exness_candle_fetcher",
    "find_gaps",
]
