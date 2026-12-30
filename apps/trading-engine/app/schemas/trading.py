"""Strict Pydantic v2 schemas mirroring Nyxholm's /v1/trading/* OpenAPI 3.0.3 contract."""

from __future__ import annotations

from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.bot.autopilot_schedule import normalize_schedule_days, parse_hhmm, resolve_schedule_tz
from app.instruments import SUPPORTED_INSTRUMENTS


def _infer_point_digits(data: dict[str, Any]) -> int:
    for key in ("bid", "ask"):
        raw = str(data.get(key) or "").strip()
        if "." in raw:
            frac = raw.split(".", 1)[1]
            if len(frac) in (2, 3, 4, 5):
                return len(frac)
    return 2


def _pts_to_usd_str(pts_raw: str, digits: int = 2) -> str:
    try:
        scale = Decimal("10") ** digits
        quant = Decimal("10") ** (-digits)
        dec = Decimal(str(pts_raw).strip()) / scale
        return f"{dec.quantize(quant, rounding=ROUND_HALF_UP):.{digits}f}"
    except (InvalidOperation, ValueError):
        return pts_raw


def _usd_to_pts_str(usd_raw: str, digits: int = 2) -> str:
    try:
        scale = Decimal("10") ** digits
        dec = Decimal(str(usd_raw).strip()) * scale
        return f"{dec.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):.2f}"
    except (InvalidOperation, ValueError):
        return usd_raw


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


TradingMode = Literal["none", "real"]
TradingSide = Literal["buy", "sell"]
TradingExitReason = Literal[
    "SL_HIT",
    "SL_PLUS_HIT",
    "BE_HIT",
    "TP_PARTIAL",
    "TP_HIT",
    "AI_CLOSE",
    "MANUAL_CLOSE",
    "BOT_CLOSE",
    "STOP_OUT",
    "KILL_SWITCH",
    "UNKNOWN",
]
AutopilotPhase = Literal["off", "active", "winding_down"]
AutopilotWindDownReason = Literal["user_off", "daily_loss_limit", "schedule_off"]
TradingAccountType = Literal["standard", "standard_cent", "pro", "raw_spread", "zero", "unknown"]
CENT_ACCOUNT_CURRENCIES = frozenset(
    {"USC", "EUC", "GBC", "CHC", "AUC", "CAC", "IDC", "VNC", "JPC", "THC"}
)
Timeframe = Literal["M1", "M5", "M15", "H1", "H4"]
OrderTypeLiteral = Literal["limit", "stop", "sltp"]
OrderStateLiteral = Literal["pending_new", "placed", "filled", "cancelled", "rejected"]
OperationStatusLiteral = Literal["accepted", "confirmed", "rejected", "failed"]
HistoryKindLiteral = Literal[
    "open",
    "close",
    "sl",
    "tp",
    "stop_out",
    "balance",
    "swap_fee",
    "commission",
    "cancelled",
    "rejected",
]


class TradingMarketHours(StrictModel):
    instrument: str
    is_open: bool = Field(alias="isOpen")
    is_24x7: bool = Field(alias="is24x7")
    status: Literal["open", "closed_weekend", "closed_daily_break", "maintenance_caution"]
    reason: str | None = None
    next_transition_utc: datetime | None = Field(default=None, alias="nextTransitionUtc")


class TradingQuote(StrictModel):
    instrument: str
    bid: str
    ask: str
    spread_usd: str = Field(default="0.00", alias="spreadUsd")
    spread_price: str = Field(default="0.00", alias="spreadPrice")
    spread_points: str = Field(default="0.00", alias="spreadPoints")
    spread_cost_usd: str | None = Field(default=None, alias="spreadCostUsd")
    spread_cost_lot: str | None = Field(default=None, alias="spreadCostLot")
    median_spread_price: str | None = Field(default=None, alias="medianSpreadPrice")
    spread_ratio: float | None = Field(default=None, alias="spreadRatio")
    source_timestamp: datetime = Field(alias="sourceTimestamp")
    observed_at: datetime = Field(alias="observedAt")
    age_ms: int = Field(alias="ageMs", ge=0)
    is_stale: bool = Field(alias="isStale")

    @model_validator(mode="before")
    @classmethod
    def _sync_quote_spread(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        from decimal import ROUND_HALF_UP, Decimal

        from app.instruments import get_instrument_profile

        d = dict(data)
        digits = _infer_point_digits(d)
        has_usd = "spreadUsd" in d or "spread_usd" in d
        has_price = "spreadPrice" in d or "spread_price" in d
        has_pts = "spreadPoints" in d or "spread_points" in d

        if has_price and not has_usd:
            u = str(d.get("spreadPrice") or d.get("spread_price") or "0.00")
            d["spreadUsd"] = u
            if not has_pts:
                d["spreadPoints"] = _usd_to_pts_str(u, digits)
        elif has_usd:
            u = str(d.get("spreadUsd") or d.get("spread_usd") or "0.00")
            if not has_price:
                d["spreadPrice"] = u
            if not has_pts:
                d["spreadPoints"] = _usd_to_pts_str(u, digits)
        elif has_pts:
            p = str(d.get("spreadPoints") or d.get("spread_points") or "0.00")
            u = _pts_to_usd_str(p, digits)
            d["spreadUsd"] = u
            d["spreadPrice"] = u

        has_cost = "spreadCostUsd" in d or "spread_cost_usd" in d
        has_lot = "spreadCostLot" in d or "spread_cost_lot" in d
        if not has_cost or not has_lot:
            profile = get_instrument_profile(d.get("instrument"))
            lot_raw = d.get("spreadCostLot") or d.get("spread_cost_lot")
            try:
                ref_lot = Decimal(str(lot_raw)) if lot_raw is not None else profile.volume_min
            except Exception:
                ref_lot = profile.volume_min
            if not has_lot:
                d["spreadCostLot"] = f"{ref_lot:.2f}"
            if not has_cost:
                sp_raw = (
                    d.get("spreadPrice")
                    or d.get("spread_price")
                    or d.get("spreadUsd")
                    or d.get("spread_usd")
                )
                try:
                    sp_dec = Decimal(str(sp_raw)) if sp_raw is not None else Decimal("0")
                except Exception:
                    sp_dec = Decimal("0")
                cost_dec = profile.spread_cost_usd(sp_dec, volume=ref_lot)
                q4 = abs(cost_dec).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
                q2 = q4.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                if q4 == q2:
                    d["spreadCostUsd"] = f"{q2:.2f}"
                else:
                    s = f"{q4:.4f}".rstrip("0")
                    d["spreadCostUsd"] = s if len(s.split(".")[1]) >= 2 else f"{q4:.2f}"
        return d


class TradingStatus(StrictModel):
    mode: TradingMode
    instrument: str = "XAUUSD"
    supported_instruments: list[str] = Field(
        default_factory=lambda: list(SUPPORTED_INSTRUMENTS),
        alias="supportedInstruments",
    )
    exness_connected: bool = Field(alias="exnessConnected")
    exness_access_point: str | None = Field(default=None, alias="exnessAccessPoint")
    market_feed_source: Literal["exness_ws", "simulated_fallback", "disconnected"] = Field(
        alias="marketFeedSource"
    )
    real_account_configured: bool = Field(alias="realAccountConfigured")
    autopilot_phase: AutopilotPhase = Field(default="off", alias="autopilotPhase")
    halt_active: bool = Field(alias="haltActive")
    halt_reason: str | None = Field(default=None, alias="haltReason")
    market_hours: TradingMarketHours | None = Field(default=None, alias="marketHours")
    quote: TradingQuote | None = None


class TradingInstrumentSetRequest(StrictModel):
    instrument: str = Field(min_length=1, max_length=16)


class TradingAccount(StrictModel):
    mode: TradingMode
    account_type: TradingAccountType = Field(alias="accountType")
    currency: str = "USD"
    account_units_per_usd: str | None = Field(default=None, alias="accountUnitsPerUsd")
    contract_size: str = Field(default="100", alias="contractSize")
    leverage: int = Field(ge=2)
    balance: str
    equity: str
    used_margin: str = Field(alias="usedMargin")
    free_margin: str = Field(alias="freeMargin")
    margin_level_pct: str | None = Field(default=None, alias="marginLevelPct")
    floating_pnl: str = Field(alias="floatingPnl")
    realized_pnl_today: str | None = Field(alias="realizedPnlToday")
    daily_drawdown_pct: str = Field(alias="dailyDrawdownPct")
    daily_profit_pct: str = Field(alias="dailyProfitPct")
    margin_call_level_pct: str = Field(alias="marginCallLevelPct")
    stop_out_level_pct: str = Field(alias="stopOutLevelPct")
    open_positions_count: int = Field(alias="openPositionsCount", ge=0)
    revision: int = Field(ge=0)
    updated_at: datetime = Field(alias="updatedAt")


class TradingCandle(StrictModel):
    time: int
    open: str
    high: str
    low: str
    close: str
    volume: str | None = None


class TradingDailyPivot(StrictModel):
    source_day: str = Field(alias="sourceDay")
    p: str
    r1: str
    r2: str
    r3: str
    s1: str
    s2: str
    s3: str


class TradingCalendarEvent(StrictModel):
    source: Literal["BLS", "BEA", "Fed"]
    name: str
    time: int


class TradingEconomicCalendar(StrictModel):
    status: Literal["fresh", "partial", "stale", "unavailable"]
    events: list[TradingCalendarEvent]


class TradingChartFvg(StrictModel):
    side: Literal["bullish", "bearish"]
    low: float
    high: float
    midpoint: float
    formed_at: int = Field(alias="formedAt")
    status: Literal["fresh", "mitigated_50"]


class TradingChartLiquidityZone(StrictModel):
    kind: str
    side: Literal["bsl", "ssl"]
    price: float
    zone_low: float = Field(alias="zoneLow")
    zone_high: float = Field(alias="zoneHigh")
    status: Literal["untested", "swept_rejected"]
    label: str
    touch_count: int = Field(default=1, alias="touchCount")


class TradingChartPatternMarker(StrictModel):
    time: int
    price: float
    kind: Literal["tweezer_bottom", "tweezer_top", "bullish_sweep", "bearish_sweep"]
    side: TradingSide
    label: str
    trend_context: Literal["trend_aligned", "counter_trend"] | None = Field(
        default=None, alias="trendContext"
    )
    muted: bool = False


class TradingChartVolumeProfile(StrictModel):
    poc: float
    vah: float
    val: float
    prev_day_poc: float | None = Field(default=None, alias="prevDayPoc")
    prev_day_vah: float | None = Field(default=None, alias="prevDayVah")
    prev_day_val: float | None = Field(default=None, alias="prevDayVal")
    prev_day_poc_naked: bool = Field(default=False, alias="prevDayPocNaked")
    price_position: Literal["at_poc", "above_vah", "below_val", "inside_va"] = Field(
        alias="pricePosition"
    )
    distance_from_poc_usd: float = Field(alias="distanceFromPocUsd")
    value_area_width_usd: float = Field(alias="valueAreaWidthUsd")
    poc_volume_share_pct: float = Field(alias="pocVolumeSharePct")
    source_day: str = Field(alias="sourceDay")


class TradingChartMarketContext(StrictModel):
    h1_trend: Literal["bullish", "bearish", "ranging"] | None = Field(
        default=None, alias="h1Trend"
    )
    m15_trend: Literal["bullish", "bearish", "ranging"] | None = Field(
        default=None, alias="m15Trend"
    )
    own_trend: Literal["bullish", "bearish", "ranging"] = Field(alias="ownTrend")
    adx: float | None = None
    rvol: float | None = None
    volume_state: Literal["climax_spike", "high", "normal", "low"] | None = Field(
        default=None, alias="volumeState"
    )
    session: Literal["ASIA", "LONDON", "LONDON_NY_OVERLAP", "NEW_YORK", "OFF_HOURS"]
    regime: Literal["trending_bull", "trending_bear", "ranging"]


class TradingChartStructures(StrictModel):
    fvgs: list[TradingChartFvg] = Field(default_factory=list)
    liquidity_zones: list[TradingChartLiquidityZone] = Field(
        default_factory=list, alias="liquidityZones"
    )
    pattern_markers: list[TradingChartPatternMarker] = Field(
        default_factory=list, alias="patternMarkers"
    )
    volume_profile: TradingChartVolumeProfile | None = Field(
        default=None, alias="volumeProfile"
    )
    market_context: TradingChartMarketContext | None = Field(
        default=None, alias="marketContext"
    )


class TradingCandlesResponse(StrictModel):
    instrument: str
    timeframe: Timeframe
    source: str
    items: list[TradingCandle]
    daily_pivot: TradingDailyPivot | None = Field(default=None, alias="dailyPivot")
    economic_calendar: TradingEconomicCalendar | None = Field(
        default=None, alias="economicCalendar"
    )
    structures: TradingChartStructures | None = None


class TradingOrderBookLevel(StrictModel):
    price: str
    size: str
    total: str
    notional_usd: str = Field(alias="notionalUsd")
    depth_pct: float = Field(alias="depthPct")
    is_wall: bool = Field(alias="isWall")


class TradingOrderBookWall(StrictModel):
    price: str
    size: str
    notional_usd: str = Field(alias="notionalUsd")


class TradingOrderBookWhaleWall(StrictModel):
    side: Literal["bid", "ask"]
    price: str
    exchange_price: str = Field(alias="exchangePrice")
    zone_low: str = Field(alias="zoneLow")
    zone_high: str = Field(alias="zoneHigh")
    size: str
    notional_usd: str = Field(alias="notionalUsd")
    strength_ratio: float = Field(alias="strengthRatio")


class TradingOrderBookResponse(StrictModel):
    supported: bool
    instrument: str
    source: str | None = None
    source_symbol: str | None = Field(default=None, alias="sourceSymbol")
    timestamp: str
    mid_price: str | None = Field(default=None, alias="midPrice")
    spread: str | None = None
    exness_basis: str | None = Field(default=None, alias="exnessBasis")
    bid_volume_total: str = Field(default="0", alias="bidVolumeTotal")
    ask_volume_total: str = Field(default="0", alias="askVolumeTotal")
    imbalance_pct: float = Field(default=0.0, alias="imbalancePct")
    top_bid_wall: TradingOrderBookWall | None = Field(default=None, alias="topBidWall")
    top_ask_wall: TradingOrderBookWall | None = Field(default=None, alias="topAskWall")
    whale_walls: list[TradingOrderBookWhaleWall] = Field(default_factory=list, alias="whaleWalls")
    bids: list[TradingOrderBookLevel] = Field(default_factory=list)
    asks: list[TradingOrderBookLevel] = Field(default_factory=list)
    error: str | None = None


class TradingScaleOut(StrictModel):
    target_price: str = Field(alias="targetPrice")
    close_volume: str = Field(alias="closeVolume")
    move_sl_to_be: bool = Field(default=False, alias="moveSlToBe")


class TradingPosition(StrictModel):
    id: str
    mode: TradingMode
    instrument: str
    side: TradingSide
    volume: str
    open_price: str = Field(alias="openPrice")
    current_price: str = Field(alias="currentPrice")
    stop_loss: str | None = Field(default=None, alias="stopLoss")
    take_profit: str | None = Field(default=None, alias="takeProfit")
    floating_pnl: str | None = Field(alias="floatingPnl")
    commission: str
    swap: str
    used_margin: str = Field(alias="usedMargin")
    sltp_order_id: str | None = Field(default=None, alias="sltpOrderId")
    comment: str | None = None
    opened_at: datetime = Field(alias="openedAt")
    # Origin registry (AI_AUTOPILOT | MANUAL | EXTERNAL_MCP | EXTERNAL), filled by the router.
    origin: str | None = None
    manual_ratchet_allowed: bool | None = Field(default=None, alias="manualRatchetAllowed")
    # Owning bot (app.pybots): ai_autopilot | mm_hunter | trend_runner | manual.
    bot_id: str | None = Field(default=None, alias="botId")
    bot_name: str | None = Field(default=None, alias="botName")
    # Distance in price of the trailing stop this app runs for the position (app.manual).
    trailing_distance: str | None = Field(default=None, alias="trailingDistance")
    # Partial TP1 (scale-out) rule this app runs for the position (app.manual).
    scale_out: TradingScaleOut | None = Field(default=None, alias="scaleOut")


class TradingPositionsResponse(StrictModel):
    mode: TradingMode
    items: list[TradingPosition]


class TradingOpenPositionRequest(StrictModel):
    instrument: str | None = Field(default=None, max_length=16)
    side: TradingSide
    volume: str
    # Only a manual order may leave it out; the risk guard rejects a bot or AI order without it.
    stop_loss: str | None = Field(default=None, alias="stopLoss")
    take_profit: str | None = Field(default=None, alias="takeProfit")
    deviation_points: int | None = Field(default=None, alias="deviationPoints", ge=0, le=500)
    comment: str | None = Field(default=None, max_length=64)


class TradingOrder(StrictModel):
    id: str
    mode: TradingMode
    position_id: str | None = Field(default=None, alias="positionId")
    instrument: str
    order_type: OrderTypeLiteral = Field(alias="orderType")
    state: OrderStateLiteral
    side: TradingSide | None = None
    volume: str | None = None
    price: str | None = None
    stop_loss: str | None = Field(default=None, alias="stopLoss")
    take_profit: str | None = Field(default=None, alias="takeProfit")
    comment: str | None = None
    created_at: datetime = Field(alias="createdAt")
    updated_at: datetime | None = Field(default=None, alias="updatedAt")


class TradingOrdersResponse(StrictModel):
    mode: TradingMode
    items: list[TradingOrder]


class TradingPlaceOrderRequest(StrictModel):
    instrument: str | None = Field(default=None, max_length=16)
    order_type: OrderTypeLiteral = Field(alias="orderType")
    side: TradingSide | None = None
    volume: str | None = None
    price: str | None = None
    position_id: str | None = Field(default=None, alias="positionId", max_length=64)
    stop_loss: str | None = Field(default=None, alias="stopLoss")
    take_profit: str | None = Field(default=None, alias="takeProfit")
    comment: str | None = Field(default=None, max_length=64)


class TradingModifyOrderRequest(StrictModel):
    price: str | None = None
    stop_loss: str | None = Field(default=None, alias="stopLoss")
    take_profit: str | None = Field(default=None, alias="takeProfit")


class TradingOperationAck(StrictModel):
    operation_id: str = Field(alias="operationId")
    client_request_id: str | None = Field(default=None, alias="clientRequestId")
    status: OperationStatusLiteral
    mode: TradingMode
    position_id: str | None = Field(default=None, alias="positionId")
    order_id: str | None = Field(default=None, alias="orderId")
    message: str | None = None
    risk_limits_version: str | None = Field(default=None, alias="riskLimitsVersion")
    # Machine-readable rejection cause, e.g. "REQUOTE" (Pro instant execution price change)
    reason_code: str | None = Field(default=None, alias="reasonCode")


class TradingHistoryItem(StrictModel):
    id: str
    mode: TradingMode
    kind: HistoryKindLiteral
    position_id: str | None = Field(default=None, alias="positionId")
    order_id: str | None = Field(default=None, alias="orderId")
    instrument: str
    side: TradingSide | None = None
    volume: str
    entry_price: str | None = Field(default=None, alias="entryPrice")
    exit_price: str | None = Field(default=None, alias="exitPrice")
    spread_usd: str | None = Field(default=None, alias="spreadUsd")
    spread_points: str | None = Field(default=None, alias="spreadPoints")
    commission: str
    swap: str
    net_pnl: str = Field(alias="netPnl")
    reason: str | None = None
    timestamp: datetime
    # Canonical pairing (app.ledger.pairing): direction is the OPENING deal side, never the
    # broker close-deal side; exitReason/origin/vwapExit are set on close deals only.
    direction: TradingSide | None = None
    direction_source: (
        Literal["open_deal", "registry", "position", "close_inverted", "unknown"] | None
    ) = Field(default=None, alias="directionSource")
    exit_reason: TradingExitReason | None = Field(default=None, alias="exitReason")
    origin: Literal["broker", "ai", "bot", "manual", "system", "unknown"] | None = None
    vwap_exit: str | None = Field(default=None, alias="vwapExit")
    # Who opened the position (registry): AI_AUTOPILOT | MANUAL | EXTERNAL_MCP | EXTERNAL.
    position_origin: str | None = Field(default=None, alias="positionOrigin")
    bot_id: str | None = Field(default=None, alias="botId")
    bot_name: str | None = Field(default=None, alias="botName")


class TradingOrderHistoryItem(StrictModel):
    """An order that is no longer active: filled, cancelled or rejected."""

    id: str
    position_id: str | None = Field(default=None, alias="positionId")
    order_type: str = Field(alias="orderType")
    state: str
    side: TradingSide | None = None
    instrument: str | None = None
    volume: str | None = None
    price: str | None = None
    stop_loss: str | None = Field(default=None, alias="stopLoss")
    take_profit: str | None = Field(default=None, alias="takeProfit")
    reason: str | None = None
    created_at: datetime = Field(alias="createdAt")
    finished_at: datetime = Field(alias="finishedAt")


class TradingOrdersHistoryResponse(StrictModel):
    items: list[TradingOrderHistoryItem]
    next_cursor: str | None = Field(default=None, alias="nextCursor")


class TradingHistoryResponse(StrictModel):
    mode: TradingMode
    items: list[TradingHistoryItem]
    next_cursor: str | None = Field(default=None, alias="nextCursor")


RiskModeName = Literal["FIXED_BUCKET", "PERCENT_EQUITY"]
RatchetProfileName = Literal["AUTO", "USD", "USC", "R"]
# Account limits with an off switch of their own. The two others are off by value:
# maxDailyLossUsd 0 and an empty maxRiskPerTradeUsd.
LimitName = Literal["openPositions", "lotPerTrade", "totalLots", "spread"]


class TradingInstrumentRiskLimits(StrictModel):
    """Per-instrument Exness contract and execution risk limits."""

    instrument: str
    max_lot_per_trade: str = Field(alias="maxLotPerTrade")
    max_spread_price: str | None = Field(default=None, alias="maxSpreadPrice")
    max_spread_cost_usd: str | None = Field(default=None, alias="maxSpreadCostUsd")
    max_entry_drift_price: str | None = Field(default=None, alias="maxEntryDriftPrice")
    max_chase_price: str | None = Field(default=None, alias="maxChasePrice")
    min_room_to_target_price: str | None = Field(default=None, alias="minRoomToTargetPrice")
    allow_pending_orders: bool = Field(default=False, alias="allowPendingOrders")
    # Aggregate lot cap over open positions + resting pending orders of this instrument
    # (AI and manual). ``None`` means "same as maxLotPerTrade".
    max_total_lots: str | None = Field(default=None, alias="maxTotalLots")
    revision: int = Field(default=1, ge=0)
    # Armed Executor SL gate overrides; ``null`` = inherit the global value of the same name.
    min_sl_spread_multiplier: float | None = Field(
        default=None, alias="minSlSpreadMultiplier", ge=0.0, le=100.0, allow_inf_nan=False
    )
    min_sl_atr_multiplier: float | None = Field(
        default=None, alias="minSlAtrMultiplier", ge=0.0, le=20.0, allow_inf_nan=False
    )
    min_sl_atr_timeframe: Literal["M5", "M15"] | None = Field(
        default=None, alias="minSlAtrTimeframe"
    )
    min_live_rr: float | None = Field(
        default=None, alias="minLiveRr", ge=0.0, le=20.0, allow_inf_nan=False
    )
    block_armed_on_llm_timeout: bool | None = Field(default=None, alias="blockArmedOnLlmTimeout")


class TradingRiskLimits(StrictModel):
    """Global account risk limits + active per-instrument limits map.

    All values are owner-adjustable at runtime (PUT /v1/trading/risk-limits).
    Legacy flat fields (`maxSpreadUsd`, `maxEntryDriftUsd`, `maxLotPerTrade`) mirror the
    active instrument's limits for backward compatibility.
    """

    require_stop_loss: bool = Field(default=True, alias="requireStopLoss")
    max_lot_per_trade: str = Field(default="0.01", alias="maxLotPerTrade")
    max_open_positions: int = Field(default=2, alias="maxOpenPositions", ge=1, le=20)
    max_daily_loss_usd: str = Field(default="2.00", alias="maxDailyLossUsd")
    max_quote_age_ms: int = Field(default=5000, alias="maxQuoteAgeMs", ge=500, le=60000)
    max_spread_usd: str | None = Field(default=None, alias="maxSpreadUsd")
    max_risk_per_trade_usd: str | None = Field(default=None, alias="maxRiskPerTradeUsd")
    # Optional per-trade risk ceiling in percent of equity (null = off). Only ever stricter:
    # it applies in addition to maxRiskPerTradeUsd and the daily budget.
    max_risk_pct_of_equity: str | None = Field(default=None, alias="maxRiskPctOfEquity")
    max_entry_drift_usd: str | None = Field(default=None, alias="maxEntryDriftUsd")
    active_instrument: str = Field(default="XAUUSD", alias="activeInstrument")
    max_spread_price: str | None = Field(default=None, alias="maxSpreadPrice")
    max_spread_cost_usd: str | None = Field(default=None, alias="maxSpreadCostUsd")
    max_entry_drift_price: str | None = Field(default=None, alias="maxEntryDriftPrice")
    max_chase_price: str | None = Field(default=None, alias="maxChasePrice")
    min_room_to_target_price: str | None = Field(default=None, alias="minRoomToTargetPrice")
    allow_pending_orders: bool = Field(default=False, alias="allowPendingOrders")
    max_total_lots: str | None = Field(default=None, alias="maxTotalLots")
    # Pro instant execution: deviation = factor x maxChasePrice (clamped to 0.30..0.50)
    pro_deviation_factor: str = Field(default="0.40", alias="proDeviationFactor")
    # Desk sizing + slots (app.risk.sizing): risk per trade as an account-currency bucket or a
    # percent of equity; risk positions (SL not yet at true BE) vs all open positions.
    risk_mode: RiskModeName = Field(default="FIXED_BUCKET", alias="riskMode")
    risk_value: str = Field(default="1.50", alias="riskValue")
    max_risk_positions: int = Field(default=1, alias="maxRiskPositions", ge=1, le=10)
    max_total_positions: int = Field(default=3, alias="maxTotalPositions", ge=1, le=20)
    # Python Ratchet curve (app.risk.ratchet): R measures steps in multiples of the initial SL
    # distance (BE+ from a 1R peak, owner decision 16 Des 2026); AUTO picks USD/USC by account
    # currency (fixed money steps).
    ratchet_profile: RatchetProfileName = Field(default="R", alias="ratchetProfile")
    # FIXED_BUCKET default 0.5R: with a $3.00 bucket BE+/SL+ starts from a +$1.50 peak.
    breathing_r: float = Field(default=0.5, alias="breathingR", ge=0.0, le=5.0)
    ratchet_steps: list[list[float]] | None = Field(default=None, alias="ratchetSteps")
    big_runner_money: str | None = Field(default=None, alias="bigRunnerMoney")
    big_runner_r: float = Field(default=4.0, alias="bigRunnerR", gt=0.0, le=50.0)
    # Python Armed Executor pre-execution gate (app.risk.sl_gate), re-checked on the live quote.
    # 0 disables a check; per-instrument overrides live in ``instruments.<SYMBOL>``.
    # effective_sl_room >= max(minSlSpreadMultiplier x spread, minSlAtrMultiplier x ATR).
    min_sl_spread_multiplier: float = Field(
        default=0.0, alias="minSlSpreadMultiplier", ge=0.0, le=100.0, allow_inf_nan=False
    )
    min_sl_atr_multiplier: float = Field(
        default=0.0, alias="minSlAtrMultiplier", ge=0.0, le=20.0, allow_inf_nan=False
    )
    min_sl_atr_timeframe: Literal["M5", "M15"] = Field(default="M5", alias="minSlAtrTimeframe")
    # Minimum live reward:risk at the live entry (only when a TP is set).
    min_live_rr: float = Field(default=0.0, alias="minLiveRr", ge=0.0, le=20.0, allow_inf_nan=False)
    # true: an AI llm_timeout cancels armed plans immediately instead of Python revalidating.
    block_armed_on_llm_timeout: bool = Field(default=False, alias="blockArmedOnLlmTimeout")
    # Limits the owner switched off. Their values stay stored and apply again when switched on.
    disabled_limits: list[LimitName] = Field(default_factory=list, alias="disabledLimits")
    instruments: dict[str, TradingInstrumentRiskLimits] = Field(default_factory=dict)
    # Read-only on output (ignored on PUT): global row revision and the content-addressed
    # version string of the active instrument's effective limits.
    revision: int = Field(default=1, ge=0)
    risk_limits_version: str | None = Field(default=None, alias="riskLimitsVersion")

    @model_validator(mode="before")
    @classmethod
    def _sync_risk_limits_aliases(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        d = dict(data)
        has_sp_price = "maxSpreadPrice" in d or "max_spread_price" in d
        has_sp_usd = "maxSpreadUsd" in d or "max_spread_usd" in d
        if has_sp_price and not has_sp_usd:
            v = d.get("maxSpreadPrice") if "maxSpreadPrice" in d else d.get("max_spread_price")
            d["maxSpreadUsd"] = v
        elif has_sp_usd and not has_sp_price:
            v = d.get("maxSpreadUsd") if "maxSpreadUsd" in d else d.get("max_spread_usd")
            d["maxSpreadPrice"] = v

        has_dr_price = "maxEntryDriftPrice" in d or "max_entry_drift_price" in d
        has_dr_usd = "maxEntryDriftUsd" in d or "max_entry_drift_usd" in d
        if has_dr_price and not has_dr_usd:
            v = (
                d.get("maxEntryDriftPrice")
                if "maxEntryDriftPrice" in d
                else d.get("max_entry_drift_price")
            )
            d["maxEntryDriftUsd"] = v
        elif has_dr_usd and not has_dr_price:
            v = (
                d.get("maxEntryDriftUsd")
                if "maxEntryDriftUsd" in d
                else d.get("max_entry_drift_usd")
            )
            d["maxEntryDriftPrice"] = v
        return d

    @field_validator("risk_value")
    @classmethod
    def _validate_risk_value(cls, value: str) -> str:
        try:
            num = Decimal(str(value).strip())
        except InvalidOperation as exc:
            raise ValueError("riskValue must be a number") from exc
        if not num.is_finite() or num <= 0:
            raise ValueError("riskValue must be greater than 0")
        return str(value).strip()

    @field_validator("big_runner_money")
    @classmethod
    def _validate_big_runner_money(cls, value: str | None) -> str | None:
        if value is None or not str(value).strip():
            return None
        try:
            num = Decimal(str(value).strip())
        except InvalidOperation as exc:
            raise ValueError("bigRunnerMoney must be a number") from exc
        if not num.is_finite() or num <= 0:
            raise ValueError("bigRunnerMoney must be greater than 0")
        return str(value).strip()

    @field_validator("ratchet_steps")
    @classmethod
    def _validate_ratchet_steps(cls, value: list[list[float]] | None) -> list[list[float]] | None:
        if value is None:
            return None
        if not 1 <= len(value) <= 12:
            raise ValueError("ratchetSteps needs 1-12 [peak, lock] pairs")
        out: list[list[float]] = []
        for pair in value:
            if len(pair) != 2:
                raise ValueError("each ratchetSteps entry must be [peak, lock]")
            peak, lock = float(pair[0]), float(pair[1])
            if not 0 <= lock < peak:
                raise ValueError("each ratchet step needs 0 <= lock < peak")
            out.append([peak, lock])
        return sorted(out, key=lambda p: p[0])

    @model_validator(mode="after")
    def _validate_slots(self) -> TradingRiskLimits:
        if self.max_risk_positions > self.max_total_positions:
            raise ValueError("maxRiskPositions cannot exceed maxTotalPositions")
        return self


class TradingKillSwitchRequest(StrictModel):
    reason: str | None = Field(default=None, max_length=200)


class TradingKillSwitchResult(StrictModel):
    autopilot_state: Literal["OFF"] = Field(default="OFF", alias="autopilotState")
    halt_active: bool = Field(alias="haltActive")
    closed_positions: int = Field(alias="closedPositions", ge=0)
    cancelled_orders: int = Field(alias="cancelledOrders", ge=0)
    errors: list[str] = Field(default_factory=list)
    timestamp: datetime


class TradingKillSwitchResetRequest(StrictModel):
    reason: str | None = Field(default=None, max_length=200)


class TradingKillSwitchResetResult(StrictModel):
    halt_active: bool = Field(alias="haltActive")
    was_active: bool = Field(alias="wasActive")
    previous_reason: str | None = Field(default=None, alias="previousReason")
    timestamp: datetime


AutopilotCycleStatus = Literal["idle", "running", "ok", "error", "skipped"]


class TradingAutopilotConfig(StrictModel):
    """Owner-level Autopilot settings. SL/TP/BE/SL+ management is decided by the AI itself."""

    enabled: bool = False
    interval_seconds: int = Field(default=300, alias="intervalSeconds", ge=10, le=3600)
    active_position_interval_seconds: int = Field(
        default=180, alias="activePositionIntervalSeconds", ge=10, le=300
    )
    align_to_candle_close: bool = Field(default=True, alias="alignToCandleClose")
    # Python Ratchet (sub-50ms one-way SL+ on every tick); on by default.
    fast_profit_guard: bool = Field(default=True, alias="fastProfitGuard")
    auto_execute_plans: bool = Field(default=False, alias="autoExecutePlans")
    # Maximum age of an armed AI plan before the Python executor drops it.
    armed_plan_ttl_minutes: int = Field(default=20, alias="armedPlanTtlMinutes", ge=1, le=120)
    allow_open_position: bool = Field(default=True, alias="allowOpenPosition")
    allow_modify_sltp: bool = Field(default=True, alias="allowModifySltp")
    allow_close_position: bool = Field(default=True, alias="allowClosePosition")
    allow_pending_orders: bool = Field(default=True, alias="allowPendingOrders")
    # Strict SL-distance sizing for AI entries (off by default): the minimum lot may not exceed
    # the riskValue budget, and the lot is capped at maxLotPerTrade instead of being rejected.
    adaptive_lot_sizing: bool = Field(default=False, alias="adaptiveLotSizing")
    strategy_prompt: str = Field(default="", alias="strategyPrompt", max_length=8000)
    schedule_enabled: bool = Field(default=False, alias="scheduleEnabled")
    schedule_start_time: str = Field(default="08:00", alias="scheduleStartTime")
    schedule_end_time: str = Field(default="22:00", alias="scheduleEndTime")
    schedule_days: list[int] = Field(
        default_factory=lambda: [0, 1, 2, 3, 4, 5, 6], alias="scheduleDays"
    )
    schedule_timezone: str = Field(default="Asia/Jakarta", alias="scheduleTimezone")

    @field_validator("schedule_start_time", "schedule_end_time")
    @classmethod
    def _validate_schedule_time(cls, value: str) -> str:
        parse_hhmm(value)
        return value.strip()

    @field_validator("schedule_days")
    @classmethod
    def _validate_schedule_days(cls, value: list[int]) -> list[int]:
        return normalize_schedule_days(value)

    @field_validator("schedule_timezone")
    @classmethod
    def _validate_schedule_timezone(cls, value: str) -> str:
        resolve_schedule_tz(value)
        return value.strip()

    @model_validator(mode="after")
    def _validate_active_schedule(self) -> TradingAutopilotConfig:
        if self.schedule_enabled:
            if self.schedule_start_time == self.schedule_end_time:
                raise ValueError("scheduleStartTime and scheduleEndTime must differ")
            if not self.schedule_days:
                raise ValueError("scheduleDays must contain at least one active weekday")
        return self


class TradingAutopilotUpdateRequest(StrictModel):
    enabled: bool | None = None
    interval_seconds: int | None = Field(default=None, alias="intervalSeconds", ge=10, le=3600)
    active_position_interval_seconds: int | None = Field(
        default=None, alias="activePositionIntervalSeconds", ge=10, le=300
    )
    align_to_candle_close: bool | None = Field(default=None, alias="alignToCandleClose")
    fast_profit_guard: bool | None = Field(default=None, alias="fastProfitGuard")
    auto_execute_plans: bool | None = Field(default=None, alias="autoExecutePlans")
    armed_plan_ttl_minutes: int | None = Field(
        default=None, alias="armedPlanTtlMinutes", ge=1, le=120
    )
    allow_open_position: bool | None = Field(default=None, alias="allowOpenPosition")
    allow_modify_sltp: bool | None = Field(default=None, alias="allowModifySltp")
    allow_close_position: bool | None = Field(default=None, alias="allowClosePosition")
    allow_pending_orders: bool | None = Field(default=None, alias="allowPendingOrders")
    adaptive_lot_sizing: bool | None = Field(default=None, alias="adaptiveLotSizing")
    strategy_prompt: str | None = Field(default=None, alias="strategyPrompt", max_length=8000)
    schedule_enabled: bool | None = Field(default=None, alias="scheduleEnabled")
    schedule_start_time: str | None = Field(default=None, alias="scheduleStartTime")
    schedule_end_time: str | None = Field(default=None, alias="scheduleEndTime")
    schedule_days: list[int] | None = Field(default=None, alias="scheduleDays")
    schedule_timezone: str | None = Field(default=None, alias="scheduleTimezone")
    clear_halt: bool = Field(default=False, alias="clearHalt")

    @field_validator("clear_halt", mode="before")
    @classmethod
    def _clear_halt_null_is_false(cls, value: Any) -> Any:
        return False if value is None else value

    @field_validator("schedule_start_time", "schedule_end_time")
    @classmethod
    def _validate_schedule_time_opt(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parse_hhmm(value)
        return value.strip()

    @field_validator("schedule_days")
    @classmethod
    def _validate_schedule_days_opt(cls, value: list[int] | None) -> list[int] | None:
        if value is None:
            return None
        return normalize_schedule_days(value)

    @field_validator("schedule_timezone")
    @classmethod
    def _validate_schedule_timezone_opt(cls, value: str | None) -> str | None:
        if value is None:
            return None
        resolve_schedule_tz(value)
        return value.strip()

    @model_validator(mode="after")
    def _validate_partial_schedule(self) -> TradingAutopilotUpdateRequest:
        if (
            self.schedule_days is not None
            and not self.schedule_days
            and self.schedule_enabled is not False
        ):
            raise ValueError("scheduleDays must contain at least one active weekday")
        if (
            self.schedule_start_time is not None
            and self.schedule_end_time is not None
            and self.schedule_start_time == self.schedule_end_time
            and self.schedule_enabled is not False
        ):
            raise ValueError("scheduleStartTime and scheduleEndTime must differ")
        return self


class TradingAutopilotLogItem(StrictModel):
    id: str
    cycle_number: int = Field(alias="cycleNumber", ge=0)
    session_id: str | None = Field(default=None, alias="sessionId")
    mode: TradingMode
    engine_type: str | None = Field(default=None, alias="engineType")
    model_name: str | None = Field(default=None, alias="modelName")
    provider_label: str = Field(alias="providerLabel")
    status: AutopilotCycleStatus
    latency_ms: int | None = Field(default=None, alias="latencyMs", ge=0)
    error_category: str | None = Field(default=None, alias="errorCategory")
    quota_reset_at: datetime | None = Field(default=None, alias="quotaResetAt")
    retry_at: datetime | None = Field(default=None, alias="retryAt")
    price_bid: str | None = Field(default=None, alias="priceBid")
    price_ask: str | None = Field(default=None, alias="priceAsk")
    analysis: str
    actions: list[dict[str, object]] = Field(default_factory=list)
    receipts: list[str] = Field(default_factory=list)
    plan_visuals: list[dict[str, object]] = Field(default_factory=list, alias="planVisuals")
    created_at: datetime = Field(alias="createdAt")


class TradingAutopilotAIHealth(StrictModel):
    status: Literal["ok", "error", "cooldown"]
    engine_type: str | None = Field(default=None, alias="engineType")
    model_name: str | None = Field(default=None, alias="modelName")
    error_category: str | None = Field(default=None, alias="errorCategory")
    quota_reset_at: datetime | None = Field(default=None, alias="quotaResetAt")
    retry_at: datetime | None = Field(default=None, alias="retryAt")
    checked_at: datetime = Field(alias="checkedAt")
    # True when the router answered with a fallback model (None = unknown since restart).
    fallback_used: bool | None = Field(default=None, alias="fallbackUsed")


class TradingAutopilotStatusPill(StrictModel):
    label: str
    label_id: str = Field(alias="labelId")
    until_wib: str | None = Field(default=None, alias="untilWib")


class TradingAutopilotDeskDecision(StrictModel):
    at: datetime
    kind: str  # "WAIT" | "SKIP" | "OPEN" | "AUDIT" | "REEVAL" | "LLM" | "RATCHET" | "HOLD"
    reason: str
    role: str | None = None
    model: str | None = None
    effort: str | None = None


class TradingAutopilotDeskTelemetry(StrictModel):
    state: str
    since: datetime
    until: datetime | None = None
    consecutive_ai_losses: int = Field(default=0, alias="consecutiveAiLosses")
    models_failed: bool = Field(default=False, alias="modelsFailed")
    entry_block_reason: str | None = Field(default=None, alias="entryBlockReason")
    next_llm_role: str | None = Field(default=None, alias="nextLlmRole")
    zone_low: float | None = Field(default=None, alias="zoneLow")
    zone_high: float | None = Field(default=None, alias="zoneHigh")
    regime_eligibility_score: float | None = Field(default=None, alias="regimeEligibilityScore")
    recent_decisions: list[TradingAutopilotDeskDecision] = Field(
        default_factory=list, alias="recentDecisions"
    )


class TradingAutopilotState(StrictModel):
    config: TradingAutopilotConfig
    phase: AutopilotPhase = "off"
    wind_down_reason: AutopilotWindDownReason | None = Field(default=None, alias="windDownReason")
    daily_loss_usd: str = Field(default="0.00", alias="dailyLossUsd")
    # dailyLossUsd is realized + floating of the day, cached from the last cycle or start; it is
    # not account.realizedPnlToday (realized only, live). This says how old the figure is.
    daily_loss_checked_at: datetime | None = Field(default=None, alias="dailyLossCheckedAt")
    daily_loss_limit_reached: bool = Field(default=False, alias="dailyLossLimitReached")
    running: bool = False
    halt_active: bool = Field(default=False, alias="haltActive")
    active_guard_mode: bool = Field(default=False, alias="activeGuardMode")
    effective_interval_seconds: int = Field(
        default=30, alias="effectiveIntervalSeconds", ge=5, le=3600
    )
    current_activity: str | None = Field(default=None, alias="currentActivity")
    cycles_count: int = Field(default=0, alias="cyclesCount", ge=0)
    actions_executed_count: int = Field(default=0, alias="actionsExecutedCount", ge=0)
    last_cycle_at: datetime | None = Field(default=None, alias="lastCycleAt")
    next_cycle_at: datetime | None = Field(default=None, alias="nextCycleAt")
    schedule_active_now: bool = Field(default=False, alias="scheduleActiveNow")
    schedule_paused_until_next_window: bool = Field(
        default=False, alias="schedulePausedUntilNextWindow"
    )
    next_scheduled_start_at: datetime | None = Field(default=None, alias="nextScheduledStartAt")
    next_scheduled_stop_at: datetime | None = Field(default=None, alias="nextScheduledStopAt")
    last_status: AutopilotCycleStatus = Field(default="idle", alias="lastStatus")
    last_summary: str | None = Field(default=None, alias="lastSummary")
    last_error: str | None = Field(default=None, alias="lastError")
    ai_health: TradingAutopilotAIHealth | None = Field(default=None, alias="aiHealth")
    recent_logs: list[TradingAutopilotLogItem] = Field(default_factory=list, alias="recentLogs")
    status_pill: TradingAutopilotStatusPill | None = Field(default=None, alias="statusPill")
    desk: TradingAutopilotDeskTelemetry | None = None
