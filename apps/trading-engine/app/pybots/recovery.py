"""Reconciliation of Python bot orders against the broker.

An order whose outcome is unclear (timeout, ack without positionId) stays UNKNOWN until the
broker explains it: the operation status says it was rejected, or a position / deal is found.
It is never dropped just because time passed. Only the owner may release it by hand.

A broker position is adopted into the bot ledger only on evidence, tried in this order:
  1. position id bound to the request id (origin registry, filled by WS events);
  2. ``nyx:py:<id>`` comment tag;
  3. position id returned by the broker operation status;
  4. exactly one position with the same instrument, side, volume and SL/TP, opened inside the
     submit window, that no ledger row and no manual / AI / MCP origin claims.
Manual positions are never adopted: rule 4 needs the bot's own SL/TP on the position.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from app.instruments import get_instrument_profile, normalize_instrument
from app.ledger.origins import (
    ORIGIN_EXTERNAL,
    ORIGIN_PYTHON_BOT,
    make_comment_tag,
    parse_comment_tag,
)
from app.pybots.config import STRATEGY_VERSION

if TYPE_CHECKING:
    from app.pybots.orchestrator import PyBotsEngine

logger = logging.getLogger("nyxholm.pybots.recovery")

# A SUBMITTED order younger than this may still be inside its own submit call.
SUBMITTED_GRACE_SECONDS = 60.0
# Fingerprint window around the moment the order was recorded.
MATCH_BEFORE_SECONDS = 5.0
MATCH_AFTER_SECONDS = 60.0
# After this long an unexplained order is reported to the owner once.
UNKNOWN_ALERT_SECONDS = 300.0
HISTORY_LIMIT = 100
# Pages read back to the order before a manual release; a longer gap counts as unreadable.
HISTORY_PAGES = 20
# The owner may not release an order that could still fill: the whole match window must be over.
RELEASE_MIN_AGE_SECONDS = MATCH_AFTER_SECONDS
DEAD_OPERATION = ("rejected", "failed", "cancelled", "requote")
CLOSE_KINDS = ("close", "sl", "tp", "stop_out")
# Human labels of the adoption rules -> codes stored as attribution.resolvedBy.
RESOLUTION_CODES = {
    "request id": "request_id",
    "comment": "comment_tag",
    "status operasi": "operation_status",
    "instrumen, arah, volume, SL, waktu": "fingerprint",
}


def _ts(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).timestamp()


def intent_of(order: dict[str, Any]) -> dict[str, Any]:
    """The ledger row the order would have written (empty for orders recorded before it)."""
    try:
        data = json.loads(order.get("intent_json") or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def belongs_to(order: dict[str, Any], mode: str, account_key: str) -> bool:
    if order["mode"] != mode:
        return False
    return intent_of(order).get("account_key") in (None, account_key)


def drop_snapshot_cache(eng: PyBotsEngine) -> None:
    """Make the next position / history read a new broker request."""
    invalidate = getattr(eng._rt.active_adapter(), "invalidate_cache", None)  # noqa: SLF001
    if callable(invalidate):
        invalidate()


async def broker_positions(eng: PyBotsEngine) -> list[Any]:
    adapter = eng._rt.active_adapter()  # noqa: SLF001
    return list(await adapter.list_positions(eng._rt.market_data.latest_tick))  # noqa: SLF001


async def history_items(eng: PyBotsEngine) -> list[Any] | None:
    """Recent broker deals, or None when the history cannot be read."""
    adapter = eng._rt.active_adapter()  # noqa: SLF001
    try:
        resp = await adapter.list_history(limit=HISTORY_LIMIT)
    except Exception as exc:
        logger.debug("history read failed: %s", exc)
        return None
    return list(resp.items)


async def unattributed_count(
    eng: PyBotsEngine, instrument: str, *, include_external: bool = True
) -> int:
    """Broker positions of ``instrument`` that no bot row owns and nobody else is known to have
    opened (EXTERNAL, or PYTHON_BOT without a row). Raises when the broker cannot be read."""
    mode = eng._broker_mode()  # noqa: SLF001
    claimed = set(eng.store.owners_map(eng.bridge.account_key(mode)))
    origins = eng._rt.origins  # noqa: SLF001
    counted = (ORIGIN_EXTERNAL, ORIGIN_PYTHON_BOT) if include_external else (ORIGIN_PYTHON_BOT,)
    count = 0
    for p in await broker_positions(eng):
        if normalize_instrument(p.instrument) != instrument or str(p.id) in claimed:
            continue
        if origins.get_origin(str(p.id), p.comment) in counted:
            count += 1
    return count


def _adoptable(eng: PyBotsEngine, pid: str, comment: str | None, claimed: set[str]) -> bool:
    if pid in claimed:
        return False
    origin = eng._rt.origins.get_origin(pid, comment)  # noqa: SLF001
    return origin in (ORIGIN_EXTERNAL, ORIGIN_PYTHON_BOT)


def suspects(
    eng: PyBotsEngine, order: dict[str, Any], positions: list[Any]
) -> list[dict[str, Any]]:
    """Broker positions that could be this unexplained order: same instrument and side, opened
    no earlier than the order, claimed by no bot row and no manual / AI / MCP origin."""
    claimed = set(eng.store.owners_map(eng.bridge.account_key(order["mode"])))
    created = _ts(order["created_at"]) or 0.0
    out: list[dict[str, Any]] = []
    for p in positions:
        if normalize_instrument(p.instrument) != order["instrument"] or p.side != order["side"]:
            continue
        opened = p.opened_at.timestamp() if p.opened_at else None
        if opened is not None and opened < created - MATCH_BEFORE_SECONDS:
            continue
        if not _adoptable(eng, str(p.id), p.comment, claimed):
            continue
        out.append(
            {
                "positionId": str(p.id),
                "volume": float(p.volume),
                "openPrice": float(p.open_price),
                "openedAt": p.opened_at.isoformat() if p.opened_at else None,
            }
        )
    return out


async def deals_since(eng: PyBotsEngine, since: float) -> list[Any] | None:
    """Every broker deal from ``since`` on, or None when that cannot be read completely."""
    adapter = eng._rt.active_adapter()  # noqa: SLF001
    out: list[Any] = []
    cursor: str | None = None
    for _ in range(HISTORY_PAGES):
        try:
            page = await adapter.list_history(limit=HISTORY_LIMIT, cursor=cursor)
        except Exception as exc:
            logger.warning("deal history read failed: %s", exc)
            return None
        out.extend(page.items)
        cursor = page.next_cursor
        if not cursor or any(d.timestamp.timestamp() < since for d in page.items):
            return out
    return None


def deal_suspects(
    eng: PyBotsEngine, order: dict[str, Any], deals: list[Any], known: set[str]
) -> list[str]:
    """Opening deals that could be this order, also when their position is closed already."""
    claimed = set(eng.store.owners_map(eng.bridge.account_key(order["mode"])))
    created = _ts(order["created_at"]) or 0.0
    out: list[str] = []
    for d in deals:
        if d.kind != "open" or d.timestamp.timestamp() < created - MATCH_BEFORE_SECONDS:
            continue
        side = d.direction or d.side
        if normalize_instrument(d.instrument) != order["instrument"] or (
            side is not None and side != order["side"]
        ):
            continue
        pid = str(d.position_id or d.id)
        if pid not in known and _adoptable(eng, pid, None, claimed):
            out.append(pid)
    return out


def _fingerprint(order: dict[str, Any], intent: dict[str, Any], p: Any) -> bool:
    sl, volume = intent.get("stop_loss"), intent.get("volume")
    created = _ts(order["created_at"])
    if sl is None or volume is None or created is None or not p.stop_loss or p.opened_at is None:
        return False
    if normalize_instrument(p.instrument) != order["instrument"] or p.side != order["side"]:
        return False
    if abs(float(p.volume) - float(volume)) > 1e-9:
        return False
    opened = p.opened_at.timestamp()
    if not created - MATCH_BEFORE_SECONDS <= opened <= created + MATCH_AFTER_SECONDS:
        return False
    digits = get_instrument_profile(order["instrument"]).point_digits
    tol = max(2 * 10**-digits, abs(float(sl)) * 1e-6)
    if abs(float(p.stop_loss) - float(sl)) > tol:
        return False
    tp = intent.get("take_profit")
    return tp is None or not p.take_profit or abs(float(p.take_profit) - float(tp)) <= tol


def _bound_position_ids(eng: PyBotsEngine, account_key: str) -> dict[str, str]:
    """request id -> broker position id, from origin rows already bound to a real position."""
    with eng._rt.store.connect() as conn:  # noqa: SLF001
        rows = conn.execute(
            "SELECT position_id, client_order_id FROM position_origins "
            "WHERE origin = 'PYTHON_BOT' AND account_key = ?",
            (account_key,),
        ).fetchall()
    return {
        str(r["client_order_id"]): str(r["position_id"])
        for r in rows
        if r["client_order_id"] and not str(r["position_id"]).startswith(("cid:", "order:"))
    }


def _operation_id(eng: PyBotsEngine, order: dict[str, Any]) -> str | None:
    op_id = order.get("operation_id")
    if not op_id:
        op_id = next(
            (
                a.get("operation_id")
                for a in eng._rt.store.list_unresolved_pending_actions(mode="real")  # noqa: SLF001
                if str(a.get("client_request_id")) == order["broker_cid"]
            ),
            None,
        )
    return str(op_id) if op_id and op_id != order["broker_cid"] else None


async def operation_problem(eng: PyBotsEngine, order: dict[str, Any]) -> str | None:
    """Why the broker operation behind the order still leaves its outcome open, else None.
    No operation id means the broker never answered: positions and deals decide then."""
    adapter = eng._rt.active_adapter()  # noqa: SLF001
    rest = getattr(adapter, "rest", None)
    op_id = _operation_id(eng, order) if rest is not None else None
    if op_id is None:
        return None
    try:
        raw = await rest.get_operation_status(op_id)
        status = str(adapter._normalize_operation_payload(raw).get("status") or "")  # noqa: SLF001
    except Exception as exc:
        if getattr(exc, "http_status", None) == 404:
            return None  # the broker answered: it has no such operation
        return f"status operasi {op_id} tidak terbaca: {exc}"
    if status.lower() in DEAD_OPERATION:
        return None
    return f"status operasi {op_id} masih {status or 'kosong'}"


async def _operation_status(eng: PyBotsEngine, order: dict[str, Any]) -> tuple[str, str]:
    """(status, position id) of the broker operation behind the order; empty when unknown."""
    adapter = eng._rt.active_adapter()  # noqa: SLF001
    rest = getattr(adapter, "rest", None)
    if rest is None:
        return "", ""
    op_id = _operation_id(eng, order)
    if op_id is None:
        return "", ""
    try:
        raw = await rest.get_operation_status(op_id)
        data = adapter._normalize_operation_payload(raw)  # noqa: SLF001
    except Exception as exc:
        logger.debug("operation status %s failed: %s", op_id, exc)
        return "", ""
    return str(data.get("status") or "").lower(), str(data.get("position_id") or "")


def _ledger_row(
    eng: PyBotsEngine,
    order: dict[str, Any],
    pid: str,
    *,
    open_price: float,
    volume: float,
    opened_at: datetime,
    stop_loss: float | None,
    take_profit: float | None,
) -> dict[str, Any]:
    intent = intent_of(order)
    mode = order["mode"]
    sl = stop_loss if stop_loss is not None else intent.get("stop_loss")
    sl = open_price if sl is None else sl
    return {
        **intent,
        "bot_id": order["bot_id"],
        "mode": mode,
        "account_key": eng.bridge.account_key(mode),
        "position_id": pid,
        "instrument": order["instrument"],
        "side": order["side"],
        "volume": volume,
        "initial_volume": intent.get("initial_volume") or volume,
        "open_price": open_price,
        "best_price": open_price,
        "worst_price": open_price,
        "stop_loss": sl,
        "take_profit": take_profit if take_profit is not None else intent.get("take_profit"),
        "initial_sl": intent.get("initial_sl") or sl,
        "client_order_id": order["client_order_id"],
        "broker_cid": order["broker_cid"],
        "entry_reason": intent.get("entry_reason") or "rekonsiliasi UNKNOWN",
        "strategy_version": intent.get("strategy_version") or STRATEGY_VERSION,
        "contract_size": intent.get("contract_size") or eng._contract_size(order["instrument"]),  # noqa: SLF001
        "opened_at": opened_at.astimezone(UTC).isoformat(),
    }


def _adopt(eng: PyBotsEngine, order: dict[str, Any], row: dict[str, Any], how: str) -> str:
    pid = row["position_id"]
    row = {
        **row,
        "attribution_json": json.dumps(
            {
                "resolvedBy": RESOLUTION_CODES.get(how, how),
                "positionIdReturned": False,
                "recordedAt": datetime.now(UTC).isoformat(),
            }
        ),
    }
    row_id = eng.store.insert_position(row)
    if (row.get("pyramid_layer") or 1) == 1 and not row.get("pyramid_group_id"):
        eng.store.update_position(row_id, pyramid_group_id=row_id)
    # Without this the ownership guard would refuse the bot's own SL moves.
    eng._rt.origins.register(  # noqa: SLF001
        pid, ORIGIN_PYTHON_BOT, client_order_id=order["broker_cid"],
        comment_tag=make_comment_tag(ORIGIN_PYTHON_BOT, order["broker_cid"]),
    )
    _resolve(eng, order, "CONFIRMED", position_id=pid)
    eng.store.audit(
        order["bot_id"],
        "ORDER_UNKNOWN",
        f"order {order['client_order_id']} ditemukan: posisi {pid} ({how})",
        instrument=order["instrument"],
        mode=order["mode"],
    )
    return row_id


def _resolve(
    eng: PyBotsEngine,
    order: dict[str, Any],
    status: str,
    *,
    position_id: str | None = None,
    message: str | None = None,
) -> None:
    eng.store.resolve_order(
        order["client_order_id"], status, position_id=position_id, message=message
    )
    try:
        eng._rt.store.resolve_pending_action(  # noqa: SLF001
            order["broker_cid"], status="confirmed" if status == "CONFIRMED" else "rejected"
        )
    except Exception as exc:  # pragma: no cover - the runtime action is only bookkeeping
        logger.debug("pending action %s not resolved: %s", order["broker_cid"], exc)


async def _resolve_unknown(eng: PyBotsEngine, positions: list[Any], mode: str) -> None:
    account_key = eng.bridge.account_key(mode)
    now = time.time()
    orders = [
        o
        for o in eng.store.unknown_orders()
        if belongs_to(o, mode, account_key)
        and not (
            o["status"] == "SUBMITTED"
            and now - (_ts(o["created_at"]) or now) < SUBMITTED_GRACE_SECONDS
        )
    ]
    if not orders:
        return
    by_id = {str(p.id): p for p in positions}
    bound = _bound_position_ids(eng, account_key)
    history: list[Any] | None = None
    for order in orders:
        claimed = set(eng.store.owners_map(account_key))
        pid, how = bound.get(order["broker_cid"], ""), "request id"
        if not pid:
            tag = parse_comment_tag(make_comment_tag(ORIGIN_PYTHON_BOT, order["broker_cid"]))
            hits = [str(p.id) for p in positions if parse_comment_tag(p.comment) == tag]
            pid, how = (hits[0], "comment") if len(hits) == 1 else ("", "")
        if not pid:
            status, pid = await _operation_status(eng, order)
            how = "status operasi"
            if status in DEAD_OPERATION:
                _resolve(eng, order, "REJECTED", message=f"broker: {status}")
                eng.store.audit(
                    order["bot_id"],
                    "ORDER_UNKNOWN",
                    f"order {order['client_order_id']} ditolak broker ({status})",
                    instrument=order["instrument"],
                    mode=mode,
                )
                continue
        if not pid:
            intent = intent_of(order)
            hits = [
                str(p.id)
                for p in positions
                if _fingerprint(order, intent, p)
                and _adoptable(eng, str(p.id), p.comment, claimed)
                and sum(_fingerprint(o, intent_of(o), p) for o in orders) == 1
            ]
            unique = len(hits) == 1
            pid = hits[0] if unique else ""
            how = "instrumen, arah, volume, SL, waktu" if unique else ""

        if pid and pid in claimed:
            _resolve(eng, order, "CONFIRMED", position_id=pid)
            continue
        if pid and pid in by_id:
            p = by_id[pid]
            _adopt(
                eng,
                order,
                _ledger_row(
                    eng,
                    order,
                    pid,
                    open_price=float(p.open_price),
                    volume=float(p.volume),
                    opened_at=p.opened_at or datetime.now(UTC),
                    stop_loss=float(p.stop_loss) if p.stop_loss else None,
                    take_profit=float(p.take_profit) if p.take_profit else None,
                ),
                how,
            )
            continue
        if pid:  # known position that is already gone: book it from the deals
            history = history if history is not None else await history_items(eng)
            deals = [d for d in history or [] if str(d.position_id or "") == pid]
            opened = next((d for d in deals if d.kind == "open" and d.entry_price), None)
            closes = [d for d in deals if d.kind in CLOSE_KINDS and d.exit_price]
            if opened is not None and closes:
                row = _ledger_row(
                    eng,
                    order,
                    pid,
                    open_price=float(opened.entry_price),
                    volume=float(opened.volume),
                    opened_at=opened.timestamp,
                    stop_loss=None,
                    take_profit=None,
                )
                row_id = _adopt(eng, order, row, how)
                fresh = next(
                    r for r in eng.store.open_positions(bot_id=order["bot_id"]) if r["id"] == row_id
                )
                eng._close_from_deals(order["bot_id"], fresh, closes)  # noqa: SLF001
                continue
        eng.hold_suspects[order["client_order_id"]] = suspects(eng, order, positions)
        _alert_unexplained(eng, order)


def _alert_unexplained(eng: PyBotsEngine, order: dict[str, Any]) -> None:
    age = time.time() - (_ts(order["created_at"]) or time.time())
    key = order["client_order_id"]
    if age < UNKNOWN_ALERT_SECONDS or key in eng._unknown_alerted:  # noqa: SLF001
        return
    eng._unknown_alerted.add(key)  # noqa: SLF001
    text = (
        f"order {key} belum diketahui nasibnya setelah {int(age // 60)} menit. Entry baru "
        f"{order['instrument']} ditahan. Periksa posisi dan riwayat di broker, lalu lepaskan."
    )
    eng.store.audit(
        order["bot_id"], "ORDER_UNKNOWN", text, instrument=order["instrument"], mode=order["mode"]
    )
    eng._notify(  # noqa: SLF001
        order["bot_id"],
        "bot_error",
        mode=order["mode"],
        instrument=order["instrument"],
        reason=text,
        dedupe=f"pyb-unknown:{key}",
    )


async def reconcile(eng: PyBotsEngine) -> None:
    """Explain UNKNOWN orders and book rows whose broker position is gone."""
    async with eng._reconcile_lock:  # noqa: SLF001
        # Only rows that existed before the snapshot was taken may be judged "gone".
        before = {r["id"] for r in eng.store.open_positions()}
        try:
            positions = await broker_positions(eng)
        except Exception as exc:
            logger.warning("reconcile list_positions failed: %s", exc)
            return
        mode = eng._broker_mode()  # noqa: SLF001
        await _resolve_unknown(eng, positions, mode)
        live_ids = {str(p.id) for p in positions}
        for row in eng.store.open_positions(
            mode=mode, account_key=eng.bridge.account_key(mode)
        ):
            if row["id"] not in before or str(row["position_id"]) in live_ids:
                continue
            quote = await eng.hub.quote(row["instrument"])
            if quote is not None:
                await eng._broker_gone(row["bot_id"], row, quote)  # noqa: SLF001
        eng.reconciled_at = datetime.now(UTC).isoformat()
