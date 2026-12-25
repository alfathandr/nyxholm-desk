"""Price levels where a bot's own rules will act on an open position (BE, SL+, partial TP).

Nothing here restates a rule. The position is replayed on a copy while the price walks from the
market toward the TP through the same ``manage_actions`` the live loop uses, with the bot's
effective config (account profile and instrument overrides included). A level is the first price
at which the real code acts, so a changed setting moves the level without a change here.

Market inputs (spread, ATR, candles) are frozen at their current values. Rules that depend on ATR
or candles are therefore marked ``estimated``. Time based exits are not price levels and are
left out.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from typing import Any

from app.pybots.indicators import Bar
from app.pybots.strategies import ManageAction, StrategyContext, manage_actions

_GROWTH = 1.05
_MAX_STEPS = 130  # about 220x the initial risk; only reached by positions without a TP
_BISECT = 24


def _context(ctx: StrategyContext, bot: str, row: dict[str, Any], mark: float) -> StrategyContext:
    buy = row["side"] == "buy"
    spread = ctx.spread
    regime = ctx.regime
    if bot == "trend_runner" and ctx.bars("M15"):
        # Its trailing stop follows closed M15 candles: assume one closes at the walked price.
        bar = Bar(ctx.bars("M15")[-1].t + 900, mark, mark, mark, mark)
        regime = replace(regime, bars={**regime.bars, "M15": [*ctx.bars("M15"), bar]})
    return replace(
        ctx,
        regime=regime,
        positions=[row],
        live_bid=mark if buy else mark - spread,
        live_ask=mark + spread if buy else mark,
    )


def _act(
    ctx: StrategyContext, bot: str, row: dict[str, Any], mark: float
) -> tuple[dict[str, Any], list[ManageAction]]:
    """Next action worth a level at ``mark``, and the row just before it.

    A moving trailing stop is booked first and the rules are asked again, as the next live cycle
    would: a bot whose own trailing acts would otherwise hide its ``management.*`` partial.
    """
    row = dict(row)
    here = _context(ctx, bot, row, mark)
    for _ in range(4):
        actions = [a for a in manage_actions(bot, here, row) if a.kind != "close"]
        if not actions or _news(row, actions):
            return row, actions
        _apply(ctx, row, actions)
    return row, []


def _apply(ctx: StrategyContext, row: dict[str, Any], actions: list[ManageAction]) -> float:
    """Book ``actions`` on the replayed row; returns the volume closed."""
    closed = 0.0
    for a in actions:
        if a.kind == "partial_close" and a.close_fraction is not None:
            step = ctx.lot_step
            vol = float(row["volume"])
            closed = round(int(vol * a.close_fraction / step + 1e-6) * step, 8)
            row["volume"] = round(vol - closed, 8)
        if a.new_sl is not None:
            row["stop_loss"] = a.new_sl
            row["sl_state"] = a.sl_state or row["sl_state"]
        if a.mark_partial:
            row["partial_done"] = 1
    return closed


def _news(row: dict[str, Any], actions: list[ManageAction]) -> bool:
    """True unless ``actions`` only move a stop that is already trailing."""
    return any(
        a.mark_partial or (a.new_sl is not None and row["sl_state"] != "trailing") for a in actions
    )


def _walk(start: float, limit: float | None, unit: float, d: int) -> Iterator[float]:
    dist = 0.0
    step = unit
    for _ in range(_MAX_STEPS):
        price = start + d * dist
        if price <= 0 or (limit is not None and (limit - price) * d <= 0):
            break
        yield price
        dist += step
        step *= _GROWTH
    if limit is not None:
        last = limit - d * unit * 1e-6  # at the TP itself the position is already closed
        if (last - start) * d > 0:
            yield last


def _is_estimate(ctx: StrategyContext, bot: str, action: ManageAction) -> bool:
    m = ctx.cfg.management
    if action.sl_state == "trailing":
        if bot == "trend_runner" and m.useBuiltInManagement:
            return True
        return m.trailEnabled and (m.trailMode == "atr_chandelier" or m.trailArmUnit == "atr")
    if action.sl_state == "be_plus" and bot == "mm_hunter" and m.useBuiltInManagement:
        return "informed-flow" in action.reason
    return m.beEnabled and m.beTriggerUnit == "atr"


def _replay(
    ctx: StrategyContext, bot: str, row: dict[str, Any], start: float, limit: float | None
) -> list[dict[str, Any]]:
    d = 1 if row["side"] == "buy" else -1
    risk = abs(float(row["open_price"]) - float(row["initial_sl"]))
    unit = max(risk / 40.0, 10.0**-ctx.point_digits)
    out: list[dict[str, Any]] = []
    prev = start
    for price in _walk(start, limit, unit, d):
        # Several rules can act inside one step: take them in price order.
        for _ in range(6):
            settled, actions = _act(ctx, bot, row, price)
            if not actions:
                row.update(settled)
                break
            lo, hi = prev, price
            first = _act(ctx, bot, row, lo)
            if first[1]:
                hi, (settled, actions) = lo, first
            else:
                for _ in range(_BISECT):
                    mid = (lo + hi) / 2.0
                    found = _act(ctx, bot, row, mid)
                    if found[1]:
                        hi, (settled, actions) = mid, found
                    else:
                        lo = mid
            row.update(settled)
            closed = _apply(ctx, row, actions)
            out.extend(_levels(ctx, bot, row, actions, hi, closed))
            prev = hi
        prev = price
        row["best_price"] = price
    return out


def _levels(
    ctx: StrategyContext,
    bot: str,
    row: dict[str, Any],
    actions: list[ManageAction],
    price: float,
    closed: float,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []

    def add(kind: str, a: ManageAction, new_sl: float | None, vol: float | None) -> None:
        out.append(
            {
                "kind": kind,
                "price": round(price, ctx.point_digits),
                "newStopLoss": None if new_sl is None else round(new_sl, ctx.point_digits),
                "closeVolume": vol,
                "done": False,
                "estimated": _is_estimate(ctx, bot, a),
            }
        )

    for a in actions:
        if a.kind == "partial_close":
            add("partial", a, None, closed)
        elif a.new_sl is not None:
            add("trail" if a.sl_state == "trailing" else "be", a, a.new_sl, None)
    if closed <= 0 and any(a.mark_partial for a in actions):
        # The rule is on, but the lot cannot be split: the bot skips the partial close.
        add("partial_skipped", actions[0], None, None)
    return out


def _reached(ctx: StrategyContext, bot: str, row: dict[str, Any]) -> list[dict[str, Any]]:
    """Levels that already fired, read from the stored position state."""
    open_p = float(row["open_price"])
    d = 1 if row["side"] == "buy" else -1
    state = row.get("sl_state") or "initial"
    out: list[dict[str, Any]] = []
    volume = float(row["volume"])
    closed = round(float(row["initial_volume"]) - volume, 8)
    if closed > 0:
        gross = float(row.get("realized_partial_usd") or 0.0)
        cs = float(row.get("contract_size") or 1.0)
        out.append(
            {
                "kind": "partial",
                "price": round(open_p + d * gross / (closed * cs), ctx.point_digits),
                "newStopLoss": None,
                "closeVolume": closed,
                "done": True,
                "estimated": False,
            }
        )
    best = row.get("best_price")
    if state == "initial" or best is None or (float(best) - open_p) * d <= 0:
        return out
    fresh = {
        **row,
        "volume": row["initial_volume"],
        "stop_loss": row["initial_sl"],
        "sl_state": "initial",
        "partial_done": 0,
        "best_price": None,
    }
    wanted = {"be", "trail"} if state == "trailing" else {"be"}
    for lv in _replay(ctx, bot, fresh, open_p, float(best) + d * 10.0**-ctx.point_digits):
        if lv["kind"] in wanted:
            out.append({**lv, "done": True})
    return out


def exit_plan(ctx: StrategyContext, bot: str, row: dict[str, Any]) -> list[dict[str, Any]]:
    """Reached and upcoming levels of one open row, nearest to the entry first."""
    d = 1 if row["side"] == "buy" else -1
    mark = ctx.bid if d > 0 else ctx.ask
    if mark <= 0:
        return []
    # Held time zero: a time stop that is about to fire must not hide the price levels.
    row = {**row, "opened_at": _iso(ctx.now_ts), "sl_state": row.get("sl_state") or "initial"}
    tp = row.get("take_profit")
    reached = _reached(ctx, bot, row)
    ahead = _replay(ctx, bot, dict(row), mark, float(tp) if tp is not None else None)
    # A part closed by the AI or the owner stays listed next to the bot's own partial TP.
    coming = {a["kind"] for a in ahead} - {"partial"}
    levels = [lv for lv in reached if lv["kind"] not in coming] + ahead
    return sorted(levels, key=lambda lv: (float(lv["price"]) - float(row["open_price"])) * d)


def _iso(ts: float) -> str:
    from datetime import UTC, datetime

    return datetime.fromtimestamp(ts, UTC).isoformat()
