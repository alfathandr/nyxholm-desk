"""Always-On Autonomous AI Trading Autopilot.

One switch: ON -> analyses M1 / M5 / M15 (H1 bias), picks its own strategy, opens BUY / SELL
directly through the safety belt, and manages open positions autonomously (BE, SL+, trailing SL+,
raise or remove TP, partial/full close).

Lifecycle rules:
- Remains active across restarts until turned OFF, kill-switched, or daily USD loss cap hits.
- Pressing OFF while positions are open enters `winding_down` (`user_off`): no new entries,
  keeps managing open positions until all are closed, then turns OFF automatically.
- Reaching `maxDailyLossUsd` while positions are open enters `winding_down` (`daily_loss_limit`):
  no new entries, wakes the AI to re-analyse (hold if reversal potential is strong, otherwise
  close), and turns OFF automatically once all positions finish.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from app.ai.client import (
    ROLE_FAST_SCANNER,
    ROLE_SESSION_GAMEPLAN,
    AIInvokeError,
    AIInvokeMeta,
    invoke_ai_detailed,
    is_quota_reply,
)
from app.bot.autopilot_context import (
    PositionTrack,
    _safe_history,
    active_plan_lock_context,
    apply_plan_lock,
    build_context,
    build_prompts,
    extract_cycle_decision_meta,
    extract_cycle_plan_visuals,
    extract_cycle_strategy,
    parse_ai_cycle_response,
    plan_reference_level,
    public_cycle_details,
    reconcile_analysis_with_live_positions,
)
from app.bot.autopilot_schedule import evaluate_schedule_window, format_timezone_short
from app.bot.desk import AutopilotDesk
from app.bot.journal import classify_session, diagnose_trade
from app.bot.quant import (
    analyze_timeframe,
    compute_atr,
    compute_volume_metrics,
    detect_candle_patterns,
    detect_liquidity_zones,
)
from app.bot.state_machine import LlmRole
from app.domain import (
    ZERO,
    TickSnapshot,
    fmt_price,
    parse_decimal,
    utc_now,
)
from app.instruments import (
    evaluate_market_hours,
    get_instrument_profile,
    normalize_instrument,
    pending_orders_allowed,
)
from app.ledger.pairing import classify_exit_reason, opposite_side, resolve_direction
from app.public_chart import active_cycle_log_id
from app.risk.guard import account_units_per_usd, compute_daily_loss_usd
from app.risk.sl_gate import evaluate_sl_gate, resolve_sl_gate_config
from app.schemas.trading import (
    Timeframe,
    TradingAutopilotAIHealth,
    TradingAutopilotConfig,
    TradingAutopilotLogItem,
    TradingAutopilotState,
    TradingAutopilotStatusPill,
    TradingAutopilotUpdateRequest,
    TradingOpenPositionRequest,
    TradingOrder,
    TradingPlaceOrderRequest,
)
from app.strategies.runtime_vars import RuntimeVars, build_runtime_vars
from app.strategies.service import compile_strategy_prompt

if TYPE_CHECKING:
    from app.runtime import TradingRuntime

logger = logging.getLogger("nyxholm.trading.autopilot")

# Price-scale thresholds (urgent move, SL/TP proximity, fast-guard step, armed chase/stale
# distance) live on the per-instrument profile and risk limits, never as module literals.
URGENT_TRIGGER_COOLDOWN_SECONDS = 15
CONSECUTIVE_AI_ERRORS_PAUSE = 10
FEED_STALE_WARN_MULTIPLIER = 3
# Default armed-plan age; the owner sets the live value via armedPlanTtlMinutes.
ARMED_PLAN_TTL_SECONDS = 20 * 60
# AI timeouts in a row that cancel every armed plan instead of letting Python revalidate it.
ARMED_PLAN_TIMEOUT_CANCEL_STREAK = 2
PENDING_ORDER_TTL_SECONDS = 15 * 60
PENDING_ORDER_TARGET_RUN_RATIO = Decimal("0.50")
MIN_FIB_RR_RATIO = Decimal("1.618")
TIMEFRAME_SECONDS: dict[str, int] = {"M1": 60, "M5": 300, "M15": 900}

AutopilotDecisionFn = Callable[[str, str], Awaitable[tuple[str, str]]]
_ENTRY_ACTIONS = frozenset(
    {"open_position", "trading_open_position", "place_order", "trading_place_order"}
)


def compute_fibonacci_sl_stage(
    *,
    best_move: Decimal,
    move_usd: Decimal,
    cur_sl_dist: Decimal | None,
    be_offset: Decimal,
    instrument: str = "XAUUSD",
    contract_size: Decimal | None = None,
    volume: Decimal | None = None,
    initial_sl_dist: Decimal | None = None,
) -> tuple[Decimal | None, str, bool]:
    """Compute Fast Profit Guard stage: SL-Half -> BE+ -> Fibonacci SL+ (2, 3, 5, 8, ...).

    Supports R-multiple scaling when ``initial_sl_dist`` is tighter than the instrument
    default ``fib_unit`` so tight stops on ETHUSD/EURUSD still ratchet promptly.
    Returns ``(target_offset_from_entry, stage_label, allow_below_be)``.
    Positive ``target_offset_from_entry`` locks profit past entry; negative cuts initial risk.
    """
    profile = get_instrument_profile(instrument)
    unit = profile.fib_unit
    quant = Decimal("10") ** (-profile.point_digits)

    if contract_size is not None and volume is not None and contract_size > ZERO and volume > ZERO:
        r_dist = initial_sl_dist if initial_sl_dist is not None and initial_sl_dist > ZERO else None
        if r_dist is not None and r_dist < unit:
            if best_move >= (r_dist * Decimal("2.50")):
                lock_off = max(be_offset, (r_dist * Decimal("1.50")).quantize(quant))
                return lock_off, "SL+ Fib +1.5R", False
            if best_move >= (r_dist * Decimal("1.50")):
                lock_off = max(be_offset, (r_dist * Decimal("0.50")).quantize(quant))
                return lock_off, "SL+ Fib +0.5R", False
            if best_move >= r_dist and move_usd >= (r_dist * Decimal("0.80")):
                return be_offset, "BE+", False
            if cur_sl_dist is not None and cur_sl_dist > (r_dist * Decimal("0.60")):
                if (
                    best_move >= (r_dist * Decimal("0.50"))
                    and move_usd >= (r_dist * Decimal("0.45"))
                ):
                    half_dist = max(
                        profile.min_sl_floor, (cur_sl_dist * Decimal("0.50")).quantize(quant)
                    )
                    return -half_dist, "SL-Half", True
            return None, "", False

    if best_move >= unit * Decimal("3"):
        a, b = 2, 3
        prev_fib = a
        triggered = b
        while Decimal(b) * unit <= best_move:
            prev_fib = a
            triggered = b
            a, b = b, a + b
        lock_offset = (
            max(be_offset, unit)
            if triggered == 3
            else max(be_offset, (Decimal(prev_fib) * unit).quantize(quant))
        )
        return lock_offset, f"SL+ Fib {triggered}", False

    if best_move >= unit * Decimal("2") and move_usd >= unit * Decimal("1.40"):
        return be_offset, "BE+", False

    if cur_sl_dist is not None and cur_sl_dist > unit * Decimal("1.10"):
        half_dist = (cur_sl_dist * Decimal("0.50")).quantize(quant)
        half_trigger = min(unit * Decimal("1.60"), max(unit, half_dist))
        if best_move >= half_trigger and move_usd >= unit * Decimal("0.90"):
            new_sl_dist = max(unit, half_dist)
            return -new_sl_dist, "SL-Half", True

    return None, "", False


class AIAutopilotRunner:
    """Single always-on autonomous AI trading loop + optional sub-second Profit Guard."""

    def __init__(
        self,
        runtime: TradingRuntime,
        *,
        decision_fn: AutopilotDecisionFn | None = None,
    ) -> None:
        self._rt = runtime
        self._decision_fn = decision_fn
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._cycle_lock = asyncio.Lock()
        self._tick_lock = asyncio.Lock()
        self._running_cycle = False
        self._active_guard_mode = False
        self._active_open_positions = 0
        self._current_activity: str | None = None
        self._last_cycle_price: Decimal | None = None
        self._last_urgent_wake_at: datetime | None = None
        self._pending_urgent_reason: str | None = None
        self._daily_loss_usd: Decimal = ZERO
        # When the cached figure above was computed (None = never since start/reset).
        self._daily_loss_checked_at: datetime | None = None
        self._last_ai_fallback: bool | None = None
        self._daily_loss_limit_reached = False
        self._consecutive_errors = 0
        self._ai_timeout_streak = 0
        self._quota_notified = False
        self._last_action_feedback: list[str] = []
        self._last_decision_meta: dict[str, Any] | None = None
        self._last_fast_guard_at: dict[str, float] = {}
        self._last_pending_reap_at: float = 0.0
        self._pending_stop_sl_armed: set[str] = set()
        self._armed_plans: list[dict[str, Any]] = []
        self._locked_plans: list[dict[str, Any]] = []
        self.position_tracks: dict[str, PositionTrack] = {}
        self._trade_context_by_pos_id: dict[str, dict[str, Any]] = {}
        self._pending_cid_context: dict[str, dict[str, Any]] = {}
        self._pending_order_context: dict[str, dict[str, Any]] = {}
        self._closed_hints_by_pos_id: dict[str, dict[str, str]] = {}
        self._last_market_meta: dict[str, Any] = {}
        self._synced_journal_ids: set[str] = set()
        self._journal_sync_lock = asyncio.Lock()
        self._active_session_id: str | None = self._rt.store.get_active_autopilot_session_id(
            self._rt.active_mode
        )
        self._last_ai_attempt = self._rt.store.latest_autopilot_ai_attempt()
        self._recorded_close_event_pos_ids: set[str] = set()
        self._last_schedule_start_fail_at: float = 0.0
        # Python Ratchet + sizing + desk state machine (app.bot.desk)
        self.desk = AutopilotDesk(runtime)
        self._cycle_task_role: str | None = None
        self._last_llm_wait: str | None = None
        self._pending_partials: dict[str, dict[str, Any]] = {}

    @staticmethod
    def _opt_float(val: Any) -> float | None:
        if val is None or isinstance(val, bool):
            return None
        try:
            num = float(str(val).strip())
        except (ValueError, TypeError):
            return None
        return num if num == num and abs(num) != float("inf") else None

    @classmethod
    def _has_nearby_liquidity(
        cls,
        liquidity_zones: list[dict[str, Any]] | tuple[dict[str, Any], ...],
        *,
        entry_price: float | None,
        stop_loss: float | None,
        atr14: float | None,
        side: str | None = None,
        instrument: str = "XAUUSD",
    ) -> bool:
        if not liquidity_zones or stop_loss is None:
            return False
        profile = get_instrument_profile(instrument)
        tol = max(
            float(profile.fib_unit * Decimal("0.75")),
            0.6 * (atr14 if atr14 and atr14 > 0 else float(profile.fallback_atr)),
        )
        trade_side = (side or "").strip().lower()
        if trade_side not in ("buy", "sell") and entry_price is not None:
            if stop_loss < entry_price:
                trade_side = "buy"
            elif stop_loss > entry_price:
                trade_side = "sell"
        for zone in liquidity_zones:
            status = str(zone.get("status") or "untested").lower()
            if status != "untested":
                continue
            z_low = cls._opt_float(zone.get("zoneLow"))
            z_high = cls._opt_float(zone.get("zoneHigh"))
            z_price = cls._opt_float(zone.get("price"))
            if z_low is None:
                z_low = z_price
            if z_high is None:
                z_high = z_price
            if z_low is None or z_high is None:
                continue
            zone_side = str(zone.get("side") or "").strip().lower()
            if trade_side == "buy":
                if zone_side == "bsl":
                    continue
                if entry_price is not None and z_low > entry_price:
                    continue
            elif trade_side == "sell":
                if zone_side == "ssl":
                    continue
                if entry_price is not None and z_high < entry_price:
                    continue
            if (z_low - tol) <= stop_loss <= (z_high + tol):
                return True
        return False

    def _infer_market_meta_from_gateway(
        self,
        *,
        entry_price: float | None,
        stop_loss: float | None,
        spread_usd: float | None = None,
        side: str | None = None,
    ) -> dict[str, Any]:
        active_instrument = self._rt.market_data.instrument
        profile = get_instrument_profile(active_instrument)
        round_digits = max(3, profile.point_digits)
        meta: dict[str, Any] = dict(self._last_market_meta)
        if spread_usd is not None:
            meta["spreadUsd"] = round(spread_usd, round_digits)
        elif self._rt.market_data.latest_tick is not None:
            meta["spreadUsd"] = round(
                float(self._rt.market_data.latest_tick.spread_usd), round_digits
            )

        try:
            m5_bars = list(self._rt.market_data.get_candles("M5", count=30).items)
        except Exception:
            m5_bars = []

        if m5_bars:
            ind = analyze_timeframe("M5", m5_bars, instrument=active_instrument)
            if len(m5_bars) >= 20 or ind.ema_20 is not None:
                meta["m5Trend"] = ind.trend_bias
            if ind.rvol is not None:
                meta["rvol"] = round(float(ind.rvol), 2)
            if ind.atr_14 is not None:
                meta["atr14"] = round(float(ind.atr_14), round_digits)
            liq_zones = detect_liquidity_zones(
                m5_bars, atr14=ind.atr_14, instrument=active_instrument
            )
            meta["hadNearbyLiquidity"] = self._has_nearby_liquidity(
                liq_zones,
                entry_price=entry_price,
                stop_loss=stop_loss,
                atr14=self._opt_float(meta.get("atr14")),
                side=side,
                instrument=active_instrument,
            )
        elif isinstance(meta.get("liquidityZones"), list):
            meta["hadNearbyLiquidity"] = self._has_nearby_liquidity(
                meta["liquidityZones"],
                entry_price=entry_price,
                stop_loss=stop_loss,
                atr14=self._opt_float(meta.get("atr14")),
                side=side,
                instrument=active_instrument,
            )
        return meta

    def capture_open_trade_context(
        self,
        *,
        position_id: str | None,
        client_request_id: str | None = None,
        side: str,
        entry_price: str | None,
        stop_loss: str | None,
        take_profit: str | None = None,
        spread_usd: float | None = None,
        entry_source: str = "manual",
        strategy_tag: str | None = None,
        plan_kind: str | None = None,
        m5_trend: str | None = None,
        rvol: float | None = None,
        atr14: float | None = None,
        had_nearby_liquidity: bool | None = None,
        opened_at: str | None = None,
        session_id: str | None = None,
        engine_type: str | None = None,
        model_name: str | None = None,
        provider_label: str | None = None,
        cycle_log_id: str | None = None,
        overwrite_existing: bool = False,
    ) -> None:
        entry_f = self._opt_float(entry_price)
        sl_f = self._opt_float(stop_loss)
        inferred = self._infer_market_meta_from_gateway(
            entry_price=entry_f, stop_loss=sl_f, spread_usd=spread_usd, side=side
        )
        ctx: dict[str, Any] = {
            "side": side,
            "entryPrice": entry_price,
            "stopLoss": stop_loss,
            "initialStopLoss": stop_loss,
            "takeProfit": take_profit,
            "entrySource": entry_source,
            "strategyTag": strategy_tag,
            "planKind": plan_kind,
            "m5Trend": m5_trend if m5_trend is not None else inferred.get("m5Trend"),
            "rvol": rvol if rvol is not None else self._opt_float(inferred.get("rvol")),
            "spreadUsd": (
                spread_usd if spread_usd is not None else self._opt_float(inferred.get("spreadUsd"))
            ),
            "atr14": atr14 if atr14 is not None else self._opt_float(inferred.get("atr14")),
            "hadNearbyLiquidity": (
                bool(had_nearby_liquidity)
                if had_nearby_liquidity is not None
                else bool(inferred.get("hadNearbyLiquidity", False))
            ),
            "openedAt": opened_at or utc_now().isoformat(),
            "sessionId": session_id,
            "engineType": engine_type,
            "modelName": model_name,
            "providerLabel": provider_label,
            "cycleLogId": cycle_log_id,
            "maxFavorableUsd": 0.0,
        }
        if position_id:
            existing = self._trade_context_by_pos_id.get(position_id)
            if existing is None or overwrite_existing:
                if existing is not None:
                    ctx["maxFavorableUsd"] = max(
                        float(existing.get("maxFavorableUsd") or 0.0),
                        float(ctx.get("maxFavorableUsd") or 0.0),
                    )
                    if existing.get("initialStopLoss"):
                        ctx["initialStopLoss"] = existing["initialStopLoss"]
                    if existing.get("openedAt") and not opened_at:
                        ctx["openedAt"] = existing["openedAt"]
                    for meta_k in (
                        "sessionId",
                        "engineType",
                        "modelName",
                        "providerLabel",
                        "cycleLogId",
                    ):
                        if not ctx.get(meta_k) and existing.get(meta_k):
                            ctx[meta_k] = existing[meta_k]
                self._trade_context_by_pos_id[position_id] = ctx
            else:
                for key, val in ctx.items():
                    if val is not None and existing.get(key) is None:
                        existing[key] = val
        elif client_request_id:
            self._pending_cid_context[client_request_id] = ctx
            if len(self._pending_cid_context) > 100:
                oldest = next(iter(self._pending_cid_context))
                self._pending_cid_context.pop(oldest, None)

    def capture_pending_order_context(
        self,
        *,
        order_id: str | None,
        client_request_id: str | None = None,
        side: str,
        price: str | None,
        stop_loss: str | None,
        take_profit: str | None = None,
        spread_usd: float | None = None,
        entry_source: str = "manual",
        strategy_tag: str | None = None,
        plan_kind: str | None = None,
        m5_trend: str | None = None,
        rvol: float | None = None,
        atr14: float | None = None,
        had_nearby_liquidity: bool | None = None,
        session_id: str | None = None,
        engine_type: str | None = None,
        model_name: str | None = None,
        provider_label: str | None = None,
        cycle_log_id: str | None = None,
        placed_price: str | None = None,
    ) -> None:
        key = order_id or client_request_id
        existing_placed = (
            (self._pending_order_context.get(key) or {}).get("placedPrice") if key else None
        )
        entry_f = self._opt_float(price)
        sl_f = self._opt_float(stop_loss)
        inferred = self._infer_market_meta_from_gateway(
            entry_price=entry_f, stop_loss=sl_f, spread_usd=spread_usd, side=side
        )
        ctx: dict[str, Any] = {
            "side": side,
            "entryPrice": price,
            "stopLoss": stop_loss,
            "initialStopLoss": stop_loss,
            "takeProfit": take_profit,
            "placedPrice": placed_price if placed_price is not None else existing_placed,
            "entrySource": entry_source,
            "strategyTag": strategy_tag,
            "planKind": plan_kind,
            "m5Trend": m5_trend if m5_trend is not None else inferred.get("m5Trend"),
            "rvol": rvol if rvol is not None else self._opt_float(inferred.get("rvol")),
            "spreadUsd": (
                spread_usd if spread_usd is not None else self._opt_float(inferred.get("spreadUsd"))
            ),
            "atr14": atr14 if atr14 is not None else self._opt_float(inferred.get("atr14")),
            "hadNearbyLiquidity": (
                bool(had_nearby_liquidity)
                if had_nearby_liquidity is not None
                else bool(inferred.get("hadNearbyLiquidity", False))
            ),
            "sessionId": session_id,
            "engineType": engine_type,
            "modelName": model_name,
            "providerLabel": provider_label,
            "cycleLogId": cycle_log_id,
            "maxFavorableUsd": 0.0,
        }
        if key:
            self._pending_order_context[key] = ctx
            if len(self._pending_order_context) > 100:
                oldest = next(iter(self._pending_order_context))
                self._pending_order_context.pop(oldest, None)

    def bind_position_context(
        self,
        *,
        position_id: str,
        client_request_id: str | None = None,
        order_id: str | None = None,
        entry_price: str | None = None,
        stop_loss: str | None = None,
        take_profit: str | None = None,
        side: str | None = None,
        opened_at: str | None = None,
    ) -> None:
        if not position_id:
            return
        ctx: dict[str, Any] | None = None
        if client_request_id and client_request_id in self._pending_cid_context:
            ctx = self._pending_cid_context.pop(client_request_id)
        if order_id and order_id in self._pending_order_context:
            ord_ctx = self._pending_order_context.pop(order_id)
            if ctx is None:
                ctx = ord_ctx
        if ctx is None and position_id in self._trade_context_by_pos_id:
            ctx = self._trade_context_by_pos_id[position_id]
        if ctx is None:
            ctx = {
                "side": side or "",
                "entrySource": "pending",
                "maxFavorableUsd": 0.0,
            }
        if entry_price:
            ctx["entryPrice"] = entry_price
        if stop_loss:
            ctx["stopLoss"] = stop_loss
            if not ctx.get("initialStopLoss"):
                ctx["initialStopLoss"] = stop_loss
        if take_profit:
            ctx["takeProfit"] = take_profit
        if side:
            ctx["side"] = side

        eff_side = str(ctx.get("side") or side or "").strip().lower() or None
        inferred = self._infer_market_meta_from_gateway(
            entry_price=self._opt_float(ctx.get("entryPrice")),
            stop_loss=self._opt_float(ctx.get("stopLoss")),
            side=eff_side,
        )
        if inferred.get("m5Trend") is not None:
            ctx["m5Trend"] = inferred.get("m5Trend")
        if (ref_rvol := self._opt_float(inferred.get("rvol"))) is not None:
            ctx["rvol"] = ref_rvol
        if (ref_spread := self._opt_float(inferred.get("spreadUsd"))) is not None:
            ctx["spreadUsd"] = ref_spread
        if (ref_atr := self._opt_float(inferred.get("atr14"))) is not None:
            ctx["atr14"] = ref_atr
        if "hadNearbyLiquidity" in inferred:
            ctx["hadNearbyLiquidity"] = bool(inferred.get("hadNearbyLiquidity", False))

        ctx["openedAt"] = opened_at or utc_now().isoformat()
        self._trade_context_by_pos_id[position_id] = ctx

    def record_close_hint(
        self, position_id: str, *, close_kind: str, reason: str = "", actor: str = ""
    ) -> None:
        if not position_id:
            return
        prev = self._closed_hints_by_pos_id.get(position_id) or {}
        self._closed_hints_by_pos_id[position_id] = {
            "closeKind": close_kind,
            "reason": reason,
            "actor": actor or str(prev.get("actor") or ""),
        }
        if len(self._closed_hints_by_pos_id) > 200:
            oldest = next(iter(self._closed_hints_by_pos_id))
            self._closed_hints_by_pos_id.pop(oldest, None)

    def _update_trade_context_on_tick(self, pos: Any, pnl_dec: Decimal) -> None:
        ctx = self._trade_context_by_pos_id.get(pos.id)
        if ctx is None:
            comment = str(getattr(pos, "comment", "") or "")
            order_id = comment.split(":", 1)[1] if comment.startswith("pending:") else None
            if order_id and order_id in self._pending_order_context:
                self.bind_position_context(
                    position_id=pos.id,
                    order_id=order_id,
                    entry_price=pos.open_price,
                    stop_loss=pos.stop_loss,
                    take_profit=pos.take_profit,
                    side=pos.side,
                    opened_at=pos.opened_at.isoformat(),
                )
                ctx = self._trade_context_by_pos_id.get(pos.id)
            else:
                # Match pending real-mode CID context if WS didn't provide position_id yet
                matched_cid: str | None = None
                for cid, p_ctx in list(self._pending_cid_context.items()):
                    if p_ctx.get("side") == pos.side:
                        matched_cid = cid
                        break
                if matched_cid is not None:
                    self.bind_position_context(
                        position_id=pos.id,
                        client_request_id=matched_cid,
                        entry_price=pos.open_price,
                        stop_loss=pos.stop_loss,
                        take_profit=pos.take_profit,
                        side=pos.side,
                        opened_at=pos.opened_at.isoformat(),
                    )
                    ctx = self._trade_context_by_pos_id.get(pos.id)
        if ctx is None:
            self.capture_open_trade_context(
                position_id=pos.id,
                side=pos.side,
                entry_price=pos.open_price,
                stop_loss=pos.stop_loss,
                take_profit=pos.take_profit,
                entry_source="external",
                opened_at=pos.opened_at.isoformat(),
            )
            ctx = self._trade_context_by_pos_id[pos.id]

        pnl_f = float(pnl_dec)
        prev_mfe = self._opt_float(ctx.get("maxFavorableUsd"))
        if prev_mfe is None or pnl_f > prev_mfe:
            ctx["maxFavorableUsd"] = round(pnl_f, 2)
        if pos.stop_loss:
            ctx["stopLoss"] = pos.stop_loss
            if not ctx.get("initialStopLoss"):
                ctx["initialStopLoss"] = pos.stop_loss
        if pos.take_profit is not None:
            ctx["takeProfit"] = pos.take_profit

    async def sync_trade_journal(self) -> int:
        """Diagnose and persist newly closed deals from active history into trade_journal."""
        async with self._journal_sync_lock:
            adapter = self._rt.active_adapter()
            history = await _safe_history(adapter, limit=50)
            rate = self._rt.account_rate_for_mode(adapter.mode)
            if not history.items or rate is None:
                return 0

            open_deals_by_pos: dict[str, Any] = {}
            for item in history.items:
                if (
                    item.kind == "open"
                    and item.position_id
                    and item.position_id not in open_deals_by_pos
                ):
                    open_deals_by_pos[item.position_id] = item

            closed_deals = [
                h for h in reversed(history.items) if h.kind in ("close", "sl", "tp", "stop_out")
            ]
            inserted_count = 0
            live_open_ids: set[str] | None = None
            for deal in closed_deals:
                journal_id = f"{adapter.mode}:{deal.id}"
                if journal_id in self._synced_journal_ids:
                    continue

                pos_id = deal.position_id or ""
                meta = self._trade_context_by_pos_id.get(pos_id, {})
                open_deal = open_deals_by_pos.get(pos_id)
                hint = self._closed_hints_by_pos_id.get(pos_id, {})

                # Direction is the OPENING side: open deal, then the runtime registry, then the
                # adapter's paired direction. The broker close deal side is never trusted.
                side, _dir_src = resolve_direction(
                    open_side=open_deal.side if open_deal else None,
                    known_side=str(meta.get("side") or "")
                    or (
                        deal.direction
                        if deal.direction_source in ("open_deal", "registry", "position")
                        else ""
                    ),
                    close_side=(
                        opposite_side(deal.direction) if deal.direction else deal.side
                    ),
                )
                if side not in ("buy", "sell"):
                    continue

                pnl_usd = round(float(parse_decimal(deal.net_pnl) / rate), 2)
                outcome = (
                    "win" if pnl_usd > 0.05 else ("loss" if pnl_usd < -0.05 else "breakeven")
                )
                close_kind = str(deal.kind)
                if close_kind == "close" and hint.get("closeKind") in ("sl", "tp", "stop_out"):
                    close_kind = str(hint["closeKind"])
                reason = str(deal.reason or hint.get("reason") or "")
                # "UNKNOWN" from the history annotation must not hide the journal context.
                exit_reason = (
                    deal.exit_reason if deal.exit_reason != "UNKNOWN" else None
                ) or classify_exit_reason(
                    direction=side,
                    entry_price=meta.get("entryPrice")
                    or (open_deal.entry_price if open_deal else None),
                    exit_price=deal.exit_price,
                    net_pnl=deal.net_pnl,
                    stop_loss=meta.get("stopLoss"),
                    take_profit=meta.get("takeProfit"),
                    raw_kind=close_kind,
                    raw_reason=reason,
                    actor=str(hint.get("actor") or ""),
                )

                entry_price = (
                    meta.get("entryPrice")
                    or (open_deal.entry_price if open_deal else None)
                    or deal.entry_price
                )
                exit_price = deal.exit_price
                stop_loss = meta.get("stopLoss")
                initial_sl = meta.get("initialStopLoss") or stop_loss
                take_profit = meta.get("takeProfit")
                opened_at = meta.get("openedAt") or (
                    open_deal.timestamp.isoformat() if open_deal else None
                )
                closed_at = deal.timestamp.isoformat()

                duration_sec: float | None = None
                if opened_at:
                    try:
                        opened_dt = datetime.fromisoformat(str(opened_at).replace("Z", "+00:00"))
                        duration_sec = round(
                            max(0.0, (deal.timestamp - opened_dt).total_seconds()), 1
                        )
                    except ValueError:
                        duration_sec = None

                deal_instrument = deal.instrument or self._rt.market_data.instrument
                deal_profile = get_instrument_profile(deal_instrument)
                entry_f = self._opt_float(entry_price)
                sl_f = self._opt_float(initial_sl)
                sl_distance_usd = (
                    round(abs(entry_f - sl_f), max(3, deal_profile.point_digits))
                    if entry_f is not None and sl_f is not None
                    else None
                )

                spread_usd = self._opt_float(meta.get("spreadUsd"))
                if spread_usd is None and deal.spread_usd:
                    spread_usd = self._opt_float(deal.spread_usd)
                elif spread_usd is None and open_deal and open_deal.spread_usd:
                    spread_usd = self._opt_float(open_deal.spread_usd)

                atr14 = self._opt_float(meta.get("atr14"))
                rvol = self._opt_float(meta.get("rvol"))
                m5_trend = meta.get("m5Trend")
                plan_kind = meta.get("planKind")
                strategy_tag = meta.get("strategyTag")
                entry_source = meta.get("entrySource")
                if not entry_source:
                    if reason.startswith("Armed Plan"):
                        entry_source = "armed_plan"
                    else:
                        entry_source = (
                            "autopilot" if pos_id in self._trade_context_by_pos_id else "broker"
                        )

                track = self.position_tracks.get(pos_id) if pos_id else None
                mfe_val = self._opt_float(meta.get("maxFavorableUsd"))
                if track is not None:
                    track_mfe = float(track.max_profit_usd)
                    mfe_val = max(mfe_val, track_mfe) if mfe_val is not None else track_mfe

                had_nearby_liq = bool(meta.get("hadNearbyLiquidity", False))
                session_name = classify_session(opened_at or closed_at)

                mistake_tags, lesson = diagnose_trade(
                    side=side,
                    pnl_usd=pnl_usd,
                    close_kind=close_kind,
                    reason=reason,
                    plan_kind=plan_kind,
                    strategy_tag=strategy_tag,
                    m5_trend=m5_trend,
                    rvol=rvol,
                    spread_usd=spread_usd,
                    atr14=atr14,
                    sl_distance_usd=sl_distance_usd,
                    duration_sec=duration_sec,
                    max_favorable_usd=mfe_val,
                    had_nearby_liquidity=had_nearby_liq,
                    instrument=deal_instrument,
                )

                inserted = self._rt.store.record_trade_journal_entry(
                    {
                        "id": journal_id,
                        "mode": adapter.mode,
                        "sessionId": meta.get("sessionId"),
                        "engineType": meta.get("engineType"),
                        "modelName": meta.get("modelName"),
                        "providerLabel": meta.get("providerLabel"),
                        "cycleLogId": meta.get("cycleLogId"),
                        "positionId": pos_id or None,
                        "dealId": deal.id,
                        "instrument": deal.instrument,
                        "side": side,
                        "volume": deal.volume,
                        "entryPrice": entry_price,
                        "exitPrice": exit_price,
                        "stopLoss": stop_loss,
                        "takeProfit": take_profit,
                        "pnlUsd": pnl_usd,
                        "outcome": outcome,
                        "closeKind": close_kind,
                        "exitReason": exit_reason,
                        "entrySource": entry_source,
                        "strategyTag": strategy_tag,
                        "planKind": plan_kind,
                        "sessionName": session_name,
                        "m5Trend": m5_trend,
                        "rvol": rvol,
                        "spreadUsd": spread_usd,
                        "atr14": atr14,
                        "maxFavorableUsd": mfe_val,
                        "durationSec": duration_sec,
                        "mistakeTags": mistake_tags,
                        "lesson": lesson,
                        "openedAt": opened_at,
                        "closedAt": closed_at,
                    }
                )
                self._synced_journal_ids.add(journal_id)
                if inserted:
                    inserted_count += 1
                    if pos_id:
                        if live_open_ids is None:
                            try:
                                live = await adapter.list_positions(
                                    self._rt.market_data.latest_tick
                                )
                                live_open_ids = {str(p.id) for p in live}
                            except Exception:
                                live_open_ids = set()
                        self.desk.on_position_closed(
                            pos_id,
                            pnl_usd,
                            {
                                "positionId": pos_id,
                                "instrument": normalize_instrument(deal.instrument or ""),
                                "side": side,
                                "volume": deal.volume,
                                "entryPrice": entry_price,
                                "exitPrice": exit_price,
                                "stopLoss": initial_sl,
                                "takeProfit": take_profit,
                                "pnlUsd": pnl_usd,
                                "closeKind": close_kind,
                                "exitReason": exit_reason,
                                "strategyTag": strategy_tag,
                                "planKind": plan_kind,
                                "mistakeTags": mistake_tags,
                                "openedAt": opened_at,
                                "closedAt": closed_at,
                            },
                            still_open=pos_id in live_open_ids,
                        )

            if len(self._synced_journal_ids) > 500:
                self._synced_journal_ids = set(list(self._synced_journal_ids)[-300:])
            return inserted_count

    def record_position_close_event(
        self,
        *,
        mode: Any,
        position_id: str,
        side: str,
        exit_price: str,
        pnl_usd: str | float | None,
        reason: str = "",
        is_partial: bool = False,
        quote: TickSnapshot | None = None,
        instrument: str | None = None,
    ) -> TradingAutopilotLogItem | None:
        """Record a concise close-position chat bubble when closed outside an AI cycle."""
        if not is_partial and position_id and position_id in self._recorded_close_event_pos_ids:
            return None
        pnl_val = self._opt_float(pnl_usd)
        pnl_num = round(pnl_val, 2) if pnl_val is not None else None
        pnl_note = f" (PnL {pnl_num:+.2f} USD)" if pnl_num is not None else ""
        side_norm = (side or "").strip().lower()
        side_label = side_norm.upper() if side_norm in ("buy", "sell") else "POSITION"
        exit_str = (exit_price or "").strip() or "0.00"
        if not is_partial and position_id:
            self._recorded_close_event_pos_ids.add(position_id)
            if len(self._recorded_close_event_pos_ids) > 500:
                self._recorded_close_event_pos_ids = set(
                    list(self._recorded_close_event_pos_ids)[-300:]
                )
        # Prices and prefix belong to the closed position, not to the active instrument.
        inst = normalize_instrument(instrument or self._rt.market_data.instrument)
        q = quote or self._rt.market_data.latest_tick
        if q is None or normalize_instrument(q.instrument) != inst:
            q = self._rt.quote_for_instrument(inst)
        bid_str = fmt_price(q.bid, q.point_digits) if q is not None else None
        ask_str = fmt_price(q.ask, q.point_digits) if q is not None else None
        sid = self._active_session_id or self._rt.store.get_active_autopilot_session_id(str(mode))
        action_obj: dict[str, object] = {
            "action": "close_position",
            "positionId": position_id,
            "instrument": normalize_instrument(instrument or self._rt.market_data.instrument),
            "side": side_norm,
            "pnlUsd": pnl_num,
        }
        if reason:
            action_obj["reason"] = reason
        qp = get_instrument_profile(inst).quote_prefix
        return self._rt.store.record_autopilot_cycle(
            instrument=inst,
            mode=mode,
            provider_label="system",
            engine_type="system",
            session_id=sid,
            status="ok",
            price_bid=bid_str,
            price_ask=ask_str,
            analysis=f"Posisi {side_label} ditutup @ {qp}{exit_str}{pnl_note}.",
            actions=[action_obj],
            receipts=[f"CLOSED {side_label} @ {qp}{exit_str}{pnl_note}"],
            increment_cycle=False,
            update_cycle_meta=False,
        )

    def set_decision_fn(self, fn: AutopilotDecisionFn | None) -> None:
        self._decision_fn = fn

    def record_position_sltp_change(
        self,
        position_id: str,
        *,
        stop_loss: str | None,
        take_profit: str | None,
        reason: str,
    ) -> None:
        self.position_tracks.setdefault(position_id, PositionTrack()).remember_change(
            stop_loss=stop_loss, take_profit=take_profit, reason=reason
        )
        if position_id in self._trade_context_by_pos_id:
            ctx = self._trade_context_by_pos_id[position_id]
            if stop_loss:
                ctx["stopLoss"] = stop_loss
                if not ctx.get("initialStopLoss"):
                    ctx["initialStopLoss"] = stop_loss
            if take_profit == "REMOVED":
                ctx["takeProfit"] = None
            elif take_profit is not None:
                ctx["takeProfit"] = take_profit

    def reset_for_instrument_switch(self) -> None:
        """Clear instrument-specific in-memory state when switching the active instrument."""
        self._armed_plans = []
        self._locked_plans = []
        self._last_cycle_price = None
        self._last_market_meta = {}
        self.position_tracks.clear()
        self.desk.set_plan_zone(None)

    def reset_for_account_switch(self) -> None:
        """Drop every in-memory trace of the previous trading account (positions untouched)."""
        self.reset_for_instrument_switch()
        self._active_session_id = None
        self._trade_context_by_pos_id.clear()
        self._pending_cid_context.clear()
        self._pending_order_context.clear()
        self._closed_hints_by_pos_id.clear()
        self._synced_journal_ids.clear()
        self._recorded_close_event_pos_ids.clear()
        self._last_fast_guard_at.clear()
        self._pending_stop_sl_armed.clear()
        self._last_action_feedback = []
        self._pending_urgent_reason = None
        self._last_urgent_wake_at = None
        self._daily_loss_usd = ZERO
        self._daily_loss_checked_at = None
        self._daily_loss_limit_reached = False
        self._consecutive_errors = 0
        self._ai_timeout_streak = 0
        self._last_decision_meta = None
        self._last_ai_attempt = self._rt.store.latest_autopilot_ai_attempt()
        self._pending_partials.clear()
        self.desk.reset_runtime_caches()

    async def pause_for_account_switch(self, timeout: float = 30.0) -> None:
        """Stop the background loop after any in-flight cycle finishes (bounded wait)."""
        acquired = False
        try:
            await asyncio.wait_for(self._cycle_lock.acquire(), timeout=timeout)
            acquired = True
        except TimeoutError:
            logger.warning("Autopilot cycle still running after %.0fs; cancelling it", timeout)
        try:
            await self.stop_background_loop()
        finally:
            if acquired:
                self._cycle_lock.release()

    def reset_analysis(self) -> TradingAutopilotState:
        """Clear previous-session analysis memory, chart plans, and armed setups."""
        self._armed_plans = []
        self._locked_plans = []
        self._last_action_feedback = []
        self._last_cycle_price = None
        self._pending_urgent_reason = None
        mode = self._rt.active_adapter().mode
        self._rt.store.reset_analysis_session(mode)
        return self.get_state(log_limit=50)

    async def halt_reset(self) -> TradingAutopilotState:
        """Owner Halt Reset after a loss halt.

        Lifts the desk's loss lock (day halt, cooldowns, re-evaluation), clears the loss
        counters and the daily-loss wind-down, and restarts the daily-loss window at this
        instant so the realized loss already booked today no longer re-triggers the halt.
        Open positions still count through their floating PnL. The privileged HALT kill
        switch is not touched here.
        """
        now = utc_now()
        store = self._rt.store
        store.set_loss_reset_at(now)
        self._daily_loss_usd = ZERO
        self._daily_loss_checked_at = None
        self._daily_loss_limit_reached = False
        self.desk.user_override("halt_reset")
        if store.get_wind_down_reason() == "daily_loss_limit":
            store.set_autopilot_enabled(True, reason="halt_reset", wind_down_reason=None)
        if store.get_autopilot_config().schedule_enabled:
            _, override_outside = store.get_autopilot_schedule_runtime()
            store.set_autopilot_schedule_runtime(
                suppressed_window_key=None, override_outside=override_outside
            )
        store.append_audit(
            "trading.autopilot.halt_reset",
            {"at": now.isoformat(), "killSwitchActive": self._rt.kill_switch.is_halted()},
        )
        self._wake_event.set()
        await self._broadcast_state()
        return self.get_state(log_limit=50)

    def start_background_loop(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._wake_event.clear()
        self._task = asyncio.create_task(self._loop(), name="trading-ai-autopilot-loop")

    async def stop_background_loop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    def _effective_interval(self, cfg: TradingAutopilotConfig, active_guard: bool) -> int:
        if active_guard:
            return min(cfg.interval_seconds, cfg.active_position_interval_seconds)
        return cfg.interval_seconds

    @staticmethod
    def _format_interval_id(sec: int) -> str:
        if sec >= 60 and sec % 60 == 0:
            return f"{sec // 60}m"
        return f"{sec}d"

    @staticmethod
    def _is_cycle_due(
        cfg: TradingAutopilotConfig,
        *,
        active_guard: bool,
        last_cycle_at: datetime | None,
        now: datetime,
    ) -> bool:
        if last_cycle_at is None:
            return True
        if active_guard:
            eff = min(cfg.interval_seconds, cfg.active_position_interval_seconds)
            return (now - last_cycle_at).total_seconds() >= eff
        if cfg.align_to_candle_close and cfg.interval_seconds >= 60:
            step = cfg.interval_seconds
            now_epoch = now.timestamp()
            last_epoch = last_cycle_at.timestamp()
            boundary_close = (int(now_epoch) // step) * step + 2
            if now_epoch >= boundary_close and last_epoch < boundary_close:
                return True
            return (now_epoch - last_epoch) >= step
        return (now - last_cycle_at).total_seconds() >= cfg.interval_seconds

    def _default_idle_activity(
        self,
        cfg: TradingAutopilotConfig,
        *,
        active_guard: bool,
        wind_down_reason: str | None,
        schedule_paused: bool = False,
    ) -> str | None:
        if not cfg.enabled:
            if cfg.schedule_enabled:
                tz_lbl = format_timezone_short(cfg.schedule_timezone)
                if schedule_paused:
                    return (
                        f"Dijeda untuk sesi ini. Jadwal aktif berikutnya "
                        f"{cfg.schedule_start_time}-{cfg.schedule_end_time} {tz_lbl}"
                    )
                return (
                    f"Terjadwal otomatis {cfg.schedule_start_time}-{cfg.schedule_end_time} "
                    f"{tz_lbl}, menunggu jam mulai"
                )
            return None
        if wind_down_reason == "user_off":
            return f"Menyelesaikan {self._active_open_positions} posisi tersisa sebelum berhenti"
        if wind_down_reason == "schedule_off":
            return (
                f"Di luar jam aktif jadwal, mengawal {self._active_open_positions} posisi "
                "tersisa sebelum berhenti"
            )
        if wind_down_reason == "daily_loss_limit":
            return (
                f"Batas rugi harian tercapai, mengawal {self._active_open_positions} posisi "
                "tersisa sampai selesai"
            )
        eff_lbl = self._format_interval_id(self._effective_interval(cfg, active_guard))
        if active_guard:
            guard_tag = " + Fast Guard <5ms" if cfg.fast_profit_guard else " + trigger cepat"
            return (
                f"Mengawal {self._active_open_positions} posisi terbuka "
                f"(siklus tiap {eff_lbl}{guard_tag})"
            )
        if cfg.align_to_candle_close and cfg.interval_seconds >= 60:
            return f"Menunggu close candle ({eff_lbl}) untuk analisa M1/M5/M15"
        return f"Memantau peluang M1/M5/M15 (siklus tiap {eff_lbl})"

    def _ai_health(self, now: datetime) -> TradingAutopilotAIHealth | None:
        attempt = self._last_ai_attempt
        if attempt is None:
            return None
        cooldown = attempt.retry_at is not None and now < attempt.retry_at
        return TradingAutopilotAIHealth(
            status="cooldown" if cooldown else ("ok" if attempt.status == "ok" else "error"),
            engineType=attempt.engine_type,
            modelName=attempt.model_name,
            errorCategory=attempt.error_category,
            quotaResetAt=attempt.quota_reset_at,
            retryAt=attempt.retry_at,
            checkedAt=attempt.created_at,
            fallbackUsed=self._last_ai_fallback,
        )

    def get_state(
        self, *, log_limit: int = 50, now: datetime | None = None
    ) -> TradingAutopilotState:
        ts = now or utc_now()
        cfg = self._rt.store.get_autopilot_config()
        wind_down = self._rt.store.get_wind_down_reason()
        active_guard = cfg.enabled and self._active_guard_mode
        eff_interval = self._effective_interval(cfg, active_guard)
        snap = None
        schedule_paused = False
        if cfg.schedule_enabled:
            snap = evaluate_schedule_window(
                start_time=cfg.schedule_start_time,
                end_time=cfg.schedule_end_time,
                days=cfg.schedule_days,
                timezone_name=cfg.schedule_timezone,
                now=ts,
            )
            suppressed_key, _ = self._rt.store.get_autopilot_schedule_runtime()
            schedule_paused = bool(
                snap.in_window and not cfg.enabled and suppressed_key == snap.window_key
            )
        activity = self._current_activity or self._default_idle_activity(
            cfg,
            active_guard=active_guard,
            wind_down_reason=wind_down,
            schedule_paused=schedule_paused,
        )
        state = self._rt.store.get_autopilot_state(
            running=self._running_cycle,
            halt_active_override=self._rt.kill_switch.is_halted(),
            active_guard_mode=active_guard,
            effective_interval_seconds=eff_interval,
            current_activity=activity,
            log_limit=log_limit,
            daily_loss_usd=f"{self._daily_loss_usd:.2f}",
            daily_loss_limit_reached=self._daily_loss_limit_reached,
        )
        state.ai_health = self._ai_health(ts)
        state.daily_loss_checked_at = self._daily_loss_checked_at
        if snap is not None:
            state.schedule_active_now = snap.in_window
            state.schedule_paused_until_next_window = schedule_paused
            state.next_scheduled_start_at = snap.next_start_at
            state.next_scheduled_stop_at = snap.next_stop_at
        if cfg.enabled and state.ai_health and state.ai_health.status == "cooldown":
            retry_at = state.ai_health.retry_at
            if retry_at is not None and (
                state.next_cycle_at is None or state.next_cycle_at < retry_at
            ):
                state.next_cycle_at = retry_at
        try:
            pill = self.desk.status_pill()
            state.status_pill = TradingAutopilotStatusPill(
                label=str(pill["label"]),
                labelId=str(pill["label_id"]),
                untilWib=pill["until_wib"],
            )
            state.desk = self.desk.telemetry()
        except Exception as exc:
            logger.debug("Desk telemetry unavailable: %s", exc)
        return state

    async def _broadcast_state(self) -> None:
        await self._rt.broadcast_ws_event(
            {
                "type": "autopilot_state",
                "autopilot": self.get_state(log_limit=50).model_dump(
                    mode="json", by_alias=True
                ),
            }
        )

    # -- Lifecycle & Config --------------------------------------------------

    def _emit_schedule_notification(
        self,
        *,
        change_kind: str,
        cfg: Any,
        dedupe_key: str,
        open_positions: int = 0,
        reason: str | None = None,
    ) -> None:
        """Emit a WhatsApp alert via Gateway bridge for scheduled Autopilot transitions only."""
        tz_short = format_timezone_short(cfg.schedule_timezone)
        schedule_window = f"{cfg.schedule_start_time}-{cfg.schedule_end_time} {tz_short}"
        payload: dict[str, Any] = {
            "event": "autopilot_schedule",
            "mode": self._rt.active_adapter().mode,
            "instrument": self._rt.market_data.instrument,
            "source": "autopilot",
            "changeKind": change_kind,
            "scheduleWindow": schedule_window,
        }
        if open_positions > 0:
            payload["openPositions"] = open_positions
        if reason:
            payload["reason"] = reason
        self._rt.notifier.emit(payload, dedupe_key=dedupe_key)

    async def evaluate_schedule(self, *, now: datetime | None = None) -> bool:
        """Auto-start or auto-stop Always-On Autopilot when scheduled hours transition."""
        cfg = self._rt.store.get_autopilot_config()
        if not cfg.schedule_enabled or self._rt.kill_switch.is_halted():
            return False

        ts = now or utc_now()
        snap = evaluate_schedule_window(
            start_time=cfg.schedule_start_time,
            end_time=cfg.schedule_end_time,
            days=cfg.schedule_days,
            timezone_name=cfg.schedule_timezone,
            now=ts,
        )
        suppressed_key, override_outside = self._rt.store.get_autopilot_schedule_runtime()
        wind_down = self._rt.store.get_wind_down_reason()

        if snap.in_window:
            if override_outside or (
                suppressed_key is not None and suppressed_key != snap.window_key
            ):
                next_sup = suppressed_key if suppressed_key == snap.window_key else None
                self._rt.store.set_autopilot_schedule_runtime(
                    suppressed_window_key=next_sup,
                    override_outside=False,
                )
                suppressed_key = next_sup
                override_outside = False

            if cfg.enabled and wind_down == "schedule_off":
                self._rt.store.set_autopilot_enabled(
                    True, reason="schedule_resumed", wind_down_reason=None
                )
                self._current_activity = None
                self._emit_schedule_notification(
                    change_kind="resumed",
                    cfg=cfg,
                    dedupe_key=(
                        f"autopilot_schedule:resumed:{snap.window_key or ts.isoformat()}"
                        f":{self._active_session_id or ''}"
                    ),
                )
                self._wake_event.set()
                await self._broadcast_state()
                return True

            if not cfg.enabled and suppressed_key != snap.window_key:
                now_mono = time.monotonic()
                if (
                    self._last_schedule_start_fail_at > 0.0
                    and (now_mono - self._last_schedule_start_fail_at) < 60.0
                ):
                    return False
                try:
                    await self.start(reason="schedule_start", now=ts)
                    self._last_schedule_start_fail_at = 0.0
                    return True
                except ValueError as exc:
                    self._last_schedule_start_fail_at = now_mono
                    if self._daily_loss_limit_reached and snap.window_key is not None:
                        self._rt.store.set_autopilot_schedule_runtime(
                            suppressed_window_key=snap.window_key,
                            override_outside=False,
                        )
                    logger.info("Scheduled Autopilot auto-start deferred: %s", exc)
                    return False
            return False

        if suppressed_key is not None:
            self._rt.store.set_autopilot_schedule_runtime(
                suppressed_window_key=None,
                override_outside=override_outside,
            )
        if cfg.enabled and not override_outside and wind_down is None:
            await self.stop(reason="schedule_off", wind_down_reason="schedule_off", now=ts)
            return True
        return False

    async def update_config(self, req: TradingAutopilotUpdateRequest) -> TradingAutopilotState:
        if req.enabled is True:
            return await self.start(req)
        if req.enabled is False:
            return await self.stop(reason="user_off", patch=req)

        if req.auto_execute_plans is False:
            self._armed_plans = []
        self._rt.store.update_autopilot_config(req)
        schedule_touched = any(
            v is not None
            for v in (
                req.schedule_enabled,
                req.schedule_start_time,
                req.schedule_end_time,
                req.schedule_days,
                req.schedule_timezone,
            )
        )
        if schedule_touched:
            self._rt.store.set_autopilot_schedule_runtime(
                suppressed_window_key=None,
                override_outside=False,
            )
            self._last_schedule_start_fail_at = 0.0
            await self.evaluate_schedule()
            self._wake_event.set()
        await self._broadcast_state()
        return self.get_state()

    async def start(
        self,
        req: TradingAutopilotUpdateRequest | None = None,
        *,
        reason: str = "manual_start",
        now: datetime | None = None,
    ) -> TradingAutopilotState:
        if self._rt.kill_switch.is_halted():
            if not (req and req.clear_halt):
                raise ValueError(
                    "Cannot start AI Autopilot while HALT kill switch is active "
                    "(pass clearHalt=true)"
                )
            self._rt.kill_switch.clear(by="autopilot_start")

        # Refuse starting fresh if today's daily USD loss cap is already reached.
        adapter = self._rt.active_adapter()
        quote = self._rt.market_data.latest_tick
        account = await adapter.get_account(quote)
        limits = self._rt.store.get_risk_limits()
        max_loss = parse_decimal(limits.max_daily_loss_usd)
        if account.open_positions_count == 0:
            if account_units_per_usd(account) is None:
                raise ValueError("Kurs USD untuk mata uang akun belum tersedia.")
            if max_loss > ZERO and account.realized_pnl_today is None:
                raise ValueError("Riwayat laba rugi akun hari ini belum tersedia.")
        day_loss = compute_daily_loss_usd(account)
        self._daily_loss_usd = day_loss
        self._daily_loss_checked_at = utc_now()
        self._daily_loss_limit_reached = max_loss > ZERO and day_loss >= max_loss
        if self._daily_loss_limit_reached:
            raise ValueError(
                f"Batas rugi harian (${max_loss:.2f}) sudah tercapai hari ini "
                f"(rugi ${day_loss:.2f}). Naikkan batas di Risk Limits atau tunggu hari berganti."
            )

        self._consecutive_errors = 0
        self._ai_timeout_streak = 0
        if req is not None:
            patch = req.model_copy(update={"enabled": True})
            self._rt.store.update_autopilot_config(patch, audit_event="trading.autopilot.started")
        self._rt.store.set_autopilot_enabled(True, reason=reason, wind_down_reason=None)
        cfg_after = self._rt.store.get_autopilot_config()
        ts = now or utc_now()
        if cfg_after.schedule_enabled:
            snap = evaluate_schedule_window(
                start_time=cfg_after.schedule_start_time,
                end_time=cfg_after.schedule_end_time,
                days=cfg_after.schedule_days,
                timezone_name=cfg_after.schedule_timezone,
                now=ts,
            )
            self._rt.store.set_autopilot_schedule_runtime(
                suppressed_window_key=None,
                override_outside=(reason != "schedule_start" and not snap.in_window),
            )
        else:
            self._rt.store.set_autopilot_schedule_runtime(
                suppressed_window_key=None,
                override_outside=False,
            )
        self._last_schedule_start_fail_at = 0.0
        existing_sid = self._rt.store.get_active_autopilot_session_id(adapter.mode)
        self._active_session_id = existing_sid or self._rt.store.start_autopilot_session(
            adapter.mode
        )
        self.desk.sync_enabled(True, ts)
        if reason == "schedule_start":
            start_key = self._active_session_id or ts.isoformat()
            self._emit_schedule_notification(
                change_kind="started",
                cfg=cfg_after,
                dedupe_key=f"autopilot_schedule:started:{start_key}",
            )
        self._wake_event.set()
        await self._broadcast_state()
        return self.get_state()

    async def _cancel_resting_pending_orders(self) -> int:
        """Best-effort cancel resting limit/stop entry orders when Autopilot stops or winds down."""
        cancelled = 0
        try:
            orders = await self._rt.active_adapter().list_orders()
        except Exception as exc:
            logger.debug("Could not list orders during stop/wind-down: %s", exc)
            return 0
        for order in orders:
            if order.order_type in ("limit", "stop") and order.state in ("placed", "pending_new"):
                try:
                    dec, ack = await self._rt.cancel_order_guarded(
                        order.id, source="autopilot", reason="autopilot_stopped"
                    )
                    if dec.allowed and ack is not None:
                        cancelled += 1
                except Exception as exc:
                    logger.debug(
                        "Best-effort cancel pending order %s failed: %s", order.id, exc
                    )
        return cancelled

    async def stop(
        self,
        *,
        reason: str = "user_off",
        patch: TradingAutopilotUpdateRequest | None = None,
        wind_down_reason: str | None = None,
        now: datetime | None = None,
    ) -> TradingAutopilotState:
        """Stop Autopilot, or enter winding_down if positions are still open."""
        if patch is not None:
            self._rt.store.update_autopilot_config(patch.model_copy(update={"enabled": None}))

        eff_wd = wind_down_reason or ("schedule_off" if reason == "schedule_off" else "user_off")
        cfg_after = self._rt.store.get_autopilot_config()
        ts = now or utc_now()
        if reason != "schedule_off":
            if cfg_after.schedule_enabled:
                snap = evaluate_schedule_window(
                    start_time=cfg_after.schedule_start_time,
                    end_time=cfg_after.schedule_end_time,
                    days=cfg_after.schedule_days,
                    timezone_name=cfg_after.schedule_timezone,
                    now=ts,
                )
                self._rt.store.set_autopilot_schedule_runtime(
                    suppressed_window_key=snap.window_key if snap.in_window else None,
                    override_outside=False,
                )
            else:
                self._rt.store.set_autopilot_schedule_runtime(
                    suppressed_window_key=None,
                    override_outside=False,
                )

        self._armed_plans = []
        await self._cancel_resting_pending_orders()
        adapter = self._rt.active_adapter()
        positions = await adapter.list_positions(self._rt.market_data.latest_tick)
        self._active_open_positions = len(positions)
        self._active_guard_mode = len(positions) > 0

        if positions:
            self._rt.store.set_autopilot_enabled(True, reason=reason, wind_down_reason=eff_wd)
            self._pending_urgent_reason = (
                f"Jadwal aktif berakhir. Autopilot mengawal {len(positions)} posisi tersisa "
                "sampai selesai"
                if eff_wd == "schedule_off"
                else f"Autopilot dimatikan. Autopilot mengawal {len(positions)} posisi tersisa "
                "sampai selesai"
            )
            if reason == "schedule_off":
                self._emit_schedule_notification(
                    change_kind="winding_down",
                    cfg=cfg_after,
                    open_positions=len(positions),
                    dedupe_key=(
                        f"autopilot_schedule:winding_down:{self._active_session_id or ''}"
                        f":{ts.strftime('%Y-%m-%dT%H:%M')}"
                    ),
                )
            self._wake_event.set()
        else:
            ended_sid = self._active_session_id
            self._active_guard_mode = False
            self._current_activity = None
            self._pending_urgent_reason = None
            self._rt.store.set_autopilot_enabled(False, reason=reason, wind_down_reason=None)
            self.desk.sync_enabled(False, ts)
            if ended_sid:
                self._rt.store.end_autopilot_session(ended_sid, end_reason=reason)
            self._active_session_id = None
            self.reset_analysis()
            if reason == "schedule_off":
                self._emit_schedule_notification(
                    change_kind="stopped",
                    cfg=cfg_after,
                    dedupe_key=(
                        f"autopilot_schedule:stopped:{ended_sid or ts.strftime('%Y-%m-%dT%H:%M')}"
                    ),
                )

        await self._broadcast_state()
        return self.get_state()

    async def notify_sltp_changed(
        self,
        *,
        position_id: str,
        stop_loss: str | None,
        take_profit: str | None,
        source: str = "manual",
    ) -> None:
        try:
            adapter = self._rt.active_adapter()
            quote = self._rt.market_data.latest_tick
            positions = await adapter.list_positions(quote)
            orders = await adapter.list_orders()
            acct = await adapter.get_account(quote)
            self._active_open_positions = len(positions)
            self._active_guard_mode = len(positions) > 0
            if source == "manual":
                self.record_position_sltp_change(
                    position_id,
                    stop_loss=stop_loss,
                    take_profit=take_profit,
                    reason="manual_chart_edit",
                )
                pos_inst = next(
                    (p.instrument for p in positions if p.id == position_id),
                    self._rt.market_data.instrument,
                )
                qp = get_instrument_profile(pos_inst).quote_prefix
                self._current_activity = (
                    f"SL/TP posisi {position_id} diperbarui di chart "
                    f"(SL: {qp if stop_loss else ''}{stop_loss or '-'}, "
                    f"TP: {qp if take_profit else ''}{take_profit or '-'})"
                )
            await self._rt.broadcast_ws_event(
                {
                    "type": "status",
                    "status": self._rt.get_status().model_dump(mode="json", by_alias=True),
                    "account": acct.model_dump(mode="json", by_alias=True),
                    "positions": [p.model_dump(mode="json", by_alias=True) for p in positions],
                    "orders": [o.model_dump(mode="json", by_alias=True) for o in orders],
                }
            )
            if source == "manual":
                await self._broadcast_state()
        except Exception as exc:
            logger.debug("notify_sltp_changed broadcast skipped: %s", exc)

    # -- Daily loss & wind-down evaluation -----------------------------------

    async def _evaluate_lifecycle_transitions(
        self, quote: TickSnapshot | None, positions: list[Any]
    ) -> bool:
        """Return True if Autopilot remains enabled after checking wind-down & daily loss cap."""
        cfg = self._rt.store.get_autopilot_config()
        if not cfg.enabled:
            return False

        wind_down = self._rt.store.get_wind_down_reason()
        if wind_down is not None and not positions:
            ended_sid = self._active_session_id
            self._armed_plans = []
            await self._cancel_resting_pending_orders()
            await self.sync_trade_journal()
            self._active_guard_mode = False
            self._active_open_positions = 0
            self._current_activity = None
            self._pending_urgent_reason = None
            self._rt.store.set_autopilot_enabled(
                False, reason=f"wind_down_complete:{wind_down}", wind_down_reason=None
            )
            if ended_sid:
                self._rt.store.end_autopilot_session(
                    ended_sid,
                    end_reason=f"wind_down_complete:{wind_down}",
                )
            self._active_session_id = None
            self.reset_analysis()
            if wind_down == "schedule_off":
                stop_key = ended_sid or utc_now().strftime("%Y-%m-%dT%H:%M")
                self._emit_schedule_notification(
                    change_kind="stopped",
                    cfg=cfg,
                    reason="Semua posisi terbuka selesai dikawal; sesi terjadwal resmi ditutup.",
                    dedupe_key=f"autopilot_schedule:stopped:{stop_key}",
                )
            await self._broadcast_state()
            return False

        adapter = self._rt.active_adapter()
        acct = await adapter.get_account(quote)
        limits = self._rt.store.get_risk_limits()
        max_loss = parse_decimal(limits.max_daily_loss_usd)
        day_loss = compute_daily_loss_usd(acct)
        self._daily_loss_usd = day_loss
        self._daily_loss_checked_at = utc_now()
        self._daily_loss_limit_reached = max_loss > ZERO and day_loss >= max_loss

        if self._daily_loss_limit_reached and wind_down != "daily_loss_limit":
            self.desk.daily_loss_hit()
            self._armed_plans = []
            await self._cancel_resting_pending_orders()
            if cfg.schedule_enabled:
                snap = evaluate_schedule_window(
                    start_time=cfg.schedule_start_time,
                    end_time=cfg.schedule_end_time,
                    days=cfg.schedule_days,
                    timezone_name=cfg.schedule_timezone,
                    now=utc_now(),
                )
                if snap.in_window and snap.window_key is not None:
                    self._rt.store.set_autopilot_schedule_runtime(
                        suppressed_window_key=snap.window_key,
                        override_outside=False,
                    )
            if positions:
                self._rt.store.set_autopilot_enabled(
                    True, reason="daily_loss_limit_reached", wind_down_reason="daily_loss_limit"
                )
                self._pending_urgent_reason = (
                    f"Batas rugi harian ${max_loss:.2f} tercapai (rugi ${day_loss:.2f}). "
                    "Analisa ulang posisi: tahan jika peluang balik arah besar, tutup jika tidak"
                )
                self._wake_event.set()
                await self._broadcast_state()
            else:
                self._active_guard_mode = False
                self._current_activity = None
                self._rt.store.set_autopilot_enabled(
                    False, reason="daily_loss_limit_reached", wind_down_reason=None
                )
                if self._active_session_id:
                    self._rt.store.end_autopilot_session(
                        self._active_session_id,
                        end_reason="daily_loss_limit_reached",
                    )
                self._active_session_id = None
                await self._broadcast_state()
                return False

        return True

    # -- Background Always-On Loop -------------------------------------------

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.evaluate_schedule()
                cfg = self._rt.store.get_autopilot_config()
                if cfg.enabled and not self._rt.kill_switch.is_halted():
                    adapter = self._rt.active_adapter()
                    quote = self._rt.market_data.latest_tick
                    positions = await adapter.list_positions(quote)
                    prev_guard = self._active_guard_mode
                    prev_count = self._active_open_positions
                    self._active_open_positions = len(positions)
                    self._active_guard_mode = len(positions) > 0

                    if not await self._evaluate_lifecycle_transitions(quote, positions):
                        continue

                    if (
                        self._active_open_positions > prev_count
                        and self._pending_urgent_reason is None
                        and any(not p.stop_loss for p in positions)
                    ):
                        self._pending_urgent_reason = (
                            f"Posisi baru tanpa SL ({self._active_open_positions} posisi aktif)"
                        )

                    # feed_stale desk event once per stall (> 60 s since the last quote).
                    self.desk.check_feed_stale(quote, open_positions=len(positions))
                    # Alert when price feed stalls while positions are open.
                    limits = self._rt.store.get_risk_limits()
                    if (
                        positions
                        and quote is not None
                        and quote.is_stale(limits.max_quote_age_ms * FEED_STALE_WARN_MULTIPLIER)
                    ):
                        display_name = get_instrument_profile(
                            self._rt.market_data.instrument
                        ).display_name
                        self._current_activity = (
                            f"⚠️ Feed harga {display_name} terhenti "
                            f"({quote.age_ms() // 1000}d lalu) "
                            f"saat {len(positions)} posisi terbuka!"
                        )
                        await self._broadcast_state()
                    elif (
                        prev_guard != self._active_guard_mode
                        or self._active_open_positions != prev_count
                    ):
                        await self._broadcast_state()

                    state = self.get_state(log_limit=1)
                    now = utc_now()
                    urgent_reason = self._pending_urgent_reason
                    if self._wake_event.is_set():
                        self._wake_event.clear()
                    # The desk state machine decides whether (and with which router role) the
                    # LLM is called; the cadence below only throttles routine scans.
                    self.desk.sync_enabled(True, now)
                    snap = self.desk.pump(now)
                    llm_ok, role = self.desk.llm_gate(now)
                    health = self._ai_health(now)
                    if health is not None and health.status == "cooldown":
                        pass
                    elif not llm_ok or role is None:
                        self._note_llm_wait(snap.state.value)
                    elif role == LlmRole.DEEP_AUDIT_AND_REEVAL:
                        self._last_llm_wait = None
                        await self.desk.run_deep_task(self._invoke_ai_detailed, now)
                        await self._broadcast_state()
                    else:
                        self._last_llm_wait = None
                        due = (
                            urgent_reason is not None
                            or role == LlmRole.SESSION_GAMEPLAN_AND_FLIP
                            or snap.heartbeat_pending
                            or self._is_cycle_due(
                                cfg,
                                active_guard=self._active_guard_mode,
                                last_cycle_at=state.last_cycle_at,
                                now=now,
                            )
                        )
                        if due:
                            self._pending_urgent_reason = None
                            await self.run_cycle_once(
                                force=False, trigger_reason=urgent_reason, task_role=role.value
                            )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("AI Autopilot loop error: %s", exc)

            if self._stop_event.is_set():
                break
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=1.0)
            except TimeoutError:
                continue

    def _note_llm_wait(self, state_name: str) -> None:
        reason = self.desk.entry_block_reason() or f"AI menunggu di {state_name}"
        if reason != self._last_llm_wait:
            self._last_llm_wait = reason
            self.desk.record_decision("WAIT", reason)

    # -- Tick Profit Guard (Python Ratchet) & Urgent AI Wakeup ----------------

    async def _apply_fast_profit_guard(
        self, tick: TickSnapshot, positions: list[Any], *, mode: str
    ) -> list[str]:
        """Python Ratchet on every tick (breathing -> tick ratchet -> Big Runner), no LLM.

        Replaces the Fibonacci stage guard; ``compute_fibonacci_sl_stage`` stays only as the
        legacy reference function. MANUAL/EXTERNAL positions are skipped unless allowed.
        """
        return await self.desk.apply_ratchet(tick, positions, mode=mode)

    async def _reap_stale_pending_orders(
        self, tick: TickSnapshot, cfg: TradingAutopilotConfig
    ) -> list[str]:
        """Auto-cancel pending limit/stop orders on TTL, >=50% run, SL breach, or blackout."""
        del cfg
        adapter = self._rt.active_adapter()
        now_mono = time.monotonic()
        if (
            adapter.mode == "real"
            and self._last_pending_reap_at > 0.0
            and (now_mono - self._last_pending_reap_at) < 2.0
        ):
            return []
        if adapter.mode == "real":
            self._last_pending_reap_at = now_mono

        orders = await adapter.list_orders()
        pending = [
            o
            for o in orders
            if o.order_type in ("limit", "stop") and o.state in ("placed", "pending_new")
        ]
        if not pending:
            return []

        now = utc_now()
        age_ref = max(now, tick.source_timestamp)
        blackout_reason = await self._pending_blackout_reason(now)

        reaped: list[str] = []
        for o in pending:
            cancel_reason = self._pending_cancel_reason(o, tick, age_ref, blackout_reason)
            if cancel_reason is None:
                continue

            try:
                dec, ack = await self._rt.cancel_order_guarded(
                    o.id, source="autopilot", reason=cancel_reason,
                )
                if dec.allowed and ack is not None:
                    self.record_pending_reap_feedback(
                        order_id=o.id,
                        side=o.side or "",
                        price=o.price,
                        reason=cancel_reason,
                    )
                    self.forget_pending_order(o.id)
                    reaped.append(f"reap:{o.id}:{cancel_reason}")
            except Exception as exc:
                logger.debug("Auto-cancel pending order %s failed: %s", o.id, exc)

        if reaped:
            await self._broadcast_state()
        return reaped

    async def _pending_blackout_reason(self, now: datetime) -> str | None:
        blackout_fn = getattr(self._rt, "active_blackout", None)
        if callable(blackout_fn):
            blackout = await blackout_fn(now)
        else:
            blackout = await self._rt.economic_calendar.active_blackout(now)
        if blackout is None:
            return None
        return f"news_blackout:{getattr(blackout, 'name', 'event')}"

    def _pending_cancel_reason(
        self,
        o: TradingOrder,
        tick: TickSnapshot,
        age_ref: datetime,
        blackout_reason: str | None,
    ) -> str | None:
        cancel_reason = blackout_reason

        if cancel_reason is None:
            created_at = (
                o.created_at.replace(tzinfo=UTC)
                if o.created_at.tzinfo is None
                else o.created_at
            )
            if (age_ref - created_at).total_seconds() >= PENDING_ORDER_TTL_SECONDS:
                cancel_reason = "ttl_expired"

        if cancel_reason is None and o.side in ("buy", "sell") and o.stop_loss:
            try:
                sl_px = parse_decimal(o.stop_loss)
                if o.order_type == "limit":
                    if (o.side == "buy" and tick.bid <= sl_px) or (
                        o.side == "sell" and tick.ask >= sl_px
                    ):
                        cancel_reason = "sl_breached"
                else:
                    is_safe = (
                        (tick.bid > sl_px) if o.side == "buy" else (tick.ask < sl_px)
                    )
                    if is_safe:
                        self._pending_stop_sl_armed.add(o.id)
                    elif o.id in self._pending_stop_sl_armed:
                        cancel_reason = "sl_breached"
            except ValueError:
                pass

        if (
            cancel_reason is None
            and o.side in ("buy", "sell")
            and o.price
            and o.take_profit
        ):
            try:
                entry_px = parse_decimal(o.price)
                tp_px = parse_decimal(o.take_profit)
                if o.side == "buy":
                    target_dist = tp_px - entry_px
                    cur_px = tick.bid
                    naive_thresh = entry_px + (target_dist * PENDING_ORDER_TARGET_RUN_RATIO)
                else:
                    target_dist = entry_px - tp_px
                    cur_px = tick.ask
                    naive_thresh = entry_px - (target_dist * PENDING_ORDER_TARGET_RUN_RATIO)
                if target_dist > ZERO:
                    effective_thresh = naive_thresh
                    if o.order_type == "limit":
                        placed_raw = (
                            self._pending_order_context.get(o.id) or {}
                        ).get("placedPrice")
                        if placed_raw is not None:
                            try:
                                placed_px = parse_decimal(str(placed_raw))
                                if o.side == "buy" and naive_thresh <= placed_px < tp_px:
                                    effective_thresh = placed_px + (
                                        (tp_px - placed_px) * PENDING_ORDER_TARGET_RUN_RATIO
                                    )
                                elif o.side == "sell" and tp_px < placed_px <= naive_thresh:
                                    effective_thresh = placed_px - (
                                        (placed_px - tp_px) * PENDING_ORDER_TARGET_RUN_RATIO
                                    )
                            except ValueError:
                                pass
                    if (o.side == "buy" and cur_px >= effective_thresh) or (
                        o.side == "sell" and cur_px <= effective_thresh
                    ):
                        cancel_reason = "target_run_50pct"
            except ValueError:
                pass
        return cancel_reason

    def prepare_demo_pending_validation(
        self, tick: TickSnapshot
    ) -> Callable[[TradingOrder], str | None] | None:
        if self._rt.kill_switch.is_halted() or not self._rt.store.get_autopilot_config().enabled:
            return None

        now = utc_now()
        age_ref = max(now, tick.source_timestamp)
        blackout = self._rt.economic_calendar.cached_active_blackout(now)
        blackout_reason = f"news_blackout:{blackout.name}" if blackout is not None else None

        def validate(order: TradingOrder) -> str | None:
            return self._pending_cancel_reason(order, tick, age_ref, blackout_reason)

        return validate

    def record_pending_reap_feedback(
        self,
        *,
        order_id: str,
        side: str,
        price: str | None,
        reason: str,
    ) -> None:
        side_lbl = side.strip().upper() or "PENDING"
        px_lbl = f" @ {price}" if price else ""
        msg = f"Pending order {side_lbl}{px_lbl} (`{order_id}`) dibatalkan otomatis ({reason})."
        if msg not in self._last_action_feedback:
            self._last_action_feedback.append(msg)
            self._last_action_feedback = self._last_action_feedback[-4:]

    def forget_pending_order(self, order_id: str) -> None:
        self._pending_order_context.pop(order_id, None)
        self._pending_stop_sl_armed.discard(order_id)

    @staticmethod
    def _retest_trigger_level(pv: dict[str, Any], side: str) -> Decimal | None:
        trig = pv.get("trigger")
        if trig is not None:
            return parse_decimal(str(trig))
        if side == "buy" and pv.get("zoneHigh") is not None:
            return parse_decimal(str(pv["zoneHigh"]))
        if side == "sell" and pv.get("zoneLow") is not None:
            return parse_decimal(str(pv["zoneLow"]))
        return None

    def _arm_plans_from_cycle(
        self,
        *,
        plan_visuals: list[dict[str, object]],
        cfg: TradingAutopilotConfig,
        wind_down_reason: str | None,
        open_positions_count: int,
        cycle_number: int,
        now_ts: float,
        session_id: str | None = None,
        engine_type: str | None = None,
        model_name: str | None = None,
        provider_label: str | None = None,
        cycle_log_id: str | None = None,
    ) -> None:
        """Arm AI-planned setups for deterministic Python closed-candle execution when enabled."""
        if (
            not cfg.auto_execute_plans
            or not cfg.allow_open_position
            or wind_down_reason is not None
            or open_positions_count > 0
        ):
            self._armed_plans = []
            return
        prev_armed = list(self._armed_plans)
        armed: list[dict[str, Any]] = []
        ttl_seconds = int(cfg.armed_plan_ttl_minutes) * 60
        ordered = sorted(
            plan_visuals[:3],
            key=lambda x: 0 if str(x.get("priority") or "") == "primary" else 1,
        )
        for pv in ordered:
            side = str(pv.get("side") or "").strip().lower()
            if side not in ("buy", "sell"):
                continue
            raw_tf = str(pv.get("confirmTf") or "M5").upper()
            tf: Timeframe = "M1" if raw_tf == "M1" else "M15" if raw_tf == "M15" else "M5"
            step = TIMEFRAME_SECONDS[tf]
            # Plan Lock: an unchanged locked plan keeps its original age/TTL instead of
            # being re-armed (and its TTL extended) on every AI cycle.
            raw_locked_at = pv.get("lockedAtTs")
            armed_at_ts = (
                float(raw_locked_at)
                if pv.get("locked") is True and isinstance(raw_locked_at, (int, float))
                else now_ts
            )
            created_bucket = (int(armed_at_ts) // step) * step
            kind = str(pv.get("kind") or "pullback_bounce")
            seen_bar: Any = None
            if kind == "retest_breakout":
                dup_tol = (
                    get_instrument_profile(self._rt.market_data.instrument).fib_unit
                    * Decimal("0.50")
                )
                new_level = self._retest_trigger_level(pv, side)
                for old in prev_armed:
                    if (
                        str(old.get("kind") or "") == "retest_breakout"
                        and str(old.get("side") or "") == side
                        and old.get("breakoutSeenAtBar") is not None
                    ):
                        old_level = self._retest_trigger_level(old, side)
                        if (
                            new_level is not None
                            and old_level is not None
                            and abs(new_level - old_level) <= dup_tol
                        ):
                            seen_bar = old["breakoutSeenAtBar"]
                            if old.get("createdBarBucket") is not None:
                                created_bucket = min(
                                    created_bucket, int(old["createdBarBucket"])
                                )
                            break
            armed.append(
                {
                    **pv,
                    "side": side,
                    "confirmTf": tf,
                    "cycleNumber": cycle_number,
                    "createdAtTs": armed_at_ts,
                    "createdBarBucket": created_bucket,
                    "expiresAtTs": armed_at_ts + ttl_seconds,
                    # A fresh AI cycle validated this plan, so the post-timeout flag resets.
                    "postTimeout": False,
                    "breakoutSeenAtBar": seen_bar,
                    "sessionId": session_id,
                    "engineType": engine_type,
                    "modelName": model_name,
                    "providerLabel": provider_label,
                    "cycleLogId": cycle_log_id,
                }
            )
        self._armed_plans = armed

    async def _evaluate_armed_plans(
        self, tick: TickSnapshot, cfg: TradingAutopilotConfig
    ) -> list[str]:
        """Execute an armed AI plan in <5ms once a newly closed candle confirms all 6 gates."""
        if not self._armed_plans or not cfg.auto_execute_plans or not cfg.allow_open_position:
            return []
        if self._rt.store.get_wind_down_reason() is not None:
            self._armed_plans = []
            return []
        block = self.desk.entry_block_reason()
        if block is not None:
            return []

        adapter = self._rt.active_adapter()
        orders = await adapter.list_orders()
        has_pending = any(
            o.order_type in ("limit", "stop") and o.state in ("placed", "pending_new")
            for o in orders
        )
        if has_pending:
            return []

        active_instrument = self._rt.market_data.instrument
        profile = get_instrument_profile(active_instrument)
        unit = profile.fib_unit
        quant = Decimal("10") ** (-profile.point_digits)
        now_ts = tick.source_timestamp.timestamp()
        mid = (tick.bid + tick.ask) / Decimal("2")
        limits = self._rt.store.get_risk_limits(instrument=active_instrument)
        surviving: list[dict[str, Any]] = []
        executed: list[str] = []
        bars_by_tf: dict[Timeframe, list[Any]] = {}
        live_inval_buffer = profile.plan_lock_tolerance
        broker_symbol = active_instrument
        if adapter.mode == "real" and getattr(self._rt, "real", None) is not None:
            broker_symbol = self._rt.real.rest.instrument_spec.instrument
        armed_rv = build_runtime_vars(
            instrument=active_instrument,
            limits=limits,
            broker_symbol=broker_symbol,
            point_digits=tick.point_digits,
            live_spread=tick.spread_price,
            allow_pending_config=cfg.allow_pending_orders,
        )
        default_max_chase = armed_rv.max_chase_price
        stale_dist = profile.armed_stale_distance

        async def _load_tf_bars(target_tf: Timeframe) -> list[Any]:
            if target_tf in bars_by_tf:
                return bars_by_tf[target_tf]
            fetched: list[Any] = []
            try:
                res = await adapter.get_candles(target_tf, count=30)
                if res.items:
                    fetched = list(res.items)
            except Exception as exc:
                logger.debug("Armed plan adapter.get_candles(%s) fallback: %s", target_tf, exc)
            if len(fetched) < 2:
                try:
                    local_items = list(
                        self._rt.market_data.get_candles(target_tf, count=30).items
                    )
                    if len(local_items) > len(fetched):
                        fetched = local_items
                except Exception as exc:
                    logger.debug("Armed plan local candles(%s) fallback failed: %s", target_tf, exc)
            bars_by_tf[target_tf] = fetched
            return fetched

        for plan in self._armed_plans:
            # 1. Expiry gate (armedPlanTtlMinutes, default 20)
            if now_ts > float(plan.get("expiresAtTs") or 0):
                continue

            side = str(plan["side"])
            kind = str(plan.get("kind") or "pullback_bounce")
            zl = parse_decimal(str(plan["zoneLow"])) if plan.get("zoneLow") is not None else None
            zh = parse_decimal(str(plan["zoneHigh"])) if plan.get("zoneHigh") is not None else None
            trig = parse_decimal(str(plan["trigger"])) if plan.get("trigger") is not None else None
            inval = (
                parse_decimal(str(plan["invalidation"]))
                if plan.get("invalidation") is not None
                else None
            )
            max_chase = (
                parse_decimal(str(plan["maxChaseUsd"]))
                if plan.get("maxChaseUsd") is not None
                else default_max_chase
            )

            # 2. Distance auto-expire gate
            levels = [p for p in (zl, zh, trig) if p is not None]
            if not levels:
                continue
            if min(abs(p - mid) for p in levels) > stale_dist:
                continue

            # 3. Structural invalidation gate (live tick with wick buffer)
            if inval is not None:
                if (side == "buy" and tick.bid <= (inval - live_inval_buffer)) or (
                    side == "sell" and tick.ask >= (inval + live_inval_buffer)
                ):
                    continue

            # 4. Newly closed candle pattern + volume confirmation gate
            raw_tf = str(plan.get("confirmTf") or "M5").upper()
            tf: Timeframe = "M1" if raw_tf == "M1" else "M15" if raw_tf == "M15" else "M5"
            step = TIMEFRAME_SECONDS.get(tf, 300)
            bars = await _load_tf_bars(tf)
            all_closed = [b for b in bars if (b.time + step) <= now_ts]
            closed_bars = [
                b for b in all_closed if b.time >= int(plan.get("createdBarBucket") or 0)
            ]
            if not closed_bars:
                surviving.append(plan)
                continue

            # Closed-bar invalidation breach check
            if inval is not None and any(
                (side == "buy" and parse_decimal(cb.close) <= inval)
                or (side == "sell" and parse_decimal(cb.close) >= inval)
                for cb in closed_bars
            ):
                continue

            bar = closed_bars[-1]
            if plan.get("lastEvaluatedBarTime") == bar.time:
                surviving.append(plan)
                continue
            eval_bars = [b for b in all_closed if b.time <= bar.time]
            prev_bar = eval_bars[-2] if len(eval_bars) >= 2 else None
            atr14 = compute_atr(eval_bars, 14)
            patterns = set(
                detect_candle_patterns(
                    eval_bars, timeframe=tf, atr14=atr14, instrument=active_instrument
                )
            )
            rvol, _ = compute_volume_metrics(eval_bars, lookback=20)

            b_open = parse_decimal(bar.open)
            b_high = parse_decimal(bar.high)
            b_low = parse_decimal(bar.low)
            b_close = parse_decimal(bar.close)
            b_range = b_high - b_low
            b_body = abs(b_close - b_open)
            body_ratio = (b_body / b_range) if b_range > ZERO else ZERO
            upper_wick = b_high - max(b_open, b_close)
            lower_wick = min(b_open, b_close) - b_low
            touch_tol = profile.sl_plus_buffer

            confirmed = False
            ref_anchor: Decimal | None = None

            if kind == "pullback_bounce":
                bull_pb = {
                    "bullish_tweezer_bottom",
                    "bullish_pin_bar",
                    "bullish_engulfing",
                    "bullish_liquidity_sweep",
                    "bullish_displacement",
                }
                bear_pb = {
                    "bearish_tweezer_top",
                    "bearish_pin_bar",
                    "bearish_engulfing",
                    "bearish_liquidity_sweep",
                    "bearish_displacement",
                }
                if zl is not None and zh is not None:
                    if side == "buy":
                        touched = b_low <= (zh + touch_tol)
                        quality_ok = bool(patterns & bull_pb) or (
                            b_range > ZERO and body_ratio >= Decimal("0.35")
                        )
                        confirmed = touched and b_close > b_open and b_close >= zl and quality_ok
                        ref_anchor = zh
                    else:
                        touched = b_high >= (zl - touch_tol)
                        quality_ok = bool(patterns & bear_pb) or (
                            b_range > ZERO and body_ratio >= Decimal("0.35")
                        )
                        confirmed = touched and b_close < b_open and b_close <= zh and quality_ok
                        ref_anchor = zl
                elif trig is not None:
                    if side == "buy":
                        touched = b_low <= (trig + touch_tol)
                        quality_ok = bool(patterns & bull_pb) or (
                            b_range > ZERO and body_ratio >= Decimal("0.35")
                        )
                        confirmed = touched and b_close > b_open and b_close >= trig and quality_ok
                    else:
                        touched = b_high >= (trig - touch_tol)
                        quality_ok = bool(patterns & bear_pb) or (
                            b_range > ZERO and body_ratio >= Decimal("0.35")
                        )
                        confirmed = touched and b_close < b_open and b_close <= trig and quality_ok
                    ref_anchor = trig

            elif kind == "retest_breakout":
                # 2-stage confirmation: (1) closed bar breaks level, (2) later bar retests & holds.
                level = trig if trig is not None else (zh if side == "buy" else zl)
                if level is not None:
                    ref_anchor = level
                    seen_bar = plan.get("breakoutSeenAtBar")
                    if seen_bar is None:
                        for cb in closed_bars:
                            cb_close = parse_decimal(cb.close)
                            broke = cb_close > level if side == "buy" else cb_close < level
                            if broke:
                                plan["breakoutSeenAtBar"] = cb.time
                                seen_bar = cb.time
                                break
                    if seen_bar is not None and bar.time > int(seen_bar):
                        max_retest_depth = profile.min_sl_distance
                        retest_tol = unit * Decimal("0.25")
                        if side == "buy":
                            retested = (
                                b_low <= (level + retest_tol)
                                and b_low >= (level - max_retest_depth)
                            )
                            depth_ok = (b_close - level) <= max_retest_depth and (
                                inval is None or b_close > inval
                            )
                            confirmed = (
                                retested and b_close >= level and b_close > b_open and depth_ok
                            )
                        else:
                            retested = (
                                b_high >= (level - retest_tol)
                                and b_high <= (level + max_retest_depth)
                            )
                            depth_ok = (level - b_close) <= max_retest_depth and (
                                inval is None or b_close < inval
                            )
                            confirmed = (
                                retested and b_close <= level and b_close < b_open and depth_ok
                            )

            elif kind == "sweep_reversal":
                # Wick sweeps beyond level + close back inside + pattern/wick + open filter.
                level = trig if trig is not None else (zl if side == "buy" else zh)
                if level is not None:
                    ref_anchor = level
                    sweep_open_tol = unit * Decimal("0.50")
                    bull_sw = {
                        "bullish_liquidity_sweep",
                        "bullish_tweezer_bottom",
                        "bullish_pin_bar",
                        "bullish_engulfing",
                    }
                    bear_sw = {
                        "bearish_liquidity_sweep",
                        "bearish_tweezer_top",
                        "bearish_pin_bar",
                        "bearish_engulfing",
                    }
                    if side == "buy":
                        wick_ok = b_range > ZERO and lower_wick >= b_range * Decimal("0.35")
                        open_ok = b_open >= (level - sweep_open_tol)
                        confirmed = (
                            open_ok
                            and b_low < level
                            and b_close > level
                            and b_close > b_open
                            and (bool(patterns & bull_sw) or wick_ok)
                        )
                    else:
                        wick_ok = b_range > ZERO and upper_wick >= b_range * Decimal("0.35")
                        open_ok = b_open <= (level + sweep_open_tol)
                        confirmed = (
                            open_ok
                            and b_high > level
                            and b_close < level
                            and b_close < b_open
                            and (bool(patterns & bear_sw) or wick_ok)
                        )

            else:
                # Fresh breakout: strong body, low rejection wick, and RVOL >= 0.90.
                level = trig if trig is not None else (zh if side == "buy" else zl)
                if level is not None:
                    ref_anchor = level
                    prev_close = parse_decimal(prev_bar.close) if prev_bar is not None else b_open
                    rvol_ok = rvol is None or rvol >= Decimal("0.90")
                    body_ok = b_range > ZERO and body_ratio >= Decimal("0.45")
                    if side == "buy":
                        fresh = b_open <= (level + touch_tol) or prev_close <= level
                        no_rej_wick = b_range > ZERO and upper_wick <= b_range * Decimal("0.35")
                        confirmed = (
                            fresh
                            and b_close > level
                            and b_close > b_open
                            and body_ok
                            and no_rej_wick
                            and rvol_ok
                        )
                    else:
                        fresh = b_open >= (level - touch_tol) or prev_close >= level
                        no_rej_wick = b_range > ZERO and lower_wick <= b_range * Decimal("0.35")
                        confirmed = (
                            fresh
                            and b_close < level
                            and b_close < b_open
                            and body_ok
                            and no_rej_wick
                            and rvol_ok
                        )

            if not confirmed or ref_anchor is None:
                surviving.append(plan)
                continue

            # 5. Max chase guard (do not chase runaway drops/spikes beyond maxChaseUsd)
            live_entry = tick.ask if side == "buy" else tick.bid
            chase = (live_entry - ref_anchor) if side == "buy" else (ref_anchor - live_entry)
            if chase > max_chase:
                # Setup already ran too far; expire instead of chasing
                continue

            # 6. Mandatory SL + Fibonacci R:R (>= 1.618) + Hybrid Timed Limit (non-gold only)
            default_sl_dist = profile.default_sl_dist
            default_tp_dist = profile.default_tp_dist
            fallback_sl = (
                live_entry - default_sl_dist if side == "buy" else live_entry + default_sl_dist
            )
            fallback_tp = (
                live_entry + default_tp_dist if side == "buy" else live_entry - default_tp_dist
            )
            sl_dec = (
                parse_decimal(str(plan["sl"])) if plan.get("sl") is not None else fallback_sl
            )
            tp_dec = (
                parse_decimal(str(plan["tp"])) if plan.get("tp") is not None else fallback_tp
            )
            live_risk = (live_entry - sl_dec) if side == "buy" else (sl_dec - live_entry)
            live_reward = (tp_dec - live_entry) if side == "buy" else (live_entry - tp_dec)
            if live_risk <= ZERO or live_reward <= ZERO:
                continue
            sl_str = fmt_price(sl_dec, tick.point_digits)
            tp_str = fmt_price(tp_dec, tick.point_digits)
            sizing = await self.desk.size_entry(
                side=side,
                stop_loss=sl_str,
                entry_price=fmt_price(live_entry, tick.point_digits),
                atr_m5=float(atr14) if atr14 is not None and tf == "M5" else None,
            )
            if not sizing.ok or sizing.volume is None:
                # SKIP: the bucket cannot carry this structural SL -> no order, plan expires.
                continue
            vol = sizing.volume
            cid = f"arm-{uuid.uuid4().hex[:10]}"
            cycle_ref = plan.get("cycleNumber", "?")

            use_hybrid_limit = False
            limit_px_str: str | None = None
            retrace = ZERO
            # Gold variants (and instruments with allowPendingOrders off) never get a limit:
            # the plan stays a market-on-confirmation entry or expires on R:R below.
            if (
                armed_rv.allow_pending_orders
                and live_risk > armed_rv.limit_risk_cap
                and kind in ("pullback_bounce", "sweep_reversal", "retest_breakout")
            ):
                retrace = min(
                    armed_rv.limit_retrace_max,
                    max(
                        armed_rv.limit_retrace_min,
                        (atr14 * Decimal("0.35")).quantize(quant)
                        if atr14 and atr14 > ZERO
                        else armed_rv.limit_retrace_min,
                    ),
                )
                cand_limit = (live_entry - retrace) if side == "buy" else (live_entry + retrace)
                cand_limit_str = fmt_price(cand_limit, tick.point_digits)
                cand_limit_q = parse_decimal(cand_limit_str)
                if side == "buy":
                    strictly_between = sl_dec < cand_limit_q < tp_dec and cand_limit_q < tick.ask
                    lim_risk = cand_limit_q - sl_dec
                    lim_reward = tp_dec - cand_limit_q
                else:
                    strictly_between = tp_dec < cand_limit_q < sl_dec and cand_limit_q > tick.bid
                    lim_risk = sl_dec - cand_limit_q
                    lim_reward = cand_limit_q - tp_dec
                if (
                    strictly_between
                    and lim_risk > ZERO
                    and lim_reward >= lim_risk * MIN_FIB_RR_RATIO
                ):
                    use_hybrid_limit = True
                    limit_px_str = cand_limit_str

            if not use_hybrid_limit and live_reward < live_risk * MIN_FIB_RR_RATIO:
                # Executable R:R deteriorated below 1:1.618 at live entry; expire instead
                continue

            plan["lastEvaluatedBarTime"] = bar.time
            qp = profile.quote_prefix
            risk_fmt = profile.format_quote_amount(live_risk)
            retrace_fmt = profile.format_quote_amount(retrace)
            risk_cap_fmt = profile.format_quote_amount(armed_rv.limit_risk_cap)
            if use_hybrid_limit and limit_px_str is not None:
                lim_req = TradingPlaceOrderRequest(
                    instrument=active_instrument,
                    orderType="limit",
                    side=side,  # type: ignore[arg-type]
                    volume=vol,
                    price=limit_px_str,
                    stopLoss=sl_str,
                    takeProfit=tp_str,
                    comment=f"Armed Limit #{cycle_ref}"[:64],
                )
                decision, ack = await self._rt.place_order_guarded(
                    lim_req,
                    source="autopilot",
                    client_request_id=cid,
                    armed_plan=True,
                    entry_cycle_log_id=plan.get("cycleLogId"),
                    reason=(
                        f"Armed Plan #{cycle_ref} Hybrid Timed Limit "
                        f"(SL risk {risk_fmt}, retrace {retrace_fmt})"
                    ),
                )
                if decision.allowed and ack is not None:
                    self._armed_plans = []
                    m5_trend_val: str | None = None
                    try:
                        m5_snap = eval_bars if tf == "M5" else await _load_tf_bars("M5")
                        if m5_snap:
                            m5_trend_val = analyze_timeframe(
                                "M5", m5_snap, instrument=active_instrument
                            ).trend_bias
                    except Exception:
                        m5_trend_val = None
                    atr_f = float(atr14) if atr14 is not None else None
                    liq_zones = detect_liquidity_zones(
                        eval_bars, atr14=atr14, instrument=active_instrument
                    )
                    had_liq = self._has_nearby_liquidity(
                        liq_zones,
                        entry_price=float(parse_decimal(limit_px_str)),
                        stop_loss=float(sl_dec),
                        atr14=atr_f,
                        side=side,
                        instrument=active_instrument,
                    )
                    plan_sid = str(plan.get("sessionId") or "") or self._active_session_id
                    plan_engine = str(plan.get("engineType") or "") or None
                    plan_model = str(plan.get("modelName") or "") or None
                    plan_provider = str(plan.get("providerLabel") or "") or None
                    plan_cycle_log_id = str(plan.get("cycleLogId") or "") or None
                    self.capture_pending_order_context(
                        order_id=ack.order_id,
                        client_request_id=cid,
                        side=side,
                        price=limit_px_str,
                        stop_loss=sl_str,
                        take_profit=tp_str,
                        spread_usd=float(tick.spread_usd),
                        entry_source="armed_plan",
                        strategy_tag=str(plan.get("strategyTag") or "") or None,
                        plan_kind=kind,
                        m5_trend=m5_trend_val,
                        rvol=float(rvol) if rvol is not None else None,
                        atr14=atr_f,
                        had_nearby_liquidity=had_liq,
                        session_id=plan_sid,
                        engine_type=plan_engine,
                        model_name=plan_model,
                        provider_label=plan_provider,
                        cycle_log_id=plan_cycle_log_id,
                        placed_price=fmt_price(
                            tick.bid if side == "buy" else tick.ask,
                            tick.point_digits,
                        ),
                    )
                    receipt = (
                        f"- ⚡ **Python Armed Executor (Limit Retrace):** "
                        f"**{side.upper()} LIMIT {vol} lot** @ `{limit_px_str}` "
                        f"(diskon `{retrace_fmt}` dari `{tf}` close `{bar.close}` "
                        f"Rencana AI #{cycle_ref}) | SL: `{sl_str}` | TP: `{tp_str}`"
                    )
                    self._rt.store.record_autopilot_cycle(
                        instrument=active_instrument,
                        mode=adapter.mode,
                        provider_label="Python Armed Executor",
                        engine_type="armed_plan",
                        model_name=plan_model,
                        session_id=plan_sid,
                        status="ok",
                        price_bid=fmt_price(tick.bid, tick.point_digits),
                        price_ask=fmt_price(tick.ask, tick.point_digits),
                        analysis=(
                            f"**Kondisi Pasar:** Candle {tf} ditutup di `{qp}{bar.close}` "
                            f"(jarak SL `{risk_fmt}` > `{risk_cap_fmt}`).\n\n---\n\n"
                            f"**STATUS:** Dipasang **{side.upper()} LIMIT** retrace di "
                            f"`{qp}{limit_px_str}` (SL `{qp}{sl_str}`, TP `{qp}{tp_str}`, "
                            "auto-cancel 15m / 50% run)."
                        ),
                        actions=[
                            {
                                "action": "place_order",
                                "orderType": "limit",
                                "side": side,
                                "volume": vol,
                                "price": limit_px_str,
                                "stopLoss": sl_str,
                                "takeProfit": tp_str,
                                "reason": f"Armed Plan #{cycle_ref} (Limit Retrace)",
                            }
                        ],
                        receipts=[receipt],
                        increment_cycle=False,
                    )
                    executed.append(f"armed:{side}:limit:{ack.order_id or ack.operation_id}")
                    await self._broadcast_state()
                    return executed
                if not plan.get("postTimeout"):
                    surviving.append(plan)
                continue

            # 7. Pre-execution minimum-SL gate on the LIVE quote (never widens SL, never fires).
            gate_cfg = resolve_sl_gate_config(limits, active_instrument)
            gate_atr: Decimal | None = None
            if gate_cfg.needs_atr:
                gate_tf: Timeframe = "M15" if gate_cfg.min_sl_atr_timeframe == "M15" else "M5"
                gate_step = TIMEFRAME_SECONDS.get(gate_tf, 300)
                gate_closed = [
                    b for b in await _load_tf_bars(gate_tf) if (b.time + gate_step) <= now_ts
                ]
                # Stale = newest closed bar older than 3 bars (feed gap): fail safe, skip.
                if gate_closed and (now_ts - (gate_closed[-1].time + gate_step)) <= 3 * gate_step:
                    gate_atr = compute_atr(gate_closed, 14)
            gate = evaluate_sl_gate(
                side=side,
                sl=sl_dec,
                tp=tp_dec,
                bid=tick.bid,
                ask=tick.ask,
                atr=gate_atr,
                cfg=gate_cfg,
            )
            if not gate.ok:
                logger.warning("Armed plan #%s %s", plan.get("cycleNumber", "?"), gate.message)
                self.desk.record_decision("HOLD", f"Armed Plan #{cycle_ref}: {gate.message}")
                self._rt.store.record_autopilot_cycle(
                    instrument=active_instrument,
                    mode=adapter.mode,
                    provider_label="Python Armed Executor",
                    engine_type="armed_plan",
                    model_name=str(plan.get("modelName") or "") or None,
                    session_id=str(plan.get("sessionId") or "") or self._active_session_id,
                    status="skipped",
                    price_bid=fmt_price(tick.bid, tick.point_digits),
                    price_ask=fmt_price(tick.ask, tick.point_digits),
                    analysis=f"**Armed Plan #{cycle_ref} dibatalkan:** {gate.message}",
                    actions=[
                        {
                            "action": "skip_armed_plan",
                            "code": gate.code,
                            "side": side,
                            "stopLoss": sl_str,
                            "effectiveSlRoom": str(gate.effective_sl_room),
                            "minSlFloor": str(gate.min_sl_floor),
                            "nominalSlDist": str(gate.nominal_sl_dist),
                            "liveRr": None if gate.live_rr is None else f"{gate.live_rr:.3f}",
                        }
                    ],
                    receipts=[f"- ⛔ **Python Armed Executor:** {gate.message}"],
                    increment_cycle=False,
                )
                continue

            req = TradingOpenPositionRequest(
                instrument=active_instrument,
                side=side,  # type: ignore[arg-type]
                volume=vol,
                stopLoss=sl_str,
                takeProfit=tp_str,
                comment=f"Armed Plan #{cycle_ref}"[:64],
            )
            decision, ack = await self._rt.open_position_guarded(
                req,
                source="autopilot",
                client_request_id=cid,
                expected_entry_price=fmt_price(live_entry, tick.point_digits),
                armed_plan=True,
                entry_cycle_log_id=plan.get("cycleLogId"),
                reason=f"Armed Plan #{cycle_ref}",
            )
            if decision.allowed and ack is not None:
                self._armed_plans = []
                m5_trend_val = None
                try:
                    m5_snap = eval_bars if tf == "M5" else await _load_tf_bars("M5")
                    if m5_snap:
                        m5_trend_val = analyze_timeframe(
                            "M5", m5_snap, instrument=active_instrument
                        ).trend_bias
                except Exception:
                    m5_trend_val = None
                atr_f = float(atr14) if atr14 is not None else None
                liq_zones = detect_liquidity_zones(
                    eval_bars, atr14=atr14, instrument=active_instrument
                )
                had_liq = self._has_nearby_liquidity(
                    liq_zones,
                    entry_price=float(live_entry),
                    stop_loss=float(sl_dec),
                    atr14=atr_f,
                    side=side,
                    instrument=active_instrument,
                )
                plan_sid = str(plan.get("sessionId") or "") or self._active_session_id
                plan_engine = str(plan.get("engineType") or "") or None
                plan_model = str(plan.get("modelName") or "") or None
                plan_provider = str(plan.get("providerLabel") or "") or None
                plan_cycle_log_id = str(plan.get("cycleLogId") or "") or None
                self.capture_open_trade_context(
                    position_id=ack.position_id,
                    client_request_id=cid,
                    side=side,
                    entry_price=fmt_price(live_entry, tick.point_digits),
                    stop_loss=sl_str,
                    take_profit=tp_str,
                    spread_usd=float(tick.spread_usd),
                    entry_source="armed_plan",
                    strategy_tag=str(plan.get("strategyTag") or "") or None,
                    plan_kind=kind,
                    m5_trend=m5_trend_val,
                    rvol=float(rvol) if rvol is not None else None,
                    atr14=atr_f,
                    had_nearby_liquidity=had_liq,
                    opened_at=tick.source_timestamp.isoformat(),
                    session_id=plan_sid,
                    engine_type=plan_engine,
                    model_name=plan_model,
                    provider_label=plan_provider,
                    cycle_log_id=plan_cycle_log_id,
                    overwrite_existing=True,
                )
                receipt = (
                    f"- ⚡ **Python Armed Executor:** **{side.upper()} {vol} lot** "
                    f"@ `{fmt_price(live_entry, tick.point_digits)}` "
                    f"(konfirmasi {tf} close `{bar.close}` dari Rencana AI #{cycle_ref}) "
                    f"| SL: `{sl_str}` | TP: `{tp_str}`"
                )
                self._rt.store.record_autopilot_cycle(
                    instrument=active_instrument,
                    mode=adapter.mode,
                    provider_label="Python Armed Executor",
                    engine_type="armed_plan",
                    model_name=plan_model,
                    session_id=plan_sid,
                    status="ok",
                    price_bid=fmt_price(tick.bid, tick.point_digits),
                    price_ask=fmt_price(tick.ask, tick.point_digits),
                    analysis=(
                        f"**Kondisi Pasar:** Candle {tf} ditutup di `{qp}{bar.close}` dan "
                        f"memenuhi syarat Rencana AI #{cycle_ref}.\n\n---\n\n"
                        f"**STATUS:** Dieksekusi otomatis oleh Python Armed Executor "
                        f"({side.upper()} {vol} lot, SL `{qp}{sl_str}`, TP `{qp}{tp_str}`)."
                    ),
                    actions=[
                        {
                            "action": "open_position",
                            "side": side,
                            "volume": vol,
                            "stopLoss": sl_str,
                            "takeProfit": tp_str,
                            "reason": f"Armed Plan #{cycle_ref}",
                        }
                    ],
                    receipts=[receipt],
                    increment_cycle=False,
                )
                executed.append(f"armed:{side}:{ack.position_id or ack.operation_id}")
                await self._broadcast_state()
                return executed
            if not plan.get("postTimeout"):
                surviving.append(plan)

        dropped = [
            p for p in self._armed_plans
            if p.get("postTimeout") and not any(p is kept for kept in surviving)
        ]
        if dropped:
            self.desk.record_decision(
                "HOLD",
                f"{len(dropped)} armed plan setelah AI timeout dibatalkan: cek ulang pada "
                f"harga {fmt_price(mid, tick.point_digits)} tidak lolos atau plan kedaluwarsa",
            )
        self._armed_plans = surviving
        return executed

    def _note_ai_timeout_for_armed_plans(self) -> tuple[int, int]:
        """Apply the owner's post-timeout rule to armed plans; return (remaining, cancelled).

        A first AI timeout keeps the armed plans but marks them ``postTimeout``: Python may still
        execute one only when every gate, recomputed at the live price, passes, and any failure
        cancels it. A repeated timeout cancels every armed plan.
        """
        self._ai_timeout_streak += 1
        if not self._armed_plans:
            return 0, 0
        limits = self._rt.store.get_risk_limits(instrument=self._rt.market_data.instrument)
        gate_cfg = resolve_sl_gate_config(limits, self._rt.market_data.instrument)
        if gate_cfg.block_armed_on_llm_timeout:
            cancelled = len(self._armed_plans)
            self._armed_plans = []
            self.desk.record_decision(
                "HOLD",
                f"{cancelled} armed plan dibatalkan: AI timeout dan blockArmedOnLlmTimeout aktif",
            )
            return 0, cancelled
        if self._ai_timeout_streak >= ARMED_PLAN_TIMEOUT_CANCEL_STREAK:
            cancelled = len(self._armed_plans)
            self._armed_plans = []
            self.desk.record_decision(
                "HOLD",
                f"{cancelled} armed plan dibatalkan: AI timeout "
                f"{self._ai_timeout_streak} kali berturut-turut",
            )
            return 0, cancelled
        for plan in self._armed_plans:
            plan["postTimeout"] = True
        return len(self._armed_plans), 0

    async def on_tick(
        self, tick: TickSnapshot, *, pending_validated: bool = False
    ) -> list[str]:
        if self._rt.kill_switch.is_halted():
            return []
        cfg = self._rt.store.get_autopilot_config()
        if not cfg.enabled:
            if (
                self._rt.active_mode == "demo_sim"
                and self._trade_context_by_pos_id
                and not self._tick_lock.locked()
            ):
                async with self._tick_lock:
                    rate = self._rt.account_rate_for_mode("demo_sim")
                    assert rate is not None
                    for pos in await self._rt.demo.list_positions(tick):
                        try:
                            pnl_dec = parse_decimal(pos.floating_pnl) / rate
                            self._update_trade_context_on_tick(pos, pnl_dec)
                        except ValueError:
                            pass
            return []
        if self._tick_lock.locked():
            # A ratchet pass is awaiting the broker: keep the floating peak of this tick so the
            # next pass locks from it (a spike here must not be lost).
            try:
                self.desk.track_peak(tick, mode=self._rt.active_adapter().mode)
            except Exception as exc:
                logger.debug("Ratchet peak tracker skipped: %s", exc)
            return []

        async with self._tick_lock:
            adapter = self._rt.active_adapter()
            positions = await adapter.list_positions(tick)
            if adapter.mode == "real":
                await self._rt.observe_real_positions(positions, tick)
            self.desk.observe_positions(positions)
            prev_guard = self._active_guard_mode
            prev_count = self._active_open_positions
            self._active_open_positions = len(positions)
            self._active_guard_mode = len(positions) > 0

            if len(positions) < prev_count:
                await self.sync_trade_journal()

            if not await self._evaluate_lifecycle_transitions(tick, positions):
                return []

            if (
                self._active_open_positions > prev_count
                and self._pending_urgent_reason is None
                and any(not p.stop_loss for p in positions)
            ):
                self._pending_urgent_reason = (
                    f"Posisi baru terbuka tanpa SL ({self._active_open_positions} posisi aktif)"
                )
                self._wake_event.set()
            if prev_guard != self._active_guard_mode or self._active_open_positions != prev_count:
                await self._broadcast_state()

            reaped = [] if pending_validated else await self._reap_stale_pending_orders(tick, cfg)

            fast_actions: list[str] = []
            rate = self._rt.account_rate_for_mode(adapter.mode) if positions else None
            if positions:
                self._armed_plans = []
                tick_canon = normalize_instrument(tick.instrument)
                for pos in positions:
                    if rate is None or normalize_instrument(pos.instrument) != tick_canon:
                        continue
                    ref = tick.bid if pos.side == "buy" else tick.ask
                    try:
                        pnl_dec = parse_decimal(pos.floating_pnl) / rate
                        self.position_tracks.setdefault(pos.id, PositionTrack()).observe(
                            pnl_dec, current_price=ref, side=pos.side
                        )
                        self._update_trade_context_on_tick(pos, pnl_dec)
                    except ValueError:
                        pass
                if cfg.fast_profit_guard and cfg.allow_modify_sltp:
                    fast_actions = await self._apply_fast_profit_guard(
                        tick, positions, mode=adapter.mode
                    )
                if cfg.allow_close_position:
                    fast_actions += await self.desk.apply_partial_exits(tick, positions)
                if fast_actions:
                    positions = await adapter.list_positions(tick)
            else:
                self.desk.feed_price_tick(tick)
            if (
                not positions
                and cfg.auto_execute_plans
                and self._armed_plans
                and not self._running_cycle
            ):
                fast_actions = await self._evaluate_armed_plans(tick, cfg)
                if fast_actions:
                    positions = await adapter.list_positions(tick)
                    self._active_open_positions = len(positions)
                    self._active_guard_mode = len(positions) > 0

            if positions and not self._running_cycle:
                await self._check_urgent_position_wakeup(
                    tick, positions, rate, fast_profit_guard=cfg.fast_profit_guard
                )
            return [*reaped, *fast_actions]

    async def _check_urgent_position_wakeup(
        self,
        tick: TickSnapshot,
        positions: list[Any],
        rate: Decimal | None,
        *,
        fast_profit_guard: bool = False,
    ) -> None:
        now = utc_now()
        if (
            self._last_urgent_wake_at is not None
            and (now - self._last_urgent_wake_at).total_seconds() < URGENT_TRIGGER_COOLDOWN_SECONDS
        ):
            return

        profile = get_instrument_profile(tick.instrument)
        tick_canon = normalize_instrument(tick.instrument)
        unit = profile.fib_unit
        prox = profile.urgent_sl_tp_proximity
        urgent_move = profile.urgent_price_move
        reason: str | None = None
        for pos in positions:
            if normalize_instrument(getattr(pos, "instrument", tick.instrument)) != tick_canon:
                continue
            ref = tick.bid if pos.side == "buy" else tick.ask
            if not fast_profit_guard:
                if (
                    pos.stop_loss
                    and abs(ref - parse_decimal(pos.stop_loss)) <= prox
                ):
                    reason = f"Harga mendekati SL pada {pos.side.upper()} {pos.id}"
                    break
                if (
                    pos.take_profit
                    and abs(parse_decimal(pos.take_profit) - ref) <= prox
                ):
                    reason = f"Harga mendekati TP pada {pos.side.upper()} {pos.id}"
                    break
            if rate is None:
                continue
            try:
                pnl = parse_decimal(pos.floating_pnl) / rate
                entry = parse_decimal(pos.open_price)
                raw_vol = getattr(pos, "volume", str(profile.volume_min))
                vol = parse_decimal(raw_vol or str(profile.volume_min))
                if pos.stop_loss:
                    sl_p = parse_decimal(pos.stop_loss)
                    sl_rel = (sl_p - entry) if pos.side == "buy" else (entry - sl_p)
                else:
                    sl_rel = Decimal("-999")
                track = self.position_tracks.setdefault(pos.id, PositionTrack())
                eff_sl_unit = (
                    track.initial_sl_dist
                    if track.initial_sl_dist is not None and ZERO < track.initial_sl_dist < unit
                    else unit
                )
                cs_fn = getattr(self._rt, "contract_size_for_mode", None)
                active_mode = getattr(self._rt, "active_mode", "demo_sim")
                same_inst = (
                    normalize_instrument(self._rt.market_data.instrument) == tick_canon
                )
                cs = (
                    cs_fn(active_mode)
                    if callable(cs_fn) and same_inst
                    else profile.contract_size
                )
                milestone_unit = max(
                    Decimal("0.10") if eff_sl_unit < unit else Decimal("0.25"),
                    eff_sl_unit * vol * cs,
                )
                dip_reset = (milestone_unit * Decimal("0.40")).quantize(Decimal("0.01"))
                m1 = (milestone_unit * Decimal("1.00")).quantize(Decimal("0.01"))
                m2 = (milestone_unit * Decimal("1.80")).quantize(Decimal("0.01"))
                m3 = (milestone_unit * Decimal("2.40")).quantize(Decimal("0.01"))
                trail_base = (milestone_unit * Decimal("2.30")).quantize(Decimal("0.01"))
                trail_step = (milestone_unit * Decimal("0.50")).quantize(Decimal("0.01"))
                # Reset unfulfilled milestone latch if price dipped near entry while SL is at risk
                if pnl < dip_reset and sl_rel < ZERO:
                    track.last_milestone_usd = ZERO
                # Wake promptly on BE+ / SL+ / trailing profit milestones
                if (
                    not fast_profit_guard
                    and pnl >= m1
                    and sl_rel < eff_sl_unit * Decimal("0.50")
                    and track.last_milestone_usd < m1
                ):
                    track.last_milestone_usd = m1
                    reason = f"Floating +${pnl:.2f} pada {pos.side.upper()} {pos.id} (cek BE+)"
                    break
                if (
                    not fast_profit_guard
                    and pnl >= m2
                    and sl_rel < eff_sl_unit
                    and track.last_milestone_usd < m2
                ):
                    track.last_milestone_usd = m2
                    reason = (
                        f"Floating +${pnl:.2f} pada {pos.side.upper()} {pos.id} "
                        "(cek SL+ / runner)"
                    )
                    break
                if pnl >= m3 and track.last_milestone_usd < m3:
                    track.last_milestone_usd = m3
                    reason = (
                        f"Floating +${pnl:.2f} pada {pos.side.upper()} {pos.id} "
                        "(cek SL+ / cabut TP runner)"
                    )
                    break
                if (
                    not pos.take_profit
                    and pnl >= trail_base
                    and (pnl - track.last_milestone_usd) >= trail_step
                ):
                    track.last_milestone_usd = pnl
                    reason = (
                        f"Puncak profit baru +${pnl:.2f} pada {pos.side.upper()} {pos.id} "
                        "(cek trailing)"
                    )
                    break
            except ValueError:
                pass
        eff_urgent_move = (
            max(urgent_move, unit * Decimal("2.5")) if fast_profit_guard else urgent_move
        )
        if reason is None and self._last_cycle_price is not None:
            move = abs(tick.bid - self._last_cycle_price)
            if move >= eff_urgent_move:
                move_txt = profile.format_quote_amount(move)
                reason = f"Pergerakan cepat {move_txt} saat ada posisi terbuka"

        if reason is not None:
            self._last_urgent_wake_at = now
            self._pending_urgent_reason = reason
            self._current_activity = f"⚡ {reason}"
            self._wake_event.set()
            await self._broadcast_state()

    # -- AI invocation & action execution ------------------------------------

    @staticmethod
    def _infer_provider_meta(provider_label: str) -> tuple[str, str | None]:
        pl = (provider_label or "").strip()
        low = pl.lower()
        if low.startswith("hermes"):
            model: str | None = None
            if "(" in pl and pl.endswith(")"):
                inner = pl.rsplit("(", 1)[-1].rstrip(")").strip()
                if inner:
                    model = inner
            elif ":" in pl:
                after = pl.split(":", 1)[1].strip()
                if after:
                    model = after
            return "hermes", model
        if low.startswith("cli"):
            model = None
            rem = pl[4:].split("@", 1)[0].strip() if low.startswith("cli:") else pl[3:].strip()
            if "(" in rem and rem.endswith(")"):
                inner = rem.rsplit("(", 1)[-1].rstrip(")").strip()
                if inner:
                    model = inner
            elif rem:
                model = rem
            return "cli", model
        if low in ("system", "error"):
            return low, None
        return "custom", pl or None

    async def _invoke_ai_detailed(
        self, system_prompt: str, user_payload: str, *, task_role: str | None = None
    ) -> AIInvokeMeta:
        """Live LLM call for ``task_role``; takes the high-priority lane of the shared gate."""
        task_role = task_role or self._cycle_task_role
        gate = getattr(self._rt, "llm_priority_gate", None)
        high = getattr(gate, "high", None)
        if callable(high):
            async with high():
                return await self._invoke_ai_unlocked(system_prompt, user_payload, task_role)
        return await self._invoke_ai_unlocked(system_prompt, user_payload, task_role)

    async def _invoke_ai_unlocked(
        self, system_prompt: str, user_payload: str, task_role: str | None
    ) -> AIInvokeMeta:
        if self._decision_fn is not None:
            started = time.monotonic()
            provider_label, content = await self._decision_fn(system_prompt, user_payload)
            latency_ms = max(0, int((time.monotonic() - started) * 1000))
            engine_type, model_name = self._infer_provider_meta(provider_label)
            return {
                "content": content,
                "providerLabel": provider_label,
                "engineType": engine_type,
                "modelName": model_name,
                "latencyMs": latency_ms,
                "role": task_role,
            }
        return await invoke_ai_detailed(
            self._rt.settings, system_prompt, user_payload, task_role=task_role
        )

    async def _invoke_ai(self, system_prompt: str, user_payload: str) -> tuple[str, str]:
        meta = await self._invoke_ai_detailed(system_prompt, user_payload)
        return str(meta["providerLabel"]), str(meta["content"])

    async def _desk_entry_check(
        self, act: dict[str, Any], open_positions: list[Any]
    ) -> tuple[dict[str, Any] | None, str | None]:
        """State-machine gate + desk sizing for an AI entry action.

        Returns the action with the sized ``volume`` (or ``None`` when the entry is held or
        skipped) and an optional receipt line.
        """
        name = str(act.get("action") or "").strip().lower()
        if name in ("place_order", "trading_place_order"):
            otype = str(act.get("orderType") or act.get("order_type") or "").strip().lower()
            if otype not in ("limit", "stop"):
                return act, None
        block = self.desk.entry_block_reason()
        if block is not None:
            self.desk.record_decision("WAIT", block)
            return None, f"- ⏸️ Entry `{name}` ditahan: {block}"
        side = str(act.get("side") or "").strip().lower()
        sl = act.get("stopLoss") if "stopLoss" in act else act.get("stop_loss")
        if side not in ("buy", "sell") or sl is None or not str(sl).strip():
            return act, None  # the executor reports the missing side/SL
        inst = normalize_instrument(self._rt.market_data.instrument)
        same_side = [
            p
            for p in open_positions
            if p.side == side and normalize_instrument(p.instrument) == inst
        ]
        add_on = bool(act.get("addOn") or act.get("pyramid")) or bool(same_side)
        continuation = act.get("continuationConfirmed", act.get("continuation"))
        if continuation is None and add_on:
            quote = self._rt.market_data.latest_tick
            cache = self.desk._bar_cache(quote) if quote is not None else None
            continuation = bool(cache and (cache.bos_up if side == "buy" else cache.bos_down))
        price = act.get("price") if name in ("place_order", "trading_place_order") else None
        sizing = await self.desk.size_entry(
            side=side,
            stop_loss=str(sl),
            entry_price=str(price) if price is not None else None,
            add_on=add_on,
            continuation_confirmed=bool(continuation),
            micro_structure=bool(act.get("microStructure")),
            atr_m5=self._opt_float(self._last_market_meta.get("atr14")),
        )
        if not sizing.ok or sizing.volume is None:
            return None, f"- ⏭️ Entry {side.upper()} dilewati (SKIP): {sizing.reason}"
        sized = dict(act)
        sized.pop("lot", None)
        sized["volume"] = sizing.volume
        notes = [f"- 📐 {sizing.reason}"]
        notes.extend(f"- ⚠️ {w}" for w in sizing.warnings)
        plan = sizing.exit_plan
        if plan is not None and plan.kind == "SPLIT" and sizing.is_l2:
            # minLot L1 + new L2: L1 keeps its structural TP, the new ticket is the runner.
            sized.pop("takeProfit", None)
            sized.pop("take_profit", None)
            notes.append(f"- ✂️ {plan.reason}")
        elif plan is not None and plan.kind == "PARTIAL":
            tp1 = self._opt_float(act.get("tp1"))
            if tp1 is not None:
                self._pending_partials[side] = {
                    "tp1": tp1,
                    "closeVolume": f"{plan.tp1_close_volume:g}",
                }
                notes.append(f"- ✂️ {plan.reason} (TP1 {act.get('tp1')})")
        return sized, "\n".join(notes)

    @staticmethod
    def _is_action_permitted(
        act: str,
        cfg: TradingAutopilotConfig,
        *,
        wind_down_reason: str | None,
        limits_allow_pending: bool = True,
    ) -> bool:
        # During wind-down (user OFF or daily loss limit), NO new entries or pending orders.
        if act in ("open_position", "trading_open_position"):
            return wind_down_reason is None and cfg.allow_open_position
        if act in ("place_order", "trading_place_order"):
            return (
                wind_down_reason is None
                and cfg.allow_pending_orders
                and limits_allow_pending
            )
        if act in ("cancel_order", "trading_cancel_order"):
            return True
        if act in (
            "modify_sltp",
            "trading_modify_sltp",
            "modify_order",
            "remove_tp",
            "trading_remove_tp",
        ):
            return cfg.allow_modify_sltp
        if act in ("close_position", "trading_close_position"):
            return cfg.allow_close_position
        return False

    @staticmethod
    def _preprocess_autopilot_action(
        raw_act: dict[str, Any],
        *,
        live_positions: list[Any],
        live_quote: TickSnapshot,
        atr14: float | None,
        clamped_locks: dict[str, dict[str, Any]],
        instrument: str,
    ) -> tuple[dict[str, Any] | None, str | None, str | None]:
        act_name = str(raw_act.get("action") or "").strip().lower()
        if act_name in (
            "modify_sltp",
            "trading_modify_sltp",
            "modify_order",
            "remove_tp",
            "trading_remove_tp",
            "close_position",
            "trading_close_position",
        ):
            pos_id = str(raw_act.get("positionId") or raw_act.get("position_id") or "").strip()
            ord_id = str(raw_act.get("orderId") or raw_act.get("order_id") or "").strip()
            pos: Any | None = None
            if pos_id:
                pos = next((p for p in live_positions if p.id == pos_id), None)
            elif ord_id:
                pos = next(
                    (p for p in live_positions if getattr(p, "sltp_order_id", None) == ord_id),
                    None,
                )
                if pos is None:
                    return raw_act, None, None
            elif len(live_positions) == 1:
                pos = live_positions[0]
            elif len(live_positions) > 1:
                return raw_act, None, None

            if pos is None:
                target_lbl = pos_id or "posisi aktif"
                return (
                    None,
                    f"- ⏭️ Aksi `{act_name}` dilewati: `{target_lbl}` sudah tidak aktif.",
                    None,
                )

            if act_name in ("modify_sltp", "trading_modify_sltp", "modify_order"):
                raw_sl = (
                    raw_act.get("stopLoss") if "stopLoss" in raw_act else raw_act.get("stop_loss")
                )
                if raw_sl is not None and str(raw_sl).strip() != "":
                    raw_tp_present = ("takeProfit" in raw_act) or ("take_profit" in raw_act)
                    raw_tp = (
                        raw_act.get("takeProfit")
                        if "takeProfit" in raw_act
                        else raw_act.get("take_profit")
                    )
                    has_tp_val = raw_tp is not None and str(raw_tp).strip() != ""
                    tp_changed = False
                    if has_tp_val:
                        tp_str_val = str(raw_tp).strip()
                        if tp_str_val.upper() in ("REMOVED", "NONE", "CLEAR", "NULL"):
                            tp_changed = pos.take_profit is not None
                        else:
                            try:
                                req_tp_dec = parse_decimal(tp_str_val)
                                if pos.take_profit:
                                    tp_changed = req_tp_dec != parse_decimal(pos.take_profit)
                                else:
                                    tp_changed = True
                            except ValueError:
                                tp_changed = tp_str_val != str(pos.take_profit or "").strip()
                    elif raw_tp_present and raw_tp is None and pos.take_profit is not None:
                        tp_changed = True

                    stripped = {
                        k: v for k, v in raw_act.items() if k not in ("stopLoss", "stop_loss")
                    }
                    try:
                        req_sl = parse_decimal(str(raw_sl).strip())
                    except ValueError:
                        return raw_act, None, None

                    cur_sl: Decimal | None = None
                    if pos.stop_loss:
                        try:
                            cur_sl = parse_decimal(pos.stop_loss)
                        except ValueError:
                            cur_sl = None

                    if cur_sl is not None and (
                        (pos.side == "buy" and req_sl <= cur_sl)
                        or (pos.side == "sell" and req_sl >= cur_sl)
                    ):
                        if tp_changed:
                            return (
                                stripped,
                                (
                                    f"- ℹ️ SL `{raw_sl}` dilewati (SL aktif `{pos.stop_loss}` "
                                    "sudah lebih ketat); update TP tetap dijalankan."
                                ),
                                None,
                            )
                        return (
                            None,
                            (
                                f"- ⏭️ Aksi `{act_name}` SL `{raw_sl}` dilewati "
                                f"(SL aktif `{pos.stop_loss}` sudah sama/lebih ketat)."
                            ),
                            None,
                        )

                    strictly_tightening = (
                        cur_sl is None
                        or (pos.side == "buy" and req_sl > cur_sl)
                        or (pos.side == "sell" and req_sl < cur_sl)
                    )
                    if (
                        strictly_tightening
                        and atr14 is not None
                        and atr14 > 0
                        and live_quote is not None
                        and normalize_instrument(pos.instrument)
                        == normalize_instrument(live_quote.instrument)
                    ):
                        profile = get_instrument_profile(instrument)
                        live_ref = live_quote.bid if pos.side == "buy" else live_quote.ask
                        live_clearance = (
                            (live_ref - req_sl) if pos.side == "buy" else (req_sl - live_ref)
                        )
                        min_clearance = max(
                            profile.sl_plus_buffer * Decimal("2"),
                            Decimal(str(round(atr14 * 0.60, max(2, profile.point_digits)))),
                        )
                        if ZERO < live_clearance < min_clearance:
                            clr_txt = fmt_price(live_clearance, profile.point_digits)
                            min_txt = fmt_price(min_clearance, profile.point_digits)
                            fb_msg = (
                                f"Anti-Choke SL ditolak: jarak SL `{raw_sl}` hanya "
                                f"{clr_txt} (< min {min_txt} = 0.60× M5 ATR14)."
                            )
                            if tp_changed:
                                return (
                                    stripped,
                                    (
                                        f"- ⚠️ SL `{raw_sl}` ditahan ({fb_msg}); "
                                        "update TP tetap dijalankan."
                                    ),
                                    fb_msg,
                                )
                            return None, f"- ⚠️ **Update SL/TP ditahan:** {fb_msg}", fb_msg

            return raw_act, None, None

        if act_name in ("place_order", "trading_place_order"):
            side = str(raw_act.get("side") or "").strip().lower()
            lock = clamped_locks.get(side)
            if lock is not None:
                ref_px = plan_reference_level(lock, instrument=instrument)
                raw_px = raw_act.get("price")
                if ref_px is not None and raw_px is not None:
                    req_px = AIAutopilotRunner._opt_float(raw_px)
                    if req_px is not None:
                        profile = get_instrument_profile(instrument)
                        z_low = AIAutopilotRunner._opt_float(lock.get("zoneLow"))
                        z_high = AIAutopilotRunner._opt_float(lock.get("zoneHigh"))
                        in_zone = (
                            z_low is not None
                            and z_high is not None
                            and min(z_low, z_high) <= req_px <= max(z_low, z_high)
                        )
                        within_tol = abs(req_px - ref_px) <= float(profile.plan_lock_tolerance)
                        if not in_zone and not within_tol:
                            d = profile.point_digits
                            clamped = dict(raw_act)
                            locked_px_str = fmt_price(Decimal(str(ref_px)), d)
                            clamped["price"] = locked_px_str
                            if lock.get("sl") is not None:
                                try:
                                    clamped.pop("stop_loss", None)
                                    clamped["stopLoss"] = fmt_price(Decimal(str(lock["sl"])), d)
                                except (ValueError, ArithmeticError):
                                    pass
                            if lock.get("tp") is not None:
                                try:
                                    clamped.pop("take_profit", None)
                                    clamped["takeProfit"] = fmt_price(Decimal(str(lock["tp"])), d)
                                except (ValueError, ArithmeticError):
                                    pass
                            order_type_lbl = (
                                str(
                                    raw_act.get("orderType")
                                    or raw_act.get("order_type")
                                    or "limit"
                                )
                                .strip()
                                .upper()
                            )
                            note = (
                                f"- 🔒 **Plan Lock Clamp ({side.upper()} {order_type_lbl}):** "
                                f"harga `{raw_px}` dikunci kembali ke `{locked_px_str}`."
                            )
                            return clamped, note, None

        return raw_act, None, None

    async def run_cycle_once(
        self,
        *,
        force: bool = False,
        now: datetime | None = None,
        trigger_reason: str | None = None,
        task_role: str | None = None,
    ) -> TradingAutopilotLogItem | None:
        role = task_role or ROLE_FAST_SCANNER
        async with self._cycle_lock:
            cfg = self._rt.store.get_autopilot_config()
            if not force and not cfg.enabled:
                return None
            if self._rt.kill_switch.is_halted():
                return None

            health = self._ai_health(now or utc_now())
            if health is not None and health.status == "cooldown":
                return None

            adapter = self._rt.active_adapter()
            active_sid = self._active_session_id or self._rt.store.get_active_autopilot_session_id(
                adapter.mode
            )
            if cfg.enabled and not active_sid:
                active_sid = self._rt.store.start_autopilot_session(adapter.mode)
            self._active_session_id = active_sid if cfg.enabled else None

            active_instrument = self._rt.market_data.instrument
            display_name = get_instrument_profile(active_instrument).display_name
            quote = self._rt.market_data.latest_tick
            if quote is None:
                log_item = self._rt.store.record_autopilot_cycle(
                    instrument=active_instrument,
                    mode=adapter.mode,
                    provider_label="system",
                    engine_type="system",
                    session_id=active_sid,
                    status="skipped",
                    price_bid=None,
                    price_ask=None,
                    analysis=f"Menunggu quote harga realtime {display_name} tersedia.",
                    actions=[],
                    receipts=[],
                    now=now,
                )
                await self._broadcast_state()
                return log_item

            open_before = await adapter.list_positions(quote)
            self._active_open_positions = len(open_before)
            self._active_guard_mode = len(open_before) > 0

            if not force and not await self._evaluate_lifecycle_transitions(quote, open_before):
                return None

            if adapter.mode == "real" and not open_before:
                orders_before = await adapter.list_orders()
                has_active_orders = any(
                    o.order_type in ("limit", "stop") and o.state in ("placed", "pending_new")
                    for o in orders_before
                )
                if not has_active_orders:
                    mh = evaluate_market_hours(active_instrument, now=now)
                    if not mh.is_open:
                        log_item = self._rt.store.record_autopilot_cycle(
                            instrument=active_instrument,
                            mode=adapter.mode,
                            provider_label="system",
                            engine_type="system",
                            session_id=active_sid,
                            status="skipped",
                            price_bid=fmt_price(quote.bid, quote.point_digits),
                            price_ask=fmt_price(quote.ask, quote.point_digits),
                            analysis=(
                                f"Pasar {display_name} sedang tutup "
                                f"({mh.status}): {mh.reason}"
                            ),
                            actions=[],
                            receipts=[f"MARKET_CLOSED:{mh.status}:{mh.instrument}"],
                            now=now,
                        )
                        await self._broadcast_state()
                        return log_item

            wind_down_reason = self._rt.store.get_wind_down_reason()
            phase = "winding_down" if wind_down_reason else ("active" if cfg.enabled else "off")
            eff_interval = self._effective_interval(cfg, self._active_guard_mode)

            self._running_cycle = True
            if trigger_reason:
                self._current_activity = f"⚡ {trigger_reason}"
            elif wind_down_reason:
                self._current_activity = (
                    f"⏳ Mengawal {self._active_open_positions} posisi tersisa..."
                )
            elif self._active_guard_mode:
                self._current_activity = (
                    f"🛡️ Menganalisa M1/M5/M15 & mengawal {self._active_open_positions} posisi..."
                )
            else:
                self._current_activity = f"🔍 Menganalisa M1/M5/M15 peluang {display_name}..."
            await self._broadcast_state()

            ai_meta = None
            rv_sink: list[RuntimeVars] = []
            try:
                await self.sync_trade_journal()
                ctx = await build_context(
                    self._rt,
                    cfg=cfg,
                    tracks=self.position_tracks,
                    phase=phase,
                    wind_down_reason=wind_down_reason,
                    effective_interval_seconds=eff_interval,
                    trigger_reason=trigger_reason,
                    last_action_feedback=self._last_action_feedback,
                    runtime_vars_sink=rv_sink,
                )
                m5_ind = (ctx.get("indicators") or {}).get("M5") or {}
                q_ctx = ctx.get("quote") or {}
                liq_zones = ctx.get("liquidityZones") or []
                self._last_market_meta = {
                    "m5Trend": m5_ind.get("trendBias"),
                    "rvol": self._opt_float(m5_ind.get("rvol")),
                    "atr14": self._opt_float(m5_ind.get("atr14")),
                    "spreadUsd": self._opt_float(q_ctx.get("spreadUsd")),
                    "liquidityZones": liq_zones,
                }
                lock_price = float((quote.bid + quote.ask) / 2)
                lock_now_ts = (now or utc_now()).timestamp()
                if open_before:
                    self._locked_plans = []
                plan_lock_ctx = active_plan_lock_context(
                    self._locked_plans,
                    price=lock_price,
                    now_ts=lock_now_ts,
                    instrument=active_instrument,
                )
                if plan_lock_ctx:
                    ctx["activePlanLock"] = plan_lock_ctx
                cycle_rv = rv_sink[0] if rv_sink else None
                strategy_text: str | None = None
                if cycle_rv is not None:
                    try:
                        strategy_text = compile_strategy_prompt(self._rt, cycle_rv).text
                    except Exception as exc:
                        logger.warning("Strategy layer assembly failed: %s", exc)
                sys_prompt, user_payload = build_prompts(
                    ctx, cfg, runtime_vars=cycle_rv, strategy_prompt=strategy_text
                )
                attempt_error = None
                if role == ROLE_SESSION_GAMEPLAN:
                    user_payload = (
                        "TUGAS ROUTER: session_gameplan_and_flip. Susun gameplan sesi WIB yang "
                        "baru dibuka (bias, zona, invalidasi) atau flip bias bila struktur "
                        "berbalik.\n\n" + user_payload
                    )
                try:
                    # The role travels via ``_cycle_task_role`` so injected test doubles keep
                    # their two-argument signature.
                    self._cycle_task_role = role
                    ai_meta = await self._invoke_ai_detailed(sys_prompt, user_payload)
                except AIInvokeError as exc:
                    attempt_error = exc
                    raise
                finally:
                    if active_sid:
                        self._rt.store.record_autopilot_token_usage(
                            active_sid,
                            ai_meta.get("usage", {}) if ai_meta else {},
                            engine_type=(
                                ai_meta.get("engineType") if ai_meta else
                                attempt_error.engine if attempt_error else None
                            ),
                            model_name=(
                                ai_meta.get("modelName") if ai_meta else
                                attempt_error.model if attempt_error else None
                            ),
                        )
                self.desk.note_llm_call(role, ai_meta)
                provider_label = str(ai_meta.get("providerLabel") or "AI")
                raw_reply = str(ai_meta.get("content") or "")
                engine_type = ai_meta.get("engineType")
                model_name = ai_meta.get("modelName")
                latency_ms = ai_meta.get("latencyMs")
                if active_sid:
                    self._rt.store.update_autopilot_session_meta(
                        active_sid,
                        engine_type=engine_type,
                        model_name=model_name,
                        provider_label=provider_label,
                    )
                self._last_ai_fallback = bool(ai_meta.get("fallbackUsed"))
                if is_quota_reply(raw_reply):
                    raise AIInvokeError(
                        f"{provider_label}: {raw_reply.strip()[:400]}",
                        engine=engine_type,
                        model=model_name,
                        category="quota_exhausted",
                    )
                self._quota_notified = False
                analysis, actions, public_reason = parse_ai_cycle_response(raw_reply)
                cycle_strategy = extract_cycle_strategy(raw_reply)
                decision_meta = extract_cycle_decision_meta(raw_reply)
                self._last_decision_meta = decision_meta
                self._rt.store.append_audit(
                    "autopilot.decision_meta",
                    {
                        **decision_meta,
                        "taskRole": ai_meta.get("role") or role,
                        "routerModel": ai_meta.get("routerModel"),
                        "effort": ai_meta.get("effort"),
                        "fallbackUsed": ai_meta.get("fallbackUsed"),
                        "instrument": active_instrument,
                        "riskLimitsVersion": (
                            cycle_rv.risk_limits_version if cycle_rv is not None else None
                        ),
                    },
                )
                plan_visuals = extract_cycle_plan_visuals(
                    raw_reply, analysis, actions, instrument=active_instrument
                )
                plan_visuals, plan_lock_notes = apply_plan_lock(
                    plan_visuals,
                    self._locked_plans,
                    price=lock_price,
                    now_ts=lock_now_ts,
                    instrument=active_instrument,
                )
                live_quote_now = self._rt.market_data.latest_tick or quote
                open_mid = await adapter.list_positions(live_quote_now)
                live_pos_by_id = {p.id: p for p in open_mid}
                ctx_open_positions = ctx.get("openPositions") or []
                if open_mid:
                    live_ctx_positions = [
                        p for p in ctx_open_positions if p.get("id") in live_pos_by_id
                    ]
                    if not live_ctx_positions:
                        live_ctx_positions = ctx_open_positions
                else:
                    live_ctx_positions = []
                clamped_locks: dict[str, dict[str, Any]] = {}
                for lock_note in plan_lock_notes:
                    if lock_note.startswith("🔒 Plan Lock "):
                        for pv in plan_visuals:
                            pv_side = str(pv.get("side") or "").strip().lower()
                            if (
                                pv_side in ("buy", "sell")
                                and f"🔒 Plan Lock {pv_side.upper()}" in lock_note
                                and pv.get("locked") is True
                            ):
                                clamped_locks[pv_side] = dict(pv)
                try:
                    public_details = public_cycle_details(ctx, public_reason)
                except (ValueError, TypeError, KeyError, ArithmeticError):
                    logger.warning("Could not project Autopilot cycle details")
                    public_details = None
                analysis = reconcile_analysis_with_live_positions(
                    analysis, live_ctx_positions, instrument=active_instrument
                )
                self._last_cycle_price = quote.bid
                self._consecutive_errors = 0
                self._ai_timeout_streak = 0

                self.desk.set_plan_zone_from_visuals(plan_visuals if not open_mid else [])
                executed_actions: list[dict[str, object]] = []
                receipts: list[str] = [f"- {note}" for note in plan_lock_notes]
                router_model = ai_meta.get("routerModel") or model_name
                receipts.insert(
                    0,
                    f"- 🧭 Router AI: role `{ai_meta.get('role') or role}`"
                    + (f", model `{router_model}`" if router_model else "")
                    + (f", effort `{ai_meta.get('effort')}`" if ai_meta.get("effort") else "")
                    + (" (cadangan)" if ai_meta.get("fallbackUsed") else ""),
                )
                if open_before and not open_mid:
                    receipts.append(
                        "- ℹ️ Posisi aktif sudah tertutup selama proses analisa AI berlangsung."
                    )
                next_feedback: list[str] = []
                log_id = f"ap-{uuid.uuid4().hex[:12]}"
                before_pos_ids = {p.id for p in open_before}
                pending_cids_before = set(self._pending_cid_context.keys())
                pending_ords_before = set(self._pending_order_context.keys())
                atr_f = self._opt_float(m5_ind.get("atr14"))

                active_limits = self._rt.store.get_risk_limits(instrument=active_instrument)
                self._pending_partials = {}
                for raw_act in actions:
                    act_name = str(raw_act.get("action") or "").strip().lower()
                    if not act_name or act_name in ("hold", "wait", "none"):
                        continue
                    if not self._is_action_permitted(
                        act_name,
                        cfg,
                        wind_down_reason=wind_down_reason,
                        limits_allow_pending=pending_orders_allowed(
                            active_instrument, active_limits.allow_pending_orders
                        ),
                    ):
                        reason = "fase berhenti/limit" if wind_down_reason else "izin dinonaktifkan"
                        msg = f"Aksi `{act_name}` dilewati ({reason})."
                        receipts.append(f"- ⏭️ {msg}")
                        next_feedback.append(msg)
                        continue
                    eff_act, pre_note, pre_fb = self._preprocess_autopilot_action(
                        raw_act,
                        live_positions=open_mid,
                        live_quote=live_quote_now,
                        atr14=atr_f,
                        clamped_locks=clamped_locks,
                        instrument=active_instrument,
                    )
                    if pre_note:
                        receipts.append(pre_note)
                    if pre_fb:
                        next_feedback.append(pre_fb)
                    if eff_act is None:
                        continue
                    if act_name in _ENTRY_ACTIONS:
                        eff_act, entry_note = await self._desk_entry_check(eff_act, open_mid)
                        if entry_note:
                            receipts.append(entry_note)
                            next_feedback.append(entry_note)
                        if eff_act is None:
                            continue
                    executed_actions.append(dict(eff_act))
                    token = active_cycle_log_id.set(log_id)
                    try:
                        line = await self._rt.chat._run_single_trade_action(
                            eff_act, decision_quote=quote
                        )
                    except Exception as exc:
                        logger.warning("Autopilot action %s failed: %s", act_name, exc)
                        line = f"- ⚠️ Gagal `{act_name}`: {exc}"
                    finally:
                        active_cycle_log_id.reset(token)
                    receipts.append(line)
                    if "diblokir" in line or "Gagal" in line or "gagal" in line:
                        next_feedback.append(line)

                self._last_action_feedback = next_feedback[-4:]
                open_after = await adapter.list_positions(self._rt.market_data.latest_tick or quote)
                self._active_open_positions = len(open_after)
                self._active_guard_mode = len(open_after) > 0
                self._locked_plans = (
                    [dict(pv) for pv in plan_visuals]
                    if not open_after and wind_down_reason is None
                    else []
                )

                strategy_kind_map = {
                    "breakout": "breakout",
                    "trend_pullback": "pullback_bounce",
                    "reversal": "sweep_reversal",
                }
                rvol_f = self._opt_float(m5_ind.get("rvol"))
                spread_f = self._opt_float(q_ctx.get("spreadUsd"))
                m5_trend_val = m5_ind.get("trendBias")

                def _match_plan_meta(side_str: str) -> tuple[str | None, str | None]:
                    for pv in plan_visuals:
                        if str(pv.get("side") or "").lower() == side_str:
                            tag = str(pv.get("strategyTag") or pv.get("label") or "").strip()
                            kind_val = str(pv.get("kind") or "").strip() or None
                            return (tag[:32] if tag else cycle_strategy), kind_val
                    inferred_kind = (
                        strategy_kind_map.get(cycle_strategy) if cycle_strategy else None
                    )
                    return cycle_strategy, inferred_kind

                for pos in open_after:
                    if pos.id in before_pos_ids:
                        continue
                    partial = self._pending_partials.pop(pos.side, None)
                    if partial is not None:
                        self.desk.register_partial_plan(
                            pos.id,
                            tp1=float(partial["tp1"]),
                            close_volume=str(partial["closeVolume"]),
                            side=pos.side,
                            open_volume=str(pos.volume),
                        )
                    s_tag, p_kind = _match_plan_meta(pos.side)
                    had_liq = self._has_nearby_liquidity(
                        liq_zones,
                        entry_price=self._opt_float(pos.open_price),
                        stop_loss=self._opt_float(pos.stop_loss),
                        atr14=atr_f,
                        side=pos.side,
                        instrument=active_instrument,
                    )
                    self.capture_open_trade_context(
                        position_id=pos.id,
                        side=pos.side,
                        entry_price=pos.open_price,
                        stop_loss=pos.stop_loss,
                        take_profit=pos.take_profit,
                        spread_usd=spread_f,
                        entry_source="autopilot",
                        strategy_tag=s_tag,
                        plan_kind=p_kind,
                        m5_trend=m5_trend_val,
                        rvol=rvol_f,
                        atr14=atr_f,
                        had_nearby_liquidity=had_liq,
                        opened_at=pos.opened_at.isoformat(),
                        session_id=active_sid,
                        engine_type=engine_type,
                        model_name=model_name,
                        provider_label=provider_label,
                        cycle_log_id=log_id,
                        overwrite_existing=True,
                    )

                for cid_key in set(self._pending_cid_context.keys()) - pending_cids_before:
                    p_ctx = self._pending_cid_context[cid_key]
                    p_side = str(p_ctx.get("side") or "")
                    s_tag, p_kind = _match_plan_meta(p_side)
                    p_ctx["entrySource"] = "autopilot"
                    if s_tag:
                        p_ctx["strategyTag"] = s_tag
                    if p_kind:
                        p_ctx["planKind"] = p_kind
                    p_ctx["m5Trend"] = m5_trend_val
                    p_ctx["rvol"] = rvol_f
                    p_ctx["spreadUsd"] = spread_f
                    p_ctx["atr14"] = atr_f
                    p_ctx["sessionId"] = active_sid
                    p_ctx["engineType"] = engine_type
                    p_ctx["modelName"] = model_name
                    p_ctx["providerLabel"] = provider_label
                    p_ctx["cycleLogId"] = log_id
                    p_ctx["hadNearbyLiquidity"] = self._has_nearby_liquidity(
                        liq_zones,
                        entry_price=self._opt_float(p_ctx.get("entryPrice")),
                        stop_loss=self._opt_float(p_ctx.get("stopLoss")),
                        atr14=atr_f,
                        side=p_side or None,
                        instrument=active_instrument,
                    )

                for ord_key in set(self._pending_order_context.keys()) - pending_ords_before:
                    o_ctx = self._pending_order_context[ord_key]
                    o_side = str(o_ctx.get("side") or "")
                    s_tag, p_kind = _match_plan_meta(o_side)
                    o_ctx["entrySource"] = "autopilot"
                    if s_tag:
                        o_ctx["strategyTag"] = s_tag
                    if p_kind:
                        o_ctx["planKind"] = p_kind
                    o_ctx["m5Trend"] = m5_trend_val
                    o_ctx["rvol"] = rvol_f
                    o_ctx["spreadUsd"] = spread_f
                    o_ctx["atr14"] = atr_f
                    o_ctx["sessionId"] = active_sid
                    o_ctx["engineType"] = engine_type
                    o_ctx["modelName"] = model_name
                    o_ctx["providerLabel"] = provider_label
                    o_ctx["cycleLogId"] = log_id
                    o_ctx["hadNearbyLiquidity"] = self._has_nearby_liquidity(
                        liq_zones,
                        entry_price=self._opt_float(o_ctx.get("entryPrice")),
                        stop_loss=self._opt_float(o_ctx.get("stopLoss")),
                        atr14=atr_f,
                        side=o_side or None,
                        instrument=active_instrument,
                    )

                log_item = self._rt.store.record_autopilot_cycle(
                    instrument=active_instrument,
                    mode=adapter.mode,
                    provider_label=provider_label,
                    engine_type=engine_type,
                    model_name=model_name,
                    session_id=active_sid,
                    latency_ms=latency_ms,
                    status="ok",
                    price_bid=fmt_price(quote.bid, quote.point_digits),
                    price_ask=fmt_price(quote.ask, quote.point_digits),
                    analysis=analysis,
                    actions=executed_actions,
                    receipts=receipts,
                    plan_visuals=plan_visuals,
                    log_id=log_id,
                    public_details=public_details,
                    now=now,
                )
                self._last_ai_attempt = log_item
                self._arm_plans_from_cycle(
                    plan_visuals=plan_visuals,
                    cfg=cfg,
                    wind_down_reason=wind_down_reason,
                    open_positions_count=len(open_after),
                    cycle_number=log_item.cycle_number,
                    now_ts=(now or utc_now()).timestamp(),
                    session_id=active_sid,
                    engine_type=engine_type,
                    model_name=model_name,
                    provider_label=provider_label,
                    cycle_log_id=log_id,
                )

                await self.sync_trade_journal()

                # If winding down finished all open positions in this cycle, turn OFF now.
                if not force:
                    await self._evaluate_lifecycle_transitions(
                        self._rt.market_data.latest_tick or quote, open_after
                    )

                if receipts:
                    try:
                        acct = await adapter.get_account(self._rt.market_data.latest_tick)
                        await self._rt.broadcast_ws_event(
                            {
                                "type": "status",
                                "status": self._rt.get_status().model_dump(
                                    mode="json", by_alias=True
                                ),
                                "account": acct.model_dump(mode="json", by_alias=True),
                            }
                        )
                    except Exception as exc:
                        logger.debug("Post-autopilot status broadcast skipped: %s", exc)
                return log_item
            except Exception as exc:
                err_msg = str(exc).strip() or type(exc).__name__
                observed_at = now or utc_now()
                category = exc.category if isinstance(exc, AIInvokeError) else "cycle_error"
                quota_reset = None
                retry_at = None
                hold = isinstance(exc, AIInvokeError) and exc.hold_state
                if hold:
                    # Gateway holdState: no new entries, no error streak; the ratchet keeps running.
                    self.desk.note_llm_failure(role, exc)
                    err_msg = (
                        f"{err_msg}. Autopilot menahan entry baru; Python Ratchet tetap aktif"
                    )
                elif isinstance(exc, AIInvokeError) and category == "timeout":
                    remaining, cancelled = self._note_ai_timeout_for_armed_plans()
                    self.desk.note_llm_timeout(
                        role,
                        exc,
                        armed_plans=remaining,
                        cancelled_plans=cancelled,
                        timeout_streak=self._ai_timeout_streak,
                    )
                    self._consecutive_errors += 1
                elif isinstance(exc, AIInvokeError) and category in (
                    "quota_exhausted", "rate_limited",
                ):
                    quota_reset = exc.quota_reset(observed_at)
                    # Cap the wait so provider/model changes can recover from a long quota window.
                    requested_retry = quota_reset or observed_at + timedelta(minutes=5)
                    retry_at = min(
                        observed_at + timedelta(minutes=15),
                        max(observed_at + timedelta(seconds=30), requested_retry),
                    )
                    self._consecutive_errors = 0
                    if category == "quota_exhausted" and not self._quota_notified:
                        self._quota_notified = True
                        self.desk.emit(
                            "llm_all_failed",
                            severity="critical",
                            category="system_health",
                            reason=(
                                f"Kuota model AI untuk {role} habis. Tidak ada keputusan baru "
                                "dari AI; Python Ratchet tetap menjaga posisi terbuka."
                            ),
                            recheckAt=retry_at.isoformat(),
                            model=exc.model,
                        )
                else:
                    self._consecutive_errors += 1
                logger.warning(
                    "AI Autopilot cycle failed (%s): %s", category, err_msg
                )
                if self._consecutive_errors >= CONSECUTIVE_AI_ERRORS_PAUSE:
                    self._rt.store.set_autopilot_enabled(
                        False, reason="consecutive_ai_errors", wind_down_reason=None
                    )
                    if self._active_session_id:
                        self._rt.store.end_autopilot_session(
                            self._active_session_id,
                            end_reason="consecutive_ai_errors",
                        )
                    self._active_session_id = None
                    err_msg = (
                        f"Dijeda otomatis setelah {self._consecutive_errors}x error AI: {err_msg}"
                    )
                error_engine = exc.engine if isinstance(exc, AIInvokeError) else None
                error_model = exc.model if isinstance(exc, AIInvokeError) else None
                if ai_meta is not None:
                    error_engine = error_engine or ai_meta.get("engineType")
                    error_model = error_model or ai_meta.get("modelName")
                log_item = self._rt.store.record_autopilot_cycle(
                    instrument=active_instrument,
                    mode=adapter.mode,
                    provider_label=error_engine or "error",
                    engine_type=error_engine or "error",
                    model_name=error_model,
                    error_category=category,
                    quota_reset_at=quota_reset,
                    retry_at=retry_at,
                    session_id=active_sid,
                    status="error",
                    price_bid=fmt_price(quote.bid, quote.point_digits),
                    price_ask=fmt_price(quote.ask, quote.point_digits),
                    analysis=f"Siklus AI gagal: {err_msg}",
                    actions=[],
                    receipts=[],
                    error=err_msg,
                    now=observed_at,
                )
                self._last_ai_attempt = log_item
                return log_item
            finally:
                self._running_cycle = False
                self._current_activity = None
                await self._broadcast_state()
