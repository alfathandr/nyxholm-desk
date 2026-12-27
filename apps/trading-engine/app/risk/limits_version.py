"""Content-addressed version of the risk limits that a guard decision was evaluated against.

Every execution receipt, pending action marker and audit entry stores ``riskLimitsVersion``
plus the snapshot so an order can always be traced back to the exact limits in force.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from app.instruments import get_instrument_profile, normalize_instrument
from app.schemas.trading import LimitName, TradingRiskLimits


def limit_off(limits: Any, name: LimitName) -> bool:
    """The owner switched this account limit off."""
    return name in (getattr(limits, "disabled_limits", None) or ())


def effective_max_total_lots(limits: TradingRiskLimits, instrument: str | None = None) -> str:
    """Aggregate lot cap for ``instrument``; defaults to its maxLotPerTrade when unset."""
    canon = normalize_instrument(instrument or limits.active_instrument)
    inst = limits.instruments.get(canon)
    if inst is not None:
        return inst.max_total_lots or inst.max_lot_per_trade
    if canon == normalize_instrument(limits.active_instrument):
        return limits.max_total_lots or limits.max_lot_per_trade
    return f"{get_instrument_profile(canon).default_max_lot:.2f}"


def risk_limits_snapshot(
    limits: TradingRiskLimits, instrument: str | None = None
) -> dict[str, Any]:
    """Effective limits that apply to ``instrument`` (global caps + per-instrument caps)."""
    canon = normalize_instrument(instrument or limits.active_instrument)
    inst = limits.instruments.get(canon)
    is_active = canon == normalize_instrument(limits.active_instrument)
    if inst is not None:
        per = {
            "maxLotPerTrade": inst.max_lot_per_trade,
            "maxTotalLots": inst.max_total_lots or inst.max_lot_per_trade,
            "maxSpreadPrice": inst.max_spread_price,
            "maxSpreadCostUsd": inst.max_spread_cost_usd,
            "maxEntryDriftPrice": inst.max_entry_drift_price,
            "maxChasePrice": inst.max_chase_price,
            "minRoomToTargetPrice": inst.min_room_to_target_price,
            "allowPendingOrders": bool(inst.allow_pending_orders),
            "instrumentRevision": int(inst.revision),
        }
    else:
        per = {
            "maxLotPerTrade": limits.max_lot_per_trade,
            "maxTotalLots": effective_max_total_lots(limits, canon),
            "maxSpreadPrice": limits.max_spread_price if is_active else None,
            "maxSpreadCostUsd": limits.max_spread_cost_usd if is_active else None,
            "maxEntryDriftPrice": limits.max_entry_drift_price if is_active else None,
            "maxChasePrice": limits.max_chase_price if is_active else None,
            "minRoomToTargetPrice": limits.min_room_to_target_price if is_active else None,
            "allowPendingOrders": bool(limits.allow_pending_orders) if is_active else False,
            "instrumentRevision": 0,
        }
    return {
        "instrument": canon,
        "revision": int(limits.revision),
        "requireStopLoss": True,
        "maxOpenPositions": int(limits.max_open_positions),
        "maxDailyLossUsd": limits.max_daily_loss_usd,
        "maxRiskPerTradeUsd": limits.max_risk_per_trade_usd,
        "maxQuoteAgeMs": int(limits.max_quote_age_ms),
        # Only when set, so version ids of existing configurations do not change.
        **(
            {"maxRiskPctOfEquity": limits.max_risk_pct_of_equity}
            if limits.max_risk_pct_of_equity
            else {}
        ),
        **({"disabledLimits": sorted(limits.disabled_limits)} if limits.disabled_limits else {}),
        **per,
    }


def risk_limits_version(snapshot: dict[str, Any]) -> str:
    """Stable ``r<global>.<instrument>-<sha12>`` identifier of a limits snapshot."""
    canonical = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), default=str)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]
    return f"r{snapshot.get('revision', 0)}.{snapshot.get('instrumentRevision', 0)}-{digest}"


def describe_risk_limits(
    limits: TradingRiskLimits, instrument: str | None = None
) -> tuple[str, dict[str, Any]]:
    """Return ``(riskLimitsVersion, snapshot)`` for ``instrument``."""
    snap = risk_limits_snapshot(limits, instrument)
    return risk_limits_version(snap), snap
