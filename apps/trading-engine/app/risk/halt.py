"""Dual Kill Switch: atomic filesystem sentinel (/data/HALT) + database halt flag.

Adopts the Vibe-Trading fail-closed kill-switch invariant:
- Writing /data/HALT uses a same-directory temp file + fsync + os.replace (atomic).
- Existence of /data/HALT ALONE trips the halt (even if manually touched or corrupt).
- is_halted() returns True if EITHER the sentinel file OR database app_state.halt_active is set.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app import db
from app.domain import utc_now
from app.ledger.store import TradingStore

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class HaltStatus:
    active: bool
    file_present: bool
    db_active: bool
    reason: str | None


class DualKillSwitch:
    """Coordinates atomic /data/HALT sentinel with the stored halt_active state."""

    def __init__(self, halt_path: Path, store: TradingStore) -> None:
        self.halt_path = halt_path
        self._store = store

    def _read_sentinel_reason(self) -> str | None:
        if not self.halt_path.exists():
            return None
        try:
            data = json.loads(self.halt_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("reason"):
                return str(data["reason"])
        except Exception:
            return "halt_sentinel_present"
        return "halt_sentinel_present"

    def status(self) -> HaltStatus:
        file_present = self.halt_path.exists()
        try:
            app_state = self._store.get_app_state()
        except db.Error:
            if not file_present:
                raise  # unknown is not "not halted": the caller's order must fail
            return HaltStatus(
                active=True,
                file_present=True,
                db_active=False,
                reason=self._read_sentinel_reason(),
            )
        db_active = bool(app_state["halt_active"])
        reason = app_state.get("halt_reason") or self._read_sentinel_reason()
        return HaltStatus(
            active=file_present or db_active,
            file_present=file_present,
            db_active=db_active,
            reason=reason if (file_present or db_active) else None,
        )

    def is_halted(self) -> bool:
        return self.status().active

    def trip(self, *, by: str, reason: str) -> HaltStatus:
        """Atomically write /data/HALT sentinel AND set database halt_active=1 + bot OFF."""
        payload: dict[str, Any] = {
            "tripped_at": utc_now().isoformat(),
            "by": by,
            "reason": reason,
        }
        self.halt_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.halt_path.with_name(f".{self.halt_path.name}.tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False))
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp, self.halt_path)
        try:
            self._store.set_halt_flag(True, reason, by=by)
        except db.Error as exc:
            # The sentinel alone halts trading, and the caller still has positions to close.
            logger.error("Halt flag not stored in the database, the sentinel stands: %s", exc)
        return self.status()

    def clear(self, *, by: str = "manual") -> HaltStatus:
        """Clear both sentinel file and database halt flag (privileged passkey action only)."""
        try:
            self.halt_path.unlink(missing_ok=True)
        except OSError:
            pass
        self._store.set_halt_flag(False, None, by=by)
        return self.status()
