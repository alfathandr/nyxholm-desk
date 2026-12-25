"""SQLite persistence for the Python bots (lives in trading.db next to the ledger).

Tables:
  python_bot_configs            current config JSON + revision per bot
  python_bot_config_revisions   every revision (snapshot, diff, who, why) for history/rollback
  python_bot_runtime_state      enabled / mode / paused / cooldown / day halt (survives restarts)
  python_bot_positions          every bot position (shadow, demo_sim, live) with ownership and
                                entry metadata; closed rows are the trade history
  python_bot_orders             idempotency ledger keyed by clientOrderId (UNKNOWN tracking)
  python_bot_audit_logs         decision log for Hermes and the UI
  python_bot_skip_counts        hourly skip-reason counters (audit rows are throttled)
  python_bot_coordination       cross-bot policy
Views: python_bot_shadow_trades (mode = shadow), python_bot_trades (closed rows).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from app.domain import utc_now

if TYPE_CHECKING:
    from app.ledger.store import TradingStore

SCHEMA = """
CREATE TABLE IF NOT EXISTS python_bot_configs (
    bot_id TEXT PRIMARY KEY,
    config_json TEXT NOT NULL,
    revision INTEGER NOT NULL,
    updated_by TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS python_bot_config_revisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    config_json TEXT NOT NULL,
    diff_json TEXT NOT NULL,
    updated_by TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (bot_id, revision)
);
CREATE TABLE IF NOT EXISTS python_bot_runtime_state (
    bot_id TEXT PRIMARY KEY,
    enabled INTEGER NOT NULL DEFAULT 0,
    execution_mode TEXT NOT NULL DEFAULT 'shadow',
    paused INTEGER NOT NULL DEFAULT 0,
    cooldown_until TEXT,
    daily_halted_day TEXT,
    consecutive_losses INTEGER NOT NULL DEFAULT 0,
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
    volume REAL NOT NULL,
    initial_volume REAL NOT NULL,
    open_price REAL NOT NULL,
    stop_loss REAL,
    take_profit REAL,
    initial_sl REAL NOT NULL,
    initial_tp REAL,
    sl_state TEXT NOT NULL DEFAULT 'initial',
    client_order_id TEXT NOT NULL,
    broker_cid TEXT,
    entry_reason TEXT,
    regime_json TEXT,
    config_revision INTEGER,
    strategy_version TEXT,
    pyramid_group_id TEXT,
    pyramid_layer INTEGER NOT NULL DEFAULT 1,
    parent_position_id TEXT,
    spread_at_entry REAL,
    contract_size REAL NOT NULL DEFAULT 1,
    bar_ts INTEGER,
    status TEXT NOT NULL DEFAULT 'open',
    partial_done INTEGER NOT NULL DEFAULT 0,
    best_price REAL,
    worst_price REAL,
    realized_partial_usd REAL NOT NULL DEFAULT 0,
    fees_usd REAL NOT NULL DEFAULT 0,
    opened_at TEXT NOT NULL,
    closed_at TEXT,
    close_price REAL,
    close_reason TEXT,
    net_pnl_usd REAL
);
CREATE INDEX IF NOT EXISTS idx_pybot_pos_open ON python_bot_positions(status, bot_id, instrument);
CREATE INDEX IF NOT EXISTS idx_pybot_pos_pid ON python_bot_positions(account_key, position_id);
CREATE INDEX IF NOT EXISTS idx_pybot_pos_closed ON python_bot_positions(closed_at);
CREATE INDEX IF NOT EXISTS idx_pybot_pos_bot_closed
    ON python_bot_positions(bot_id, status, mode, closed_at);
CREATE INDEX IF NOT EXISTS idx_pybot_pos_acct_bot_closed
    ON python_bot_positions(account_key, bot_id, status, mode, closed_at);
CREATE TABLE IF NOT EXISTS python_bot_sltp_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    position_row_id TEXT NOT NULL,
    bot_id TEXT NOT NULL,
    position_id TEXT NOT NULL,
    at TEXT NOT NULL,
    field TEXT NOT NULL,
    from_value REAL,
    to_value REAL,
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
    id INTEGER PRIMARY KEY AUTOINCREMENT,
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
    hour_ts INTEGER NOT NULL,
    count INTEGER NOT NULL,
    PRIMARY KEY (bot_id, instrument, skip_reason, mode, hour_ts)
);
CREATE TABLE IF NOT EXISTS python_bot_coordination (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    config_json TEXT NOT NULL,
    updated_by TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS python_bot_coordination_revisions (
    revision INTEGER PRIMARY KEY,
    config_json TEXT NOT NULL,
    diff_json TEXT NOT NULL,
    updated_by TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS python_bot_virtual_signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    variant TEXT NOT NULL DEFAULT '',
    experiment_id TEXT,
    bot_id TEXT NOT NULL,
    instrument TEXT NOT NULL,
    mode TEXT,
    skip_reason TEXT,
    side TEXT NOT NULL,
    entry REAL NOT NULL,
    sl REAL NOT NULL,
    tp REAL,
    bar_ts INTEGER,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    outcome TEXT,
    exit_price REAL,
    r_multiple REAL,
    best_r REAL NOT NULL DEFAULT 0,
    worst_r REAL NOT NULL DEFAULT 0,
    closed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_pybot_virtual ON python_bot_virtual_signals(status, bot_id, kind);
CREATE TABLE IF NOT EXISTS python_bot_experiments (
    id TEXT PRIMARY KEY,
    bot_id TEXT NOT NULL,
    name TEXT NOT NULL,
    candidate_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'running',
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    ended_at TEXT
);
CREATE TABLE IF NOT EXISTS python_bot_tuning_mandates (
    id TEXT PRIMARY KEY,
    body_json TEXT NOT NULL,
    status TEXT NOT NULL,
    approved_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS python_bot_settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS python_bot_presets (
    name TEXT NOT NULL,
    version INTEGER NOT NULL,
    bot_id TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    config_json TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    deleted INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (name, version)
);
CREATE TABLE IF NOT EXISTS python_bot_blackouts (
    id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    start_at TEXT NOT NULL,
    end_at TEXT NOT NULL,
    bot_ids_json TEXT NOT NULL,
    instruments_json TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE VIEW IF NOT EXISTS python_bot_shadow_trades AS
    SELECT * FROM python_bot_positions WHERE mode = 'shadow';
CREATE VIEW IF NOT EXISTS python_bot_trades AS
    SELECT * FROM python_bot_positions WHERE status = 'closed';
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
            cols = {r[1] for r in conn.execute("PRAGMA table_info(python_bot_runtime_state)")}
            if "daily_reset_at" not in cols:  # DB produksi lama
                conn.execute("ALTER TABLE python_bot_runtime_state ADD COLUMN daily_reset_at TEXT")
            pcols = {r[1] for r in conn.execute("PRAGMA table_info(python_bot_positions)")}
            if "initial_tp" not in pcols:  # DB produksi lama
                conn.execute("ALTER TABLE python_bot_positions ADD COLUMN initial_tp REAL")
            for col, kind in (  # exit slippage, broker SL/TP seen, attribution (B2, B7)
                ("broker_sl", "REAL"),
                ("broker_tp", "REAL"),
                ("entry_fill_price", "REAL"),
                ("exit_planned_kind", "TEXT"),
                ("exit_planned_price", "REAL"),
                ("exit_slippage_price", "REAL"),
                ("exit_slippage_usd", "REAL"),
                ("attribution_json", "TEXT"),
            ):
                if col not in pcols:
                    conn.execute(f"ALTER TABLE python_bot_positions ADD COLUMN {col} {kind}")

            ocols = {r[1] for r in conn.execute("PRAGMA table_info(python_bot_orders)")}
            for col in ("intent_json", "operation_id"):  # DB produksi lama
                if col not in ocols:
                    conn.execute(f"ALTER TABLE python_bot_orders ADD COLUMN {col} TEXT")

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

    def config_revision(self, bot_id: str, revision: int) -> dict[str, Any] | None:
        with self._store.connect() as conn:
            row = conn.execute(
                "SELECT config_json FROM python_bot_config_revisions WHERE bot_id = ? AND "
                "revision = ?",
                (bot_id, revision),
            ).fetchone()
        return json.loads(row["config_json"]) if row is not None else None

    # -- runtime state --------------------------------------------------------------------------

    def get_state(self, bot_id: str) -> dict[str, Any]:
        with self._store.connect() as conn:
            row = conn.execute(
                "SELECT * FROM python_bot_runtime_state WHERE bot_id = ?", (bot_id,)
            ).fetchone()
        if row is None:
            return {
                "enabled": False,
                "execution_mode": "shadow",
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
        cur = self.get_state(bot_id)
        cur.update(fields)
        with self._store.transaction() as conn:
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
                "SELECT position_id, bot_id FROM python_bot_positions WHERE account_key = ?",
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
        """Newest non-shadow position of the bot that carries attribution evidence."""
        with self._store.connect() as conn:
            row = conn.execute(
                "SELECT * FROM python_bot_positions WHERE bot_id = ? AND mode != 'shadow' AND "
                "attribution_json IS NOT NULL ORDER BY opened_at DESC LIMIT 1",
                (bot_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    # -- orders (idempotency) -------------------------------------------------------------------

    def order_exists(self, client_order_id: str) -> dict[str, Any] | None:
        with self._store.connect() as conn:
            row = conn.execute(
                "SELECT * FROM python_bot_orders WHERE client_order_id = ?", (client_order_id,)
            ).fetchone()
        return dict(row) if row is not None else None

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
                "INSERT OR IGNORE INTO python_bot_orders (client_order_id, bot_id, instrument, "
                "side, mode, broker_cid, status, created_at, intent_json) VALUES "
                "(?, ?, ?, ?, ?, ?, 'SUBMITTED', ?, ?)",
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
            return [dict(r) for r in conn.execute(q, args).fetchall()]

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
                "skip_reason, message, payload_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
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
            return int(cur.lastrowid or 0)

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
        q += " GROUP BY bot_id, event_type, sr"
        with self._store.connect() as conn:
            return [dict(r) for r in conn.execute(q, args).fetchall()]

    def count_skip(self, bot_id: str, instrument: str, reason: str, mode: str) -> None:
        hour = int(datetime.now(UTC).timestamp()) // 3600 * 3600
        with self._store.transaction() as conn:
            conn.execute(
                "INSERT INTO python_bot_skip_counts (bot_id, instrument, skip_reason, mode, "
                "hour_ts, "
                "count) VALUES (?, ?, ?, ?, ?, 1) ON CONFLICT(bot_id, instrument, "
                "skip_reason, mode, "
                "hour_ts) DO UPDATE SET count = count + 1",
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

    def coordination_snapshot(self, revision: int) -> dict[str, Any] | None:
        with self._store.connect() as conn:
            row = conn.execute(
                "SELECT config_json FROM python_bot_coordination_revisions WHERE revision = ?",
                (revision,),
            ).fetchone()
        return json.loads(row["config_json"]) if row is not None else None

    # -- virtual signals (whatIfBlocked, experiments) -----------------------------------------

    def add_virtual(self, row: dict[str, Any]) -> int:
        with self._store.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO python_bot_virtual_signals (kind, variant, experiment_id, bot_id, "
                "instrument, mode, skip_reason, side, entry, sl, tp, bar_ts, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    row["kind"],
                    row.get("variant", ""),
                    row.get("experiment_id"),
                    row["bot_id"],
                    row["instrument"],
                    row.get("mode"),
                    row.get("skip_reason"),
                    row["side"],
                    row["entry"],
                    row["sl"],
                    row.get("tp"),
                    row.get("bar_ts"),
                    _now(),
                ),
            )
            return int(cur.lastrowid or 0)

    def virtual_exists(
        self, kind: str, bot_id: str, instrument: str, bar_ts: int | None, key: str, ref: str
    ) -> bool:
        col = "skip_reason" if kind == "blocked" else "variant"
        extra = "" if kind == "blocked" else " AND experiment_id = ?"
        args: list[Any] = [kind, bot_id, instrument, bar_ts, key]
        if kind != "blocked":
            args.append(ref)
        with self._store.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM python_bot_virtual_signals WHERE kind = ? AND bot_id = ? AND "  # noqa: S608
                f"instrument = ? AND bar_ts IS ? AND {col} = ?{extra} LIMIT 1",
                args,
            ).fetchone()
        return row is not None

    def open_virtual(self, instrument: str | None = None) -> list[dict[str, Any]]:
        q = "SELECT * FROM python_bot_virtual_signals WHERE status = 'open'"
        args: list[Any] = []
        if instrument:
            q += " AND instrument = ?"
            args.append(instrument)
        with self._store.connect() as conn:
            return [dict(r) for r in conn.execute(q, args).fetchall()]

    def update_virtual(self, vid: int, **fields: Any) -> None:
        allowed = {
            "status",
            "outcome",
            "exit_price",
            "r_multiple",
            "best_r",
            "worst_r",
            "closed_at",
        }
        bad = set(fields) - allowed
        if bad:
            raise KeyError(f"unknown virtual fields {bad}")
        sets = ", ".join(f"{k} = ?" for k in fields)
        with self._store.transaction() as conn:
            conn.execute(
                f"UPDATE python_bot_virtual_signals SET {sets} WHERE id = ?",  # noqa: S608
                [*fields.values(), vid],
            )

    def virtual_rows(
        self,
        *,
        kind: str,
        bot_id: str | None = None,
        skip_reason: str | None = None,
        experiment_id: str | None = None,
        since: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        q = "SELECT * FROM python_bot_virtual_signals WHERE kind = ?"
        args: list[Any] = [kind]
        for col, val in (
            ("bot_id", bot_id),
            ("skip_reason", skip_reason),
            ("experiment_id", experiment_id),
        ):
            if val:
                q += f" AND {col} = ?"
                args.append(val)
        if since:
            q += " AND created_at >= ?"
            args.append(since)
        q += " ORDER BY id DESC LIMIT ?"
        args.append(max(1, min(limit, 5000)))
        with self._store.connect() as conn:
            return [dict(r) for r in conn.execute(q, args).fetchall()]

    # -- experiments ----------------------------------------------------------------------------

    def add_experiment(self, bot_id: str, name: str, candidate: dict[str, Any], by: str) -> str:
        eid = uuid.uuid4().hex[:12]
        with self._store.transaction() as conn:
            conn.execute(
                "INSERT INTO python_bot_experiments (id, bot_id, name, candidate_json, created_by, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (eid, bot_id, name, json.dumps(candidate), by, _now()),
            )
        return eid

    def experiments(
        self, bot_id: str | None = None, *, status: str | None = None
    ) -> list[dict[str, Any]]:
        q = "SELECT * FROM python_bot_experiments WHERE 1 = 1"
        args: list[Any] = []
        if bot_id:
            q += " AND bot_id = ?"
            args.append(bot_id)
        if status:
            q += " AND status = ?"
            args.append(status)
        with self._store.connect() as conn:
            rows = conn.execute(q + " ORDER BY created_at DESC", args).fetchall()
        return [
            {
                "id": r["id"],
                "botId": r["bot_id"],
                "name": r["name"],
                "candidate": json.loads(r["candidate_json"]),
                "status": r["status"],
                "createdBy": r["created_by"],
                "createdAt": _utc(r["created_at"]),
                "endedAt": _utc(r["ended_at"]),
            }
            for r in rows
        ]

    def end_experiment(self, eid: str) -> bool:
        with self._store.transaction() as conn:
            cur = conn.execute(
                "UPDATE python_bot_experiments SET status = 'stopped', ended_at = ? "
                "WHERE id = ? AND status = 'running'",
                (_now(), eid),
            )
            return cur.rowcount > 0

    # -- settings, mandates, presets, blackouts ----------------------------------------------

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

    def save_mandate(self, mid: str, body: dict[str, Any], status: str, approved_by: str) -> None:
        now = _now()
        with self._store.transaction() as conn:
            conn.execute(
                "INSERT INTO python_bot_tuning_mandates (id, body_json, status, approved_by, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET "
                "body_json = excluded.body_json, status = excluded.status, "
                "updated_at = excluded.updated_at",
                (mid, json.dumps(body), status, approved_by, now, now),
            )

    def mandates(self) -> list[dict[str, Any]]:
        with self._store.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM python_bot_tuning_mandates ORDER BY created_at DESC"
            ).fetchall()
        return [
            {
                **json.loads(r["body_json"]),
                "id": r["id"],
                "status": r["status"],
                "approvedBy": r["approved_by"],
                "createdAt": _utc(r["created_at"]),
                "updatedAt": _utc(r["updated_at"]),
            }
            for r in rows
        ]

    def add_preset(
        self, name: str, bot_id: str, config: dict[str, Any], description: str, by: str
    ) -> int:
        with self._store.transaction() as conn:
            row = conn.execute(
                "SELECT MAX(version) AS v FROM python_bot_presets WHERE name = ?", (name,)
            ).fetchone()
            ver = int(row["v"] or 0) + 1
            conn.execute(
                "INSERT INTO python_bot_presets (name, version, bot_id, description, config_json, "
                "created_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (name, ver, bot_id, description, json.dumps(config), by, _now()),
            )
        return ver

    def presets(
        self, name: str | None = None, *, all_versions: bool = False
    ) -> list[dict[str, Any]]:
        q = "SELECT * FROM python_bot_presets WHERE 1 = 1"
        args: list[Any] = []
        if name:
            q += " AND name = ?"
            args.append(name)
        with self._store.connect() as conn:
            rows = [dict(r) for r in conn.execute(q + " ORDER BY name, version DESC", args)]
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for r in rows:
            if not all_versions:
                if r["name"] in seen:
                    continue
                seen.add(r["name"])
                if r["deleted"]:
                    continue
            out.append(
                {
                    "name": r["name"],
                    "version": r["version"],
                    "botId": r["bot_id"],
                    "description": r["description"],
                    "config": json.loads(r["config_json"]),
                    "createdBy": r["created_by"],
                    "createdAt": _utc(r["created_at"]),
                    "deleted": bool(r["deleted"]),
                }
            )
        return out

    def delete_preset(self, name: str) -> bool:
        with self._store.transaction() as conn:
            cur = conn.execute(
                "UPDATE python_bot_presets SET deleted = 1 WHERE name = ? AND version = "
                "(SELECT MAX(version) FROM python_bot_presets WHERE name = ?) AND deleted = 0",
                (name, name),
            )
            return cur.rowcount > 0

    def add_blackout(
        self,
        label: str,
        start_at: str,
        end_at: str,
        bot_ids: list[str],
        instruments: list[str],
        by: str,
    ) -> str:
        bid = uuid.uuid4().hex[:10]
        with self._store.transaction() as conn:
            conn.execute(
                "INSERT INTO python_bot_blackouts (id, label, start_at, end_at, bot_ids_json, "
                "instruments_json, created_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    bid,
                    label,
                    start_at,
                    end_at,
                    json.dumps(bot_ids),
                    json.dumps(instruments),
                    by,
                    _now(),
                ),
            )
        return bid

    def blackouts(self) -> list[dict[str, Any]]:
        with self._store.connect() as conn:
            rows = conn.execute("SELECT * FROM python_bot_blackouts ORDER BY start_at").fetchall()
        return [
            {
                "id": r["id"],
                "label": r["label"],
                "startAt": _utc(r["start_at"]),
                "endAt": _utc(r["end_at"]),
                "botIds": json.loads(r["bot_ids_json"]),
                "instruments": json.loads(r["instruments_json"]),
                "createdBy": r["created_by"],
                "createdAt": _utc(r["created_at"]),
            }
            for r in rows
        ]

    def delete_blackout(self, bid: str) -> bool:
        with self._store.transaction() as conn:
            cur = conn.execute("DELETE FROM python_bot_blackouts WHERE id = ?", (bid,))
            return cur.rowcount > 0


def rows_by_bot(rows: Iterable[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        out.setdefault(str(r["bot_id"]), []).append(r)
    return out
