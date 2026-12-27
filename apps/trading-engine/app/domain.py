"""Core trading domain types, Decimal helpers, and unified TradingAdapter protocol.

ExnessRealAdapter (mode ``real``) and NoAccountAdapter (mode ``none``) implement
TradingAdapter so bot, risk guard and UI logic do not depend on which one is active.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import (
    ROUND_CEILING,
    ROUND_FLOOR,
    ROUND_HALF_UP,
    Decimal,
    InvalidOperation,
)
from typing import Literal, Protocol, runtime_checkable

from app.instruments import get_instrument_profile
from app.schemas.trading import (
    Timeframe,
    TradingAccount,
    TradingCandlesResponse,
    TradingHistoryResponse,
    TradingMode,
    TradingModifyOrderRequest,
    TradingOpenPositionRequest,
    TradingOperationAck,
    TradingOrder,
    TradingPlaceOrderRequest,
    TradingPosition,
    TradingQuote,
)

ZERO = Decimal("0")
HUNDRED = Decimal("100")
XAU_CONTRACT_SIZE = Decimal("100")
Q2 = Decimal("0.01")
Q3 = Decimal("0.001")
ROUNDTRIP_COMMISSION_PER_LOT_USD = {"raw_spread": Decimal("7.00"), "zero": Decimal("11.00")}
BE_ADVERSE_FILL_ALLOWANCE = Decimal("0.15")
_SAFE_RESOURCE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def compute_true_breakeven(
    *,
    side: str,
    open_price: Decimal,
    volume: Decimal,
    spread_usd: Decimal = ZERO,
    commission_usd: Decimal = ZERO,
    swap_usd: Decimal = ZERO,
    contract_size: Decimal | None = None,
    point_digits: int | None = None,
    account_type: str = "standard",
    close_commission_usd: Decimal | None = None,
    instrument: str | None = None,
    adverse_fill_allowance: Decimal | None = None,
) -> tuple[Decimal, Decimal]:
    """Return a BE+ stop level and estimated USD costs including an adverse-fill allowance.

    The opening fill and executable exit quote already account for spread. Commission
    on an open position is the observed opening charge. Use a known exit charge when
    available and a conservative round-trip estimate otherwise. Stop fills can move
    past the stop level by more than the configured allowance.
    """
    del spread_usd  # Preserved for existing callers.
    profile = get_instrument_profile(instrument) if instrument is not None else None
    eff_contract_size = (
        contract_size
        if contract_size is not None
        else (profile.contract_size if profile is not None else XAU_CONTRACT_SIZE)
    )
    eff_point_digits = (
        point_digits
        if point_digits is not None
        else (profile.point_digits if profile is not None else 2)
    )
    eff_adverse = (
        adverse_fill_allowance
        if adverse_fill_allowance is not None
        else (
            profile.be_adverse_fill_allowance if profile is not None else BE_ADVERSE_FILL_ALLOWANCE
        )
    )

    quant = Decimal("10") ** (-eff_point_digits)
    fallback_min = profile.volume_min if profile is not None else Decimal("0.01")
    vol = volume if volume > ZERO else fallback_min
    usd_per_price = vol * eff_contract_size

    open_commission = abs(commission_usd)
    if close_commission_usd is not None:
        roundtrip_commission = open_commission + abs(close_commission_usd)
    else:
        account = (account_type or "standard").strip().lower()
        if profile is not None:
            preset = profile.roundtrip_commission_per_lot(account)
        else:
            preset = ROUNDTRIP_COMMISSION_PER_LOT_USD.get(account, ZERO)
        roundtrip_commission = max(open_commission * 2, vol * preset)

    # Price movement is converted to USD using the active contract size.
    # Keep sub-cent precision for cent accounts until rendering or ledger settlement.
    fee_buffer_usd = roundtrip_commission + max(ZERO, -swap_usd) + usd_per_price * eff_adverse
    price_offset = fee_buffer_usd / usd_per_price
    if side == "buy":
        true_be_price = (open_price + price_offset).quantize(quant, rounding=ROUND_CEILING)
    else:
        true_be_price = (open_price - price_offset).quantize(quant, rounding=ROUND_FLOOR)
    return true_be_price, fee_buffer_usd


def validate_resource_id(value: str, *, name: str = "id") -> str:
    """Reject empty IDs, path traversal ('..'), slashes, or query/control characters."""
    cleaned = str(value).strip()
    if not cleaned or ".." in cleaned or not _SAFE_RESOURCE_ID_RE.match(cleaned):
        raise ValueError(f"Invalid {name}: {value!r}")
    return cleaned


def compute_hedged_used_margin(
    *,
    buy_vol: Decimal,
    buy_notional: Decimal,
    sell_vol: Decimal,
    sell_notional: Decimal,
    contract_size: Decimal,
    leverage: Decimal,
    quantum: Decimal = Q2,
) -> Decimal:
    """Compute Exness hedged margin: 0% when fully hedged, net unhedged leg otherwise."""
    if leverage <= ZERO:
        raise ValueError("leverage must be positive")
    if buy_vol > sell_vol and buy_vol > ZERO:
        unhedged = buy_vol - sell_vol
        avg_open = buy_notional / buy_vol
        return ((unhedged * contract_size * avg_open) / leverage).quantize(
            quantum, rounding=ROUND_HALF_UP
        )
    if sell_vol > buy_vol and sell_vol > ZERO:
        unhedged = sell_vol - buy_vol
        avg_open = sell_notional / sell_vol
        return ((unhedged * contract_size * avg_open) / leverage).quantize(
            quantum, rounding=ROUND_HALF_UP
        )
    return ZERO


def parse_decimal(value: str | int | float | Decimal, *, name: str = "value") -> Decimal:
    """Parse a finite Decimal safely; rejects NaN, Infinity, and booleans."""
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a decimal number, not bool")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except (InvalidOperation, ValueError, AttributeError) as exc:
        raise ValueError(f"{name} is not a valid decimal: {value!r}") from exc
    if not dec.is_finite():
        raise ValueError(f"{name} must be finite")
    return dec


def fmt_money(value: Decimal) -> str:
    return f"{value.quantize(Q2, rounding=ROUND_HALF_UP):.2f}"


def fmt_ledger_money(value: Decimal) -> str:
    """Serialize the internal USD ledger, preserving fractions needed by converted accounts."""
    if value == value.quantize(Q2, rounding=ROUND_HALF_UP):
        return fmt_money(value)
    return format(value.normalize(), "f")


def fmt_spread_cost_usd(value: Decimal) -> str:
    """Format spread cost USD preserving 3-4 decimals when sub-cent precision matters."""
    q4 = abs(value).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    q2 = q4.quantize(Q2, rounding=ROUND_HALF_UP)
    if q4 == q2:
        return f"{q2:.2f}"
    stripped = f"{q4:.4f}".rstrip("0")
    return stripped if len(stripped.split(".")[1]) >= 2 else f"{q4:.2f}"


def fmt_price(value: Decimal, point_digits: int = 2) -> str:
    quant = Decimal("10") ** (-point_digits)
    return f"{value.quantize(quant, rounding=ROUND_HALF_UP):.{point_digits}f}"


def fmt_lot(value: Decimal) -> str:
    return f"{value.quantize(Q2, rounding=ROUND_HALF_UP):.2f}"


def utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class TickSnapshot:
    """Normalized live Bid/Ask tick with explicit provenance for staleness enforcement."""

    instrument: str
    bid: Decimal
    ask: Decimal
    point_digits: int
    source_timestamp: datetime
    observed_at: datetime
    # exness_rest: Exness REST M1 bid/ask poll of a non-active instrument (Python bots)
    source: Literal["exness_ws", "simulated_fallback", "exness_rest"]

    @property
    def point_size(self) -> Decimal:
        return Decimal("10") ** (-self.point_digits)

    @property
    def spread_price(self) -> Decimal:
        return self.ask - self.bid

    @property
    def spread_usd(self) -> Decimal:
        return self.ask - self.bid

    @property
    def spread_points(self) -> Decimal:
        return (self.ask - self.bid) / self.point_size

    def spread_cost_usd(
        self,
        contract_size: Decimal | None = None,
        lot: Decimal | None = None,
    ) -> Decimal:
        """Compute actual spread cost in USD at ref lot (defaults to profile min lot)."""
        profile = get_instrument_profile(self.instrument)
        return profile.spread_cost_usd(
            self.spread_price,
            volume=lot,
            contract_size=contract_size,
        )

    def age_ms(self, now: datetime | None = None) -> int:
        ref = now or utc_now()
        delta = (ref - self.observed_at).total_seconds() * 1000
        return max(0, int(delta))

    def is_stale(self, max_age_ms: int, now: datetime | None = None) -> bool:
        return self.age_ms(now) > max_age_ms

    def to_schema(
        self,
        max_age_ms: int = 5000,
        now: datetime | None = None,
        *,
        contract_size: Decimal | None = None,
        ref_lot: Decimal | None = None,
        median_spread: float | None = None,
    ) -> TradingQuote:
        age = self.age_ms(now)
        profile = get_instrument_profile(self.instrument)
        lot = ref_lot if ref_lot is not None and ref_lot > ZERO else profile.volume_min
        sp = self.spread_price
        sp_str = fmt_price(sp, self.point_digits)
        cost = self.spread_cost_usd(contract_size=contract_size, lot=lot)
        med_str: str | None = None
        ratio: float | None = None
        if median_spread is not None and median_spread > 0:
            med_str = fmt_price(Decimal(str(median_spread)), self.point_digits)
            ratio = round(float(sp) / median_spread, 2)
        return TradingQuote(
            instrument=self.instrument,
            bid=fmt_price(self.bid, self.point_digits),
            ask=fmt_price(self.ask, self.point_digits),
            spreadUsd=sp_str,
            spreadPrice=sp_str,
            spreadPoints=fmt_money(self.spread_points),
            spreadCostUsd=fmt_spread_cost_usd(cost),
            spreadCostLot=fmt_lot(lot),
            medianSpreadPrice=med_str,
            spreadRatio=ratio,
            sourceTimestamp=self.source_timestamp,
            observedAt=self.observed_at,
            ageMs=age,
            isStale=age > max_age_ms,
        )


@dataclass(frozen=True, slots=True)
class InstrumentSpec:
    """Per-instrument Exness validation spec (XAU/USD defaults when offline)."""

    instrument: str = "XAUUSD"
    point_digits: int = 2
    contract_size: Decimal = XAU_CONTRACT_SIZE
    volume_min: Decimal = Decimal("0.01")
    volume_max: Decimal = Decimal("200.00")
    volume_step: Decimal = Decimal("0.01")
    calc_mode: str = "cfd_leverage"
    trade_mode: str = "enabled"
    exec_mode: str = "market"
    # Optional live broker fields (None when Exness does not report them)
    tick_size: Decimal | None = None
    tick_value: Decimal | None = None
    commission_roundtrip: Decimal | None = None
    profit_currency: str = ""

    def in_usd(self) -> InstrumentSpec:
        """The spec the engine calculates with: ``contract_size`` as USD per 1.00 price move."""
        value = get_instrument_profile(self.instrument).in_usd(self.contract_size)
        return self if value == self.contract_size else replace(self, contract_size=value)


@runtime_checkable
class TradingAdapter(Protocol):
    """Execution & query interface of an attached Exness account (or none)."""

    @property
    def mode(self) -> TradingMode: ...

    async def get_account(self, quote: TickSnapshot | None) -> TradingAccount: ...

    async def get_candles(
        self,
        timeframe: Timeframe,
        count: int = 200,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> TradingCandlesResponse: ...

    async def list_positions(self, quote: TickSnapshot | None) -> list[TradingPosition]: ...

    async def open_position(
        self,
        req: TradingOpenPositionRequest,
        quote: TickSnapshot,
        client_request_id: str,
    ) -> TradingOperationAck: ...

    async def close_position(
        self,
        position_id: str,
        volume: Decimal | None,
        quote: TickSnapshot | None,
        client_request_id: str,
    ) -> TradingOperationAck: ...

    async def list_orders(self) -> list[TradingOrder]: ...

    async def place_order(
        self,
        req: TradingPlaceOrderRequest,
        quote: TickSnapshot,
        client_request_id: str,
    ) -> TradingOperationAck: ...

    async def modify_order(
        self,
        order_id: str,
        req: TradingModifyOrderRequest,
        client_request_id: str,
    ) -> TradingOperationAck: ...

    async def cancel_order(
        self,
        order_id: str,
        client_request_id: str,
    ) -> TradingOperationAck: ...

    async def list_history(
        self,
        limit: int = 50,
        cursor: str | None = None,
        kind: str = "all",
    ) -> TradingHistoryResponse: ...
