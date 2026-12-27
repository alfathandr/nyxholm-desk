"""PostgreSQL connections with the small part of the ``sqlite3`` interface the engine uses.

The ledger code was written for SQLite. It keeps its ``?`` placeholders, ``row["column"]`` access
and one connection per ``with`` block; this module supplies them on top of psycopg.

Two SQLite guarantees do not come with PostgreSQL and are restored here:

* One writer at a time. ``Connection.begin()`` takes an advisory lock per schema, so everything
  read after it stays true until the commit, as with ``BEGIN IMMEDIATE``. Code that reads and then
  writes must do both inside one ``TradingStore.transaction()``.
* Byte order for text. Timestamps are stored as ISO text and compared as text, which is only
  right with the C collation, so any other collation is refused at start.

The database user owns one schema and finds it through its search_path.
"""

from __future__ import annotations

import math
import select
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from functools import lru_cache
from typing import Any

import psycopg
from psycopg.adapt import Loader

Error = psycopg.Error
IntegrityError = psycopg.IntegrityError

CONNECT_TIMEOUT_SECONDS = 5
LOCK_TIMEOUT_MS = 10_000
MAX_IDLE = 12
IDLE_PING_AFTER_SECONDS = 30.0
_BYTE_ORDER = frozenset({"C", "POSIX", "C.UTF-8", "C.utf8"})
_WRITER_LOCK = (
    "SELECT pg_advisory_xact_lock(hashtextextended('nyxholm-engine:' || current_schema(), 0))"
)


class Row(tuple):
    """Result row: ``row["column"]``, ``row[0]`` and ``dict(row)``, like ``sqlite3.Row``."""

    _columns: Mapping[str, int]

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, str):
            try:
                key = self._columns[key]
            except KeyError:
                raise IndexError(f"No item with that key: {key}") from None
        return tuple.__getitem__(self, key)

    def keys(self) -> list[str]:
        return list(self._columns)


def _row_factory(cursor: psycopg.Cursor[Any]) -> Any:
    columns: dict[str, int] = {}
    for i, col in enumerate(cursor.description or ()):
        columns.setdefault(col.name, i)  # the first of two equal names wins, as in sqlite3

    def make(values: Sequence[Any]) -> Row:
        row = Row(values)
        row._columns = columns
        return row

    return make


class _NumericLoader(Loader):
    """SUM() over whole numbers comes back as numeric; the ledger stores no numeric columns."""

    def load(self, data: Any) -> int | float:
        text = bytes(data).decode()
        return int(text) if text.lstrip("-").isdigit() else float(text)


@lru_cache(maxsize=1024)
def _placeholders(sql: str) -> str:
    """``?`` to ``%s`` outside quoted text; a literal ``%`` is doubled for psycopg."""
    out: list[str] = []
    quote = ""
    for ch in sql:
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "'\"":
            quote = ch
        elif ch == "?":
            out.append("%s")
            continue
        out.append("%%" if ch == "%" else ch)
    return "".join(out)


def _param(value: Any) -> Any:
    if isinstance(value, bool):
        return int(value)  # flags live in integer columns
    if isinstance(value, float) and math.isnan(value):
        return None  # sqlite3 stored NaN as NULL
    if isinstance(value, str) and "\x00" in value:
        return value.replace("\x00", "")  # not storable in a PostgreSQL text column
    return value


class Connection:
    """One pooled connection. Statements commit on their own unless ``begin()`` was called."""

    def __init__(self, raw: psycopg.Connection[Any]) -> None:
        self._raw = raw

    def execute(self, sql: str, params: Sequence[Any] = ()) -> psycopg.Cursor[Any]:
        return self._raw.execute(_placeholders(sql), [_param(p) for p in params])

    def executescript(self, script: str) -> None:
        """Run DDL as one unit, one session at a time (``IF NOT EXISTS`` alone can race)."""
        if self.in_transaction:
            self._raw.execute(script)
        else:
            self._raw.execute(f"BEGIN; {_WRITER_LOCK}; {script}; COMMIT")

    @property
    def in_transaction(self) -> bool:
        return self._raw.info.transaction_status != psycopg.pq.TransactionStatus.IDLE

    def begin(self) -> None:
        """Start a write transaction and wait for the writer lock of this schema."""
        self._raw.execute(f"BEGIN; {_WRITER_LOCK}")

    def commit(self) -> None:
        if self._raw.info.transaction_status == psycopg.pq.TransactionStatus.INERROR:
            # COMMIT would silently roll back a transaction whose statement failed.
            raise psycopg.errors.InFailedSqlTransaction(
                "a statement in this transaction failed; nothing was saved"
            )
        self._raw.execute("COMMIT")

    def rollback(self) -> None:
        self._raw.execute("ROLLBACK")


class Database:
    """Connections to one schema. Idle ones are kept, because opening one costs milliseconds."""

    def __init__(self, url: str) -> None:
        if not url:
            raise ValueError("TRADING_DATABASE_URL is not set")
        self._url = url
        self._idle: list[psycopg.Connection[Any]] = []
        self._released_at: dict[int, float] = {}
        self._mutex = threading.Lock()
        with self.connect() as conn:
            row = conn.execute(
                "SELECT current_schema() AS schema, (SELECT datcollate FROM pg_database "
                "WHERE datname = current_database()) AS collation"
            ).fetchone()
        if not row["schema"]:
            raise RuntimeError("The database user has no schema in its search_path")
        if row["collation"] not in _BYTE_ORDER:
            raise RuntimeError(
                f"Database collation is {row['collation']}; create the database with C.UTF-8"
            )

    def _open(self) -> psycopg.Connection[Any]:
        raw = psycopg.connect(
            self._url,
            autocommit=True,
            connect_timeout=CONNECT_TIMEOUT_SECONDS,
            tcp_user_timeout=LOCK_TIMEOUT_MS,  # a vanished server must not hang the engine
            row_factory=_row_factory,
        )
        raw.adapters.register_loader("numeric", _NumericLoader)
        raw.execute(f"SET lock_timeout = {LOCK_TIMEOUT_MS}; SET TimeZone = 'UTC'")
        return raw

    @staticmethod
    def _socket_has_pending_data(raw: psycopg.Connection[Any]) -> bool:
        """Non-blocking check: an idle connection with readable bytes has a server FATAL/EOF."""
        try:
            fd = raw.fileno()
            if fd < 0:
                return True
            readable, _, errored = select.select([fd], [], [fd], 0)
            return bool(readable or errored)
        except (OSError, ValueError, Error):
            return True

    def _acquire(self) -> psycopg.Connection[Any]:
        now = time.monotonic()
        while True:
            with self._mutex:
                raw = self._idle.pop() if self._idle else None
                released_at = self._released_at.pop(id(raw), 0.0) if raw is not None else 0.0
            if raw is None:
                return self._open()
            if raw.closed or raw.broken:
                continue
            if (
                now - released_at < IDLE_PING_AFTER_SECONDS
                and not self._socket_has_pending_data(raw)
            ):
                return raw
            try:
                raw.execute("SELECT 1")  # the server may have restarted since the last use
                return raw
            except Error:
                raw.close()

    def _release(self, raw: psycopg.Connection[Any]) -> None:
        if not raw.closed and raw.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
            try:
                raw.execute("ROLLBACK")
            except Error:
                raw.close()
        with self._mutex:
            if not raw.closed and not raw.broken and len(self._idle) < MAX_IDLE:
                self._idle.append(raw)
                self._released_at[id(raw)] = time.monotonic()
                return
        raw.close()

    @contextmanager
    def connect(self) -> Iterator[Connection]:
        raw = self._acquire()
        try:
            yield Connection(raw)
        finally:
            self._release(raw)

    def close(self) -> None:
        with self._mutex:
            idle, self._idle = self._idle, []
            self._released_at.clear()
        for raw in idle:
            raw.close()
