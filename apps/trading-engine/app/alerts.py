"""What the user asked to be told about: a price that is reached, and a margin level that runs low.

Both say something once and act on nothing. The engine watches, so they work with the app closed."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from dataclasses import asdict, dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal

from app import db
from app.domain import TickSnapshot, fmt_price, parse_decimal, utc_now
from app.exness.connection_test import margin_levels
from app.exness.errors import ExnessError
from app.instruments import is_supported_instrument, normalize_instrument

if TYPE_CHECKING:
    from app.runtime import TradingRuntime

logger = logging.getLogger("nyxholm.trading.alerts")

MAX_WAITING = 50
KEEP_DONE = 20
MARGIN_LOOP_SECONDS = 10.0
# The level has to recover by this much before the same warning is given again.
MARGIN_REARM = Decimal("1.1")

SCHEMA = """
CREATE TABLE IF NOT EXISTS price_alarms (
    id TEXT PRIMARY KEY,
    instrument TEXT NOT NULL,
    price TEXT NOT NULL,
    direction TEXT NOT NULL CHECK (direction IN ('above', 'below')),
    created_at TEXT NOT NULL,
    triggered_at TEXT,
    triggered_price TEXT
);
CREATE TABLE IF NOT EXISTS alert_settings (
    id BIGINT PRIMARY KEY CHECK (id = 1),
    margin_level_pct BIGINT DEFAULT 150
);
INSERT INTO alert_settings (id) VALUES (1)
    ON CONFLICT (id) DO NOTHING;
"""


@dataclass
class Alarm:
    id: str
    instrument: str
    price: str
    direction: Literal["above", "below"]
    created_at: str
    triggered_at: str | None = None
    triggered_price: str | None = None

    def reached(self, bid: Decimal) -> bool:
        level = Decimal(self.price)
        return bid >= level if self.direction == "above" else bid <= level

    def view(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "instrument": self.instrument,
            "price": self.price,
            "direction": self.direction,
            "createdAt": self.created_at,
            "triggeredAt": self.triggered_at,
            "triggeredPrice": self.triggered_price,
        }


_INSERT = """
INSERT INTO price_alarms
    (id, instrument, price, direction, created_at, triggered_at, triggered_price)
VALUES (?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (id) DO UPDATE SET
    price = excluded.price, direction = excluded.direction, created_at = excluded.created_at,
    triggered_at = excluded.triggered_at, triggered_price = excluded.triggered_price
"""


class AlertDesk:
    """Alarms belong to the user, not to an Exness account: the market is the same for all."""

    def __init__(self, rt: TradingRuntime) -> None:
        self._rt = rt
        with rt.store.transaction() as conn:
            conn.executescript(SCHEMA)
            rows = conn.execute("SELECT * FROM price_alarms ORDER BY created_at").fetchall()
            level = conn.execute(
                "SELECT margin_level_pct FROM alert_settings WHERE id = 1"
            ).fetchone()
        self._alarms = {str(r["id"]): Alarm(**dict(r)) for r in rows}
        self._margin_pct: int | None = level["margin_level_pct"]
        self._margin_told = 0  # 0 nothing, 1 the user's level, 2 the broker's margin call
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="margin-warning")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    # -- price alarms ---------------------------------------------------------------------------

    def view(self) -> dict[str, Any]:
        items = sorted(self._alarms.values(), key=lambda a: a.created_at, reverse=True)
        return {"items": [a.view() for a in items], "marginLevelPct": self._margin_pct}

    def _aim(self, instrument: str, price: str) -> tuple[str, Literal["above", "below"]]:
        """The level as the instrument is quoted, and the side the price has to come from."""
        quote = self._rt.quote_for_instrument(instrument)
        if quote is None:
            raise ValueError("Belum ada harga untuk instrumen ini.")
        level = parse_decimal(price, name="price")
        text = fmt_price(level, quote.point_digits)
        level = Decimal(text)
        if level <= 0:
            raise ValueError("Harga alarm tidak valid.")
        if level == quote.bid:
            raise ValueError("Harga alarm sama dengan harga sekarang.")
        return text, "above" if level > quote.bid else "below"

    def add(self, instrument: str, price: str) -> dict[str, Any]:
        if not is_supported_instrument(instrument):
            raise ValueError("Instrumen tidak didukung.")
        canon = normalize_instrument(instrument)
        text, direction = self._aim(canon, price)
        waiting = [a for a in self._alarms.values() if a.triggered_at is None]
        same = next((a for a in waiting if (a.instrument, a.price) == (canon, text)), None)
        if same is not None:  # also the answer to a repeated request
            return same.view()
        if len(waiting) >= MAX_WAITING:
            raise ValueError(f"Paling banyak {MAX_WAITING} alarm yang menunggu.")
        alarm = Alarm(uuid.uuid4().hex, canon, text, direction, utc_now().isoformat())
        self._save(alarm)
        return alarm.view()

    def move(self, alarm_id: str, price: str) -> dict[str, Any]:
        """Put an alarm at another price. One that has gone off waits again."""
        old = self._alarms[alarm_id]
        text, direction = self._aim(old.instrument, price)
        alarm = Alarm(old.id, old.instrument, text, direction, utc_now().isoformat())
        self._save(alarm)
        return alarm.view()

    def remove(self, alarm_id: str) -> None:
        with self._rt.store.transaction() as conn:
            conn.execute("DELETE FROM price_alarms WHERE id = ?", (alarm_id,))
        self._alarms.pop(alarm_id, None)

    def _save(self, alarm: Alarm) -> None:
        with self._rt.store.transaction() as conn:
            conn.execute(_INSERT, tuple(asdict(alarm).values()))
        self._alarms[alarm.id] = alarm

    def on_quote(self, tick: TickSnapshot) -> None:
        """Called with every price of every instrument. Never raises."""
        if not self._alarms:
            return
        canon = normalize_instrument(tick.instrument)
        for alarm in list(self._alarms.values()):
            if alarm.triggered_at or alarm.instrument != canon or not alarm.reached(tick.bid):
                continue
            alarm.triggered_at = utc_now().isoformat()
            alarm.triggered_price = fmt_price(tick.bid, tick.point_digits)
            self._rt.notifier.emit(
                {
                    "event": "price_alarm",
                    "instrument": canon,
                    "alarmPrice": alarm.price,
                    "currentPrice": alarm.triggered_price,
                },
                dedupe_key=f"alarm:{alarm.id}:{alarm.created_at}",
            )
            try:
                self._save(alarm)
                self._forget_old()
            except db.Error as exc:  # it was told; the list is written with the next change
                logger.warning("Price alarm %s not stored as gone off: %s", alarm.id, exc)

    def _forget_old(self) -> None:
        done = sorted(
            (a for a in self._alarms.values() if a.triggered_at),
            key=lambda a: a.triggered_at or "", reverse=True,
        )  # fmt: skip
        for alarm in done[KEEP_DONE:]:
            self.remove(alarm.id)

    # -- margin ---------------------------------------------------------------------------------

    def set_margin_level(self, pct: int | None) -> dict[str, Any]:
        with self._rt.store.transaction() as conn:
            conn.execute("UPDATE alert_settings SET margin_level_pct = ? WHERE id = 1", (pct,))
        self._margin_pct = pct
        self._margin_told = 0
        return self.view()

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(MARGIN_LOOP_SECONDS)
            try:
                await self.check_margin()
            except (ExnessError, ValueError, OSError, db.Error) as exc:
                logger.debug("Margin level unread: %s", exc)
            except Exception as exc:  # the next round tries again
                logger.warning("Margin check failed: %s", exc)

    async def check_margin(self) -> None:
        """Warn at the user's level, and once more at the margin call of the broker."""
        rt = self._rt
        if self._margin_pct is None or rt.real is None or not rt._known_real_positions:
            self._margin_told = 0
            return
        account = await rt.real.get_account(rt.market_data.latest_tick)
        if account.margin_level_pct is None:
            self._margin_told = 0
            return
        level, mine = Decimal(account.margin_level_pct), Decimal(self._margin_pct)
        call_text, out_text = margin_levels(
            dict(rt.real.rest._account_settings), rt.real.account_type
        )
        call = min(Decimal(call_text), mine)
        now = 2 if level <= call else 1 if level <= mine else 0
        if now <= self._margin_told:
            if level > mine * MARGIN_REARM:
                self._margin_told = 0
            return
        self._margin_told = now
        rt.notifier.emit(
            {
                "event": "margin_low",
                "severity": "critical",
                "marginLevel": account.margin_level_pct,
                "stopOutLevel": out_text,
                "marginCall": now == 2,
                "netPnl": account.floating_pnl,
                "balance": account.balance,
                "currency": account.currency,
                "openPositions": account.open_positions_count,
            }
        )
