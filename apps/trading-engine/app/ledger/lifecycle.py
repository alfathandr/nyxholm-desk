"""Private correlation of trade execution events by request, order and position."""

from __future__ import annotations

import logging
import math
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from app import db
from app.domain import utc_now

if TYPE_CHECKING:
    from app.ledger.store import TradingStore

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS trade_lifecycle (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    mode TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    cycle_log_id TEXT,
    request_id TEXT,
    operation_id TEXT,
    order_id TEXT,
    position_id TEXT,
    instrument TEXT,
    side TEXT,
    entry_type TEXT,
    reason TEXT,
    price TEXT,
    previous_stop_loss TEXT,
    stop_loss TEXT,
    source_event_key TEXT,
    UNIQUE (mode, source_event_key)
);
CREATE INDEX IF NOT EXISTS trade_lifecycle_root_idx ON trade_lifecycle(mode, timestamp)
    WHERE entry_type IS NOT NULL;
CREATE INDEX IF NOT EXISTS trade_lifecycle_request_idx ON trade_lifecycle(mode, request_id);
CREATE INDEX IF NOT EXISTS trade_lifecycle_operation_idx ON trade_lifecycle(mode, operation_id);
CREATE INDEX IF NOT EXISTS trade_lifecycle_order_idx ON trade_lifecycle(mode, order_id);
CREATE INDEX IF NOT EXISTS trade_lifecycle_position_idx ON trade_lifecycle(mode, position_id);
"""


def _timestamp(value: Any) -> str:
    if isinstance(value, (int, float)) and math.isfinite(value):
        try:
            return datetime.fromtimestamp(
                value / 1000 if abs(value) >= 100_000_000_000 else value,
                UTC,
            ).isoformat()
        except (ValueError, OSError, OverflowError):
            pass
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).astimezone(UTC).isoformat()
    except ValueError:
        return utc_now().isoformat()


def record(
    store: TradingStore,
    mode: str,
    kind: str,
    status: str,
    *,
    timestamp: Any = None,
    cycle_log_id: str | None = None,
    request_id: str | None = None,
    operation_id: str | None = None,
    order_id: str | None = None,
    position_id: str | None = None,
    instrument: str | None = None,
    side: str | None = None,
    entry_type: str | None = None,
    reason: str | None = None,
    price: str | None = None,
    previous_stop_loss: str | None = None,
    stop_loss: str | None = None,
    source_event_key: str | None = None,
) -> None:
    try:
        with store.transaction() as conn:
            conn.execute(
                """
                INSERT INTO trade_lifecycle (
                    mode, kind, status, timestamp, cycle_log_id, request_id, operation_id,
                    order_id, position_id, instrument, side, entry_type, reason, price,
                    previous_stop_loss, stop_loss, source_event_key
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (mode, source_event_key) DO NOTHING
                """,
                (
                    mode,
                    kind,
                    status,
                    _timestamp(timestamp),
                    cycle_log_id,
                    request_id,
                    operation_id,
                    order_id,
                    position_id,
                    instrument,
                    side,
                    entry_type,
                    reason,
                    price,
                    previous_stop_loss,
                    stop_loss,
                    source_event_key,
                ),
            )
    except db.Error:
        logger.exception("Could not record private trade lifecycle event")


def _related(
    conn: db.Connection,
    mode: str,
    key: str,
    values: set[str],
) -> list[db.Row]:
    if not values:
        return []
    # Keys are fixed column names from query(), values are bound parameters.
    slots = ",".join("?" for _ in values)
    return conn.execute(
        f"SELECT * FROM trade_lifecycle WHERE mode = ? AND {key} IN ({slots})",  # noqa: S608
        (mode, *values),
    ).fetchall()


def _ids(events: Iterable[db.Row], key: str) -> set[str]:
    return {row[key] for row in events if row[key]}


def _event(
    row: db.Row,
    request_kinds: dict[str, str],
    operation_kinds: dict[str, str],
) -> dict[str, Any]:
    kind = row["kind"]
    if kind == "operation":
        kind = request_kinds.get(row["request_id"]) or operation_kinds.get(
            row["operation_id"],
            kind,
        )
    status = row["status"]
    if status == "confirmed":
        status = {
            "market": "filled" if row["position_id"] else "confirmed",
            "place": "placed",
            "cancel": "cancelled",
            "stop_loss": "changed",
            "modify": "changed",
            "close": "closed",
        }.get(kind, status)
    return {
        "id": row["id"],
        "kind": kind,
        "status": status,
        "timestamp": row["timestamp"],
        "orderId": row["order_id"],
        "positionId": row["position_id"],
        "reason": row["reason"],
        "price": row["price"],
        "previousStopLoss": row["previous_stop_loss"],
        "stopLoss": row["stop_loss"],
    }


def query(
    store: TradingStore,
    *,
    mode: str | None,
    session_id: str | None,
    engine_type: str | None,
    model_name: str | None,
    date_from: str | None,
    date_to: str | None,
    limit: int,
) -> list[dict[str, Any]]:
    start = store._parse_date_bound(date_from, end_of_day=False)
    end = store._parse_date_bound(date_to, end_of_day=True)
    filters = ["r.entry_type IS NOT NULL"]
    params: list[Any] = []
    for clause, value in (
        ("r.mode = ?", mode),
        ("c.session_id = ?", session_id),
        ("c.engine_type = ?", engine_type),
        ("c.model_name = ?", model_name),
        ("r.timestamp >= ?", start.isoformat() if start else None),
        ("r.timestamp <= ?", end.isoformat() if end else None),
    ):
        if value:
            filters.append(clause)
            params.append(value)
    with store.connect() as conn:
        roots = conn.execute(
            "SELECT r.*, c.cycle_number FROM trade_lifecycle r "  # noqa: S608
            "LEFT JOIN autopilot_logs c ON c.mode = r.mode AND c.id = r.cycle_log_id "
            f"WHERE {' AND '.join(filters)} ORDER BY r.timestamp DESC, r.id DESC LIMIT ?",
            (*params, limit),
        ).fetchall()
        traces = []
        for root in roots:
            trace_mode = root["mode"]
            matched = {root["id"]: root}
            references = ("request_id", "operation_id", "order_id", "position_id")
            searched: dict[str, set[str]] = {key: set() for key in references}
            while True:
                found = len(matched)
                for key in references:
                    values = _ids(matched.values(), key) - searched[key]
                    for row in _related(conn, trace_mode, key, values):
                        if row["entry_type"] is None:
                            matched[row["id"]] = row
                    searched[key].update(values)
                if found == len(matched):
                    break
            request_kinds = {
                row["request_id"]: row["kind"]
                for row in matched.values()
                if row["request_id"] and row["kind"] != "operation"
            }
            operation_kinds = {
                row["operation_id"]: row["kind"]
                for row in matched.values()
                if row["operation_id"] and row["kind"] != "operation"
            }
            events = [
                _event(row, request_kinds, operation_kinds)
                for row in sorted(matched.values(), key=lambda row: (row["timestamp"], row["id"]))
            ]
            entry_operations = {
                row["operation_id"]
                for row in matched.values()
                if row["request_id"] == root["request_id"] and row["operation_id"]
            }
            entry_events = [
                row
                for row in matched.values()
                if row["request_id"] == root["request_id"]
                or row["operation_id"] in entry_operations
            ]
            traces.append(
                {
                    "id": root["id"],
                    "mode": trace_mode,
                    "entryType": root["entry_type"],
                    "cycleNumber": root["cycle_number"],
                    "orderIds": sorted(_ids(entry_events, "order_id")),
                    "positionIds": sorted(_ids(matched.values(), "position_id")),
                    "instrument": root["instrument"],
                    "side": root["side"],
                    "events": events,
                }
            )
    return traces
