"""Minimal fail-closed safety belt (non-bypassable by AI/MCP or callers).

Strategy (SL distance, spread filter, TP, BE / SL+ trailing) is the AI's decision. The guard only
blocks catastrophic mistakes: kill switch, stale/missing quote, missing or wrong-side Stop Loss,
lot above the owner cap, open-position cap, daily USD loss cap (new entries only) and
insufficient free margin. Every decision is recorded in the hash-chained audit ledger.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

from app.domain import (
    ZERO,
    InstrumentSpec,
    TickSnapshot,
    compute_hedged_used_margin,
    fmt_spread_cost_usd,
    parse_decimal,
)
from app.instruments import (
    evaluate_market_hours,
    get_instrument_profile,
    is_gold_variant,
    normalize_instrument,
)
from app.ledger.store import TradingStore
from app.risk.halt import DualKillSwitch
from app.risk.limits_version import describe_risk_limits, effective_max_total_lots, limit_off
from app.risk.sizing import SlotPosition, check_slots
from app.schemas.trading import (
    TradingAccount,
    TradingOrder,
    TradingPosition,
    TradingRiskLimits,
    TradingSide,
)

MIN_FIB_RR_RATIO = Decimal("1.618")
RISK_ROUNDING_EPSILON_USD = Decimal("0.0001")
MANUAL_SOURCE = "manual"
AI_ORDER_SOURCES: tuple[str, ...] = ("ai_agent", "autopilot", "bot", "mcp")
# Entries that belong to the AI_AUTOPILOT origin and obey the desk state machine.
AUTOPILOT_ENTRY_SOURCES: tuple[str, ...] = ("ai_agent", "autopilot", "bot")
# Deterministic Python bots (app.pybots): held to the strict automated-entry checks (SL floor,
# risk slots + open-position cap, daily risk budget) but not to the AI-only Fibonacci R:R floor
# or the autopilot desk state machine; each bot has its own sub-limits and R:R rule.
PYTHON_BOT_SOURCES: tuple[str, ...] = ("python_bot",)


def account_units_per_usd(account: TradingAccount) -> Decimal | None:
    if account.currency == "USD":
        return Decimal(1)
    if account.account_units_per_usd is None:
        return None
    rate = parse_decimal(account.account_units_per_usd, name="accountUnitsPerUsd")
    return rate if rate > ZERO else None


def compute_daily_loss_usd(account: TradingAccount) -> Decimal:
    """Today's net loss in USD (realized + floating); 0 when the day is net positive."""
    if account.realized_pnl_today is None:
        return ZERO
    realized = parse_decimal(account.realized_pnl_today, name="realizedPnlToday")
    floating = parse_decimal(account.floating_pnl, name="floatingPnl")
    net = realized + floating
    rate = account_units_per_usd(account)
    return -net / rate if net < ZERO and rate is not None else ZERO


def equity_pct_reason(
    account: TradingAccount, rate: Decimal | None, risk_usd: Decimal, pct: str
) -> str | None:
    """Rejection reason for maxRiskPctOfEquity; no equity or no rate means no entry."""
    limit_pct = parse_decimal(pct, name="maxRiskPctOfEquity")
    equity = parse_decimal(account.equity, name="equity")
    if rate is None or equity <= ZERO:
        return "EQUITY_UNAVAILABLE_FOR_RISK_PCT"
    cap = equity / rate * limit_pct / Decimal(100)
    if risk_usd > cap + RISK_ROUNDING_EPSILON_USD:
        return f"ENTRY_STOP_RISK_EXCEEDS_EQUITY_PCT:${risk_usd:.2f}>${cap:.2f}"
    return None


def _positive_price(raw: str | None) -> Decimal | None:
    try:
        val = parse_decimal(raw) if raw else None
    except ValueError:
        return None
    return val if val is not None and val > ZERO else None


def _resolve_item_contract_size(
    item_instrument: str | None,
    *,
    active_instrument: str | None,
    default_contract_size: Decimal,
    account_type: str = "standard",
    at_price: Decimal | None = None,
) -> Decimal:
    if active_instrument and item_instrument:
        if normalize_instrument(item_instrument) != normalize_instrument(active_instrument):
            # Convert a non-USD quote (e.g. USDJPY) at the item's own price, so the risk is right
            # even before a live quote for that instrument has arrived after startup.
            prof = get_instrument_profile(item_instrument)
            return prof.in_usd(prof.effective_lot_size(account_type), at=at_price)
    return default_contract_size


def compute_committed_risk_usd(
    *,
    open_positions: Sequence[TradingPosition] | None = None,
    pending_orders: Sequence[TradingOrder] | None = None,
    contract_size: Decimal,
    account_rate: Decimal = Decimal(1),
    exclude_order_id: str | None = None,
    active_instrument: str | None = None,
    account_type: str = "standard",
) -> Decimal:
    """Additional worst-case USD loss from existing open positions + active pending orders.

    Open position floating PnL is already reflected in `compute_daily_loss_usd`, so we only
    add the remaining downside from current floating PnL down to the position's Stop Loss.
    Pending limit/stop orders contribute their full planned entry-to-SL risk.
    """
    total = ZERO
    if open_positions:
        for pos in open_positions:
            if not pos.stop_loss:
                continue
            try:
                vol = parse_decimal(pos.volume)
                entry = parse_decimal(pos.open_price)
                sl = parse_decimal(pos.stop_loss)
                floating = parse_decimal(pos.floating_pnl) / account_rate
                if vol <= ZERO:
                    continue
                pos_cs = _resolve_item_contract_size(
                    pos.instrument,
                    active_instrument=active_instrument,
                    default_contract_size=contract_size,
                    account_type=account_type,
                    at_price=_positive_price(getattr(pos, "current_price", None)) or entry,
                )
                sl_pnl = (
                    (sl - entry) * vol * pos_cs
                    if pos.side == "buy"
                    else (entry - sl) * vol * pos_cs
                )
                additional_downside = floating - sl_pnl
                if additional_downside > ZERO:
                    total += additional_downside
            except ValueError:
                continue

    if pending_orders:
        for order in pending_orders:
            if exclude_order_id and order.id == exclude_order_id:
                continue
            if order.order_type not in ("limit", "stop"):
                continue
            if order.state not in ("pending_new", "placed"):
                continue
            if not order.price or not order.stop_loss or not order.volume:
                continue
            try:
                vol = parse_decimal(order.volume)
                entry = parse_decimal(order.price)
                sl = parse_decimal(order.stop_loss)
                if vol <= ZERO:
                    continue
                ord_cs = _resolve_item_contract_size(
                    order.instrument,
                    active_instrument=active_instrument,
                    default_contract_size=contract_size,
                    account_type=account_type,
                    at_price=entry,
                )
                total += abs(entry - sl) * vol * ord_cs
            except ValueError:
                continue

    return total


def compute_remaining_daily_risk_budget_usd(
    account: TradingAccount,
    max_daily_loss_usd: Decimal,
    *,
    open_positions: Sequence[TradingPosition] | None = None,
    pending_orders: Sequence[TradingOrder] | None = None,
    contract_size: Decimal,
    exclude_order_id: str | None = None,
    active_instrument: str | None = None,
) -> tuple[Decimal, Decimal]:
    """Return (effective_committed_downside_usd, remaining_daily_loss_budget_usd).

    Uses true worst-case daily net PnL = realized_today + floating_now - downside_to_all_SLs.
    Profitable SL+ positions and realized intraday gains offset downside instead of falsely
    consuming the remaining daily loss cap, while capping remaining budget at max_daily_loss_usd.
    """
    rate = account_units_per_usd(account)
    if max_daily_loss_usd <= ZERO or rate is None or account.realized_pnl_today is None:
        return ZERO, ZERO
    realized = parse_decimal(account.realized_pnl_today, name="realizedPnlToday") / rate
    floating = parse_decimal(account.floating_pnl, name="floatingPnl") / rate
    raw_downside = compute_committed_risk_usd(
        open_positions=open_positions,
        pending_orders=pending_orders,
        contract_size=contract_size,
        account_rate=rate,
        exclude_order_id=exclude_order_id,
        active_instrument=active_instrument,
        account_type=account.account_type,
    )
    current_day_loss = compute_daily_loss_usd(account)
    worst_net_pnl = realized + floating - raw_downside
    worst_day_loss = -worst_net_pnl if worst_net_pnl < ZERO else ZERO
    effective_committed = max(ZERO, worst_day_loss - current_day_loss)
    remaining = max(ZERO, max_daily_loss_usd - worst_day_loss)
    return effective_committed, remaining


@dataclass(frozen=True, slots=True)
class RiskEvaluationInput:
    instrument: str
    side: TradingSide
    volume: str
    stop_loss: str | None
    take_profit: str | None = None
    entry_price: str | None = None  # None = market order (uses live Bid/Ask)
    source: str = "manual"  # "manual" | "bot" | "pending_order" | "ai_agent"
    order_type: str | None = None  # "market" | "limit" | "stop"
    expected_entry_price: str | None = None  # Decision-time quote for drift check on market orders
    max_drift_usd: Decimal | None = None  # Fallback drift cap when max_entry_drift_usd unset
    hmr_active: bool = False  # Exness Higher Margin Requirements (caps leverage at 1:200)


@dataclass(frozen=True, slots=True)
class RiskDecision:
    allowed: bool
    reasons: list[str] = field(default_factory=list)
    checked_rules: list[str] = field(default_factory=list)
    risk_limits_version: str | None = None
    risk_limits_snapshot: dict[str, Any] | None = None


ACTIVE_PENDING_STATES: tuple[str, ...] = ("pending_new", "placed")


def pending_not_allowed_reason(symbol: str, *, gold: bool) -> str:
    """Indonesian rejection for a pending/limit order the guard refuses."""
    if gold:
        return (
            f"PENDING_NOT_ALLOWED:Pending/limit order dilarang untuk varian gold {symbol}. "
            "Pakai market order setelah setup terkonfirmasi candle close."
        )
    return (
        f"PENDING_NOT_ALLOWED:Pending/limit order tidak diizinkan untuk {symbol} "
        "(allowPendingOrders = false). Pakai market order."
    )


def compute_instrument_exposure_lots(
    instrument: str,
    *,
    open_positions: Sequence[TradingPosition] | None = None,
    pending_orders: Sequence[TradingOrder] | None = None,
) -> Decimal:
    """Total lots already committed on ``instrument``: open positions + resting entry orders."""
    canon = normalize_instrument(instrument)
    total = ZERO
    for pos in open_positions or ():
        if normalize_instrument(pos.instrument) != canon:
            continue
        try:
            total += abs(parse_decimal(pos.volume))
        except ValueError:
            continue
    for order in pending_orders or ():
        if order.order_type not in ("limit", "stop") or order.state not in ACTIVE_PENDING_STATES:
            continue
        if order.position_id:
            continue  # protective SL/TP order attached to an existing position
        if normalize_instrument(order.instrument) != canon or not order.volume:
            continue
        try:
            total += abs(parse_decimal(order.volume))
        except ValueError:
            continue
    return total


class HardRiskGuard:
    """Deterministic fail-closed order guard for XAU/USD."""

    def __init__(
        self,
        store: TradingStore,
        kill_switch: DualKillSwitch,
        instrument_spec: InstrumentSpec | None = None,
    ) -> None:
        self._store = store
        self._kill_switch = kill_switch
        self._spec = instrument_spec or InstrumentSpec()
        # Desk state-machine gate (``AutopilotDesk.entry_block_reason``), wired by the runtime.
        self.entry_gate: Callable[[], str | None] | None = None

    def validate_sl_tp(
        self,
        *,
        side: TradingSide,
        ref_price: Decimal,
        stop_loss: str | None,
        take_profit: str | None = None,
        source: str = "sltp_modify",
        ref_label: str = "current_price",
        existing_stop_loss: str | None = None,
        tighten_only: bool = False,
        record_audit: bool = True,
        require_stop_loss: bool = True,
    ) -> RiskDecision:
        """Validate Stop Loss (correct side, optional tighten-only) and Take Profit. Only a manual
        position may go without a Stop Loss (``require_stop_loss=False``)."""
        reasons: list[str] = []
        checked = ["kill_switch", "mandatory_stop_loss", "take_profit_direction"]

        halt = self._kill_switch.status()
        if halt.active:
            reasons.append(f"HALT_ACTIVE:{halt.reason or 'kill_switch'}")

        if stop_loss is None or not str(stop_loss).strip():
            if require_stop_loss:
                reasons.append("STOP_LOSS_REQUIRED")
        else:
            try:
                sl = parse_decimal(stop_loss, name="stopLoss")
                if sl <= ZERO:
                    reasons.append("INVALID_STOP_LOSS:non_positive")
                elif side == "buy" and sl >= ref_price:
                    reasons.append(f"INVALID_STOP_LOSS:buy_sl_must_be_below_{ref_label}")
                elif side == "sell" and sl <= ref_price:
                    reasons.append(f"INVALID_STOP_LOSS:sell_sl_must_be_above_{ref_label}")
                elif tighten_only and existing_stop_loss and str(existing_stop_loss).strip():
                    checked.append("sl_tighten_only")
                    prev_sl = parse_decimal(existing_stop_loss, name="existingStopLoss")
                    if side == "buy" and sl < prev_sl:
                        reasons.append(
                            f"SL_WIDENING_BLOCKED:buy_sl_{sl}_below_existing_{prev_sl}"
                        )
                    elif side == "sell" and sl > prev_sl:
                        reasons.append(
                            f"SL_WIDENING_BLOCKED:sell_sl_{sl}_above_existing_{prev_sl}"
                        )
            except ValueError:
                reasons.append("INVALID_STOP_LOSS:unparseable")

        if take_profit is not None and str(take_profit).strip():
            try:
                tp = parse_decimal(take_profit, name="takeProfit")
                if tp <= ZERO:
                    reasons.append("INVALID_TAKE_PROFIT:non_positive")
                elif side == "buy" and tp <= ref_price:
                    reasons.append(f"INVALID_TAKE_PROFIT:buy_tp_must_be_above_{ref_label}")
                elif side == "sell" and tp >= ref_price:
                    reasons.append(f"INVALID_TAKE_PROFIT:sell_tp_must_be_below_{ref_label}")
            except ValueError:
                reasons.append("INVALID_TAKE_PROFIT:unparseable")

        decision = RiskDecision(
            allowed=len(reasons) == 0,
            reasons=reasons,
            checked_rules=checked,
        )
        if record_audit:
            self._store.append_audit(
                "risk_guard.sltp_evaluated",
                {
                    "source": source,
                    "side": side,
                    "refPrice": str(ref_price),
                    "stopLoss": stop_loss,
                    "takeProfit": take_profit,
                    "allowed": decision.allowed,
                    "reasons": decision.reasons,
                },
            )
        return decision

    def evaluate(
        self,
        req: RiskEvaluationInput,
        *,
        account: TradingAccount,
        quote: TickSnapshot | None,
        open_positions: Sequence[TradingPosition] | None = None,
        pending_orders: Sequence[TradingOrder] | None = None,
        limits: TradingRiskLimits | None = None,
        now: datetime | None = None,
        record_audit: bool = True,
        instrument_spec: InstrumentSpec | None = None,
        enforce_market_hours: bool = False,
    ) -> RiskDecision:
        spec = instrument_spec or self._spec
        inst_profile = get_instrument_profile(spec.instrument)
        lim = limits or self._store.get_risk_limits(instrument=inst_profile.symbol)
        # The user's own orders: no cap on how many or when, a Stop Loss is their choice. What
        # stays is the kill switch, the quote, the broker's volume rules, the lot and risk per
        # trade, and the margin.
        manual = req.source == MANUAL_SOURCE
        reasons: list[str] = []
        checked: list[str] = []

        # 1. Dual Kill Switch (filesystem /data/HALT OR database halt_active)
        checked.append("kill_switch")
        halt = self._kill_switch.status()
        if halt.active:
            reasons.append(f"HALT_ACTIVE:{halt.reason or 'kill_switch'}")

        if enforce_market_hours:
            checked.append("market_hours")
            mh = evaluate_market_hours(inst_profile.symbol, now=now)
            if not mh.is_open:
                reasons.append(f"MARKET_CLOSED:{mh.status}:{mh.instrument}")

        if req.order_type in ("limit", "stop") and not manual:
            # Gold variants are market-only for bots and AI; other instruments follow the
            # owner's per-instrument allowPendingOrders switch.
            checked.append("pending_orders_allowed")
            symbol_label = (req.instrument or spec.instrument or inst_profile.symbol).strip()
            gold = any(
                is_gold_variant(sym)
                for sym in (req.instrument, spec.instrument, inst_profile.symbol)
                if sym
            )
            if gold or not lim.allow_pending_orders:
                reasons.append(pending_not_allowed_reason(symbol_label, gold=gold))

        # 2. Quote presence, integrity, freshness, and dual spread caps (fail-closed)
        checked.append("quote_freshness")
        if quote is None:
            reasons.append("MISSING_QUOTE")
        else:
            if not quote.bid.is_finite() or not quote.ask.is_finite() or quote.bid <= ZERO:
                reasons.append("INVALID_QUOTE_PRICES")
            elif quote.ask < quote.bid:
                reasons.append("INVERTED_QUOTE_SPREAD")
            if quote.is_stale(lim.max_quote_age_ms, now=now):
                reasons.append(f"STALE_QUOTE:age_ms={quote.age_ms(now)}>{lim.max_quote_age_ms}")
            # Optional engine-enforced spread price delta cap (in native quote price units)
            max_sp_str = lim.max_spread_price or lim.max_spread_usd
            spread_off = limit_off(lim, "spread")
            if not spread_off and max_sp_str and str(max_sp_str).strip():
                checked.append("max_spread")
                try:
                    max_sp = parse_decimal(max_sp_str, name="maxSpreadPrice")
                    if max_sp > ZERO and quote.spread_price > max_sp:
                        reasons.append(
                            f"SPREAD_TOO_WIDE:"
                            f"{inst_profile.format_quote_amount(quote.spread_price)}"
                            f">{inst_profile.format_quote_amount(max_sp)}"
                        )
                except ValueError:
                    pass
            # Optional engine-enforced actual USD spread cost cap
            # (`spreadPrice * lot * contractSize`). It grows with the lot, so for an order by hand
            # it would be a second lot limit, one that no screen shows.
            if (
                not manual
                and not spread_off
                and lim.max_spread_cost_usd
                and str(lim.max_spread_cost_usd).strip()
            ):
                checked.append("max_spread_cost")
                try:
                    max_sp_cost = parse_decimal(
                        lim.max_spread_cost_usd, name="maxSpreadCostUsd"
                    )
                    if max_sp_cost > ZERO:
                        try:
                            parsed_vol = parse_decimal(req.volume, name="volume")
                            ref_vol = (
                                parsed_vol if parsed_vol > ZERO else inst_profile.volume_min
                            )
                        except ValueError:
                            ref_vol = inst_profile.volume_min
                        actual_sp_cost = quote.spread_price * ref_vol * spec.contract_size
                        if actual_sp_cost > max_sp_cost:
                            reasons.append(
                                f"SPREAD_COST_TOO_HIGH:"
                                f"${fmt_spread_cost_usd(actual_sp_cost)}>${max_sp_cost:.2f}"
                            )
                except ValueError:
                    pass

        # 3. Lot size & volume step validation
        checked.append("lot_limit")
        vol: Decimal | None = None
        eff_vol_min = max(spec.volume_min, inst_profile.volume_min)
        try:
            vol = parse_decimal(req.volume, name="volume")
            max_lot = parse_decimal(lim.max_lot_per_trade, name="maxLotPerTrade")
            if vol <= ZERO:
                reasons.append("INVALID_VOLUME:non_positive")
            elif vol < eff_vol_min:
                reasons.append(f"VOLUME_TOO_SMALL:{vol}<{eff_vol_min}")
            elif vol > max_lot and not limit_off(lim, "lotPerTrade"):
                reasons.append(f"LOT_LIMIT_EXCEEDED:{vol}>{max_lot}")
            elif spec.volume_max > ZERO and vol > spec.volume_max:
                # Exness docs (InstrumentVolumeString): volume <= volume_max (5002).
                reasons.append(f"VOLUME_TOO_LARGE:{vol}>{spec.volume_max}")
            elif spec.volume_step > ZERO and (
                (vol % spec.volume_step) != ZERO
                or ((vol - spec.volume_min) % spec.volume_step) != ZERO
            ):
                # Exness docs (InstrumentConditionResponse.volume_step): valid volumes align to
                # the step FROM volume_min, i.e. (volume - volume_min) % volume_step == 0 (5003).
                reasons.append(f"INVALID_VOLUME_STEP:{vol}%{spec.volume_step}!=0")
        except ValueError:
            reasons.append("INVALID_VOLUME:unparseable")

        # Parse optional explicit entry_price safely + pending order directional check
        explicit_entry: Decimal | None = None
        if req.entry_price is not None:
            try:
                explicit_entry = parse_decimal(req.entry_price, name="entryPrice")
                if explicit_entry <= ZERO:
                    reasons.append("INVALID_ENTRY_PRICE:non_positive")
                    explicit_entry = None
            except ValueError:
                reasons.append("INVALID_ENTRY_PRICE:unparseable")

        if explicit_entry is not None and quote is not None and req.order_type in ("limit", "stop"):
            checked.append("pending_price_direction")
            if req.order_type == "limit":
                if req.side == "buy" and explicit_entry >= quote.ask:
                    reasons.append(
                        f"INVALID_PENDING_PRICE:buy_limit_{explicit_entry}_must_be_below_ask_{quote.ask}"
                    )
                elif req.side == "sell" and explicit_entry <= quote.bid:
                    reasons.append(
                        f"INVALID_PENDING_PRICE:sell_limit_{explicit_entry}_must_be_above_bid_{quote.bid}"
                    )
            elif req.order_type == "stop":
                if req.side == "buy" and explicit_entry <= quote.ask:
                    reasons.append(
                        f"INVALID_PENDING_PRICE:buy_stop_{explicit_entry}_must_be_above_ask_{quote.ask}"
                    )
                elif req.side == "sell" and explicit_entry >= quote.bid:
                    reasons.append(
                        f"INVALID_PENDING_PRICE:sell_stop_{explicit_entry}_must_be_below_bid_{quote.bid}"
                    )

        # Directional quote drift protection between decision and execution time (market orders).
        # Block chasing adverse moves (higher for BUY, lower for SELL), while allowing favorable
        # price discounts as long as SL remains valid on the correct side (checked below).
        if explicit_entry is None and quote is not None and req.expected_entry_price:
            eff_max_drift: Decimal | None = req.max_drift_usd
            max_drift_str = lim.max_entry_drift_price or lim.max_entry_drift_usd
            if max_drift_str and str(max_drift_str).strip():
                try:
                    parsed_drift = parse_decimal(max_drift_str, name="maxEntryDriftPrice")
                    if parsed_drift > ZERO:
                        eff_max_drift = parsed_drift
                except ValueError:
                    pass
            if eff_max_drift is not None and eff_max_drift > ZERO:
                checked.append("entry_price_drift")
                try:
                    exp_p = parse_decimal(req.expected_entry_price, name="expectedEntryPrice")
                    live_p = quote.ask if req.side == "buy" else quote.bid
                    adverse_drift = (live_p - exp_p) if req.side == "buy" else (exp_p - live_p)
                    if adverse_drift > eff_max_drift:
                        reasons.append(
                            f"ENTRY_PRICE_DRIFT_EXCEEDED:"
                            f"drift={inst_profile.format_quote_amount(adverse_drift)}"
                            f">max={inst_profile.format_quote_amount(eff_max_drift)}"
                        )
                except ValueError:
                    pass

        # 3b. Aggregate lot cap: open positions + resting entry orders of this instrument plus
        # this order. A second 0.01 order cannot slip past a 0.01 cap. Only holds bots and AI.
        if (
            vol is not None and vol > ZERO and not manual and not limit_off(lim, "totalLots")
        ):
            checked.append("total_lot_limit")
            try:
                max_total = parse_decimal(
                    effective_max_total_lots(lim, inst_profile.symbol), name="maxTotalLots"
                )
                exposure = compute_instrument_exposure_lots(
                    inst_profile.symbol,
                    open_positions=open_positions,
                    pending_orders=pending_orders,
                )
                if max_total > ZERO and exposure + vol > max_total:
                    reasons.append(
                        f"TOTAL_LOT_LIMIT_EXCEEDED:{exposure + vol}>{max_total}"
                        f" (terbuka+pending {exposure} lot)"
                    )
            except ValueError:
                reasons.append("INVALID_MAX_TOTAL_LOTS")

        stop_distance: Decimal | None = None
        valid_sl = False
        # 4. Mandatory Stop Loss (bots and AI) + directional check
        checked.append("mandatory_stop_loss")
        if req.stop_loss is None or not str(req.stop_loss).strip():
            if not manual:
                reasons.append("STOP_LOSS_REQUIRED")
        else:
            try:
                sl = parse_decimal(req.stop_loss, name="stopLoss")
                if sl <= ZERO:
                    reasons.append("INVALID_STOP_LOSS:non_positive")
                elif quote is not None or explicit_entry is not None:
                    ref_price = (
                        explicit_entry
                        if explicit_entry is not None
                        else (quote.ask if req.side == "buy" else quote.bid)  # type: ignore[union-attr]
                    )
                    stop_distance = abs(ref_price - sl)
                    sl_wrong_side = False
                    if explicit_entry is not None:
                        if req.side == "buy" and sl >= explicit_entry:
                            reasons.append("INVALID_STOP_LOSS:buy_sl_must_be_below_entry")
                            sl_wrong_side = True
                        elif req.side == "sell" and sl <= explicit_entry:
                            reasons.append("INVALID_STOP_LOSS:sell_sl_must_be_above_entry")
                            sl_wrong_side = True
                    elif quote is not None:
                        if req.side == "buy":
                            if sl >= quote.ask:
                                reasons.append("INVALID_STOP_LOSS:buy_sl_must_be_below_entry")
                                sl_wrong_side = True
                            elif sl >= quote.bid:
                                reasons.append("INVALID_STOP_LOSS:buy_sl_must_be_below_bid")
                                sl_wrong_side = True
                        elif req.side == "sell":
                            if sl <= quote.bid:
                                reasons.append("INVALID_STOP_LOSS:sell_sl_must_be_above_entry")
                                sl_wrong_side = True
                            elif sl <= quote.ask:
                                reasons.append("INVALID_STOP_LOSS:sell_sl_must_be_above_ask")
                                sl_wrong_side = True
                    if not sl_wrong_side:
                        if stop_distance > ZERO:
                            valid_sl = True
                        if req.source in AI_ORDER_SOURCES or req.source in PYTHON_BOT_SOURCES:
                            min_sl_floor = (
                                max(inst_profile.min_sl_floor, quote.spread_price)
                                if quote is not None
                                else inst_profile.min_sl_floor
                            )
                            if stop_distance <= min_sl_floor:
                                reasons.append(
                                    f"STOP_LOSS_TOO_CLOSE_TO_ENTRY:"
                                    f"{inst_profile.format_quote_amount(stop_distance)}"
                                    f"<={inst_profile.format_quote_amount(min_sl_floor)}"
                                )
            except ValueError:
                reasons.append("INVALID_STOP_LOSS:unparseable")

        # 6. Optional Take Profit directional sanity check + AI Fibonacci R:R floor
        checked.append("take_profit_direction")
        valid_tp = False
        tp_dec: Decimal | None = None
        tp_ref_price: Decimal | None = None
        if req.take_profit is not None and str(req.take_profit).strip():
            try:
                tp = parse_decimal(req.take_profit, name="takeProfit")
                if tp <= ZERO:
                    reasons.append("INVALID_TAKE_PROFIT:non_positive")
                elif quote is not None or explicit_entry is not None:
                    ref_price = (
                        explicit_entry
                        if explicit_entry is not None
                        else (quote.ask if req.side == "buy" else quote.bid)  # type: ignore[union-attr]
                    )
                    tp_wrong_side = False
                    if req.side == "buy" and tp <= ref_price:
                        reasons.append("INVALID_TAKE_PROFIT:buy_tp_must_be_above_entry")
                        tp_wrong_side = True
                    if req.side == "sell" and tp >= ref_price:
                        reasons.append("INVALID_TAKE_PROFIT:sell_tp_must_be_below_entry")
                        tp_wrong_side = True
                    if not tp_wrong_side:
                        valid_tp = True
                        tp_dec = tp
                        tp_ref_price = ref_price
            except ValueError:
                reasons.append("INVALID_TAKE_PROFIT:unparseable")

        if (
            req.source in AI_ORDER_SOURCES
            and valid_sl
            and valid_tp
            and stop_distance is not None
            and stop_distance > ZERO
            and tp_dec is not None
            and tp_ref_price is not None
        ):
            checked.append("fibonacci_risk_reward_ratio")
            reward_distance = abs(tp_dec - tp_ref_price)
            if reward_distance < stop_distance * MIN_FIB_RR_RATIO:
                rr = reward_distance / stop_distance
                reasons.append(f"INSUFFICIENT_RISK_REWARD_RATIO:rr={rr:.2f}<1.618")

        # 7. Slots: risk positions (SL not yet at true BE) vs all open positions. AI entries use
        # the slot rule instead of maxOpenPositions; manual entries have no cap.
        is_python_bot = req.source in PYTHON_BOT_SOURCES
        is_ai_entry = req.source in AI_ORDER_SOURCES or is_python_bot
        if (
            open_positions is not None
            and not manual
            and not limit_off(lim, "openPositions")
        ):
            checked.append("risk_slots")
            spread_cost = float(quote.spread_price) if quote is not None else 0.0
            quote_canon = normalize_instrument(quote.instrument) if quote is not None else ""
            slot_items = [
                SlotPosition(
                    side=p.side,
                    entry=float(parse_decimal(p.open_price)),
                    sl=float(parse_decimal(p.stop_loss)) if p.stop_loss else None,
                    volume=float(parse_decimal(p.volume)),
                    cost_price=(
                        spread_cost
                        if quote_canon and normalize_instrument(p.instrument) == quote_canon
                        else 0.0
                    ),
                )
                for p in open_positions
            ]
            # Resting entry orders are risk exposure until they fill and get locked.
            slot_items.extend(
                SlotPosition(
                    side=o.side,
                    entry=float(parse_decimal(o.price)),
                    sl=None,
                    volume=float(parse_decimal(o.volume)) if o.volume else 0.0,
                )
                for o in pending_orders or ()
                if o.order_type in ("limit", "stop")
                and o.state in ACTIVE_PENDING_STATES
                and o.side in ("buy", "sell")
                and o.price
            )
            slots = check_slots(
                slot_items,
                max_risk_positions=(
                    lim.max_risk_positions if is_ai_entry else lim.max_total_positions
                ),
                max_total_positions=lim.max_total_positions,
            )
            if not slots.allowed:
                reasons.append(f"SLOT_LIMIT_REACHED:{slots.reason_id}:{slots.reason}")
        if (
            not manual
            and not limit_off(lim, "openPositions")
            and (not is_ai_entry or is_python_bot or open_positions is None)
        ):
            checked.append("max_open_positions")
            if account.open_positions_count >= lim.max_open_positions:
                reasons.append(
                    f"MAX_OPEN_POSITIONS_REACHED:"
                    f"{account.open_positions_count}>={lim.max_open_positions}"
                )

        # 7b. Autopilot desk state machine (cooldown, self audit, day halt, models failed)
        if req.source in AUTOPILOT_ENTRY_SOURCES and self.entry_gate is not None:
            checked.append("autopilot_state_machine")
            block = self.entry_gate()
            if block:
                reasons.append(f"AUTOPILOT_ENTRY_BLOCKED:{block}")

        # 8. Daily USD loss cap (bots and AI) & per-trade SL risk cap (blocks NEW entries only)
        checked.append("max_daily_loss")
        max_loss = parse_decimal(lim.max_daily_loss_usd, name="maxDailyLossUsd")
        day_loss = compute_daily_loss_usd(account)
        rate = account_units_per_usd(account)
        if rate is None:
            reasons.append(f"ACCOUNT_CURRENCY_CONVERSION_UNAVAILABLE:{account.currency}")
        elif manual:
            pass
        elif max_loss > ZERO and account.realized_pnl_today is None:
            reasons.append("DAILY_PNL_UNAVAILABLE")
        elif max_loss > ZERO and day_loss >= max_loss:
            reasons.append(f"DAILY_LOSS_LIMIT_REACHED:${day_loss:.2f}>=${max_loss:.2f}")

        if stop_distance is not None and vol is not None and vol > ZERO:
            risk_usd = stop_distance * vol * spec.contract_size
            if lim.max_risk_per_trade_usd and str(lim.max_risk_per_trade_usd).strip():
                checked.append("max_risk_per_trade")
                try:
                    max_trade_risk = parse_decimal(
                        lim.max_risk_per_trade_usd, name="maxRiskPerTradeUsd"
                    )
                    if (
                        max_trade_risk > ZERO
                        and risk_usd > max_trade_risk + RISK_ROUNDING_EPSILON_USD
                    ):
                        reasons.append(
                            f"ENTRY_STOP_RISK_EXCEEDS_PER_TRADE_CAP:${risk_usd:.2f}>${max_trade_risk:.2f}"
                        )
                except ValueError:
                    pass

            if lim.max_risk_pct_of_equity:
                checked.append("max_risk_pct_of_equity")
                over = equity_pct_reason(account, rate, risk_usd, lim.max_risk_pct_of_equity)
                if over:
                    reasons.append(over)

            if (
                max_loss > ZERO and rate is not None and account.realized_pnl_today is not None
                and (req.source in AI_ORDER_SOURCES or is_python_bot)
            ):
                checked.append("entry_stop_risk_budget")
                _, remaining = compute_remaining_daily_risk_budget_usd(
                    account,
                    max_loss,
                    open_positions=open_positions,
                    pending_orders=pending_orders,
                    contract_size=spec.contract_size,
                    active_instrument=inst_profile.symbol,
                )
                if risk_usd > remaining + RISK_ROUNDING_EPSILON_USD:
                    reasons.append(
                        f"ENTRY_STOP_RISK_EXCEEDS_BUDGET:${risk_usd:.2f}>${remaining:.2f}"
                    )

        # 9. Free Margin check (honoring Exness 0% hedged margin + HMR 1:200 cap when active)
        checked.append("free_margin")
        if (
            rate is not None
            and (quote is not None or explicit_entry is not None)
            and vol is not None
            and vol > ZERO
        ):
            ref_price = (
                explicit_entry
                if explicit_entry is not None
                else (quote.ask if req.side == "buy" else quote.bid)  # type: ignore[union-attr]
            )
            leverage = Decimal(account.leverage)
            if req.hmr_active:
                checked.append("exness_hmr_margin")
                hmr_cap = Decimal(get_instrument_profile(spec.instrument).hmr_max_leverage)
                leverage = min(leverage, hmr_cap)
            if open_positions is not None:
                buy_vol = ZERO
                buy_notional = ZERO
                sell_vol = ZERO
                sell_notional = ZERO
                for p in open_positions:
                    if normalize_instrument(p.instrument) != normalize_instrument(req.instrument):
                        continue
                    p_vol = parse_decimal(p.volume)
                    p_open = parse_decimal(p.open_price)
                    if p.side == "buy":
                        buy_vol += p_vol
                        buy_notional += p_vol * p_open
                    else:
                        sell_vol += p_vol
                        sell_notional += p_vol * p_open
                cur_margin = compute_hedged_used_margin(
                    buy_vol=buy_vol,
                    buy_notional=buy_notional,
                    sell_vol=sell_vol,
                    sell_notional=sell_notional,
                    contract_size=spec.contract_size,
                    leverage=leverage,
                )
                if req.side == "buy":
                    buy_vol += vol
                    buy_notional += vol * ref_price
                else:
                    sell_vol += vol
                    sell_notional += vol * ref_price
                next_margin = compute_hedged_used_margin(
                    buy_vol=buy_vol,
                    buy_notional=buy_notional,
                    sell_vol=sell_vol,
                    sell_notional=sell_notional,
                    contract_size=spec.contract_size,
                    leverage=leverage,
                )
                req_margin = max(ZERO, next_margin - cur_margin)
            else:
                req_margin = (vol * spec.contract_size * ref_price) / leverage

            immediate_spread = (
                vol * max(ZERO, quote.spread_usd) * spec.contract_size
                if quote is not None and explicit_entry is None
                else ZERO
            )
            free_margin = parse_decimal(account.free_margin, name="freeMargin") / rate
            if req_margin + immediate_spread > free_margin:
                reasons.append(
                    f"INSUFFICIENT_FREE_MARGIN:required={req_margin + immediate_spread:.2f}"
                    f">free={free_margin:.2f}"
                )

        limits_version, limits_snapshot = describe_risk_limits(lim, inst_profile.symbol)
        decision = RiskDecision(
            allowed=len(reasons) == 0,
            reasons=reasons,
            checked_rules=checked,
            risk_limits_version=limits_version,
            risk_limits_snapshot=limits_snapshot,
        )
        if record_audit:
            self._store.append_audit(
                "risk_guard.evaluated",
                {
                    "source": req.source,
                    "instrument": req.instrument,
                    "side": req.side,
                    "volume": req.volume,
                    "orderType": req.order_type,
                    "allowed": decision.allowed,
                    "reasons": decision.reasons,
                    "riskLimitsVersion": limits_version,
                    "limitsSnapshot": limits_snapshot,
                },
            )
        return decision

    def check_position_protection(
        self,
        registry: Any,
        *,
        source: str,
        position_id: str | None,
        comment: str | None = None,
    ) -> RiskDecision:
        """Block AI sources from closing or re-leveling MANUAL/EXTERNAL positions.

        Rejects with ``MANUAL_POSITION_PROTECTED`` unless the owner enabled the per-position
        ratchet permission. Manual sources always pass.
        """
        reason = registry.protection_reason(source, position_id, comment)
        if reason is None:
            return RiskDecision(allowed=True, checked_rules=["manual_position_protection"])
        self._store.append_audit(
            "risk.guard.blocked",
            {"source": source, "positionId": position_id, "reasons": [reason]},
        )
        return RiskDecision(
            allowed=False, reasons=[reason], checked_rules=["manual_position_protection"]
        )
