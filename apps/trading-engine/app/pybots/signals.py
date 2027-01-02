"""How the signals on the chart did: Rekomendasi Entry and the graded candle patterns.

Both only show, so nothing booked what became of them. This replays them on the candles of the last
days. Every pattern is graded with what was known when its confirmation closed.
"""

from __future__ import annotations

import asyncio
from bisect import bisect_right
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from app.bot.quant import build_chart_structures, compute_fibonacci_pivots
from app.indicator_settings import get_indicator_settings
from app.instruments import get_instrument_profile
from app.pybots import chart_patterns as cp
from app.pybots import evaluate, lab
from app.pybots.config import deep_merge, effective_config, validate_config
from app.pybots.indicators import Bar
from app.pybots.market import TF_SECONDS
from app.pybots.regime import session_label
from app.schemas.trading import Timeframe, TradingCandle

if TYPE_CHECKING:
    from app.pybots.orchestrator import PyBotsEngine

OWNER = "signals"  # owner of the job while the report is calculated; no bot has this id
ENTRY_BOT = "mm_hunter"  # whose strategy Rekomendasi Entry shows (signal.ts)
HOLD_MINUTES = 240  # signal.ts: HOLD
TIMEFRAMES: tuple[Timeframe, ...] = ("M5", "M15", "H1", "H4")  # M1 shows no patterns
WINDOW = 300  # candles the chart asks for
H1_WINDOW = 72  # H1 candles the server reads next to them
PIVOT_WINDOW = 220
CRYPTO = ("BTCUSD", "ETHUSD")

LIMITATIONS = [
    "Exness tidak memberi spread masa lalu, jadi spread saat laporan dibuat dipakai terus.",
    "Dinding order book ikut menilai pola di chart, tetapi riwayatnya tidak ada. Nilai pola di "
    "sini bisa sedikit berbeda dari yang pernah tampil.",
    "Jadwal berita lama bisa tidak lengkap, jadi sebagian pola di dekat berita ikut terhitung.",
    "Komisi dan selisih harga saat Stop Loss kena ikut dihitung. Swap tidak, karena Exness tidak "
    "menyebut satuannya.",
    "Pola diikuti paling lama 48 candle dan pindah ke harga entry setelah untung 1R, sama dengan "
    "kotak setup di chart. Rekomendasi Entry diikuti paling lama 4 jam.",
    "Bila Stop Loss dan Take Profit tersentuh di candle yang sama, dihitung kena Stop Loss.",
    "Pola yang muncul berdekatan dihitung masing-masing, padahal hasilnya sering sama.",
]


class SignalDesk:
    """Shares the candles and the single job of ``ReplayDesk``."""

    def __init__(self, eng: PyBotsEngine) -> None:
        self._eng = eng

    def view(self) -> dict[str, Any]:
        eng = self._eng
        return {
            "running": dict(eng.replay.job) if eng.replay.job else None,
            "error": eng.replay.error(OWNER),
            "reports": eng.store.reports(eng.bridge.account_key("live")),
            "limitations": LIMITATIONS,
        }

    def start(self, instrument: str | None, days: int) -> dict[str, Any]:
        eng = self._eng
        inst, symbol = eng.replay.symbol(instrument)
        account = eng.bridge.account_key("live")

        async def work() -> None:
            eng.store.save_report(account, inst, await self._report(inst, symbol, days))

        eng.replay.begin(OWNER, inst, days, work)
        return self.view()

    async def cancel(self) -> dict[str, Any]:
        await self._eng.replay.stop_job(OWNER)
        return self.view()

    async def _report(self, inst: str, symbol: str, days: int) -> dict[str, Any]:
        eng, desk = self._eng, self._eng.replay
        spread = await desk.spread(inst)
        until = datetime.now(UTC)
        since = until - timedelta(days=days)
        bars = await desk._candles(symbol, since, until)  # noqa: SLF001
        events = await self._events(until)
        desk.phase("uji")
        costs = evaluate.measure_costs(eng, inst)
        cs = eng._contract_size(inst)  # noqa: SLF001
        lo, hi = since.timestamp(), until.timestamp()
        cur = eng.config(ENTRY_BOT)[0].model_dump()
        # The same override as the chart: the signal must not vanish because of the lot size.
        patch = {"instrumentOverrides": {inst: {"riskPerTradeUsd": 100, "adaptiveLot": True}}}
        eff = effective_config(
            validate_config(ENTRY_BOT, deep_merge(cur, patch)),
            inst,
            eng._account_profile(),  # noqa: SLF001
        )
        hints: list[dict[str, Any]] = []
        half = (lo + hi) / 2
        first, second = desk.stepper(lo, hi + (hi - lo)), desk.stepper(lo, hi)

        def run() -> list[dict[str, Any]]:
            lab._replay(  # noqa: SLF001
                ENTRY_BOT, inst, eff, bars, lo, hi, spread, cs, HOLD_MINUTES, eng,
                step=first, costs=costs, every=hints,
            )  # fmt: skip
            return list(
                pattern_trades(
                    inst, bars, lo, spread, evaluate.cost_in_price(costs, cs), events,
                    lambda done: second(half + done * (hi - lo) / 2),
                )
            )  # fmt: skip

        patterns = await asyncio.to_thread(run)
        # The candles ran out before the signal did.
        ended = [t for t in hints if t["outcome"] != "timeout" or t["heldMinutes"] >= HOLD_MINUTES]
        shown = [t for t in patterns if t["grade"] in ("A+", "A")]
        return {
            "instrument": inst,
            "days": days,
            "from": since.isoformat(),
            "to": until.isoformat(),
            "assumedSpread": spread,
            "costs": costs.view(),
            "entry": {
                **_part(ended, since, until),
                "groups": {"session": _group(ended, "session")},
            },
            "patterns": {
                **_part(shown, since, until),
                "groups": {
                    "grade": _group(patterns, "grade"),
                    "timeframe": _group(shown, "timeframe"),
                    "session": _group(shown, "session"),
                    "kind": _group(shown, "kind"),
                },
            },
        }

    async def _events(self, now: datetime) -> list[int]:
        calendar = self._eng._rt.economic_calendar  # noqa: SLF001
        await calendar.snapshot(now)
        return calendar.known_times()


def _part(trades: list[dict[str, Any]], since: datetime, until: datetime) -> dict[str, Any]:
    return {
        "total": evaluate.stats([t["rMultiple"] for t in trades]),
        "periods": evaluate.periods(trades, since, until),
    }


def _group(trades: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
    by: dict[str, list[float]] = {}
    for t in trades:
        by.setdefault(t[key], []).append(t["rMultiple"])
    rows = [{"key": k, **evaluate.stats(v)} for k, v in by.items()]
    return sorted(rows, key=lambda r: -r["trades"])


def _may_confirm(p: Bar, n: Bar) -> bool:
    """Every confirmation closes past the body of the pattern, in its own direction."""
    return (n.c > n.o and n.c > max(p.o, p.c)) or (n.c < n.o and n.c < min(p.o, p.c))


def pattern_trades(
    inst: str,
    bars: dict[str, list[Bar]],
    since: float,
    spread: float,
    cost: Callable[[bool], float],
    events: Sequence[int],
    progress: Callable[[float], None] = lambda _done: None,
) -> Iterable[dict[str, Any]]:
    """Every confirmed pattern of the range that has ended, and its result in R after costs."""
    digits = get_instrument_profile(inst).point_digits
    settings = get_indicator_settings()

    def raw(b: Bar) -> TradingCandle:
        o, h, low, c = (f"{v:.{digits}f}" for v in (b.o, b.h, b.l, b.c))
        return TradingCandle(time=b.t, open=o, high=h, low=low, close=c, volume=f"{b.v:g}")

    text = {tf: [raw(b) for b in bars[tf]] for tf in TIMEFRAMES}
    pivots: dict[int, Any] = {}
    total = sum(len(bars[tf]) for tf in TIMEFRAMES) or 1
    done = 0
    for tf in TIMEFRAMES:
        rows, sec = bars[tf], TF_SECONDS[tf]
        for k in range(2, len(rows)):
            progress((done + k) / total)
            # Candle k has just opened: k-1 closed as the confirmation of the pattern on k-2.
            if rows[k].t < since or not _may_confirm(rows[k - 2], rows[k - 1]):
                continue
            opened = Bar(rows[k].t, *([rows[k].o] * 4), 0.0)
            start = max(0, k + 1 - WINDOW)
            window = [*rows[start:k], opened]
            shown = [*text[tf][start:k], raw(opened)]
            now = datetime.fromtimestamp(rows[k].t, UTC)
            h1 = shown if tf == "H1" else _h1(bars, text, rows[k].t, raw)[-H1_WINDOW:]
            day = rows[k].t // 86_400
            if day not in pivots:
                pivots[day] = compute_fibonacci_pivots(
                    _h1(bars, text, rows[k].t, raw)[-PIVOT_WINDOW:], now=now, instrument=inst
                )
            ctx, marked = cp.context_of(
                window,
                build_chart_structures(
                    shown, tf, h1_candles=h1, now=now, instrument=inst, settings=settings
                ),
                pivots[day] if settings.daily_pivot_enabled else None,
                events=events,
                spread=spread,
                crypto=inst in CRYPTO,
            )
            at = len(window) - 3
            found = cp.pick([*marked, *cp.shapes_at(window, at, ctx)], at)
            if found is None:
                continue
            graded = cp.evaluate(window, found, ctx)
            if graded.hard_fail is not None:
                continue
            setup = cp.setup_of(window, found, ctx.levels, spread)
            if setup is None:
                continue
            state, exit_px, end = cp.outcome_of(setup, rows[k : k + cp.HOLD_BARS])
            if exit_px is None or end is None:
                continue  # still running
            risk = abs(setup.entry - setup.sl)
            d = 1 if setup.side == "buy" else -1
            r = ((exit_px - setup.entry) * d - cost(state in ("sl", "even"))) / risk
            yield {
                "timeframe": tf,
                "kind": found.kind,
                "side": found.side,
                "grade": graded.grade if graded.passed else "low",
                "session": session_label(now),
                "outcome": state,
                "openedAt": now.isoformat(),
                "closedAt": datetime.fromtimestamp(end + sec, UTC).isoformat(),
                "rMultiple": round(r, 4),
            }
        done += len(rows)


def _h1(
    bars: dict[str, list[Bar]],
    text: dict[Any, list[TradingCandle]],
    now: int,
    raw: Callable[[Bar], TradingCandle],
) -> list[TradingCandle]:
    """H1 candles as the chart saw them at ``now``: the closed ones and the one still forming."""
    hour = now // 3600 * 3600
    end = bisect_right(bars["H1"], hour - 3600, key=lambda b: b.t)
    out = text["H1"][max(0, end - PIVOT_WINDOW) : end]
    m5 = bars["M5"]
    first = bisect_right(m5, hour - 1, key=lambda b: b.t)
    part = m5[first : bisect_right(m5, now - 300, key=lambda b: b.t)]
    if part:
        high, low = max(b.h for b in part), min(b.l for b in part)
        out = [*out, raw(Bar(hour, part[0].o, high, low, part[-1].c, sum(b.v for b in part)))]
    return out
