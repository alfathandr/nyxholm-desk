"""Exness Pro instant-execution requote handling: detection predicate and deviation math.

Pro accounts execute non-crypto symbols with *instant execution*: the broker fills only at the
requested price within ``deviation`` points, otherwise it answers with a requote / price-changed
rejection. Policy:

- Open: send ``deviation`` = factor x maxChasePrice (in points), factor clamped to 0.30..0.50.
  A requote is never retried; the runtime returns a structured ``REQUOTE`` result and the AI
  re-evaluates on its next cycle with the new price.
- Close (manual, AI or emergency): retry immediately up to 2 times with a fresh price, widening
  the deviation each attempt up to 2x the live spread.
"""

from __future__ import annotations

import math
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from app.instruments import get_instrument_profile

PRO_DEVIATION_FACTOR_DEFAULT = Decimal("0.40")
PRO_DEVIATION_FACTOR_MIN = Decimal("0.30")
PRO_DEVIATION_FACTOR_MAX = Decimal("0.50")
CLOSE_REQUOTE_MAX_RETRIES = 2
CLOSE_REQUOTE_SPREAD_MULTIPLIER = Decimal("2")
REQUOTE_REASON_CODE = "REQUOTE"

# MT5 trade server return codes surfaced by Exness: 10004 TRADE_RETCODE_REQUOTE,
# 10020 TRADE_RETCODE_PRICE_CHANGED. MQL4 legacy: 138 ERR_REQUOTE, 135 ERR_PRICE_CHANGED.
# Exness Trading API: 6000 EXECUTION_REQUOTE.
REQUOTE_ERROR_CODES = frozenset({6000, 10004, 10020, 138, 135})
_REQUOTE_MARKERS = (
    "requote",
    "re-quote",
    "price_changed",
    "price changed",
    "pricechanged",
    "price has changed",
)


def _text_is_requote(text: str | None) -> bool:
    low = (text or "").strip().lower()
    return bool(low) and any(marker in low for marker in _REQUOTE_MARKERS)


def is_requote_error(exc: BaseException) -> bool:
    """True when an Exness error (or ack payload) reports a requote / price-changed rejection."""
    code = getattr(exc, "code", None)
    if isinstance(code, int) and code in REQUOTE_ERROR_CODES:
        return True
    return _text_is_requote(getattr(exc, "error_message", None)) or _text_is_requote(str(exc))


def is_requote_ack(payload: dict[str, Any] | None) -> bool:
    """True for a 2xx operation payload whose terminal status is a requote rejection."""
    if not isinstance(payload, dict):
        return False
    status = str(payload.get("status") or "").lower()
    if status not in ("rejected", "failed", "requote"):
        return False
    if status == "requote":
        return True
    raw_code = payload.get("error_code") or payload.get("code") or payload.get("retcode")
    try:
        if raw_code is not None and int(raw_code) in REQUOTE_ERROR_CODES:
            return True
    except (TypeError, ValueError):
        pass
    return any(
        _text_is_requote(str(payload.get(key) or ""))
        for key in ("message", "error_message", "reason", "comment")
    )


def clamp_pro_deviation_factor(raw: Decimal | str | float | None) -> Decimal:
    try:
        val = Decimal(str(raw)) if raw is not None and str(raw).strip() else None
    except (ArithmeticError, ValueError):
        val = None
    if val is None or not val.is_finite():
        return PRO_DEVIATION_FACTOR_DEFAULT
    return min(PRO_DEVIATION_FACTOR_MAX, max(PRO_DEVIATION_FACTOR_MIN, val))


def price_to_points(price_distance: Decimal, point_digits: int) -> int:
    """Convert a quote price distance to integer broker points (at least 1)."""
    if price_distance <= 0:
        return 0
    points = (price_distance * (Decimal(10) ** point_digits)).to_integral_value(
        rounding=ROUND_HALF_UP
    )
    return max(1, int(points))


def is_requote_execution_symbol(account_type: str | None, symbol: str | None) -> bool:
    """Pro accounts use instant execution (requotes) for every non-crypto instrument."""
    if (account_type or "").strip().lower() != "pro":
        return False
    return get_instrument_profile(symbol).category != "crypto"


def pro_open_deviation_points(
    max_chase_price: Decimal | None, factor: Decimal | str | None, point_digits: int
) -> int | None:
    """Deviation for a Pro open: clamp(0.30..0.50) x maxChasePrice, in points."""
    if max_chase_price is None or max_chase_price <= 0:
        return None
    pts = price_to_points(max_chase_price * clamp_pro_deviation_factor(factor), point_digits)
    return min(pts, 500) if pts > 0 else None


def close_retry_deviations(
    base_points: int | None,
    spread_points: Decimal | float | int | None,
    retries: int = CLOSE_REQUOTE_MAX_RETRIES,
) -> list[int]:
    """Deviation for each close retry, widening linearly up to 2x the live spread.

    The cap is ``max(base, 2 x spread)`` so a retry never narrows the first attempt.
    """
    base = max(0, int(base_points or 0))
    try:
        spread = Decimal(str(spread_points)) if spread_points is not None else Decimal("0")
    except (ArithmeticError, ValueError):
        spread = Decimal("0")
    cap = max(base, int(math.ceil(max(spread, Decimal("0")) * CLOSE_REQUOTE_SPREAD_MULTIPLIER)))
    if cap <= 0:
        cap = 1
    out: list[int] = []
    for i in range(1, retries + 1):
        step = base + int(math.ceil((cap - base) * i / retries))
        out.append(min(500, max(step, out[-1] if out else base, 1)))
    return out
