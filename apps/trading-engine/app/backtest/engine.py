"""Bar-walking backtest engine shared by Mode A (fast) and Mode B (AI bar replay).

Per M5 bar ``i`` (the decision clock):
1. execute: the virtual broker resolves SL/TP/ratchet inside bar ``i`` (M1 drill-down);
2. reveal: the cursor advances to ``t = bar.ts + 300`` so bar ``i`` and any higher-TF bar that
   closed at ``t`` become visible, and indicators consume them;
3. decide: the strategy (or LLM) sees only visible data and returns actions, filled at ``t``.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from app.backtest.bars import TF_SECONDS, Bar
from app.backtest.broker import BrokerConfig, Position, VirtualBroker
from app.backtest.cursor import BarCursor, IndicatorPipeline, SnapshotIndex
from app.backtest.risk import BacktestRiskGuard, RatchetConfig, RiskConfig

ROLLOVER_UTC_SECONDS = 21 * 3600
EQUITY_POINTS_MAX = 1500


@dataclass(slots=True)
class Action:
    kind: Literal["open", "close", "modify", "hold"]
    side: Literal["buy", "sell"] | None = None
    sl: float | None = None
    tp: float | None = None
    splits: list[tuple[float, float | None]] | None = None
    ratchet: bool | None = None
    ticket: str | None = None
    group_id: str | None = None
    volume: float | None = None
    reason: str = ""
    tag: str = ""


@dataclass(slots=True)
class StrategyContext:
    t: int
    bar: Bar
    cursor: BarCursor
    ind: IndicatorPipeline
    positions: list[Position]
    balance: float
    equity: float
    bid: float
    spread: float
    symbol: str
    digits: int
    orderbook: dict[str, Any] | str
    bar_index: int


class Strategy(Protocol):
    name: str

    def on_bar(self, ctx: StrategyContext) -> list[Action]: ...


@dataclass(slots=True)
class EngineConfig:
    broker: BrokerConfig = field(default_factory=BrokerConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    ratchet: RatchetConfig = field(default_factory=RatchetConfig)
    ema_periods: Sequence[int] = (20, 50, 200)
    atr_period: int = 14
    from_ts: int | None = None  # first M5 bar open to trade (earlier bars are warm-up)
    to_ts: int | None = None


class BacktestCancelled(Exception):
    pass


class BacktestEngine:
    def __init__(
        self,
        frames: Mapping[str, Sequence[Bar]],
        cfg: EngineConfig,
        *,
        snapshots: SnapshotIndex | None = None,
    ) -> None:
        self.cfg = cfg
        self.cursor = BarCursor(frames)
        self.ind = IndicatorPipeline(
            self.cursor,
            symbol=cfg.broker.symbol,
            ema_periods=cfg.ema_periods,
            atr_period=cfg.atr_period,
        )
        self.broker = VirtualBroker(cfg.broker, cfg.ratchet)
        self.guard = BacktestRiskGuard(cfg.risk)
        self.snapshots = snapshots or SnapshotIndex([])
        self.decisions: list[dict[str, Any]] = []
        self.equity_curve: list[tuple[int, float]] = []
        m5 = self.cursor.all_bars("M5")
        lo = cfg.from_ts if cfg.from_ts is not None else (m5[0].ts if m5 else 0)
        hi = cfg.to_ts if cfg.to_ts is not None else (m5[-1].ts + 300 if m5 else 0)
        self.m5 = m5
        self.indices = [i for i, b in enumerate(m5) if lo <= b.ts and b.ts + 300 <= hi]
        self.stopped_out = False
        self._last_bid = m5[0].o if m5 else 0.0
        self._last_spread = self.broker.default_spread
        if self.indices:  # warm-up: reveal everything closed before the first traded bar
            self.cursor.advance_to(m5[self.indices[0]].ts)
            self.ind.sync()

    @property
    def total_bars(self) -> int:
        return len(self.indices)

    def _spread_at(self, t: int, bar: Bar | None) -> float:
        snap = self.snapshots.at(t)
        return self.broker.spread_for(bar, snap["spread"] if snap else None)

    def _record_closes(self, recs: list[dict[str, Any]]) -> None:
        for r in recs:
            self.guard.record_close(int(r["closeTs"]), float(r["netPnl"]))

    def execute_bar(self, i: int) -> StrategyContext:
        """Steps 1-2 for M5 bar ``i``; returns the decision context at its close."""
        bar = self.m5[i]
        spread = self._spread_at(bar.ts, bar)
        atr_exec = self.ind.atr("M1") or self.ind.atr("M5")
        if self.broker.positions:
            subs = self.cursor.sub_bars("M1", bar.ts, bar.ts + TF_SECONDS["M5"])
            self._record_closes(self.broker.process_bar(bar, subs, spread=spread, atr=atr_exec))
        t = bar.ts + TF_SECONDS["M5"]
        day_roll = (t // 86400) * 86400 + ROLLOVER_UTC_SECONDS
        if bar.ts < day_roll <= t:
            self.broker.apply_rollover(day_roll)
        self.cursor.advance_to(t)
        self.ind.sync()
        spread_t = self._spread_at(t, bar)
        self._last_bid, self._last_spread = bar.c, spread_t
        equity = self.broker.equity(bar.c, spread_t)
        if self.broker.positions and equity <= 0:
            self._record_closes(
                self.broker.close_all(t=t, bid=bar.c, spread=spread_t, kind="stop_out")
            )
            self.stopped_out = True
            equity = self.broker.balance
        self.equity_curve.append((t, round(equity, 6)))
        return StrategyContext(
            t=t,
            bar=bar,
            cursor=self.cursor,
            ind=self.ind,
            positions=list(self.broker.positions),
            balance=self.broker.balance,
            equity=equity,
            bid=bar.c,
            spread=spread_t,
            symbol=self.cfg.broker.symbol,
            digits=self.broker.digits,
            orderbook=self.snapshots.orderbook_at(t),
            bar_index=i,
        )

    def _decision(self, ctx: StrategyContext, action: str, reason: str, raw: Any = None) -> None:
        self.decisions.append({"barTs": ctx.t, "action": action, "reason": reason, "raw": raw})

    def apply_actions(self, ctx: StrategyContext, actions: Sequence[Action]) -> None:
        """Step 3: execute strategy/LLM actions at ``ctx.t`` through the guard and broker."""
        for a in actions:
            if a.kind == "hold":
                continue
            if a.kind == "close":
                if a.group_id:
                    recs = self.broker.close_group(
                        a.group_id, t=ctx.t, bid=ctx.bid, spread=ctx.spread
                    )
                elif a.ticket:
                    rec = self.broker.close(
                        a.ticket, t=ctx.t, bid=ctx.bid, spread=ctx.spread, volume=a.volume
                    )
                    recs = [rec] if rec else []
                else:
                    recs = self.broker.close_all(
                        t=ctx.t, bid=ctx.bid, spread=ctx.spread, actor="autopilot"
                    )
                self._record_closes(recs)
                self._decision(ctx, "close", a.reason, {"closed": [r["ticket"] for r in recs]})
                continue
            if a.kind == "modify":
                targets = [
                    p
                    for p in self.broker.positions
                    if p.ticket == a.ticket or (a.group_id and p.group_id == a.group_id)
                ]
                for p in targets:
                    self.broker.modify(p.ticket, t=ctx.t, sl=a.sl, tp=a.tp)
                self._decision(ctx, "modify", a.reason, {"sl": a.sl, "tp": a.tp})
                continue
            self._open(ctx, a)

    def _open(self, ctx: StrategyContext, a: Action) -> None:
        if a.side not in ("buy", "sell") or a.sl is None:
            self._decision(ctx, "rejected", "open_requires_side_and_sl")
            return
        if self.stopped_out:
            self._decision(ctx, "blocked", "stopped_out")
            return
        floating = self.broker.floating(ctx.bid, ctx.spread)
        block = self.guard.entry_block_reason(
            ctx.t,
            open_groups=self.broker.open_groups(),
            risk_groups=self.broker.risk_groups(),
            floating_today=floating,
        )
        if block:
            self._decision(ctx, "blocked", block, {"side": a.side})
            return
        est_fill = ctx.bid + ctx.spread if a.side == "buy" else ctx.bid
        size = self.guard.size(
            equity=ctx.equity,
            sl_distance=abs(est_fill - a.sl),
            value_per_price_per_lot=self.broker.value_per_price,
            min_lot=self.broker.min_lot,
            lot_step=self.broker.lot_step,
            max_lot=self.broker.max_lot,
        )
        volume = a.volume if a.volume is not None else size.volume
        if size.reason and a.volume is None:
            self._decision(ctx, "blocked", size.reason, {"side": a.side})
            return
        try:
            legs = self.broker.market_open(
                side=a.side,
                volume=volume,
                t=ctx.t,
                bid=ctx.bid,
                spread=ctx.spread,
                sl=a.sl,
                tp=a.tp,
                atr=self.ind.atr("M1") or self.ind.atr("M5"),
                splits=a.splits,
                ratchet=self.cfg.ratchet.enabled if a.ratchet is None else a.ratchet,
                tag=a.tag,
            )
        except ValueError as exc:
            self._decision(ctx, "rejected", str(exc), {"side": a.side})
            return
        self._decision(
            ctx,
            f"open_{a.side}",
            a.reason,
            {
                "tickets": [p.ticket for p in legs],
                "entry": legs[0].entry,
                "sl": a.sl,
                "tp": a.tp,
                "volume": volume,
            },
        )

    def finish(self) -> None:
        if self.broker.positions:
            t = self.cursor.t
            recs = self.broker.close_all(t=t, bid=self._last_bid, spread=self._last_spread)
            for r in recs:
                r["closeTrigger"] = "end_of_data"
            self._record_closes(recs)
            if self.equity_curve:
                self.equity_curve[-1] = (t, round(self.broker.balance, 6))

    def run(
        self,
        strategy: Strategy,
        *,
        cancel: threading.Event | None = None,
        progress: Callable[[float], None] | None = None,
    ) -> None:
        total = max(1, len(self.indices))
        for n, i in enumerate(self.indices):
            if cancel is not None and cancel.is_set():
                raise BacktestCancelled()
            ctx = self.execute_bar(i)
            if not self.stopped_out:
                self.apply_actions(ctx, strategy.on_bar(ctx))
            if progress is not None and n % 500 == 0:
                progress(n / total)
        self.finish()
        if progress is not None:
            progress(1.0)

    def downsampled_equity(self, max_points: int = EQUITY_POINTS_MAX) -> list[list[float]]:
        curve = self.equity_curve
        if len(curve) <= max_points:
            return [[t, e] for t, e in curve]
        step = len(curve) / max_points
        picked = [curve[int(k * step)] for k in range(max_points)]
        picked[-1] = curve[-1]
        return [[t, e] for t, e in picked]
