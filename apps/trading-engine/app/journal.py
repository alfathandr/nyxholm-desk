"""Trading journal of each Exness account.

Exness only answers deals of the last days, and never says where the Stop Loss stood first or how
far a position was in profit. So this module watches the open positions, books every closed one
in the user's own database, and adds what the user writes about it. Every row carries the account
key: another account of the same user has a journal of its own."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from datetime import date, datetime
from decimal import Decimal
from time import monotonic
from typing import TYPE_CHECKING, Any

from app import db
from app.bot.journal import classify_session
from app.domain import fmt_money, utc_now
from app.instruments import is_supported_instrument, normalize_instrument
from app.ledger.origins import ORIGIN_EXTERNAL
from app.ledger.pairing import PairedTrade, pair_trades
from app.timeutil import WIB, parse_ts, wib_day_bounds_utc

if TYPE_CHECKING:
    from app.runtime import TradingRuntime

logger = logging.getLogger("nyxholm.trading.journal")

LOOP_SECONDS = 1.0
FLUSH_SECONDS = 20.0  # how often the best and worst price of an open position are written
SYNC_SECONDS = 600.0  # closed positions are booked this often even if nothing was seen to close
RETRY_SECONDS = 5.0  # while a position that was open here waits for its closing deal
LATE_SECONDS = 60.0  # watched only from here on: the first Stop Loss may have been another one
MIN_SAMPLE = 5  # fewer trades than this say nothing
REENTRY_SECONDS = 600.0
MIN_GROSS = Decimal("0.10")  # below it a cent of rounding would distort the money per price
MAX_ROWS = 20_000
ZERO = Decimal(0)
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

SCHEMA = """
CREATE TABLE IF NOT EXISTS journal_trades (
    account_key TEXT NOT NULL,
    position_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('open', 'closed')),
    instrument TEXT NOT NULL,
    side TEXT NOT NULL,
    volume TEXT NOT NULL,
    entry_price TEXT,
    exit_price TEXT,
    opened_at TEXT,
    closed_at TEXT,
    commission TEXT NOT NULL DEFAULT '0.00',
    swap TEXT NOT NULL DEFAULT '0.00',
    net TEXT,
    currency TEXT NOT NULL DEFAULT '',
    exit_reason TEXT,
    closes BIGINT NOT NULL DEFAULT 0,
    origin TEXT NOT NULL,
    bot_id TEXT NOT NULL,
    bot_name TEXT NOT NULL,
    entry_reason TEXT,
    first_sl TEXT,
    first_tp TEXT,
    last_sl TEXT,
    last_tp TEXT,
    best_price TEXT,
    worst_price TEXT,
    watched_from TEXT,
    PRIMARY KEY (account_key, position_id)
);
CREATE INDEX IF NOT EXISTS idx_journal_trades_closed
    ON journal_trades(account_key, status, closed_at);
CREATE TABLE IF NOT EXISTS journal_changes (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    account_key TEXT NOT NULL,
    position_id TEXT NOT NULL,
    at TEXT NOT NULL,
    field TEXT NOT NULL CHECK (field IN ('sl', 'tp', 'volume')),
    from_value TEXT,
    to_value TEXT
);
CREATE INDEX IF NOT EXISTS idx_journal_changes ON journal_changes(account_key, position_id, id);
CREATE TABLE IF NOT EXISTS journal_notes (
    account_key TEXT NOT NULL,
    position_id TEXT NOT NULL,
    note TEXT NOT NULL,
    rating BIGINT,
    tags_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (account_key, position_id)
);
CREATE TABLE IF NOT EXISTS journal_days (
    account_key TEXT NOT NULL,
    day TEXT NOT NULL,
    note TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (account_key, day)
);
"""


def _dec(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        number = Decimal(str(value))
    except ArithmeticError:
        return None
    return number if number.is_finite() else None


def _text(value: Any) -> str | None:
    """A price as the broker writes it, without the noise of a stored float."""
    number = _dec(value)
    return None if number is None else format(number, "f")


def _canon(symbol: str) -> str:
    return normalize_instrument(symbol) if is_supported_instrument(symbol) else symbol


def _seconds(a: Any, b: Any) -> float | None:
    start, end = parse_ts(a), parse_ts(b)
    return None if start is None or end is None else max(0.0, (end - start).total_seconds())


def _iso(ts: datetime | None) -> str | None:
    """UTC in one fixed form, so that the text sorts like the time."""
    parsed = parse_ts(ts)
    return parsed.isoformat(timespec="seconds") if parsed else None


# -- one trade -------------------------------------------------------------------------------------


def describe(row: dict[str, Any], changes: Sequence[dict[str, Any]] = ()) -> dict[str, Any]:
    """A booked position with everything that follows from its numbers. Money is in the currency
    of the account; what cannot be known stays None."""
    way = 1 if row["side"] == "buy" else -1
    entry, leave = _dec(row["entry_price"]), _dec(row["exit_price"])
    net = _dec(row["net"]) or ZERO
    commission, swap = _dec(row["commission"]) or ZERO, _dec(row["swap"]) or ZERO
    gross = net + commission - swap
    move = (leave - entry) * way if entry is not None and leave is not None else None
    # What one unit of price was worth follows from the trade itself, on any account type.
    worth = gross / move if move and abs(gross) >= MIN_GROSS and gross / move > 0 else None
    first = _dec(row["first_sl"])
    risk = (entry - first) * way if entry is not None and first is not None else None
    if risk is not None and risk <= 0:
        risk = None  # the first Stop Loss already stood in profit

    def reach(price: Any, sign: int) -> dict[str, Any] | None:
        at = _dec(price)
        if at is None or entry is None:
            return None
        if leave is not None and (leave - at) * way * sign > 0:
            at = leave  # between two looks at the price it went on to the level that closed it
        far = (at - entry) * way * sign
        if far < 0:  # it opened at the entry, so it was never on this side of it
            at, far = entry, ZERO
        return {
            "price": _text(at),
            "money": fmt_money(far * worth) if worth is not None else None,
            "r": round(float(far / risk), 2) if risk else None,
        }

    best, worst = reach(row["best_price"], 1), reach(row["worst_price"], -1)
    r = round(float(move / risk), 2) if move is not None and risk else None
    held = _seconds(row["opened_at"], row["closed_at"])
    late = _seconds(row["opened_at"], row["watched_from"])
    watched = late is not None and late <= LATE_SECONDS
    opened = parse_ts(row["opened_at"])

    flags: list[str] = []
    if watched and first is None:
        flags.append("NO_STOP")
    if any(
        c["field"] == "sl"
        and (a := _dec(c["from_value"])) is not None
        and ((b := _dec(c["to_value"])) is None or (b - a) * way < 0)
        for c in changes
    ):
        flags.append("SL_WIDENED")
    if net < 0 and best and best["r"] is not None and best["r"] >= 1:
        flags.append("GAVE_BACK")
    if r is not None and r <= -1.3:
        flags.append("BIG_LOSS")
    if gross > 0 >= net:
        flags.append("FEES_ATE")
    if net < 0 and row["exit_reason"] == "MANUAL_CLOSE" and r is not None and r > -0.8:
        flags.append("CUT_SHORT")
    if net > 0 and r is not None and r >= 2:
        flags.append("GOOD_R")
    return {
        "positionId": row["position_id"],
        "instrument": row["instrument"],
        "side": row["side"],
        "volume": row["volume"],
        "entryPrice": row["entry_price"],
        "exitPrice": row["exit_price"],
        "openedAt": row["opened_at"],
        "closedAt": row["closed_at"],
        "durationSeconds": held,
        "gross": fmt_money(gross),
        "commission": fmt_money(commission),
        "swap": fmt_money(swap),
        "net": fmt_money(net),
        "exitReason": row["exit_reason"] or "UNKNOWN",
        "closes": row["closes"],
        "origin": row["origin"],
        "botId": row["bot_id"],
        "botName": row["bot_name"],
        "entryReason": row["entry_reason"],
        "firstStopLoss": row["first_sl"],
        "firstTakeProfit": row["first_tp"],
        "lastStopLoss": row["last_sl"],
        "lastTakeProfit": row["last_tp"],
        "r": r,
        "best": best,
        "worst": worst,
        "watched": watched,
        "session": classify_session(opened),
        "flags": flags,
        "note": row.get("note") or "",
        "rating": row.get("rating"),
        "tags": json.loads(row.get("tags_json") or "[]"),
    }


def mark_reentries(trades: Iterable[dict[str, Any]]) -> None:
    """A manual entry soon after a manual loss. ``trades`` may come in any order."""
    mine = sorted(
        (t for t in trades if t["origin"] == "MANUAL" and t["openedAt"]),
        key=lambda t: t["openedAt"],
    )
    losses = sorted(
        t["closedAt"]
        for t in mine
        if t.get("closedAt") and (n := _dec(t["net"])) is not None and n < 0
    )
    for t in mine:
        before = [at for at in losses if at < t["openedAt"]]
        if before and (gap := _seconds(before[-1], t["openedAt"])) is not None:
            if gap <= REENTRY_SECONDS:
                t["flags"].append("QUICK_REENTRY")


# -- many trades -----------------------------------------------------------------------------------


def _net(t: dict[str, Any]) -> Decimal:
    return _dec(t["net"]) or ZERO


def _mean(values: Sequence[float]) -> float | None:
    return round(sum(values) / len(values), 2) if values else None


def _sum(trades: Iterable[dict[str, Any]]) -> Decimal:
    return sum((_net(t) for t in trades), ZERO)


def _group_stats(v: Sequence[dict[str, Any]]) -> dict[str, Any]:
    nets = [_net(t) for t in v]
    wins_list = [n for n in nets if n > 0]
    losses_list = [n for n in nets if n < 0]
    won, lost = sum(wins_list, ZERO), -sum(losses_list, ZERO)
    total = peak = drop = ZERO
    for n in nets:
        total += n
        peak = max(peak, total)
        drop = max(drop, peak - total)
    count = len(nets)
    return {
        "trades": count,
        "wins": len(wins_list),
        "net": fmt_money(total),
        "winRate": round(len(wins_list) / count, 4) if count else None,
        "profitFactor": round(float(won / lost), 2) if lost else None,
        "expectancy": fmt_money(total / count) if count else None,
        "maxDrawdown": fmt_money(drop),
        "averageR": _mean([t["r"] for t in v if t["r"] is not None]),
    }


def group(
    trades: Iterable[dict[str, Any]], key: Callable[[dict[str, Any]], str | None]
) -> list[dict[str, Any]]:
    by: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for t in trades:
        if (k := key(t)) is not None:
            by[k].append(t)
    out = [{"key": k, **_group_stats(v)} for k, v in by.items()]
    return sorted(out, key=lambda g: _dec(g["net"]) or ZERO, reverse=True)


def _opened(t: dict[str, Any]) -> datetime | None:
    at = parse_ts(t["openedAt"])
    return at.astimezone(WIB) if at else None


def _hours(t: dict[str, Any]) -> str | None:
    at = _opened(t)
    return f"{at.hour // 3 * 3:02d}" if at else None


def _weekday(t: dict[str, Any]) -> str | None:
    at = _opened(t)
    return WEEKDAYS[at.weekday()] if at else None


def _heatmap(trades: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    cells: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for t in trades:
        wd, hr = _weekday(t), _hours(t)
        if wd is not None and hr is not None:
            cells[(wd, hr)].append(t)
    out = [
        {
            "weekday": wd,
            "hour": hr,
            "trades": len(v),
            "wins": sum(1 for t in v if _net(t) > 0),
            "net": fmt_money(_sum(v)),
        }
        for (wd, hr), v in cells.items()
    ]
    return sorted(out, key=lambda c: (WEEKDAYS.index(c["weekday"]), c["hour"]))


def _excursion(trades: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """MAE/MFE summary and scatter points (capped at latest 200 trades with recorded excursion)."""
    points: list[dict[str, Any]] = []
    mae_win_r: list[float] = []
    mfe_win_r: list[float] = []
    mae_loss_r: list[float] = []
    mfe_loss_r: list[float] = []
    captures: list[float] = []
    gave_back = 0
    count_r = 0
    for t in trades:
        best, worst = t.get("best"), t.get("worst")
        if best is None and worst is None:
            continue
        mae_r = worst["r"] if worst and worst.get("r") is not None else None
        mfe_r = best["r"] if best and best.get("r") is not None else None
        mae_m = worst["money"] if worst and worst.get("money") is not None else None
        mfe_m = best["money"] if best and best.get("money") is not None else None
        if mae_r is None and mfe_r is None and mae_m is None and mfe_m is None:
            continue
        net_val = _net(t)
        if mae_r is not None and mfe_r is not None:
            count_r += 1
            if net_val > 0:
                mae_win_r.append(float(mae_r))
                mfe_win_r.append(float(mfe_r))
            elif net_val < 0:
                mae_loss_r.append(float(mae_r))
                mfe_loss_r.append(float(mfe_r))
        if net_val < 0 and mfe_r is not None and float(mfe_r) >= 1.0:
            gave_back += 1
        if net_val > 0 and mfe_m is not None:
            mfe_dec = _dec(mfe_m)
            if mfe_dec is not None and mfe_dec > 0:
                pct = float(min(Decimal("100"), max(ZERO, (net_val / mfe_dec) * Decimal("100"))))
                captures.append(pct)
        points.append(
            {
                "positionId": t["positionId"],
                "instrument": t["instrument"],
                "side": t["side"],
                "net": t["net"],
                "r": t["r"],
                "maeR": mae_r,
                "mfeR": mfe_r,
                "maeMoney": mae_m,
                "mfeMoney": mfe_m,
            }
        )
    return {
        "count": len(points),
        "countR": count_r,
        "avgMaeWinR": _mean(mae_win_r),
        "avgMfeWinR": _mean(mfe_win_r),
        "avgMaeLossR": _mean(mae_loss_r),
        "avgMfeLossR": _mean(mfe_loss_r),
        "avgCapturePct": round(sum(captures) / len(captures), 1) if captures else None,
        "gaveBackCount": gave_back,
        "points": points[-200:],
    }


def summarize(trades: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Figures over ``trades``, which run from old to new by closing time."""
    nets = [_net(t) for t in trades]
    wins, losses = [n for n in nets if n > 0], [n for n in nets if n < 0]
    won, lost = sum(wins, ZERO), -sum(losses, ZERO)
    total = peak = drop = ZERO
    run = {1: 0, -1: 0}
    longest = {1: 0, -1: 0}
    curve = [ZERO]
    for n in nets:
        total += n
        curve.append(total)
        peak = max(peak, total)
        drop = max(drop, peak - total)
        for sign in (1, -1):
            run[sign] = run[sign] + 1 if n * sign > 0 else 0
            longest[sign] = max(longest[sign], run[sign])

    def money(value: Decimal | None) -> str | None:
        return None if value is None else fmt_money(value)

    def held(sign: int) -> float | None:
        times = [
            t["durationSeconds"]
            for t in trades
            if _net(t) * sign > 0 and t["durationSeconds"] is not None
        ]
        return _mean(times)

    count = len(nets)
    step = max(1, count // 200)
    return {
        "trades": count,
        "wins": len(wins),
        "losses": len(losses),
        "net": fmt_money(total),
        "gross": fmt_money(sum((_dec(t["gross"]) or ZERO for t in trades), ZERO)),
        "commission": fmt_money(sum((_dec(t["commission"]) or ZERO for t in trades), ZERO)),
        "swap": fmt_money(sum((_dec(t["swap"]) or ZERO for t in trades), ZERO)),
        "winRate": round(len(wins) / count, 4) if count else None,
        "profitFactor": round(float(won / lost), 2) if lost else None,
        "expectancy": money(total / count) if count else None,
        "averageWin": money(won / len(wins)) if wins else None,
        "averageLoss": money(-lost / len(losses)) if losses else None,
        "averageR": _mean([t["r"] for t in trades if t["r"] is not None]),
        "tradesWithR": sum(1 for t in trades if t["r"] is not None),
        "largestWin": money(max(wins)) if wins else None,
        "largestLoss": money(min(losses)) if losses else None,
        "maxDrawdown": fmt_money(drop),
        "longestWins": longest[1],
        "longestLosses": longest[-1],
        "averageSecondsWin": held(1),
        "averageSecondsLoss": held(-1),
        "curve": [float(v) for v in (*curve[:-1:step], curve[-1])] if count else [],
        "heatmap": _heatmap(trades),
        "excursion": _excursion(trades),
        "groups": {
            "bot": group(trades, lambda t: t["botId"]),
            "instrument": group(trades, lambda t: t["instrument"]),
            "side": group(trades, lambda t: t["side"]),
            "session": group(trades, lambda t: t["session"] if t["openedAt"] else None),
            "weekday": group(trades, _weekday),
            "hour": group(trades, _hours),
            "exit": group(trades, lambda t: t["exitReason"]),
            "tag": [
                g
                for tag in sorted({x for t in trades for x in t["tags"]})
                for g in group((t for t in trades if tag in t["tags"]), lambda _t, tag=tag: tag)
            ],
        },
    }


def insights(trades: Sequence[dict[str, Any]], stats: dict[str, Any]) -> list[dict[str, Any]]:
    """What stands out, as a code with its numbers. The screen puts it into words. Only counted
    facts: nothing here says what the market will do."""
    out: list[dict[str, Any]] = []
    if stats["trades"] < MIN_SAMPLE:
        return out
    won, lost = _dec(stats["averageWin"]), _dec(stats["averageLoss"])
    if won and lost and stats["wins"] + stats["losses"] >= MIN_SAMPLE:
        need = float(-lost / (won - lost))
        out.append({
            "code": "PAYOFF", "good": stats["winRate"] >= need, "needed": round(need, 4),
            "winRate": stats["winRate"], "averageWin": stats["averageWin"],
            "averageLoss": stats["averageLoss"],
        })  # fmt: skip
    fast, slow = stats["averageSecondsWin"], stats["averageSecondsLoss"]
    if fast and slow and min(stats["wins"], stats["losses"]) >= 3 and slow > fast * 1.5:
        out.append({"code": "HOLDS_LOSERS", "good": False, "win": fast, "loss": slow})
    for name in ("session", "instrument", "bot", "weekday", "hour"):
        ranked = [g for g in stats["groups"][name] if g["trades"] >= MIN_SAMPLE]
        if len(stats["groups"][name]) < 2 or not ranked:
            continue
        for g, good in ((ranked[0], True), (ranked[-1], False)):
            if (_dec(g["net"]) or ZERO) * (1 if good else -1) > 0:
                out.append({"code": "GROUP", "good": good, "by": name, **g})
    for flag in ("NO_STOP", "SL_WIDENED", "GAVE_BACK", "QUICK_REENTRY"):
        hit = [t for t in trades if flag in t["flags"]]
        if len(hit) >= 2:
            net = _sum(hit)
            out.append({
                "code": flag, "good": net >= 0, "trades": len(hit),
                "wins": sum(1 for t in hit if _net(t) > 0), "net": fmt_money(net),
            })  # fmt: skip
    gained = sum((max(ZERO, _dec(t["gross"]) or ZERO) for t in trades), ZERO)
    fees = (_dec(stats["commission"]) or ZERO) - (_dec(stats["swap"]) or ZERO)
    if gained > 0 and fees / gained >= Decimal("0.2"):
        out.append({
            "code": "FEES", "good": False, "fees": fmt_money(fees),
            "share": round(float(fees / gained), 4),
        })  # fmt: skip
    return out


def by_day(trades: Iterable[dict[str, Any]], notes: dict[str, str]) -> list[dict[str, Any]]:
    days: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for t in trades:
        days[_day_of(t["closedAt"])].append(t)
    return [
        {
            "day": d,
            "trades": len(days[d]),
            "wins": sum(1 for t in days[d] if _net(t) > 0),
            "losses": sum(1 for t in days[d] if _net(t) < 0),
            "net": fmt_money(_sum(days[d])),
            "note": notes.get(d, ""),
        }
        for d in sorted({*days, *notes}, reverse=True)
    ]


def _day_of(iso: str) -> str:
    at = parse_ts(iso) or utc_now()
    return at.astimezone(WIB).date().isoformat()


# -- the account -----------------------------------------------------------------------------------


class Journal:
    def __init__(self, rt: TradingRuntime) -> None:
        self._rt = rt
        with rt.store.transaction() as conn:
            conn.executescript(SCHEMA)
        self._key = ""
        self._open: dict[str, dict[str, Any]] = {}
        self._dirty: set[str] = set()
        self._flush_at = 0.0
        self._sync_at = self._retry_at = 0.0
        self._sync_lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="trading-journal")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        with contextlib.suppress(db.Error):
            self._flush()

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(LOOP_SECONDS)
            try:
                gone, now = self.watch(), monotonic()
                # A closing deal may take a moment: until it is booked the position stays here.
                if now >= (self._retry_at if gone else self._sync_at):
                    self._sync_at, self._retry_at = now + SYNC_SECONDS, now + RETRY_SECONDS
                    await self.sync()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # the next round tries again
                logger.warning("Journal round failed: %s", exc)

    # -- watching open positions -------------------------------------------------------------------

    def _switch(self) -> None:
        key = self._rt._origin_account_key()
        if key == self._key:
            return
        self._flush()
        with self._rt.store.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM journal_trades WHERE account_key = ? AND status = 'open'", (key,)
            ).fetchall()
        self._key, self._open = key, {str(r["position_id"]): dict(r) for r in rows}
        self._sync_at = 0.0

    def watch(self) -> bool:
        """Note new positions, moved levels, and how far the price went. True while a position that
        was open here is gone and not booked yet."""
        rt = self._rt
        if rt.real is None or not rt._real_positions_seeded:
            return False
        self._switch()
        now = utc_now().isoformat(timespec="seconds")
        known = dict(rt._known_real_positions)
        for pid, pos in known.items():
            row = self._open.get(pid)
            if row is None:
                self._open[pid] = self._begin(pos, now)
                continue
            for field, value in (("sl", pos.stop_loss), ("tp", pos.take_profit)):
                value = _text(value)
                if _dec(value) != _dec(row[f"last_{field}"]):
                    self._changed(row, field, row[f"last_{field}"], value, now)
            if _dec(pos.volume) != _dec(row["volume_now"] if "volume_now" in row else pos.volume):
                self._changed(row, "volume", row["volume_now"], pos.volume, now)
            row["volume_now"] = pos.volume
            self._reach(row, pos)
        if monotonic() >= self._flush_at:
            self._flush()
        return any(pid not in known for pid in self._open)

    def _reach(self, row: dict[str, Any], pos: Any) -> None:
        quote = self._rt.quote_for_instrument(pos.instrument)
        opened = parse_ts(row["opened_at"])
        if quote is None or (opened and quote.source_timestamp < opened):
            return  # nobody watches this instrument, or the price is from before the entry
        price, way = (quote.bid, 1) if pos.side == "buy" else (quote.ask, -1)
        for field, sign in (("best_price", way), ("worst_price", -way)):
            held = _dec(row[field])
            if held is None or (price - held) * sign > 0:
                row[field] = _text(price)
                self._dirty.add(row["position_id"])

    def _begin(self, pos: Any, now: str) -> dict[str, Any]:
        rt = self._rt
        sl, tp = _text(pos.stop_loss), _text(pos.take_profit)
        row = {
            "account_key": self._key, "position_id": pos.id, "status": "open",
            "instrument": _canon(pos.instrument), "side": pos.side, "volume": pos.volume,
            "entry_price": _text(pos.open_price), "opened_at": _iso(pos.opened_at),
            "first_sl": sl, "last_sl": sl, "first_tp": tp, "last_tp": tp,
            "watched_from": now, **self._maker(pos.id, pos.comment),
        }  # fmt: skip
        with rt.store.transaction() as conn:
            self._insert(conn, row)
            held = conn.execute(
                "SELECT * FROM journal_trades WHERE account_key = ? AND position_id = ?",
                (self._key, pos.id),
            ).fetchone()
        assert held is not None  # noqa: S101 - inserted just above, or there already
        fresh = {**dict(held), "status": "open", "volume_now": pos.volume}
        self._reach(fresh, pos)
        return fresh

    def _changed(
        self, row: dict[str, Any], field: str, old: str | None, new: str | None, now: str
    ) -> None:
        with self._rt.store.transaction() as conn:
            conn.execute(
                "INSERT INTO journal_changes "
                "(account_key, position_id, at, field, from_value, to_value) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (self._key, row["position_id"], now, field, old, new),
            )
            if field != "volume":
                # The first level that was ever set is the plan of the trade.
                conn.execute(
                    f"UPDATE journal_trades SET last_{field} = ?, "  # noqa: S608 - fixed names
                    f"first_{field} = COALESCE(first_{field}, ?) "
                    "WHERE account_key = ? AND position_id = ?",
                    (new, new, self._key, row["position_id"]),
                )
        if field != "volume":
            row[f"last_{field}"] = new
            row[f"first_{field}"] = row[f"first_{field}"] or new

    def _flush(self) -> None:
        self._flush_at = monotonic() + FLUSH_SECONDS
        rows = [self._open[p] for p in self._dirty if p in self._open]
        self._dirty.clear()
        if not rows:
            return
        with self._rt.store.transaction() as conn:
            for r in rows:
                conn.execute(
                    "UPDATE journal_trades SET best_price = ?, worst_price = ? "
                    "WHERE account_key = ? AND position_id = ?",
                    (r["best_price"], r["worst_price"], self._key, r["position_id"]),
                )

    @staticmethod
    def _insert(conn: Any, row: dict[str, Any]) -> None:
        marks = ", ".join("?" for _ in row)
        conn.execute(
            f"INSERT INTO journal_trades ({', '.join(row)}) VALUES ({marks}) "  # noqa: S608
            "ON CONFLICT (account_key, position_id) DO NOTHING",
            tuple(row.values()),
        )

    def _maker(self, position_id: str, comment: str | None = None) -> dict[str, Any]:
        from app.api.router import _bot_fields

        origin = self._rt.origins.get_origin(position_id, comment)
        fields = _bot_fields(self._rt, position_id, origin)
        return {"origin": origin, **fields}

    # -- booking closed positions ------------------------------------------------------------------

    async def sync(self) -> int:
        """Book the closed positions of the days Exness still answers. Safe to repeat: a later deal
        of the same position, such as a swap, updates its row."""
        rt = self._rt
        async with self._sync_lock:
            real = rt.real
            if real is None or not rt._real_positions_seeded:
                return 0
            self._switch()
            key, currency = self._key, real._account_currency()
            page = await real.list_history(limit=MAX_ROWS)
            if rt.real is not real or rt._origin_account_key() != key:
                return 0  # the account was switched while Exness answered
            still_open = set(rt._known_real_positions)
            last: dict[str, Any] = {}
            for item in reversed(page.items):
                if item.position_id and item.exit_reason:
                    last[str(item.position_id)] = item.exit_reason
            done = [
                t
                for pid, t in pair_trades(page.items).items()
                if t.is_closed and t.direction and pid not in still_open and not t.is_partial
            ]
            self._flush()
            booked = self._book(key, currency, done, last)
            for t in done:
                self._open.pop(t.position_id, None)
            return booked

    def _book(
        self, key: str, currency: str, done: list[PairedTrade], reasons: dict[str, Any]
    ) -> int:
        if not done:
            return 0
        with self._rt.store.transaction() as conn:
            ids = [t.position_id for t in done]
            slots = ",".join("?" for _ in ids)
            held = {
                str(r["position_id"]): r
                for r in conn.execute(
                    "SELECT position_id, status, net, commission, swap, exit_reason "  # noqa: S608
                    f"FROM journal_trades WHERE account_key = ? AND position_id IN ({slots})",
                    (key, *ids),
                ).fetchall()
            }
            booked = 0
            for t in done:
                now = {
                    "status": "closed",
                    "exit_price": _text(t.vwap_exit.normalize()) if t.vwap_exit else None,
                    "closed_at": _iso(t.closed_at),
                    "commission": fmt_money(t.commission),
                    "swap": fmt_money(t.swap),
                    "net": fmt_money(t.net_pnl),
                    "currency": currency,
                    "exit_reason": str(reasons.get(t.position_id) or "UNKNOWN"),
                    "closes": t.close_count,
                }
                old = held.get(t.position_id)
                same = ("status", "net", "commission", "swap", "exit_reason")
                if old is not None and all(old[c] == now[c] for c in same):
                    continue
                if old is not None and old["status"] == "closed" and t.opened_at is None:
                    continue  # Exness no longer answers all of its deals: the booked row is better
                booked += 1
                if old is None:
                    row = {
                        "account_key": key, "position_id": t.position_id,
                        "instrument": _canon(t.instrument), "side": t.direction,
                        "volume": format(t.open_volume or t.closed_volume, "f"),
                        "entry_price": _text(t.entry_price), "opened_at": _iso(t.opened_at),
                    }  # fmt: skip
                    self._insert(conn, {**row, **self._maker(t.position_id), **now})
                else:
                    names = ", ".join(f"{c} = ?" for c in now)
                    conn.execute(
                        f"UPDATE journal_trades SET {names} "  # noqa: S608 - fixed names
                        "WHERE account_key = ? AND position_id = ?",
                        (*now.values(), key, t.position_id),
                    )
                self._add_plan(conn, key, t.position_id)
        return booked

    def _add_plan(self, conn: Any, key: str, position_id: str) -> None:
        """What the bot or the AI wrote down when it opened the position."""
        maker = self._maker(position_id)
        plan: dict[str, Any] = {} if maker["origin"] == ORIGIN_EXTERNAL else maker
        bot = conn.execute(
            "SELECT entry_reason, initial_sl, initial_tp, best_price, worst_price "
            "FROM python_bot_positions WHERE account_key = ? AND position_id = ? "
            "ORDER BY opened_at DESC LIMIT 1",
            (key, position_id),
        ).fetchone()
        if bot is not None:
            plan |= {
                "entry_reason": bot["entry_reason"],
                "first_sl": _text(bot["initial_sl"]),
                "first_tp": _text(bot["initial_tp"]),
            }
            row = conn.execute(
                "SELECT best_price, worst_price FROM journal_trades "
                "WHERE account_key = ? AND position_id = ?",
                (key, position_id),
            ).fetchone()
            for c in ("best_price", "worst_price"):  # the bot looks at instruments nobody watches
                if row is not None and row[c] is None:
                    plan[c] = _text(bot[c])
        elif maker["bot_id"] == "ai_autopilot":
            said = conn.execute(
                "SELECT l.analysis FROM trade_journal j "
                "JOIN autopilot_logs l ON l.id = j.cycle_log_id "
                "WHERE j.account_key = ? AND j.position_id = ? LIMIT 1",
                (key, position_id),
            ).fetchone()
            if said is not None and said["analysis"]:
                plan["entry_reason"] = str(said["analysis"])[:2000]
        plan = {k: v for k, v in plan.items() if v is not None}
        if plan:
            conn.execute(
                f"UPDATE journal_trades SET {', '.join(f'{c} = ?' for c in plan)} "  # noqa: S608
                "WHERE account_key = ? AND position_id = ?",
                (*plan.values(), key, position_id),
            )

    # -- reading and writing -----------------------------------------------------------------------

    def _rows(self, key: str, start: date | None, end: date | None) -> list[dict[str, Any]]:
        where, args = ["t.account_key = ?", "t.status = 'closed'"], [key]
        if start:
            where.append("t.closed_at >= ?")
            args.append(str(_iso(wib_day_bounds_utc(start)[0])))
        if end:
            where.append("t.closed_at < ?")
            args.append(str(_iso(wib_day_bounds_utc(end)[1])))
        with self._rt.store.connect() as conn:
            rows = conn.execute(
                "SELECT t.*, n.note, n.rating, n.tags_json FROM journal_trades t "  # noqa: S608
                "LEFT JOIN journal_notes n "
                "ON n.account_key = t.account_key AND n.position_id = t.position_id "
                f"WHERE {' AND '.join(where)} ORDER BY t.closed_at DESC, t.position_id DESC "
                "LIMIT ?",
                (*args, MAX_ROWS),
            ).fetchall()
            changes: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for c in conn.execute(
                "SELECT c.* FROM journal_changes c JOIN journal_trades t "  # noqa: S608
                "ON t.account_key = c.account_key AND t.position_id = c.position_id "
                f"WHERE c.field = 'sl' AND {' AND '.join(where)}",
                tuple(args),
            ).fetchall():
                changes[str(c["position_id"])].append(dict(c))
        out = [describe(dict(r), changes[str(r["position_id"])]) for r in rows]
        mark_reentries(out)
        return out

    def read(
        self,
        *,
        start: date | None = None,
        end: date | None = None,
        instrument: str | None = None,
        bot: str | None = None,
        side: str | None = None,
        result: str | None = None,
        tag: str | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> dict[str, Any]:
        key = self._rt._origin_account_key()
        every = self._rows(key, start, end)
        wanted = {"win": 1, "loss": -1}.get(result or "")
        shown = [
            t
            for t in every
            if (not instrument or t["instrument"] == instrument)
            and (not bot or t["botId"] == bot)
            and (not side or t["side"] == side)
            and (wanted is None or _net(t) * wanted > 0)
            and (not tag or tag in t["tags"])
        ]
        stats = summarize(shown[::-1])
        whole = len(shown) == len(every)
        with self._rt.store.connect() as conn:
            notes = {
                str(r["day"]): str(r["note"])
                for r in conn.execute(
                    "SELECT day, note FROM journal_days WHERE account_key = ? "
                    "AND day >= ? AND day <= ?",
                    (key, (start or date.min).isoformat(), (end or date.max).isoformat()),
                ).fetchall()
            }
            first = conn.execute(
                "SELECT MIN(closed_at) AS at FROM journal_trades "
                "WHERE account_key = ? AND status = 'closed'",
                (key,),
            ).fetchone()
        page = shown[offset : offset + limit]
        real = self._rt.real
        return {
            "currency": real._account_currency() if real is not None else "",
            "since": first["at"] if first else None,
            "summary": stats,
            "insights": insights(shown, stats),
            "days": by_day(shown, notes if whole else {}),
            # What can be chosen in this period, whatever is chosen now.
            "choices": {
                "instruments": sorted({t["instrument"] for t in every}),
                "bots": [
                    {"botId": b, "botName": n}
                    for b, n in sorted({t["botId"]: t["botName"] for t in every}.items())
                ],
                "tags": sorted({x for t in every for x in t["tags"]}),
            },
            "items": page,
            "nextOffset": offset + limit if offset + limit < len(shown) else None,
        }

    def one(self, position_id: str) -> dict[str, Any]:
        """One closed trade with everything that happened on the way."""
        key = self._rt._origin_account_key()
        with self._rt.store.connect() as conn:
            row = conn.execute(
                "SELECT closed_at FROM journal_trades "
                "WHERE account_key = ? AND position_id = ? AND status = 'closed'",
                (key, position_id),
            ).fetchone()
            if row is None:
                raise KeyError(position_id)
            changes = conn.execute(
                "SELECT at, field, from_value, to_value FROM journal_changes "
                "WHERE account_key = ? AND position_id = ? ORDER BY id",
                (key, position_id),
            ).fetchall()
        day = date.fromisoformat(_day_of(str(row["closed_at"])))
        trade = next(t for t in self._rows(key, day, day) if t["positionId"] == position_id)
        steps = [
            {"at": c["at"], "field": c["field"], "from": c["from_value"], "to": c["to_value"]}
            for c in changes
        ]
        return {**trade, "changes": steps}

    def write(
        self, position_id: str, note: str, rating: int | None, tags: list[str]
    ) -> dict[str, Any]:
        self.one(position_id)
        clean = list(dict.fromkeys(t.strip() for t in tags if t.strip()))
        with self._rt.store.transaction() as conn:
            conn.execute(
                "INSERT INTO journal_notes "
                "(account_key, position_id, note, rating, tags_json, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (account_key, position_id) DO UPDATE SET "
                "note = excluded.note, rating = excluded.rating, tags_json = excluded.tags_json, "
                "updated_at = excluded.updated_at",
                (
                    self._rt._origin_account_key(), position_id, note.strip(), rating,
                    json.dumps(clean, ensure_ascii=False), utc_now().isoformat(),
                ),
            )  # fmt: skip
        return self.one(position_id)

    def write_day(self, day: date, note: str) -> dict[str, Any]:
        key, text = self._rt._origin_account_key(), note.strip()
        with self._rt.store.transaction() as conn:
            if text:
                conn.execute(
                    "INSERT INTO journal_days (account_key, day, note, updated_at) "
                    "VALUES (?, ?, ?, ?) ON CONFLICT (account_key, day) DO UPDATE SET "
                    "note = excluded.note, updated_at = excluded.updated_at",
                    (key, day.isoformat(), text, utc_now().isoformat()),
                )
            else:
                conn.execute(
                    "DELETE FROM journal_days WHERE account_key = ? AND day = ?",
                    (key, day.isoformat()),
                )
        return {"day": day.isoformat(), "note": text}
