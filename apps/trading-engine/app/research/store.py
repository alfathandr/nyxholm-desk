"""SQLite persistence for research journals, hypotheses, self audits and the session playbook."""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import UTC, datetime
from typing import Any

HYPOTHESIS_STATUSES: tuple[str, ...] = (
    "OBSERVATION",
    "CANDIDATE",
    "BACKTESTED",
    "PROPOSED_TO_USER",
    "ACTIVE_PLAYBOOK",
    "RETIRED",
)
AUDIT_CLASSES: tuple[str, ...] = ("MARKET_NOISE", "REGIME_MISMATCH", "EXECUTION_ERROR")

SCHEMA = """
CREATE TABLE IF NOT EXISTS research_journals (
    id TEXT PRIMARY KEY,
    account_key TEXT NOT NULL,
    wib_date TEXT NOT NULL,
    generated_at TEXT NOT NULL,
    model TEXT NOT NULL,
    effort TEXT,
    session_map TEXT NOT NULL,
    summary_md TEXT NOT NULL,
    raw TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'auto'
);
CREATE INDEX IF NOT EXISTS idx_research_journals_acc_date
    ON research_journals(account_key, wib_date);
CREATE TABLE IF NOT EXISTS hypotheses (
    id TEXT PRIMARY KEY,
    account_key TEXT NOT NULL,
    title TEXT NOT NULL,
    conditions TEXT NOT NULL,
    trigger TEXT NOT NULL,
    invalidation TEXT NOT NULL,
    expected_target TEXT NOT NULL,
    status TEXT NOT NULL,
    first_seen_wib TEXT NOT NULL,
    last_seen_wib TEXT NOT NULL,
    stats TEXT NOT NULL,
    history TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hypotheses_acc ON hypotheses(account_key, status);
CREATE TABLE IF NOT EXISTS self_audits (
    id TEXT PRIMARY KEY,
    account_key TEXT NOT NULL,
    ts TEXT NOT NULL,
    trigger TEXT NOT NULL,
    classification TEXT NOT NULL,
    diagnostic TEXT NOT NULL,
    ai_summary TEXT NOT NULL,
    playbook_correction TEXT,
    expires_at_wib TEXT
);
CREATE INDEX IF NOT EXISTS idx_self_audits_acc_ts ON self_audits(account_key, ts);
CREATE TABLE IF NOT EXISTS session_playbook (
    id TEXT PRIMARY KEY,
    account_key TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    rule_md TEXT NOT NULL,
    source TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_session_playbook_acc ON session_playbook(account_key, active);
"""


def iso(ts: datetime) -> str:
    return ts.astimezone(UTC).isoformat()


def _loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except ValueError:
        return default


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


class ResearchStore:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    # journals
    def save_journal(
        self,
        *,
        account_key: str,
        wib_date: str,
        generated_at: datetime,
        model: str,
        effort: str | None,
        session_map: dict[str, Any],
        summary_md: str,
        raw: dict[str, Any],
        source: str,
    ) -> dict[str, Any]:
        """One journal per account and WIB day: regenerating replaces the previous row."""
        self.conn.execute(
            "DELETE FROM research_journals WHERE account_key=? AND wib_date=?",
            (account_key, wib_date),
        )
        jid = uuid.uuid4().hex
        self.conn.execute(
            "INSERT INTO research_journals VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                jid,
                account_key,
                wib_date,
                iso(generated_at),
                model,
                effort,
                _dumps(session_map),
                summary_md,
                _dumps(raw),
                source,
            ),
        )
        self.conn.commit()
        return self.get_journal(account_key, wib_date) or {}

    @staticmethod
    def _journal(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "accountKey": row["account_key"],
            "wibDate": row["wib_date"],
            "generatedAt": row["generated_at"],
            "model": row["model"],
            "effort": row["effort"],
            "sessionMap": _loads(row["session_map"], {}),
            "summaryMd": row["summary_md"],
            "raw": _loads(row["raw"], {}),
            "source": row["source"],
        }

    def get_journal(self, account_key: str, wib_date: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM research_journals WHERE account_key=? AND wib_date=?",
            (account_key, wib_date),
        ).fetchone()
        return self._journal(row) if row else None

    def list_journals(
        self, account_key: str, date_from: str | None = None, date_to: str | None = None
    ) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM research_journals WHERE account_key=? "
            "AND (? IS NULL OR wib_date>=?) AND (? IS NULL OR wib_date<=?) "
            "ORDER BY wib_date DESC",
            (account_key, date_from, date_from, date_to, date_to),
        ).fetchall()
        return [self._journal(r) for r in rows]

    # hypotheses
    @staticmethod
    def _hyp(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "accountKey": row["account_key"],
            "title": row["title"],
            "conditions": _loads(row["conditions"], []),
            "trigger": row["trigger"],
            "invalidation": row["invalidation"],
            "expectedTarget": row["expected_target"],
            "status": row["status"],
            "firstSeenWib": row["first_seen_wib"],
            "lastSeenWib": row["last_seen_wib"],
            "stats": _loads(row["stats"], {}),
            "history": _loads(row["history"], []),
        }

    def insert_hypothesis(self, h: dict[str, Any]) -> dict[str, Any]:
        self.conn.execute(
            "INSERT INTO hypotheses VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                h["id"],
                h["accountKey"],
                h["title"],
                _dumps(h["conditions"]),
                h["trigger"],
                h["invalidation"],
                h["expectedTarget"],
                h["status"],
                h["firstSeenWib"],
                h["lastSeenWib"],
                _dumps(h["stats"]),
                _dumps(h["history"]),
            ),
        )
        self.conn.commit()
        return h

    def update_hypothesis(self, h: dict[str, Any]) -> dict[str, Any]:
        self.conn.execute(
            "UPDATE hypotheses SET title=?, conditions=?, trigger=?, invalidation=?, "
            "expected_target=?, status=?, last_seen_wib=?, stats=?, history=? WHERE id=?",
            (
                h["title"],
                _dumps(h["conditions"]),
                h["trigger"],
                h["invalidation"],
                h["expectedTarget"],
                h["status"],
                h["lastSeenWib"],
                _dumps(h["stats"]),
                _dumps(h["history"]),
                h["id"],
            ),
        )
        self.conn.commit()
        return h

    def get_hypothesis(self, hyp_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM hypotheses WHERE id=?", (hyp_id,)).fetchone()
        return self._hyp(row) if row else None

    def list_hypotheses(self, account_key: str, status: str | None = None) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM hypotheses WHERE account_key=? AND (? IS NULL OR status=?) "
            "ORDER BY last_seen_wib DESC, first_seen_wib DESC",
            (account_key, status, status),
        ).fetchall()
        return [self._hyp(r) for r in rows]

    # self audits
    def insert_self_audit(
        self,
        *,
        account_key: str,
        ts: datetime,
        trigger: str,
        classification: str,
        diagnostic: dict[str, Any],
        ai_summary: str,
        playbook_correction: str | None,
        expires_at_wib: str | None,
    ) -> dict[str, Any]:
        if classification not in AUDIT_CLASSES:
            raise ValueError(f"klasifikasi tidak dikenal: {classification}")
        aid = uuid.uuid4().hex
        self.conn.execute(
            "INSERT INTO self_audits VALUES (?,?,?,?,?,?,?,?,?)",
            (
                aid,
                account_key,
                iso(ts),
                trigger,
                classification,
                _dumps(diagnostic),
                ai_summary,
                playbook_correction,
                expires_at_wib,
            ),
        )
        self.conn.commit()
        return {
            "id": aid,
            "accountKey": account_key,
            "ts": iso(ts),
            "trigger": trigger,
            "classification": classification,
            "diagnostic": diagnostic,
            "aiSummary": ai_summary,
            "playbookCorrection": playbook_correction,
            "expiresAtWib": expires_at_wib,
        }

    def list_self_audits(
        self, account_key: str, since: str | None = None, until: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM self_audits WHERE account_key=? AND (? IS NULL OR ts>=?) "
            "AND (? IS NULL OR ts<?) ORDER BY ts DESC LIMIT ?",
            (account_key, since, since, until, until, limit),
        ).fetchall()
        return [
            {
                "id": r["id"],
                "accountKey": r["account_key"],
                "ts": r["ts"],
                "trigger": r["trigger"],
                "classification": r["classification"],
                "diagnostic": _loads(r["diagnostic"], {}),
                "aiSummary": r["ai_summary"],
                "playbookCorrection": r["playbook_correction"],
                "expiresAtWib": r["expires_at_wib"],
            }
            for r in rows
        ]

    # playbook
    @staticmethod
    def _rule(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "accountKey": row["account_key"],
            "createdAt": row["created_at"],
            "expiresAt": row["expires_at"],
            "ruleMd": row["rule_md"],
            "source": row["source"],
            "active": bool(row["active"]),
        }

    def insert_rule(
        self,
        *,
        account_key: str,
        created_at: datetime,
        expires_at: datetime,
        rule_md: str,
        source: str,
    ) -> dict[str, Any]:
        rid = uuid.uuid4().hex
        self.conn.execute(
            "INSERT INTO session_playbook VALUES (?,?,?,?,?,?,1)",
            (rid, account_key, iso(created_at), iso(expires_at), rule_md, source),
        )
        self.conn.commit()
        row = self.conn.execute("SELECT * FROM session_playbook WHERE id=?", (rid,)).fetchone()
        return self._rule(row)

    def get_rule(self, rule_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM session_playbook WHERE id=?", (rule_id,)).fetchone()
        return self._rule(row) if row else None

    def deactivate_rule(self, rule_id: str) -> bool:
        cur = self.conn.execute(
            "UPDATE session_playbook SET active=0 WHERE id=? AND active=1", (rule_id,)
        )
        self.conn.commit()
        return cur.rowcount > 0

    def expire_rules(self, account_key: str, now: datetime) -> None:
        self.conn.execute(
            "UPDATE session_playbook SET active=0 "
            "WHERE account_key=? AND active=1 AND expires_at<=?",
            (account_key, iso(now)),
        )
        self.conn.commit()

    def active_rules(self, account_key: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM session_playbook WHERE account_key=? AND active=1 ORDER BY created_at",
            (account_key,),
        ).fetchall()
        return [self._rule(r) for r in rows]
