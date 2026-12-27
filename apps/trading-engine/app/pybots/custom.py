"""Imported bots: storage, registration and limits.

An imported bot is a row of ``python_bot_custom`` plus an ordinary bot config. Everything lives in
the schema of its user, so nobody else's engine can see or run it.
"""

from __future__ import annotations

import json
import logging
import secrets
from functools import partial
from typing import TYPE_CHECKING, Any

from app.domain import utc_now
from app.pybots import rules
from app.pybots.config import (
    BOT_NAMES,
    forget_custom_bots,
    is_custom,
    register_bot,
)
from app.pybots.strategies import ENTRY, MANAGE

if TYPE_CHECKING:
    from app.ledger.store import TradingStore

logger = logging.getLogger("nyxholm.pybots.custom")

MAX_BOTS = 5
MAX_ACTIVE = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS python_bot_custom (
    bot_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    definition_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);
"""

# Starting risk of an imported bot. The definition never sets these; the user does.
RISK_DEFAULTS: dict[str, Any] = {
    "riskPerTradeUsd": 1.0,
    "maxDailyLossUsd": 3.0,
    "maxOpenPositions": 1,
    "maxPositionsPerInstrument": 1,
    "maxConsecutiveLosses": 3,
    "cooldownSecondsAfterStreak": 1800,
    "maxTradesPerHour": 6,
}


class CustomBots:
    """The user's imported bots. Loading fills the registries of ``app.pybots.config``."""

    def __init__(self, store: TradingStore) -> None:
        self._store = store
        self.programs: dict[str, rules.Program] = {}
        with store.connect() as conn:
            conn.executescript(SCHEMA)
        self._forget()
        for row in self.rows(deleted=True):
            self._register(row["bot_id"], row["name"], row["definition_json"], row["deleted_at"])

    @staticmethod
    def _forget() -> None:
        forget_custom_bots()
        for table in (ENTRY, MANAGE):
            for bot_id in [b for b in table if is_custom(b)]:
                del table[bot_id]

    def _register(self, bot_id: str, name: str, raw: str, deleted: str | None) -> None:
        try:
            program = rules.parse(json.loads(raw))
        except (ValueError, rules.DefinitionError) as exc:
            # Written by an older or newer format. The name must survive; the bot must not trade.
            logger.error("Stored definition of %s is not usable: %s", bot_id, exc)
            register_bot(bot_id, name, {"instruments": [], "risk": RISK_DEFAULTS}, active=False)
            return
        self.programs[bot_id] = program
        ENTRY[bot_id] = partial(rules.rules_entry, program)
        MANAGE[bot_id] = partial(rules.rules_manage, program)
        defaults = {"risk": dict(RISK_DEFAULTS), **program.config()}
        register_bot(bot_id, name, defaults, active=deleted is None)

    def rows(self, *, deleted: bool = False) -> list[dict[str, Any]]:
        where = "" if deleted else "WHERE deleted_at IS NULL "
        with self._store.connect() as conn:
            got = conn.execute(
                f"SELECT * FROM python_bot_custom {where}ORDER BY created_at, bot_id"  # noqa: S608
            ).fetchall()
        return [dict(r) for r in got]

    def name_problem(self, name: str, *, replacing: str | None) -> str | None:
        """Two bots with one name could not be told apart in the history."""
        live = {r["bot_id"] for r in self.rows()}
        taken = {
            n.lower()
            for b, n in BOT_NAMES.items()
            if b != replacing and (b in live or not is_custom(b))
        }
        return "nama ini sudah dipakai bot lain" if name.lower() in taken else None

    def add(self, program: rules.Program) -> str | None:
        """New bot id, or None when all places are taken."""
        bot_id, now = f"custom_{secrets.token_hex(4)}", utc_now().isoformat()
        raw = json.dumps(program.definition, ensure_ascii=False)
        with self._store.transaction() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM python_bot_custom WHERE deleted_at IS NULL"
            ).fetchone()
            if int(row["n"]) >= MAX_BOTS:
                return None
            conn.execute(
                "INSERT INTO python_bot_custom (bot_id, name, definition_json, created_at, "
                "updated_at) VALUES (?, ?, ?, ?, ?)",
                (bot_id, program.name, raw, now, now),
            )
        self._register(bot_id, program.name, raw, None)
        return bot_id

    def replace(self, bot_id: str, program: rules.Program) -> None:
        raw = json.dumps(program.definition, ensure_ascii=False)
        with self._store.transaction() as conn:
            conn.execute(
                "UPDATE python_bot_custom SET name = ?, definition_json = ?, updated_at = ? "
                "WHERE bot_id = ?",
                (program.name, raw, utc_now().isoformat(), bot_id),
            )
        self._register(bot_id, program.name, raw, None)

    def remove(self, bot_id: str) -> None:
        """The row stays, so closed trades keep the name of the bot that made them."""
        with self._store.transaction() as conn:
            conn.execute(
                "UPDATE python_bot_custom SET deleted_at = ? WHERE bot_id = ?",
                (utc_now().isoformat(), bot_id),
            )
        register_bot(bot_id, BOT_NAMES[bot_id], {"instruments": []}, active=False)

    def items(self) -> list[dict[str, Any]]:
        out = []
        for r in self.rows():
            program = self.programs.get(r["bot_id"])
            out.append(
                {
                    "botId": r["bot_id"],
                    "botName": r["name"],
                    "definition": json.loads(r["definition_json"]),
                    "summary": program.summary() if program else [],
                    "usable": program is not None,
                    "createdAt": r["created_at"],
                    "updatedAt": r["updated_at"],
                }
            )
        return out
