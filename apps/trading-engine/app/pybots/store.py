"""Persistence for the Python bots (same schema as the ledger).

Tables:
  python_bot_configs            current config JSON + revision per bot
  python_bot_config_revisions   every revision (snapshot, diff, who, why) for the change history
  python_bot_runtime_state      enabled / mode / paused / cooldown / day halt (survives restarts)
  python_bot_positions          every bot position with ownership and
                                entry metadata; closed rows are the trade history
  python_bot_orders             idempotency ledger keyed by clientOrderId (UNKNOWN tracking)
  python_bot_audit_logs         decision log for Hermes and the UI
  python_bot_skip_counts        hourly skip-reason counters (audit rows are throttled)
  python_bot_coordination       cross-bot policy
View: python_bot_trades (closed rows).
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from app.domain import utc_now

if TYPE_CHECKING:
    from app.ledger.store import TradingStore

KEEP_TESTS = 20

SCHEMA = """
CREATE TABLE IF NOT EXISTS python_bot_configs (
    bot_id TEXT PRIMARY KEY,
    config_json TEXT NOT NULL,
    revision BIGINT NOT NULL,
    updated_by TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS python_bot_config_revisions (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    bot_id TEXT NOT NULL,
    revision BIGINT NOT NULL,
    config_json TEXT NOT NULL,
    diff_json TEXT NOT NULL,
    updated_by TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (bot_id, revision)
);
CREATE TABLE IF NOT EXISTS python_bot_runtime_state (
    bot_id TEXT PRIMARY KEY,
    enabled BIGINT NOT NULL DEFAULT 0,
    execution_mode TEXT NOT NULL DEFAULT 'off',
    paused BIGINT NOT NULL DEFAULT 0,
    cooldown_until TEXT,
    daily_halted_day TEXT,
    consecutive_losses BIGINT NOT NULL DEFAULT 0,
    last_cycle_at TEXT,
    last_signal_summary TEXT,
    last_error TEXT,
    updated_at TEXT NOT NULL,
    daily_reset_at TEXT
);
CREATE TABLE IF NOT EXISTS python_bot_positions (
    id TEXT PRIMARY KEY,
    bot_id TEXT NOT NULL,
    mode TEXT NOT NULL,
    account_key TEXT NOT NULL,
    position_id TEXT NOT NULL,
    instrument TEXT NOT NULL,
    side TEXT NOT NULL,
    volume DOUBLE PRECISION NOT NULL,
    initial_volume DOUBLE PRECISION NOT NULL,
    open_price DOUBLE PRECISION NOT NULL,
    stop_loss DOUBLE PRECISION,
    take_profit DOUBLE PRECISION,
    initial_sl DOUBLE PRECISION NOT NULL,
    initial_tp DOUBLE PRECISION,
    sl_state TEXT NOT NULL DEFAULT 'initial',
    client_order_id TEXT NOT NULL,
    broker_cid TEXT,
    entry_reason TEXT,
    regime_json TEXT,
    config_revision BIGINT,
    strategy_version TEXT,
    pyramid_group_id TEXT,
    pyramid_layer BIGINT NOT NULL DEFAULT 1,
    parent_position_id TEXT,
    spread_at_entry DOUBLE PRECISION,
    contract_size DOUBLE PRECISION NOT NULL DEFAULT 1,
    bar_ts BIGINT,
    status TEXT NOT NULL DEFAULT 'open',
    partial_done BIGINT NOT NULL DEFAULT 0,
    best_price DOUBLE PRECISION,
    worst_price DOUBLE PRECISION,
    realized_partial_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
    fees_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
    opened_at TEXT NOT NULL,
    closed_at TEXT,
    close_price DOUBLE PRECISION,
    close_reason TEXT,
    net_pnl_usd DOUBLE PRECISION,
    broker_sl DOUBLE PRECISION,
    broker_tp DOUBLE PRECISION,
    entry_fill_price DOUBLE PRECISION,
    exit_planned_kind TEXT,
    exit_planned_price DOUBLE PRECISION,
    exit_slippage_price DOUBLE PRECISION,
    exit_slippage_usd DOUBLE PRECISION,
    attribution_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_pybot_pos_open ON python_bot_positions(status, bot_id, instrument);
CREATE INDEX IF NOT EXISTS idx_pybot_pos_pid ON python_bot_positions(account_key, position_id);
CREATE INDEX IF NOT EXISTS idx_pybot_pos_closed ON python_bot_positions(closed_at);
CREATE INDEX IF NOT EXISTS idx_pybot_pos_bot_closed
    ON python_bot_positions(bot_id, status, mode, closed_at);
CREATE INDEX IF NOT EXISTS idx_pybot_pos_acct_bot_closed
    ON python_bot_positions(account_key, bot_id, status, mode, closed_at);
CREATE TABLE IF NOT EXISTS python_bot_sltp_history (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    position_row_id TEXT NOT NULL,
    bot_id TEXT NOT NULL,
    position_id TEXT NOT NULL,
    at TEXT NOT NULL,
    field TEXT NOT NULL,
    from_value DOUBLE PRECISION,
    to_value DOUBLE PRECISION,
    actor TEXT NOT NULL,
    note TEXT
);
CREATE INDEX IF NOT EXISTS idx_pybot_sltp_row ON python_bot_sltp_history(position_row_id, id);
CREATE TABLE IF NOT EXISTS python_bot_orders (
    client_order_id TEXT PRIMARY KEY,
    bot_id TEXT NOT NULL,
    instrument TEXT NOT NULL,
    side TEXT NOT NULL,
    mode TEXT NOT NULL,
    broker_cid TEXT NOT NULL,
    status TEXT NOT NULL,
    position_id TEXT,
    message TEXT,
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    intent_json TEXT,
    operation_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_pybot_orders_status ON python_bot_orders(bot_id, instrument, status);
CREATE TABLE IF NOT EXISTS python_bot_audit_logs (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    bot_id TEXT NOT NULL,
    instrument TEXT,
    event_type TEXT NOT NULL,
    mode TEXT,
    skip_reason TEXT,
    message TEXT NOT NULL,
    payload_json TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pybot_audit ON python_bot_audit_logs(bot_id, created_at);
CREATE TABLE IF NOT EXISTS python_bot_skip_counts (
    bot_id TEXT NOT NULL,
    instrument TEXT NOT NULL,
    skip_reason TEXT NOT NULL,
    mode TEXT NOT NULL,
    hour_ts BIGINT NOT NULL,
    count BIGINT NOT NULL,
    PRIMARY KEY (bot_id, instrument, skip_reason, mode, hour_ts)
);
CREATE TABLE IF NOT EXISTS python_bot_coordination (
    id BIGINT PRIMARY KEY CHECK (id = 1),
    config_json TEXT NOT NULL,
    updated_by TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS python_bot_coordination_revisions (
    revision BIGINT PRIMARY KEY,
    config_json TEXT NOT NULL,
    diff_json TEXT NOT NULL,
    updated_by TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS python_bot_blocked_signals (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    bot_id TEXT NOT NULL,
    instrument TEXT NOT NULL,
    skip_reason TEXT NOT NULL,
    side TEXT NOT NULL,
    entry DOUBLE PRECISION NOT NULL,
    sl DOUBLE PRECISION NOT NULL,
    bar_ts BIGINT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pybot_blocked
    ON python_bot_blocked_signals(bot_id, instrument, created_at);
CREATE TABLE IF NOT EXISTS python_bot_settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE OR REPLACE VIEW python_bot_trades AS
    SELECT * FROM python_bot_positions WHERE status = 'closed';
CREATE TABLE IF NOT EXISTS python_bot_tests (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    account_key TEXT NOT NULL,
    bot_id TEXT NOT NULL,
    instrument TEXT NOT NULL,
    days BIGINT NOT NULL,
    created_at TEXT NOT NULL,
    result_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_python_bot_tests ON python_bot_tests(account_key, bot_id, id);
CREATE TABLE IF NOT EXISTS signal_reports (
    account_key TEXT NOT NULL,
    instrument TEXT NOT NULL,
    created_at TEXT NOT NULL,
    result_json TEXT NOT NULL,
    PRIMARY KEY (account_key, instrument)
);
"""

POSITION_COLUMNS = (
    "id",
    "bot_id",
    "mode",
    "account_key",
    "position_id",
    "instrument",
    "side",
    "volume",
    "initial_volume",
    "open_price",
    "stop_loss",
    "take_profit",
    "initial_sl",
    "initial_tp",
    "sl_state",
    "client_order_id",
    "broker_cid",
    "entry_reason",
    "regime_json",
    "config_revision",
    "strategy_version",
    "pyramid_group_id",
    "pyramid_layer",
    "parent_position_id",
    "spread_at_entry",
    "contract_size",
    "bar_ts",
    "status",
    "partial_done",
    "best_price",
    "worst_price",
    "realized_partial_usd",
    "fees_usd",
    "opened_at",
    "closed_at",
    "close_price",
    "close_reason",
    "net_pnl_usd",
    "broker_sl",
    "broker_tp",
    "entry_fill_price",
    "exit_planned_kind",
    "exit_planned_price",
    "exit_slippage_price",
    "exit_slippage_usd",
    "attribution_json",
)


def _now() -> str:
    return utc_now().isoformat()


def _utc(raw: str | None) -> str | None:
    """ISO timestamp with an explicit +00:00 offset (legacy naive rows are UTC)."""
    if not raw:
        return raw
    txt = str(raw).replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(txt)
    except ValueError:
        return raw
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat()


class PyBotStore:
    def __init__(self, store: TradingStore) -> None:
        self._store = store
        with store.connect() as conn:
            conn.executescript(SCHEMA)

    # -- tests on past candles ------------------------------------------------------------------

    def add_test(self, account_key: str, result: dict[str, Any]) -> None:
        """Keep a bot's test. Only the newest ``KEEP_TESTS`` of each bot stay."""
        bot = result["botId"]
        with self._store.transaction() as conn:
            conn.execute(
                "INSERT INTO python_bot_tests (account_key, bot_id, instrument, days, created_at, "
                "result_json) VALUES (?, ?, ?, ?, ?, ?)",
                (account_key, bot, result["instrument"], result["days"], _now(),
                 json.dumps(result, ensure_ascii=False)),
            )  # fmt: skip
            conn.execute(
                "DELETE FROM python_bot_tests WHERE account_key = ? AND bot_id = ? AND id NOT IN ("
                "SELECT id FROM python_bot_tests WHERE account_key = ? AND bot_id = ? "
                "ORDER BY id DESC LIMIT ?)",
                (account_key, bot, account_key, bot, KEEP_TESTS),
            )

    def tests(self, account_key: str, bot: str) -> list[dict[str, Any]]:
        """Newest first."""
        with self._store.connect() as conn:
            rows = conn.execute(
                "SELECT id, created_at, result_json FROM python_bot_tests "
                "WHERE account_key = ? AND bot_id = ? ORDER BY id DESC",
                (account_key, bot),
            ).fetchall()
        return [
            {**json.loads(r["result_json"]), "id": int(r["id"]), "testedAt": r["created_at"]}
            for r in rows
        ]

    def forget_tests(self, bot: str) -> None:
        with self._store.transaction() as conn:
            conn.execute("DELETE FROM python_bot_tests WHERE bot_id = ?", (bot,))

    def save_report(self, account_key: str, instrument: str, result: dict[str, Any]) -> None:
        with self._store.transaction() as conn:
            conn.execute(
                "INSERT INTO signal_reports (account_key, instrument, created_at, result_json) "
                "VALUES (?, ?, ?, ?) ON CONFLICT (account_key, instrument) DO UPDATE SET "
                "created_at = excluded.created_at, result_json = excluded.result_json",
                (account_key, instrument, _now(), json.dumps(result, ensure_ascii=False)),
            )

    def reports(self, account_key: str) -> list[dict[str, Any]]:
        with self._store.connect() as conn:
            rows = conn.execute(
                "SELECT created_at, result_json FROM signal_reports WHERE account_key = ? "
                "ORDER BY created_at DESC",
                (account_key,),
            ).fetchall()
        return [{**json.loads(r["result_json"]), "testedAt": r["created_at"]} for r in rows]

    # -- config ---------------------------------------------------------------------------------

    def get_config(self, bot_id: str) -> tuple[dict[str, Any], int] | None:
        with self._store.connect() as conn:
            row = conn.execute(
                "SELECT config_json, revision FROM python_bot_configs WHERE bot_id = ?", (bot_id,)
            ).fetchone()
        if row is None:
            return None
        return json.loads(row["config_json"]), int(row["revision"])

    def save_config(
        self,
        bot_id: str,
        config: dict[str, Any],
        *,
        diff: list[dict[str, Any]],
        updated_by: str,
        reason: str,
        expected_revision: int | None,
    ) -> int:
        """Store a new revision atomically; raises RuntimeError on a revision race."""
        now = _now()
        with self._store.transaction() as conn:
            row = conn.execute(
                "SELECT revision FROM python_bot_configs WHERE bot_id = ?", (bot_id,)
            ).fetchone()
            current = int(row["revision"]) if row is not None else 0
            if expected_revision is not None and current != expected_revision:
                raise RuntimeError(f"config revision changed ({current} != {expected_revision})")
            rev = current + 1
            blob = json.dumps(config, sort_keys=True)
            conn.execute(
                """
                INSERT INTO python_bot_configs
                    (bot_id, config_json, revision, updated_by, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(bot_id) DO UPDATE SET config_json = excluded.config_json,
                    revision = excluded.revision, updated_by = excluded.updated_by,
                    updated_at = excluded.updated_at
                """,
                (bot_id, blob, rev, updated_by, now),
            )
            conn.execute(
                "INSERT INTO python_bot_config_revisions (bot_id, revision, config_json, "
                "diff_json, "
                "updated_by, reason, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (bot_id, rev, blob, json.dumps(diff, default=str), updated_by, reason, now),
            )
        return rev

    def config_history(self, bot_id: str, limit: int = 50) -> list[dict[str, Any]]:
        with self._store.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM python_bot_config_revisions WHERE bot_id = ? "
                "ORDER BY revision DESC LIMIT ?",
                (bot_id, max(1, min(limit, 500))),
            ).fetchall()
        return [
            {
                "revision": int(r["revision"]),
                "updatedBy": r["updated_by"],
                "reason": r["reason"],
                "diff": json.loads(r["diff_json"]),
                "createdAt": r["created_at"],
                "config": json.loads(r["config_json"]),
            }
            for r in rows
        ]

    # -- runtime state --------------------------------------------------------------------------

    def get_state(self, bot_id: str) -> dict[str, Any]:
        with self._store.connect() as conn:
            row = conn.execute(
                "SELECT * FROM python_bot_runtime_state WHERE bot_id = ?", (bot_id,)
            ).fetchone()
        if row is None:
            return {
                "enabled": False,
                "execution_mode": "off",
                "paused": False,
                "cooldown_until": None,
                "daily_halted_day": None,
                "consecutive_losses": 0,
                "last_cycle_at": None,
                "last_signal_summary": None,
                "last_error": None,
                "daily_reset_at": None,
            }
        d = dict(row)
        d["enabled"] = bool(d["enabled"])
        d["paused"] = bool(d["paused"])
        return d

    def update_state(self, bot_id: str, **fields: Any) -> None:
        allowed = {
            "enabled",
            "execution_mode",
            "paused",
            "cooldown_until",
            "daily_halted_day",
            "consecutive_losses",
            "last_cycle_at",
            "last_signal_summary",
            "last_error",
            "daily_reset_at",
        }
        bad = set(fields) - allowed
        if bad:
            raise KeyError(f"unknown state fields {bad}")
        with self._store.transaction() as conn:
            cur = {**self.get_state(bot_id), **fields}
            conn.execute(
                """
                INSERT INTO python_bot_runtime_state (bot_id, enabled, execution_mode, paused,
                    cooldown_until, daily_halted_day, consecutive_losses, last_cycle_at,
                    last_signal_summary, last_error, updated_at, daily_reset_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(bot_id) DO UPDATE SET enabled = excluded.enabled,
                    execution_mode = excluded.execution_mode, paused = excluded.paused,
                    cooldown_until = excluded.cooldown_until,
                    daily_halted_day = excluded.daily_halted_day,
                    consecutive_losses = excluded.consecutive_losses,
                    last_cycle_at = excluded.last_cycle_at,
                    last_signal_summary = excluded.last_signal_summary,
                    last_error = excluded.last_error, updated_at = excluded.updated_at,
                    daily_reset_at = excluded.daily_reset_at
                """,
                (
                    bot_id,
                    1 if cur["enabled"] else 0,
                    cur["execution_mode"],
                    1 if cur["paused"] else 0,
                    cur["cooldown_until"],
                    cur["daily_halted_day"],
                    int(cur["consecutive_losses"] or 0),
                    cur["last_cycle_at"],
                    cur["last_signal_summary"],
                    cur["last_error"],
                    _now(),
                    cur.get("daily_reset_at"),
                ),
            )

    # -- positions ------------------------------------------------------------------------------

    def insert_position(self, row: dict[str, Any]) -> str:
        data = {c: row.get(c) for c in POSITION_COLUMNS}
        data["id"] = data["id"] or uuid.uuid4().hex
        data["opened_at"] = data["opened_at"] or _now()
        data["status"] = data["status"] or "open"
        data["sl_state"] = data["sl_state"] or "initial"
        data["pyramid_layer"] = data["pyramid_layer"] or 1
        data["partial_done"] = int(data["partial_done"] or 0)
        data["realized_partial_usd"] = data["realized_partial_usd"] or 0.0
        data["fees_usd"] = data["fees_usd"] or 0.0
        data["contract_size"] = data["contract_size"] or 1.0
        cols = ", ".join(POSITION_COLUMNS)
        marks = ", ".join("?" for _ in POSITION_COLUMNS)
        with self._store.transaction() as conn:
            conn.execute(
                f"INSERT INTO python_bot_positions ({cols}) VALUES ({marks})",  # noqa: S608
                tuple(data[c] for c in POSITION_COLUMNS),
            )
        return str(data["id"])

    def update_position(self, row_id: str, **fields: Any) -> None:
        bad = set(fields) - set(POSITION_COLUMNS)
        if bad:
            raise KeyError(f"unknown position fields {bad}")
        if not fields:
            return
        sets = ", ".join(f"{k} = ?" for k in fields)
        with self._store.transaction() as conn:
            conn.execute(
                f"UPDATE python_bot_positions SET {sets} WHERE id = ?",  # noqa: S608
                (*fields.values(), row_id),
            )

    def close_position_row(self, row_id: str, **fields: Any) -> bool:
        """Mark a row closed. False (nothing written) when it is not open any more."""
        fields = {"status": "closed", **fields}
        bad = set(fields) - set(POSITION_COLUMNS)
        if bad:
            raise KeyError(f"unknown position fields {bad}")
        sets = ", ".join(f"{k} = ?" for k in fields)
        with self._store.transaction() as conn:
            cur = conn.execute(
                f"UPDATE python_bot_positions SET {sets} "  # noqa: S608
                "WHERE id = ? AND status = 'open'",
                (*fields.values(), row_id),
            )
            return cur.rowcount == 1

    def open_positions(
        self,
        *,
        bot_id: str | None = None,
        instrument: str | None = None,
        mode: str | None = None,
        account_key: str | None = None,
    ) -> list[dict[str, Any]]:
        q = "SELECT * FROM python_bot_positions WHERE status = 'open'"
        args: list[Any] = []
        for col, val in (
            ("bot_id", bot_id),
            ("instrument", instrument),
            ("mode", mode),
            ("account_key", account_key),
        ):
            if val is not None:
                q += f" AND {col} = ?"
                args.append(val)
        with self._store.connect() as conn:
            rows = conn.execute(q + " ORDER BY opened_at", args).fetchall()
        return [dict(r) for r in rows]

    def owner_of(self, account_key: str, position_id: str) -> str | None:
        with self._store.connect() as conn:
            row = conn.execute(
                "SELECT bot_id FROM python_bot_positions WHERE account_key = ? AND position_id = ? "
                "ORDER BY opened_at DESC LIMIT 1",
                (account_key, str(position_id)),
            ).fetchone()
        return str(row["bot_id"]) if row is not None else None

    def owners_map(self, account_key: str) -> dict[str, str]:
        with self._store.connect() as conn:
            rows = conn.execute(
                "SELECT position_id, bot_id FROM python_bot_positions WHERE account_key = ? "
                "ORDER BY opened_at",
                (account_key,),
            ).fetchall()
        return {str(r["position_id"]): str(r["bot_id"]) for r in rows}

    def position_by_pid(self, account_key: str, position_id: str) -> dict[str, Any] | None:
        with self._store.connect() as conn:
            row = conn.execute(
                "SELECT * FROM python_bot_positions WHERE account_key = ? AND position_id = ? "
                "ORDER BY opened_at DESC LIMIT 1",
                (account_key, str(position_id)),
            ).fetchone()
        return dict(row) if row is not None else None

    def position(self, row_id: str) -> dict[str, Any] | None:
        with self._store.connect() as conn:
            row = conn.execute(
                "SELECT * FROM python_bot_positions WHERE id = ?", (row_id,)
            ).fetchone()
        return dict(row) if row is not None else None

    def closed_positions(
        self,
        *,
        bot_id: str | None = None,
        mode: str | None = None,
        since: str | None = None,
        instrument: str | None = None,
        account_key: str | None = None,
        limit: int = 5000,
    ) -> list[dict[str, Any]]:
        q = "SELECT * FROM python_bot_positions WHERE status = 'closed'"
        args: list[Any] = []
        for col, val in (
            ("bot_id", bot_id),
            ("mode", mode),
            ("instrument", instrument),
            ("account_key", account_key),
        ):
            if val is not None:
                q += f" AND {col} = ?"
                args.append(val)
        if since is not None:
            q += " AND closed_at >= ?"
            args.append(since)
        q += " ORDER BY closed_at DESC LIMIT ?"
        args.append(limit)
        with self._store.connect() as conn:
            return [dict(r) for r in conn.execute(q, args).fetchall()]

    def closed_pnl_since(
        self,
        *,
        bot_id: str,
        mode: str,
        since: str,
        account_key: str | None = None,
    ) -> tuple[float, int]:
        """(sum net_pnl_usd, count) of the bot's closed trades in ``mode`` with closed_at >=
        ``since``; one aggregate over idx_pybot_pos_acct_bot_closed when scoped by account."""
        q = (
            "SELECT COALESCE(SUM(net_pnl_usd), 0) AS pnl, COUNT(*) AS n "
            "FROM python_bot_positions WHERE bot_id = ? AND status = 'closed' "
            "AND mode = ? AND closed_at >= ?"
        )
        args: list[Any] = [bot_id, mode, since]
        if account_key is not None:
            q += " AND account_key = ?"
            args.append(account_key)
        with self._store.connect() as conn:
            row = conn.execute(q, args).fetchone()
        return float(row["pnl"] or 0.0), int(row["n"] or 0)

    def recent_positions(self, instrument: str, limit: int = 200) -> list[dict[str, Any]]:
        with self._store.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM python_bot_positions WHERE instrument = ? "
                "ORDER BY opened_at DESC LIMIT ?",
                (instrument, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def entries_since(self, bot_id: str, since_iso: str) -> int:
        with self._store.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM python_bot_positions WHERE bot_id = ? AND opened_at >= ?",
                (bot_id, since_iso),
            ).fetchone()
        return int(row[0])

    # -- SL/TP history and attribution ----------------------------------------------------------

    def add_sltp_change(
        self,
        row: dict[str, Any],
        field: str,
        old: float | None,
        new: float | None,
        actor: str,
        note: str = "",
    ) -> None:
        with self._store.transaction() as conn:
            conn.execute(
                "INSERT INTO python_bot_sltp_history (position_row_id, bot_id, position_id, at, "
                "field, from_value, to_value, actor, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    row["id"],
                    row["bot_id"],
                    str(row["position_id"]),
                    _now(),
                    field,
                    old,
                    new,
                    actor,
                    note[:300],
                ),
            )

    def sltp_history(self, position_row_id: str) -> list[dict[str, Any]]:
        with self._store.connect() as conn:
            rows = conn.execute(
                "SELECT at, field, from_value, to_value, actor, note FROM "
                "python_bot_sltp_history WHERE position_row_id = ? ORDER BY id",
                (position_row_id,),
            ).fetchall()
        return [
            {
                "at": r["at"],
                "field": r["field"],
                "from": r["from_value"],
                "to": r["to_value"],
                "actor": r["actor"],
                "note": r["note"],
            }
            for r in rows
        ]

    def positions_since(self, bot_id: str, instrument: str, since: str) -> list[dict[str, Any]]:
        with self._store.connect() as conn:
            rows = conn.execute(
                "SELECT initial_volume, pyramid_layer FROM python_bot_positions WHERE "
                "bot_id = ? AND instrument = ? AND opened_at >= ?",
                (bot_id, instrument, since),
            ).fetchall()
        return [dict(r) for r in rows]

    def last_attributed(self, bot_id: str) -> dict[str, Any] | None:
        """Newest position of the bot that carries attribution evidence."""
        with self._store.connect() as conn:
            row = conn.execute(
                "SELECT * FROM python_bot_positions WHERE bot_id = ? AND "
                "attribution_json IS NOT NULL ORDER BY opened_at DESC LIMIT 1",
                (bot_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    # -- orders (idempotency) -------------------------------------------------------------------

    def record_order(
        self,
        client_order_id: str,
        *,
        bot_id: str,
        instrument: str,
        side: str,
        mode: str,
        broker_cid: str,
        intent: dict[str, Any] | None = None,
    ) -> bool:
        """Insert as SUBMITTED. False when this clientOrderId was already used (duplicate)."""
        with self._store.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO python_bot_orders (client_order_id, bot_id, instrument, "
                "side, mode, broker_cid, status, created_at, intent_json) VALUES "
                "(?, ?, ?, ?, ?, ?, 'SUBMITTED', ?, ?) ON CONFLICT DO NOTHING",
                (
                    client_order_id,
                    bot_id,
                    instrument,
                    side,
                    mode,
                    broker_cid,
                    _now(),
                    json.dumps(intent, default=str) if intent else None,
                ),
            )
            return cur.rowcount > 0

    def resolve_order(
        self,
        client_order_id: str,
        status: str,
        *,
        position_id: str | None = None,
        message: str | None = None,
    ) -> None:
        with self._store.transaction() as conn:
            conn.execute(
                "UPDATE python_bot_orders SET status = ?, position_id = COALESCE(?, position_id), "
                "message = ?, resolved_at = ? WHERE client_order_id = ?",
                (status, position_id, message, _now(), client_order_id),
            )

    def set_order_operation(self, client_order_id: str, operation_id: str) -> None:
        with self._store.transaction() as conn:
            conn.execute(
                "UPDATE python_bot_orders SET operation_id = ? WHERE client_order_id = ?",
                (operation_id, client_order_id),
            )

    def unknown_orders(self, bot_id: str | None = None) -> list[dict[str, Any]]:
        q = "SELECT * FROM python_bot_orders WHERE status IN ('UNKNOWN', 'SUBMITTED')"
        args: list[Any] = []
        if bot_id is not None:
            q += " AND bot_id = ?"
            args.append(bot_id)
        with self._store.connect() as conn:
            return [dict(r) for r in conn.execute(q + " ORDER BY created_at", args).fetchall()]

    # -- audit ----------------------------------------------------------------------------------

    def audit(
        self,
        bot_id: str,
        event_type: str,
        message: str,
        *,
        instrument: str | None = None,
        mode: str | None = None,
        skip_reason: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> int:
        with self._store.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO python_bot_audit_logs (bot_id, instrument, event_type, mode, "
                "skip_reason, message, payload_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "RETURNING id",
                (
                    bot_id,
                    instrument,
                    event_type,
                    mode,
                    skip_reason,
                    message[:500],
                    json.dumps(payload, default=str) if payload else None,
                    _now(),
                ),
            )
            return int(cur.fetchone()["id"])

    def audit_rows(
        self,
        *,
        bot_id: str | None = None,
        instrument: str | None = None,
        event_type: str | None = None,
        since: str | None = None,
        until: str | None = None,
        skip_reason: str | None = None,
        before_id: int | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        q = "SELECT * FROM python_bot_audit_logs WHERE 1 = 1"
        args: list[Any] = []
        for col, val in (
            ("bot_id", bot_id),
            ("instrument", instrument),
            ("event_type", event_type),
            ("skip_reason", skip_reason),
        ):
            if val:
                q += f" AND {col} = ?"
                args.append(val)
        if since:
            q += " AND created_at >= ?"
            args.append(since)
        if until:
            q += " AND created_at < ?"
            args.append(until)
        if before_id:
            q += " AND id < ?"
            args.append(before_id)
        q += " ORDER BY id DESC LIMIT ?"
        args.append(max(1, min(limit, 1000)))
        with self._store.connect() as conn:
            rows = conn.execute(q, args).fetchall()
        return [
            {
                "id": int(r["id"]),
                "botId": r["bot_id"],
                "instrument": r["instrument"],
                "eventType": r["event_type"],
                "mode": r["mode"],
                "skipReason": r["skip_reason"],
                "message": r["message"],
                "payload": json.loads(r["payload_json"]) if r["payload_json"] else None,
                "createdAt": _utc(r["created_at"]),
            }
            for r in rows
        ]

    def audit_summary(
        self, *, since: str, until: str | None = None, bot_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Counts per (bot, eventType, skipReason) straight from the audit log."""
        q = (
            "SELECT bot_id, event_type, COALESCE(skip_reason, '') AS sr, COUNT(*) AS n "
            "FROM python_bot_audit_logs WHERE created_at >= ?"
        )
        args: list[Any] = [since]
        if until:
            q += " AND created_at < ?"
            args.append(until)
        if bot_id:
            q += " AND bot_id = ?"
            args.append(bot_id)
        q += " GROUP BY bot_id, event_type, sr ORDER BY bot_id, event_type, sr"
        with self._store.connect() as conn:
            return [dict(r) for r in conn.execute(q, args).fetchall()]

    def count_skip(self, bot_id: str, instrument: str, reason: str, mode: str) -> None:
        hour = int(datetime.now(UTC).timestamp()) // 3600 * 3600
        with self._store.transaction() as conn:
            conn.execute(
                "INSERT INTO python_bot_skip_counts AS c (bot_id, instrument, skip_reason, mode, "
                "hour_ts, "
                "count) VALUES (?, ?, ?, ?, ?, 1) ON CONFLICT(bot_id, instrument, "
                "skip_reason, mode, "
                "hour_ts) DO UPDATE SET count = c.count + 1",
                (bot_id, instrument, reason, mode, hour),
            )

    def skip_breakdown(
        self, *, bot_id: str | None, mode: str | None, since_ts: int, instrument: str | None = None
    ) -> dict[tuple[str, str], dict[str, int]]:
        q = (
            "SELECT bot_id, instrument, skip_reason, SUM(count) AS n "
            "FROM python_bot_skip_counts WHERE hour_ts >= ?"
        )
        args: list[Any] = [since_ts // 3600 * 3600]
        for col, val in (("bot_id", bot_id), ("mode", mode), ("instrument", instrument)):
            if val:
                q += f" AND {col} = ?"
                args.append(val)
        q += " GROUP BY bot_id, instrument, skip_reason"
        out: dict[tuple[str, str], dict[str, int]] = {}
        with self._store.connect() as conn:
            for r in conn.execute(q, args).fetchall():
                out.setdefault((r["bot_id"], r["instrument"]), {})[r["skip_reason"]] = int(r["n"])
        return out

    # -- coordination ---------------------------------------------------------------------------

    def get_coordination(self) -> dict[str, Any] | None:
        with self._store.connect() as conn:
            row = conn.execute(
                "SELECT config_json FROM python_bot_coordination WHERE id = 1"
            ).fetchone()
        return json.loads(row["config_json"]) if row is not None else None

    def coordination_revision(self) -> int:
        with self._store.connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(revision), 0) AS r FROM python_bot_coordination_revisions"
            ).fetchone()
        return int(row["r"])

    def save_coordination(
        self,
        cfg: dict[str, Any],
        updated_by: str,
        *,
        reason: str = "",
        diff: list[dict[str, Any]] | None = None,
    ) -> int:
        """Store the live row and append a revision; returns the new revision number."""
        now = _now()
        blob = json.dumps(cfg, sort_keys=True)
        with self._store.transaction() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(revision), 0) AS r FROM python_bot_coordination_revisions"
            ).fetchone()
            rev = int(row["r"]) + 1
            conn.execute(
                "INSERT INTO python_bot_coordination (id, config_json, updated_by, updated_at) "
                "VALUES (1, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET config_json = "
                "excluded.config_json, "
                "updated_by = excluded.updated_by, updated_at = excluded.updated_at",
                (blob, updated_by, now),
            )
            conn.execute(
                "INSERT INTO python_bot_coordination_revisions (revision, config_json, "
                "diff_json, updated_by, reason, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (rev, blob, json.dumps(diff or [], default=str), updated_by, reason, now),
            )
        return rev

    def coordination_history(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._store.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM python_bot_coordination_revisions ORDER BY revision DESC LIMIT ?",
                (max(1, min(limit, 500)),),
            ).fetchall()
        return [
            {
                "revision": int(r["revision"]),
                "updatedBy": r["updated_by"],
                "reason": r["reason"],
                "diff": json.loads(r["diff_json"]),
                "createdAt": r["created_at"],
                "config": json.loads(r["config_json"]),
            }
            for r in rows
        ]

    # -- signals the filters refused, for the minimum lot warning --------------------------------

    def add_blocked(
        self,
        bot_id: str,
        instrument: str,
        reason: str,
        side: str,
        entry: float,
        sl: float,
        bar_ts: int | None,
    ) -> None:
        """One row per signal and reason: a bot looks at the same bar several times."""
        with self._store.transaction() as conn:
            if conn.execute(
                "SELECT 1 FROM python_bot_blocked_signals WHERE bot_id = ? AND instrument = ? "
                "AND skip_reason = ? AND bar_ts IS NOT DISTINCT FROM ? LIMIT 1",
                (bot_id, instrument, reason, bar_ts),
            ).fetchone():
                return
            conn.execute(
                "INSERT INTO python_bot_blocked_signals (bot_id, instrument, skip_reason, side, "
                "entry, sl, bar_ts, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (bot_id, instrument, reason, side, entry, sl, bar_ts, _now()),
            )

    def blocked_signals(self, bot_id: str, instrument: str, since: str) -> list[dict[str, Any]]:
        """Newest first."""
        with self._store.connect() as conn:
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM python_bot_blocked_signals WHERE bot_id = ? AND instrument = ? "
                    "AND created_at >= ? ORDER BY id DESC LIMIT 5000",
                    (bot_id, instrument, since),
                ).fetchall()
            ]

    # -- settings --------------------------------------------------------------------------------

    def get_setting(self, key: str, default: Any = None) -> Any:
        with self._store.connect() as conn:
            row = conn.execute(
                "SELECT value_json FROM python_bot_settings WHERE key = ?", (key,)
            ).fetchone()
        return json.loads(row["value_json"]) if row is not None else default

    def set_setting(self, key: str, value: Any) -> None:
        with self._store.transaction() as conn:
            conn.execute(
                "INSERT INTO python_bot_settings (key, value_json, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, "
                "updated_at = excluded.updated_at",
                (key, json.dumps(value), _now()),
            )


