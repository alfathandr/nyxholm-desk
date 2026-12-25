"""Versioned strategy documents (General + Account Profile) and MCP change proposals.

General and Profile documents are separate records keyed by ``doc_key`` ("general" or
"profile:<profileKey>"). Every save appends a new version; the active document is the highest
version for its key. Saving General never touches a Profile record and vice versa.
"""

from __future__ import annotations

import sqlite3
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from app.domain import utc_now
from app.strategies.runtime_vars import PROFILE_KEYS, SEED_DIR

if TYPE_CHECKING:
    from app.ledger.store import TradingStore

StrategyScope = Literal["general", "profile"]
StrategySource = Literal["seed", "user", "mcp_proposal"]
ProposalStatus = Literal["pending", "accepted", "rejected"]

MAX_MARKDOWN_CHARS = 60_000
MAX_RATIONALE_CHARS = 4_000

SEED_FILES: dict[str, str] = {
    "general": "general/general-core.md",
    "profile:standard_cent": "profiles/exness-standard-cent.md",
    "profile:standard": "profiles/exness-standard.md",
    "profile:pro": "profiles/exness-pro.md",
    "profile:raw_spread": "profiles/exness-raw-spread.md",
    "profile:zero": "profiles/exness-zero.md",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS strategy_documents (
    id TEXT PRIMARY KEY,
    doc_key TEXT NOT NULL,
    scope TEXT NOT NULL CHECK (scope IN ('general', 'profile')),
    profile_key TEXT,
    title TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version >= 1),
    markdown TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    updated_by TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('seed', 'user', 'mcp_proposal')),
    UNIQUE (doc_key, version)
);
CREATE INDEX IF NOT EXISTS idx_strategy_documents_key
    ON strategy_documents(doc_key, version DESC);

CREATE TABLE IF NOT EXISTS strategy_proposals (
    id TEXT PRIMARY KEY,
    scope TEXT NOT NULL CHECK (scope IN ('general', 'profile')),
    profile_key TEXT,
    markdown TEXT NOT NULL,
    rationale TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'accepted', 'rejected')),
    base_version INTEGER,
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    resolved_by TEXT,
    accepted_version INTEGER
);
CREATE INDEX IF NOT EXISTS idx_strategy_proposals_created
    ON strategy_proposals(created_at DESC);
"""


class StrategyVersionConflict(RuntimeError):
    """expectedVersion does not match the active version."""

    def __init__(self, current_version: int) -> None:
        super().__init__(f"Versi dokumen sudah berubah (versi aktif {current_version}).")
        self.current_version = current_version


class StrategyNotFound(KeyError):
    pass


class ProposalNotPending(RuntimeError):
    pass


def doc_key_for(scope: str, profile_key: str | None) -> str:
    if scope == "general":
        if profile_key:
            raise ValueError("profileKey harus kosong untuk scope general.")
        return "general"
    if scope == "profile":
        key = (profile_key or "").strip()
        if key not in PROFILE_KEYS:
            raise ValueError(f"profileKey tidak dikenal: {key or '(kosong)'}.")
        return f"profile:{key}"
    raise ValueError(f"scope tidak dikenal: {scope}.")


def validate_markdown(markdown: str | None) -> str:
    text = (markdown or "").replace("\r\n", "\n").strip()
    if not text:
        raise ValueError("Markdown tidak boleh kosong.")
    if len(text) > MAX_MARKDOWN_CHARS:
        raise ValueError(f"Markdown terlalu panjang (maksimum {MAX_MARKDOWN_CHARS} karakter).")
    return text + "\n"


def title_from_markdown(markdown: str, fallback: str) -> str:
    for line in markdown.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            return stripped[2:].strip()[:200] or fallback
    return fallback


def _default_title(doc_key: str) -> str:
    if doc_key == "general":
        return "General Strategy"
    return f"Profile {doc_key.split(':', 1)[1]}"


@dataclass(frozen=True)
class StrategyDocument:
    id: str
    scope: str
    profile_key: str | None
    title: str
    version: int
    markdown: str
    updated_at: str
    updated_by: str
    source: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "scope": self.scope,
            "profileKey": self.profile_key,
            "title": self.title,
            "version": self.version,
            "markdown": self.markdown,
            "updatedAt": self.updated_at,
            "updatedBy": self.updated_by,
            "source": self.source,
        }


def _row_to_doc(row: sqlite3.Row) -> StrategyDocument:
    return StrategyDocument(
        id=str(row["id"]),
        scope=str(row["scope"]),
        profile_key=row["profile_key"],
        title=str(row["title"]),
        version=int(row["version"]),
        markdown=str(row["markdown"]),
        updated_at=str(row["updated_at"]),
        updated_by=str(row["updated_by"]),
        source=str(row["source"]),
    )


def _row_to_proposal(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "scope": str(row["scope"]),
        "profileKey": row["profile_key"],
        "markdown": str(row["markdown"]),
        "rationale": str(row["rationale"] or ""),
        "createdBy": str(row["created_by"]),
        "status": str(row["status"]),
        "baseVersion": row["base_version"],
        "createdAt": str(row["created_at"]),
        "resolvedAt": row["resolved_at"],
        "resolvedBy": row["resolved_by"],
        "acceptedVersion": row["accepted_version"],
    }


class StrategyStore:
    """SQLite-backed strategy documents sharing the trading engine database."""

    def __init__(self, store: TradingStore) -> None:
        self._store = store
        with self._store.connect() as conn:
            conn.executescript(SCHEMA)
        self.seed_from_files()

    # -- seeding ---------------------------------------------------------------

    def seed_from_files(self) -> list[str]:
        """Load seed files. Idempotent; never replaces a user or proposal version."""
        seeded: list[str] = []
        for doc_key, rel in SEED_FILES.items():
            path = SEED_DIR / rel
            try:
                markdown = validate_markdown(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            with self._store.transaction() as conn:
                latest = self._latest_row(conn, doc_key)
                if latest is not None and (
                    latest["source"] != "seed" or latest["markdown"] == markdown
                ):
                    continue
                self._insert_version(
                    conn,
                    doc_key=doc_key,
                    markdown=markdown,
                    title=title_from_markdown(markdown, _default_title(doc_key)),
                    updated_by="seed",
                    source="seed",
                    prev_version=int(latest["version"]) if latest is not None else 0,
                )
                seeded.append(doc_key)
        return seeded

    def sync_from_dir(
        self, root: Path, *, apply: bool, updated_by: str = "workspace-sync"
    ) -> list[dict[str, str]]:
        """Compare a strategy workspace (same layout as the seed) with the active versions.

        Each document reports ``missing`` / ``invalid`` / ``unchanged`` / ``changed``; with
        ``apply`` a changed file is imported as a new ``user`` version (``imported``). General
        and profile documents stay separate: one file maps to exactly one document.
        """
        report: list[dict[str, str]] = []
        for doc_key, rel in SEED_FILES.items():
            path = root / rel
            entry = {"docKey": doc_key, "file": rel}
            if not path.is_file():
                report.append({**entry, "status": "missing"})
                continue
            try:
                markdown = validate_markdown(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                report.append({**entry, "status": "invalid", "detail": str(exc)[:200]})
                continue
            scope, _, profile_key = doc_key.partition(":")
            active = self.get_active(scope, profile_key or None)
            if active is not None and active.markdown == markdown:
                report.append({**entry, "status": "unchanged", "version": str(active.version)})
                continue
            if not apply:
                report.append({**entry, "status": "changed"})
                continue
            doc = self.save(
                scope,
                profile_key or None,
                markdown,
                expected_version=None,
                updated_by=updated_by,
                source="user",
            )
            report.append({**entry, "status": "imported", "version": str(doc.version)})
        return report

    # -- reads -----------------------------------------------------------------

    @staticmethod
    def _latest_row(conn: sqlite3.Connection, doc_key: str) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM strategy_documents WHERE doc_key = ? ORDER BY version DESC LIMIT 1",
            (doc_key,),
        ).fetchone()

    def get_active(self, scope: str, profile_key: str | None = None) -> StrategyDocument | None:
        key = doc_key_for(scope, profile_key)
        with self._store.connect() as conn:
            row = self._latest_row(conn, key)
        return _row_to_doc(row) if row is not None else None

    def list_active(self) -> dict[str, Any]:
        general = self.get_active("general")
        profiles: dict[str, Any] = {}
        for key in PROFILE_KEYS:
            doc = self.get_active("profile", key)
            if doc is not None:
                profiles[key] = doc.to_dict()
        return {
            "general": general.to_dict() if general is not None else None,
            "profiles": profiles,
        }

    def list_proposals(self, *, limit: int = 50) -> list[dict[str, Any]]:
        with self._store.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM strategy_proposals
                ORDER BY CASE status WHEN 'pending' THEN 0 ELSE 1 END, created_at DESC
                LIMIT ?
                """,
                (max(1, min(limit, 200)),),
            ).fetchall()
        return [_row_to_proposal(r) for r in rows]

    # -- writes ----------------------------------------------------------------

    def _insert_version(
        self,
        conn: sqlite3.Connection,
        *,
        doc_key: str,
        markdown: str,
        title: str,
        updated_by: str,
        source: StrategySource,
        prev_version: int,
    ) -> StrategyDocument:
        scope = "general" if doc_key == "general" else "profile"
        profile_key = None if scope == "general" else doc_key.split(":", 1)[1]
        doc = StrategyDocument(
            id=f"strat-{uuid.uuid4().hex[:16]}",
            scope=scope,
            profile_key=profile_key,
            title=title,
            version=prev_version + 1,
            markdown=markdown,
            updated_at=utc_now().isoformat(),
            updated_by=(updated_by or "owner").strip()[:120] or "owner",
            source=source,
        )
        conn.execute(
            """
            INSERT INTO strategy_documents (
                id, doc_key, scope, profile_key, title, version, markdown,
                updated_at, updated_by, source
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                doc.id,
                doc_key,
                doc.scope,
                doc.profile_key,
                doc.title,
                doc.version,
                doc.markdown,
                doc.updated_at,
                doc.updated_by,
                doc.source,
            ),
        )
        self._store._append_audit_in_tx(  # noqa: SLF001 - same-process ledger
            conn,
            "trading.strategy.saved",
            {
                "docId": doc.id,
                "scope": doc.scope,
                "profileKey": doc.profile_key,
                "version": doc.version,
                "source": doc.source,
                "updatedBy": doc.updated_by,
                "chars": len(doc.markdown),
            },
        )
        return doc

    def save(
        self,
        scope: str,
        profile_key: str | None,
        markdown: str,
        *,
        expected_version: int | None,
        updated_by: str = "owner",
        source: StrategySource = "user",
    ) -> StrategyDocument:
        """Append a new version for exactly one document (General or one Profile)."""
        key = doc_key_for(scope, profile_key)
        text = validate_markdown(markdown)
        with self._store.transaction() as conn:
            latest = self._latest_row(conn, key)
            current = int(latest["version"]) if latest is not None else 0
            if expected_version is not None and expected_version != current:
                raise StrategyVersionConflict(current)
            fallback_title = str(latest["title"]) if latest is not None else _default_title(key)
            return self._insert_version(
                conn,
                doc_key=key,
                markdown=text,
                title=title_from_markdown(text, fallback_title),
                updated_by=updated_by,
                source=source,
                prev_version=current,
            )

    def create_proposal(
        self,
        scope: str,
        profile_key: str | None,
        markdown: str,
        *,
        rationale: str = "",
        created_by: str = "mcp",
    ) -> dict[str, Any]:
        key = doc_key_for(scope, profile_key)
        text = validate_markdown(markdown)
        note = (rationale or "").strip()
        if len(note) > MAX_RATIONALE_CHARS:
            raise ValueError(f"Rationale terlalu panjang (maksimum {MAX_RATIONALE_CHARS}).")
        prop_id = f"prop-{uuid.uuid4().hex[:16]}"
        now_iso = utc_now().isoformat()
        with self._store.transaction() as conn:
            latest = self._latest_row(conn, key)
            conn.execute(
                """
                INSERT INTO strategy_proposals (
                    id, scope, profile_key, markdown, rationale, created_by, status,
                    base_version, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    prop_id,
                    "general" if key == "general" else "profile",
                    None if key == "general" else key.split(":", 1)[1],
                    text,
                    note,
                    (created_by or "mcp").strip()[:120] or "mcp",
                    int(latest["version"]) if latest is not None else None,
                    now_iso,
                ),
            )
            self._store._append_audit_in_tx(  # noqa: SLF001
                conn,
                "trading.strategy.proposal_created",
                {"proposalId": prop_id, "docKey": key, "createdBy": created_by},
            )
            row = conn.execute(
                "SELECT * FROM strategy_proposals WHERE id = ?", (prop_id,)
            ).fetchone()
        return _row_to_proposal(row)

    def resolve_proposal(
        self, proposal_id: str, *, accept: bool, resolved_by: str = "owner"
    ) -> tuple[dict[str, Any], StrategyDocument | None]:
        """Accept (creates a new ``mcp_proposal`` version) or reject a pending proposal."""
        now_iso = utc_now().isoformat()
        with self._store.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM strategy_proposals WHERE id = ?", (proposal_id,)
            ).fetchone()
            if row is None:
                raise StrategyNotFound(proposal_id)
            if row["status"] != "pending":
                raise ProposalNotPending(f"Usulan sudah berstatus {row['status']}.")
            doc: StrategyDocument | None = None
            if accept:
                key = doc_key_for(str(row["scope"]), row["profile_key"])
                latest = self._latest_row(conn, key)
                current = int(latest["version"]) if latest is not None else 0
                fallback_title = (
                    str(latest["title"]) if latest is not None else _default_title(key)
                )
                doc = self._insert_version(
                    conn,
                    doc_key=key,
                    markdown=str(row["markdown"]),
                    title=title_from_markdown(str(row["markdown"]), fallback_title),
                    updated_by=resolved_by,
                    source="mcp_proposal",
                    prev_version=current,
                )
            conn.execute(
                """
                UPDATE strategy_proposals
                SET status = ?, resolved_at = ?, resolved_by = ?, accepted_version = ?
                WHERE id = ?
                """,
                (
                    "accepted" if accept else "rejected",
                    now_iso,
                    (resolved_by or "owner").strip()[:120] or "owner",
                    doc.version if doc is not None else None,
                    proposal_id,
                ),
            )
            self._store._append_audit_in_tx(  # noqa: SLF001
                conn,
                "trading.strategy.proposal_resolved",
                {
                    "proposalId": proposal_id,
                    "status": "accepted" if accept else "rejected",
                    "acceptedVersion": doc.version if doc is not None else None,
                },
            )
            updated = conn.execute(
                "SELECT * FROM strategy_proposals WHERE id = ?", (proposal_id,)
            ).fetchone()
        return _row_to_proposal(updated), doc
