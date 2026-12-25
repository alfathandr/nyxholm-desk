"""SQLite WAL persistence layer for Nyxholm trading-engine.

Stores:
- Active trading mode (demo_sim default), halt flag, and the single AI Autopilot switch
- Demo Simulator profile (with optimistic concurrency `revision`), positions, orders, deals
- Safety-belt risk limits (lot / positions / daily USD loss / quote age)
- Crash-safe pending broker action markers
- Hash-chained SHA-256 audit ledger (verified before every append)
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.domain import fmt_ledger_money, fmt_lot, fmt_money, parse_decimal, utc_now
from app.indicator_settings import (
    DEFAULT_INDICATOR_SETTINGS,
    INDICATOR_SETTINGS_SCHEMA,
    IndicatorSettings,
    IndicatorSettingsRecord,
    invalidate_indicator_settings_cache,
)
from app.instruments import (
    SUPPORTED_INSTRUMENTS,
    get_instrument_profile,
    is_supported_instrument,
    normalize_instrument,
    pending_orders_allowed,
)
from app.ledger.audit import (
    GENESIS_PREV_HASH,
    AuditRecord,
    ChainVerificationResult,
    LedgerCorruptionError,
    append_jsonl_record,
    compute_record_hash,
    verify_records,
)
from app.ledger.lifecycle import SCHEMA as LIFECYCLE_SCHEMA
from app.risk.desk_settings import (
    SL_GATE_ATTR_ALIASES,
    desk_kwargs_from_json,
    merged_desk_json,
    migrate_fixed_bucket_breathing,
    migrate_ratchet_profile_r,
    sl_gate_overrides_from_json,
)
from app.risk.limits_version import describe_risk_limits
from app.schemas.trading import (
    AutopilotCycleStatus,
    TradingAutopilotConfig,
    TradingAutopilotLogItem,
    TradingAutopilotState,
    TradingAutopilotUpdateRequest,
    TradingDemoAccountType,
    TradingDemoProfile,
    TradingInstrumentRiskLimits,
    TradingMode,
    TradingRiskLimits,
)
from app.strategies.legacy_prompt import clean_owner_note, is_legacy_strategy_preset
from app.timeutil import wib_date_str, wib_day_bounds_utc

SL_GATE_OVERRIDE_FIELDS = frozenset(SL_GATE_ATTR_ALIASES)

if TYPE_CHECKING:
    from app.public_chart import PublicCycleDetails


class OptimisticConcurrencyError(RuntimeError):
    """Raised when a state mutation's expected_revision does not match current SQLite revision."""


ACCOUNT_TYPE_PRESETS: dict[TradingDemoAccountType, dict[str, str]] = {
    "standard": {
        "commission_per_lot_side": "0.00",
        "margin_call_level_pct": "60.00",
        "stop_out_level_pct": "0.00",
    },
    "standard_cent": {
        "commission_per_lot_side": "0.00",
        "margin_call_level_pct": "60.00",
        "stop_out_level_pct": "0.00",
    },
    "pro": {
        "commission_per_lot_side": "0.00",
        "margin_call_level_pct": "30.00",
        "stop_out_level_pct": "0.00",
    },
    "raw_spread": {
        "commission_per_lot_side": "3.50",
        "margin_call_level_pct": "30.00",
        "stop_out_level_pct": "0.00",
    },
    "zero": {
        "commission_per_lot_side": "5.50",
        "margin_call_level_pct": "30.00",
        "stop_out_level_pct": "0.00",
    },
}

# Multi-row tables whose real-mode rows belong to one trading account (``account_key``).
_ACCOUNT_KEYED_TABLES: tuple[str, ...] = (
    "pending_actions",
    "autopilot_logs",
    "autopilot_sessions",
    "trade_journal",
)
# Singleton config tables holding the active account's working copy (swapped on switch).
_ACCOUNT_SCOPED_TABLES: tuple[str, ...] = (
    "risk_limits",
    "instrument_risk_limits",
    "autopilot_config",
)
_ACCOUNT_SCOPE_SCHEMA = """
CREATE TABLE IF NOT EXISTS account_scoped_state (
    account_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (account_key, kind)
);
CREATE TABLE IF NOT EXISTS real_day_baselines (
    account_key TEXT PRIMARY KEY,
    day TEXT NOT NULL,
    equity TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS app_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    mode TEXT NOT NULL DEFAULT 'demo_sim',
    instrument TEXT NOT NULL DEFAULT 'XAUUSD',
    halt_active INTEGER NOT NULL DEFAULT 0,
    halt_reason TEXT,
    real_day_start_date TEXT,
    real_day_start_equity TEXT,
    loss_reset_at TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS _audit_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    needs_full_verify INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS demo_profile (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    initial_balance TEXT NOT NULL,
    ledger_initial_balance TEXT,
    balance TEXT NOT NULL,
    account_type TEXT NOT NULL,
    currency TEXT NOT NULL DEFAULT 'USD',
    account_units_per_usd TEXT NOT NULL DEFAULT '1',
    leverage INTEGER NOT NULL,
    contract_size TEXT NOT NULL DEFAULT '100',
    commission_per_lot_side TEXT NOT NULL,
    swap_free INTEGER NOT NULL DEFAULT 1,
    swap_long_per_lot TEXT NOT NULL DEFAULT '-18.50',
    swap_short_per_lot TEXT NOT NULL DEFAULT '4.20',
    margin_call_level_pct TEXT NOT NULL DEFAULT '60.00',
    stop_out_level_pct TEXT NOT NULL DEFAULT '0.00',
    day_start_date TEXT NOT NULL,
    day_start_equity TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS demo_positions (
    id TEXT PRIMARY KEY,
    instrument TEXT NOT NULL,
    side TEXT NOT NULL,
    volume TEXT NOT NULL,
    initial_volume TEXT NOT NULL,
    open_price TEXT NOT NULL,
    stop_loss TEXT,
    take_profit TEXT,
    sltp_order_id TEXT,
    commission TEXT NOT NULL DEFAULT '0.00',
    swap TEXT NOT NULL DEFAULT '0.00',
    state TEXT NOT NULL DEFAULT 'open',
    comment TEXT,
    opened_at TEXT NOT NULL,
    closed_at TEXT
);

CREATE TABLE IF NOT EXISTS demo_orders (
    id TEXT PRIMARY KEY,
    position_id TEXT,
    instrument TEXT NOT NULL,
    order_type TEXT NOT NULL,
    state TEXT NOT NULL,
    side TEXT,
    volume TEXT,
    price TEXT,
    stop_loss TEXT,
    take_profit TEXT,
    comment TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS demo_deals (
    id TEXT PRIMARY KEY,
    position_id TEXT,
    order_id TEXT,
    kind TEXT NOT NULL,
    instrument TEXT NOT NULL,
    side TEXT,
    volume TEXT NOT NULL,
    entry_price TEXT,
    exit_price TEXT,
    spread_usd TEXT,
    spread_points TEXT,
    commission TEXT NOT NULL DEFAULT '0.00',
    swap TEXT NOT NULL DEFAULT '0.00',
    net_pnl TEXT NOT NULL DEFAULT '0.00',
    balance_delta TEXT NOT NULL DEFAULT '0.00',
    reason TEXT,
    timestamp TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_demo_deals_timestamp ON demo_deals(timestamp);

CREATE TABLE IF NOT EXISTS risk_limits (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    require_stop_loss INTEGER NOT NULL DEFAULT 1,
    max_lot_per_trade TEXT NOT NULL DEFAULT '0.01',
    max_open_positions INTEGER NOT NULL DEFAULT 2,
    max_spread_usd TEXT NOT NULL DEFAULT '0.40',
    max_spread_points TEXT NOT NULL DEFAULT '40.00',
    max_daily_drawdown_pct TEXT NOT NULL DEFAULT '20.00',
    daily_profit_target_pct TEXT NOT NULL DEFAULT '0.00',
    max_quote_age_ms INTEGER NOT NULL DEFAULT 5000,
    min_sl_distance_usd TEXT NOT NULL DEFAULT '0.30',
    min_sl_distance_points TEXT NOT NULL DEFAULT '30.00',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS instrument_risk_limits (
    instrument TEXT PRIMARY KEY,
    max_lot_per_trade TEXT NOT NULL,
    max_spread_price TEXT,
    max_spread_cost_usd TEXT,
    max_entry_drift_price TEXT,
    max_chase_price TEXT,
    min_room_to_target_price TEXT,
    allow_pending_orders INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pending_actions (
    client_request_id TEXT PRIMARY KEY,
    operation_id TEXT,
    mode TEXT NOT NULL,
    action_type TEXT NOT NULL,
    instrument TEXT NOT NULL,
    side TEXT,
    volume TEXT,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS autopilot_config (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    enabled INTEGER NOT NULL DEFAULT 0,
    interval_seconds INTEGER NOT NULL DEFAULT 300,
    active_position_interval_seconds INTEGER NOT NULL DEFAULT 180,
    align_to_candle_close INTEGER NOT NULL DEFAULT 1,
    fast_profit_guard INTEGER NOT NULL DEFAULT 1,
    auto_execute_plans INTEGER NOT NULL DEFAULT 0,
    armed_plan_ttl_minutes INTEGER NOT NULL DEFAULT 20,
    allow_open_position INTEGER NOT NULL DEFAULT 1,
    allow_modify_sltp INTEGER NOT NULL DEFAULT 1,
    allow_close_position INTEGER NOT NULL DEFAULT 1,
    allow_pending_orders INTEGER NOT NULL DEFAULT 1,
    adaptive_lot_sizing INTEGER NOT NULL DEFAULT 0,
    auto_breakeven_enabled INTEGER NOT NULL DEFAULT 1,
    breakeven_trigger_usd TEXT NOT NULL DEFAULT '0.80',
    breakeven_offset_usd TEXT NOT NULL DEFAULT '0.10',
    trailing_sl_enabled INTEGER NOT NULL DEFAULT 1,
    trailing_start_usd TEXT NOT NULL DEFAULT '1.50',
    trailing_step_usd TEXT NOT NULL DEFAULT '0.70',
    breakeven_trigger_points TEXT NOT NULL DEFAULT '80.00',
    breakeven_offset_points TEXT NOT NULL DEFAULT '10.00',
    trailing_start_points TEXT NOT NULL DEFAULT '150.00',
    trailing_step_points TEXT NOT NULL DEFAULT '70.00',
    strategy_prompt TEXT NOT NULL DEFAULT '',
    schedule_enabled INTEGER NOT NULL DEFAULT 0,
    schedule_start_time TEXT NOT NULL DEFAULT '08:00',
    schedule_end_time TEXT NOT NULL DEFAULT '22:00',
    schedule_days_json TEXT NOT NULL DEFAULT '[0,1,2,3,4,5,6]',
    schedule_timezone TEXT NOT NULL DEFAULT 'Asia/Jakarta',
    schedule_suppressed_window_key TEXT,
    schedule_override_outside INTEGER NOT NULL DEFAULT 0,
    cycles_count INTEGER NOT NULL DEFAULT 0,
    actions_executed_count INTEGER NOT NULL DEFAULT 0,
    last_cycle_at TEXT,
    last_status TEXT NOT NULL DEFAULT 'idle',
    last_summary TEXT,
    last_error TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trading_view_resets (
    mode TEXT NOT NULL,
    section TEXT NOT NULL,
    started_at TEXT NOT NULL,
    PRIMARY KEY (mode, section)
);

CREATE TABLE IF NOT EXISTS autopilot_sessions (
    id TEXT PRIMARY KEY,
    mode TEXT NOT NULL,
    engine_type TEXT NOT NULL,
    model_name TEXT,
    provider_label TEXT,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    end_reason TEXT,
    status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS autopilot_session_tokens (
    session_id TEXT PRIMARY KEY REFERENCES autopilot_sessions(id) ON DELETE CASCADE,
    calls INTEGER NOT NULL,
    reported_calls INTEGER NOT NULL,
    input_tokens INTEGER,
    output_tokens INTEGER,
    total_tokens INTEGER
);
CREATE TABLE IF NOT EXISTS autopilot_session_model_tokens (
    session_id TEXT NOT NULL REFERENCES autopilot_sessions(id) ON DELETE CASCADE,
    engine_type TEXT NOT NULL,
    model_name TEXT NOT NULL,
    calls INTEGER NOT NULL,
    reported_calls INTEGER NOT NULL,
    input_tokens INTEGER,
    output_tokens INTEGER,
    total_tokens INTEGER,
    PRIMARY KEY (session_id, engine_type, model_name)
);
CREATE INDEX IF NOT EXISTS idx_autopilot_sessions_mode_started
    ON autopilot_sessions(mode, started_at DESC);

CREATE TABLE IF NOT EXISTS autopilot_logs (
    id TEXT PRIMARY KEY,
    cycle_number INTEGER NOT NULL,
    session_id TEXT,
    mode TEXT NOT NULL,
    engine_type TEXT,
    model_name TEXT,
    provider_label TEXT NOT NULL,
    status TEXT NOT NULL,
    latency_ms INTEGER,
    price_bid TEXT,
    price_ask TEXT,
    analysis TEXT NOT NULL,
    actions_json TEXT NOT NULL DEFAULT '[]',
    receipts_json TEXT NOT NULL DEFAULT '[]',
    plan_visuals_json TEXT NOT NULL DEFAULT '[]',
    public_details_json TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chart_activity (
    mode TEXT NOT NULL,
    event_key TEXT NOT NULL,
    position_id TEXT NOT NULL,
    instrument TEXT NOT NULL,
    side TEXT NOT NULL,
    kind TEXT NOT NULL,
    time INTEGER NOT NULL,
    stop_loss REAL,
    request_id TEXT,
    previous_price REAL,
    price REAL,
    take_profit REAL,
    public_id TEXT,
    PRIMARY KEY (mode, event_key)
);
CREATE INDEX IF NOT EXISTS idx_chart_activity_position ON chart_activity(mode, position_id);
CREATE INDEX IF NOT EXISTS idx_chart_activity_instrument ON chart_activity(mode, instrument);
CREATE INDEX IF NOT EXISTS idx_chart_activity_pending ON chart_activity(request_id)
    WHERE request_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS schema_migrations (
    name TEXT PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trade_journal (
    id TEXT PRIMARY KEY,
    mode TEXT NOT NULL,
    session_id TEXT,
    engine_type TEXT,
    model_name TEXT,
    provider_label TEXT,
    cycle_log_id TEXT,
    position_id TEXT,
    deal_id TEXT,
    instrument TEXT NOT NULL,
    side TEXT NOT NULL,
    volume TEXT NOT NULL,
    entry_price TEXT,
    exit_price TEXT,
    stop_loss TEXT,
    take_profit TEXT,
    pnl_usd REAL NOT NULL,
    outcome TEXT NOT NULL,
    close_kind TEXT NOT NULL DEFAULT 'close',
    entry_source TEXT,
    strategy_tag TEXT,
    plan_kind TEXT,
    session_name TEXT NOT NULL DEFAULT 'off_hours',
    m5_trend TEXT,
    rvol REAL,
    spread_usd REAL,
    atr14 REAL,
    max_favorable_usd REAL,
    duration_sec REAL,
    mistake_tags_json TEXT NOT NULL DEFAULT '[]',
    lesson TEXT NOT NULL DEFAULT '',
    opened_at TEXT,
    closed_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_trade_journal_mode_closed
    ON trade_journal(mode, closed_at DESC);

CREATE TABLE IF NOT EXISTS audit_ledger (
    seq INTEGER PRIMARY KEY,
    event_type TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    prev_record_hash TEXT NOT NULL,
    record_hash TEXT NOT NULL
);

CREATE TRIGGER IF NOT EXISTS trg_audit_ledger_upd
AFTER UPDATE ON audit_ledger
BEGIN
    UPDATE _audit_state SET needs_full_verify = 1 WHERE id = 1;
END;

CREATE TRIGGER IF NOT EXISTS trg_audit_ledger_del
AFTER DELETE ON audit_ledger
BEGIN
    UPDATE _audit_state SET needs_full_verify = 1 WHERE id = 1;
END;
"""


class TradingStore:
    """SQLite WAL state & ledger store with optimistic concurrency and hash-chained audit."""

    def __init__(self, db_path: Path, audit_jsonl_path: Path | None = None) -> None:
        self.db_path = db_path
        self.audit_jsonl_path = audit_jsonl_path
        self._staged_audits: dict[int, list[AuditRecord]] = {}
        # Active trading account scope (gateway account id or "env:<accountId>"); "" = none.
        self.active_account_key: str = ""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=FULL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=10000;")
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self.connect() as conn:
            conn_id = id(conn)
            self._staged_audits[conn_id] = []
            conn.execute("BEGIN IMMEDIATE;")
            try:
                yield conn
                if conn.in_transaction:
                    conn.execute("COMMIT;")
                staged = self._staged_audits.pop(conn_id, [])
                if self.audit_jsonl_path is not None and staged:
                    for rec in staged:
                        append_jsonl_record(self.audit_jsonl_path, rec)
            except Exception:
                self._staged_audits.pop(conn_id, None)
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise

    def _init_db(self) -> None:
        now_iso = utc_now().isoformat()
        today = wib_date_str(utc_now())
        with self.connect() as conn:
            conn.executescript(_SCHEMA_SQL + LIFECYCLE_SCHEMA + INDICATOR_SETTINGS_SCHEMA)
            demo_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(demo_profile)")}
            if "ledger_initial_balance" not in demo_cols:
                conn.execute("ALTER TABLE demo_profile ADD COLUMN ledger_initial_balance TEXT")
            if "currency" not in demo_cols:
                conn.execute(
                    "ALTER TABLE demo_profile ADD COLUMN currency TEXT NOT NULL DEFAULT 'USD'"
                )
            if "account_units_per_usd" not in demo_cols:
                conn.execute(
                    "ALTER TABLE demo_profile ADD COLUMN account_units_per_usd "
                    "TEXT NOT NULL DEFAULT '1'"
                )
            log_cols = {r["name"] for r in conn.execute("PRAGMA table_info(autopilot_logs)")}
            if "public_details_json" not in log_cols:
                conn.execute("ALTER TABLE autopilot_logs ADD COLUMN public_details_json TEXT")
            if "plan_visuals_json" not in log_cols:
                conn.execute(
                    "ALTER TABLE autopilot_logs ADD COLUMN plan_visuals_json TEXT "
                    "NOT NULL DEFAULT '[]'"
                )
            if "session_id" not in log_cols:
                conn.execute("ALTER TABLE autopilot_logs ADD COLUMN session_id TEXT")
            if "engine_type" not in log_cols:
                conn.execute("ALTER TABLE autopilot_logs ADD COLUMN engine_type TEXT")
            if "model_name" not in log_cols:
                conn.execute("ALTER TABLE autopilot_logs ADD COLUMN model_name TEXT")
            if "latency_ms" not in log_cols:
                conn.execute("ALTER TABLE autopilot_logs ADD COLUMN latency_ms INTEGER")
            # Nullable: rows written before this column keep NULL (instrument not recorded).
            for column in ("error_category", "quota_reset_at", "retry_at", "instrument"):
                if column not in log_cols:
                    conn.execute(f"ALTER TABLE autopilot_logs ADD COLUMN {column} TEXT")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_autopilot_ai_health "
                "ON autopilot_logs(created_at DESC) WHERE error_category IS NOT NULL "
                "OR (status = 'ok' AND engine_type IN ('cli','hermes','ai-bridge','custom'))"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_autopilot_logs_session "
                "ON autopilot_logs(session_id) WHERE session_id IS NOT NULL"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_autopilot_logs_mode_created "
                "ON autopilot_logs(mode, created_at DESC)"
            )
            tj_cols = {r["name"] for r in conn.execute("PRAGMA table_info(trade_journal)")}
            if "session_id" not in tj_cols:
                conn.execute("ALTER TABLE trade_journal ADD COLUMN session_id TEXT")
            if "engine_type" not in tj_cols:
                conn.execute("ALTER TABLE trade_journal ADD COLUMN engine_type TEXT")
            if "model_name" not in tj_cols:
                conn.execute("ALTER TABLE trade_journal ADD COLUMN model_name TEXT")
            if "provider_label" not in tj_cols:
                conn.execute("ALTER TABLE trade_journal ADD COLUMN provider_label TEXT")
            if "cycle_log_id" not in tj_cols:
                conn.execute("ALTER TABLE trade_journal ADD COLUMN cycle_log_id TEXT")
            if "exit_reason" not in tj_cols:
                conn.execute("ALTER TABLE trade_journal ADD COLUMN exit_reason TEXT")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_trade_journal_session "
                "ON trade_journal(session_id) WHERE session_id IS NOT NULL"
            )
            chart_cols = {r["name"] for r in conn.execute("PRAGMA table_info(chart_activity)")}
            if "previous_price" not in chart_cols:
                conn.execute("ALTER TABLE chart_activity ADD COLUMN previous_price REAL")
            if "price" not in chart_cols:
                conn.execute("ALTER TABLE chart_activity ADD COLUMN price REAL")
            if "take_profit" not in chart_cols:
                conn.execute("ALTER TABLE chart_activity ADD COLUMN take_profit REAL")
            if "public_id" not in chart_cols:
                conn.execute("ALTER TABLE chart_activity ADD COLUMN public_id TEXT")
            conn.execute(
                "UPDATE chart_activity SET public_id = lower(hex(randomblob(16))) "
                "WHERE public_id IS NULL"
            )
            if "cycle_log_id" not in chart_cols:
                conn.execute("ALTER TABLE chart_activity ADD COLUMN cycle_log_id TEXT")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS chart_activity_cycle_idx "
                "ON chart_activity(cycle_log_id) WHERE cycle_log_id IS NOT NULL"
            )
            if "recorded_at" not in chart_cols:
                conn.execute("ALTER TABLE chart_activity ADD COLUMN recorded_at TEXT")
            for mode in ("demo_sim", "real"):
                conn.execute(
                    "INSERT OR IGNORE INTO trading_view_resets "
                    "(mode, section, started_at) VALUES (?, 'public_ledger', ?)",
                    (mode, now_iso),
                )
            app_cols = {
                str(r["name"]) for r in conn.execute("PRAGMA table_info(app_state)").fetchall()
            }
            if "public_chart_enabled" not in app_cols:
                conn.execute(
                    "ALTER TABLE app_state ADD COLUMN public_chart_enabled "
                    "INTEGER NOT NULL DEFAULT 1"
                )
            if "real_day_start_date" not in app_cols:
                conn.execute("ALTER TABLE app_state ADD COLUMN real_day_start_date TEXT")
            if "real_day_start_equity" not in app_cols:
                conn.execute("ALTER TABLE app_state ADD COLUMN real_day_start_equity TEXT")
            if "loss_reset_at" not in app_cols:
                conn.execute("ALTER TABLE app_state ADD COLUMN loss_reset_at TEXT")
            deal_cols = {
                str(r["name"]) for r in conn.execute("PRAGMA table_info(demo_deals)").fetchall()
            }
            if "spread_usd" not in deal_cols:
                conn.execute("ALTER TABLE demo_deals ADD COLUMN spread_usd TEXT")
            risk_cols = {
                str(r["name"]) for r in conn.execute("PRAGMA table_info(risk_limits)").fetchall()
            }
            if "max_spread_usd" not in risk_cols:
                conn.execute(
                    "ALTER TABLE risk_limits ADD COLUMN max_spread_usd TEXT NOT NULL DEFAULT '0.40'"
                )
            if "min_sl_distance_usd" not in risk_cols:
                conn.execute(
                    "ALTER TABLE risk_limits "
                    "ADD COLUMN min_sl_distance_usd TEXT NOT NULL DEFAULT '0.30'"
                )
            if "revision" not in risk_cols:
                conn.execute(
                    "ALTER TABLE risk_limits ADD COLUMN revision INTEGER NOT NULL DEFAULT 1"
                )
            irl_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(instrument_risk_limits)").fetchall()
            }
            if "max_total_lots" not in irl_cols:
                conn.execute("ALTER TABLE instrument_risk_limits ADD COLUMN max_total_lots TEXT")
            if "revision" not in irl_cols:
                conn.execute(
                    "ALTER TABLE instrument_risk_limits "
                    "ADD COLUMN revision INTEGER NOT NULL DEFAULT 1"
                )
            pa_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(pending_actions)").fetchall()
            }
            if "risk_limits_version" not in pa_cols:
                conn.execute("ALTER TABLE pending_actions ADD COLUMN risk_limits_version TEXT")
            if "risk_limits_snapshot" not in pa_cols:
                conn.execute("ALTER TABLE pending_actions ADD COLUMN risk_limits_snapshot TEXT")
        with self.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO _audit_state (id, needs_full_verify) VALUES (1, 1)"
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO app_state (id, mode, instrument, halt_active, updated_at)
                VALUES (1, 'demo_sim', 'XAUUSD', 0, ?)
                """,
                (now_iso,),
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO demo_profile (
                    id, initial_balance, balance, account_type, leverage, contract_size,
                    commission_per_lot_side, swap_free, swap_long_per_lot, swap_short_per_lot,
                    margin_call_level_pct, stop_out_level_pct, day_start_date, day_start_equity,
                    revision, updated_at
                ) VALUES (
                    1, '20.00', '20.00', 'standard', 2000, '100',
                    '0.00', 1, '-18.50', '4.20',
                    '60.00', '0.00', ?, '20.00', 0, ?
                )
                """,
                (today, now_iso),
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO risk_limits (
                    id, require_stop_loss, max_lot_per_trade, max_open_positions,
                    max_spread_usd, max_spread_points, max_daily_drawdown_pct,
                    daily_profit_target_pct, max_quote_age_ms,
                    min_sl_distance_usd, min_sl_distance_points, updated_at
                ) VALUES (
                    1, 1, '0.01', 2, '0.40', '40.00', '20.00', '0.00', 5000, '0.30', '30.00', ?
                )
                """,
                (now_iso,),
            )
            ap_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(autopilot_config)").fetchall()
            }
            if "active_position_interval_seconds" not in ap_cols:
                conn.execute(
                    "ALTER TABLE autopilot_config "
                    "ADD COLUMN active_position_interval_seconds INTEGER NOT NULL DEFAULT 30"
                )
            if "align_to_candle_close" not in ap_cols:
                conn.execute(
                    "ALTER TABLE autopilot_config "
                    "ADD COLUMN align_to_candle_close INTEGER NOT NULL DEFAULT 1"
                )
            if "fast_profit_guard" not in ap_cols:
                conn.execute(
                    "ALTER TABLE autopilot_config "
                    "ADD COLUMN fast_profit_guard INTEGER NOT NULL DEFAULT 0"
                )
            if "auto_execute_plans" not in ap_cols:
                conn.execute(
                    "ALTER TABLE autopilot_config "
                    "ADD COLUMN auto_execute_plans INTEGER NOT NULL DEFAULT 0"
                )
            if "armed_plan_ttl_minutes" not in ap_cols:
                conn.execute(
                    "ALTER TABLE autopilot_config "
                    "ADD COLUMN armed_plan_ttl_minutes INTEGER NOT NULL DEFAULT 20"
                )
            if "adaptive_lot_sizing" not in ap_cols:
                conn.execute(
                    "ALTER TABLE autopilot_config "
                    "ADD COLUMN adaptive_lot_sizing INTEGER NOT NULL DEFAULT 0"
                )
            if "breakeven_trigger_usd" not in ap_cols:
                conn.execute(
                    "ALTER TABLE autopilot_config "
                    "ADD COLUMN breakeven_trigger_usd TEXT NOT NULL DEFAULT '0.80'"
                )
            if "breakeven_offset_usd" not in ap_cols:
                conn.execute(
                    "ALTER TABLE autopilot_config "
                    "ADD COLUMN breakeven_offset_usd TEXT NOT NULL DEFAULT '0.10'"
                )
            if "trailing_start_usd" not in ap_cols:
                conn.execute(
                    "ALTER TABLE autopilot_config "
                    "ADD COLUMN trailing_start_usd TEXT NOT NULL DEFAULT '1.50'"
                )
            if "trailing_step_usd" not in ap_cols:
                conn.execute(
                    "ALTER TABLE autopilot_config "
                    "ADD COLUMN trailing_step_usd TEXT NOT NULL DEFAULT '0.70'"
                )
            # Single-Autopilot refactor: wind-down state + USD daily loss cap (legacy columns
            # for BE/trailing/spread/min-SL are intentionally left in place but no longer read).
            if "wind_down_reason" not in ap_cols:
                conn.execute("ALTER TABLE autopilot_config ADD COLUMN wind_down_reason TEXT")
            if "schedule_enabled" not in ap_cols:
                conn.execute(
                    "ALTER TABLE autopilot_config "
                    "ADD COLUMN schedule_enabled INTEGER NOT NULL DEFAULT 0"
                )
            if "schedule_start_time" not in ap_cols:
                conn.execute(
                    "ALTER TABLE autopilot_config "
                    "ADD COLUMN schedule_start_time TEXT NOT NULL DEFAULT '08:00'"
                )
            if "schedule_end_time" not in ap_cols:
                conn.execute(
                    "ALTER TABLE autopilot_config "
                    "ADD COLUMN schedule_end_time TEXT NOT NULL DEFAULT '22:00'"
                )
            if "schedule_days_json" not in ap_cols:
                conn.execute(
                    "ALTER TABLE autopilot_config "
                    "ADD COLUMN schedule_days_json TEXT NOT NULL DEFAULT '[0,1,2,3,4,5,6]'"
                )
            if "schedule_timezone" not in ap_cols:
                conn.execute(
                    "ALTER TABLE autopilot_config "
                    "ADD COLUMN schedule_timezone TEXT NOT NULL DEFAULT 'Asia/Jakarta'"
                )
            if "schedule_suppressed_window_key" not in ap_cols:
                conn.execute(
                    "ALTER TABLE autopilot_config "
                    "ADD COLUMN schedule_suppressed_window_key TEXT"
                )
            if "schedule_override_outside" not in ap_cols:
                conn.execute(
                    "ALTER TABLE autopilot_config "
                    "ADD COLUMN schedule_override_outside INTEGER NOT NULL DEFAULT 0"
                )
            if "max_daily_loss_usd" not in risk_cols:
                conn.execute(
                    "ALTER TABLE risk_limits "
                    "ADD COLUMN max_daily_loss_usd TEXT NOT NULL DEFAULT '2.00'"
                )
            if "max_spread_limit_usd" not in risk_cols:
                conn.execute("ALTER TABLE risk_limits ADD COLUMN max_spread_limit_usd TEXT")
            if "max_risk_per_trade_usd" not in risk_cols:
                conn.execute("ALTER TABLE risk_limits ADD COLUMN max_risk_per_trade_usd TEXT")
            if "max_risk_pct_of_equity" not in risk_cols:
                conn.execute("ALTER TABLE risk_limits ADD COLUMN max_risk_pct_of_equity TEXT")
            if "max_entry_drift_usd" not in risk_cols:
                conn.execute("ALTER TABLE risk_limits ADD COLUMN max_entry_drift_usd TEXT")

            conn.execute(
                """
                INSERT OR IGNORE INTO autopilot_config (
                    id, enabled, interval_seconds, active_position_interval_seconds,
                    align_to_candle_close, fast_profit_guard, allow_open_position,
                    allow_modify_sltp, allow_close_position, allow_pending_orders,
                    auto_breakeven_enabled, breakeven_trigger_usd, breakeven_offset_usd,
                    trailing_sl_enabled, trailing_start_usd, trailing_step_usd,
                    breakeven_trigger_points, breakeven_offset_points,
                    trailing_start_points, trailing_step_points, strategy_prompt,
                    cycles_count, actions_executed_count, last_status, updated_at
                ) VALUES (
                    1, 0, 300, 15, 1, 1, 1, 1, 1, 1,
                    1, '0.80', '0.10', 1, '1.50', '0.70',
                    '80.00', '10.00', '150.00', '70.00', '',
                    0, 0, 'idle', ?
                )
                """,
                (now_iso,),
            )

            mig = conn.execute(
                "SELECT 1 FROM schema_migrations WHERE name = 'micro_20_defaults_v1'"
            ).fetchone()
            if mig is None:
                conn.execute(
                    """
                    UPDATE risk_limits
                    SET max_lot_per_trade = '0.01',
                        max_open_positions = 2,
                        max_spread_usd = '0.40',
                        max_spread_points = '40.00',
                        max_daily_drawdown_pct = '20.00',
                        daily_profit_target_pct = '0.00',
                        max_quote_age_ms = 5000,
                        min_sl_distance_usd = '0.30',
                        min_sl_distance_points = '30.00',
                        updated_at = ?
                    WHERE id = 1
                    """,
                    (now_iso,),
                )
                conn.execute(
                    """
                    UPDATE autopilot_config
                    SET breakeven_trigger_usd = '0.80',
                        breakeven_offset_usd = '0.10',
                        trailing_start_usd = '1.50',
                        trailing_step_usd = '0.70',
                        breakeven_trigger_points = '80.00',
                        breakeven_offset_points = '10.00',
                        trailing_start_points = '150.00',
                        trailing_step_points = '70.00',
                        updated_at = ?
                    WHERE id = 1
                    """,
                    (now_iso,),
                )
                prof = conn.execute(
                    "SELECT initial_balance, balance, leverage FROM demo_profile WHERE id = 1"
                ).fetchone()
                open_cnt_row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM demo_positions WHERE state = 'open'"
                ).fetchone()
                open_cnt = int(open_cnt_row["cnt"]) if open_cnt_row else 0
                if prof is not None:
                    if int(prof["leverage"]) == 500:
                        conn.execute(
                            "UPDATE demo_profile SET leverage = 2000, updated_at = ? WHERE id = 1",
                            (now_iso,),
                        )
                    if (
                        str(prof["initial_balance"]) == "1000.00"
                        and str(prof["balance"]) == "1000.00"
                        and open_cnt == 0
                    ):
                        conn.execute(
                            """
                            UPDATE demo_profile
                            SET initial_balance = '20.00',
                                balance = '20.00',
                                day_start_equity = '20.00',
                                updated_at = ?
                            WHERE id = 1
                            """,
                            (now_iso,),
                        )
                conn.execute(
                    "INSERT INTO schema_migrations (name, applied_at) VALUES (?, ?)",
                    ("micro_20_defaults_v1", now_iso),
                )

            mig_dual = conn.execute(
                "SELECT 1 FROM schema_migrations WHERE name = 'autopilot_dual_interval_v1'"
            ).fetchone()
            if mig_dual is None:
                conn.execute(
                    """
                    UPDATE autopilot_config
                    SET interval_seconds = CASE
                            WHEN interval_seconds = 30 THEN 60
                            ELSE interval_seconds
                        END,
                        active_position_interval_seconds = 15,
                        align_to_candle_close = 1,
                        updated_at = ?
                    WHERE id = 1
                    """,
                    (now_iso,),
                )
                conn.execute(
                    "INSERT INTO schema_migrations (name, applied_at) VALUES (?, ?)",
                    ("autopilot_dual_interval_v1", now_iso),
                )

            mig_fast = conn.execute(
                "SELECT 1 FROM schema_migrations WHERE name = 'autopilot_fast_scan_v1'"
            ).fetchone()
            if mig_fast is None:
                conn.execute(
                    """
                    UPDATE autopilot_config
                    SET interval_seconds = CASE
                            WHEN interval_seconds = 300 THEN 60
                            ELSE interval_seconds
                        END,
                        active_position_interval_seconds = CASE
                            WHEN active_position_interval_seconds = 30 THEN 15
                            ELSE active_position_interval_seconds
                        END,
                        updated_at = ?
                    WHERE id = 1
                    """,
                    (now_iso,),
                )
                conn.execute(
                    "INSERT INTO schema_migrations (name, applied_at) VALUES (?, ?)",
                    ("autopilot_fast_scan_v1", now_iso),
                )

            # M5-aligned stable scan: a 60s idle LLM scan rewrites M5 plans before a
            # single M5 candle closes ("plan churn"). Move the old 60s default to 300s
            # once; any other custom interval chosen by the user is left untouched.
            mig_stable = conn.execute(
                "SELECT 1 FROM schema_migrations WHERE name = 'autopilot_stable_scan_v1'"
            ).fetchone()
            if mig_stable is None:
                conn.execute(
                    """
                    UPDATE autopilot_config
                    SET interval_seconds = CASE
                            WHEN interval_seconds = 60 THEN 300
                            ELSE interval_seconds
                        END,
                        align_to_candle_close = CASE
                            WHEN interval_seconds = 60 THEN 1
                            ELSE align_to_candle_close
                        END,
                        updated_at = ?
                    WHERE id = 1
                    """,
                    (now_iso,),
                )
                conn.execute(
                    "INSERT INTO schema_migrations (name, applied_at) VALUES (?, ?)",
                    ("autopilot_stable_scan_v1", now_iso),
                )

            mig_active_guard = conn.execute(
                "SELECT 1 FROM schema_migrations WHERE name = 'autopilot_stable_active_guard_v1'"
            ).fetchone()
            if mig_active_guard is None:
                conn.execute(
                    """
                    UPDATE autopilot_config
                    SET active_position_interval_seconds = CASE
                            WHEN active_position_interval_seconds = 15 THEN 180
                            ELSE active_position_interval_seconds
                        END,
                        updated_at = ?
                    WHERE id = 1
                    """,
                    (now_iso,),
                )
                conn.execute(
                    "INSERT INTO schema_migrations (name, applied_at) VALUES (?, ?)",
                    ("autopilot_stable_active_guard_v1", now_iso),
                )

            mig_usd = conn.execute(
                "SELECT 1 FROM schema_migrations WHERE name = 'usd_units_v1'"
            ).fetchone()
            if mig_usd is None:
                rl_row = conn.execute(
                    "SELECT max_spread_points, min_sl_distance_points FROM risk_limits WHERE id = 1"
                ).fetchone()
                if rl_row is not None:
                    sp_usd = fmt_money(
                        Decimal(str(rl_row["max_spread_points"] or "40")) / Decimal("100")
                    )
                    sl_usd = fmt_money(
                        Decimal(str(rl_row["min_sl_distance_points"] or "30")) / Decimal("100")
                    )
                    conn.execute(
                        """
                        UPDATE risk_limits
                        SET max_spread_usd = ?, min_sl_distance_usd = ?, updated_at = ?
                        WHERE id = 1
                        """,
                        (sp_usd, sl_usd, now_iso),
                    )
                ap_row = conn.execute(
                    """
                    SELECT breakeven_trigger_points, breakeven_offset_points,
                           trailing_start_points, trailing_step_points
                    FROM autopilot_config WHERE id = 1
                    """
                ).fetchone()
                if ap_row is not None:
                    be_trig_usd = fmt_money(
                        Decimal(str(ap_row["breakeven_trigger_points"] or "80")) / Decimal("100")
                    )
                    be_off_usd = fmt_money(
                        Decimal(str(ap_row["breakeven_offset_points"] or "10")) / Decimal("100")
                    )
                    tr_start_usd = fmt_money(
                        Decimal(str(ap_row["trailing_start_points"] or "150")) / Decimal("100")
                    )
                    tr_step_usd = fmt_money(
                        Decimal(str(ap_row["trailing_step_points"] or "70")) / Decimal("100")
                    )
                    conn.execute(
                        """
                        UPDATE autopilot_config
                        SET breakeven_trigger_usd = ?,
                            breakeven_offset_usd = ?,
                            trailing_start_usd = ?,
                            trailing_step_usd = ?,
                            updated_at = ?
                        WHERE id = 1
                        """,
                        (be_trig_usd, be_off_usd, tr_start_usd, tr_step_usd, now_iso),
                    )
                conn.execute(
                    "INSERT INTO schema_migrations (name, applied_at) VALUES (?, ?)",
                    ("usd_units_v1", now_iso),
                )
            # Historical deals stored only points; the old USD backfill assumed two digits.
            if conn.execute(
                "INSERT OR IGNORE INTO schema_migrations (name, applied_at) VALUES (?, ?)",
                ("deal_spread_quote_precision_v2", now_iso),
            ).rowcount:
                conn.execute("UPDATE demo_deals SET spread_usd = NULL")

            for sym in SUPPORTED_INSTRUMENTS:
                dflt = get_instrument_profile(sym).default_risk_limits_dict()
                conn.execute(
                    """
                    INSERT OR IGNORE INTO instrument_risk_limits (
                        instrument, max_lot_per_trade, max_spread_price, max_spread_cost_usd,
                        max_entry_drift_price, max_chase_price, min_room_to_target_price,
                        allow_pending_orders, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sym,
                        dflt["maxLotPerTrade"],
                        dflt["maxSpreadPrice"],
                        dflt["maxSpreadCostUsd"],
                        dflt["maxEntryDriftPrice"],
                        dflt["maxChasePrice"],
                        dflt["minRoomToTargetPrice"],
                        1 if dflt["allowPendingOrders"] else 0,
                        now_iso,
                    ),
                )

            if conn.execute(
                "INSERT OR IGNORE INTO schema_migrations (name, applied_at) VALUES (?, ?)",
                ("multi_instrument_risk_limits_v1", now_iso),
            ).rowcount:
                cur_rl = conn.execute(
                    """
                    SELECT max_lot_per_trade, max_spread_limit_usd, max_entry_drift_usd
                    FROM risk_limits WHERE id = 1
                    """
                ).fetchone()
                cur_app = conn.execute(
                    "SELECT instrument FROM app_state WHERE id = 1"
                ).fetchone()
                active_inst = normalize_instrument(
                    str(cur_app["instrument"]) if cur_app is not None else "XAUUSD"
                )
                if cur_rl is not None:
                    xau_prof = get_instrument_profile("XAUUSD")
                    eff_xau_lot = xau_prof.default_max_lot
                    raw_lot = cur_rl["max_lot_per_trade"]
                    if raw_lot is not None and str(raw_lot).strip():
                        try:
                            lot_dec = parse_decimal(raw_lot, name="maxLotPerTrade")
                            if (
                                xau_prof.volume_min <= lot_dec <= xau_prof.volume_max
                                and (lot_dec % xau_prof.volume_step) == Decimal("0")
                            ):
                                eff_xau_lot = lot_dec
                        except ValueError:
                            pass
                    # Carry sane XAUUSD-scoped overrides only into XAUUSD
                    # (never leak them into BTCUSD, ETHUSD, or EURUSD).
                    upd_xau_spread: str | None = None
                    upd_xau_cost: str | None = None
                    raw_sp = cur_rl["max_spread_limit_usd"]
                    if raw_sp is not None and str(raw_sp).strip():
                        try:
                            sp_dec = parse_decimal(raw_sp, name="maxSpreadUsd")
                            if Decimal("0.05") <= sp_dec <= Decimal("5.00"):
                                upd_xau_spread = xau_prof.format_price(sp_dec)
                                est_cost = sp_dec * xau_prof.contract_size * eff_xau_lot
                                upd_xau_cost = (
                                    f"{max(xau_prof.default_max_spread_cost_usd, est_cost):.2f}"
                                )
                        except ValueError:
                            pass
                    upd_xau_drift: str | None = None
                    raw_dr = cur_rl["max_entry_drift_usd"]
                    if raw_dr is not None and str(raw_dr).strip():
                        try:
                            dr_dec = parse_decimal(raw_dr, name="maxEntryDriftUsd")
                            if Decimal("0.10") <= dr_dec <= Decimal("10.00"):
                                upd_xau_drift = xau_prof.format_price(dr_dec)
                        except ValueError:
                            pass
                    xau_row = conn.execute(
                        "SELECT * FROM instrument_risk_limits WHERE instrument = 'XAUUSD'"
                    ).fetchone()
                    if xau_row is not None and active_inst == "XAUUSD":
                        conn.execute(
                            """
                            UPDATE instrument_risk_limits
                            SET max_lot_per_trade = ?,
                                max_spread_price = COALESCE(?, max_spread_price),
                                max_spread_cost_usd = COALESCE(?, max_spread_cost_usd),
                                max_entry_drift_price = COALESCE(?, max_entry_drift_price),
                                updated_at = ?
                            WHERE instrument = 'XAUUSD'
                            """,
                            (
                                fmt_lot(eff_xau_lot),
                                upd_xau_spread,
                                upd_xau_cost,
                                upd_xau_drift,
                                now_iso,
                            ),
                        )
                # Keep flat columns in risk_limits aligned with active instrument defaults/overrides
                act_row = conn.execute(
                    "SELECT * FROM instrument_risk_limits WHERE instrument = ?",
                    (active_inst,),
                ).fetchone()
                if act_row is not None:
                    conn.execute(
                        """
                        UPDATE risk_limits
                        SET max_lot_per_trade = ?,
                            max_spread_limit_usd = COALESCE(?, max_spread_limit_usd),
                            max_entry_drift_usd = COALESCE(?, max_entry_drift_usd),
                            updated_at = ?
                        WHERE id = 1
                        """,
                        (
                            act_row["max_lot_per_trade"],
                            act_row["max_spread_price"],
                            act_row["max_entry_drift_price"],
                            now_iso,
                        ),
                    )
            self._init_account_scope(conn)

    # -- per-account state isolation -----------------------------------------

    def _init_account_scope(self, conn: sqlite3.Connection) -> None:
        """Schema for multi-account isolation (idempotent, additive)."""
        for table in _ACCOUNT_KEYED_TABLES:
            cols = {str(r["name"]) for r in conn.execute(f"PRAGMA table_info({table})")}
            if "account_key" not in cols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN account_key TEXT")
            conn.execute(
                f"CREATE INDEX IF NOT EXISTS idx_{table}_account_key ON {table}(account_key)"
            )
        app_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(app_state)")}
        if "active_account_key" not in app_cols:
            conn.execute("ALTER TABLE app_state ADD COLUMN active_account_key TEXT")
        risk_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(risk_limits)")}
        if "pro_deviation_factor" not in risk_cols:
            conn.execute(
                "ALTER TABLE risk_limits "
                "ADD COLUMN pro_deviation_factor TEXT NOT NULL DEFAULT '0.40'"
            )
        if "desk_json" not in risk_cols:
            conn.execute("ALTER TABLE risk_limits ADD COLUMN desk_json TEXT")
        if (
            conn.execute(
                "SELECT 1 FROM schema_migrations WHERE name = 'python_ratchet_default_on_v1'"
            ).fetchone()
            is None
        ):
            # Python Ratchet replaces the Fibonacci guard and is on by default.
            conn.execute("UPDATE autopilot_config SET fast_profit_guard = 1")
            conn.execute(
                "INSERT INTO schema_migrations (name, applied_at) VALUES (?, ?)",
                ("python_ratchet_default_on_v1", utc_now().isoformat()),
            )
        if conn.execute(
            "INSERT OR IGNORE INTO schema_migrations (name, applied_at) VALUES (?, ?)",
            ("fixed_bucket_breathing_r_half_v1", utc_now().isoformat()),
        ).rowcount:
            migrate_fixed_bucket_breathing(conn)
        if conn.execute(
            "INSERT OR IGNORE INTO schema_migrations (name, applied_at) VALUES (?, ?)",
            ("ratchet_profile_r_v1", utc_now().isoformat()),
        ).rowcount:
            migrate_ratchet_profile_r(conn)
        if conn.execute(
            "INSERT OR IGNORE INTO schema_migrations (name, applied_at) VALUES (?, ?)",
            ("legacy_strategy_prompt_cleanup_v1", utc_now().isoformat()),
        ).rowcount:
            # Modular strategy layers are the source of truth: drop the old hardcoded preset.
            for ap in conn.execute("SELECT id, strategy_prompt FROM autopilot_config").fetchall():
                if is_legacy_strategy_preset(ap["strategy_prompt"]):
                    conn.execute(
                        "UPDATE autopilot_config SET strategy_prompt = '' WHERE id = ?",
                        (ap["id"],),
                    )
        conn.executescript(_ACCOUNT_SCOPE_SCHEMA)
        row = conn.execute("SELECT active_account_key FROM app_state WHERE id = 1").fetchone()
        self.active_account_key = str(row["active_account_key"] or "") if row else ""

    def _scope_sql(self, alias: str = "") -> tuple[str, tuple[Any, ...]]:
        """WHERE fragment keeping demo rows and only the active account's real rows."""
        key = self.active_account_key
        if not key:
            return "1 = 1", ()
        p = f"{alias}." if alias else ""
        return f"({p}mode <> 'real' OR {p}account_key = ?)", (key,)

    def _stamp_account_key(
        self, conn: sqlite3.Connection, table: str, where: str, arg: Any
    ) -> None:
        if self.active_account_key and table in _ACCOUNT_KEYED_TABLES:
            conn.execute(
                f"UPDATE {table} SET account_key = ? WHERE {where} = ? AND account_key IS NULL",  # noqa: S608 - internal table/column identifiers only
                (self.active_account_key, arg),
            )

    def _snapshot_scope(self, conn: sqlite3.Connection, account_key: str) -> None:
        now_iso = utc_now().isoformat()
        for kind in _ACCOUNT_SCOPED_TABLES:
            rows = [dict(r) for r in conn.execute(f"SELECT * FROM {kind}").fetchall()]  # noqa: S608 - internal table/column identifiers only
            conn.execute(
                """
                INSERT INTO account_scoped_state (account_key, kind, payload_json, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(account_key, kind) DO UPDATE SET
                    payload_json = excluded.payload_json, updated_at = excluded.updated_at
                """,
                (account_key, kind, json.dumps(rows, default=str), now_iso),
            )

    def _restore_scope(self, conn: sqlite3.Connection, account_key: str) -> bool:
        saved = {
            str(r["kind"]): json.loads(str(r["payload_json"]))
            for r in conn.execute(
                "SELECT kind, payload_json FROM account_scoped_state WHERE account_key = ?",
                (account_key,),
            ).fetchall()
        }
        if not all(saved.get(kind) for kind in _ACCOUNT_SCOPED_TABLES):
            return False
        for kind in _ACCOUNT_SCOPED_TABLES:
            cols = [str(r["name"]) for r in conn.execute(f"PRAGMA table_info({kind})")]
            conn.execute(f"DELETE FROM {kind}")  # noqa: S608 - internal table/column identifiers only
            for row in saved[kind]:
                use = [c for c in cols if c in row]
                conn.execute(
                    f"INSERT INTO {kind} ({', '.join(use)}) "  # noqa: S608 - internal table/column identifiers only
                    f"VALUES ({', '.join('?' for _ in use)})",
                    [row[c] for c in use],
                )
        return True

    def list_account_scopes(self) -> list[str]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT account_key FROM account_scoped_state ORDER BY account_key"
            ).fetchall()
        return [str(r["account_key"]) for r in rows]

    def activate_account_scope(self, account_key: str) -> dict[str, Any]:
        """Make ``account_key`` the active account scope.

        Risk limits, per-instrument limits and the Autopilot config live in singleton tables
        that always hold the *active* account's working copy; every other account's copy is
        kept in ``account_scoped_state``. Switching snapshots the old account's rows and
        restores the new account's rows (a first-time account starts from a copy of the
        current rows with counters reset). Autopilot is always left OFF after a real switch.

        The first activation ever is the migration: existing real-mode rows in
        account-keyed tables are backfilled to ``account_key`` and nothing changes otherwise.
        """
        key = (account_key or "").strip()
        if not key:
            raise ValueError("account_key must not be empty")
        now_iso = utc_now().isoformat()
        with self.transaction() as conn:
            row = conn.execute("SELECT active_account_key FROM app_state WHERE id = 1").fetchone()
            previous = str(row["active_account_key"] or "") if row else ""
            if previous == key:
                self.active_account_key = key
                return {"changed": False, "previous": previous, "restored": False, "backfilled": 0}
            backfilled = 0
            restored = False
            if not previous:
                for table in _ACCOUNT_KEYED_TABLES:
                    backfilled += conn.execute(
                        f"UPDATE {table} SET account_key = ? "  # noqa: S608 - internal table/column identifiers only
                        "WHERE account_key IS NULL AND mode = 'real'",
                        (key,),
                    ).rowcount
                conn.execute(
                    "INSERT OR IGNORE INTO schema_migrations (name, applied_at) VALUES (?, ?)",
                    ("account_key_backfill_v1", now_iso),
                )
            else:
                self._snapshot_scope(conn, previous)
                restored = self._restore_scope(conn, key)
                if not restored:
                    conn.execute(
                        """
                        UPDATE autopilot_config
                        SET cycles_count = 0, actions_executed_count = 0, last_cycle_at = NULL,
                            last_summary = NULL, last_error = NULL
                        WHERE id = 1
                        """
                    )
                conn.execute(
                    """
                    UPDATE autopilot_config
                    SET enabled = 0, wind_down_reason = NULL, last_status = 'idle',
                        schedule_enabled = 0, schedule_override_outside = 0,
                        schedule_suppressed_window_key = NULL, updated_at = ?
                    WHERE id = 1
                    """,
                    (now_iso,),
                )
                conn.execute(
                    """
                    UPDATE autopilot_sessions
                    SET ended_at = ?, end_reason = COALESCE(end_reason, 'account_switched'),
                        status = 'ended'
                    WHERE status = 'active'
                    """,
                    (now_iso,),
                )
            conn.execute(
                "UPDATE app_state SET active_account_key = ?, updated_at = ? WHERE id = 1",
                (key, now_iso),
            )
            self._snapshot_scope(conn, key)
            self._append_audit_in_tx(
                conn,
                "trading.account.scope_activated",
                {"from": previous or None, "to": key, "restored": restored,
                 "backfilledRows": backfilled},
            )
        self.active_account_key = key
        return {
            "changed": True, "previous": previous, "restored": restored, "backfilled": backfilled,
        }

    def get_view_resets(self, mode: str) -> dict[str, str]:
        with self.connect() as conn:
            return {
                row["section"]: row["started_at"] for row in conn.execute(
                    "SELECT section, started_at FROM trading_view_resets "
                    "WHERE mode = ? AND section != 'public_ledger'", (mode,)
                )
            }

    def reset_view(self, mode: str, section: str) -> dict[str, str]:
        with self.transaction() as conn:
            now = utc_now().isoformat()
            for target in (("ledger", "public_ledger") if section == "ledger" else (section,)):
                conn.execute(
                    "INSERT INTO trading_view_resets (mode, section, started_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(mode, section) DO UPDATE SET started_at = excluded.started_at",
                    (mode, target, now),
                )
        return self.get_view_resets(mode)

    def get_journal_mode(self) -> str:
        with self.connect() as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else ""

    # -- app_state -----------------------------------------------------------

    def get_app_state(self) -> dict[str, Any]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM app_state WHERE id = 1").fetchone()
            return dict(row)

    def set_public_chart_enabled(self, enabled: bool) -> bool:
        with self.transaction() as conn:
            changed = conn.execute(
                "UPDATE app_state SET public_chart_enabled = ? "
                "WHERE id = 1 AND public_chart_enabled != ?",
                (int(enabled), int(enabled)),
            ).rowcount
            if changed:
                self._append_audit_in_tx(
                    conn, "trading.public_chart.visibility", {"enabled": enabled}
                )
        return enabled

    def set_mode(self, mode: TradingMode) -> None:
        now_iso = utc_now().isoformat()
        with self.transaction() as conn:
            conn.execute(
                "UPDATE app_state SET mode = ?, updated_at = ? WHERE id = 1",
                (mode, now_iso),
            )
            self._append_audit_in_tx(conn, "trading.mode.changed", {"mode": mode})

    def get_indicator_settings(self, account_key: str) -> IndicatorSettingsRecord | None:
        """Return the stored indicator settings for ``account_key`` or None if never saved."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT settings_json, revision, updated_at FROM indicator_settings "
                "WHERE account_key = ?",
                (account_key,),
            ).fetchone()
        if row is None:
            return None
        try:
            parsed = IndicatorSettings.model_validate(json.loads(row["settings_json"]))
        except ValueError:
            parsed = DEFAULT_INDICATOR_SETTINGS
        return IndicatorSettingsRecord(
            settings=parsed, revision=int(row["revision"]), updated_at=str(row["updated_at"])
        )

    def put_indicator_settings(
        self,
        account_key: str,
        settings: IndicatorSettings,
        *,
        expected_revision: int | None = None,
    ) -> IndicatorSettingsRecord:
        """Upsert the single settings row; bump revision. Optional optimistic concurrency."""
        now_iso = utc_now().isoformat()
        payload = json.dumps(settings.model_dump(by_alias=True), separators=(",", ":"))
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT revision FROM indicator_settings WHERE account_key = ?",
                (account_key,),
            ).fetchone()
            current = int(row["revision"]) if row is not None else 0
            if expected_revision is not None and expected_revision != current:
                raise OptimisticConcurrencyError(
                    f"indicator_settings revision {current} != expected {expected_revision}"
                )
            revision = current + 1
            conn.execute(
                "INSERT INTO indicator_settings (account_key, settings_json, revision, updated_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(account_key) DO UPDATE SET "
                "settings_json = excluded.settings_json, revision = excluded.revision, "
                "updated_at = excluded.updated_at",
                (account_key, payload, revision, now_iso),
            )
        invalidate_indicator_settings_cache(account_key)
        return IndicatorSettingsRecord(settings=settings, revision=revision, updated_at=now_iso)

    def get_instrument(self) -> str:
        row = self.get_app_state()
        return normalize_instrument(str(row.get("instrument") or "XAUUSD"))

    def set_instrument(self, instrument: str) -> str:
        canonical = normalize_instrument(instrument)
        now_iso = utc_now().isoformat()
        with self.transaction() as conn:
            conn.execute(
                "UPDATE app_state SET instrument = ?, updated_at = ? WHERE id = 1",
                (canonical, now_iso),
            )
            self._append_audit_in_tx(
                conn, "trading.instrument.changed", {"instrument": canonical}
            )
        return canonical

    def get_loss_reset_at(self) -> datetime | None:
        """Start of the daily-loss window set by the last Halt Reset (None when never reset)."""
        with self.connect() as conn:
            row = conn.execute("SELECT loss_reset_at FROM app_state WHERE id = 1").fetchone()
        raw = row["loss_reset_at"] if row else None
        if not raw:
            return None
        try:
            ts = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError:
            return None
        return ts if ts.tzinfo else ts.replace(tzinfo=UTC)

    def set_loss_reset_at(self, ts: datetime) -> None:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE app_state SET loss_reset_at = ?, updated_at = ? WHERE id = 1",
                (ts.isoformat(), utc_now().isoformat()),
            )

    def set_halt_flag(
        self,
        active: bool,
        reason: str | None,
        *,
        by: str | None = None,
    ) -> None:
        now_iso = utc_now().isoformat()
        audit_payload: dict[str, Any] = {"active": active, "reason": reason}
        if by:
            audit_payload["by"] = by
        with self.transaction() as conn:
            conn.execute(
                "UPDATE app_state SET halt_active = ?, halt_reason = ?, updated_at = ? "
                "WHERE id = 1",
                (1 if active else 0, reason, now_iso),
            )
            if active:
                conn.execute(
                    """
                    UPDATE autopilot_config
                    SET enabled = 0, wind_down_reason = NULL, last_status = 'idle', updated_at = ?
                    WHERE id = 1
                    """,
                    (now_iso,),
                )
                conn.execute(
                    """
                    UPDATE autopilot_sessions
                    SET ended_at = ?, end_reason = COALESCE(?, 'halt'), status = 'ended'
                    WHERE status = 'active'
                    """,
                    (now_iso, reason),
                )
            self._append_audit_in_tx(
                conn,
                "trading.halt.tripped" if active else "trading.halt.cleared",
                audit_payload,
            )

    def sync_real_daily_baseline(
        self,
        equity: Decimal,
        *,
        today: str | None = None,
        account_key: str = "",
        balance: Decimal | None = None,
        realized_today: Decimal | None = None,
    ) -> tuple[Decimal, Decimal, Decimal]:
        """Track the WIB day_start_equity for real mode; return (day_start, dd_pct, profit_pct).

        When no baseline exists for today and deals already closed today (first poll mid-day,
        restart), the baseline is reconstructed as balance - realized_today instead of the
        current equity, so today's realized losses are not silently erased.
        """
        day_str = today or wib_date_str(utc_now())
        legacy_day = f"{day_str}:{account_key}" if account_key else day_str
        zero = Decimal("0")
        hundred = Decimal("100")
        with self.connect() as conn:
            row = conn.execute(
                "SELECT real_day_start_date, real_day_start_equity FROM app_state WHERE id = 1"
            ).fetchone()
            cur_date = row["real_day_start_date"] if row else None
            cur_eq_raw = row["real_day_start_equity"] if row else None
            if account_key:
                # One baseline per broker account so switching accounts never resets another's
                # day; the legacy single-row value is honoured once (migration).
                acct_row = conn.execute(
                    "SELECT day, equity FROM real_day_baselines WHERE account_key = ?",
                    (account_key,),
                ).fetchone()
                if acct_row is not None:
                    cur_date = f"{acct_row['day']}:{account_key}"
                    cur_eq_raw = acct_row["equity"]

        if cur_date != legacy_day or not cur_eq_raw:
            now_iso = utc_now().isoformat()
            start_value = equity
            if balance is not None and realized_today is not None and realized_today != zero:
                start_value = balance - realized_today
            eq_str = fmt_money(start_value)
            with self.transaction() as conn:
                conn.execute(
                    """
                    UPDATE app_state
                    SET real_day_start_date = ?, real_day_start_equity = ?, updated_at = ?
                    WHERE id = 1
                    """,
                    (legacy_day, eq_str, now_iso),
                )
                if account_key:
                    conn.execute(
                        """
                        INSERT INTO real_day_baselines (account_key, day, equity, updated_at)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(account_key) DO UPDATE SET
                            day = excluded.day, equity = excluded.equity,
                            updated_at = excluded.updated_at
                        """,
                        (account_key, day_str, eq_str, now_iso),
                    )
            day_start_eq = Decimal(eq_str)
        else:
            day_start_eq = Decimal(str(cur_eq_raw))

        dd_pct = zero
        profit_pct = zero
        if day_start_eq > zero:
            pct_change = ((equity - day_start_eq) / day_start_eq) * hundred
            if pct_change < zero:
                dd_pct = (-pct_change).quantize(Decimal("0.01"))
            elif pct_change > zero:
                profit_pct = pct_change.quantize(Decimal("0.01"))
        return day_start_eq, dd_pct, profit_pct

    # -- risk_limits ---------------------------------------------------------

    @staticmethod
    def _validate_positive_opt(raw: str | None, *, name: str) -> str | None:
        cleaned = (raw or "").strip()
        if not cleaned:
            return None
        val = parse_decimal(cleaned, name=name)
        if val <= Decimal("0"):
            raise ValueError(f"{name} must be greater than 0")
        return cleaned

    @staticmethod
    def _row_to_instrument_limits(
        row: sqlite3.Row | None, symbol: str
    ) -> TradingInstrumentRiskLimits:
        prof = get_instrument_profile(symbol)
        dflt = prof.default_risk_limits_dict()
        if row is None:
            return TradingInstrumentRiskLimits.model_validate(dflt)
        return TradingInstrumentRiskLimits(
            instrument=prof.symbol,
            maxLotPerTrade=str(row["max_lot_per_trade"] or dflt["maxLotPerTrade"]),
            maxSpreadPrice=str(row["max_spread_price"]) if row["max_spread_price"] else None,
            maxSpreadCostUsd=(
                str(row["max_spread_cost_usd"]) if row["max_spread_cost_usd"] else None
            ),
            maxEntryDriftPrice=(
                str(row["max_entry_drift_price"]) if row["max_entry_drift_price"] else None
            ),
            maxChasePrice=str(row["max_chase_price"]) if row["max_chase_price"] else None,
            minRoomToTargetPrice=(
                str(row["min_room_to_target_price"])
                if row["min_room_to_target_price"]
                else None
            ),
            allowPendingOrders=pending_orders_allowed(
                prof.symbol, bool(row["allow_pending_orders"])
            ),
            maxTotalLots=(
                str(row["max_total_lots"])
                if "max_total_lots" in row.keys() and row["max_total_lots"]
                else str(row["max_lot_per_trade"] or dflt["maxLotPerTrade"])
            ),
            revision=int(row["revision"]) if "revision" in row.keys() else 1,
        )

    @staticmethod
    def _apply_sl_gate_overrides(
        inst_map: dict[str, TradingInstrumentRiskLimits], desk_json: str | None
    ) -> dict[str, TradingInstrumentRiskLimits]:
        overrides = sl_gate_overrides_from_json(desk_json)
        if not overrides:
            return inst_map
        return {
            sym: item.model_copy(update=overrides[sym]) if sym in overrides else item
            for sym, item in inst_map.items()
        }

    @classmethod
    def _validate_instrument_limits(
        cls, symbol: str, item: TradingInstrumentRiskLimits
    ) -> TradingInstrumentRiskLimits:
        prof = get_instrument_profile(symbol)
        lot = parse_decimal(item.max_lot_per_trade, name=f"{prof.symbol}.maxLotPerTrade")
        if lot < prof.volume_min:
            raise ValueError(
                f"{prof.symbol} maxLotPerTrade ({lot}) is below minimum lot {prof.volume_min}"
            )
        if lot > prof.volume_max:
            raise ValueError(
                f"{prof.symbol} maxLotPerTrade ({lot}) exceeds maximum lot {prof.volume_max}"
            )
        if (lot % prof.volume_step) != Decimal("0"):
            raise ValueError(
                f"{prof.symbol} maxLotPerTrade ({lot}) must match volume step {prof.volume_step}"
            )
        return TradingInstrumentRiskLimits(
            instrument=prof.symbol,
            maxLotPerTrade=fmt_lot(lot),
            maxSpreadPrice=cls._validate_positive_opt(
                item.max_spread_price, name=f"{prof.symbol}.maxSpreadPrice"
            ),
            maxSpreadCostUsd=cls._validate_positive_opt(
                item.max_spread_cost_usd, name=f"{prof.symbol}.maxSpreadCostUsd"
            ),
            maxEntryDriftPrice=cls._validate_positive_opt(
                item.max_entry_drift_price, name=f"{prof.symbol}.maxEntryDriftPrice"
            ),
            maxChasePrice=cls._validate_positive_opt(
                item.max_chase_price, name=f"{prof.symbol}.maxChasePrice"
            ),
            minRoomToTargetPrice=cls._validate_positive_opt(
                item.min_room_to_target_price, name=f"{prof.symbol}.minRoomToTargetPrice"
            ),
            # Gold variants are market-only: pending/limit permission is never persisted as on.
            allowPendingOrders=pending_orders_allowed(prof.symbol, bool(item.allow_pending_orders)),
            maxTotalLots=fmt_lot(cls._validate_total_lots(prof.symbol, item.max_total_lots, lot)),
            revision=item.revision,
        )

    @staticmethod
    def _validate_total_lots(symbol: str, raw: str | None, max_lot: Decimal) -> Decimal:
        """Aggregate lot cap; never below the per-order cap (raising maxLot lifts it too)."""
        prof = get_instrument_profile(symbol)
        cleaned = (raw or "").strip()
        if not cleaned:
            return max_lot
        total = parse_decimal(cleaned, name=f"{prof.symbol}.maxTotalLots")
        if total <= Decimal("0"):
            raise ValueError(f"{prof.symbol} maxTotalLots must be greater than 0")
        if (total % prof.volume_step) != Decimal("0"):
            raise ValueError(
                f"{prof.symbol} maxTotalLots ({total}) must match volume step {prof.volume_step}"
            )
        if total > prof.volume_max * Decimal("20"):
            raise ValueError(f"{prof.symbol} maxTotalLots ({total}) is unrealistically large")
        return max(total, max_lot)

    def get_risk_limits(self, instrument: str | None = None) -> TradingRiskLimits:
        target = normalize_instrument(instrument or self.get_instrument())
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM risk_limits WHERE id = 1").fetchone()
            inst_rows = conn.execute("SELECT * FROM instrument_risk_limits").fetchall()
            rows_by_sym = {normalize_instrument(str(r["instrument"])): r for r in inst_rows}
            inst_map = {
                sym: self._row_to_instrument_limits(rows_by_sym.get(sym), sym)
                for sym in SUPPORTED_INSTRUMENTS
            }
            keys = row.keys()
            inst_map = self._apply_sl_gate_overrides(
                inst_map, row["desk_json"] if "desk_json" in keys else None
            )
            active_lim = inst_map[target]
            risk_lim = row["max_risk_per_trade_usd"] if "max_risk_per_trade_usd" in keys else None
            result = TradingRiskLimits(
                requireStopLoss=True,  # safety-belt invariant: never bypassable
                maxLotPerTrade=active_lim.max_lot_per_trade,
                maxOpenPositions=int(row["max_open_positions"]),
                maxDailyLossUsd=str(row["max_daily_loss_usd"]),
                maxQuoteAgeMs=int(row["max_quote_age_ms"]),
                maxSpreadUsd=active_lim.max_spread_price,
                maxRiskPerTradeUsd=str(risk_lim) if risk_lim else None,
                maxRiskPctOfEquity=(
                    row["max_risk_pct_of_equity"] if "max_risk_pct_of_equity" in keys else None
                ),
                maxEntryDriftUsd=active_lim.max_entry_drift_price,
                activeInstrument=target,
                maxSpreadPrice=active_lim.max_spread_price,
                maxSpreadCostUsd=active_lim.max_spread_cost_usd,
                maxEntryDriftPrice=active_lim.max_entry_drift_price,
                maxChasePrice=active_lim.max_chase_price,
                minRoomToTargetPrice=active_lim.min_room_to_target_price,
                allowPendingOrders=active_lim.allow_pending_orders,
                maxTotalLots=active_lim.max_total_lots,
                proDeviationFactor=(
                    str(row["pro_deviation_factor"])
                    if "pro_deviation_factor" in keys and row["pro_deviation_factor"]
                    else "0.40"
                ),
                instruments=inst_map,
                revision=int(row["revision"]) if "revision" in keys else 1,
                **desk_kwargs_from_json(row["desk_json"] if "desk_json" in keys else None),
            )
        version, _ = describe_risk_limits(result, target)
        return result.model_copy(update={"risk_limits_version": version})

    def sync_active_instrument_risk_limits(self, instrument: str) -> TradingRiskLimits:
        """Align legacy flat risk_limits columns to the persisted row for ``instrument``."""
        canonical = normalize_instrument(instrument)
        limits = self.get_risk_limits(instrument=canonical)
        active_inst = limits.instruments[canonical]
        now_iso = utc_now().isoformat()
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE risk_limits
                SET max_lot_per_trade = ?,
                    max_spread_limit_usd = ?,
                    max_entry_drift_usd = ?,
                    updated_at = ?
                WHERE id = 1
                """,
                (
                    active_inst.max_lot_per_trade,
                    active_inst.max_spread_price,
                    active_inst.max_entry_drift_price,
                    now_iso,
                ),
            )
        return limits

    def update_risk_limits(
        self, limits: TradingRiskLimits, *, instrument: str | None = None
    ) -> TradingRiskLimits:
        now_iso = utc_now().isoformat()
        target = (
            normalize_instrument(instrument)
            if instrument is not None
            else (
                normalize_instrument(limits.active_instrument)
                if "active_instrument" in limits.model_fields_set and limits.active_instrument
                else normalize_instrument(self.get_instrument())
            )
        )
        cur_limits = self.get_risk_limits(instrument=target)
        # Full merge: a global scalar that the body did not send keeps its stored value
        # (an explicit null on maxRiskPerTradeUsd still clears it).
        fset_top = limits.model_fields_set
        max_open_positions = (
            limits.max_open_positions
            if "max_open_positions" in fset_top
            else cur_limits.max_open_positions
        )
        max_daily_loss_usd = (
            limits.max_daily_loss_usd
            if "max_daily_loss_usd" in fset_top
            else cur_limits.max_daily_loss_usd
        )
        max_quote_age_ms = (
            limits.max_quote_age_ms
            if "max_quote_age_ms" in fset_top
            else cur_limits.max_quote_age_ms
        )
        max_risk_per_trade = (
            limits.max_risk_per_trade_usd
            if "max_risk_per_trade_usd" in fset_top
            else cur_limits.max_risk_per_trade_usd
        )
        max_risk_pct = (
            limits.max_risk_pct_of_equity
            if "max_risk_pct_of_equity" in fset_top
            else cur_limits.max_risk_pct_of_equity
        )
        pct_val = self._validate_positive_opt(max_risk_pct, name="maxRiskPctOfEquity")
        if pct_val is not None and parse_decimal(pct_val) > Decimal("100"):
            raise ValueError("maxRiskPctOfEquity must be at most 100")
        daily_loss = parse_decimal(max_daily_loss_usd, name="maxDailyLossUsd")
        if daily_loss < Decimal("0"):
            raise ValueError("maxDailyLossUsd must be non-negative")
        risk_val = self._validate_positive_opt(max_risk_per_trade, name="maxRiskPerTradeUsd")

        pro_dev = cur_limits.pro_deviation_factor
        if "pro_deviation_factor" in limits.model_fields_set:
            try:
                pro_dev_dec = parse_decimal(limits.pro_deviation_factor, name="proDeviationFactor")
            except ValueError as exc:
                raise ValueError("proDeviationFactor harus berupa angka") from exc
            if not Decimal("0.30") <= pro_dev_dec <= Decimal("0.50"):
                raise ValueError("proDeviationFactor harus di antara 0.30 dan 0.50")
            pro_dev = f"{pro_dev_dec:.2f}"
        desk_json = merged_desk_json(cur_limits, limits)
        merged_map: dict[str, TradingInstrumentRiskLimits] = dict(cur_limits.instruments)
        incoming_map = {
            normalize_instrument(k): v for k, v in (limits.instruments or {}).items()
        }
        for sym, item in incoming_map.items():
            merged_map[sym] = self._validate_instrument_limits(sym, item)

        def _pick_opt(
            cur_v: str | None,
            inst_v: str | None,
            has_inst: bool,
            top_v: str | None,
            has_top: bool,
            alias_v: str | None = None,
            has_alias: bool = False,
        ) -> str | None:
            if has_inst and inst_v != cur_v:
                return inst_v
            if has_top and top_v != cur_v:
                return top_v
            if has_alias and alias_v != cur_v:
                return alias_v
            return inst_v if has_inst else (top_v if has_top else (alias_v if has_alias else cur_v))

        cur_t = cur_limits.instruments[target]
        in_t = incoming_map.get(target)
        has_in_t = in_t is not None
        fset = limits.model_fields_set

        t_lot = (
            in_t.max_lot_per_trade
            if has_in_t and in_t.max_lot_per_trade != cur_t.max_lot_per_trade
            else (
                limits.max_lot_per_trade
                if "max_lot_per_trade" in fset
                else (in_t.max_lot_per_trade if has_in_t else cur_t.max_lot_per_trade)
            )
        )
        t_sp = _pick_opt(
            cur_t.max_spread_price,
            in_t.max_spread_price if in_t else None,
            has_in_t,
            limits.max_spread_price,
            "max_spread_price" in fset,
            limits.max_spread_usd,
            "max_spread_usd" in fset,
        )
        t_cost = _pick_opt(
            cur_t.max_spread_cost_usd,
            in_t.max_spread_cost_usd if in_t else None,
            has_in_t,
            limits.max_spread_cost_usd,
            "max_spread_cost_usd" in fset,
        )
        cur_cost_default = cur_t.max_spread_cost_usd
        in_cost_changed = has_in_t and in_t.max_spread_cost_usd != cur_cost_default
        top_cost_changed = (
            "max_spread_cost_usd" in fset
            and limits.max_spread_cost_usd != cur_cost_default
        )
        if (
            t_cost is not None
            and t_cost == cur_cost_default
            and not in_cost_changed
            and not top_cost_changed
        ):
            old_lot_dec = Decimal(cur_t.max_lot_per_trade)
            new_lot_dec = Decimal(t_lot)
            if new_lot_dec > old_lot_dec > Decimal("0"):
                scaled = (Decimal(t_cost) * new_lot_dec / old_lot_dec).quantize(Decimal("0.01"))
                t_cost = f"{scaled:.2f}"
        t_dr = _pick_opt(
            cur_t.max_entry_drift_price,
            in_t.max_entry_drift_price if in_t else None,
            has_in_t,
            limits.max_entry_drift_price,
            "max_entry_drift_price" in fset,
            limits.max_entry_drift_usd,
            "max_entry_drift_usd" in fset,
        )
        t_chase = _pick_opt(
            cur_t.max_chase_price,
            in_t.max_chase_price if in_t else None,
            has_in_t,
            limits.max_chase_price,
            "max_chase_price" in fset,
        )
        t_room = _pick_opt(
            cur_t.min_room_to_target_price,
            in_t.min_room_to_target_price if in_t else None,
            has_in_t,
            limits.min_room_to_target_price,
            "min_room_to_target_price" in fset,
        )
        if has_in_t and in_t.allow_pending_orders != cur_t.allow_pending_orders:
            t_pending = in_t.allow_pending_orders
        elif "allow_pending_orders" in fset:
            t_pending = limits.allow_pending_orders
        elif has_in_t:
            t_pending = in_t.allow_pending_orders
        else:
            t_pending = cur_t.allow_pending_orders
        if has_in_t and in_t.max_total_lots != cur_t.max_total_lots:
            t_total = in_t.max_total_lots
        elif "max_total_lots" in fset:
            t_total = limits.max_total_lots
        elif t_lot != cur_t.max_lot_per_trade and cur_t.max_total_lots == cur_t.max_lot_per_trade:
            # Total cap was tracking the per-order cap; keep tracking it.
            t_total = None
        else:
            t_total = cur_t.max_total_lots

        merged_map[target] = self._validate_instrument_limits(
            target,
            TradingInstrumentRiskLimits(
                instrument=target,
                maxLotPerTrade=t_lot,
                maxSpreadPrice=t_sp,
                maxSpreadCostUsd=t_cost,
                maxEntryDriftPrice=t_dr,
                maxChasePrice=t_chase,
                minRoomToTargetPrice=t_room,
                allowPendingOrders=t_pending,
                maxTotalLots=t_total,
            ),
        )

        merged_map = self._apply_sl_gate_overrides(merged_map, desk_json)
        app_active = normalize_instrument(self.get_instrument())
        mirror = merged_map[app_active]

        def _content(item: TradingInstrumentRiskLimits) -> dict[str, Any]:
            return item.model_dump(
                by_alias=True,
                exclude={"revision", *SL_GATE_OVERRIDE_FIELDS},  # stored in desk_json
            )

        with self.transaction() as conn:
            for sym, item in merged_map.items():
                prev = cur_limits.instruments.get(sym)
                rev = prev.revision if prev is not None else 1
                if prev is None or _content(prev) != _content(item):
                    rev += 1
                merged_map[sym] = item.model_copy(update={"revision": rev})
                conn.execute(
                    """
                    INSERT INTO instrument_risk_limits (
                        instrument, max_lot_per_trade, max_spread_price, max_spread_cost_usd,
                        max_entry_drift_price, max_chase_price, min_room_to_target_price,
                        allow_pending_orders, max_total_lots, revision, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(instrument) DO UPDATE SET
                        max_lot_per_trade = excluded.max_lot_per_trade,
                        max_spread_price = excluded.max_spread_price,
                        max_spread_cost_usd = excluded.max_spread_cost_usd,
                        max_entry_drift_price = excluded.max_entry_drift_price,
                        max_chase_price = excluded.max_chase_price,
                        min_room_to_target_price = excluded.min_room_to_target_price,
                        allow_pending_orders = excluded.allow_pending_orders,
                        max_total_lots = excluded.max_total_lots,
                        revision = excluded.revision,
                        updated_at = excluded.updated_at
                    """,
                    (
                        sym,
                        item.max_lot_per_trade,
                        item.max_spread_price,
                        item.max_spread_cost_usd,
                        item.max_entry_drift_price,
                        item.max_chase_price,
                        item.min_room_to_target_price,
                        1 if item.allow_pending_orders else 0,
                        item.max_total_lots,
                        rev,
                        now_iso,
                    ),
                )
            conn.execute(
                """
                UPDATE risk_limits
                SET require_stop_loss = 1,
                    max_lot_per_trade = ?,
                    max_open_positions = ?,
                    max_daily_loss_usd = ?,
                    max_quote_age_ms = ?,
                    max_spread_limit_usd = ?,
                    max_risk_per_trade_usd = ?,
                    max_risk_pct_of_equity = ?,
                    max_entry_drift_usd = ?,
                    pro_deviation_factor = ?,
                    desk_json = ?,
                    revision = revision + 1,
                    updated_at = ?
                WHERE id = 1
                """,
                (
                    mirror.max_lot_per_trade,
                    max_open_positions,
                    max_daily_loss_usd,
                    max_quote_age_ms,
                    mirror.max_spread_price,
                    risk_val,
                    pct_val,
                    mirror.max_entry_drift_price,
                    pro_dev,
                    desk_json,
                    now_iso,
                ),
            )
            new_rev_row = conn.execute("SELECT revision FROM risk_limits WHERE id = 1").fetchone()
            result = TradingRiskLimits(
                requireStopLoss=True,
                maxLotPerTrade=merged_map[target].max_lot_per_trade,
                maxOpenPositions=max_open_positions,
                maxDailyLossUsd=max_daily_loss_usd,
                maxQuoteAgeMs=max_quote_age_ms,
                maxSpreadUsd=merged_map[target].max_spread_price,
                maxRiskPerTradeUsd=risk_val,
                maxRiskPctOfEquity=pct_val,
                maxEntryDriftUsd=merged_map[target].max_entry_drift_price,
                activeInstrument=target,
                maxSpreadPrice=merged_map[target].max_spread_price,
                maxSpreadCostUsd=merged_map[target].max_spread_cost_usd,
                maxEntryDriftPrice=merged_map[target].max_entry_drift_price,
                maxChasePrice=merged_map[target].max_chase_price,
                minRoomToTargetPrice=merged_map[target].min_room_to_target_price,
                allowPendingOrders=merged_map[target].allow_pending_orders,
                maxTotalLots=merged_map[target].max_total_lots,
                proDeviationFactor=pro_dev,
                instruments=merged_map,
                revision=int(new_rev_row["revision"]) if new_rev_row is not None else 1,
                **desk_kwargs_from_json(desk_json),
            )
            version, _ = describe_risk_limits(result, target)
            result = result.model_copy(update={"risk_limits_version": version})
            self._append_audit_in_tx(
                conn,
                "trading.risk_limits.updated",
                result.model_dump(by_alias=True),
            )
        return result

    # -- demo_profile helpers ------------------------------------------------

    def get_demo_profile_row(self) -> dict[str, Any]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM demo_profile WHERE id = 1").fetchone()
            return dict(row)

    def get_demo_profile(self) -> TradingDemoProfile:
        row = self.get_demo_profile_row()
        return TradingDemoProfile(
            initialBalance=fmt_money(
                parse_decimal(row["initial_balance"]) * parse_decimal(row["account_units_per_usd"])
            ),
            accountType=row["account_type"],
            currency=row["currency"],
            accountUnitsPerUsd=row["account_units_per_usd"],
            leverage=int(row["leverage"]),
            contractSize=row["contract_size"],
            commissionPerLotSide=row["commission_per_lot_side"],
            swapFree=bool(row["swap_free"]),
            swapLongPerLot=row["swap_long_per_lot"],
            swapShortPerLot=row["swap_short_per_lot"],
            marginCallLevelPct=row["margin_call_level_pct"],
            stopOutLevelPct=row["stop_out_level_pct"],
            revision=int(row["revision"]),
            updatedAt=row["updated_at"],
        )

    def bump_demo_balance_optimistic(
        self,
        conn: sqlite3.Connection,
        *,
        expected_revision: int,
        new_balance: Decimal,
    ) -> int:
        """Atomically update demo balance only if revision matches (optimistic concurrency)."""
        now_iso = utc_now().isoformat()
        cur = conn.execute(
            """
            UPDATE demo_profile
            SET balance = ?, revision = revision + 1, updated_at = ?
            WHERE id = 1 AND revision = ?
            """,
            (fmt_ledger_money(new_balance), now_iso, expected_revision),
        )
        if cur.rowcount != 1:
            raise OptimisticConcurrencyError(
                f"Demo ledger revision conflict (expected_revision={expected_revision})"
            )
        return expected_revision + 1

    # -- pending_actions (crash-safe broker marker) --------------------------

    def record_pending_action(
        self,
        *,
        client_request_id: str,
        mode: TradingMode,
        action_type: str,
        instrument: str,
        side: str | None = None,
        volume: str | None = None,
        operation_id: str | None = None,
        risk_limits_version: str | None = None,
        risk_limits_snapshot: Mapping[str, Any] | None = None,
    ) -> None:
        now_iso = utc_now().isoformat()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO pending_actions (
                    client_request_id, operation_id, mode, action_type, instrument,
                    side, volume, status, created_at, resolved_at,
                    risk_limits_version, risk_limits_snapshot
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'submitted', ?, NULL, ?, ?)
                """,
                (
                    client_request_id,
                    operation_id,
                    mode,
                    action_type,
                    instrument,
                    side,
                    volume,
                    now_iso,
                    risk_limits_version,
                    (
                        json.dumps(dict(risk_limits_snapshot), sort_keys=True, default=str)
                        if risk_limits_snapshot is not None
                        else None
                    ),
                ),
            )
            self._stamp_account_key(conn, "pending_actions", "client_request_id", client_request_id)

    def mark_pending_action_accepted(
        self,
        client_request_id: str,
        *,
        operation_id: str | None = None,
    ) -> None:
        """Record async HTTP 202 Accepted operation_id while keeping action unresolved."""
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE pending_actions
                SET status = 'accepted',
                    operation_id = COALESCE(?, operation_id),
                    resolved_at = NULL
                WHERE client_request_id = ? AND status IN ('submitted', 'accepted')
                """,
                (operation_id, client_request_id),
            )

    def resolve_pending_action(
        self,
        client_request_id: str,
        *,
        status: str,
        operation_id: str | None = None,
    ) -> None:
        now_iso = utc_now().isoformat()
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE pending_actions
                SET status = ?, operation_id = COALESCE(?, operation_id), resolved_at = ?
                WHERE client_request_id = ?
                """,
                (status, operation_id, now_iso, client_request_id),
            )

    def list_unresolved_pending_actions(self, mode: TradingMode = "real") -> list[dict[str, Any]]:
        with self.connect() as conn:
            scope, scope_args = self._scope_sql()
            rows = conn.execute(
                "SELECT * FROM pending_actions "  # noqa: S608 - internal table/column identifiers only
                f"WHERE mode = ? AND status IN ('submitted', 'accepted') AND {scope}",
                (mode, *scope_args),
            ).fetchall()
            return [dict(r) for r in rows]

    # -- hash-chained audit ledger -------------------------------------------

    def _load_audit_records(self, conn: sqlite3.Connection) -> list[AuditRecord]:
        rows = conn.execute(
            "SELECT seq, event_type, timestamp, payload_json, prev_record_hash, record_hash "
            "FROM audit_ledger ORDER BY seq ASC"
        ).fetchall()
        return [
            AuditRecord(
                seq=int(r["seq"]),
                event_type=str(r["event_type"]),
                timestamp=str(r["timestamp"]),
                payload=json.loads(r["payload_json"]),
                prev_record_hash=str(r["prev_record_hash"]),
                record_hash=str(r["record_hash"]),
            )
            for r in rows
        ]

    def _append_audit_in_tx(
        self,
        conn: sqlite3.Connection,
        event_type: str,
        payload: Mapping[str, Any],
    ) -> AuditRecord:
        state_row = conn.execute(
            "SELECT needs_full_verify FROM _audit_state WHERE id = 1"
        ).fetchone()
        needs_full = state_row is None or bool(state_row["needs_full_verify"])

        if needs_full:
            existing = self._load_audit_records(conn)
            check = verify_records(existing)
            if not check.valid:
                raise LedgerCorruptionError(
                    f"Refusing to extend corrupted audit chain: {check.reason}"
                )
            conn.execute(
                "INSERT OR REPLACE INTO _audit_state (id, needs_full_verify) VALUES (1, 0)"
            )
            seq = len(existing) + 1
            prev_hash = existing[-1].record_hash if existing else GENESIS_PREV_HASH
        else:
            count_row = conn.execute("SELECT COUNT(*) AS cnt FROM audit_ledger").fetchone()
            total_cnt = int(count_row["cnt"]) if count_row else 0
            tip = conn.execute(
                "SELECT seq, event_type, timestamp, payload_json, prev_record_hash, record_hash "
                "FROM audit_ledger ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            if tip is None:
                if total_cnt != 0:
                    raise LedgerCorruptionError("Audit ledger count/tip mismatch")
                seq = 1
                prev_hash = GENESIS_PREV_HASH
            else:
                tip_seq = int(tip["seq"])
                if tip_seq != total_cnt:
                    raise LedgerCorruptionError(
                        "Refusing to extend corrupted audit chain: "
                        f"sequence_gap ({tip_seq}!={total_cnt})"
                    )
                expected_tip_hash = compute_record_hash(
                    seq=tip_seq,
                    prev_record_hash=str(tip["prev_record_hash"]),
                    event_type=str(tip["event_type"]),
                    timestamp=str(tip["timestamp"]),
                    payload=json.loads(tip["payload_json"]),
                )
                if str(tip["record_hash"]) != expected_tip_hash:
                    raise LedgerCorruptionError(
                        "Refusing to extend corrupted audit chain: "
                        f"record_hash_mismatch at seq={tip_seq}"
                    )
                seq = tip_seq + 1
                prev_hash = str(tip["record_hash"])

        ts = utc_now().isoformat()
        payload_dict = dict(payload)
        rec_hash = compute_record_hash(
            seq=seq,
            prev_record_hash=prev_hash,
            event_type=event_type,
            timestamp=ts,
            payload=payload_dict,
        )
        conn.execute(
            """
            INSERT INTO audit_ledger (
                seq, event_type, timestamp, payload_json, prev_record_hash, record_hash
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (seq, event_type, ts, json.dumps(payload_dict, sort_keys=True), prev_hash, rec_hash),
        )
        rec = AuditRecord(
            seq=seq,
            event_type=event_type,
            timestamp=ts,
            payload=payload_dict,
            prev_record_hash=prev_hash,
            record_hash=rec_hash,
        )
        staged = self._staged_audits.get(id(conn))
        if staged is not None:
            staged.append(rec)
        elif self.audit_jsonl_path is not None:
            append_jsonl_record(self.audit_jsonl_path, rec)
        return rec

    def append_audit(self, event_type: str, payload: Mapping[str, Any]) -> AuditRecord:
        with self.transaction() as conn:
            return self._append_audit_in_tx(conn, event_type, payload)

    def verify_audit_chain(self) -> ChainVerificationResult:
        with self.connect() as conn:
            return verify_records(self._load_audit_records(conn))

    def list_audit_records(self) -> list[AuditRecord]:
        with self.connect() as conn:
            return self._load_audit_records(conn)

    # -- AI Autopilot (Always-On) --------------------------------------------

    @staticmethod
    def _row_to_autopilot_config(row: sqlite3.Row) -> TradingAutopilotConfig:
        keys = set(row.keys())
        days_default = [0, 1, 2, 3, 4, 5, 6]
        if "schedule_days_json" in keys and row["schedule_days_json"]:
            try:
                parsed_days = json.loads(str(row["schedule_days_json"]))
                if isinstance(parsed_days, list):
                    days_val = [int(d) for d in parsed_days]
                else:
                    days_val = days_default
            except Exception:
                days_val = days_default
        else:
            days_val = days_default
        return TradingAutopilotConfig(
            enabled=bool(row["enabled"]),
            intervalSeconds=int(row["interval_seconds"]),
            activePositionIntervalSeconds=(
                int(row["active_position_interval_seconds"])
                if "active_position_interval_seconds" in keys
                else 180
            ),
            alignToCandleClose=(
                bool(row["align_to_candle_close"]) if "align_to_candle_close" in keys else True
            ),
            fastProfitGuard=(
                bool(row["fast_profit_guard"]) if "fast_profit_guard" in keys else False
            ),
            autoExecutePlans=(
                bool(row["auto_execute_plans"]) if "auto_execute_plans" in keys else False
            ),
            armedPlanTtlMinutes=(
                min(120, max(1, int(row["armed_plan_ttl_minutes"] or 20)))
                if "armed_plan_ttl_minutes" in keys
                else 20
            ),
            allowOpenPosition=bool(row["allow_open_position"]),
            allowModifySltp=bool(row["allow_modify_sltp"]),
            allowClosePosition=bool(row["allow_close_position"]),
            adaptiveLotSizing=(
                bool(row["adaptive_lot_sizing"]) if "adaptive_lot_sizing" in keys else False
            ),
            allowPendingOrders=bool(row["allow_pending_orders"]),
            strategyPrompt=clean_owner_note(str(row["strategy_prompt"] or "")),
            scheduleEnabled=(
                bool(row["schedule_enabled"]) if "schedule_enabled" in keys else False
            ),
            scheduleStartTime=(
                str(row["schedule_start_time"] or "08:00")
                if "schedule_start_time" in keys
                else "08:00"
            ),
            scheduleEndTime=(
                str(row["schedule_end_time"] or "22:00")
                if "schedule_end_time" in keys
                else "22:00"
            ),
            scheduleDays=days_val,
            scheduleTimezone=(
                str(row["schedule_timezone"] or "Asia/Jakarta")
                if "schedule_timezone" in keys
                else "Asia/Jakarta"
            ),
        )

    @staticmethod
    def _row_to_autopilot_log(row: sqlite3.Row) -> TradingAutopilotLogItem:
        keys = set(row.keys())
        try:
            actions = json.loads(row["actions_json"] or "[]")
            if not isinstance(actions, list):
                actions = []
        except Exception:
            actions = []
        try:
            receipts = [str(x) for x in json.loads(row["receipts_json"] or "[]")]
        except Exception:
            receipts = []
        try:
            raw_pv = row["plan_visuals_json"] if "plan_visuals_json" in keys else "[]"
            plan_visuals = json.loads(raw_pv or "[]")
            if not isinstance(plan_visuals, list):
                plan_visuals = []
        except Exception:
            plan_visuals = []
        raw_lat = row["latency_ms"] if "latency_ms" in keys else None
        return TradingAutopilotLogItem(
            id=str(row["id"]),
            cycleNumber=int(row["cycle_number"]),
            sessionId=row["session_id"] if "session_id" in keys else None,
            mode=row["mode"],
            engineType=row["engine_type"] if "engine_type" in keys else None,
            modelName=row["model_name"] if "model_name" in keys else None,
            providerLabel=str(row["provider_label"]),
            status=row["status"],
            latencyMs=int(raw_lat) if raw_lat is not None else None,
            errorCategory=row["error_category"],
            quotaResetAt=row["quota_reset_at"],
            retryAt=row["retry_at"],
            priceBid=row["price_bid"],
            priceAsk=row["price_ask"],
            analysis=str(row["analysis"]),
            actions=actions,
            receipts=receipts,
            planVisuals=plan_visuals,
            createdAt=row["created_at"],
        )

    def get_autopilot_config(self) -> TradingAutopilotConfig:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM autopilot_config WHERE id = 1").fetchone()
            return self._row_to_autopilot_config(row)

    def reset_analysis_session(self, mode: str) -> dict[str, str]:
        """Start fresh analysis session: clear AI memory & plans without wiping Live Chat."""
        now_iso = utc_now().isoformat()
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO trading_view_resets (mode, section, started_at) "
                "VALUES (?, 'analysis', ?) "
                "ON CONFLICT(mode, section) DO UPDATE SET started_at = excluded.started_at",
                (mode, now_iso),
            )
            conn.execute(
                "UPDATE autopilot_config "
                "SET last_error = NULL, updated_at = ? "
                "WHERE id = 1",
                (now_iso,),
            )
        return {"mode": mode, "resetAt": now_iso}

    def list_autopilot_logs(
        self,
        *,
        limit: int = 50,
        respect_analysis_reset: bool = True,
        for_analysis: bool | None = None,
        mode: str | None = None,
    ) -> list[TradingAutopilotLogItem]:
        use_analysis = respect_analysis_reset if for_analysis is None else bool(for_analysis)
        safe_limit = max(1, min(int(limit), 200))
        section = "analysis" if use_analysis else "chat"
        scope, scope_args = self._scope_sql("autopilot_logs")
        with self.connect() as conn:
            if mode is not None:
                rows = conn.execute(
                    f"""
                    SELECT * FROM autopilot_logs
                    WHERE created_at > COALESCE(
                        (SELECT MAX(started_at) FROM trading_view_resets r
                         WHERE r.mode = autopilot_logs.mode AND r.section = ?), ''
                    )
                      AND mode = ? AND {scope}
                    ORDER BY created_at DESC, rowid DESC LIMIT ?
                    """,  # noqa: S608 - internal table/column identifiers only
                    (section, mode, *scope_args, safe_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"""
                    SELECT * FROM autopilot_logs
                    WHERE created_at > COALESCE(
                        (SELECT MAX(started_at) FROM trading_view_resets r
                         WHERE r.mode = autopilot_logs.mode AND r.section = ?), ''
                    ) AND {scope}
                    ORDER BY created_at DESC, rowid DESC LIMIT ?
                    """,  # noqa: S608 - internal table/column identifiers only
                    (section, *scope_args, safe_limit),
                ).fetchall()
        return [self._row_to_autopilot_log(r) for r in rows]

    def get_autopilot_state(
        self,
        *,
        running: bool = False,
        halt_active_override: bool | None = None,
        active_guard_mode: bool = False,
        effective_interval_seconds: int | None = None,
        current_activity: str | None = None,
        log_limit: int = 50,
        daily_loss_usd: str = "0.00",
        daily_loss_limit_reached: bool = False,
    ) -> TradingAutopilotState:
        safe_limit = max(1, min(int(log_limit), 100))
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM autopilot_config WHERE id = 1").fetchone()
            app = conn.execute("SELECT halt_active FROM app_state WHERE id = 1").fetchone()
            analysis_resets = {
                str(r["mode"]): str(r["started_at"])
                for r in conn.execute(
                    "SELECT mode, started_at FROM trading_view_resets WHERE section = 'analysis'"
                ).fetchall()
            }
            scope, scope_args = self._scope_sql("autopilot_logs")
            log_rows = conn.execute(
                "SELECT * FROM autopilot_logs "  # noqa: S608 - internal table/column identifiers only
                "WHERE created_at > COALESCE("
                "(SELECT MAX(started_at) FROM trading_view_resets r "
                "WHERE r.mode = autopilot_logs.mode AND r.section = 'chat'), ''"
                f") AND {scope} "
                "ORDER BY created_at DESC, rowid DESC LIMIT ?",  # noqa: S608 - internal table/column identifiers only
                (*scope_args, safe_limit),
            ).fetchall()
        cfg = self._row_to_autopilot_config(row)
        halt_active = (
            halt_active_override if halt_active_override is not None else bool(app["halt_active"])
        )
        eff_interval = (
            effective_interval_seconds
            if effective_interval_seconds is not None
            else cfg.interval_seconds
        )
        last_cycle_raw = row["last_cycle_at"]
        last_cycle_dt = datetime.fromisoformat(last_cycle_raw) if last_cycle_raw else None
        next_cycle_dt: datetime | None = None
        if cfg.enabled and not halt_active:
            base = last_cycle_dt or utc_now()
            next_cycle_dt = base + timedelta(seconds=eff_interval)
        wind_down = str(row["wind_down_reason"]) if row["wind_down_reason"] else None
        phase = "off" if not cfg.enabled else ("winding_down" if wind_down else "active")
        recent_logs: list[TradingAutopilotLogItem] = []
        for r in log_rows:
            item = self._row_to_autopilot_log(r)
            analysis_cut = analysis_resets.get(str(r["mode"]))
            if analysis_cut and str(r["created_at"]) <= analysis_cut and item.plan_visuals:
                item = item.model_copy(update={"plan_visuals": []})
            recent_logs.append(item)
        return TradingAutopilotState(
            config=cfg,
            phase=phase,
            windDownReason=wind_down,
            dailyLossUsd=daily_loss_usd,
            dailyLossLimitReached=daily_loss_limit_reached,
            running=running,
            haltActive=halt_active,
            activeGuardMode=active_guard_mode,
            effectiveIntervalSeconds=eff_interval,
            currentActivity=current_activity,
            cyclesCount=int(row["cycles_count"]),
            actionsExecutedCount=int(row["actions_executed_count"]),
            lastCycleAt=last_cycle_dt,
            nextCycleAt=next_cycle_dt,
            lastStatus=row["last_status"],
            lastSummary=row["last_summary"],
            lastError=row["last_error"],
            recentLogs=recent_logs,
        )

    def update_autopilot_config(
        self,
        req: TradingAutopilotUpdateRequest,
        *,
        audit_event: str = "trading.autopilot.config_updated",
    ) -> TradingAutopilotConfig:
        cur = self.get_autopilot_config()

        def pick(new: Any, old: Any) -> Any:
            return new if new is not None else old

        merged = TradingAutopilotConfig(
            enabled=pick(req.enabled, cur.enabled),
            intervalSeconds=pick(req.interval_seconds, cur.interval_seconds),
            activePositionIntervalSeconds=pick(
                req.active_position_interval_seconds, cur.active_position_interval_seconds
            ),
            alignToCandleClose=pick(req.align_to_candle_close, cur.align_to_candle_close),
            fastProfitGuard=pick(req.fast_profit_guard, cur.fast_profit_guard),
            autoExecutePlans=pick(req.auto_execute_plans, cur.auto_execute_plans),
            armedPlanTtlMinutes=pick(req.armed_plan_ttl_minutes, cur.armed_plan_ttl_minutes),
            allowOpenPosition=pick(req.allow_open_position, cur.allow_open_position),
            allowModifySltp=pick(req.allow_modify_sltp, cur.allow_modify_sltp),
            allowClosePosition=pick(req.allow_close_position, cur.allow_close_position),
            allowPendingOrders=pick(req.allow_pending_orders, cur.allow_pending_orders),
            adaptiveLotSizing=pick(req.adaptive_lot_sizing, cur.adaptive_lot_sizing),
            strategyPrompt=clean_owner_note(pick(req.strategy_prompt, cur.strategy_prompt)),
            scheduleEnabled=pick(req.schedule_enabled, cur.schedule_enabled),
            scheduleStartTime=pick(req.schedule_start_time, cur.schedule_start_time),
            scheduleEndTime=pick(req.schedule_end_time, cur.schedule_end_time),
            scheduleDays=pick(req.schedule_days, cur.schedule_days),
            scheduleTimezone=pick(req.schedule_timezone, cur.schedule_timezone),
        )
        now_iso = utc_now().isoformat()
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE autopilot_config
                SET enabled = ?,
                    interval_seconds = ?,
                    active_position_interval_seconds = ?,
                    align_to_candle_close = ?,
                    fast_profit_guard = ?,
                    auto_execute_plans = ?,
                    armed_plan_ttl_minutes = ?,
                    allow_open_position = ?,
                    allow_modify_sltp = ?,
                    allow_close_position = ?,
                    allow_pending_orders = ?,
                    adaptive_lot_sizing = ?,
                    strategy_prompt = ?,
                    schedule_enabled = ?,
                    schedule_start_time = ?,
                    schedule_end_time = ?,
                    schedule_days_json = ?,
                    schedule_timezone = ?,
                    updated_at = ?
                WHERE id = 1
                """,
                (
                    1 if merged.enabled else 0,
                    merged.interval_seconds,
                    merged.active_position_interval_seconds,
                    1 if merged.align_to_candle_close else 0,
                    1 if merged.fast_profit_guard else 0,
                    1 if merged.auto_execute_plans else 0,
                    merged.armed_plan_ttl_minutes,
                    1 if merged.allow_open_position else 0,
                    1 if merged.allow_modify_sltp else 0,
                    1 if merged.allow_close_position else 0,
                    1 if merged.allow_pending_orders else 0,
                    1 if merged.adaptive_lot_sizing else 0,
                    merged.strategy_prompt,
                    1 if merged.schedule_enabled else 0,
                    merged.schedule_start_time,
                    merged.schedule_end_time,
                    json.dumps(merged.schedule_days),
                    merged.schedule_timezone,
                    now_iso,
                ),
            )
            self._append_audit_in_tx(
                conn,
                audit_event,
                merged.model_dump(mode="json", by_alias=True),
            )
        return merged

    def get_autopilot_schedule_runtime(self) -> tuple[str | None, bool]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT schedule_suppressed_window_key, schedule_override_outside "
                "FROM autopilot_config WHERE id = 1"
            ).fetchone()
        if row is None:
            return None, False
        keys = set(row.keys())
        suppressed = (
            str(row["schedule_suppressed_window_key"])
            if "schedule_suppressed_window_key" in keys and row["schedule_suppressed_window_key"]
            else None
        )
        override_outside = (
            bool(row["schedule_override_outside"])
            if "schedule_override_outside" in keys
            else False
        )
        return suppressed, override_outside

    def set_autopilot_schedule_runtime(
        self,
        *,
        suppressed_window_key: str | None,
        override_outside: bool,
    ) -> None:
        now_iso = utc_now().isoformat()
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE autopilot_config
                SET schedule_suppressed_window_key = ?,
                    schedule_override_outside = ?,
                    updated_at = ?
                WHERE id = 1
                """,
                (suppressed_window_key, 1 if override_outside else 0, now_iso),
            )

    def set_autopilot_schedule_enabled(self, enabled: bool, *, reason: str) -> None:
        now_iso = utc_now().isoformat()
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE autopilot_config
                SET schedule_enabled = ?,
                    schedule_suppressed_window_key = NULL,
                    schedule_override_outside = 0,
                    updated_at = ?
                WHERE id = 1
                """,
                (1 if enabled else 0, now_iso),
            )
            self._append_audit_in_tx(
                conn,
                "trading.autopilot.schedule_updated",
                {"scheduleEnabled": enabled, "reason": reason},
            )

    def get_wind_down_reason(self) -> str | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT wind_down_reason FROM autopilot_config WHERE id = 1"
            ).fetchone()
        return str(row["wind_down_reason"]) if row and row["wind_down_reason"] else None

    def set_autopilot_enabled(
        self,
        enabled: bool,
        *,
        reason: str = "manual",
        wind_down_reason: str | None = None,
    ) -> None:
        """Persist the single Autopilot switch.

        ``enabled`` = the loop is alive (survives restarts). ``wind_down_reason`` marks the
        no-new-entries drain phase (user pressed OFF, or daily loss cap hit) while positions
        are still open.
        """
        now_iso = utc_now().isoformat()
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE autopilot_config
                SET enabled = ?,
                    wind_down_reason = ?,
                    last_status = CASE WHEN ? = 0 THEN 'idle' ELSE last_status END,
                    updated_at = ?
                WHERE id = 1
                """,
                (
                    1 if enabled else 0,
                    wind_down_reason if enabled else None,
                    1 if enabled else 0,
                    now_iso,
                ),
            )
            if not enabled:
                conn.execute(
                    """
                    UPDATE autopilot_sessions
                    SET ended_at = ?, end_reason = COALESCE(end_reason, ?), status = 'ended'
                    WHERE status = 'active'
                    """,
                    (now_iso, reason),
                )
            self._append_audit_in_tx(
                conn,
                "trading.autopilot.started"
                if enabled and not wind_down_reason
                else ("trading.autopilot.winding_down" if enabled else "trading.autopilot.stopped"),
                {"enabled": enabled, "reason": reason, "windDownReason": wind_down_reason},
            )

    def start_autopilot_session(
        self,
        mode: str,
        engine_type: str = "unknown",
        model_name: str | None = None,
        provider_label: str | None = None,
    ) -> str:
        session_id = str(uuid.uuid4())
        now_iso = utc_now().isoformat()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO autopilot_sessions (
                    id, mode, engine_type, model_name, provider_label,
                    started_at, ended_at, end_reason, status
                ) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, 'active')
                """,
                (
                    session_id,
                    mode,
                    (engine_type or "unknown").strip() or "unknown",
                    self._opt_str(model_name),
                    self._opt_str(provider_label),
                    now_iso,
                ),
            )
            self._stamp_account_key(conn, "autopilot_sessions", "id", session_id)
        return session_id

    def update_autopilot_session_meta(
        self,
        session_id: str,
        *,
        engine_type: str | None = None,
        model_name: str | None = None,
        provider_label: str | None = None,
    ) -> None:
        if not session_id:
            return
        et = self._opt_str(engine_type)
        mn = self._opt_str(model_name)
        pl = self._opt_str(provider_label)
        if et is None and mn is None and pl is None:
            return
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE autopilot_sessions
                SET engine_type = COALESCE(?, engine_type),
                    model_name = COALESCE(?, model_name),
                    provider_label = COALESCE(?, provider_label)
                WHERE id = ?
                """,
                (et, mn, pl, session_id),
            )

    def end_autopilot_session(self, session_id: str, *, end_reason: str = "user_off") -> None:
        if not session_id:
            return
        now_iso = utc_now().isoformat()
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE autopilot_sessions
                SET ended_at = ?, end_reason = ?, status = 'ended'
                WHERE id = ? AND status = 'active'
                """,
                (now_iso, end_reason, session_id),
            )

    def get_active_autopilot_session_id(self, mode: str) -> str | None:
        with self.connect() as conn:
            scope, scope_args = self._scope_sql()
            row = conn.execute(
                "SELECT id FROM autopilot_sessions WHERE mode = ? AND status = 'active' "  # noqa: S608 - internal table/column identifiers only
                f"AND {scope} ORDER BY started_at DESC, rowid DESC LIMIT 1",
                (mode, *scope_args),
            ).fetchone()
        return str(row["id"]) if row else None

    def latest_autopilot_ai_attempt(self) -> TradingAutopilotLogItem | None:
        with self.connect() as conn:
            scope, scope_args = self._scope_sql()
            row = conn.execute(
                "SELECT * FROM autopilot_logs WHERE (error_category IS NOT NULL "  # noqa: S608 - internal table/column identifiers only
                "OR (status = 'ok' AND engine_type IN ('cli','hermes','ai-bridge','custom'))) "
                f"AND {scope} ORDER BY created_at DESC, rowid DESC LIMIT 1",
                scope_args,
            ).fetchone()
        return self._row_to_autopilot_log(row) if row is not None else None

    def record_autopilot_cycle(
        self,
        *,
        mode: TradingMode,
        provider_label: str,
        status: AutopilotCycleStatus,
        price_bid: str | None,
        price_ask: str | None,
        analysis: str,
        actions: list[dict[str, object]],
        receipts: list[str],
        plan_visuals: list[dict[str, object]] | None = None,
        public_details: PublicCycleDetails | None = None,
        error: str | None = None,
        increment_cycle: bool = True,
        update_cycle_meta: bool = True,
        now: datetime | None = None,
        log_id: str | None = None,
        session_id: str | None = None,
        engine_type: str | None = None,
        model_name: str | None = None,
        latency_ms: int | None = None,
        error_category: str | None = None,
        quota_reset_at: datetime | None = None,
        retry_at: datetime | None = None,
        instrument: str | None = None,
    ) -> TradingAutopilotLogItem:
        ts = now or utc_now()
        now_iso = ts.isoformat()
        log_id = log_id or f"ap-{uuid.uuid4().hex[:12]}"
        executed_inc = len(receipts)
        summary = analysis[:280] if analysis else (error or "")
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT cycles_count, actions_executed_count FROM autopilot_config WHERE id = 1"
            ).fetchone()
            cycle_inc = 1 if (increment_cycle and update_cycle_meta) else 0
            next_cycle = int(row["cycles_count"]) + cycle_inc
            if update_cycle_meta:
                next_actions = int(row["actions_executed_count"]) + executed_inc
                conn.execute(
                    """
                    UPDATE autopilot_config
                    SET cycles_count = ?,
                        actions_executed_count = ?,
                        last_cycle_at = ?,
                        last_status = ?,
                        last_summary = ?,
                        last_error = ?,
                        updated_at = ?
                    WHERE id = 1
                    """,
                    (next_cycle, next_actions, now_iso, status, summary, error, now_iso),
                )
            conn.execute(
                """
                INSERT INTO autopilot_logs (
                    id, cycle_number, session_id, mode, engine_type, model_name,
                    provider_label, status, latency_ms, price_bid, price_ask,
                    analysis, actions_json, receipts_json, plan_visuals_json,
                    public_details_json, created_at, error_category, quota_reset_at, retry_at,
                    instrument
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    log_id,
                    next_cycle,
                    self._opt_str(session_id),
                    mode,
                    self._opt_str(engine_type),
                    self._opt_str(model_name),
                    provider_label,
                    status,
                    int(latency_ms) if latency_ms is not None else None,
                    price_bid,
                    price_ask,
                    analysis,
                    json.dumps(actions, ensure_ascii=False),
                    json.dumps(receipts, ensure_ascii=False),
                    json.dumps(plan_visuals or [], ensure_ascii=False),
                    public_details.model_dump_json() if public_details is not None else None,
                    now_iso,
                    error_category,
                    quota_reset_at.isoformat() if quota_reset_at is not None else None,
                    retry_at.isoformat() if retry_at is not None else None,
                    normalize_instrument(instrument)
                    if is_supported_instrument(instrument)
                    else None,
                ),
            )
            self._stamp_account_key(conn, "autopilot_logs", "id", log_id)
            saved = conn.execute(
                "SELECT * FROM autopilot_logs WHERE id = ?",
                (log_id,),
            ).fetchone()
        return self._row_to_autopilot_log(saved)

    # -- trade_journal & audit queries ---------------------------------------

    @staticmethod
    def _opt_float(val: Any) -> float | None:
        if val is None or isinstance(val, bool):
            return None
        try:
            num = float(str(val).strip())
        except (ValueError, TypeError):
            return None
        return num if num == num and abs(num) != float("inf") else None

    @staticmethod
    def _opt_str(val: Any) -> str | None:
        if val is None:
            return None
        s = str(val).strip()
        return s if s else None

    @staticmethod
    def _parse_iso_dt(raw: str | None) -> datetime | None:
        if not raw:
            return None
        s = raw.strip()
        if not s:
            return None
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)

    @classmethod
    def _parse_date_bound(cls, raw: str | None, *, end_of_day: bool) -> datetime | None:
        if not raw:
            return None
        s = raw.strip()
        if not s:
            return None
        if len(s) == 10 and s[4] == "-" and s[7] == "-":
            try:
                d = date.fromisoformat(s)
            except ValueError:
                return None
            # Date-only filters are WIB calendar days (same cutoff as daily loss and KPIs).
            start, end = wib_day_bounds_utc(d)
            return end - timedelta(microseconds=1) if end_of_day else start
        return cls._parse_iso_dt(s)

    @classmethod
    def _in_date_bounds(
        cls,
        ts_raw: str | None,
        from_dt: datetime | None,
        to_dt: datetime | None,
    ) -> bool:
        if from_dt is None and to_dt is None:
            return True
        dt = cls._parse_iso_dt(ts_raw)
        if dt is None:
            return False
        if from_dt is not None and dt < from_dt:
            return False
        return not (to_dt is not None and dt > to_dt)

    @staticmethod
    def _row_to_trade_journal_dict(r: sqlite3.Row) -> dict[str, Any]:
        keys = set(r.keys())
        try:
            loaded_tags = json.loads(r["mistake_tags_json"] or "[]")
            mistake_tags = (
                [str(t) for t in loaded_tags] if isinstance(loaded_tags, list) else []
            )
        except json.JSONDecodeError:
            mistake_tags = []
        return {
            "id": str(r["id"]),
            "mode": str(r["mode"]),
            "sessionId": r["session_id"] if "session_id" in keys else None,
            "engineType": r["engine_type"] if "engine_type" in keys else None,
            "modelName": r["model_name"] if "model_name" in keys else None,
            "providerLabel": r["provider_label"] if "provider_label" in keys else None,
            "cycleLogId": r["cycle_log_id"] if "cycle_log_id" in keys else None,
            "positionId": r["position_id"],
            "dealId": r["deal_id"],
            "instrument": str(r["instrument"]),
            "side": str(r["side"]),
            "volume": str(r["volume"]),
            "entryPrice": r["entry_price"],
            "exitPrice": r["exit_price"],
            "stopLoss": r["stop_loss"],
            "takeProfit": r["take_profit"],
            "pnlUsd": round(float(r["pnl_usd"]), 2),
            "outcome": str(r["outcome"]),
            "closeKind": str(r["close_kind"]),
            "exitReason": r["exit_reason"] if "exit_reason" in keys else None,
            "entrySource": r["entry_source"],
            "strategyTag": r["strategy_tag"],
            "planKind": r["plan_kind"],
            "sessionName": str(r["session_name"]),
            "m5Trend": r["m5_trend"],
            "rvol": r["rvol"],
            "spreadUsd": r["spread_usd"],
            "atr14": r["atr14"],
            "maxFavorableUsd": r["max_favorable_usd"],
            "durationSec": r["duration_sec"],
            "mistakeTags": mistake_tags,
            "lesson": str(r["lesson"] or ""),
            "openedAt": r["opened_at"],
            "closedAt": str(r["closed_at"]),
            "createdAt": str(r["created_at"]),
        }

    def record_trade_journal_entry(self, entry: Mapping[str, Any]) -> bool:
        """Persist a closed trade diagnosis idempotently (INSERT OR IGNORE on unique id)."""
        from app.bot.journal import classify_session

        def pick(*keys: str) -> Any:
            for k in keys:
                if k in entry and entry[k] is not None:
                    return entry[k]
            return None

        now_iso = utc_now().isoformat()
        mode = str(pick("mode") or "demo_sim")
        deal_id = self._opt_str(pick("deal_id", "dealId"))
        entry_id = self._opt_str(pick("id")) or (
            f"{mode}:{deal_id}" if deal_id else f"tj-{uuid.uuid4().hex[:12]}"
        )
        pnl_val = self._opt_float(pick("pnl_usd", "pnlUsd"))
        pnl_usd = round(pnl_val if pnl_val is not None else 0.0, 2)
        outcome = self._opt_str(pick("outcome"))
        if outcome not in ("win", "loss", "breakeven"):
            outcome = "win" if pnl_usd > 0.05 else ("loss" if pnl_usd < -0.05 else "breakeven")

        opened_at = self._opt_str(pick("opened_at", "openedAt"))
        closed_at = self._opt_str(pick("closed_at", "closedAt")) or now_iso
        created_at = self._opt_str(pick("created_at", "createdAt")) or now_iso
        session_name = self._opt_str(pick("session_name", "sessionName")) or classify_session(
            opened_at or closed_at
        )

        raw_tags_json = pick("mistake_tags_json", "mistakeTagsJson")
        raw_tags = pick("mistake_tags", "mistakeTags")
        if isinstance(raw_tags_json, str):
            mistake_tags_json = raw_tags_json
        elif isinstance(raw_tags, list):
            mistake_tags_json = json.dumps([str(t) for t in raw_tags], ensure_ascii=False)
        else:
            mistake_tags_json = "[]"

        with self.transaction() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO trade_journal (
                    id, mode, session_id, engine_type, model_name, provider_label, cycle_log_id,
                    position_id, deal_id, instrument, side, volume,
                    entry_price, exit_price, stop_loss, take_profit,
                    pnl_usd, outcome, close_kind, entry_source, strategy_tag,
                    plan_kind, session_name, m5_trend, rvol, spread_usd, atr14,
                    max_favorable_usd, duration_sec, mistake_tags_json, lesson,
                    opened_at, closed_at, created_at, exit_reason
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?
                )
                """,
                (
                    entry_id,
                    mode,
                    self._opt_str(pick("session_id", "sessionId")),
                    self._opt_str(pick("engine_type", "engineType")),
                    self._opt_str(pick("model_name", "modelName")),
                    self._opt_str(pick("provider_label", "providerLabel")),
                    self._opt_str(pick("cycle_log_id", "cycleLogId")),
                    self._opt_str(pick("position_id", "positionId")),
                    deal_id,
                    str(pick("instrument") or "XAUUSD"),
                    str(pick("side") or ""),
                    str(pick("volume") or "0.01"),
                    self._opt_str(pick("entry_price", "entryPrice")),
                    self._opt_str(pick("exit_price", "exitPrice")),
                    self._opt_str(pick("stop_loss", "stopLoss")),
                    self._opt_str(pick("take_profit", "takeProfit")),
                    pnl_usd,
                    outcome,
                    str(pick("close_kind", "closeKind") or "close"),
                    self._opt_str(pick("entry_source", "entrySource")),
                    self._opt_str(pick("strategy_tag", "strategyTag")),
                    self._opt_str(pick("plan_kind", "planKind")),
                    session_name,
                    self._opt_str(pick("m5_trend", "m5Trend")),
                    self._opt_float(pick("rvol")),
                    self._opt_float(pick("spread_usd", "spreadUsd")),
                    self._opt_float(pick("atr14")),
                    self._opt_float(pick("max_favorable_usd", "maxFavorableUsd")),
                    self._opt_float(pick("duration_sec", "durationSec")),
                    mistake_tags_json,
                    str(pick("lesson") or ""),
                    opened_at,
                    closed_at,
                    created_at,
                    self._opt_str(pick("exit_reason", "exitReason")),
                ),
            )
            if cur.rowcount > 0:
                self._stamp_account_key(conn, "trade_journal", "id", entry_id)
            return cur.rowcount > 0

    def list_trade_journal(self, mode: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 500))
        scope, scope_args = self._scope_sql()
        with self.connect() as conn:
            if mode is not None:
                rows = conn.execute(
                    f"SELECT * FROM trade_journal WHERE mode = ? AND {scope} "  # noqa: S608 - internal table/column identifiers only
                    "ORDER BY closed_at DESC, created_at DESC LIMIT ?",
                    (mode, *scope_args, safe_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT * FROM trade_journal WHERE {scope} "  # noqa: S608 - internal table/column identifiers only
                    "ORDER BY closed_at DESC, created_at DESC LIMIT ?",
                    (*scope_args, safe_limit),
                ).fetchall()
        return [self._row_to_trade_journal_dict(r) for r in rows]

    def record_autopilot_token_usage(
        self,
        session_id: str,
        usage: dict[str, int | None],
        *,
        engine_type: str | None = None,
        model_name: str | None = None,
    ) -> None:
        total = usage.get("total")
        with self.transaction() as conn:
            conn.execute(
                """INSERT INTO autopilot_session_tokens VALUES (?, 1, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    calls = calls + 1,
                    reported_calls = reported_calls + excluded.reported_calls,
                    input_tokens = CASE WHEN excluded.input_tokens IS NULL THEN input_tokens
                        ELSE COALESCE(input_tokens, 0) + excluded.input_tokens END,
                    output_tokens = CASE WHEN excluded.output_tokens IS NULL THEN output_tokens
                        ELSE COALESCE(output_tokens, 0) + excluded.output_tokens END,
                    total_tokens = CASE WHEN excluded.total_tokens IS NULL THEN total_tokens
                        ELSE COALESCE(total_tokens, 0) + excluded.total_tokens END""",
                (
                    session_id,
                    int(total is not None),
                    usage.get("input"),
                    usage.get("output"),
                    total,
                ),
            )

            if engine_type and model_name:
                conn.execute(
                    """INSERT INTO autopilot_session_model_tokens VALUES (?, ?, ?, 1, ?, ?, ?, ?)
                    ON CONFLICT(session_id, engine_type, model_name) DO UPDATE SET
                        calls = calls + 1,
                        reported_calls = reported_calls + excluded.reported_calls,
                        input_tokens = CASE WHEN excluded.input_tokens IS NULL THEN input_tokens
                            ELSE COALESCE(input_tokens, 0) + excluded.input_tokens END,
                        output_tokens = CASE WHEN excluded.output_tokens IS NULL THEN output_tokens
                            ELSE COALESCE(output_tokens, 0) + excluded.output_tokens END,
                        total_tokens = CASE WHEN excluded.total_tokens IS NULL THEN total_tokens
                            ELSE COALESCE(total_tokens, 0) + excluded.total_tokens END""",
                    (
                        session_id, engine_type, model_name, int(total is not None),
                        usage.get("input"), usage.get("output"), total,
                    ),
                )

    def list_autopilot_model_token_usage(
        self, *, mode: str | None, session_id: str | None,
        date_from: str | None, date_to: str | None,
    ) -> list[dict[str, Any]]:
        start = self._parse_date_bound(date_from, end_of_day=False)
        end = self._parse_date_bound(date_to, end_of_day=True)
        start_iso = start.isoformat() if start else None
        end_iso = end.isoformat() if end else None
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT c.engine_type AS engineType, c.model_name AS modelName,
                          SUM(c.calls) AS calls, SUM(c.reported_calls) AS reportedCalls,
                          SUM(c.input_tokens) AS inputTokens, SUM(c.output_tokens) AS outputTokens,
                          SUM(c.total_tokens) AS totalTokens
                   FROM autopilot_session_model_tokens c
                   JOIN autopilot_sessions s ON s.id = c.session_id
                   WHERE (? IS NULL OR s.mode = ?) AND (? IS NULL OR s.id = ?)
                     AND (? = '' OR s.mode <> 'real' OR s.account_key = ?)
                     AND (? IS NULL OR julianday(s.started_at) >= julianday(?))
                     AND (? IS NULL OR julianday(s.started_at) <= julianday(?))
                   GROUP BY c.engine_type, c.model_name""",
                (
                    mode, mode, session_id, session_id,
                    self.active_account_key, self.active_account_key,
                    start_iso, start_iso, end_iso, end_iso,
                ),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_autopilot_sessions(
        self,
        *,
        mode: str | None = None,
        session_id: str | None = None,
        engine_type: str | None = None,
        model_name: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 1000))
        from_dt = self._parse_date_bound(date_from, end_of_day=False)
        to_dt = self._parse_date_bound(date_to, end_of_day=True)
        clauses: list[str] = []
        params: list[Any] = []
        if mode:
            clauses.append("mode = ?")
            params.append(mode)
        if session_id:
            clauses.append("id = ?")
            params.append(session_id)
        if engine_type:
            clauses.append("engine_type = ?")
            params.append(engine_type)
        if model_name:
            clauses.append("model_name = ?")
            params.append(model_name)
        scope, scope_args = self._scope_sql("s")
        clauses.append(scope)
        params.extend(scope_args)
        sql = """
            SELECT s.*, t.calls, t.reported_calls, t.input_tokens, t.output_tokens, t.total_tokens
            FROM autopilot_sessions s LEFT JOIN autopilot_session_tokens t ON t.session_id = s.id
        """
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY started_at DESC, s.rowid DESC"
        if from_dt is None and to_dt is None:
            sql += " LIMIT ?"
            params.append(safe_limit)
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            if not self._in_date_bounds(r["started_at"], from_dt, to_dt):
                continue
            out.append(
                {
                    "id": str(r["id"]),
                    "mode": str(r["mode"]),
                    "engineType": str(r["engine_type"]),
                    "modelName": r["model_name"],
                    "providerLabel": r["provider_label"],
                    "startedAt": str(r["started_at"]),
                    "endedAt": r["ended_at"],
                    "endReason": r["end_reason"],
                    "tokenUsage": {
                        "calls": r["calls"],
                        "reportedCalls": r["reported_calls"],
                        "inputTokens": r["input_tokens"],
                        "outputTokens": r["output_tokens"],
                        "totalTokens": r["total_tokens"],
                    } if r["calls"] is not None else None,
                    "status": str(r["status"]),
                }
            )
            if len(out) >= safe_limit:
                break
        return out

    def export_autopilot_session_logs(
        self, session_id: str, after: int, through: int | None
    ) -> dict[str, Any] | None:
        sessions = self.list_autopilot_sessions(session_id=session_id, limit=1)
        if not sessions:
            return None
        with self.connect() as conn:
            conn.execute("BEGIN")
            if through is None:
                through = conn.execute(
                    "SELECT COALESCE(MAX(rowid), 0) FROM autopilot_logs WHERE session_id = ?",
                    (session_id,),
                ).fetchone()[0]
            rows = conn.execute(
                "SELECT rowid AS cursor, * FROM autopilot_logs "
                "WHERE session_id = ? AND rowid > ? AND rowid <= ? ORDER BY rowid LIMIT 51",
                (session_id, after, through),
            ).fetchall()

        logs = []
        size = 0
        for row in rows[:50]:
            log = self._row_to_autopilot_log(row)
            # Keep pages comfortably below the Gateway JSON response cap.
            size += len(log.model_dump_json(by_alias=True).encode())
            if logs and size > 2 << 20:
                break
            logs.append(log)
        return {
            "session": sessions[0],
            "logs": logs,
            "through": through,
            "nextAfter": rows[len(logs) - 1]["cursor"] if len(rows) > len(logs) else None,
        }

    def query_audit_cycles(
        self,
        *,
        mode: str | None = None,
        session_id: str | None = None,
        engine_type: str | None = None,
        model_name: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 5000))
        from_dt = self._parse_date_bound(date_from, end_of_day=False)
        to_dt = self._parse_date_bound(date_to, end_of_day=True)
        clauses: list[str] = []
        params: list[Any] = []
        if mode:
            clauses.append("mode = ?")
            params.append(mode)
        if session_id:
            clauses.append("session_id = ?")
            params.append(session_id)
        if engine_type:
            clauses.append("engine_type = ?")
            params.append(engine_type)
        if model_name:
            clauses.append("model_name = ?")
            params.append(model_name)
        scope, scope_args = self._scope_sql()
        clauses.append(scope)
        params.extend(scope_args)
        sql = "SELECT * FROM autopilot_logs"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_at DESC, rowid DESC"
        if from_dt is None and to_dt is None:
            sql += " LIMIT ?"
            params.append(safe_limit)
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            if not self._in_date_bounds(r["created_at"], from_dt, to_dt):
                continue
            item = self._row_to_autopilot_log(r)
            out.append(item.model_dump(mode="json", by_alias=True))
            if len(out) >= safe_limit:
                break
        return out

    def query_audit_trades(
        self,
        *,
        mode: str | None = None,
        session_id: str | None = None,
        engine_type: str | None = None,
        model_name: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 5000))
        from_dt = self._parse_date_bound(date_from, end_of_day=False)
        to_dt = self._parse_date_bound(date_to, end_of_day=True)
        clauses: list[str] = []
        params: list[Any] = []
        if mode:
            clauses.append("mode = ?")
            params.append(mode)
        if session_id:
            clauses.append("session_id = ?")
            params.append(session_id)
        if engine_type:
            clauses.append("engine_type = ?")
            params.append(engine_type)
        if model_name:
            clauses.append("model_name = ?")
            params.append(model_name)
        scope, scope_args = self._scope_sql()
        clauses.append(scope)
        params.extend(scope_args)
        sql = "SELECT * FROM trade_journal"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY closed_at DESC, created_at DESC, rowid DESC"
        if from_dt is None and to_dt is None:
            sql += " LIMIT ?"
            params.append(safe_limit)
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            if not self._in_date_bounds(r["closed_at"], from_dt, to_dt):
                continue
            out.append(self._row_to_trade_journal_dict(r))
            if len(out) >= safe_limit:
                break
        return out

    def list_audit_filter_options(self, mode: str | None = None) -> tuple[list[str], list[str]]:
        """Return sorted distinct (availableModels, availableEngines) for audit UI filters."""
        models: set[str] = set()
        engines: set[str] = set()
        queries = (
            (
                "SELECT DISTINCT engine_type, model_name FROM autopilot_sessions WHERE mode = ?",
                "SELECT DISTINCT engine_type, model_name FROM autopilot_sessions",
            ),
            (
                "SELECT DISTINCT engine_type, model_name FROM autopilot_logs WHERE mode = ?",
                "SELECT DISTINCT engine_type, model_name FROM autopilot_logs",
            ),
            (
                "SELECT DISTINCT engine_type, model_name FROM trade_journal WHERE mode = ?",
                "SELECT DISTINCT engine_type, model_name FROM trade_journal",
            ),
            (
                "SELECT DISTINCT c.engine_type, c.model_name FROM autopilot_session_model_tokens c "
                "JOIN autopilot_sessions s ON s.id = c.session_id WHERE s.mode = ?",
                "SELECT DISTINCT engine_type, model_name FROM autopilot_session_model_tokens",
            ),
        )
        with self.connect() as conn:
            for sql_mode, sql_all in queries:
                rows = (
                    conn.execute(sql_mode, (mode,)).fetchall()
                    if mode
                    else conn.execute(sql_all).fetchall()
                )
                for r in rows:
                    et = self._opt_str(r["engine_type"])
                    mn = self._opt_str(r["model_name"])
                    if et and et not in ("unknown", "system"):
                        engines.add(et)
                    if mn:
                        models.add(mn)
        return sorted(models), sorted(engines)
