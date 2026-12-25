"""Mode B: AI bar replay with an event-driven LLM gate and a play/pause/step/speed controller.

The LLM is an injected ``llm_invoke(role=..., system_prompt=..., payload=...) -> dict`` so the
orchestrator can route it through the gateway. Calls only happen when the gate fires: price
near the plan zone (k * ATR M15), an M15 structure break, a volatility bar (> 2x ATR M5), a
crossed invalidation level, or a heartbeat every N bars. Calls are spaced by a minimum gap and
capped per run (see DEFAULT_* below). Backtest calls take the LOW priority
lane of the injected priority gate so live calls always go first.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from app.backtest.engine import Action, BacktestCancelled, BacktestEngine, StrategyContext

logger = logging.getLogger("nyxholm.backtest.replay")

REPLAY_ROLE = "backtrade_replay_agent"

# Replay budget defaults. One LLM call per gate trigger is expensive, so the defaults are frugal:
# a heartbeat every 48 M5 bars (4 hours), at least 6 M5 bars (30 minutes) between calls, and a
# hard cap of 60 calls per run. HARD_MAX_CALLS is the highest cap a request may ask for.
DEFAULT_HEARTBEAT_BARS = 48
DEFAULT_MIN_GAP_BARS = 6
DEFAULT_MAX_CALLS = 60
HARD_MAX_CALLS = 500
MAX_HEARTBEAT_BARS = 2016  # one week of M5 bars
LlmInvoke = Callable[..., Awaitable[dict[str, Any]]]

DEFAULT_REPLAY_SYSTEM_PROMPT = (
    "You are replaying historical bars one at a time. You only see data up to the current bar. "
    'Reply with ONE JSON object: {"action": "buy|sell|close|modify|hold", "side": '
    '"buy|sell|null", "sl": number|null, "tp": number|null, "invalidationLevel": '
    'number|null, "planZone": [low, high]|null, "detectedGame": string, "chosenTactic": '
    'string, "reason": string}. Every open needs a stop loss.'
)


class PriorityGate:
    """Two-lane semaphore: ``high()`` (live) always wins over waiting ``low()`` (backtest)."""

    def __init__(self, concurrency: int = 1) -> None:
        self._sem = asyncio.Semaphore(concurrency)
        self._high_waiting = 0
        self._idle = asyncio.Event()
        self._idle.set()

    @contextlib.asynccontextmanager
    async def high(self) -> AsyncIterator[None]:
        self._high_waiting += 1
        self._idle.clear()
        try:
            async with self._sem:
                yield
        finally:
            self._high_waiting -= 1
            if self._high_waiting == 0:
                self._idle.set()

    @contextlib.asynccontextmanager
    async def low(self) -> AsyncIterator[None]:
        while True:
            await self._idle.wait()
            await self._sem.acquire()
            if self._high_waiting == 0:
                break
            self._sem.release()
        try:
            yield
        finally:
            self._sem.release()


@contextlib.asynccontextmanager
async def _low_priority(priority: Any) -> AsyncIterator[None]:
    if priority is None:
        yield
    elif hasattr(priority, "low"):
        async with priority.low():
            yield
    else:
        async with priority:
            yield


class ReplayController:
    """Play/pause/step/speed control. ``base_delay`` seconds per bar at 1x (0 = batch)."""

    def __init__(self, *, paused: bool = False, speed: float = 1.0, base_delay: float = 0.0):
        self.paused = paused
        self.speed = 1.0
        self.set_speed(speed)
        self.base_delay = max(0.0, base_delay)
        self.cancelled = False
        self._steps = 0
        self._wake = asyncio.Event()
        self.bars_done = 0

    def play(self) -> None:
        self.paused = False
        self._wake.set()

    def pause(self) -> None:
        self.paused = True

    def step(self, n: int = 1) -> None:
        self._steps += max(1, int(n))
        self._wake.set()

    def set_speed(self, speed: float) -> None:
        self.speed = min(10.0, max(1.0, float(speed)))

    def cancel(self) -> None:
        self.cancelled = True
        self._wake.set()

    def state(self) -> dict[str, Any]:
        return {
            "paused": self.paused,
            "speed": self.speed,
            "pendingSteps": self._steps,
            "barsDone": self.bars_done,
            "cancelled": self.cancelled,
        }

    async def wait_turn(self) -> None:
        while True:
            if self.cancelled:
                raise BacktestCancelled()
            if not self.paused:
                break
            if self._steps > 0:
                self._steps -= 1
                return
            self._wake.clear()
            await self._wake.wait()
        if self.base_delay > 0:
            await asyncio.sleep(self.base_delay / self.speed)


@dataclass(slots=True)
class GateConfig:
    zone_atr_k: float = 0.5
    vol_mult: float = 2.0
    heartbeat_bars: int = DEFAULT_HEARTBEAT_BARS
    structure_lookback: int = 20
    max_calls: int | None = DEFAULT_MAX_CALLS
    # Minimum M5 bars between two calls. "initial" and "invalidation_crossed" are never held back.
    min_gap_bars: int = DEFAULT_MIN_GAP_BARS


class EventGate:
    def __init__(self, cfg: GateConfig) -> None:
        self.cfg = cfg
        self.plan_zone: tuple[float, float] | None = None
        self.invalidation: float | None = None
        self.bars_since_call = 0
        self.calls = 0
        self.skipped = 0
        self._m15_seen = 0
        self._last_bid: float | None = None

    def update_plan(self, decision: dict[str, Any]) -> None:
        zone = decision.get("planZone")
        if isinstance(zone, list | tuple) and len(zone) == 2:
            try:
                lo, hi = sorted((float(zone[0]), float(zone[1])))
                self.plan_zone = (lo, hi)
            except (TypeError, ValueError):
                pass
        inv = decision.get("invalidationLevel")
        if isinstance(inv, int | float):
            self.invalidation = float(inv)

    def reason(self, ctx: StrategyContext) -> str | None:
        self.bars_since_call += 1
        out = self._evaluate(ctx)
        self._last_bid = ctx.bid
        if (
            out is not None
            and self.calls > 0
            and out != "invalidation_crossed"
            and self.bars_since_call < self.cfg.min_gap_bars
        ):
            out = None
        if out is not None and self.cfg.max_calls is not None and self.calls >= self.cfg.max_calls:
            out = None
        if out is None:
            self.skipped += 1
            return None
        self.calls += 1
        self.bars_since_call = 0
        return out

    def _evaluate(self, ctx: StrategyContext) -> str | None:
        if self.calls == 0:
            return "initial"
        atr15 = ctx.ind.atr("M15")
        atr5 = ctx.ind.atr("M5")
        if self.plan_zone and atr15:
            lo, hi = self.plan_zone
            dist = 0.0 if lo <= ctx.bid <= hi else min(abs(ctx.bid - lo), abs(ctx.bid - hi))
            if dist <= self.cfg.zone_atr_k * atr15:
                return "near_plan_zone"
        if self.invalidation is not None and self._last_bid is not None:
            if (self._last_bid - self.invalidation) * (ctx.bid - self.invalidation) < 0:
                return "invalidation_crossed"
        n15 = ctx.cursor.count("M15")
        if n15 != self._m15_seen:
            self._m15_seen = n15
            bars = ctx.cursor.visible("M15", self.cfg.structure_lookback + 1)
            if len(bars) > 2:
                last, prior = bars[-1], bars[:-1]
                if last.c > max(b.h for b in prior) or last.c < min(b.lo for b in prior):
                    return "structure_break"
        if atr5 and (ctx.bar.h - ctx.bar.lo) > self.cfg.vol_mult * atr5:
            return "volatility_spike"
        if self.bars_since_call >= self.cfg.heartbeat_bars:
            return "heartbeat"
        return None


_JSON_RE = re.compile(r"\{.*\}", re.DOTALL)


def parse_llm_decision(result: Any) -> dict[str, Any]:
    """Extract the decision object from an LLM response (dict, nested or JSON text)."""
    obj: Any = result
    if isinstance(obj, dict):
        for key in ("decision", "json", "parsed"):
            if isinstance(obj.get(key), dict):
                obj = obj[key]
                break
        else:
            for key in ("content", "text", "output"):
                if isinstance(obj.get(key), str):
                    obj = obj[key]
                    break
    if isinstance(obj, str):
        m = _JSON_RE.search(obj)
        if not m:
            raise ValueError("LLM response has no JSON object")
        obj = json.loads(m.group(0))
    if not isinstance(obj, dict):
        raise ValueError("LLM decision is not an object")
    action = str(obj.get("action") or "hold").strip().lower()
    side = obj.get("side")
    if action in ("buy", "open_buy", "long"):
        action, side = "open", "buy"
    elif action in ("sell", "open_sell", "short"):
        action, side = "open", "sell"
    elif action in ("wait", "skip", "none", "no_trade"):
        action = "hold"
    elif action in ("move_sl", "ratchet", "update_sl"):
        action = "modify"
    if action not in ("open", "close", "modify", "hold"):
        raise ValueError(f"unknown action {action!r}")

    def num(key: str) -> float | None:
        v = obj.get(key)
        return float(v) if isinstance(v, int | float | str) and str(v).strip() else None

    return {
        "action": action,
        "side": str(side).lower() if side else None,
        "sl": num("sl"),
        "tp": num("tp"),
        "invalidationLevel": num("invalidationLevel"),
        "planZone": obj.get("planZone"),
        "detectedGame": obj.get("detectedGame"),
        "chosenTactic": obj.get("chosenTactic"),
        "reason": str(obj.get("reason") or ""),
    }


def _usage(result: Any) -> dict[str, Any]:
    if not isinstance(result, dict):
        return {}
    usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
    return {
        "model": result.get("model") or usage.get("model"),
        "effort": result.get("effort") or usage.get("effort"),
        "tokensIn": int(usage.get("inputTokens") or usage.get("input_tokens") or 0),
        "tokensOut": int(usage.get("outputTokens") or usage.get("output_tokens") or 0),
    }


class AiReplayRunner:
    def __init__(
        self,
        engine: BacktestEngine,
        llm_invoke: LlmInvoke,
        *,
        controller: ReplayController | None = None,
        gate: GateConfig | None = None,
        system_prompt: str = DEFAULT_REPLAY_SYSTEM_PROMPT,
        priority: Any = None,
        decision_sink: Callable[[dict[str, Any]], None] | None = None,
        progress: Callable[[float], None] | None = None,
        recent_bars: int = 24,
    ) -> None:
        self.engine = engine
        self.llm_invoke = llm_invoke
        self.controller = controller or ReplayController()
        self.gate = EventGate(gate or GateConfig())
        self.system_prompt = system_prompt
        self.priority = priority
        self.decision_sink = decision_sink
        self.progress = progress
        self.recent_bars = recent_bars
        self.decisions: list[dict[str, Any]] = []
        self.tokens_in = 0
        self.tokens_out = 0

    def build_payload(self, ctx: StrategyContext, trigger: str) -> dict[str, Any]:
        wib = datetime.fromtimestamp(ctx.t, UTC) + timedelta(hours=7)
        return {
            "mode": "bar_replay",
            "t": ctx.t,
            "timeWib": wib.strftime("%Y-%m-%d %H:%M WIB"),
            "trigger": trigger,
            "symbol": ctx.symbol,
            "bid": ctx.bid,
            "spread": ctx.spread,
            "orderBook": ctx.orderbook,
            "balance": round(ctx.balance, 6),
            "equity": round(ctx.equity, 6),
            "positions": [
                {
                    "ticket": p.ticket,
                    "side": p.side,
                    "volume": p.volume,
                    "entry": p.entry,
                    "sl": p.sl,
                    "tp": p.tp,
                    "peakR": round(p.peak_r, 3),
                }
                for p in ctx.positions
            ],
            "indicators": ctx.ind.snapshot(heavy=True),
            "recentM5": [
                [b.ts, b.o, b.h, b.lo, b.c] for b in ctx.cursor.visible("M5", self.recent_bars)
            ],
            "plan": {
                "zone": list(self.gate.plan_zone) if self.gate.plan_zone else None,
                "invalidationLevel": self.gate.invalidation,
            },
        }

    def _to_actions(self, d: dict[str, Any], ctx: StrategyContext) -> list[Action]:
        if d["action"] == "open":
            if d["side"] not in ("buy", "sell"):
                raise ValueError("open decision without side")
            return [Action("open", side=d["side"], sl=d["sl"], tp=d["tp"], reason=d["reason"])]
        if d["action"] == "close":
            return [Action("close", reason=d["reason"])]
        if d["action"] == "modify":
            return [
                Action("modify", ticket=p.ticket, sl=d["sl"], tp=d["tp"], reason=d["reason"])
                for p in ctx.positions
            ]
        return []

    def _record(self, row: dict[str, Any]) -> None:
        row["seq"] = len(self.decisions)
        self.decisions.append(row)
        if self.decision_sink is not None:
            self.decision_sink(row)

    async def _decide(self, ctx: StrategyContext, trigger: str) -> None:
        payload = self.build_payload(ctx, trigger)
        async with _low_priority(self.priority):
            result = await self.llm_invoke(
                role=REPLAY_ROLE, system_prompt=self.system_prompt, payload=payload
            )
        usage = _usage(result)
        self.tokens_in += usage.get("tokensIn", 0)
        self.tokens_out += usage.get("tokensOut", 0)
        try:
            decision = parse_llm_decision(result)
            actions = self._to_actions(decision, ctx)
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self._record(
                {"barTs": ctx.t, "action": "invalid", "reason": str(exc), "raw": result, **usage}
            )
            return
        self.gate.update_plan(decision)
        before = len(self.engine.decisions)
        self.engine.apply_actions(ctx, actions)
        outcome = self.engine.decisions[before:]
        self._record(
            {
                "barTs": ctx.t,
                "action": decision["action"] if decision["action"] != "open" else decision["side"],
                "reason": decision["reason"],
                "trigger": trigger,
                "raw": {"decision": decision, "execution": outcome},
                **usage,
            }
        )

    async def run(self) -> None:
        engine = self.engine
        total = max(1, engine.total_bars)
        for n, i in enumerate(engine.indices):
            await self.controller.wait_turn()
            ctx = engine.execute_bar(i)
            self.controller.bars_done = n + 1
            if not engine.stopped_out:
                trigger = self.gate.reason(ctx)
                if trigger is not None:
                    await self._decide(ctx, trigger)
            if self.progress is not None and n % 50 == 0:
                self.progress(n / total)
            await asyncio.sleep(0)  # stay cooperative even in batch mode
        engine.finish()
        if self.progress is not None:
            self.progress(1.0)
