"""Canonical multi-instrument specification registry for Nyxholm Trading Engine.

Supports single-active switching across:
- XAUUSD (Gold vs US Dollar)
- BTCUSD (Bitcoin vs US Dollar)
- ETHUSD (Ethereum vs US Dollar)
- EURUSD (Euro vs US Dollar)
- XAGUSD (Silver vs US Dollar)
- GBPUSD (British Pound vs US Dollar)
- USDJPY (US Dollar vs Japanese Yen)

Every instrument defines its broker contract specs, Exness symbol-suffix candidates,
price-digit precision, valid price bounds, and price-scale thresholds so quant
indicators, risk guard, Fast Profit Guard (Fibonacci SL+), armed plans, and AI
prompts all adapt automatically without hardcoded XAUUSD price assumptions.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal
from zoneinfo import ZoneInfo

InstrumentCategory = Literal["metal", "crypto", "forex"]
CanonicalInstrument = Literal[
    "XAUUSD", "BTCUSD", "ETHUSD", "EURUSD", "XAGUSD", "GBPUSD", "USDJPY"
]

SUPPORTED_INSTRUMENTS: tuple[CanonicalInstrument, ...] = (
    "XAUUSD",
    "BTCUSD",
    "ETHUSD",
    "EURUSD",
    "XAGUSD",
    "GBPUSD",
    "USDJPY",
)

DEFAULT_INSTRUMENT: CanonicalInstrument = "XAUUSD"

_EXNESS_SUFFIXES: tuple[str, ...] = (
    "",
    "m",
    "c",
    "z",
    "r",
    ".",
    "-m",
    "-c",
    "-z",
    "-r",
    "_m",
    "_c",
    "_z",
    "_r",
)

_KNOWN_PREFIX_RE = re.compile(
    r"^(XAUUSD|BTCUSD|ETHUSD|EURUSD|XAGUSD|GBPUSD|USDJPY)(?:[._-]?[A-Za-z0-9]{0,4})?$",
    re.IGNORECASE,
)

# Latest price of the instruments that are not quoted in USD, from the live quotes.
_QUOTED_AT: dict[str, Decimal] = {}


def note_price(symbol: str | None, price: Decimal) -> None:
    """Remember the price that turns the quote currency of ``symbol`` into USD."""
    profile = get_instrument_profile(symbol)
    if profile.quote_currency != "USD" and price > 0 and is_supported_instrument(symbol):
        _QUOTED_AT[profile.symbol] = price


@dataclass(frozen=True)
class InstrumentProfile:
    """Complete broker & strategy profile for a canonical trading instrument."""

    symbol: CanonicalInstrument
    display_name: str
    short_label: str
    description: str
    category: InstrumentCategory
    quote_prefix: str  # "$" for USD-priced commodities/crypto, "" for FX ratios like EUR/USD

    # Precision & contract specs
    point_digits: int
    allowed_digits: tuple[int, ...]
    pip_size: Decimal
    lot_size: Decimal  # units of the base asset in one lot
    cent_lot_size: Decimal
    supports_cent: bool
    volume_min: Decimal
    volume_max: Decimal
    volume_step: Decimal

    # Broker fee / swap / leverage defaults
    default_swap_long: Decimal
    default_swap_short: Decimal
    commission_raw_roundtrip: Decimal
    commission_zero_roundtrip: Decimal
    hmr_max_leverage: int
    is_24x7: bool
    default_max_leverage: int
    default_max_lot: Decimal
    default_max_spread_cost_usd: Decimal
    default_min_room_to_target: Decimal
    typical_sl_price_min: Decimal
    typical_sl_price_max: Decimal
    default_allow_pending_orders: bool

    # Parser / sanity bounds
    price_min: float
    price_max: float
    max_zone_width: float

    # Price-scale thresholds (in native quote price units)
    fib_unit: Decimal
    be_adverse_fill_allowance: Decimal
    sl_plus_buffer: Decimal
    min_sl_floor: Decimal
    default_max_spread: Decimal
    default_max_entry_drift: Decimal
    wide_spread_warn: Decimal
    urgent_price_move: Decimal
    urgent_sl_tp_proximity: Decimal
    fast_guard_min_step: Decimal
    armed_max_chase: Decimal
    armed_stale_distance: Decimal
    plan_lock_tolerance: Decimal
    min_sl_distance: Decimal
    default_sl_dist: Decimal
    default_tp_dist: Decimal
    auto_limit_risk_cap: Decimal

    # Quant & chart structure scale thresholds
    fvg_min_size: dict[str, Decimal]
    volume_profile_bin: Decimal
    zone_pad: Decimal
    zone_eps: Decimal
    fallback_atr: Decimal
    liquidity_tol_floor: Decimal
    tweezer_floor: Decimal
    pin_min_body: Decimal
    macd_eps: Decimal

    # USD/JPY moves in yen. ``reference_price`` only counts until the first live quote.
    quote_currency: str = "USD"
    reference_price: Decimal | None = None

    def in_usd(self, lot_size: Decimal, at: Decimal | None = None) -> Decimal:
        """USD per 1.00 price move of ``lot_size`` units, at price ``at`` (default: the latest).

        For a USD quote that is the lot size itself. Everything that multiplies a price move by
        a contract size uses this figure, so risk, PnL, spread and margin are always in USD."""
        if self.quote_currency == "USD":
            return lot_size
        price = at or _QUOTED_AT.get(self.symbol) or self.reference_price
        assert price, self.symbol
        return (lot_size / price).quantize(Decimal("0.000001"))

    @property
    def contract_size(self) -> Decimal:
        return self.in_usd(self.lot_size)

    @property
    def cent_contract_size(self) -> Decimal:
        return self.in_usd(self.cent_lot_size)

    def broker_candidates(self) -> tuple[str, ...]:
        """Return Exness symbol candidates in preference order."""
        return tuple(f"{self.symbol}{suffix}" for suffix in _EXNESS_SUFFIXES)

    def effective_lot_size(self, account_type: str = "standard") -> Decimal:
        """Units in one lot of an account type, as the broker states them."""
        if account_type == "standard_cent" and self.supports_cent:
            return self.cent_lot_size
        return self.lot_size

    def effective_contract_size(self, account_type: str = "standard") -> Decimal:
        """USD per 1.00 price move of one lot of an account type."""
        return self.in_usd(self.effective_lot_size(account_type))

    def roundtrip_commission_per_lot(self, account_type: str = "standard") -> Decimal:
        if account_type == "raw_spread":
            return self.commission_raw_roundtrip
        if account_type == "zero":
            return self.commission_zero_roundtrip
        return Decimal("0")

    def commission_per_lot_side(self, account_type: str = "standard") -> Decimal:
        """Return official Exness per-lot per-side commission in USD."""
        rt = self.roundtrip_commission_per_lot(account_type)
        if rt == Decimal("0"):
            return Decimal("0.00")
        return (rt / Decimal("2")).normalize()

    def format_price(self, value: Decimal | float | int | str, digits: int | None = None) -> str:
        """Format a price with this instrument's decimal precision."""
        d = self.point_digits if digits is None else digits
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
        return f"{dec:.{d}f}"

    def format_quote_amount(
        self, value: Decimal | float | int | str, digits: int | None = None
    ) -> str:
        """Format a price with optional quote prefix (e.g. $3650.00 vs 1.08500)."""
        formatted = self.format_price(value, digits=digits)
        return f"{self.quote_prefix}{formatted}" if self.quote_prefix else formatted

    def value_per_price_unit(
        self, volume: Decimal, contract_size: Decimal | None = None
    ) -> Decimal:
        """Return USD PnL per 1.00 quote price unit move for the given lot volume."""
        cs = contract_size if contract_size is not None else self.contract_size
        return abs(cs * volume)

    def pnl_usd(
        self,
        price_delta: Decimal,
        volume: Decimal,
        contract_size: Decimal | None = None,
    ) -> Decimal:
        """Return USD PnL magnitude for price_delta at volume lots."""
        return abs(price_delta) * self.value_per_price_unit(volume, contract_size=contract_size)

    def price_distance_for_usd(
        self,
        target_usd: Decimal,
        volume: Decimal,
        contract_size: Decimal | None = None,
    ) -> Decimal:
        """Convert a target USD risk/profit into quote price distance, rounded to point_digits."""
        denom = self.value_per_price_unit(volume, contract_size=contract_size)
        if denom <= Decimal("0"):
            return Decimal("0")
        step = Decimal("1").scaleb(-self.point_digits)
        return (abs(target_usd) / denom).quantize(step, rounding=ROUND_HALF_UP)

    def spread_cost_usd(
        self,
        spread_price: Decimal,
        volume: Decimal | None = None,
        contract_size: Decimal | None = None,
    ) -> Decimal:
        """Return actual spread cost in USD for spread_price at volume (default volume_min)."""
        vol = volume if volume is not None and volume > Decimal("0") else self.volume_min
        return abs(spread_price) * self.value_per_price_unit(vol, contract_size=contract_size)

    def default_risk_limits_dict(self) -> dict[str, Any]:
        """Return canonical per-instrument risk limits aligned with Exness Standard specs."""
        return {
            "instrument": self.symbol,
            "maxLotPerTrade": f"{self.default_max_lot:.2f}",
            "maxSpreadPrice": self.format_price(self.default_max_spread),
            "maxSpreadCostUsd": f"{self.default_max_spread_cost_usd:.2f}",
            "maxEntryDriftPrice": self.format_price(self.default_max_entry_drift),
            "maxChasePrice": self.format_price(self.armed_max_chase),
            "minRoomToTargetPrice": self.format_price(self.default_min_room_to_target),
            "allowPendingOrders": self.default_allow_pending_orders,
            "maxTotalLots": f"{self.default_max_lot:.2f}",
        }


INSTRUMENT_PROFILES: dict[CanonicalInstrument, InstrumentProfile] = {
    "XAUUSD": InstrumentProfile(
        symbol="XAUUSD",
        display_name="XAU/USD",
        short_label="XAU",
        description="Gold vs US Dollar",
        category="metal",
        quote_prefix="$",
        point_digits=2,
        allowed_digits=(2, 3),
        pip_size=Decimal("0.01"),
        lot_size=Decimal("100"),
        cent_lot_size=Decimal("1"),
        supports_cent=True,
        volume_min=Decimal("0.01"),
        volume_max=Decimal("200.00"),
        volume_step=Decimal("0.01"),
        default_swap_long=Decimal("-18.50"),
        default_swap_short=Decimal("4.20"),
        commission_raw_roundtrip=Decimal("7.00"),
        commission_zero_roundtrip=Decimal("11.00"),
        hmr_max_leverage=200,
        is_24x7=False,
        default_max_leverage=2000,
        default_max_lot=Decimal("0.01"),
        default_max_spread_cost_usd=Decimal("0.35"),
        default_min_room_to_target=Decimal("3.50"),
        typical_sl_price_min=Decimal("1.25"),
        typical_sl_price_max=Decimal("2.00"),
        default_allow_pending_orders=False,
        price_min=500.0,
        price_max=20000.0,
        max_zone_width=50.0,
        fib_unit=Decimal("1.00"),
        be_adverse_fill_allowance=Decimal("0.15"),
        sl_plus_buffer=Decimal("0.20"),
        min_sl_floor=Decimal("0.20"),
        default_max_spread=Decimal("0.35"),
        default_max_entry_drift=Decimal("0.60"),
        wide_spread_warn=Decimal("0.35"),
        urgent_price_move=Decimal("1.20"),
        urgent_sl_tp_proximity=Decimal("0.40"),
        fast_guard_min_step=Decimal("0.15"),
        armed_max_chase=Decimal("0.60"),
        armed_stale_distance=Decimal("4.50"),
        plan_lock_tolerance=Decimal("0.30"),
        min_sl_distance=Decimal("1.50"),
        default_sl_dist=Decimal("1.50"),
        default_tp_dist=Decimal("2.45"),
        auto_limit_risk_cap=Decimal("1.80"),
        fvg_min_size={
            "M1": Decimal("0.30"),
            "M5": Decimal("0.50"),
            "M15": Decimal("1.00"),
            "H1": Decimal("1.50"),
            "H4": Decimal("2.00"),
        },
        volume_profile_bin=Decimal("0.50"),
        zone_pad=Decimal("0.15"),
        zone_eps=Decimal("0.02"),
        fallback_atr=Decimal("1.40"),
        liquidity_tol_floor=Decimal("0.35"),
        tweezer_floor=Decimal("0.20"),
        pin_min_body=Decimal("0.01"),
        macd_eps=Decimal("0.01"),
    ),
    "BTCUSD": InstrumentProfile(
        symbol="BTCUSD",
        display_name="BTC/USD",
        short_label="BTC",
        description="Bitcoin vs US Dollar",
        category="crypto",
        quote_prefix="$",
        point_digits=2,
        allowed_digits=(2,),
        pip_size=Decimal("0.1"),
        lot_size=Decimal("1"),
        cent_lot_size=Decimal("0.01"),
        supports_cent=True,
        volume_min=Decimal("0.01"),
        volume_max=Decimal("200.00"),
        volume_step=Decimal("0.01"),
        default_swap_long=Decimal("0.00"),
        default_swap_short=Decimal("0.00"),
        commission_raw_roundtrip=Decimal("4.00"),
        commission_zero_roundtrip=Decimal("8.75"),
        hmr_max_leverage=200,
        is_24x7=True,
        default_max_leverage=400,
        default_max_lot=Decimal("0.01"),
        default_max_spread_cost_usd=Decimal("0.25"),
        default_min_room_to_target=Decimal("250.00"),
        typical_sl_price_min=Decimal("100.00"),
        typical_sl_price_max=Decimal("200.00"),
        default_allow_pending_orders=False,
        price_min=10000.0,
        price_max=500000.0,
        max_zone_width=5000.0,
        fib_unit=Decimal("100.00"),
        be_adverse_fill_allowance=Decimal("15.00"),
        sl_plus_buffer=Decimal("20.00"),
        min_sl_floor=Decimal("25.00"),
        default_max_spread=Decimal("25.00"),
        default_max_entry_drift=Decimal("60.00"),
        wide_spread_warn=Decimal("25.00"),
        urgent_price_move=Decimal("120.00"),
        urgent_sl_tp_proximity=Decimal("40.00"),
        fast_guard_min_step=Decimal("15.00"),
        armed_max_chase=Decimal("60.00"),
        armed_stale_distance=Decimal("450.00"),
        plan_lock_tolerance=Decimal("30.00"),
        min_sl_distance=Decimal("150.00"),
        default_sl_dist=Decimal("150.00"),
        default_tp_dist=Decimal("245.00"),
        auto_limit_risk_cap=Decimal("180.00"),
        fvg_min_size={
            "M1": Decimal("30.00"),
            "M5": Decimal("50.00"),
            "M15": Decimal("100.00"),
            "H1": Decimal("150.00"),
            "H4": Decimal("200.00"),
        },
        volume_profile_bin=Decimal("50.00"),
        zone_pad=Decimal("15.00"),
        zone_eps=Decimal("2.00"),
        fallback_atr=Decimal("140.00"),
        liquidity_tol_floor=Decimal("35.00"),
        tweezer_floor=Decimal("20.00"),
        pin_min_body=Decimal("1.00"),
        macd_eps=Decimal("1.00"),
    ),
    "ETHUSD": InstrumentProfile(
        symbol="ETHUSD",
        display_name="ETH/USD",
        short_label="ETH",
        description="Ethereum vs US Dollar",
        category="crypto",
        quote_prefix="$",
        point_digits=2,
        allowed_digits=(2,),
        pip_size=Decimal("0.1"),
        lot_size=Decimal("1"),
        cent_lot_size=Decimal("0.01"),
        supports_cent=True,
        volume_min=Decimal("0.10"),
        volume_max=Decimal("2000.00"),
        volume_step=Decimal("0.01"),
        default_swap_long=Decimal("0.00"),
        default_swap_short=Decimal("0.00"),
        commission_raw_roundtrip=Decimal("0.50"),
        commission_zero_roundtrip=Decimal("1.00"),
        hmr_max_leverage=200,
        is_24x7=True,
        default_max_leverage=400,
        default_max_lot=Decimal("0.10"),
        default_max_spread_cost_usd=Decimal("0.40"),
        default_min_room_to_target=Decimal("35.00"),
        typical_sl_price_min=Decimal("12.50"),
        typical_sl_price_max=Decimal("20.00"),
        default_allow_pending_orders=False,
        price_min=200.0,
        price_max=50000.0,
        max_zone_width=500.0,
        fib_unit=Decimal("10.00"),
        be_adverse_fill_allowance=Decimal("1.50"),
        sl_plus_buffer=Decimal("2.00"),
        min_sl_floor=Decimal("2.50"),
        default_max_spread=Decimal("4.00"),
        default_max_entry_drift=Decimal("6.00"),
        wide_spread_warn=Decimal("3.50"),
        urgent_price_move=Decimal("12.00"),
        urgent_sl_tp_proximity=Decimal("4.00"),
        fast_guard_min_step=Decimal("1.50"),
        armed_max_chase=Decimal("6.00"),
        armed_stale_distance=Decimal("45.00"),
        plan_lock_tolerance=Decimal("3.00"),
        min_sl_distance=Decimal("15.00"),
        default_sl_dist=Decimal("15.00"),
        default_tp_dist=Decimal("24.50"),
        auto_limit_risk_cap=Decimal("18.00"),
        fvg_min_size={
            "M1": Decimal("3.00"),
            "M5": Decimal("5.00"),
            "M15": Decimal("10.00"),
            "H1": Decimal("15.00"),
            "H4": Decimal("20.00"),
        },
        volume_profile_bin=Decimal("5.00"),
        zone_pad=Decimal("1.50"),
        zone_eps=Decimal("0.20"),
        fallback_atr=Decimal("14.00"),
        liquidity_tol_floor=Decimal("3.50"),
        tweezer_floor=Decimal("2.00"),
        pin_min_body=Decimal("0.10"),
        macd_eps=Decimal("0.10"),
    ),
    "EURUSD": InstrumentProfile(
        symbol="EURUSD",
        display_name="EUR/USD",
        short_label="EUR",
        description="Euro vs US Dollar",
        category="forex",
        quote_prefix="",
        point_digits=5,
        allowed_digits=(4, 5),
        pip_size=Decimal("0.0001"),
        lot_size=Decimal("100000"),
        cent_lot_size=Decimal("1000"),
        supports_cent=True,
        volume_min=Decimal("0.01"),
        volume_max=Decimal("200.00"),
        volume_step=Decimal("0.01"),
        default_swap_long=Decimal("-7.50"),
        default_swap_short=Decimal("2.10"),
        commission_raw_roundtrip=Decimal("7.00"),
        commission_zero_roundtrip=Decimal("0.10"),
        hmr_max_leverage=200,
        is_24x7=False,
        default_max_leverage=2000,
        default_max_lot=Decimal("0.01"),
        default_max_spread_cost_usd=Decimal("0.25"),
        default_min_room_to_target=Decimal("0.00250"),
        typical_sl_price_min=Decimal("0.00100"),
        typical_sl_price_max=Decimal("0.00200"),
        default_allow_pending_orders=False,
        price_min=0.5,
        price_max=2.5,
        max_zone_width=0.05,
        fib_unit=Decimal("0.00100"),
        be_adverse_fill_allowance=Decimal("0.00015"),
        sl_plus_buffer=Decimal("0.00020"),
        min_sl_floor=Decimal("0.00030"),
        default_max_spread=Decimal("0.00025"),
        default_max_entry_drift=Decimal("0.00040"),
        wide_spread_warn=Decimal("0.00020"),
        urgent_price_move=Decimal("0.00120"),
        urgent_sl_tp_proximity=Decimal("0.00040"),
        fast_guard_min_step=Decimal("0.00015"),
        armed_max_chase=Decimal("0.00050"),
        armed_stale_distance=Decimal("0.00450"),
        plan_lock_tolerance=Decimal("0.00030"),
        min_sl_distance=Decimal("0.00100"),
        default_sl_dist=Decimal("0.00120"),
        default_tp_dist=Decimal("0.00200"),
        auto_limit_risk_cap=Decimal("0.00180"),
        fvg_min_size={
            "M1": Decimal("0.00020"),
            "M5": Decimal("0.00035"),
            "M15": Decimal("0.00060"),
            "H1": Decimal("0.00100"),
            "H4": Decimal("0.00150"),
        },
        volume_profile_bin=Decimal("0.00050"),
        zone_pad=Decimal("0.00015"),
        zone_eps=Decimal("0.00002"),
        fallback_atr=Decimal("0.00120"),
        liquidity_tol_floor=Decimal("0.00030"),
        tweezer_floor=Decimal("0.00020"),
        pin_min_body=Decimal("0.00001"),
        macd_eps=Decimal("0.00001"),
    ),
}


def _scaled(base: CanonicalInstrument, factor: str, step: str) -> dict[str, Any]:
    """The price-scale thresholds of ``base`` at another price level."""
    src, k, q = INSTRUMENT_PROFILES[base], Decimal(factor), Decimal(step)

    def at(value: Decimal) -> Decimal:
        return max(q, (value * k).quantize(q, rounding=ROUND_HALF_UP))

    out: dict[str, Any] = {name: at(getattr(src, name)) for name in _PRICE_SCALE_FIELDS}
    out["fvg_min_size"] = {tf: at(v) for tf, v in src.fvg_min_size.items()}
    out["max_zone_width"] = float(Decimal(str(src.max_zone_width)) * k)
    return out


_PRICE_SCALE_FIELDS = (
    "default_min_room_to_target", "typical_sl_price_min", "typical_sl_price_max", "fib_unit",
    "be_adverse_fill_allowance", "sl_plus_buffer", "min_sl_floor", "default_max_spread",
    "default_max_entry_drift", "wide_spread_warn", "urgent_price_move", "urgent_sl_tp_proximity",
    "fast_guard_min_step", "armed_max_chase", "armed_stale_distance", "plan_lock_tolerance",
    "min_sl_distance", "default_sl_dist", "default_tp_dist", "auto_limit_risk_cap",
    "volume_profile_bin", "zone_pad", "zone_eps", "fallback_atr", "liquidity_tol_floor",
    "tweezer_floor", "pin_min_body", "macd_eps",
)

# Silver moves about twice as much as gold in percent, and its spread is wider for its price.
INSTRUMENT_PROFILES["XAGUSD"] = replace(
    INSTRUMENT_PROFILES["XAUUSD"],
    symbol="XAGUSD",
    display_name="XAG/USD",
    short_label="XAG",
    description="Silver vs US Dollar",
    point_digits=3,
    allowed_digits=(2, 3, 4),
    pip_size=Decimal("0.001"),
    lot_size=Decimal("5000"),
    cent_lot_size=Decimal("50"),
    default_swap_long=Decimal("0"),
    default_swap_short=Decimal("0"),
    price_min=5.0,
    price_max=1000.0,
    **{
        **_scaled("XAUUSD", "0.04", "0.001"),
        "default_max_spread": Decimal("0.040"),
        "wide_spread_warn": Decimal("0.040"),
    },
    default_max_spread_cost_usd=Decimal("2.00"),
)
INSTRUMENT_PROFILES["GBPUSD"] = replace(
    INSTRUMENT_PROFILES["EURUSD"],
    symbol="GBPUSD",
    display_name="GBP/USD",
    short_label="GBP",
    description="British Pound vs US Dollar",
    default_swap_long=Decimal("0"),
    default_swap_short=Decimal("0"),
    default_max_spread_cost_usd=Decimal("0.30"),
    **_scaled("EURUSD", "1.2", "0.00001"),
)
INSTRUMENT_PROFILES["USDJPY"] = replace(
    INSTRUMENT_PROFILES["EURUSD"],
    symbol="USDJPY",
    display_name="USD/JPY",
    short_label="JPY",
    description="US Dollar vs Japanese Yen",
    quote_currency="JPY",
    reference_price=Decimal("150"),
    point_digits=3,
    allowed_digits=(2, 3),
    pip_size=Decimal("0.01"),
    default_swap_long=Decimal("0"),
    default_swap_short=Decimal("0"),
    price_min=50.0,
    price_max=400.0,
    **_scaled("EURUSD", "140", "0.001"),
)


def normalize_instrument(symbol: str | None) -> CanonicalInstrument:
    """Normalize a raw or broker-suffixed symbol (e.g. 'BTCUSDm', 'EUR/USD') to canonical."""
    raw = (symbol or "").strip().upper().replace("/", "").replace(" ", "")
    if not raw:
        return DEFAULT_INSTRUMENT
    match = _KNOWN_PREFIX_RE.match(raw)
    if match:
        canon = match.group(1)
        if canon in INSTRUMENT_PROFILES:
            return canon  # type: ignore[return-value]
    for canon in SUPPORTED_INSTRUMENTS:
        if raw.startswith(canon):
            return canon
    return DEFAULT_INSTRUMENT


def is_supported_instrument(symbol: str | None) -> bool:
    """Return True if the input maps cleanly to one of SUPPORTED_INSTRUMENTS."""
    raw = (symbol or "").strip().upper().replace("/", "").replace(" ", "")
    if not raw:
        return False
    match = _KNOWN_PREFIX_RE.match(raw)
    return bool(match and match.group(1) in INSTRUMENT_PROFILES)


def get_instrument_profile(symbol: str | None) -> InstrumentProfile:
    """Look up the InstrumentProfile for any canonical or broker-suffixed symbol."""
    return INSTRUMENT_PROFILES[normalize_instrument(symbol)]


_GOLD_VARIANT_RE = re.compile(r"^XAUUSD[A-Z0-9._-]{0,8}$")


def is_gold_variant(symbol: str | None) -> bool:
    """True for XAUUSD and every broker variant (XAUUSDc/m/r/z, dotted or suffixed)."""
    raw = (symbol or "").strip().upper().replace("/", "").replace(" ", "")
    return bool(_GOLD_VARIANT_RE.match(raw))


def pending_orders_allowed(symbol: str | None, allow_flag: bool) -> bool:
    """Effective pending/limit permission: gold variants never allow pending orders."""
    return bool(allow_flag) and not is_gold_variant(symbol)


def broker_symbol_variants(symbol: str | None) -> tuple[str, ...]:
    """Return uppercase broker symbol variants (e.g. XAUUSD, XAUUSDM, XAUUSDC, XAUUSDZ, ...)."""
    canon = normalize_instrument(symbol)
    variants: list[str] = []
    for suffix in _EXNESS_SUFFIXES:
        cand = f"{canon}{suffix}".upper()
        if cand not in variants:
            variants.append(cand)
    return tuple(variants)


_NY_TZ = ZoneInfo("America/New_York")
MarketHoursState = Literal["open", "closed_weekend", "closed_daily_break", "maintenance_caution"]


@dataclass(frozen=True)
class MarketHoursStatus:
    """Exness trading schedule status for a canonical instrument."""

    instrument: CanonicalInstrument
    is_open: bool
    is_24x7: bool
    status: MarketHoursState
    reason: str
    next_transition_utc: datetime | None = None


def _ny_to_utc(ny_date: Any, hour: int, minute: int = 0) -> datetime:
    dt_ny = datetime(ny_date.year, ny_date.month, ny_date.day, hour, minute, tzinfo=_NY_TZ)
    return dt_ny.astimezone(UTC)


def evaluate_market_hours(
    symbol: str | None,
    now: datetime | None = None,
) -> MarketHoursStatus:
    """Evaluate Exness market hours for ``symbol`` at ``now`` (UTC), handling US DST transitions."""
    profile = get_instrument_profile(symbol)
    canon = profile.symbol
    now_utc = (now or datetime.now(UTC)).astimezone(UTC)
    ny_now = now_utc.astimezone(_NY_TZ)

    if profile.is_24x7:
        is_summer = ny_now.utcoffset() == timedelta(hours=-4)
        start_utc = 4 if is_summer else 5
        end_utc = start_utc + 4
        if now_utc.weekday() in (5, 6) and start_utc <= now_utc.hour < end_utc:
            next_end = now_utc.replace(hour=end_utc, minute=0, second=0, microsecond=0)
            return MarketHoursStatus(
                instrument=canon,
                is_open=True,
                is_24x7=True,
                status="maintenance_caution",
                reason=(
                    f"{profile.display_name} 24/7 crypto market open; weekend maintenance "
                    f"caution window ({start_utc:02d}:00-{end_utc:02d}:00 UTC)."
                ),
                next_transition_utc=next_end,
            )
        return MarketHoursStatus(
            instrument=canon,
            is_open=True,
            is_24x7=True,
            status="open",
            reason=f"{profile.display_name} 24/7 crypto market open.",
            next_transition_utc=None,
        )

    wd = ny_now.weekday()
    hr = ny_now.hour
    ny_date = ny_now.date()

    if profile.category == "metal":
        if wd == 5:
            return MarketHoursStatus(
                instrument=canon,
                is_open=False,
                is_24x7=False,
                status="closed_weekend",
                reason=f"{profile.display_name} market closed for weekend (reopens Sun 18:00 NY).",
                next_transition_utc=_ny_to_utc(ny_date + timedelta(days=1), 18),
            )
        if wd == 6 and hr < 18:
            return MarketHoursStatus(
                instrument=canon,
                is_open=False,
                is_24x7=False,
                status="closed_weekend",
                reason=f"{profile.display_name} market closed for weekend (reopens Sun 18:00 NY).",
                next_transition_utc=_ny_to_utc(ny_date, 18),
            )
        if wd == 4 and hr >= 17:
            return MarketHoursStatus(
                instrument=canon,
                is_open=False,
                is_24x7=False,
                status="closed_weekend",
                reason=f"{profile.display_name} market closed for weekend (reopens Sun 18:00 NY).",
                next_transition_utc=_ny_to_utc(ny_date + timedelta(days=2), 18),
            )
        if wd in (0, 1, 2, 3) and hr == 17:
            return MarketHoursStatus(
                instrument=canon,
                is_open=False,
                is_24x7=False,
                status="closed_daily_break",
                reason=f"{profile.display_name} daily market break (17:00-18:00 NY).",
                next_transition_utc=_ny_to_utc(ny_date, 18),
            )
        close_date = ny_date if hr < 17 else (ny_date + timedelta(days=1))
        return MarketHoursStatus(
            instrument=canon,
            is_open=True,
            is_24x7=False,
            status="open",
            reason=f"{profile.display_name} metals session open.",
            next_transition_utc=_ny_to_utc(close_date, 17),
        )

    # Forex: closed Fri 17:00 NY through Sun 17:00 NY
    closed_msg = f"{profile.display_name} forex market closed for weekend (reopens Sun 17:00 NY)."
    if wd == 5:
        return MarketHoursStatus(
            instrument=canon,
            is_open=False,
            is_24x7=False,
            status="closed_weekend",
            reason=closed_msg,
            next_transition_utc=_ny_to_utc(ny_date + timedelta(days=1), 17),
        )
    if wd == 6 and hr < 17:
        return MarketHoursStatus(
            instrument=canon,
            is_open=False,
            is_24x7=False,
            status="closed_weekend",
            reason=closed_msg,
            next_transition_utc=_ny_to_utc(ny_date, 17),
        )
    if wd == 4 and hr >= 17:
        return MarketHoursStatus(
            instrument=canon,
            is_open=False,
            is_24x7=False,
            status="closed_weekend",
            reason=closed_msg,
            next_transition_utc=_ny_to_utc(ny_date + timedelta(days=2), 17),
        )
    days_to_fri = (4 - wd) % 7
    return MarketHoursStatus(
        instrument=canon,
        is_open=True,
        is_24x7=False,
        status="open",
        reason=f"{profile.display_name} 24/5 forex market open.",
        next_transition_utc=_ny_to_utc(ny_date + timedelta(days=days_to_fri), 17),
    )


def effective_exness_leverage(
    base_leverage: int,
    *,
    equity_usd: Decimal,
    instrument: str | None,
    hmr_active: bool = False,
) -> int:
    """Compute Exness dynamic leverage tier capped by instrument max and HMR (1:200)."""
    profile = get_instrument_profile(instrument)
    lev = min(max(2, int(base_leverage)), profile.default_max_leverage)
    if profile.category != "crypto":
        if equity_usd >= Decimal("30000"):
            lev = min(lev, 500)
        elif equity_usd >= Decimal("5000"):
            lev = min(lev, 1000)
        elif equity_usd >= Decimal("1000"):
            lev = min(lev, 2000)
    if hmr_active:
        lev = min(lev, profile.hmr_max_leverage)
    return max(2, lev)


def value_per_price_unit(
    symbol: str | None,
    volume: Decimal,
    contract_size: Decimal | None = None,
) -> Decimal:
    """Return USD PnL per 1.00 quote price unit move for ``symbol`` at ``volume`` lots."""
    return get_instrument_profile(symbol).value_per_price_unit(
        volume, contract_size=contract_size
    )


def pnl_usd(
    symbol: str | None,
    price_delta: Decimal,
    volume: Decimal,
    contract_size: Decimal | None = None,
) -> Decimal:
    """Return USD PnL magnitude for ``symbol`` given price movement and lot volume."""
    return get_instrument_profile(symbol).pnl_usd(
        price_delta, volume, contract_size=contract_size
    )


def price_distance_for_usd(
    symbol: str | None,
    target_usd: Decimal,
    volume: Decimal,
    contract_size: Decimal | None = None,
) -> Decimal:
    """Convert target USD into quote price distance for ``symbol``, quantized to point_digits."""
    return get_instrument_profile(symbol).price_distance_for_usd(
        target_usd, volume, contract_size=contract_size
    )


def spread_cost_usd(
    symbol: str | None,
    spread_price: Decimal,
    volume: Decimal | None = None,
    contract_size: Decimal | None = None,
) -> Decimal:
    """Return actual spread cost in USD for ``symbol`` at ``volume`` (defaults to volume_min)."""
    return get_instrument_profile(symbol).spread_cost_usd(
        spread_price, volume=volume, contract_size=contract_size
    )
