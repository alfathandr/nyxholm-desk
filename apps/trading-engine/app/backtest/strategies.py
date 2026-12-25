"""Built-in mechanical strategies for Mode A fast backtests.

Both only read ``ctx`` (visible bars and incremental indicators); they never see the future.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.backtest.engine import Action, Strategy, StrategyContext


@dataclass(slots=True)
class SweepReversalParams:
    sl_atr_buffer: float = 0.25  # structural SL beyond the sweep wick by k * ATR(M5)
    min_sl_atr: float = 0.6
    max_sl_atr: float = 3.0
    tp_r: float = 2.0
    tp1_r: float | None = None  # when set, 50% closes at tp1_r and the runner rides the ratchet
    lookback: int = 20


class SweepReversalStrategy:
    """Trend-aligned M5 liquidity sweep reversal (quant.classify_sweep with H1/M15 filter)."""

    name = "sweep_reversal"

    def __init__(self, params: SweepReversalParams | None = None) -> None:
        self.p = params or SweepReversalParams()

    def on_bar(self, ctx: StrategyContext) -> list[Action]:
        if ctx.positions:
            return []
        sweep = ctx.ind.sweep("M5", self.p.lookback)
        atr = ctx.ind.atr("M5")
        if not sweep or atr is None or sweep.get("trendContext") != "trend_aligned":
            return []
        bar = ctx.bar
        side = "buy" if sweep["side"] == "bullish" else "sell"
        entry = ctx.bid + ctx.spread if side == "buy" else ctx.bid
        if side == "buy":
            sl = bar.lo - self.p.sl_atr_buffer * atr
        else:
            sl = bar.h + ctx.spread + self.p.sl_atr_buffer * atr
        dist = abs(entry - sl)
        if dist < self.p.min_sl_atr * atr:
            sl = (
                entry - self.p.min_sl_atr * atr
                if side == "buy"
                else entry + self.p.min_sl_atr * atr
            )
            dist = abs(entry - sl)
        if dist > self.p.max_sl_atr * atr:
            return []
        d = 1 if side == "buy" else -1
        tp = round(entry + d * self.p.tp_r * dist, ctx.digits)
        sl = round(sl, ctx.digits)
        reason = f"sweep {sweep['side']} level={float(sweep['level']):.{ctx.digits}f}"
        if self.p.tp1_r is not None:
            tp1 = round(entry + d * self.p.tp1_r * dist, ctx.digits)
            return [
                Action("open", side=side, sl=sl, splits=[(0.5, tp1), (0.5, None)], reason=reason)
            ]
        return [Action("open", side=side, sl=sl, tp=tp, reason=reason)]


@dataclass(slots=True)
class EmaPullbackParams:
    fast: int = 20
    mid: int = 50
    touch_atr: float = 0.15
    sl_atr_buffer: float = 0.3
    tp_r: float = 1.5
    require_h1: bool = True


class EmaPullbackStrategy:
    """M5 pullback into the fast EMA in the direction of the EMA stack and the H1 trend."""

    name = "ema_pullback"

    def __init__(self, params: EmaPullbackParams | None = None) -> None:
        self.p = params or EmaPullbackParams()

    def on_bar(self, ctx: StrategyContext) -> list[Action]:
        if ctx.positions:
            return []
        fast = ctx.ind.ema("M5", self.p.fast)
        mid = ctx.ind.ema("M5", self.p.mid)
        atr = ctx.ind.atr("M5")
        if fast is None or mid is None or atr is None or atr <= 0:
            return []
        b = ctx.bar
        h1 = ctx.ind.trend("H1")
        tol = self.p.touch_atr * atr
        if fast > mid and (not self.p.require_h1 or h1 == "bullish"):
            if b.lo <= fast + tol and b.c > fast and b.c > b.o:
                entry = ctx.bid + ctx.spread
                sl = min(b.lo, mid) - self.p.sl_atr_buffer * atr
                tp = entry + self.p.tp_r * (entry - sl)
                return [
                    Action(
                        "open",
                        side="buy",
                        sl=round(sl, ctx.digits),
                        tp=round(tp, ctx.digits),
                        reason="ema_pullback_long",
                    )
                ]
        if fast < mid and (not self.p.require_h1 or h1 == "bearish"):
            if b.h >= fast - tol and b.c < fast and b.c < b.o:
                entry = ctx.bid
                sl = max(b.h, mid) + ctx.spread + self.p.sl_atr_buffer * atr
                tp = entry - self.p.tp_r * (sl - entry)
                return [
                    Action(
                        "open",
                        side="sell",
                        sl=round(sl, ctx.digits),
                        tp=round(tp, ctx.digits),
                        reason="ema_pullback_short",
                    )
                ]
        return []


STRATEGIES: dict[str, tuple[type[Any], type[Any]]] = {
    "sweep_reversal": (SweepReversalStrategy, SweepReversalParams),
    "ema_pullback": (EmaPullbackStrategy, EmaPullbackParams),
}


def build_strategy(name: str, params: dict[str, Any] | None = None) -> Strategy:
    if name not in STRATEGIES:
        raise ValueError(f"unknown strategy {name!r}; available: {sorted(STRATEGIES)}")
    cls, params_cls = STRATEGIES[name]
    known = set(params_cls.__dataclass_fields__)
    raw = params or {}
    unknown = set(raw) - known
    if unknown:
        raise ValueError(f"unknown {name} params: {sorted(unknown)}")
    return cls(params_cls(**raw))
