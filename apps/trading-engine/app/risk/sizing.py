"""Pure position sizing, SL sanity, slot accounting, pyramiding and exit-split planning.

Shared by the live runtime and the backtester. Nothing here performs I/O, reads the clock or
touches broker state: every function is deterministic on its inputs.

Integration API (wired into the live runtime by the orchestrator):

* ``ContractSpec.from_mapping(symbol_info)``: build the broker contract spec from a mapping with
  ``contractSize, tickSize, tickValue, minLot, maxLot, lotStep, currency`` (camelCase or
  snake_case). ``money_per_price(volume)`` converts a 1.0 price move into account currency.
* ``size_position(sl_distance, spec, equity, mode, risk_value, all_in_cost_money)`` returns a
  ``SizingDecision`` (``action`` "OPEN" with ``volume`` or "SKIP" with an Indonesian reason). The
  structural SL distance is never shrunk to fit a budget.
* ``check_sl_sanity(...)`` / ``recommended_sl(...)``: anti-noise floor and structural SL builder.
* ``count_slots(positions)`` / ``check_slots(...)``: risk positions vs runners (SL locked at or
  beyond true break-even) and the max-risk / max-total / free-margin gate.
* ``plan_l2(...)``: pyramiding L2 volume cap so the combined worst case stays >= 0.
* ``plan_exits(volume, spec, opening_l2=...)``: partial close plan vs split-ticket plan.
* ``floor_volume(...)`` and ``is_runner(...)`` are the primitive helpers the backtester reuses.

Money amounts are in account currency (USD for standard, USC for cent accounts). Volumes are
lots. ``all_in_cost_money`` is always *per 1.0 lot* (spread + round-trip commission) so it scales
with the volume being evaluated.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

Side = Literal["buy", "sell"]
_EPS = 1e-9
CENT_CURRENCIES = frozenset({"USC", "USX"})


def side_dir(side: str) -> int:
    """+1 for buy, -1 for sell."""
    s = side.lower()
    if s not in ("buy", "sell"):
        raise ValueError(f"unknown side: {side!r}")
    return 1 if s == "buy" else -1


def floor_volume(volume: float, lot_step: float, max_lot: float | None = None) -> float:
    """Round ``volume`` down to ``lot_step`` (never up: rounding up would exceed the budget)."""
    if lot_step <= 0:
        raise ValueError("lot_step must be positive")
    steps = math.floor(volume / lot_step + _EPS)
    vol = steps * lot_step
    if max_lot is not None:
        vol = min(max_lot, vol)
    return round(max(0.0, vol), 8)


def is_runner(side: str, entry: float, sl: float | None, cost_price: float = 0.0) -> bool:
    """True when the SL is locked at or beyond true break-even (entry plus all-in costs)."""
    if sl is None:
        return False
    d = side_dir(side)
    true_be = entry + d * abs(cost_price)
    return (sl - true_be) * d >= -_EPS


@dataclass(frozen=True, slots=True)
class ContractSpec:
    contract_size: float
    tick_size: float
    tick_value: float
    min_lot: float
    max_lot: float
    lot_step: float
    currency: str = "USD"

    def __post_init__(self) -> None:
        if self.min_lot <= 0 or self.lot_step <= 0 or self.max_lot < self.min_lot:
            raise ValueError("invalid lot limits in contract spec")
        if self.contract_size <= 0 and (self.tick_size <= 0 or self.tick_value <= 0):
            raise ValueError("contract spec needs contract_size or tick_size/tick_value")

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> ContractSpec:
        def pick(*keys: str, default: Any = None) -> Any:
            for k in keys:
                if k in raw and raw[k] is not None:
                    return raw[k]
            return default

        return cls(
            contract_size=float(pick("contractSize", "contract_size", default=0.0)),
            tick_size=float(pick("tickSize", "tick_size", default=0.0)),
            tick_value=float(pick("tickValue", "tick_value", default=0.0)),
            min_lot=float(pick("minLot", "min_lot", "volumeMin", default=0.01)),
            max_lot=float(pick("maxLot", "max_lot", "volumeMax", default=100.0)),
            lot_step=float(pick("lotStep", "lot_step", "volumeStep", default=0.01)),
            currency=str(pick("currency", default="USD")).upper(),
        )

    @property
    def is_cent(self) -> bool:
        return self.currency.upper() in CENT_CURRENCIES

    @property
    def value_per_price_per_lot(self) -> float:
        """Account currency per 1.0 price move per 1.0 lot (tickValue/tickSize when known)."""
        if self.tick_size > 0 and self.tick_value > 0:
            return self.tick_value / self.tick_size
        return self.contract_size

    def money_per_price(self, volume: float) -> float:
        return self.value_per_price_per_lot * abs(volume)

    def normalize_volume(self, volume: float) -> float:
        return floor_volume(volume, self.lot_step, self.max_lot)


# Currencies shown with a symbol instead of the ISO code. Everything else, including every cent
# currency (USC, EUC, ...), is shown as "1,000.00 CODE" so a cent balance is never read as dollars.
_MONEY_SYMBOLS: dict[str, str] = {"USD": "$", "EUR": "\u20ac", "GBP": "\u00a3", "JPY": "\u00a5"}
# Currencies the broker quotes without decimals.
_ZERO_DECIMAL_CURRENCIES = frozenset({"JPY", "IDR", "KRW", "VND", "UGX", "UZS", "XOF", "HUF"})


def money_decimals(currency: str) -> int:
    """Decimal places used when printing an amount in the account currency (JPY and IDR use 0)."""
    return 0 if (currency or "").upper() in _ZERO_DECIMAL_CURRENCIES else 2


def fmt_money(value: float, currency: str = "USD") -> str:
    """Format an amount in the account currency for event and prompt text (en number format)."""
    cur = (currency or "USD").strip().upper() or "USD"
    digits = money_decimals(cur)
    sign = "-" if value < 0 and round(abs(value), digits) != 0 else ""
    body = f"{abs(value):,.{digits}f}"
    if cur == "IDR":
        return f"{sign}Rp {body}"
    symbol = _MONEY_SYMBOLS.get(cur)
    if symbol:
        return f"{sign}{symbol}{body}"
    return f"{sign}{body} {cur}"


# ---------------------------------------------------------------------------------------------
# Sizing
# ---------------------------------------------------------------------------------------------


class RiskMode(StrEnum):
    FIXED_BUCKET = "FIXED_BUCKET"  # risk money per trade in account currency
    PERCENT_EQUITY = "PERCENT_EQUITY"  # percent of equity per trade


EQUITY_BUFFER_MULT = 1.2

SKIP_INVALID = "invalid_input"
SKIP_MIN_LOT_RISK = "risk_exceeds_min_lot"
SKIP_THIN_BUCKET = "bucket_too_thin"


@dataclass(frozen=True, slots=True)
class SizingDecision:
    action: Literal["OPEN", "SKIP"]
    volume: float
    risk_money: float  # worst-case loss at SL including all-in costs
    budget_money: float
    max_risk_money: float
    sl_distance: float  # echoed unchanged: sizing never shrinks the structural SL
    reason_id: str
    reason: str

    @property
    def ok(self) -> bool:
        return self.action == "OPEN"


def risk_budget(equity: float, mode: RiskMode, risk_value: float) -> float:
    if mode == RiskMode.FIXED_BUCKET:
        return max(0.0, risk_value)
    return max(0.0, equity) * max(0.0, risk_value) / 100.0


def size_position(
    structural_sl_distance_price: float,
    spec: ContractSpec,
    equity: float,
    mode: RiskMode,
    risk_value: float,
    all_in_cost_money: float = 0.0,
    *,
    max_risk_money: float | None = None,
) -> SizingDecision:
    """Size a trade from its structural SL distance.

    ``risk_value`` is account money (FIXED_BUCKET) or percent (PERCENT_EQUITY).
    ``all_in_cost_money`` is spread + round-trip commission per 1.0 lot.
    ``max_risk_money`` is the hard cap (defaults to the budget); a bucket range such as
    $1.50 target / $3.00 cap lets the minimum lot through when it fits under the cap.
    """
    budget = risk_budget(equity, mode, risk_value)
    cap = budget if max_risk_money is None else max(0.0, max_risk_money)
    dist = structural_sl_distance_price

    def skip(reason_id: str, reason: str, risk: float = 0.0) -> SizingDecision:
        return SizingDecision("SKIP", 0.0, risk, budget, cap, dist, reason_id, reason)

    if dist <= 0 or budget <= 0 or equity <= 0:
        return skip(
            SKIP_INVALID, "Sizing menolak setup: jarak SL, saldo atau budget risiko tidak valid"
        )

    per_lot = dist * spec.value_per_price_per_lot + max(0.0, all_in_cost_money)
    risk_at_min = spec.min_lot * per_lot
    cur = spec.currency
    if risk_at_min > cap + _EPS:
        return skip(
            SKIP_MIN_LOT_RISK,
            "Setup melampaui batas risiko lot minimum: "
            f"{fmt_money(risk_at_min, cur)} pada {spec.min_lot:g} lot > batas "
            f"{fmt_money(cap, cur)}",
            risk_at_min,
        )
    if equity < EQUITY_BUFFER_MULT * risk_at_min - _EPS:
        return skip(
            SKIP_THIN_BUCKET,
            f"Saldo bucket menipis: ekuitas {fmt_money(equity, cur)} di bawah "
            f"{EQUITY_BUFFER_MULT:g}x risiko lot minimum {fmt_money(risk_at_min, cur)}",
            risk_at_min,
        )

    vol = floor_volume(budget / per_lot, spec.lot_step, spec.max_lot)
    if vol < spec.min_lot - _EPS:
        vol = spec.min_lot  # fits under the cap (checked above)
    risk = vol * per_lot
    return SizingDecision(
        "OPEN",
        vol,
        risk,
        budget,
        cap,
        dist,
        "sized",
        f"Sizing menetapkan {vol:g} lot dengan risiko {fmt_money(risk, cur)} "
        f"(target bucket {fmt_money(budget, cur)}, batas tolak {fmt_money(cap, cur)})",
    )


# ---------------------------------------------------------------------------------------------
# SL sanity
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SlSanity:
    verdict: Literal["OK", "WARN", "REJECT"]
    reason_id: str
    reason: str
    min_distance_cost: float
    min_distance_atr: float | None


def check_sl_sanity(
    sl_distance_price: float,
    all_in_cost_price: float,
    atr_m5: float | None,
    *,
    micro_structure: bool = False,
    cost_multiple: float = 3.0,
    k_atr: float = 1.0,
) -> SlSanity:
    """Anti-noise floor: the SL must clear ``cost_multiple`` x (spread+commission) and
    ``k_atr`` x ATR M5. A micro-structure flag downgrades the ATR breach to a warning."""
    cost_floor = cost_multiple * max(0.0, all_in_cost_price)
    atr_floor = k_atr * atr_m5 if atr_m5 is not None and atr_m5 > 0 else None
    if sl_distance_price <= 0 or sl_distance_price < cost_floor - _EPS:
        return SlSanity(
            "REJECT",
            "sl_below_cost_floor",
            f"SL Sanity menolak SL {sl_distance_price:g}: di bawah {cost_multiple:g}x biaya "
            f"all-in ({cost_floor:g})",
            cost_floor,
            atr_floor,
        )
    if atr_floor is not None and sl_distance_price < atr_floor - _EPS:
        if micro_structure:
            return SlSanity(
                "WARN",
                "sl_below_atr_micro",
                f"SL Sanity memperingatkan SL {sl_distance_price:g} di bawah {k_atr:g}x ATR M5 "
                f"({atr_floor:g}); struktur mikro mengizinkan",
                cost_floor,
                atr_floor,
            )
        return SlSanity(
            "REJECT",
            "sl_below_atr_floor",
            f"SL Sanity menolak SL {sl_distance_price:g}: di bawah {k_atr:g}x ATR M5 "
            f"({atr_floor:g}) tanpa struktur mikro",
            cost_floor,
            atr_floor,
        )
    return SlSanity("OK", "sl_ok", "SL Sanity menerima jarak SL", cost_floor, atr_floor)


def recommended_sl(
    side: str,
    invalidation_level: float,
    sweep_zone_price: float,
    atr_m5: float,
    cost_buffer_price: float,
    *,
    atr_buffer_mult: float = 0.4,
    tick_size: float | None = None,
) -> float:
    """Structural SL = invalidation + sweep zone + 0.3-0.5 ATR M5 + spread/commission buffer.

    Rounded away from entry (wider, never tighter) when ``tick_size`` is given.
    """
    mult = min(0.5, max(0.3, atr_buffer_mult))
    d = side_dir(side)
    pad = abs(sweep_zone_price) + mult * max(0.0, atr_m5) + abs(cost_buffer_price)
    sl = invalidation_level - d * pad
    if tick_size and tick_size > 0:
        units = sl / tick_size
        units = math.floor(units + _EPS) if d > 0 else math.ceil(units - _EPS)
        sl = round(units * tick_size, _decimals(tick_size))
    return sl


def _decimals(step: float) -> int:
    text = f"{step:.10f}".rstrip("0")
    return len(text.split(".")[1]) if "." in text else 0


# ---------------------------------------------------------------------------------------------
# Slots
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SlotPosition:
    side: Side
    entry: float
    sl: float | None
    volume: float
    cost_price: float = 0.0  # all-in costs expressed in price (true BE offset)


@dataclass(frozen=True, slots=True)
class SlotCount:
    risk_positions: int
    runners: int

    @property
    def total(self) -> int:
        return self.risk_positions + self.runners


@dataclass(frozen=True, slots=True)
class SlotDecision:
    allowed: bool
    reason_id: str
    reason: str
    count: SlotCount


def count_slots(positions: Iterable[SlotPosition]) -> SlotCount:
    risk = runners = 0
    for p in positions:
        if is_runner(p.side, p.entry, p.sl, p.cost_price):
            runners += 1
        else:
            risk += 1
    return SlotCount(risk, runners)


def check_slots(
    positions: Sequence[SlotPosition],
    *,
    max_risk_positions: int = 1,
    max_total_positions: int = 3,
    free_margin: float | None = None,
    required_margin: float | None = None,
    margin_buffer: float = 2.0,
) -> SlotDecision:
    c = count_slots(positions)
    if c.total >= max_total_positions:
        return SlotDecision(
            False,
            "max_total_positions",
            f"Slot Guard menolak entry: {c.total} posisi terbuka mencapai batas "
            f"{max_total_positions}",
            c,
        )
    if c.risk_positions >= max_risk_positions:
        return SlotDecision(
            False,
            "max_risk_positions",
            f"Slot Guard menolak entry: {c.risk_positions} posisi berisiko mencapai batas "
            f"{max_risk_positions}; kunci SL+ dulu",
            c,
        )
    if free_margin is not None and required_margin is not None:
        if free_margin < required_margin * margin_buffer - _EPS:
            return SlotDecision(
                False,
                "free_margin_low",
                f"Slot Guard menolak entry: free margin {free_margin:,.2f} di bawah "
                f"{margin_buffer:g}x margin yang dibutuhkan ({required_margin:,.2f})",
                c,
            )
    return SlotDecision(True, "slot_ok", "Slot Guard mengizinkan entry baru", c)


# ---------------------------------------------------------------------------------------------
# Pyramiding L2
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class L2Plan:
    allowed: bool
    max_volume: float
    risk_money: float
    worst_case_money: float  # locked L1 profit minus L2 risk at its SL (>= 0 when allowed)
    reason_id: str
    reason: str


def plan_l2(
    locked_profit_l1_money: float,
    continuation_confirmed: bool,
    l2_sl_distance_price: float,
    spec: ContractSpec,
    all_in_cost_money: float = 0.0,
) -> L2Plan:
    """Risk_L2 <= LockedProfit_L1 so the combined worst case (both SLs hit) stays >= 0."""
    cur = spec.currency
    if locked_profit_l1_money <= 0:
        return L2Plan(
            False,
            0.0,
            0.0,
            locked_profit_l1_money,
            "l1_not_locked",
            "Pyramiding menolak L2: SL L1 belum terkunci di profit (SL+)",
        )
    if not continuation_confirmed:
        return L2Plan(
            False,
            0.0,
            0.0,
            locked_profit_l1_money,
            "no_continuation",
            "Pyramiding menolak L2: struktur belum mengonfirmasi kelanjutan tren",
        )
    if l2_sl_distance_price <= 0:
        return L2Plan(
            False,
            0.0,
            0.0,
            locked_profit_l1_money,
            SKIP_INVALID,
            "Pyramiding menolak L2: jarak SL L2 tidak valid",
        )
    per_lot = l2_sl_distance_price * spec.value_per_price_per_lot + max(0.0, all_in_cost_money)
    vol = floor_volume(locked_profit_l1_money / per_lot, spec.lot_step, spec.max_lot)
    if vol < spec.min_lot - _EPS:
        need = spec.min_lot * per_lot
        return L2Plan(
            False,
            0.0,
            0.0,
            locked_profit_l1_money,
            "locked_profit_too_small",
            f"Pyramiding menolak L2: kunci L1 {fmt_money(locked_profit_l1_money, cur)} belum "
            f"menutup risiko lot minimum {fmt_money(need, cur)}",
        )
    risk = vol * per_lot
    return L2Plan(
        True,
        vol,
        risk,
        locked_profit_l1_money - risk,
        "l2_ok",
        f"Pyramiding mengizinkan L2 maks {vol:g} lot (risiko {fmt_money(risk, cur)} <= kunci "
        f"L1 {fmt_money(locked_profit_l1_money, cur)})",
    )


# ---------------------------------------------------------------------------------------------
# Partial vs split exits
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TicketRole:
    volume: float
    role: Literal["TP_STRUCTURAL", "RUNNER"]


@dataclass(frozen=True, slots=True)
class ExitPlan:
    kind: Literal["PARTIAL", "SPLIT", "SINGLE"]
    tp1_close_volume: float
    runner_volume: float
    tickets: tuple[TicketRole, ...]
    reason: str


def plan_exits(
    volume: float,
    spec: ContractSpec,
    *,
    partial_ratio: float = 0.5,
    opening_l2: bool = False,
) -> ExitPlan:
    """PARTIAL when volume >= 2x minLot; SPLIT (two minLot tickets) when a minLot L1 is paired
    with a new L2; otherwise SINGLE (no partial possible)."""
    vol = floor_volume(volume, spec.lot_step, spec.max_lot)
    min_lot = spec.min_lot
    if vol >= 2 * min_lot - _EPS:
        ratio = min(max(partial_ratio, 0.0), 1.0)
        part = floor_volume(vol * ratio, spec.lot_step)
        part = max(part, min_lot)
        if vol - part < min_lot - _EPS:
            part = floor_volume(vol - min_lot, spec.lot_step)
        runner = round(vol - part, 8)
        return ExitPlan(
            "PARTIAL",
            part,
            runner,
            (TicketRole(vol, "TP_STRUCTURAL"),),
            f"Exit Planner menutup {part:g} lot di TP1 dan membiarkan {runner:g} lot berlari",
        )
    if opening_l2:
        return ExitPlan(
            "SPLIT",
            min_lot,
            min_lot,
            (TicketRole(min_lot, "TP_STRUCTURAL"), TicketRole(min_lot, "RUNNER")),
            f"Exit Planner memecah tiket: {min_lot:g} lot ke TP struktural, {min_lot:g} lot "
            "sebagai runner",
        )
    return ExitPlan(
        "SINGLE",
        0.0,
        vol,
        (TicketRole(vol, "TP_STRUCTURAL"),),
        f"Exit Planner menahan satu tiket {vol:g} lot: volume belum cukup untuk partial",
    )
