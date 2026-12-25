"""Season archive and Reset Desk ("Mulai Season Baru").

A reset archives the previous season (autopilot logs, trade journal, self-audits, playbook,
research and the performance summary) into ``season_archive`` as a downloadable JSON blob,
clears the live AI working memory, and locks a new ``desk_baselines`` row (season_id + 1,
baseline timestamp = now, baseline balance = live equity). KPIs, win rate, equity curve and the
history list then only cover trades after that timestamp.

Market data (``market_candles`` / ``market_snapshots``) lives in ``market.db`` and is never
opened here, so a reset can not touch it.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import sqlite3
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from app.domain import fmt_money, parse_decimal, utc_now
from app.ledger.origins import origin_matches_filter
from app.ledger.pairing import CLOSE_KINDS
from app.ledger.performance import DEFAULT_SEASON_ID, ensure_schema, save_baseline

if TYPE_CHECKING:
    from app.runtime import TradingRuntime

logger = logging.getLogger(__name__)
ZERO = Decimal(0)
MAX_ARCHIVED_LOG_ROWS = 20000

SCHEMA = """
CREATE TABLE IF NOT EXISTS season_archive (
    id TEXT PRIMARY KEY,
    account_key TEXT NOT NULL,
    season_id INTEGER NOT NULL,
    next_season_id INTEGER NOT NULL,
    note TEXT,
    created_at TEXT NOT NULL,
    summary_json TEXT NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_season_archive_acc ON season_archive(account_key, created_at DESC);
"""

# Tables archived (when present) and the subset cleared by a reset.
_ARCHIVE_TABLES: tuple[tuple[str, str], ...] = (
    ("autopilotLogs", "autopilot_logs"),
    ("tradeJournal", "trade_journal"),
    ("selfAudits", "self_audits"),
    ("sessionPlaybook", "session_playbook"),
    ("researchJournals", "research_journals"),
    ("hypotheses", "hypotheses"),
)
RESET_ACTIONS: tuple[str, ...] = (
    "autopilot_logs",
    "trade_journal",
    "self_audits",
    "session_playbook_deactivated",
    "loss_streak",
    "analysis_memory",
)


def current_season_id(store: Any, account_key: str) -> int:
    ensure_schema(store)
    with store.connect() as conn:
        row = conn.execute(
            "SELECT MAX(season_id) AS s FROM desk_baselines WHERE account_key = ?",
            (account_key,),
        ).fetchone()
    return int(row["s"]) if row is not None and row["s"] is not None else DEFAULT_SEASON_ID


def current_baseline_timestamp(store: Any, account_key: str) -> datetime | None:
    """Baseline timestamp of the latest season, only when a reset created season > 1."""
    season = current_season_id(store, account_key)
    if season <= DEFAULT_SEASON_ID:
        return None
    from app.ledger.performance import get_baseline

    base = get_baseline(store, account_key, season)
    return base.timestamp if base is not None else None


def _money(raw: Any) -> Decimal:
    try:
        return parse_decimal(str(raw)) if raw not in (None, "") else ZERO
    except ValueError:
        return ZERO


def build_origin_kpis(
    deals: Sequence[Any], origins: Mapping[str, str], flt: str
) -> dict[str, Any]:
    """Win rate and PnL over closing deals whose position origin matches ``flt``."""
    closes = []
    for d in deals:
        if d.kind not in CLOSE_KINDS:
            continue
        origin = origins.get(str(d.position_id)) if d.position_id else None
        if origin_matches_filter(origin or "EXTERNAL", flt):
            closes.append(d)
    closes.sort(key=lambda d: d.timestamp)
    wins = losses = 0
    gross_win = gross_loss = cum = ZERO
    series: list[dict[str, str]] = []
    for d in closes:
        net = _money(d.net_pnl)
        cum += net
        if net > ZERO:
            wins += 1
            gross_win += net
        elif net < ZERO:
            losses += 1
            gross_loss += -net
        series.append({"timestamp": d.timestamp.isoformat(), "cumulativeNetPnl": fmt_money(cum)})
    total = wins + losses
    return {
        "origin": flt,
        "trades": len(closes),
        "wins": wins,
        "losses": losses,
        "winRatePct": fmt_money(Decimal(wins) / Decimal(total) * 100) if total else "0.00",
        "realizedPnl": fmt_money(cum),
        "profitFactor": fmt_money(gross_win / gross_loss) if gross_loss > ZERO else None,
        "cumulativeNetPnl": series,
    }


def ensure_archive_schema(store: Any) -> None:
    with store.connect() as conn:
        conn.executescript(SCHEMA)


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
        ).fetchone()
        is not None
    )


# Tables whose rows carry ``mode`` and ``account_key``: a reset only touches the active scope.
_MODE_SCOPED_TABLES: frozenset[str] = frozenset({"autopilot_logs", "trade_journal"})
# Research tables carry the research account key (``app.research.wiring.research_account_key``).
_RESEARCH_SCOPED_TABLES: frozenset[str] = frozenset(
    {"self_audits", "session_playbook", "research_journals", "hypotheses"}
)


def _scope_where(
    table: str, mode: str, account_key: str, research_key: str | None = None
) -> tuple[str, tuple[Any, ...]]:
    """Row filter for one reset: real mode only its own account, demo only non-real rows.

    Research tables are filtered by the research account key of the active account, so a reset
    on account A never archives or clears research data of account B.
    """
    if table in _RESEARCH_SCOPED_TABLES:
        return "account_key = ?", (research_key or "",)
    if table not in _MODE_SCOPED_TABLES:
        return "1 = 1", ()
    if mode == "real":
        if account_key:
            return "mode = 'real' AND account_key = ?", (account_key,)
        return "mode = 'real'", ()
    return "mode <> 'real'", ()


def _dump(
    conn: sqlite3.Connection,
    table: str,
    limit: int | None = None,
    where: tuple[str, tuple[Any, ...]] = ("1 = 1", ()),
) -> list[dict[str, Any]]:
    if not _table_exists(conn, table):
        return []
    sql = f"SELECT * FROM {table} WHERE {where[0]}"  # noqa: S608 - fixed internal table names
    if limit is not None:
        sql += f" ORDER BY rowid DESC LIMIT {int(limit)}"
    return [dict(r) for r in conn.execute(sql, where[1]).fetchall()]


def list_archives(store: Any, account_key: str | None = None) -> list[dict[str, Any]]:
    ensure_archive_schema(store)
    sql = (
        "SELECT id, account_key, season_id, next_season_id, note, created_at, summary_json, "
        "length(payload_json) AS size_bytes FROM season_archive"
    )
    args: tuple[Any, ...] = ()
    if account_key:
        sql += " WHERE account_key = ?"
        args = (account_key,)
    sql += " ORDER BY created_at DESC"
    with store.connect() as conn:
        rows = conn.execute(sql, args).fetchall()
    out = []
    for r in rows:
        try:
            summary = json.loads(r["summary_json"])
        except json.JSONDecodeError:
            summary = {}
        out.append(
            {
                "id": r["id"],
                "accountKey": r["account_key"],
                "seasonId": r["season_id"],
                "nextSeasonId": r["next_season_id"],
                "note": r["note"] or "",
                "createdAt": r["created_at"],
                "sizeBytes": r["size_bytes"],
                "summary": summary,
            }
        )
    return out


def get_archive_payload(store: Any, archive_id: str) -> dict[str, Any] | None:
    ensure_archive_schema(store)
    with store.connect() as conn:
        row = conn.execute(
            "SELECT payload_json FROM season_archive WHERE id = ?", (archive_id,)
        ).fetchone()
    return json.loads(row["payload_json"]) if row is not None else None


def archive_to_csv(payload: Mapping[str, Any]) -> str:
    """Trade journal rows of the archived season as CSV (logs stay in the JSON download)."""
    rows = list(payload.get("tradeJournal") or [])
    cols: list[str] = []
    for row in rows:
        for key in row:
            if key not in cols:
                cols.append(key)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(cols or ["id"])
    for row in rows:
        writer.writerow(["" if row.get(c) is None else row.get(c) for c in cols])
    return buf.getvalue()


async def reset_season(
    rt: TradingRuntime, *, clear_local_tx_cache: bool = False, note: str | None = None
) -> dict[str, Any]:
    """Archive the current season, clear AI working memory and lock the next baseline."""
    store = rt.store
    adapter = rt.active_adapter()
    mode = adapter.mode
    account = await adapter.get_account(rt.market_data.latest_tick)
    account_key = rt.season_account_key(account)
    from app.research.wiring import research_account_key

    research_key = research_account_key(rt)
    prev_season = current_season_id(store, account_key)
    next_season = prev_season + 1

    try:
        summary = await rt.performance_summary()
    except Exception as exc:  # no baseline yet / broker down: archive without KPIs
        summary = {"error": str(exc)}

    now = utc_now()
    archive_id = uuid.uuid4().hex
    ensure_archive_schema(store)
    ensure_schema(store)
    cleared: dict[str, int] = {}
    with store.transaction() as conn:
        payload: dict[str, Any] = {
            "archiveId": archive_id,
            "accountKey": account_key,
            "mode": mode,
            "seasonId": prev_season,
            "nextSeasonId": next_season,
            "note": note or "",
            "archivedAt": now.isoformat(),
            "performanceSummary": summary,
        }
        for label, table in _ARCHIVE_TABLES:
            payload[label] = _dump(
                conn,
                table,
                MAX_ARCHIVED_LOG_ROWS if table == "autopilot_logs" else None,
                _scope_where(table, mode, store.active_account_key, research_key),
            )
        kpis = summary.get("kpis") if isinstance(summary, dict) else None
        brief = {
            "periodStartAt": summary.get("periodStartAt") if isinstance(summary, dict) else None,
            "tradingPnl": summary.get("tradingPnl") if isinstance(summary, dict) else None,
            "portfolioGrowthPct": summary.get("portfolioGrowthPct")
            if isinstance(summary, dict)
            else None,
            "trueMaxDrawdownPct": summary.get("trueMaxDrawdownPct")
            if isinstance(summary, dict)
            else None,
            "trades": kpis.get("trades") if isinstance(kpis, dict) else None,
            "winRatePct": kpis.get("winRatePct") if isinstance(kpis, dict) else None,
            "counts": {label: len(payload[label]) for label, _ in _ARCHIVE_TABLES},
        }
        conn.execute(
            "INSERT INTO season_archive (id, account_key, season_id, next_season_id, note, "
            "created_at, summary_json, payload_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                archive_id,
                account_key,
                prev_season,
                next_season,
                note or "",
                now.isoformat(),
                json.dumps(brief, default=str),
                json.dumps(payload, default=str),
            ),
        )
        for table in ("autopilot_logs", "trade_journal", "self_audits"):
            if _table_exists(conn, table):
                w_sql, w_args = _scope_where(
                    table, mode, store.active_account_key, research_key
                )
                cleared[table] = conn.execute(
                    f"DELETE FROM {table} WHERE {w_sql}", w_args  # noqa: S608 - fixed names
                ).rowcount
        if _table_exists(conn, "session_playbook"):
            cleared["session_playbook_deactivated"] = conn.execute(
                "UPDATE session_playbook SET active = 0 WHERE active = 1 AND account_key = ?",
                (research_key,),
            ).rowcount
        if clear_local_tx_cache:
            if _table_exists(conn, "chart_activity"):
                cleared["chart_activity"] = conn.execute(
                    "DELETE FROM chart_activity WHERE mode = ?", (mode,)
                ).rowcount
            if _table_exists(conn, "pending_actions"):
                cleared["pending_actions"] = conn.execute(
                    "DELETE FROM pending_actions WHERE mode = ? AND status <> 'pending'", (mode,)
                ).rowcount
        store._append_audit_in_tx(
            conn,
            "trading.season.reset",
            {
                "accountKey": account_key,
                "fromSeason": prev_season,
                "toSeason": next_season,
                "archiveId": archive_id,
                "clearLocalTxCache": clear_local_tx_cache,
                "cleared": cleared,
            },
        )

    # AI working memory (armed plans, locked plans, analysis reset marker) and loss streak.
    try:
        rt.autopilot.reset_analysis()
    except Exception as exc:  # best effort: the DB state above is already authoritative
        logger.warning("Season reset: autopilot analysis reset skipped: %s", exc)
    streak_reset = False
    hook = getattr(rt, "reset_loss_streaks", None)
    if callable(hook):
        streak_reset = bool(hook())

    baseline_balance = _money(account.equity)
    if baseline_balance <= ZERO:
        baseline_balance = _money(account.balance)
    baseline = save_baseline(
        store,
        account_key=account_key,
        balance=baseline_balance,
        timestamp=utc_now(),
        source="season_reset",
        season_id=next_season,
    )
    return {
        "archiveId": archive_id,
        "previousSeasonId": prev_season,
        "seasonId": next_season,
        "baselineTimestamp": baseline.timestamp.isoformat(),
        "baselineBalance": fmt_money(baseline.balance),
        "cleared": cleared,
        "lossStreakReset": streak_reset,
        "marketDataTouched": False,
        "archived": brief["counts"],
    }
