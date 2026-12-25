"""Desk risk settings (sizing mode, slots, ratchet curve) persisted with the risk limits.

The fields live on ``TradingRiskLimits`` and are stored as one JSON column (``desk_json``) on the
account-scoped ``risk_limits`` row, so they switch with the active trading account. This module
also builds the pure ``RatchetCurve`` / ``RiskMode`` objects the live runtime feeds into
``app.risk.ratchet`` and ``app.risk.sizing``.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from typing import Any

from app.instruments import normalize_instrument
from app.risk.ratchet import CENT_SCALE, DEFAULT_R_STEPS, RatchetCurve
from app.risk.sizing import CENT_CURRENCIES, RiskMode

logger = logging.getLogger("nyxholm.trading.desk_settings")

# Ratchet breathing gate in multiples of the initial risk. 0.5R since FIXED_BUCKET desks moved
# off the old 1.0R default (see migrate_fixed_bucket_breathing).
DEFAULT_BREATHING_R = 0.5
LEGACY_BREATHING_R = 1.0

# python attribute -> JSON alias
DESK_FIELDS: dict[str, str] = {
    "risk_mode": "riskMode",
    "risk_value": "riskValue",
    "max_risk_positions": "maxRiskPositions",
    "max_total_positions": "maxTotalPositions",
    "ratchet_profile": "ratchetProfile",
    "breathing_r": "breathingR",
    "ratchet_steps": "ratchetSteps",
    "big_runner_money": "bigRunnerMoney",
    "big_runner_r": "bigRunnerR",
    "min_sl_spread_multiplier": "minSlSpreadMultiplier",
    "min_sl_atr_multiplier": "minSlAtrMultiplier",
    "min_sl_atr_timeframe": "minSlAtrTimeframe",
    "min_live_rr": "minLiveRr",
    "block_armed_on_llm_timeout": "blockArmedOnLlmTimeout",
}

# desk_json key holding per-instrument SL gate overrides: {"XAUUSD": {"minLiveRr": 1.0}, ...}
SL_GATE_OVERRIDES_KEY = "slGateOverrides"
SL_GATE_ATTR_ALIASES: dict[str, str] = {
    "min_sl_spread_multiplier": "minSlSpreadMultiplier",
    "min_sl_atr_multiplier": "minSlAtrMultiplier",
    "min_sl_atr_timeframe": "minSlAtrTimeframe",
    "min_live_rr": "minLiveRr",
    "block_armed_on_llm_timeout": "blockArmedOnLlmTimeout",
}


def sl_gate_overrides_from_json(raw: str | None) -> dict[str, dict[str, Any]]:
    """Per-instrument overrides keyed by symbol, with python attribute names as inner keys."""
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    block = data.get(SL_GATE_OVERRIDES_KEY) if isinstance(data, dict) else None
    if not isinstance(block, dict):
        return {}
    by_alias = {alias: attr for attr, alias in SL_GATE_ATTR_ALIASES.items()}
    out: dict[str, dict[str, Any]] = {}
    for sym, vals in block.items():
        if isinstance(vals, dict):
            out[str(sym)] = {by_alias[k]: v for k, v in vals.items() if k in by_alias}
    return out


def desk_kwargs_from_json(raw: str | None) -> dict[str, Any]:
    """Aliased kwargs for ``TradingRiskLimits`` from the stored JSON (unknown keys dropped)."""
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("Ignoring unreadable desk risk settings JSON")
        return {}
    if not isinstance(data, dict):
        return {}
    aliases = set(DESK_FIELDS.values())
    return {k: v for k, v in data.items() if k in aliases}


def migrate_fixed_bucket_breathing(conn: Any) -> None:
    """One-off: FIXED_BUCKET desks still on the old 1.0R breathing default move to 0.5R.

    With a $3.00 bucket a 1.0R gate kept SL at its initial level until +$3.00 floating, so a
    +$2.00..$2.99 peak that reversed gave the whole bucket back. Explicit values other than the
    old default are kept, and the owner can set 1.0 again afterwards (this runs once).
    """
    row = conn.execute("SELECT desk_json FROM risk_limits WHERE id = 1").fetchone()
    if row is None or not row["desk_json"]:
        return  # nothing stored: the schema default (0.5) applies
    try:
        data = json.loads(row["desk_json"])
    except (TypeError, ValueError):
        return
    if not isinstance(data, dict):
        return
    if str(data.get("riskMode") or "FIXED_BUCKET") != "FIXED_BUCKET":
        return
    try:
        current = float(data.get("breathingR", LEGACY_BREATHING_R))
    except (TypeError, ValueError):
        return
    if abs(current - LEGACY_BREATHING_R) > 1e-9:
        return
    data["breathingR"] = DEFAULT_BREATHING_R
    conn.execute(
        "UPDATE risk_limits SET desk_json = ? WHERE id = 1",
        (json.dumps(data, sort_keys=True),),
    )


def migrate_ratchet_profile_r(conn: Any) -> None:
    """One-off (owner decision 16 Des 2026): every stored desk moves to the R ratchet profile.

    The money curve locked +$0.50 at a +$1.50 peak whatever the trade's risk, so a $2.86 SL
    got SL+ before 1R. Profile R measures the steps in multiples of the initial SL distance:
    BE+ (lock 0.1R) only from a 1R peak. Money ``ratchetSteps`` and ``bigRunnerMoney`` would be
    misread as R multiples, so they are cleared and the default R steps apply. Rows already on
    R are left as they are; the owner can pick another profile afterwards (this runs once).
    """
    rows = conn.execute("SELECT id, desk_json FROM risk_limits").fetchall()
    for row in rows:
        if not row["desk_json"]:
            continue  # nothing stored: the schema default (R) applies
        try:
            data = json.loads(row["desk_json"])
        except (TypeError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        if str(data.get("ratchetProfile") or "AUTO").upper() == "R":
            continue
        data["ratchetProfile"] = "R"
        data["ratchetSteps"] = None
        data["bigRunnerMoney"] = None
        conn.execute(
            "UPDATE risk_limits SET desk_json = ? WHERE id = ?",
            (json.dumps(data, sort_keys=True), row["id"]),
        )


def merged_desk_json(current: Any, incoming: Any) -> str:
    """JSON of the desk fields: ``incoming`` wins for fields it explicitly set."""
    fset = getattr(incoming, "model_fields_set", set())
    out: dict[str, Any] = {}
    for attr, alias in DESK_FIELDS.items():
        src = incoming if attr in fset else current
        out[alias] = getattr(src, attr)
    out[SL_GATE_OVERRIDES_KEY] = _merged_sl_gate_overrides(current, incoming)
    return json.dumps(out, sort_keys=True)


def _merged_sl_gate_overrides(current: Any, incoming: Any) -> dict[str, dict[str, Any]]:
    """Per-instrument gate overrides: start from ``current``, apply fields set in ``incoming``.

    An explicit ``null`` on an instrument field clears that override (back to the global value).
    """
    merged: dict[str, dict[str, Any]] = {}
    for sym, item in (getattr(current, "instruments", None) or {}).items():
        merged[normalize_instrument(sym)] = {
            attr: getattr(item, attr)
            for attr in SL_GATE_ATTR_ALIASES
            if getattr(item, attr, None) is not None
        }
    for sym, item in (getattr(incoming, "instruments", None) or {}).items():
        slot = merged.setdefault(normalize_instrument(sym), {})
        for attr in SL_GATE_ATTR_ALIASES:
            if attr in getattr(item, "model_fields_set", set()):
                val = getattr(item, attr)
                if val is None:
                    slot.pop(attr, None)
                else:
                    slot[attr] = val
    return {
        sym: {SL_GATE_ATTR_ALIASES[a]: v for a, v in vals.items()}
        for sym, vals in merged.items()
        if vals
    }


def risk_mode(limits: Any) -> RiskMode:
    return RiskMode(str(getattr(limits, "risk_mode", "FIXED_BUCKET")))


def ratchet_curve(
    limits: Any, currency: str, units_per_usd: float | None = None
) -> RatchetCurve:
    """Ratchet curve in account currency from the owner's profile and overrides.

    ``ratchetProfile`` names the unit of ``ratchetSteps`` / ``bigRunnerMoney``: ``USD`` (dollars),
    ``USC`` (cents), ``R`` (multiples of the initial risk), ``AUTO`` (the account currency).
    Money amounts are converted to the account currency: with ``units_per_usd`` (account units per
    1 USD, e.g. 100 for USC, 0.92 for EUR, 150 for JPY) every profile is scaled by it, otherwise a
    cent account falls back to x100.
    """
    cur = (currency or "USD").upper()
    cent_account = cur in CENT_CURRENCIES
    profile = str(getattr(limits, "ratchet_profile", "AUTO") or "AUTO").upper()
    if profile == "AUTO":
        profile = "USC" if cent_account else "USD"
    breathing = float(getattr(limits, "breathing_r", DEFAULT_BREATHING_R))
    big_r = float(getattr(limits, "big_runner_r", 4.0))
    raw_steps = getattr(limits, "ratchet_steps", None)
    steps = tuple((float(p), float(lk)) for p, lk in raw_steps) if raw_steps else None
    raw_money = getattr(limits, "big_runner_money", None)
    big_money = float(raw_money) if raw_money not in (None, "") else None

    if profile == "R":
        return RatchetCurve(
            mode="r",
            breathing_r=breathing,
            steps=steps or DEFAULT_R_STEPS,
            big_runner_money=None,
            big_runner_r=big_r,
            currency=cur,
        )
    base = RatchetCurve.usc_cent() if profile == "USC" else RatchetCurve.usd_sandbox()
    unit_steps = steps or base.steps
    unit_big = big_money if big_money is not None else base.big_runner_money
    # profile unit -> account currency
    if units_per_usd is not None and units_per_usd > 0:
        scale = units_per_usd if profile == "USD" else units_per_usd / CENT_SCALE
    elif profile == "USD" and cent_account:
        scale = CENT_SCALE
    elif profile == "USC" and not cent_account:
        scale = 1.0 / CENT_SCALE
    else:
        scale = 1.0
    return RatchetCurve(
        mode="money",
        breathing_r=breathing,
        steps=tuple((p * scale, lk * scale) for p, lk in unit_steps),
        big_runner_money=None if unit_big is None else unit_big * scale,
        big_runner_r=big_r,
        currency=cur,
    )


def desk_settings_view(limits: Any) -> Mapping[str, Any]:
    return {alias: getattr(limits, attr) for attr, alias in DESK_FIELDS.items()}
