"""Canonical trade pairing, direction and exit classification.

One place decides three facts about a closed trade:

* direction: always the side of the OPENING deal. Exness reports the closing deal of a SELL
  position as a BUY deal, so a close deal's side is never trusted as the trade direction. When
  no opening deal or registry side is known, the close deal side is inverted as a last resort
  and the result is flagged ``close_inverted``.
* aggregation: partial closes and multi-fill closes of one positionId are summed (volume,
  commission, swap, net PnL) and the exit price is the volume-weighted average (VWAP).
* exitReason: one of ``EXIT_REASONS`` derived from actor metadata, broker deal kind, exit price
  versus the last recorded SL/TP, entry price and net PnL.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

ExitReason = Literal[
    "SL_HIT",
    "SL_PLUS_HIT",
    "BE_HIT",
    "TP_PARTIAL",
    "TP_HIT",
    "AI_CLOSE",
    "MANUAL_CLOSE",
    "BOT_CLOSE",
    "STOP_OUT",
    "KILL_SWITCH",
    "UNKNOWN",
]
EXIT_REASONS: tuple[str, ...] = (
    "SL_HIT",
    "SL_PLUS_HIT",
    "BE_HIT",
    "TP_PARTIAL",
    "TP_HIT",
    "AI_CLOSE",
    "MANUAL_CLOSE",
    "BOT_CLOSE",
    "STOP_OUT",
    "KILL_SWITCH",
    "UNKNOWN",
)
CloseOrigin = Literal["broker", "ai", "bot", "manual", "system", "unknown"]
DirectionSource = Literal["open_deal", "registry", "position", "close_inverted", "unknown"]

CLOSE_KINDS: frozenset[str] = frozenset({"close", "sl", "tp", "stop_out"})
FEE_KINDS: frozenset[str] = frozenset({"swap_fee", "commission"})
AI_ACTORS: frozenset[str] = frozenset(
    {"ai", "ai_agent", "autopilot", "bot", "mcp", "ai_close", "armed_plan"}
)
MANUAL_ACTORS: frozenset[str] = frozenset({"manual", "manual_close", "user", "web", "owner"})

# Default break-even band in account money: a stop that nets within +/- this amount is BE.
DEFAULT_BE_BAND = Decimal("0.10")
ZERO = Decimal(0)
# Python bots closing their own positions (not the AI Autopilot and not a person).
BOT_ACTORS: frozenset[str] = frozenset({"python_bot", "bot_close"})

_LEGACY_TRIGGER_MAP: dict[str, str] = {
    "sl": "SL_HIT",
    "sl_hit": "SL_HIT",
    "sl_triggered": "SL_HIT",
    "sl_plus": "SL_PLUS_HIT",
    "sl_plus_hit": "SL_PLUS_HIT",
    "break_even": "BE_HIT",
    "be": "BE_HIT",
    "be_hit": "BE_HIT",
    "tp": "TP_HIT",
    "tp_hit": "TP_HIT",
    "tp_triggered": "TP_HIT",
    "tp_partial": "TP_PARTIAL",
    "stop_out": "STOP_OUT",
    "kill_switch": "KILL_SWITCH",
    "ai_close": "AI_CLOSE",
    "manual_close": "MANUAL_CLOSE",
    "bot_close": "BOT_CLOSE",
}

_TP_RE = re.compile(r"(?:\btp\b|\[tp\b|take[_\s-]?profit|takeprofit|tp[_\s-]?trigger)")
_SL_RE = re.compile(r"(?:\bsl\b|\[sl\b|stop[_\s-]?loss|stoploss|sl[_\s-]?trigger)")
_SO_RE = re.compile(r"(?:stop[_\s-]?out|stopout|\bso:|\[so\b|margin)")


def _dec(raw: Any) -> Decimal | None:
    if raw is None:
        return None
    if isinstance(raw, Decimal):
        return raw
    text = str(raw).strip()
    if not text:
        return None
    try:
        return Decimal(text)
    except (InvalidOperation, ValueError):
        return None


def _norm_side(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    return s if s in ("buy", "sell") else ""


def opposite_side(side: str | None) -> str:
    s = _norm_side(side)
    return {"buy": "sell", "sell": "buy"}.get(s, "")


def resolve_direction(
    *,
    open_side: str | None = None,
    known_side: str | None = None,
    close_side: str | None = None,
    close_side_is_position_side: bool = False,
) -> tuple[str, DirectionSource]:
    """Return (direction, source). Never trusts a broker close deal side as the direction."""
    if s := _norm_side(open_side):
        return s, "open_deal"
    if s := _norm_side(known_side):
        return s, "registry"
    if close_side_is_position_side and (s := _norm_side(close_side)):
        return s, "position"
    if s := opposite_side(close_side):
        return s, "close_inverted"
    return "", "unknown"


def vwap(fills: Iterable[tuple[Decimal | str | None, Decimal | str | None]]) -> Decimal | None:
    """Volume-weighted average price over (price, volume) fills; None when nothing usable."""
    num = ZERO
    den = ZERO
    for price_raw, vol_raw in fills:
        price = _dec(price_raw)
        vol = _dec(vol_raw)
        if price is None or vol is None or vol <= ZERO:
            continue
        num += price * vol
        den += vol
    if den <= ZERO:
        return None
    return num / den


def origin_for_reason(reason: str) -> CloseOrigin:
    if reason in ("SL_HIT", "SL_PLUS_HIT", "BE_HIT", "TP_PARTIAL", "TP_HIT", "STOP_OUT"):
        return "broker"
    if reason == "AI_CLOSE":
        return "ai"
    if reason == "MANUAL_CLOSE":
        return "manual"
    if reason == "BOT_CLOSE":
        return "bot"
    if reason == "KILL_SWITCH":
        return "system"
    return "unknown"


def classify_stop_exit(
    *,
    direction: str,
    entry_price: Any = None,
    exit_price: Any = None,
    net_pnl: Any = None,
    be_band: Decimal = DEFAULT_BE_BAND,
    price_tolerance: Decimal = ZERO,
) -> str:
    """Split a stop-loss fill into SL_HIT, BE_HIT or SL_PLUS_HIT.

    Net PnL wins when known: a loss is SL_HIT, a result inside the BE band is BE_HIT and a
    profit above the band is SL_PLUS_HIT (stop already moved into profit).
    """
    pnl = _dec(net_pnl)
    if pnl is not None:
        if pnl < ZERO:
            return "SL_HIT"
        if pnl <= be_band:
            return "BE_HIT"
        return "SL_PLUS_HIT"
    entry = _dec(entry_price)
    exit_p = _dec(exit_price)
    if entry is None or exit_p is None or direction not in ("buy", "sell"):
        return "SL_HIT"
    rel = (exit_p - entry) if direction == "buy" else (entry - exit_p)
    if rel < -price_tolerance:
        return "SL_HIT"
    if rel <= price_tolerance:
        return "BE_HIT"
    return "SL_PLUS_HIT"


def _actor_reason(actor: str) -> str | None:
    a = actor.strip().lower()
    if not a:
        return None
    if a in BOT_ACTORS:
        return "BOT_CLOSE"
    if a in AI_ACTORS or a.startswith("ai_") or a.startswith("autopilot"):
        return "AI_CLOSE"
    if a in MANUAL_ACTORS or a.startswith("manual"):
        return "MANUAL_CLOSE"
    if a.startswith("kill_switch"):
        return "KILL_SWITCH"
    return None


def classify_exit_reason(
    *,
    direction: str,
    entry_price: Any = None,
    exit_price: Any = None,
    net_pnl: Any = None,
    stop_loss: Any = None,
    take_profit: Any = None,
    raw_kind: str = "",
    raw_reason: str = "",
    actor: str = "",
    partial: bool = False,
    price_tolerance: Decimal = ZERO,
    be_band: Decimal = DEFAULT_BE_BAND,
) -> str:
    """Classify a close into one of EXIT_REASONS. Pure and deterministic."""
    kind = raw_kind.strip().lower()
    reason = raw_reason.strip().lower()
    direction = _norm_side(direction)

    def _stop() -> str:
        return classify_stop_exit(
            direction=direction,
            entry_price=entry_price,
            exit_price=exit_price,
            net_pnl=net_pnl,
            be_band=be_band,
            price_tolerance=price_tolerance,
        )

    def _tp() -> str:
        return "TP_PARTIAL" if partial else "TP_HIT"

    if reason.startswith("kill_switch") or actor.strip().lower() == "kill_switch":
        return "KILL_SWITCH"
    if kind == "stop_out" or _SO_RE.search(reason):
        return "STOP_OUT"
    if kind == "tp" or _TP_RE.search(reason):
        return _tp()
    if kind == "sl" or _SL_RE.search(reason):
        return _stop()
    by_actor = _actor_reason(actor) or _actor_reason(reason)
    if by_actor is not None:
        return by_actor

    exit_p = _dec(exit_price)
    if exit_p is not None and direction in ("buy", "sell"):
        tp = _dec(take_profit)
        if tp is not None:
            hit_tp = (
                exit_p >= tp - price_tolerance
                if direction == "buy"
                else exit_p <= tp + price_tolerance
            )
            if hit_tp:
                return _tp()
        sl = _dec(stop_loss)
        if sl is not None:
            hit_sl = (
                exit_p <= sl + price_tolerance
                if direction == "buy"
                else exit_p >= sl - price_tolerance
            )
            if hit_sl:
                return _stop()
    return "UNKNOWN"


def exit_reason_from_trigger(
    close_trigger: str | None,
    *,
    source: str | None = None,
    partial: bool = False,
) -> str:
    """Map a legacy runtime closeTrigger ('sl', 'sl_plus', 'tp', ...) onto EXIT_REASONS."""
    trig = str(close_trigger or "").strip().lower()
    if trig.upper() in EXIT_REASONS:
        return trig.upper()
    mapped = _LEGACY_TRIGGER_MAP.get(trig)
    if mapped == "TP_HIT" and partial:
        return "TP_PARTIAL"
    if mapped is not None:
        return mapped
    by_actor = _actor_reason(str(source or ""))
    return by_actor or "UNKNOWN"


def enrich_close_event(payload: dict[str, Any]) -> dict[str, Any]:
    """Add `direction` and `exitReason` to a position_closed notification payload."""
    if payload.get("event") != "position_closed":
        return payload
    out = dict(payload)
    direction = _norm_side(out.get("direction")) or _norm_side(out.get("side"))
    if direction:
        out["direction"] = direction
    reason = str(out.get("exitReason") or "").strip().upper()
    if reason not in EXIT_REASONS:
        reason = exit_reason_from_trigger(
            str(out.get("closeTrigger") or ""),
            source=str(out.get("source") or ""),
            partial=bool(out.get("partial")),
        )
    out["exitReason"] = reason
    out.setdefault("origin", origin_for_reason(reason))
    return out


@dataclass
class PairedTrade:
    """One position's opening deal joined with all of its closing fills."""

    position_id: str
    instrument: str = ""
    direction: str = ""
    direction_source: DirectionSource = "unknown"
    entry_price: Decimal | None = None
    open_volume: Decimal = ZERO
    closed_volume: Decimal = ZERO
    vwap_exit: Decimal | None = None
    commission: Decimal = ZERO
    swap: Decimal = ZERO
    net_pnl: Decimal = ZERO
    opened_at: datetime | None = None
    closed_at: datetime | None = None
    close_kinds: list[str] = field(default_factory=list)
    close_reasons: list[str] = field(default_factory=list)
    close_count: int = 0

    @property
    def is_closed(self) -> bool:
        return self.close_count > 0

    @property
    def is_partial(self) -> bool:
        return (
            self.open_volume > ZERO
            and ZERO < self.closed_volume < self.open_volume
        )

    @property
    def last_kind(self) -> str:
        return self.close_kinds[-1] if self.close_kinds else ""

    @property
    def last_reason(self) -> str:
        return self.close_reasons[-1] if self.close_reasons else ""


def _attr(item: Any, name: str) -> Any:
    if isinstance(item, Mapping):
        return item.get(name)
    return getattr(item, name, None)


def pair_trades(
    items: Iterable[Any],
    *,
    known_sides: Mapping[str, str] | None = None,
    close_side_is_position_side: bool = False,
) -> dict[str, PairedTrade]:
    """Group history deals by positionId into PairedTrade records.

    `items` are TradingHistoryItem-like objects (or dicts with the same attribute names).
    """
    known = known_sides or {}
    by_pos: dict[str, PairedTrade] = {}
    opens: dict[str, Any] = {}
    closes: dict[str, list[Any]] = {}
    fees: dict[str, list[Any]] = {}
    for item in items:
        pid = str(_attr(item, "position_id") or "").strip()
        if not pid:
            continue
        kind = str(_attr(item, "kind") or "").lower()
        if kind == "open":
            prev = opens.get(pid)
            if prev is None or _ts(item) < _ts(prev):
                opens[pid] = item
        elif kind in CLOSE_KINDS:
            closes.setdefault(pid, []).append(item)
        elif kind in FEE_KINDS:
            fees.setdefault(pid, []).append(item)

    for pid in set(opens) | set(closes):
        open_deal = opens.get(pid)
        fills = sorted(closes.get(pid, []), key=_ts)
        close_side = _attr(fills[-1], "side") if fills else None
        direction, source = resolve_direction(
            open_side=_attr(open_deal, "side") if open_deal is not None else None,
            known_side=known.get(pid),
            close_side=close_side,
            close_side_is_position_side=close_side_is_position_side,
        )
        trade = PairedTrade(position_id=pid, direction=direction, direction_source=source)
        if open_deal is not None:
            trade.instrument = str(_attr(open_deal, "instrument") or "")
            trade.entry_price = _dec(_attr(open_deal, "entry_price"))
            trade.open_volume = _dec(_attr(open_deal, "volume")) or ZERO
            trade.opened_at = _attr(open_deal, "timestamp")
            trade.commission += _dec(_attr(open_deal, "commission")) or ZERO
            trade.swap += _dec(_attr(open_deal, "swap")) or ZERO
            trade.net_pnl += _dec(_attr(open_deal, "net_pnl")) or ZERO
        for fill in fills:
            trade.instrument = trade.instrument or str(_attr(fill, "instrument") or "")
            if trade.entry_price is None:
                trade.entry_price = _dec(_attr(fill, "entry_price"))
            trade.closed_volume += _dec(_attr(fill, "volume")) or ZERO
            trade.commission += _dec(_attr(fill, "commission")) or ZERO
            trade.swap += _dec(_attr(fill, "swap")) or ZERO
            trade.net_pnl += _dec(_attr(fill, "net_pnl")) or ZERO
            trade.close_kinds.append(str(_attr(fill, "kind") or "close").lower())
            trade.close_reasons.append(str(_attr(fill, "reason") or ""))
            trade.closed_at = _attr(fill, "timestamp")
            trade.close_count += 1
        for fee in fees.get(pid, []):  # charged to the balance as a deal of its own
            net = _dec(_attr(fee, "net_pnl")) or ZERO
            trade.net_pnl += net
            if str(_attr(fee, "kind")).lower() == "swap_fee":
                trade.swap += net
            else:
                trade.commission -= net
        trade.vwap_exit = vwap((_attr(f, "exit_price"), _attr(f, "volume")) for f in fills)
        by_pos[pid] = trade
    return by_pos


def _ts(item: Any) -> float:
    ts = _attr(item, "timestamp")
    if isinstance(ts, datetime):
        return ts.timestamp()
    return 0.0


@dataclass(frozen=True)
class CloseHint:
    """What the runtime knows about a close that the broker deal does not carry."""

    actor: str = ""
    close_kind: str = ""
    stop_loss: str | None = None
    take_profit: str | None = None
    side: str | None = None


def annotate_history(
    items: Sequence[Any],
    *,
    close_side_is_position_side: bool = False,
    hints: Mapping[str, CloseHint] | None = None,
    price_tolerance: Decimal = ZERO,
    be_band: Decimal = DEFAULT_BE_BAND,
) -> list[Any]:
    """Return copies of TradingHistoryItem objects with direction/exitReason/origin/vwapExit."""
    hint_map = hints or {}
    known = {pid: h.side for pid, h in hint_map.items() if h.side}
    trades = pair_trades(
        items, known_sides=known, close_side_is_position_side=close_side_is_position_side
    )
    out: list[Any] = []
    for item in items:
        pid = str(_attr(item, "position_id") or "")
        kind = str(_attr(item, "kind") or "").lower()
        trade = trades.get(pid) if pid else None
        update: dict[str, Any] = {}
        if kind == "open":
            update["direction"] = _norm_side(_attr(item, "side")) or None
            update["direction_source"] = "open_deal" if update["direction"] else None
        elif kind in CLOSE_KINDS:
            if trade is not None:
                direction, source = trade.direction, trade.direction_source
            else:
                direction, source = resolve_direction(
                    close_side=_attr(item, "side"),
                    close_side_is_position_side=close_side_is_position_side,
                )
            hint = hint_map.get(pid, CloseHint())
            partial = bool(trade is not None and trade.is_partial)
            reason = classify_exit_reason(
                direction=direction,
                entry_price=(
                    trade.entry_price
                    if trade is not None and trade.entry_price is not None
                    else _attr(item, "entry_price")
                ),
                exit_price=_attr(item, "exit_price"),
                net_pnl=_attr(item, "net_pnl"),
                stop_loss=hint.stop_loss,
                take_profit=hint.take_profit,
                raw_kind=(
                    hint.close_kind
                    if kind == "close" and hint.close_kind in ("sl", "tp", "stop_out")
                    else kind
                ),
                raw_reason=str(_attr(item, "reason") or ""),
                actor=hint.actor,
                partial=partial,
                price_tolerance=price_tolerance,
                be_band=be_band,
            )
            update.update(
                direction=direction or None,
                direction_source=source,
                exit_reason=reason,
                origin=origin_for_reason(reason),
                vwap_exit=(
                    _fmt_price(trade.vwap_exit, _attr(item, "exit_price"))
                    if trade is not None and trade.vwap_exit is not None
                    else None
                ),
            )
        copier: Callable[..., Any] | None = getattr(item, "model_copy", None)
        if update and copier is not None:
            out.append(copier(update=update))
        elif update and isinstance(item, dict):
            out.append({**item, **update})
        else:
            out.append(item)
    return out


def _fmt_price(value: Decimal, sample: Any) -> str:
    """Format a VWAP with the same number of decimals as the broker's own exit price."""
    digits = 2
    text = str(sample or "")
    if "." in text:
        digits = max(2, len(text.split(".", 1)[1]))
    return f"{value:.{digits}f}"
