"""Guest board of the public page: prices, positions, trades of today and decisions.

Everything here is an allowlist. The models below are the only thing a guest can receive, and each
field is filled explicitly. Nothing in them may reveal the account type, the account or bot mode,
money of the account, identifiers of the broker or limits. Unknown values are ``None``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

from app import db
from app.domain import ZERO, fmt_money, fmt_price, parse_decimal, utc_now
from app.instruments import (
    SUPPORTED_INSTRUMENTS,
    CanonicalInstrument,
    InstrumentProfile,
    evaluate_market_hours,
    get_instrument_profile,
    is_supported_instrument,
    normalize_instrument,
)
from app.ledger.pairing import CLOSE_KINDS, pair_trades
from app.public_chart import (
    _PRIVATE_COMMENTARY,
    PublicAutopilotCommentary,
    PublicChartActivity,
    PublicChartDecision,
    _public_commentary,
)
from app.public_ids import PublicIds, load_or_create_key
from app.schemas.trading import CENT_ACCOUNT_CURRENCIES, TradingExitReason, TradingSide
from app.timeutil import parse_ts, wib_day_start

if TYPE_CHECKING:
    from app.runtime import TradingRuntime
    from app.schemas.trading import TradingHistoryItem, TradingPosition

logger = logging.getLogger("nyxholm.trading.public_board")

BoardBot = Literal["ai_autopilot", "mm_hunter", "trend_runner", "manual"]
_BOTS: tuple[BoardBot, ...] = (
    "ai_autopilot",
    "mm_hunter",
    "trend_runner",
    "manual",
)
StopKind = Literal["sl", "break_even", "sl_plus"]
Outcome = Literal["executed", "hold", "skipped", "error", "guard"]

SPARK_BARS = 48
SPARK_TTL_SECONDS = 60.0
MAX_TRADES = 50
MAX_DECISIONS = 40
TRADES_TTL_SECONDS = 10.0
MAX_HISTORY_PAGES = 5
FETCH_TIMEOUT_SECONDS = 4.0
# The Python bots share this candle cache and read up to 300 bars. Asking for fewer would shorten
# the history they see, so guests always ask for more.
HUB_CANDLES = 500
CENT = Decimal("100")


class _Guest(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, extra="forbid", allow_inf_nan=False
    )


class BoardAutopilot(_Guest):
    phase: Literal["off", "active", "winding_down"]
    running: bool
    guarding: bool
    last_cycle_at: datetime | None
    next_cycle_at: datetime | None


class BoardInstrument(_Guest):
    symbol: CanonicalInstrument
    digits: int
    price: str | None
    change_pct: float | None
    spark: list[float]
    watched: bool
    market_open: bool | None
    is_stale: bool


class BoardPosition(_Guest):
    id: str
    symbol: CanonicalInstrument
    bot_id: BoardBot | None
    side: TradingSide
    volume: str | None
    entry_price: str
    current_price: str | None
    stop_loss: str | None
    take_profit: str | None
    stop_kind: StopKind
    pnl_usd: str | None
    r_multiple: float | None
    opened_at: datetime


class BoardTrade(_Guest):
    id: str
    symbol: CanonicalInstrument
    bot_id: BoardBot | None
    side: TradingSide
    volume: str | None
    entry_price: str | None
    exit_price: str | None
    exit_reason: TradingExitReason | None
    pnl_usd: str | None
    closed_at: datetime


class BoardDecision(_Guest):
    id: str
    symbol: CanonicalInstrument | None
    bot_id: BoardBot
    cycle: int | None
    at: datetime
    price: str | None
    outcome: Outcome
    market: str | None
    positions: str | None
    decision: str | None
    actions: list[str]


class PublicBoard(_Guest):
    updated_at: datetime
    active_instrument: CanonicalInstrument
    chat: bool
    autopilot: BoardAutopilot
    instruments: list[BoardInstrument]
    positions: list[BoardPosition]
    trades: list[BoardTrade]
    decisions: list[BoardDecision]


# -- text ----------------------------------------------------------------------------------------

# On top of _PRIVATE_COMMENTARY: words and figures that would tell a guest the mode, the account
# type, money or a limit.
_BOARD_PRIVATE = re.compile(
    r"""
    \b(?:broker|exness|mt4|mt5|margin|cent|usc|simulasi|simulator|drawdown|deposit|withdraw(?:al)?|
        penarikan|mandat|dana)\b
    | (?<!lower\ )(?<!upper\ )(?<!long\ )\bshadow\b
    | \breal\b(?![\s-]*time)
    | (?<!harga\ )\blive\b(?!\s+(?:price|quote|chart|market))
    | \bp\s?[/&]\s?l\b
    | \b(?:laba|rugi|untung|profit|loss|cuan)\b[^.;\n]{0,12}?\d
    | [+-]\s?(?:\$|usd\s?)\s?\d | [+-]\s?\d[\d.,]*\s?(?:usd|dolar|dollar)\b
    | \bris(?:k|iko)\b[^.;\n]{0,20}?\d+(?:[.,]\d+)?\s?(?:%|usd)
    | \b(?:maks(?:imal|imum)?|max(?:imum)?|batas)\s+\d
    | \b(?:vol(?:ume)?|size|ukuran)\s*[:=]?\s*\d
    | \#\s?\d{5,}
    """,
    re.IGNORECASE | re.VERBOSE,
)
_MAX_TEXT = 600


def private_words(rt: TradingRuntime) -> tuple[str, ...]:
    """Name and numbers of the connected account; no pattern can know these."""
    creds = rt.active_credentials
    raw = [rt.settings.exness_account_id]
    if creds is not None:
        raw += [creds.account_id, creds.alias, creds.gateway_account_id]
    return tuple({w.strip().casefold() for w in raw if w and len(w.strip()) >= 3})


def public_text(raw: str | None, private: Iterable[str] = ()) -> str | None:
    """``raw`` when a guest may read it, else ``None``. The text itself is never edited."""
    if not raw:
        return None
    text = raw.strip()
    norm = unicodedata.normalize("NFKC", text)
    if (
        not 0 < len(text) <= _MAX_TEXT
        or any(unicodedata.category(c) in ("Cc", "Cf") for c in norm)
        or _PRIVATE_COMMENTARY.search(norm)
        or _BOARD_PRIVATE.search(norm)
    ):
        return None
    folded = norm.casefold()
    return None if any(w in folded for w in private) else text


def guest_activity(rt: TradingRuntime, activity: PublicChartActivity) -> PublicChartActivity:
    """The chart view with every AI sentence held to the rule of the board."""
    private = private_words(rt)

    def commentary(d: PublicChartDecision) -> PublicAutopilotCommentary | None:
        if d.commentary is None:
            return None
        kept = {
            k: text for k, v in d.commentary.model_dump().items()
            if (text := public_text(v, private)) is not None
        }
        return PublicAutopilotCommentary(**kept) if kept else None

    return activity.model_copy(update={
        "decisions": [
            d.model_copy(update={"commentary": commentary(d)}) for d in activity.decisions
        ],
        "plan_visuals": [
            v.model_copy(update={
                "label": public_text(v.label, private),
                "strategy_tag": public_text(v.strategy_tag, private),
            })
            for v in activity.plan_visuals
        ],
    })


# Fixed sentences: the audit detail names thresholds, limits and modes, so it is never forwarded.
_GUARD_HOLD = "Entry ditahan oleh aturan pengaman."
_SKIP_TEXT = {
    "NO_SETUP": "Belum ada setup yang sesuai.",
    "NO_HTF_ALIGNMENT": "Arah timeframe besar belum searah.",
    "BLOCKED_HTF_OPPOSING": "Arah timeframe besar berlawanan.",
    "BLOCKED_HOSTILE_REGIME": "Kondisi pasar tidak cocok untuk strategi ini.",
    "BLOCKED_SPREAD_RATIO": "Spread terlalu lebar.",
    "BLOCKED_SESSION": "Di luar jam sesi strategi.",
    "BLOCKED_SCHEDULE": "Di luar jadwal bot.",
    "BLOCKED_BLACKOUT": "Menunggu jendela rilis berita selesai.",
    "BLOCKED_STALE_QUOTE": "Harga belum segar.",
    "BLOCKED_NO_DATA": "Data harga belum cukup.",
    "BLOCKED_CONFLICT_DIRECTION": "Arahnya berlawanan dengan posisi yang ada.",
    "BLOCKED_DIRECTION_COOLDOWN": "Jeda sebelum entry ke arah yang sama.",
    "BLOCKED_COOLDOWN": "Jeda setelah trade sebelumnya.",
}


def _skip_text(reason: str | None) -> str | None:
    if not reason:
        return None
    if reason in _SKIP_TEXT:
        return _SKIP_TEXT[reason]
    return _GUARD_HOLD if reason.startswith(("BLOCKED_", "NO_LIVE")) else None


# -- numbers -------------------------------------------------------------------------------------


def _dec(raw: Any) -> Decimal | None:
    try:
        value = parse_decimal(raw)
    except (ValueError, TypeError):
        return None
    return value if value.is_finite() else None


def _price(raw: Any, prof: InstrumentProfile) -> str | None:
    """Digits of the instrument, not of the broker symbol: those differ per account type."""
    value = _dec(raw)
    return fmt_price(value, prof.point_digits) if value is not None and value > ZERO else None


@dataclass(frozen=True)
class LotScale:
    """Turns lots of the connected account into standard lots."""

    factor: Decimal | None

    @classmethod
    def of(cls, rt: TradingRuntime) -> LotScale:
        kind = rt.active_account_type()
        if kind == "standard_cent":
            return cls(Decimal(1) / CENT)
        if kind == "unknown":
            currency = rt._real_currency()  # noqa: SLF001
            return cls(Decimal(1) / CENT if currency in CENT_ACCOUNT_CURRENCIES else None)
        return cls(Decimal(1))

    def standard(self, raw: Any, prof: InstrumentProfile) -> Decimal | None:
        """Standard lots, or ``None`` when only a cent account can hold that size: the figure
        itself would then tell the account type."""
        lots = _dec(raw)
        if lots is None or lots <= ZERO or self.factor is None:
            return None
        std = lots * self.factor
        return std if std >= prof.volume_min and std % prof.volume_step == ZERO else None


def _pnl(
    std: Decimal | None, entry: Decimal | None, exit_: Decimal | None, side: str,
    prof: InstrumentProfile,
) -> Decimal | None:
    """Price result in USD. Every supported instrument is quoted in USD."""
    if std is None or entry is None or exit_ is None:
        return None
    move = exit_ - entry if side == "buy" else entry - exit_
    return std * move * prof.contract_size


def _canon(raw: str | None) -> CanonicalInstrument | None:
    return normalize_instrument(raw) if raw and is_supported_instrument(raw) else None


def _r_multiple(
    entry: Decimal, now: Decimal | None, sl0: Decimal | None, side: str
) -> float | None:
    if now is None or sl0 is None or sl0 <= ZERO:
        return None
    risk = entry - sl0 if side == "buy" else sl0 - entry
    if risk <= ZERO:
        return None
    move = now - entry if side == "buy" else entry - now
    return round(float(move / risk), 2)


def _stop_kind(
    recorded: str | None, entry: Decimal, sl: Decimal | None, side: str, prof: InstrumentProfile
) -> StopKind:
    if sl is None:
        return "sl"
    locked = sl - entry if side == "buy" else entry - sl
    if locked < ZERO:
        return "sl"
    if recorded in ("break_even", "sl_plus"):
        return recorded  # type: ignore[return-value]
    return "sl_plus" if locked > prof.sl_plus_buffer else "break_even"


# -- builder -------------------------------------------------------------------------------------


class PublicBoardBuilder:
    def __init__(self, rt: TradingRuntime) -> None:
        self._rt = rt
        self._ids: PublicIds | None = None
        self._spark: dict[tuple[str, float], tuple[float, list[float], float | None]] = {}
        self._trades: tuple[tuple[str, ...], float, list[BoardTrade]] | None = None
        self._lock = asyncio.Lock()

    @property
    def ids(self) -> PublicIds:
        if self._ids is None:
            s = self._rt.settings
            self._ids = PublicIds(load_or_create_key(s.data_dir, s.public_id_key))
        return self._ids

    async def build(self, *, chat: bool = False, now: datetime | None = None) -> PublicBoard:
        ts = now or utc_now()
        rt = self._rt
        async with self._lock:
            adapter = rt.active_adapter()
            mode = adapter.mode
            account = rt._origin_account_key()  # noqa: SLF001
            private = private_words(rt)
            instruments, positions = await asyncio.gather(
                asyncio.gather(*(self._instrument(c, ts) for c in SUPPORTED_INSTRUMENTS)),
                adapter.list_positions(rt.market_data.latest_tick),
            )
            scale = LotScale.of(rt)
            open_ids = {str(p.id) for p in positions}
            state = rt.autopilot.get_state(log_limit=1, now=ts)
            return PublicBoard(
                updated_at=ts,
                active_instrument=normalize_instrument(rt.market_data.instrument),
                chat=chat,
                autopilot=BoardAutopilot(
                    phase=state.phase,
                    running=state.running,
                    guarding=state.active_guard_mode or state.phase == "winding_down",
                    last_cycle_at=state.last_cycle_at,
                    next_cycle_at=state.next_cycle_at,
                ),
                instruments=list(instruments),
                positions=[
                    view
                    for p in positions
                    if (view := self._position(p, mode, account, scale)) is not None
                ],
                trades=await self._trades_today(adapter, mode, account, scale, open_ids, ts),
                decisions=self._decisions(mode, account, private),
            )

    # -- instruments -------------------------------------------------------------------------

    def _watched(self, canon: str) -> bool:
        rt = self._rt
        if rt.store.get_autopilot_config().enabled and canon == normalize_instrument(
            rt.market_data.instrument
        ):
            return True
        eng = rt.pybots
        for bot in _BOTS:
            if bot in ("ai_autopilot", "manual"):
                continue
            st = eng.store.get_state(bot)
            if not st or not st["enabled"] or st["paused"]:
                continue
            if canon in {normalize_instrument(i) for i in eng.config(bot)[0].instruments}:
                return True
        return False

    async def _history(self, canon: str, now: datetime) -> tuple[list[float], float | None]:
        """(closes of finished H1 bars, today's open), kept for a minute: also when empty."""
        day = wib_day_start(now).timestamp()
        key, mono = (canon, day), time.monotonic()
        hit = self._spark.get(key)
        if hit is not None and mono - hit[0] < SPARK_TTL_SECONDS:
            return hit[1], hit[2]
        try:
            async with asyncio.timeout(FETCH_TIMEOUT_SECONDS):
                bars = await self._rt.pybots.hub.candles(canon, "H1", HUB_CANDLES)
        except Exception as exc:
            logger.debug("guest history of %s unavailable: %s", canon, type(exc).__name__)
            bars = []
        closes = [b.c for b in bars if b.t + 3600 <= now.timestamp()][-SPARK_BARS:]
        opened = next((b.o for b in bars if day <= b.t <= now.timestamp()), None)
        self._spark = {k: v for k, v in self._spark.items() if k[1] == day}
        self._spark[key] = (mono, closes, opened)
        return closes, opened

    async def _instrument(self, canon: CanonicalInstrument, now: datetime) -> BoardInstrument:
        prof = get_instrument_profile(canon)
        quote = None
        try:
            async with asyncio.timeout(FETCH_TIMEOUT_SECONDS):
                quote = await self._rt.pybots.hub.quote(canon)
        except Exception as exc:
            logger.debug("guest quote of %s unavailable: %s", canon, type(exc).__name__)
        spark, opened = await self._history(canon, now)
        change = None
        if quote is not None and opened is not None and opened > 0:
            change = round((quote.bid - opened) / opened * 100, 2)
        try:
            is_open: bool | None = evaluate_market_hours(canon, now=now).is_open
        except Exception:  # pragma: no cover - defensive
            is_open = None
        limit = self._rt.store.get_risk_limits(instrument=canon).max_quote_age_ms
        return BoardInstrument(
            symbol=canon,
            digits=prof.point_digits,
            price=_price(quote.bid, prof) if quote is not None else None,
            change_pct=change,
            spark=spark,
            watched=self._watched(canon),
            market_open=is_open,
            is_stale=quote is None or quote.age_ms(now.timestamp()) > limit,
        )

    # -- positions and trades ----------------------------------------------------------------

    def _owner(self, pid: str, comment: str | None, account: str) -> BoardBot | None:
        """Same source as ``_bot_fields`` of the owner's API, but an unknown owner stays unknown."""
        rt = self._rt
        bot = rt.pybots.store.owner_of(account, pid)
        origin = rt.origins.get_origin(pid, comment)
        if bot is not None or origin == "PYTHON_BOT":
            return bot if bot in _BOTS else None  # type: ignore[return-value]
        return "ai_autopilot" if origin == "AI_AUTOPILOT" else "manual"

    def _bot_row(self, account: str, pid: str) -> dict[str, Any] | None:
        return self._rt.pybots.store.position_by_pid(account, pid)

    def _activity(self, mode: str, pid: str, stop_loss: Decimal | None) -> tuple[Any, str | None]:
        """(stop loss at entry, recorded kind of the current stop) from the AI's own events."""
        with self._rt.store.connect() as conn:
            first = conn.execute(
                "SELECT stop_loss FROM chart_activity WHERE mode = ? AND position_id = ? "
                "AND kind = 'open' AND request_id IS NULL ORDER BY rowid LIMIT 1",
                (mode, pid),
            ).fetchone()
            kind = None
            if stop_loss is not None:
                kind = conn.execute(
                    "SELECT kind FROM chart_activity WHERE mode = ? AND position_id = ? "
                    "AND kind IN ('open', 'sl', 'break_even', 'sl_plus') AND stop_loss = ? "
                    "AND request_id IS NULL ORDER BY rowid DESC LIMIT 1",
                    (mode, pid, float(stop_loss)),
                ).fetchone()
        return first["stop_loss"] if first else None, kind["kind"] if kind else None

    def _position(
        self, p: TradingPosition, mode: str, account: str, scale: LotScale
    ) -> BoardPosition | None:
        canon = _canon(p.instrument)
        entry = _dec(p.open_price)
        if canon is None or entry is None or entry <= ZERO:
            return None
        prof, pid = get_instrument_profile(canon), str(p.id)
        # The adapters fall back to the entry price without a quote; a guest gets null instead.
        tick = self._rt.quote_for_instrument(canon)
        now_px = None if tick is None else (tick.bid if p.side == "buy" else tick.ask)
        sl = _dec(p.stop_loss)
        sl = sl if sl is not None and sl > ZERO else None
        sl0, kind = self._activity(mode, pid, sl)
        row = self._bot_row(account, pid)
        if row is not None:
            sl0 = row["initial_sl"]
            kind = {"be_plus": "break_even", "trailing": "sl_plus"}.get(row["sl_state"])
        else:
            ctx = self._rt.autopilot._trade_context_by_pos_id.get(pid) or {}  # noqa: SLF001
            sl0 = ctx.get("initialStopLoss") or sl0
        std = scale.standard(p.volume, prof)
        pnl = _pnl(std, entry, now_px, p.side, prof)
        return BoardPosition(
            id=self.ids.make("p", account, pid),
            symbol=canon,
            bot_id=self._owner(pid, p.comment, account),
            side=p.side,
            volume=fmt_money(std) if std is not None else None,
            entry_price=fmt_price(entry, prof.point_digits),
            current_price=_price(now_px, prof),
            stop_loss=_price(sl, prof),
            take_profit=_price(p.take_profit, prof),
            stop_kind=_stop_kind(kind, entry, sl, p.side, prof),
            pnl_usd=fmt_money(pnl) if pnl is not None else None,
            r_multiple=_r_multiple(entry, now_px, _dec(sl0), p.side),
            opened_at=p.opened_at,
        )

    def _public_ledger_start(self, mode: str) -> datetime | None:
        with self._rt.store.connect() as conn:
            row = conn.execute(
                "SELECT started_at FROM trading_view_resets "
                "WHERE mode = ? AND section = 'public_ledger'",
                (mode,),
            ).fetchone()
        return parse_ts(row["started_at"]) if row else None

    async def _trades_today(
        self, adapter: Any, mode: str, account: str, scale: LotScale, open_ids: set[str],
        now: datetime,
    ) -> list[BoardTrade]:
        day = wib_day_start(now)
        cutoffs = [
            c for c in (self._public_ledger_start(mode), await self._rt.season_cutoff()) if c
        ]
        start = max([day, *cutoffs])
        # Closing or opening a position, a reset or a new day make the cached list wrong at once.
        key = (mode, account, start.isoformat(), str(scale.factor), *sorted(open_ids))
        hit = self._trades
        if hit is not None and hit[0] == key and time.monotonic() - hit[1] < TRADES_TTL_SECONDS:
            return hit[2]
        items: list[TradingHistoryItem] = []
        cursor: str | None = None
        for _ in range(MAX_HISTORY_PAGES):
            page = await adapter.list_history(limit=100, cursor=cursor)
            items += page.items
            cursor = page.next_cursor
            if not cursor or (page.items and page.items[-1].timestamp < start):
                break
        trades = self._closed(items, mode, account, scale, open_ids, start)
        self._trades = (key, time.monotonic(), trades)
        return trades

    def _closed(
        self, items: list[TradingHistoryItem], mode: str, account: str, scale: LotScale,
        open_ids: set[str], start: datetime,
    ) -> list[BoardTrade]:
        fills: dict[str, list[TradingHistoryItem]] = {}
        for i in {i.id: i for i in items}.values():
            if i.kind in CLOSE_KINDS and i.position_id:
                fills.setdefault(str(i.position_id), []).append(i)
        paired = pair_trades(items)
        rate = self._rt.account_rate()
        out: list[BoardTrade] = []
        for pid, closes in fills.items():
            closes.sort(key=lambda i: i.timestamp)
            last = closes[-1]
            canon = _canon(last.instrument)
            if pid in open_ids or canon is None or last.timestamp < start:
                continue
            prof, pair = get_instrument_profile(canon), paired[pid]
            row = self._bot_row(account, pid)
            side = str((row or {}).get("side") or last.direction or pair.direction)
            if side not in ("buy", "sell"):
                continue
            entry = pair.entry_price or self._known_entry(row, mode, pid)
            std = scale.standard(pair.closed_volume, prof)
            exits = [(_dec(i.exit_price), _dec(i.volume)) for i in closes]
            vwap = pair.vwap_exit if all(p and v for p, v in exits) else None
            pnl = _pnl(std, entry, vwap, side, prof)
            if pnl is not None:
                # Commission exists on some account types only: net minus gross would name the
                # type, and gross alone would not be net. So the figure is withheld.
                if pair.commission != ZERO:
                    pnl = None
                elif pair.swap != ZERO:
                    pnl = pnl + pair.swap / rate if rate else None
            out.append(
                BoardTrade(
                    id=self.ids.make("t", account, pid),
                    symbol=canon,
                    bot_id=self._owner(pid, None, account),
                    side=side,  # type: ignore[arg-type]
                    volume=fmt_money(std) if std is not None else None,
                    entry_price=_price(entry, prof),
                    exit_price=_price(vwap, prof),
                    exit_reason=last.exit_reason,
                    pnl_usd=fmt_money(pnl) if pnl is not None else None,
                    closed_at=last.timestamp,
                )
            )
        out.sort(key=lambda t: t.closed_at, reverse=True)
        return out[:MAX_TRADES]

    def _known_entry(self, row: Mapping[str, Any] | None, mode: str, pid: str) -> Decimal | None:
        """Entry price of a position whose opening deal is not in the pages read."""
        if row is not None:
            return _dec(row["open_price"])
        with self._rt.store.connect() as conn:
            known = conn.execute(
                "SELECT entry_price FROM trade_journal WHERE mode = ? AND position_id = ? "
                "AND entry_price IS NOT NULL ORDER BY closed_at DESC LIMIT 1",
                (mode, pid),
            ).fetchone()
        return _dec(known["entry_price"]) if known else None

    # -- decisions ---------------------------------------------------------------------------

    def _decisions(self, mode: str, account: str, private: tuple[str, ...]) -> list[BoardDecision]:
        with self._rt.store.connect() as conn:
            reset = conn.execute(
                "SELECT MAX(started_at) AS at FROM trading_view_resets "
                "WHERE mode = ? AND section IN ('chat', 'analysis')",
                (mode,),
            ).fetchone()["at"] or ""
            scope, scope_args = self._rt.store._scope_sql("autopilot_logs")  # noqa: SLF001
            cycles = conn.execute(
                "SELECT id, cycle_number, created_at, instrument, status, engine_type, price_bid, "  # noqa: S608 - fixed fragments
                "analysis, actions_json FROM autopilot_logs WHERE mode = ? "
                "AND status IN ('ok', 'skipped', 'error') "
                "AND COALESCE(engine_type, '') != 'system' "
                f"AND created_at > ? AND {scope} ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (mode, reset, *scope_args, MAX_DECISIONS),
            ).fetchall()
            done: dict[str, list[db.Row]] = {}
            if cycles:
                marks = ", ".join("?" for _ in cycles)
                for a in conn.execute(
                    "SELECT cycle_log_id, kind, side, price, instrument FROM chart_activity "  # noqa: S608 - placeholders only
                    f"WHERE mode = ? AND request_id IS NULL AND cycle_log_id IN ({marks}) "
                    "ORDER BY rowid",
                    (mode, *(c["id"] for c in cycles)),
                ):
                    done.setdefault(a["cycle_log_id"], []).append(a)
        out = [self._cycle(c, done.get(c["id"], []), account, private) for c in cycles]
        out += self._bot_decisions(account, private, parse_ts(reset))
        out.sort(key=lambda d: d.at, reverse=True)
        return out[:MAX_DECISIONS]

    def _cycle(
        self, c: db.Row, done: list[db.Row], account: str, private: tuple[str, ...]
    ) -> BoardDecision:
        canon = _canon(c["instrument"])
        kinds = {a["kind"] for a in done}
        lines = [_event_line(a["kind"], a["side"], a["price"], a["instrument"]) for a in done]
        asked, asked_lines = _logged_actions(c["actions_json"])
        if not done and c["engine_type"] == "armed_plan":
            kinds, lines = asked, asked_lines  # written only after the order went through
        text = _public_commentary(c["analysis"]) if c["status"] == "ok" else None
        outcome: Outcome = "hold"
        if c["status"] != "ok":
            outcome = "error" if c["status"] == "error" else "skipped"
            lines = []
        elif kinds & {"open", "close", "order_placed", "order_cancelled"}:
            outcome = "executed"
        elif kinds:
            outcome = "guard"
        elif asked:
            outcome = "skipped"  # the log also keeps actions that were blocked or failed
        price = _dec(c["price_bid"])
        return BoardDecision(
            id=self.ids.make("d", account, "cycle", c["id"]),
            symbol=canon,
            bot_id="ai_autopilot",
            cycle=int(c["cycle_number"]),
            at=c["created_at"],
            price=(
                _price(price, get_instrument_profile(canon)) if canon else str(c["price_bid"])
            )
            if price is not None and price > ZERO
            else None,
            outcome=outcome,
            market=public_text(text.market, private) if text else None,
            positions=public_text(text.positions, private) if text else None,
            decision=public_text(text.decision, private) if text else None,
            actions=_public_lines(lines, private),
        )

    def _bot_decisions(
        self, account: str, private: tuple[str, ...], since: datetime | None
    ) -> list[BoardDecision]:
        with self._rt.store.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM python_bot_audit_logs WHERE created_at >= ? AND ("
                "(event_type IN ('SIGNAL_SKIPPED', 'SIGNAL_EXECUTED', 'PYRAMID_ADDED', "
                "'SLTP_MODIFIED', 'PARTIAL_CLOSE', 'POSITION_CLOSED', 'TIME_STOP_EXIT') "
                "AND mode = 'live') OR "
                "(event_type = 'ERROR' AND (mode = 'live' OR mode IS NULL))) "
                "ORDER BY id DESC LIMIT ?",
                (
                    (since or utc_now() - timedelta(days=3650)).isoformat(),
                    MAX_DECISIONS,
                ),
            ).fetchall()
        return [
            d for r in rows if (d := self._bot_decision(r, account, private)) is not None
        ]

    def _bot_decision(
        self, r: db.Row, account: str, private: tuple[str, ...]
    ) -> BoardDecision | None:
        if r["bot_id"] not in _BOTS:
            return None
        canon = _canon(r["instrument"])
        event = r["event_type"]
        try:
            data = json.loads(r["payload_json"] or "{}")
        except ValueError:
            data = {}
        data = data if isinstance(data, dict) else {}
        side = str(data.get("side") or "").lower()
        price, market, decision, lines = data.get("price"), None, None, []
        outcome: Outcome = "executed"
        if event == "SIGNAL_SKIPPED":
            outcome, decision = "skipped", _skip_text(r["skip_reason"])
        elif event == "ERROR":
            outcome = "error"
        elif event in ("SIGNAL_EXECUTED", "PYRAMID_ADDED"):
            price, market = data.get("entry"), str(data.get("reason") or "")
            lines = [_event_line("open", side, price, r["instrument"])]
        elif event == "SLTP_MODIFIED":
            outcome = "guard"
            kind = {"be_plus": "break_even", "trailing": "sl_plus"}.get(data.get("slState"), "sl")
            lines = [_event_line(kind, side, data.get("stopLoss"), r["instrument"])]
        elif event == "PARTIAL_CLOSE":
            outcome, lines = "guard", ["Tutup sebagian posisi"]
        else:
            lines = [_event_line("close", side, price, r["instrument"])]
        return BoardDecision(
            id=self.ids.make("d", account, "audit", r["id"]),
            symbol=canon,
            bot_id=r["bot_id"],
            cycle=None,
            at=parse_ts(r["created_at"]),
            price=_price(price, get_instrument_profile(canon)) if canon else None,
            outcome=outcome,
            market=public_text(market, private),
            positions=None,
            decision=public_text(decision, private),
            actions=_public_lines(lines, private),
        )


def _public_lines(lines: Iterable[str | None], private: tuple[str, ...]) -> list[str]:
    return [t for line in dict.fromkeys(lines) if (t := public_text(line, private))][:8]


def _event_line(kind: str, side: str | None, price: Any, instrument: str | None) -> str | None:
    """Short sentence for one confirmed event: kind, direction and price only."""
    canon = _canon(instrument)
    at = _price(price, get_instrument_profile(canon)) if canon else None
    arah = side.upper() if side in ("buy", "sell") else ""
    to = f" ke {at}" if at else ""
    lines = {
        "open": f"Buka {arah or 'posisi'}{f' di {at}' if at else ''}",
        "close": f"Tutup {arah or 'posisi'}{f' di {at}' if at else ''}",
        "sl": f"SL{to}" if to else "Ubah SL",
        "tp": f"TP{to}" if to else "Ubah TP",
        "break_even": "SL ke titik impas",
        "sl_plus": f"SL+{to}" if to else "SL+ dinaikkan",
        "remove_tp": "TP dilepas",
        "order_placed": f"Pasang order {arah}{f' di {at}' if at else ''}".replace("  ", " "),
        "order_modified": "Ubah order",
        "order_cancelled": "Batalkan order",
    }
    return lines.get(kind)


_LOGGED = {
    "open_position": ("open", "Buka {side}"),
    "close_position": ("close", "Tutup posisi"),
    "place_order": ("order_placed", "Pasang order {side}"),
    "cancel_order": ("order_cancelled", "Batalkan order"),
    "modify_sltp": ("sl", "Ubah SL atau TP"),
    "remove_tp": ("remove_tp", "TP dilepas"),
}


def _logged_actions(raw: str | None) -> tuple[set[str], list[str | None]]:
    """Actions a cycle asked for. Asked is not done: see ``_cycle``."""
    try:
        items = json.loads(raw or "[]")
    except ValueError:
        items = []
    kinds: set[str] = set()
    lines: list[str | None] = []
    for a in items if isinstance(items, list) else []:
        name = str(a.get("action") or "").lower() if isinstance(a, dict) else ""
        if name not in _LOGGED:
            continue
        kind, text = _LOGGED[name]
        side = str(a.get("side") or "").lower()
        kinds.add(kind)
        lines.append(text.format(side=side.upper() if side in ("buy", "sell") else "posisi"))
    return kinds, lines
