"""Market-data and backtest persistence in a dedicated SQLite file (default ``market.db``).

These tables live outside ``trading.db`` on purpose: Reset Season never touches them, and
backtest rows are always tagged ``source='backtest'`` so they can never be confused with live
or demo ledger rows.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from app.backtest.bars import Bar

SCHEMA = """
CREATE TABLE IF NOT EXISTS market_candles (
    account_key TEXT NOT NULL,
    symbol TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    ts_open INTEGER NOT NULL,
    o REAL NOT NULL,
    h REAL NOT NULL,
    l REAL NOT NULL,
    c REAL NOT NULL,
    tick_volume REAL NOT NULL DEFAULT 0,
    spread REAL,
    source TEXT NOT NULL DEFAULT 'exness_rest',
    PRIMARY KEY (account_key, symbol, timeframe, ts_open)
);
CREATE TABLE IF NOT EXISTS market_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    account_key TEXT NOT NULL,
    symbol TEXT NOT NULL,
    bid REAL NOT NULL,
    ask REAL NOT NULL,
    spread REAL NOT NULL,
    orderbook_imbalance REAL,
    whale_walls TEXT
);
CREATE INDEX IF NOT EXISTS idx_market_snapshots_lookup
    ON market_snapshots (account_key, symbol, ts);
CREATE TABLE IF NOT EXISTS backtest_runs (
    id TEXT PRIMARY KEY,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('fast', 'ai_replay')),
    status TEXT NOT NULL
        CHECK (status IN ('queued', 'running', 'done', 'failed', 'cancelled')),
    params TEXT NOT NULL,
    profile_key TEXT,
    symbol TEXT NOT NULL,
    from_ts INTEGER NOT NULL,
    to_ts INTEGER NOT NULL,
    summary TEXT,
    equity TEXT,
    progress REAL NOT NULL DEFAULT 0,
    error TEXT,
    source TEXT NOT NULL DEFAULT 'backtest'
);
CREATE TABLE IF NOT EXISTS backtest_trades (
    run_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    ticket TEXT NOT NULL,
    group_id TEXT NOT NULL,
    side TEXT NOT NULL,
    volume REAL NOT NULL,
    entry_price REAL NOT NULL,
    exit_price REAL NOT NULL,
    open_ts INTEGER NOT NULL,
    close_ts INTEGER NOT NULL,
    net_pnl REAL NOT NULL,
    r_multiple REAL,
    exit_reason TEXT NOT NULL,
    payload TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'backtest',
    PRIMARY KEY (run_id, seq)
);
CREATE TABLE IF NOT EXISTS backtest_decisions (
    run_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    bar_ts INTEGER NOT NULL,
    action TEXT NOT NULL,
    reason TEXT,
    ai_model TEXT,
    ai_effort TEXT,
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    raw TEXT,
    source TEXT NOT NULL DEFAULT 'backtest',
    PRIMARY KEY (run_id, seq)
);
"""

RUN_STATUSES = ("queued", "running", "done", "failed", "cancelled")


def default_market_db_path() -> Path:
    return Path(os.environ.get("TRADING_DATA_DIR", "/data")) / "market.db"


class MarketStore:
    """Thread-safe sqlite3 wrapper for candles, snapshots and backtest results."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else default_market_db_path()
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        if str(self.path) != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                yield self._conn
                self._conn.commit()
            except BaseException:
                self._conn.rollback()
                raise

    def _query(self, sql: str, args: Sequence[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._conn.execute(sql, args).fetchall())

    # ---- candles -------------------------------------------------------------------------
    def upsert_candles(
        self,
        account_key: str,
        symbol: str,
        timeframe: str,
        bars: Iterable[Bar],
        source: str = "exness_rest",
    ) -> int:
        rows = [
            (account_key, symbol, timeframe, b.ts, b.o, b.h, b.lo, b.c, b.volume, b.spread, source)
            for b in bars
        ]
        if not rows:
            return 0
        with self.tx() as conn:
            conn.executemany(
                """
                INSERT INTO market_candles
                    (account_key, symbol, timeframe, ts_open, o, h, l, c, tick_volume, spread,
                     source)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_key, symbol, timeframe, ts_open) DO UPDATE SET
                    o = excluded.o, h = excluded.h, l = excluded.l, c = excluded.c,
                    tick_volume = excluded.tick_volume,
                    spread = COALESCE(excluded.spread, market_candles.spread),
                    source = excluded.source
                """,
                rows,
            )
        return len(rows)

    def load_candles(
        self,
        account_key: str,
        symbol: str,
        timeframe: str,
        from_ts: int | None = None,
        to_ts: int | None = None,
        limit: int | None = None,
    ) -> list[Bar]:
        sql = (
            "SELECT ts_open, o, h, l, c, tick_volume, spread FROM market_candles "
            "WHERE account_key = ? AND symbol = ? AND timeframe = ?"
        )
        args: list[Any] = [account_key, symbol, timeframe]
        if from_ts is not None:
            sql += " AND ts_open >= ?"
            args.append(int(from_ts))
        if to_ts is not None:
            sql += " AND ts_open < ?"
            args.append(int(to_ts))
        sql += " ORDER BY ts_open"
        if limit is not None:
            sql += " LIMIT ?"
            args.append(int(limit))
        return [
            Bar(int(r[0]), r[1], r[2], r[3], r[4], r[5] or 0.0, r[6])
            for r in self._query(sql, args)
        ]

    def count_candles(
        self, account_key: str, symbol: str, timeframe: str, from_ts: int, to_ts: int
    ) -> int:
        rows = self._query(
            "SELECT COUNT(*) FROM market_candles WHERE account_key = ? AND symbol = ? "
            "AND timeframe = ? AND ts_open >= ? AND ts_open < ?",
            (account_key, symbol, timeframe, int(from_ts), int(to_ts)),
        )
        return int(rows[0][0]) if rows else 0

    def last_candle_ts(self, account_key: str, symbol: str, timeframe: str) -> int | None:
        rows = self._query(
            "SELECT MAX(ts_open) FROM market_candles "
            "WHERE account_key = ? AND symbol = ? AND timeframe = ?",
            (account_key, symbol, timeframe),
        )
        return int(rows[0][0]) if rows and rows[0][0] is not None else None

    def candle_coverage(self, account_key: str, symbol: str) -> list[dict[str, Any]]:
        rows = self._query(
            "SELECT timeframe, COUNT(*), MIN(ts_open), MAX(ts_open) FROM market_candles "
            "WHERE account_key = ? AND symbol = ? GROUP BY timeframe",
            (account_key, symbol),
        )
        return [
            {"timeframe": r[0], "count": int(r[1]), "fromTs": int(r[2]), "toTs": int(r[3])}
            for r in rows
        ]

    # ---- snapshots -----------------------------------------------------------------------
    def insert_snapshot(self, account_key: str, symbol: str, row: dict[str, Any]) -> None:
        walls = row.get("whaleWalls")
        imb = row.get("orderbookImbalance")
        bid = float(row["bid"])
        ask = float(row["ask"])
        spread = float(row["spread"]) if row.get("spread") is not None else ask - bid
        with self.tx() as conn:
            conn.execute(
                "INSERT INTO market_snapshots (ts, account_key, symbol, bid, ask, spread, "
                "orderbook_imbalance, whale_walls) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    int(row["ts"]),
                    account_key,
                    symbol,
                    bid,
                    ask,
                    spread,
                    float(imb) if imb is not None else None,
                    json.dumps(walls) if walls is not None else None,
                ),
            )

    def load_snapshots(
        self, account_key: str, symbol: str, from_ts: int, to_ts: int
    ) -> list[dict[str, Any]]:
        rows = self._query(
            "SELECT ts, bid, ask, spread, orderbook_imbalance, whale_walls FROM market_snapshots "
            "WHERE account_key = ? AND symbol = ? AND ts >= ? AND ts < ? ORDER BY ts",
            (account_key, symbol, int(from_ts), int(to_ts)),
        )
        return [
            {
                "ts": int(r[0]),
                "bid": r[1],
                "ask": r[2],
                "spread": r[3],
                "orderbookImbalance": r[4],
                "whaleWalls": json.loads(r[5]) if r[5] else None,
            }
            for r in rows
        ]

    def snapshot_count(self, account_key: str, symbol: str) -> int:
        rows = self._query(
            "SELECT COUNT(*) FROM market_snapshots WHERE account_key = ? AND symbol = ?",
            (account_key, symbol),
        )
        return int(rows[0][0])

    # ---- runs ----------------------------------------------------------------------------
    def create_run(
        self,
        *,
        mode: str,
        params: dict[str, Any],
        profile_key: str | None,
        symbol: str,
        from_ts: int,
        to_ts: int,
    ) -> str:
        run_id = f"bt_{uuid.uuid4().hex[:16]}"
        now = int(time.time())
        with self.tx() as conn:
            conn.execute(
                "INSERT INTO backtest_runs (id, created_at, updated_at, mode, status, params, "
                "profile_key, symbol, from_ts, to_ts, source) "
                "VALUES (?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, 'backtest')",
                (run_id, now, now, mode, json.dumps(params), profile_key, symbol, from_ts, to_ts),
            )
        return run_id

    def update_run(self, run_id: str, **fields: Any) -> None:
        allowed = {"status", "summary", "equity", "progress", "error"}
        sets: list[str] = []
        args: list[Any] = []
        for key, val in fields.items():
            if key not in allowed:
                raise ValueError(f"unknown run field {key}")
            if key == "status" and val not in RUN_STATUSES:
                raise ValueError(f"invalid status {val}")
            sets.append(f"{key} = ?")
            args.append(json.dumps(val) if key in ("summary", "equity") else val)
        sets.append("updated_at = ?")
        args.append(int(time.time()))
        args.append(run_id)
        with self.tx() as conn:
            conn.execute(f"UPDATE backtest_runs SET {', '.join(sets)} WHERE id = ?", args)  # noqa: S608

    @staticmethod
    def _run_row(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": r["id"],
            "createdAt": r["created_at"],
            "updatedAt": r["updated_at"],
            "mode": r["mode"],
            "status": r["status"],
            "params": json.loads(r["params"]),
            "profileKey": r["profile_key"],
            "symbol": r["symbol"],
            "fromTs": r["from_ts"],
            "toTs": r["to_ts"],
            "summary": json.loads(r["summary"]) if r["summary"] else None,
            "progress": r["progress"],
            "error": r["error"],
            "source": r["source"],
        }

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        rows = self._query("SELECT * FROM backtest_runs WHERE id = ?", (run_id,))
        if not rows:
            return None
        out = self._run_row(rows[0])
        out["equity"] = json.loads(rows[0]["equity"]) if rows[0]["equity"] else []
        return out

    def list_runs(self, limit: int = 50, symbol: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM backtest_runs"
        args: list[Any] = []
        if symbol:
            sql += " WHERE symbol = ?"
            args.append(symbol)
        sql += " ORDER BY created_at DESC, rowid DESC LIMIT ?"
        args.append(int(limit))
        return [self._run_row(r) for r in self._query(sql, args)]

    def mark_stale_runs_failed(self) -> int:
        """Runs left queued/running by a previous process can never finish: fail them."""
        with self.tx() as conn:
            cur = conn.execute(
                "UPDATE backtest_runs SET status = 'failed', error = 'interrupted_by_restart' "
                "WHERE status IN ('queued', 'running')"
            )
            return cur.rowcount

    def replace_trades(self, run_id: str, trades: Sequence[dict[str, Any]]) -> None:
        rows = [
            (
                run_id,
                i,
                t["ticket"],
                t["groupId"],
                t["side"],
                t["volume"],
                t["entryPrice"],
                t["exitPrice"],
                t["openTs"],
                t["closeTs"],
                t["netPnl"],
                t.get("rMultiple"),
                t["exitReason"],
                json.dumps(t),
            )
            for i, t in enumerate(trades)
        ]
        with self.tx() as conn:
            conn.execute("DELETE FROM backtest_trades WHERE run_id = ?", (run_id,))
            conn.executemany(
                "INSERT INTO backtest_trades (run_id, seq, ticket, group_id, side, volume, "
                "entry_price, exit_price, open_ts, close_ts, net_pnl, r_multiple, exit_reason, "
                "payload, source) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'backtest')",
                rows,
            )

    def load_trades(self, run_id: str) -> list[dict[str, Any]]:
        rows = self._query(
            "SELECT payload FROM backtest_trades WHERE run_id = ? ORDER BY seq", (run_id,)
        )
        return [json.loads(r[0]) for r in rows]

    def append_decision(self, run_id: str, seq: int, d: dict[str, Any]) -> None:
        with self.tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO backtest_decisions (run_id, seq, bar_ts, action, reason, "
                "ai_model, ai_effort, tokens_in, tokens_out, raw, source) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'backtest')",
                (
                    run_id,
                    seq,
                    int(d["barTs"]),
                    str(d.get("action", "hold")),
                    d.get("reason"),
                    d.get("model"),
                    d.get("effort"),
                    int(d.get("tokensIn") or 0),
                    int(d.get("tokensOut") or 0),
                    json.dumps(d.get("raw")) if d.get("raw") is not None else None,
                ),
            )

    def load_decisions(self, run_id: str) -> list[dict[str, Any]]:
        rows = self._query(
            "SELECT * FROM backtest_decisions WHERE run_id = ? ORDER BY seq", (run_id,)
        )
        return [
            {
                "seq": r["seq"],
                "barTs": r["bar_ts"],
                "action": r["action"],
                "reason": r["reason"],
                "model": r["ai_model"],
                "effort": r["ai_effort"],
                "tokensIn": r["tokens_in"],
                "tokensOut": r["tokens_out"],
                "raw": json.loads(r["raw"]) if r["raw"] else None,
            }
            for r in rows
        ]
