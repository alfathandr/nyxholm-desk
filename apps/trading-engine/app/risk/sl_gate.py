"""Pre-execution minimum-SL gate for the Python Armed Executor.

Pure functions (no I/O) so the gate can be unit-tested with mock quotes / mock ATR. The gate is
re-evaluated on the *live* quote right before ``open_position`` and never widens the SL: a plan
that fails is skipped with a reason code and the actual-vs-threshold numbers.

Reason codes: ``SKIP_SL_BREACHED``, ``SKIP_SL_TOO_TIGHT``, ``SKIP_SL_ATR_UNAVAILABLE``,
``SKIP_LIVE_RR_TOO_LOW``. All multipliers default to ``0`` (= gate disabled) so shipping the
gate does not change running behaviour until the owner sets values.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

ZERO = Decimal("0")

SL_GATE_ATTRS: tuple[str, ...] = (
    "min_sl_spread_multiplier",
    "min_sl_atr_multiplier",
    "min_sl_atr_timeframe",
    "min_live_rr",
    "block_armed_on_llm_timeout",
)
SL_GATE_ALIASES: dict[str, str] = {
    "min_sl_spread_multiplier": "minSlSpreadMultiplier",
    "min_sl_atr_multiplier": "minSlAtrMultiplier",
    "min_sl_atr_timeframe": "minSlAtrTimeframe",
    "min_live_rr": "minLiveRr",
    "block_armed_on_llm_timeout": "blockArmedOnLlmTimeout",
}


@dataclass(frozen=True)
class SlGateConfig:
    min_sl_spread_multiplier: float = 0.0
    min_sl_atr_multiplier: float = 0.0
    min_sl_atr_timeframe: Literal["M5", "M15"] = "M5"
    min_live_rr: float = 0.0
    block_armed_on_llm_timeout: bool = False

    @property
    def needs_atr(self) -> bool:
        return self.min_sl_atr_multiplier > 0


@dataclass(frozen=True)
class SlGateResult:
    ok: bool
    code: str | None = None
    message: str = ""
    nominal_sl_dist: Decimal = ZERO
    effective_sl_room: Decimal = ZERO
    min_sl_floor: Decimal = ZERO
    live_rr: Decimal | None = None


def resolve_sl_gate_config(limits: Any, instrument: str | None = None) -> SlGateConfig:
    """Global values overridden per field by ``limits.instruments[<SYMBOL>]`` when set."""
    values: dict[str, Any] = {a: getattr(limits, a) for a in SL_GATE_ATTRS}
    inst_map = getattr(limits, "instruments", None) or {}
    inst = inst_map.get(instrument) if instrument else None
    if inst is not None:
        for attr in SL_GATE_ATTRS:
            override = getattr(inst, attr, None)
            if override is not None:
                values[attr] = override
    return SlGateConfig(**values)


def evaluate_sl_gate(
    *,
    side: str,
    sl: Decimal,
    tp: Decimal | None,
    bid: Decimal,
    ask: Decimal,
    atr: Decimal | None,
    cfg: SlGateConfig,
) -> SlGateResult:
    """Validate SL room and live R:R at the live quote. Never mutates or widens the SL."""
    spread = ask - bid
    if side == "sell":
        entry, nominal, room = bid, sl - bid, sl - ask
        reward = (entry - tp) if tp is not None else None
    else:
        entry, nominal, room = ask, ask - sl, bid - sl
        reward = (tp - entry) if tp is not None else None

    if room <= ZERO:
        return SlGateResult(
            False,
            "SKIP_SL_BREACHED",
            f"SKIP_SL_BREACHED: SL {sl} sudah tersentuh/terlewati quote live "
            f"(bid {bid} / ask {ask}, effective_sl_room {room})",
            nominal,
            room,
        )

    floor = Decimal(str(cfg.min_sl_spread_multiplier)) * spread
    if cfg.needs_atr:
        if atr is None or atr <= ZERO:
            return SlGateResult(
                False,
                "SKIP_SL_ATR_UNAVAILABLE",
                f"SKIP_SL_ATR_UNAVAILABLE: ATR {cfg.min_sl_atr_timeframe} tidak tersedia/stale "
                f"sementara minSlAtrMultiplier={cfg.min_sl_atr_multiplier} aktif (fail-safe skip)",
                nominal,
                room,
            )
        floor = max(floor, Decimal(str(cfg.min_sl_atr_multiplier)) * atr)
    if floor > ZERO and room < floor:
        atr_txt = f"{atr}" if atr is not None else "n/a"
        return SlGateResult(
            False,
            "SKIP_SL_TOO_TIGHT",
            f"SKIP_SL_TOO_TIGHT: effective_sl_room {room} < min_sl_floor {floor} "
            f"(spread {spread} x{cfg.min_sl_spread_multiplier}, "
            f"ATR {cfg.min_sl_atr_timeframe} {atr_txt} x{cfg.min_sl_atr_multiplier}; "
            f"nominal_sl_dist {nominal})",
            nominal,
            room,
            floor,
        )

    live_rr: Decimal | None = None
    if reward is not None and nominal > ZERO:
        live_rr = reward / nominal
        if cfg.min_live_rr > 0 and live_rr < Decimal(str(cfg.min_live_rr)):
            return SlGateResult(
                False,
                "SKIP_LIVE_RR_TOO_LOW",
                f"SKIP_LIVE_RR_TOO_LOW: live_rr {live_rr:.3f} < minLiveRr {cfg.min_live_rr} "
                f"(reward {reward}, nominal_sl_dist {nominal})",
                nominal,
                room,
                floor,
                live_rr,
            )
    return SlGateResult(True, None, "ok", nominal, room, floor, live_rr)
