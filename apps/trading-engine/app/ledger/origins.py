"""Position origin registry: who opened a position (AI Autopilot, Manual, external MCP).

Every order carries a short tag in the broker ``comment`` (``nyx:ai:<id>``, ``nyx:man:<id>``,
``nyx:mcp:<id>``) and the runtime stores a registry row keyed by (account_key, position_id).
Positions found at reconcile time without a row are inferred from the comment tag; with no tag
they are ``EXTERNAL`` and protected like ``MANUAL`` positions: AI sources may not close them or
change their SL/TP unless the owner flipped ``manual_ratchet_allowed`` for that position.

The registry is the single accessor for the ratchet and the autopilot state machine
(``get_origin`` / ``is_manual_ratchet_allowed`` / ``is_ai_position``).
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from app import db
from app.domain import utc_now

if TYPE_CHECKING:
    from app.ledger.store import TradingStore

ORIGIN_AI = "AI_AUTOPILOT"
ORIGIN_MANUAL = "MANUAL"
ORIGIN_EXTERNAL_MCP = "EXTERNAL_MCP"
ORIGIN_EXTERNAL = "EXTERNAL"
# Deterministic Python bots (MM Hunter, Trend Runner). The owning bot id lives in
# ``python_bot_positions``; the AI side may never touch these positions.
ORIGIN_PYTHON_BOT = "PYTHON_BOT"
VALID_ORIGINS: frozenset[str] = frozenset(
    {ORIGIN_AI, ORIGIN_MANUAL, ORIGIN_EXTERNAL_MCP, ORIGIN_EXTERNAL, ORIGIN_PYTHON_BOT}
)
# Origins an AI source must never touch without the per-position permission.
PROTECTED_ORIGINS: frozenset[str] = frozenset({ORIGIN_MANUAL, ORIGIN_EXTERNAL, ORIGIN_PYTHON_BOT})
# Origins that stay protected from AI sources even when manual_ratchet_allowed is set.
ALWAYS_PROTECTED_ORIGINS: frozenset[str] = frozenset({ORIGIN_PYTHON_BOT})

MANUAL_POSITION_PROTECTED = "MANUAL_POSITION_PROTECTED"

# Runtime ``source`` values that belong to the AI side (autopilot, Hermes chat AI, MCP bot).
_AI_SOURCES = frozenset({"autopilot", "ai_agent", "bot"})
# Runtime ``source`` of the Python bots engine (app.pybots).
PYTHON_BOT_SOURCE = "python_bot"
_TAG_CODE = {
    ORIGIN_AI: "ai",
    ORIGIN_MANUAL: "man",
    ORIGIN_EXTERNAL_MCP: "mcp",
    ORIGIN_PYTHON_BOT: "py",
}
_CODE_TAG = {v: k for k, v in _TAG_CODE.items()}
_TAG_RE = re.compile(r"nyx:(ai|man|mcp|py):([0-9a-f]{4,12})")
PYTHON_BOT_OWNERSHIP_VIOLATION = "OWNERSHIP_VIOLATION"
# Same cap as TradingOpenPositionRequest.comment / TradingPlaceOrderRequest.comment.
COMMENT_MAX = 64

# Filter values used by analytics endpoints.
ORIGIN_FILTERS: tuple[str, ...] = ("all", "ai", "manual")

SCHEMA = """
CREATE TABLE IF NOT EXISTS position_origins (
    account_key TEXT NOT NULL,
    position_id TEXT NOT NULL,
    origin TEXT NOT NULL CHECK (
        origin IN ('AI_AUTOPILOT','MANUAL','EXTERNAL_MCP','EXTERNAL','PYTHON_BOT')
    ),
    client_order_id TEXT,
    comment_tag TEXT,
    manual_ratchet_allowed BIGINT NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    PRIMARY KEY (account_key, position_id)
);
CREATE INDEX IF NOT EXISTS idx_position_origins_cid
    ON position_origins(account_key, client_order_id);
"""


def origin_for_source(source: str | None) -> str:
    """Map a runtime order source to a registry origin."""
    s = (source or "").strip().lower()
    if s in _AI_SOURCES:
        return ORIGIN_AI
    if s == "mcp":
        return ORIGIN_EXTERNAL_MCP
    if s == PYTHON_BOT_SOURCE:
        return ORIGIN_PYTHON_BOT
    return ORIGIN_MANUAL


def is_ai_origin(origin: str | None) -> bool:
    return (origin or "").strip().upper() == ORIGIN_AI


def is_protected_origin(origin: str | None) -> bool:
    return (origin or "").strip().upper() in PROTECTED_ORIGINS


def make_comment_tag(origin: str, client_order_id: str) -> str:
    """``nyx:ai:1a2b3c4d`` style tag (14 chars) for the broker comment."""
    code = _TAG_CODE.get(origin, "man")
    short = re.sub(r"[^0-9a-f]", "", (client_order_id or "").lower())[:8]
    if len(short) < 4:
        short = uuid.uuid4().hex[:8]
    return f"nyx:{code}:{short}"


def tag_comment(origin: str, client_order_id: str, comment: str | None = None) -> str:
    """Broker comment: the caller's text first, then the origin tag (kept within the limit)."""
    tag = make_comment_tag(origin, client_order_id)
    extra = (comment or "").strip()
    if not extra:
        return tag
    if parse_comment_tag(extra) is not None:
        return extra[:COMMENT_MAX]
    room = COMMENT_MAX - len(tag) - 1
    return f"{extra[:room].rstrip()} {tag}"


def parse_comment_tag(comment: str | None) -> tuple[str, str] | None:
    """Return (origin, short id) from a broker comment, or None when untagged."""
    m = _TAG_RE.search((comment or "").lower())
    if m is None:
        return None
    return _CODE_TAG[m.group(1)], m.group(2)


_ORIGIN_FILTER_ALIASES: dict[str, str] = {"ai_autopilot": "ai", "autopilot": "ai"}


def normalize_origin_filter(raw: str | None) -> str:
    """``all`` | ``ai`` | ``manual`` (case-insensitive; ``AI_AUTOPILOT`` means ``ai``)."""
    value = (raw or "all").strip().lower()
    value = _ORIGIN_FILTER_ALIASES.get(value, value)
    if value not in ORIGIN_FILTERS:
        raise ValueError("origin must be one of all, ai, manual")
    return value


def origin_matches_filter(origin: str | None, flt: str) -> bool:
    """``ai`` keeps AI_AUTOPILOT only; ``manual`` keeps everything that is not AI."""
    if flt == "all":
        return True
    if flt == "bot":
        return (origin or "").strip().upper() == ORIGIN_PYTHON_BOT
    return is_ai_origin(origin) if flt == "ai" else not is_ai_origin(origin)


class PositionOriginRegistry:
    """Origin registry in the engine schema."""

    def __init__(
        self, store: TradingStore, account_key_fn: Callable[[], str] | None = None
    ) -> None:
        self._store = store
        self._account_key_fn = account_key_fn or (lambda: "default")
        # Python bot ledger of the active account, set by the runtime: position id -> bot id, and
        # all owned ids. A position in it is the bot's even when its row was first written as
        # EXTERNAL (the poll saw the position before the broker told us its id).
        self.bot_owner_fn: Callable[[str], str | None] | None = None
        self.bot_owners_fn: Callable[[], Mapping[str, str]] | None = None
        with store.connect() as conn:
            conn.executescript(SCHEMA)

    @property
    def account_key(self) -> str:
        return self._account_key_fn() or "default"

    # -- writes ---------------------------------------------------------------------------------

    def register(
        self,
        position_id: str | None,
        origin: str,
        *,
        client_order_id: str | None = None,
        comment_tag: str | None = None,
        manual_ratchet_allowed: bool = False,
        account_key: str | None = None,
        parked_key: str | None = None,
    ) -> str:
        """Insert/refresh a row. Without a position id the row is parked as ``cid:<id>``
        (or under ``parked_key`` such as ``order:<order id>`` for resting orders)."""
        if origin not in VALID_ORIGINS:
            raise ValueError(f"unknown origin {origin!r}")
        key = account_key or self.account_key
        pid = (
            str(position_id)
            if position_id
            else (parked_key or f"cid:{client_order_id or uuid.uuid4().hex}")
        )
        with self._store.transaction() as conn:
            conn.execute(
                """
                INSERT INTO position_origins AS o (
                    account_key, position_id, origin, client_order_id, comment_tag,
                    manual_ratchet_allowed, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_key, position_id) DO UPDATE SET
                    origin = excluded.origin,
                    client_order_id = COALESCE(excluded.client_order_id, o.client_order_id),
                    comment_tag = COALESCE(excluded.comment_tag, o.comment_tag),
                    manual_ratchet_allowed = GREATEST(
                        o.manual_ratchet_allowed, excluded.manual_ratchet_allowed
                    )
                """,
                (
                    key,
                    pid,
                    origin,
                    client_order_id,
                    comment_tag,
                    1 if manual_ratchet_allowed else 0,
                    utc_now().isoformat(),
                ),
            )
        return pid

    def bind_parked(self, parked_key: str, position_id: str) -> bool:
        """Move a row parked under ``cid:<id>`` or ``order:<id>`` to its real position id.

        A row already there is kept, unless it is only the EXTERNAL placeholder of a position the
        poll saw first: then the parked origin (AI, bot, manual) takes its place.
        """
        key = self.account_key
        with self._store.transaction() as conn:
            exists = conn.execute(
                "SELECT origin FROM position_origins WHERE account_key = ? AND position_id = ?",
                (key, position_id),
            ).fetchone()
            if exists is not None:
                if str(exists["origin"]) != ORIGIN_EXTERNAL or parked_key == position_id:
                    return False
                parked = conn.execute(
                    "SELECT 1 FROM position_origins WHERE account_key = ? AND position_id = ?",
                    (key, parked_key),
                ).fetchone()
                if parked is None:
                    return False
                conn.execute(
                    "DELETE FROM position_origins WHERE account_key = ? AND position_id = ?",
                    (key, position_id),
                )
            cur = conn.execute(
                "UPDATE position_origins SET position_id = ? "
                "WHERE account_key = ? AND position_id = ?",
                (position_id, key, parked_key),
            )
            return cur.rowcount > 0

    def bind_order(self, order_id: str, position_id: str) -> bool:
        """A pending order filled: its parked origin now belongs to the new position."""
        return self.bind_parked(f"order:{order_id}", position_id)

    def set_manual_ratchet_allowed(self, position_id: str, allowed: bool) -> bool:
        """Toggle the owner permission; False when the position is unknown."""
        with self._store.transaction() as conn:
            cur = conn.execute(
                "UPDATE position_origins SET manual_ratchet_allowed = ? "
                "WHERE account_key = ? AND position_id = ?",
                (1 if allowed else 0, self.account_key, str(position_id)),
            )
            return cur.rowcount > 0

    def reconcile(self, positions: Iterable[Any]) -> int:
        """Ensure every open position has a row (comment tag, bot ledger, else EXTERNAL) and
        correct EXTERNAL rows whose owner is known by now. Returns inserts."""
        pos_list = list(positions)
        if not pos_list:
            return 0
        created = 0
        key = self.account_key
        with self._store.connect() as conn:
            existing = {
                str(r["position_id"]): str(r["origin"])
                for r in conn.execute(
                    "SELECT position_id, origin FROM position_origins WHERE account_key = ?",
                    (key,),
                ).fetchall()
            }
        for pos in pos_list:
            pid = str(getattr(pos, "id", "") or "")
            if not pid:
                continue
            cur_origin = existing.get(pid)
            if cur_origin is not None and cur_origin != ORIGIN_EXTERNAL:
                continue
            comment = getattr(pos, "comment", None)
            parsed = parse_comment_tag(comment)
            origin = parsed[0] if parsed else self._ledger_origin(pid)
            if cur_origin is not None and origin == ORIGIN_EXTERNAL:
                continue
            parked = self._parked_for_short_id(parsed[1]) if parsed is not None else None
            if parked is not None and self.bind_parked(parked, pid):
                continue
            self.register(
                pid,
                origin,
                comment_tag=(parsed and f"nyx:{_TAG_CODE[parsed[0]]}:{parsed[1]}") or None,
            )
            created += cur_origin is None
        return created

    def _ledger_origin(self, position_id: str) -> str:
        """PYTHON_BOT when a bot's own ledger holds the position, else EXTERNAL."""
        fn = self.bot_owner_fn
        try:
            owned = fn is not None and bool(fn(position_id))
        except db.Error:
            owned = False
        return ORIGIN_PYTHON_BOT if owned else ORIGIN_EXTERNAL

    def _parked_for_short_id(self, short: str) -> str | None:
        key = self.account_key
        with self._store.connect() as conn:
            rows = conn.execute(
                "SELECT position_id, client_order_id FROM position_origins "
                "WHERE account_key = ? "
                "AND (position_id LIKE 'cid:%' OR position_id LIKE 'order:%') "
                "ORDER BY created_at",
                (key,),
            ).fetchall()
        for r in rows:
            cid = str(r["client_order_id"] or "")
            if make_comment_tag(ORIGIN_MANUAL, cid).endswith(f":{short}"):
                return str(r["position_id"])
        return None

    # -- reads ----------------------------------------------------------------------------------

    def _row(self, position_id: str) -> db.Row | None:
        with self._store.connect() as conn:
            return conn.execute(
                "SELECT * FROM position_origins WHERE account_key = ? AND position_id = ?",
                (self.account_key, str(position_id)),
            ).fetchone()

    def get_origin(self, position_id: str | None, comment: str | None = None) -> str:
        """Origin of a position; without a known origin the comment tag, then the bot ledger,
        else EXTERNAL."""
        row = self._row(str(position_id)) if position_id else None
        if row is not None and str(row["origin"]) != ORIGIN_EXTERNAL:
            return str(row["origin"])
        parsed = parse_comment_tag(comment)
        if parsed:
            return parsed[0]
        return self._ledger_origin(str(position_id)) if position_id else ORIGIN_EXTERNAL

    def is_manual_ratchet_allowed(self, position_id: str | None) -> bool:
        row = self._row(str(position_id)) if position_id else None
        return bool(row is not None and int(row["manual_ratchet_allowed"]))

    def is_ai_position(self, position_id: str | None, comment: str | None = None) -> bool:
        return is_ai_origin(self.get_origin(position_id, comment))

    def describe(self, position_id: str | None, comment: str | None = None) -> dict[str, Any]:
        row = self._row(str(position_id)) if position_id else None
        if row is not None and str(row["origin"]) != ORIGIN_EXTERNAL:
            origin = str(row["origin"])
        else:
            parsed = parse_comment_tag(comment)
            if parsed:
                origin = parsed[0]
            else:
                origin = self._ledger_origin(str(position_id)) if position_id else ORIGIN_EXTERNAL
        return {
            "origin": origin,
            "manualRatchetAllowed": bool(row is not None and int(row["manual_ratchet_allowed"])),
        }

    def describe_many(self, positions: Iterable[Any]) -> dict[str, dict[str, Any]]:
        """Batch-describe origins and ratchet flags for open positions in a single DB query."""
        pos_list = list(positions)
        if not pos_list:
            return {}
        with self._store.connect() as conn:
            rows = {
                str(r["position_id"]): r
                for r in conn.execute(
                    "SELECT position_id, origin, manual_ratchet_allowed "
                    "FROM position_origins WHERE account_key = ?",
                    (self.account_key,),
                ).fetchall()
            }
        out: dict[str, dict[str, Any]] = {}
        for pos in pos_list:
            pid = str(getattr(pos, "id", "") or "")
            if not pid:
                continue
            row = rows.get(pid)
            if row is not None and str(row["origin"]) != ORIGIN_EXTERNAL:
                origin = str(row["origin"])
            else:
                parsed = parse_comment_tag(getattr(pos, "comment", None))
                origin = parsed[0] if parsed else self._ledger_origin(pid)
            out[pid] = {
                "origin": origin,
                "manualRatchetAllowed": bool(
                    row is not None and int(row["manual_ratchet_allowed"])
                ),
            }
        return out

    def origin_map(self) -> dict[str, str]:
        with self._store.connect() as conn:
            rows = conn.execute(
                "SELECT position_id, origin FROM position_origins WHERE account_key = ?",
                (self.account_key,),
            ).fetchall()
        out = {str(r["position_id"]): str(r["origin"]) for r in rows}
        for pid in self.bot_owners_fn() if self.bot_owners_fn is not None else ():
            if out.get(pid, ORIGIN_EXTERNAL) == ORIGIN_EXTERNAL:
                out[pid] = ORIGIN_PYTHON_BOT
        return out

    # -- guard rule -----------------------------------------------------------------------------

    def protection_reason(
        self, source: str | None, position_id: str | None, comment: str | None = None
    ) -> str | None:
        """Rejection text when an AI source targets a protected position, else None."""
        if not position_id or origin_for_source(source) == ORIGIN_MANUAL:
            return None
        src = (source or "").strip().lower()
        if src == PYTHON_BOT_SOURCE:
            # Python bots may only touch PYTHON_BOT rows; the bot id check lives in app.pybots.
            origin = self.get_origin(position_id, comment)
            if origin != ORIGIN_PYTHON_BOT:
                return (
                    f"{PYTHON_BOT_OWNERSHIP_VIOLATION}:posisi {position_id} berasal dari "
                    f"{origin}; bot Python hanya boleh mengelola posisinya sendiri"
                )
            return None
        if src not in _AI_SOURCES | {"mcp"}:
            return None
        origin = self.get_origin(position_id, comment)
        if (origin or "").upper() in ALWAYS_PROTECTED_ORIGINS:
            return (
                f"{MANUAL_POSITION_PROTECTED}:posisi {position_id} milik bot Python; "
                "AI tidak boleh menutup atau mengubah SL/TP-nya"
            )
        if is_protected_origin(origin) and not self.is_manual_ratchet_allowed(position_id):
            return (
                f"{MANUAL_POSITION_PROTECTED}:posisi {position_id} berasal dari {origin}; "
                "AI tidak boleh menutup atau mengubah SL/TP tanpa izin pemilik"
            )
        return None


# -- analytics helpers (pure) -------------------------------------------------------------------


def filter_by_origin(
    items: Sequence[Mapping[str, Any]] | Sequence[Any],
    origins: Mapping[str, str],
    flt: str,
    *,
    position_key: Callable[[Any], str | None] | None = None,
) -> list[Any]:
    """Keep rows whose position origin matches ``flt`` (rows without a position pass on ``all``)."""
    if flt == "all":
        return list(items)

    def pid_of(item: Any) -> str | None:
        if position_key is not None:
            return position_key(item)
        if isinstance(item, Mapping):
            return item.get("positionId") or item.get("position_id")
        return getattr(item, "position_id", None)

    out: list[Any] = []
    for item in items:
        pid = pid_of(item)
        origin = origins.get(str(pid)) if pid else None
        # Unknown positions count as EXTERNAL, which belongs to the manual side.
        if origin_matches_filter(origin or ORIGIN_EXTERNAL, flt):
            out.append(item)
    return out


def ai_autopilot_only(
    entries: Sequence[Mapping[str, Any]], origins: Mapping[str, str]
) -> list[Mapping[str, Any]]:
    """Journal rows for AI_AUTOPILOT positions only (loss streak and AI evaluation input).

    Rows with no registry entry fall back to their ``entrySource`` (autopilot, armed_plan,
    ai_agent).
    """
    out: list[Mapping[str, Any]] = []
    for entry in entries:
        pid = entry.get("positionId")
        origin = origins.get(str(pid)) if pid else None
        if origin is not None:
            if is_ai_origin(origin):
                out.append(entry)
        elif str(entry.get("entrySource") or "").lower() in {
            "autopilot",
            "armed_plan",
            "ai_agent",
            "bot",
        }:
            out.append(entry)
    return out


def consecutive_ai_losses(entries: Sequence[Mapping[str, Any]]) -> int:
    """Losses in a row at the head of AI-only journal rows ordered newest first."""
    streak = 0
    for entry in entries:
        outcome = str(entry.get("outcome") or "").lower()
        pnl = float(entry.get("pnlUsd") or 0.0)
        if outcome == "loss" or (outcome not in {"win", "breakeven", "be"} and pnl < 0):
            streak += 1
        else:
            break
    return streak
