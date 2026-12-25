"""Autopilot's automatic SL+ ("Auto-SL+ Kunci Profit") for positions opened by a Python bot.

Same steps as the Python Ratchet of the Autopilot's own positions, but always in multiples of the
position's initial risk (R). The money steps start at $1.50 of profit, while a bot risks about
$0.50 per trade, so on bot positions they would practically never act.
"""

from __future__ import annotations

from typing import Any

from app.risk.ratchet import DEFAULT_R_STEPS, RatchetCurve, curve_lock, round_to_tick, true_be_price

RUNNER_R = 4.0
RUNNER_TRAIL_R = 1.0


def lock_r(peak_r: float, curve: RatchetCurve) -> float | None:
    """Locked profit in R for a peak profit in R, None before the first step."""
    owner = curve.mode == "r"  # the owner chose steps in R: use them
    return curve_lock(
        peak_r,
        curve.steps if owner else DEFAULT_R_STEPS,
        breathing=curve.breathing_r,
        big_runner_at=(curve.big_runner_r if owner else None) or RUNNER_R,
        runner_trail=RUNNER_TRAIL_R,
    )


def trail_stop(
    row: dict[str, Any],
    *,
    bid: float,
    ask: float,
    digits: int,
    min_stop: float,
    commission: float,
    curve: RatchetCurve,
) -> tuple[float, float, float] | None:
    """(new SL, peak in R, locked R) when the stop should move now, else None.

    ``commission`` is the round trip cost as a price distance. When the price has already fallen
    back past the lock of the old peak (the switch was just turned on), the lock follows the
    current profit instead of being squeezed right under the price.
    """
    d = 1 if row["side"] == "buy" else -1
    entry, tick = float(row["open_price"]), 10.0**-digits
    risk = abs(entry - float(row["initial_sl"]))
    if risk <= 0:
        return None
    mark, spread = (bid if d > 0 else ask), max(0.0, ask - bid)
    now_r = (mark - entry) * d / risk
    best = row.get("best_price")
    peak_r = max(now_r, (float(best) - entry) * d / risk if best is not None else now_r)
    be = true_be_price(entry, row["side"], spread, commission, 0.0, 0.0)
    for profit_r in (peak_r, now_r):
        lock = lock_r(profit_r, curve)
        if lock is None:
            return None
        stop = round_to_tick(be + d * lock * risk, tick, "up" if d > 0 else "down")
        if (mark - stop) * d >= max(min_stop, spread, tick):
            current = row.get("stop_loss")
            if current is not None and (stop - float(current)) * d < max(spread / 2, tick):
                return None
            return stop, profit_r, lock
    return None


def trail_levels(
    row: dict[str, Any], *, spread: float, digits: int, commission: float, curve: RatchetCurve
) -> list[dict[str, Any]]:
    """Chart levels of the steps between the entry and the TP that still improve the stop."""
    d = 1 if row["side"] == "buy" else -1
    entry, tp, current = float(row["open_price"]), row.get("take_profit"), row.get("stop_loss")
    risk = abs(entry - float(row["initial_sl"]))
    if risk <= 0:
        return []
    be = true_be_price(entry, row["side"], spread, commission, 0.0, 0.0)
    steps = curve.steps if curve.mode == "r" else DEFAULT_R_STEPS
    best = row.get("best_price")
    out = []
    for at_r in sorted({max(p, curve.breathing_r) for p, _ in steps}):
        lock = lock_r(at_r, curve)
        price = round(entry + d * at_r * risk, digits)
        if lock is None or (tp is not None and (float(tp) - price) * d <= 0):
            continue
        stop = round_to_tick(be + d * lock * risk, 10.0**-digits, "up" if d > 0 else "down")
        reached = best is not None and (float(best) - price) * d >= 0
        held = current is not None and (float(current) - stop) * d >= 0
        if held and not reached:
            continue  # another rule already holds a better stop
        out.append(
            {
                "kind": "sl_plus",
                "price": price,
                "newStopLoss": stop,
                "closeVolume": None,
                "done": reached and held,
                "estimated": False,
            }
        )
    return out
