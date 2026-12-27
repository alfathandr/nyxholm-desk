"""Layer 3 runtime variables: live broker spec + Hard Risk Guard thresholds.

Every number the AI prompt or a strategy document needs (spread cap, room to target, chase
distance, lot sizes, commission) is derived here from the per-instrument risk limits row and
the live broker spec. Strategy text never hardcodes these values; it uses ``{{placeholders}}``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any

from app.domain import parse_decimal
from app.instruments import (
    get_instrument_profile,
    is_gold_variant,
    is_supported_instrument,
    normalize_instrument,
    pending_orders_allowed,
)
from app.risk.limits_version import describe_risk_limits, effective_max_total_lots, limit_off
from app.schemas.trading import TradingRiskLimits

SEED_DIR = Path(__file__).resolve().parent / "seed"
COMMISSION_FALLBACK_PATH = SEED_DIR / "commission_fallback.json"

PROFILE_KEYS: tuple[str, ...] = ("standard_cent", "standard", "pro", "raw_spread", "zero")
CENT_CURRENCIES: frozenset[str] = frozenset({"USC", "EUC", "GBC", "AUC"})
_SUFFIX_PROFILE: dict[str, str] = {
    "c": "standard_cent",
    "m": "standard",
    "r": "raw_spread",
    "z": "zero",
}

# Ratios that turn the owner's spread cap into the remaining thresholds when a limit row leaves
# them empty. XAUUSD defaults: spread 0.35 -> room 3.50, chase 0.60 -> retrace band 0.60..1.20.
ROOM_TO_SPREAD_RATIO = Decimal("10")
TARGET_TO_COST_RATIO = Decimal("3")
LIMIT_RETRACE_MAX_CHASE_RATIO = Decimal("2")
LIMIT_RISK_CAP_CHASE_RATIO = Decimal("3")
UNAVAILABLE = "tidak tersedia"


def resolve_profile_key(
    account_type: str | None,
    broker_symbol: str | None = None,
    currency: str | None = None,
) -> str:
    """Map the detected account type (or broker suffix / cent currency) to a strategy profile."""
    key = (account_type or "").strip().lower()
    if key in PROFILE_KEYS:
        return key
    if (currency or "").strip().upper() in CENT_CURRENCIES:
        return "standard_cent"
    raw = (broker_symbol or "").strip()
    if raw:
        canon = normalize_instrument(raw)
        suffix = raw.upper().removeprefix(canon).lstrip("._-").lower()[:1]
        if suffix in _SUFFIX_PROFILE:
            return _SUFFIX_PROFILE[suffix]
    return "standard"


@lru_cache(maxsize=1)
def load_commission_fallback() -> dict[str, Any]:
    try:
        data = json.loads(COMMISSION_FALLBACK_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"profiles": {}}
    return data if isinstance(data, dict) else {"profiles": {}}


def fallback_roundtrip_commission_usd(profile_key: str, symbol: str | None) -> Decimal:
    """Round-trip commission (USD per 1.0 lot) from commission_fallback.json."""
    profiles = load_commission_fallback().get("profiles") or {}
    prof = profiles.get(profile_key) or {}
    symbols = prof.get("symbols") or {}
    raw = (symbol or "").strip()
    canon = normalize_instrument(raw) if is_supported_instrument(raw) else ""
    entry: Any = None
    for cand in (raw, canon):
        if not cand:
            continue
        entry = symbols.get(cand) or next(
            (v for k, v in symbols.items() if k.upper() == cand.upper()), None
        )
        if entry is not None:
            break
    if entry is None:
        entry = prof.get("default") or {}
    try:
        return parse_decimal(str(entry.get("roundTrip", "0")), name="roundTrip")
    except (ValueError, AttributeError):
        return Decimal("0")


def _opt_dec(raw: str | None) -> Decimal | None:
    if raw is None or not str(raw).strip():
        return None
    try:
        val = parse_decimal(str(raw))
    except ValueError:
        return None
    return val if val > 0 else None


@dataclass(frozen=True)
class RuntimeVars:
    symbol: str
    canonical_instrument: str
    account_type: str
    profile_key: str
    currency: str
    account_units_per_usd: Decimal
    contract_size: Decimal
    min_lot: Decimal
    lot_step: Decimal
    digits: int
    tick_size: Decimal
    live_spread: Decimal | None
    round_trip_commission_usd: Decimal
    commission_source: str  # "live" | "fallback"
    max_spread_price: Decimal
    min_room_to_target: Decimal
    max_chase_price: Decimal
    max_entry_drift_price: Decimal
    max_risk_per_trade_usd: Decimal | None
    max_lot_per_trade: Decimal
    max_total_lots: Decimal
    allow_pending_orders: bool
    is_gold: bool
    risk_limits_version: str

    # -- derived -------------------------------------------------------------

    @property
    def round_trip_commission(self) -> Decimal:
        """Round-trip commission per lot in the account currency."""
        return self.round_trip_commission_usd * self.account_units_per_usd

    @property
    def commission_price(self) -> Decimal:
        if self.contract_size <= 0:
            return Decimal("0")
        return self.round_trip_commission_usd / self.contract_size

    @property
    def cost_price(self) -> Decimal:
        return (self.live_spread or Decimal("0")) + self.commission_price

    @property
    def limit_retrace_min(self) -> Decimal:
        return self.max_chase_price

    @property
    def limit_retrace_max(self) -> Decimal:
        return self.max_chase_price * LIMIT_RETRACE_MAX_CHASE_RATIO

    @property
    def limit_risk_cap(self) -> Decimal:
        return self.max_chase_price * LIMIT_RISK_CAP_CHASE_RATIO

    def price(self, value: Decimal | None) -> str:
        if value is None:
            return UNAVAILABLE
        return f"{value.quantize(self.tick_size, rounding=ROUND_HALF_UP):.{self.digits}f}"

    def quote_amount(self, value: Decimal | None) -> str:
        prefix = get_instrument_profile(self.canonical_instrument).quote_prefix
        text = self.price(value)
        return f"{prefix}{text}" if prefix and value is not None else text

    @staticmethod
    def _lot(value: Decimal) -> str:
        return f"{value.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):.2f}"

    def _money(self, value: Decimal) -> str:
        return f"{value.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):.2f}"

    def max_risk_label(self) -> str:
        if self.max_risk_per_trade_usd is None:
            return UNAVAILABLE
        usd = f"${self._money(self.max_risk_per_trade_usd)}"
        if self.currency != "USD" and self.account_units_per_usd != 1:
            acct = self._money(self.max_risk_per_trade_usd * self.account_units_per_usd)
            return f"{usd} ({acct} {self.currency})"
        return usd

    def template_values(self) -> dict[str, str]:
        """Values substituted into ``{{placeholder}}`` markers of strategy documents."""
        return {
            "symbol": self.symbol,
            "accountType": self.account_type,
            "currency": self.currency,
            "contractSize": format(self.contract_size.normalize(), "f"),
            "minLot": self._lot(self.min_lot),
            "lotStep": self._lot(self.lot_step),
            "liveSpread": self.price(self.live_spread),
            "roundTripCommission": self._money(self.round_trip_commission),
            "maxSpreadPrice": self.price(self.max_spread_price),
            "minRoomToTarget": self.price(self.min_room_to_target),
            "maxChasePrice": self.price(self.max_chase_price),
            "maxRiskPerTrade": self.max_risk_label(),
            "allowPendingOrders": "true" if self.allow_pending_orders else "false",
            "tickSize": self.price(self.tick_size),
            "digits": str(self.digits),
            "maxLotPerTrade": self._lot(self.max_lot_per_trade),
            "maxTotalLots": self._lot(self.max_total_lots),
            "maxEntryDriftPrice": self.price(self.max_entry_drift_price),
            "costPrice": self.price(self.cost_price),
            "commissionSource": self.commission_source,
            "riskLimitsVersion": self.risk_limits_version,
        }

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = dict(self.template_values())
        out.update(
            {
                "canonicalInstrument": self.canonical_instrument,
                "profileKey": self.profile_key,
                "isGoldVariant": self.is_gold,
                "allowPendingOrders": self.allow_pending_orders,
                "roundTripCommissionUsd": self._money(self.round_trip_commission_usd),
            }
        )
        return out


def build_runtime_vars(
    *,
    instrument: str,
    limits: TradingRiskLimits,
    broker_symbol: str | None = None,
    account_type: str | None = None,
    currency: str | None = None,
    account_units_per_usd: Decimal | None = None,
    contract_size: Decimal | None = None,
    volume_min: Decimal | None = None,
    volume_step: Decimal | None = None,
    point_digits: int | None = None,
    live_spread: Decimal | None = None,
    live_commission_roundtrip_usd: Decimal | None = None,
    allow_pending_config: bool = True,
) -> RuntimeVars:
    """Derive the Layer 3 variables from the limits row and the live broker spec."""
    prof = get_instrument_profile(broker_symbol or instrument)
    canon = prof.symbol
    symbol = (broker_symbol or instrument or canon).strip() or canon
    cur = (currency or "USD").strip().upper() or "USD"
    profile_key = resolve_profile_key(account_type, symbol, cur)
    acct_type = (account_type or "").strip().lower()
    if acct_type not in PROFILE_KEYS:
        acct_type = profile_key
    rate = account_units_per_usd if account_units_per_usd and account_units_per_usd > 0 else None
    if rate is None:
        rate = Decimal("100") if cur in CENT_CURRENCIES else Decimal("1")

    digits = point_digits if point_digits is not None else prof.point_digits
    tick = Decimal("1").scaleb(-digits)
    cs = contract_size if contract_size and contract_size > 0 else None
    if cs is None:
        cs = prof.effective_contract_size(profile_key)
    min_lot = max(volume_min or prof.volume_min, prof.volume_min)
    lot_step = volume_step if volume_step and volume_step > 0 else prof.volume_step

    if live_commission_roundtrip_usd is not None and live_commission_roundtrip_usd >= 0:
        commission_usd = live_commission_roundtrip_usd
        commission_source = "live"
    else:
        commission_usd = fallback_roundtrip_commission_usd(profile_key, symbol)
        commission_source = "fallback"

    inst_lim = limits.instruments.get(canon)
    is_active = normalize_instrument(limits.active_instrument) == canon

    def pick(attr: str) -> str | None:
        if inst_lim is not None:
            return getattr(inst_lim, attr)
        return getattr(limits, attr) if is_active else None

    # Spread cap: the stricter of the price cap and the USD cost cap at the minimum standard lot.
    spread_caps = [c for c in (_opt_dec(pick("max_spread_price")),) if c is not None]
    cost_cap = _opt_dec(pick("max_spread_cost_usd"))
    if cost_cap is not None and prof.contract_size > 0 and prof.volume_min > 0:
        spread_caps.append(cost_cap / (prof.contract_size * prof.volume_min))
    max_spread = min(spread_caps) if spread_caps else prof.default_max_spread

    commission_price = commission_usd / cs if cs > 0 else Decimal("0")
    cost_price = (live_spread or Decimal("0")) + commission_price
    base_room = _opt_dec(pick("min_room_to_target_price")) or max_spread * ROOM_TO_SPREAD_RATIO
    min_room = max(base_room, cost_price * TARGET_TO_COST_RATIO)

    max_drift = _opt_dec(pick("max_entry_drift_price")) or prof.default_max_entry_drift
    max_chase = _opt_dec(pick("max_chase_price")) or max_drift

    max_risk = _opt_dec(limits.max_risk_per_trade_usd) or _opt_dec(limits.max_daily_loss_usd)

    raw_lot = pick("max_lot_per_trade") or limits.max_lot_per_trade
    max_lot = _opt_dec(raw_lot) or prof.default_max_lot
    if limit_off(limits, "lotPerTrade"):
        max_lot = prof.volume_max
    max_total = _opt_dec(effective_max_total_lots(limits, canon)) or max_lot
    if limit_off(limits, "totalLots"):
        max_total = prof.volume_max

    gold = is_gold_variant(symbol) or is_gold_variant(canon)
    allow_flag = bool(pick("allow_pending_orders")) and allow_pending_config
    allow_pending = pending_orders_allowed(symbol, allow_flag) and not gold
    version, _ = describe_risk_limits(limits, canon)

    return RuntimeVars(
        symbol=symbol,
        canonical_instrument=canon,
        account_type=acct_type,
        profile_key=profile_key,
        currency=cur,
        account_units_per_usd=rate,
        contract_size=cs,
        min_lot=min_lot,
        lot_step=lot_step,
        digits=digits,
        tick_size=tick,
        live_spread=live_spread,
        round_trip_commission_usd=commission_usd,
        commission_source=commission_source,
        max_spread_price=max_spread,
        min_room_to_target=min_room,
        max_chase_price=max_chase,
        max_entry_drift_price=max_drift,
        max_risk_per_trade_usd=max_risk,
        max_lot_per_trade=max_lot,
        max_total_lots=max_total,
        allow_pending_orders=allow_pending,
        is_gold=gold,
        risk_limits_version=version,
    )
