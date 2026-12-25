"""BacktestService: validates, queues and runs backtests; reports, compare and diagnostics."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic.alias_generators import to_camel

from app.backtest.bars import SESSION_NAMES, TF_SECONDS, TIMEFRAMES, Bar, complete_frames
from app.backtest.broker import BrokerConfig
from app.backtest.cursor import SnapshotIndex
from app.backtest.diagnostic import run_diagnostic
from app.backtest.engine import BacktestCancelled, BacktestEngine, EngineConfig
from app.backtest.metrics import compare_summaries, compute_report
from app.backtest.replay import (
    DEFAULT_HEARTBEAT_BARS,
    DEFAULT_MAX_CALLS,
    DEFAULT_MIN_GAP_BARS,
    DEFAULT_REPLAY_SYSTEM_PROMPT,
    HARD_MAX_CALLS,
    MAX_HEARTBEAT_BARS,
    AiReplayRunner,
    GateConfig,
    LlmInvoke,
    ReplayController,
)
from app.backtest.risk import RatchetConfig, RiskConfig
from app.backtest.storage import MarketStore
from app.backtest.strategies import STRATEGIES, build_strategy
from app.backtest.sync import find_gaps
from app.instruments import get_instrument_profile, normalize_instrument

logger = logging.getLogger("nyxholm.backtest.service")

MAX_RANGE_SECONDS = 366 * 86400
MAX_STORED_DECISIONS = 5000


class _Camel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")


class RiskParams(_Camel):
    mode: Literal["fixed", "percent"] = "percent"
    fixed_amount: float = Field(default=10.0, gt=0)
    risk_pct: float = Field(default=1.0, gt=0, le=10)
    max_risk_per_trade: float | None = Field(default=None, gt=0)
    max_risk_positions: int = Field(default=1, ge=1, le=20)
    max_total_positions: int = Field(default=3, ge=1, le=50)
    daily_loss_limit: float | None = Field(default=None, gt=0)
    sessions: list[str] = Field(default_factory=lambda: list(SESSION_NAMES))

    @field_validator("sessions")
    @classmethod
    def _sessions(cls, v: list[str]) -> list[str]:
        bad = set(v) - set(SESSION_NAMES)
        if bad or not v:
            raise ValueError(f"sessions must be a non-empty subset of {list(SESSION_NAMES)}")
        return v


class RatchetParams(_Camel):
    enabled: bool = False
    breathing_r: float = Field(default=1.0, ge=0)
    steps: list[tuple[float, float]] = Field(
        default_factory=lambda: [(1.0, 0.1), (1.5, 0.5), (2.0, 1.0), (2.5, 1.5)]
    )
    big_runner_r: float = Field(default=3.0, gt=0)
    runner_trail_r: float = Field(default=1.0, gt=0)

    @field_validator("steps")
    @classmethod
    def _steps(cls, v: list[tuple[float, float]]) -> list[tuple[float, float]]:
        for peak, lock in v:
            if lock >= peak:
                raise ValueError("ratchet lock must be below its peak")
        return sorted(v)


class ReplayParams(_Camel):
    zone_atr_k: float = Field(default=0.5, gt=0)
    vol_mult: float = Field(default=2.0, gt=0)
    heartbeat_bars: int = Field(default=DEFAULT_HEARTBEAT_BARS, ge=1, le=MAX_HEARTBEAT_BARS)
    min_gap_bars: int = Field(default=DEFAULT_MIN_GAP_BARS, ge=1, le=288)
    structure_lookback: int = Field(default=20, ge=3)
    max_calls: int = Field(default=DEFAULT_MAX_CALLS, ge=1)
    speed: float = Field(default=1.0, ge=1, le=10)
    paused: bool = False
    base_delay_seconds: float = Field(default=0.0, ge=0, le=10)
    system_prompt: str | None = None


class BacktestRunParams(_Camel):
    mode: Literal["fast", "ai_replay"] = "fast"
    symbol: str = "XAUUSD"
    account_key: str = "default"
    profile_key: str | None = None
    account_type: Literal["standard", "standard_cent", "pro", "raw_spread", "zero"] = "standard"
    currency: Literal["USD", "USC"] = "USD"
    initial_balance: float = Field(default=1000.0, gt=0)
    from_ts: int = Field(ge=0)
    to_ts: int = Field(ge=0)
    warmup_hours: int = Field(default=72, ge=0, le=24 * 60)
    strategy: str = "sweep_reversal"
    strategy_params: dict[str, Any] = Field(default_factory=dict)
    risk: RiskParams = Field(default_factory=RiskParams)
    ratchet: RatchetParams = Field(default_factory=RatchetParams)
    slippage_k: float = Field(default=0.0, ge=0, le=2)
    spread_override: float | None = Field(default=None, ge=0)
    swap_enabled: bool = False
    ema_periods: list[int] = Field(default_factory=lambda: [20, 50, 200])
    replay: ReplayParams = Field(default_factory=ReplayParams)

    @field_validator("symbol")
    @classmethod
    def _symbol(cls, v: str) -> str:
        return normalize_instrument(v)

    @model_validator(mode="after")
    def _check(self) -> BacktestRunParams:
        if self.to_ts <= self.from_ts:
            raise ValueError("toTs must be after fromTs")
        if self.to_ts - self.from_ts > MAX_RANGE_SECONDS:
            raise ValueError("backtest range is limited to 366 days")
        if (self.account_type == "standard_cent") != (self.currency == "USC"):
            raise ValueError("USC currency requires accountType standard_cent and vice versa")
        if self.mode == "fast" and self.strategy not in STRATEGIES:
            raise ValueError(f"unknown strategy {self.strategy!r}")
        if len(self.ema_periods) < 2:
            raise ValueError("emaPeriods needs at least two periods")
        if self.mode == "fast":
            build_strategy(self.strategy, self.strategy_params)  # validates params
        if self.mode == "ai_replay":
            r = self.replay
            if r.max_calls > HARD_MAX_CALLS:
                raise ValueError(
                    f"maxCalls {r.max_calls} melebihi batas keras {HARD_MAX_CALLS} "
                    "panggilan AI per run"
                )
            if r.heartbeat_bars < r.min_gap_bars:
                raise ValueError(
                    f"heartbeatBars ({r.heartbeat_bars}) tidak boleh lebih kecil dari "
                    f"minGapBars ({r.min_gap_bars})"
                )
        return self

    def engine_config(self) -> EngineConfig:
        return EngineConfig(
            broker=BrokerConfig(
                symbol=self.symbol,
                account_type=self.account_type,
                currency=self.currency,
                initial_balance=self.initial_balance,
                slippage_k=self.slippage_k,
                spread_override=self.spread_override,
                swap_enabled=self.swap_enabled,
            ),
            risk=RiskConfig(**self.risk.model_dump()),
            ratchet=RatchetConfig(**self.ratchet.model_dump()),
            ema_periods=tuple(self.ema_periods),
            from_ts=self.from_ts,
            to_ts=self.to_ts,
        )


def estimate_replay_calls(bars: int, r: ReplayParams) -> dict[str, int]:
    """Bounds on the LLM calls of an AI replay over ``bars`` M5 bars.

    ``min`` is what the heartbeat alone needs (one call at the start, then one per heartbeat).
    ``max`` is what the minimum gap allows. Both are capped by ``maxCalls`` (enforced by the gate).
    """
    n = max(0, int(bars))
    floor = 0 if n == 0 else 1 + (n - 1) // r.heartbeat_bars
    ceiling = 0 if n == 0 else 1 + (n - 1) // r.min_gap_bars
    return {
        "bars": n,
        "minCalls": min(floor, r.max_calls),
        "maxCalls": min(ceiling, r.max_calls),
        "budget": r.max_calls,
        "hardLimit": HARD_MAX_CALLS,
        "heartbeatOnlyCalls": floor,
    }


class _RunHandle:
    def __init__(self, controller: ReplayController | None) -> None:
        self.cancel = threading.Event()
        self.controller = controller
        self.task: asyncio.Task[None] | None = None


class BacktestService:
    """Owns backtest runs. Construct once with the market store; mount ``build_backtest_router``.

    ``llm_invoke`` (async, ``role=..., system_prompt=..., payload=...``) is required only for
    ``ai_replay`` runs; ``priority`` is an optional two-lane gate (``.low()``) or semaphore.
    """

    def __init__(
        self,
        store: MarketStore,
        *,
        llm_invoke: LlmInvoke | None = None,
        priority: Any = None,
        max_concurrent_runs: int = 1,
    ) -> None:
        self.store = store
        self.llm_invoke = llm_invoke
        self.priority = priority
        self._handles: dict[str, _RunHandle] = {}
        self._slots = asyncio.Semaphore(max(1, max_concurrent_runs))
        self.store.mark_stale_runs_failed()

    # ---- data ----------------------------------------------------------------------------
    def load_frames(
        self, account_key: str, symbol: str, from_ts: int, to_ts: int
    ) -> dict[str, list[Bar]]:
        return {
            tf: self.store.load_candles(account_key, symbol, tf, from_ts, to_ts)
            for tf in TIMEFRAMES
        }

    def data_coverage(self, symbol: str, account_key: str = "default") -> dict[str, Any]:
        sym = normalize_instrument(symbol)
        rows = self.store.candle_coverage(account_key, sym)
        for row in rows:
            bars = self.store.load_candles(account_key, sym, row["timeframe"])
            gaps = find_gaps(bars, row["timeframe"], symbol=sym)
            missing = [g for g in gaps if g.kind == "missing"]
            row["gaps"] = len(missing)
            row["missingBars"] = sum(g.missing_bars for g in missing)
            row["largestGaps"] = [
                g.to_dict() for g in sorted(missing, key=lambda g: -g.missing_bars)[:5]
            ]
        order = {tf: i for i, tf in enumerate(TIMEFRAMES)}
        rows.sort(key=lambda r: order.get(r["timeframe"], 99))
        return {
            "symbol": sym,
            "accountKey": account_key,
            "timeframes": rows,
            "snapshots": self.store.snapshot_count(account_key, sym),
        }

    # ---- runs ----------------------------------------------------------------------------
    async def create_run(self, params: dict[str, Any], *, start: bool = True) -> dict[str, Any]:
        p = BacktestRunParams.model_validate(params)
        if p.mode == "ai_replay" and self.llm_invoke is None:
            raise ValueError("ai_replay requires an LLM invoker (not configured)")
        estimate: dict[str, int] | None = None
        if p.mode == "ai_replay":
            bars = self.store.count_candles(p.account_key, p.symbol, "M5", p.from_ts, p.to_ts)
            if bars == 0:  # no stored data yet: the run fails later, so only estimate here
                bars = max(0, (p.to_ts - p.from_ts) // TF_SECONDS["M5"])
            estimate = estimate_replay_calls(bars, p.replay)
            if estimate["heartbeatOnlyCalls"] > p.replay.max_calls:
                raise ValueError(
                    f"Replay AI ditolak: rentang ini ({bars} bar M5) butuh sedikitnya "
                    f"{estimate['heartbeatOnlyCalls']} panggilan AI dengan heartbeat setiap "
                    f"{p.replay.heartbeat_bars} bar, melebihi maxCalls {p.replay.max_calls}. "
                    f"Perpendek rentang, perbesar heartbeatBars, atau naikkan maxCalls "
                    f"(batas keras {HARD_MAX_CALLS})."
                )
        run_id = self.store.create_run(
            mode=p.mode,
            params=p.model_dump(by_alias=True),
            profile_key=p.profile_key,
            symbol=p.symbol,
            from_ts=p.from_ts,
            to_ts=p.to_ts,
        )
        controller = (
            ReplayController(
                paused=p.replay.paused, speed=p.replay.speed, base_delay=p.replay.base_delay_seconds
            )
            if p.mode == "ai_replay"
            else None
        )
        handle = _RunHandle(controller)
        self._handles[run_id] = handle
        if start:
            handle.task = asyncio.create_task(self._execute(run_id, p), name=f"backtest-{run_id}")
        run = self.store.get_run(run_id)
        assert run is not None  # noqa: S101 - just inserted
        if estimate is not None:
            run["estimate"] = estimate
        return run

    async def wait(self, run_id: str, timeout: float | None = None) -> dict[str, Any] | None:
        handle = self._handles.get(run_id)
        if handle is not None and handle.task is not None:
            await asyncio.wait_for(asyncio.shield(handle.task), timeout)
        return self.store.get_run(run_id)

    def list_runs(self, limit: int = 50, symbol: str | None = None) -> list[dict[str, Any]]:
        return self.store.list_runs(limit=limit, symbol=symbol)

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        run = self.store.get_run(run_id)
        if run is None:
            return None
        run["trades"] = self.store.load_trades(run_id)
        run["decisions"] = self.store.load_decisions(run_id)
        handle = self._handles.get(run_id)
        if handle is not None and handle.controller is not None:
            run["replay"] = handle.controller.state()
        return run

    def cancel(self, run_id: str) -> dict[str, Any]:
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(run_id)
        if run["status"] in ("done", "failed", "cancelled"):
            return run
        handle = self._handles.get(run_id)
        if handle is not None:
            handle.cancel.set()
            if handle.controller is not None:
                handle.controller.cancel()
        if run["status"] == "queued" and (handle is None or handle.task is None):
            self.store.update_run(run_id, status="cancelled")
        return self.store.get_run(run_id) or run

    def control(self, run_id: str, action: str, value: float | None = None) -> dict[str, Any]:
        handle = self._handles.get(run_id)
        if handle is None or handle.controller is None:
            raise KeyError(run_id)
        c = handle.controller
        if action == "play":
            c.play()
        elif action == "pause":
            c.pause()
        elif action == "step":
            c.step(int(value or 1))
        elif action == "speed":
            if value is None:
                raise ValueError("speed requires a value between 1 and 10")
            c.set_speed(value)
        else:
            raise ValueError(f"unknown control action {action!r}")
        return c.state()

    def compare(self, a: str, b: str) -> dict[str, Any]:
        ra, rb = self.store.get_run(a), self.store.get_run(b)
        if ra is None or rb is None:
            raise KeyError(a if ra is None else b)
        if not ra["summary"] or not rb["summary"]:
            raise ValueError("both runs must be finished to compare")
        out = compare_summaries(ra["summary"], rb["summary"])
        out["a"] = {"id": a, "params": ra["params"]}
        out["b"] = {"id": b, "params": rb["params"]}
        return out

    async def _execute(self, run_id: str, p: BacktestRunParams) -> None:
        handle = self._handles[run_id]
        async with self._slots:
            if handle.cancel.is_set():
                self.store.update_run(run_id, status="cancelled")
                return
            self.store.update_run(run_id, status="running", progress=0.0)
            started = time.monotonic()
            try:
                engine = self._build_engine(p)
                extra: dict[str, Any] = {}
                last = [0.0]

                def progress(frac: float) -> None:
                    now = time.monotonic()
                    if frac >= 1.0 or now - last[0] > 0.5:
                        last[0] = now
                        self.store.update_run(run_id, progress=round(frac, 4))

                if p.mode == "fast":
                    strategy = build_strategy(p.strategy, p.strategy_params)
                    await asyncio.to_thread(
                        engine.run, strategy, cancel=handle.cancel, progress=progress
                    )
                    self._store_engine_decisions(run_id, engine.decisions)
                else:
                    extra = await self._run_replay(run_id, p, engine, handle, progress)
                summary = compute_report(
                    engine.broker.closed,
                    engine.equity_curve,
                    initial_balance=p.initial_balance,
                )
                summary.update(
                    {
                        "mode": p.mode,
                        "strategy": p.strategy if p.mode == "fast" else "ai_replay",
                        "profileKey": p.profile_key,
                        "currency": p.currency,
                        "accountType": p.account_type,
                        "bars": engine.total_bars,
                        "blocked": dict(engine.guard.blocked),
                        "stoppedOut": engine.stopped_out,
                        "elapsedSeconds": round(time.monotonic() - started, 3),
                        "orderBookCoverage": self._orderbook_coverage(engine),
                        **extra,
                    }
                )
                self.store.replace_trades(run_id, engine.broker.closed)
                self.store.update_run(
                    run_id,
                    status="done",
                    progress=1.0,
                    summary=summary,
                    equity=engine.downsampled_equity(),
                )
            except BacktestCancelled:
                self.store.update_run(run_id, status="cancelled")
            except Exception as exc:
                logger.exception("backtest_run_failed run_id=%s", run_id)
                self.store.update_run(run_id, status="failed", error=str(exc)[:500])

    def _build_engine(self, p: BacktestRunParams) -> BacktestEngine:
        load_from = p.from_ts - p.warmup_hours * 3600
        frames = self.load_frames(p.account_key, p.symbol, load_from, p.to_ts)
        if not frames["M5"] and not frames["M1"]:
            raise ValueError("no M1/M5 candles stored for this symbol and range; sync data first")
        snaps = self.store.load_snapshots(p.account_key, p.symbol, load_from, p.to_ts)
        engine = BacktestEngine(frames, p.engine_config(), snapshots=SnapshotIndex(snaps))
        if engine.total_bars == 0:
            raise ValueError("no M5 bars inside the requested range")
        return engine

    @staticmethod
    def _orderbook_coverage(engine: BacktestEngine) -> float:
        if not engine.indices:
            return 0.0
        hits = sum(
            1
            for i in engine.indices
            if engine.snapshots.orderbook_at(engine.m5[i].ts + TF_SECONDS["M5"]) != "unavailable"
        )
        return round(hits / len(engine.indices), 4)

    def _store_engine_decisions(self, run_id: str, decisions: list[dict[str, Any]]) -> None:
        for seq, d in enumerate(decisions[:MAX_STORED_DECISIONS]):
            self.store.append_decision(run_id, seq, d)

    async def _run_replay(
        self,
        run_id: str,
        p: BacktestRunParams,
        engine: BacktestEngine,
        handle: _RunHandle,
        progress: Any,
    ) -> dict[str, Any]:
        assert self.llm_invoke is not None  # noqa: S101 - checked in create_run
        assert handle.controller is not None  # noqa: S101
        r = p.replay
        runner = AiReplayRunner(
            engine,
            self.llm_invoke,
            controller=handle.controller,
            gate=GateConfig(
                zone_atr_k=r.zone_atr_k,
                vol_mult=r.vol_mult,
                heartbeat_bars=r.heartbeat_bars,
                structure_lookback=r.structure_lookback,
                max_calls=r.max_calls,
                min_gap_bars=r.min_gap_bars,
            ),
            system_prompt=r.system_prompt or DEFAULT_REPLAY_SYSTEM_PROMPT,
            priority=self.priority,
            decision_sink=lambda d: self.store.append_decision(run_id, d["seq"], d),
            progress=progress,
        )
        await runner.run()
        return {
            "llmCalls": runner.gate.calls,
            "gateSkipped": runner.gate.skipped,
            "tokensIn": runner.tokens_in,
            "tokensOut": runner.tokens_out,
        }

    # ---- diagnostic ----------------------------------------------------------------------
    def diagnostic_backtest(
        self,
        symbol: str,
        hours: int = 12,
        failed_trades: list[dict[str, Any]] | None = None,
        *,
        account_key: str = "default",
        now_ts: int | None = None,
    ) -> dict[str, Any]:
        if not 6 <= int(hours) <= 24:
            raise ValueError("hours must be between 6 and 24")
        sym = normalize_instrument(symbol)
        if now_ts is None:
            last = self.store.last_candle_ts(account_key, sym, "M5")
            now_ts = (last + 300) if last is not None else int(time.time())
        frm = now_ts - int(hours) * 3600
        # Trend and ATR need history before the window; diagnostics only read closed bars.
        m5 = self.store.load_candles(account_key, sym, "M5", frm, now_ts)
        frames = self.load_frames(account_key, sym, now_ts - 10 * 86400, now_ts)
        full = complete_frames(frames)
        m15 = [b for b in full["M15"] if b.ts + 900 <= now_ts]
        h1 = [b for b in full["H1"] if b.ts + 3600 <= now_ts]
        if not m5:
            m5 = [b for b in full["M5"] if frm <= b.ts and b.ts + 300 <= now_ts]
        profile = get_instrument_profile(sym)
        return run_diagnostic(
            symbol=sym,
            hours=int(hours),
            m5=m5,
            m15=[b for b in m15 if b.ts >= frm - 14 * 900],
            h1=h1,
            failed_trades=failed_trades or [],
            default_spread=float(profile.default_max_spread),
            digits=profile.point_digits,
        )
