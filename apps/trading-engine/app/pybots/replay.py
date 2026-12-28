"""A bot's stored settings on the candles of the last days, as one background job per engine.

Exness serves a year of M1, so the candles are fetched for each run and nothing is stored.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import threading
import time
from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import httpx

from app.exness.errors import ExnessError, ExnessRateLimitError
from app.exness.rate_limit import Priority
from app.exness.rate_limit import priority as request_priority
from app.instruments import normalize_instrument
from app.pybots import insights, lab
from app.pybots.config import effective_config
from app.pybots.indicators import Bar
from app.pybots.market import TF_SECONDS, parse_bars

if TYPE_CHECKING:
    from app.pybots.orchestrator import PyBotsEngine

logger = logging.getLogger("nyxholm.pybots.replay")

NO_QUOTES = 4004  # MARKET_NO_QUOTES: nothing traded in the range, such as a weekend
# Candles before the first tested minute, enough for the slowest indicator (320 bars, weekends).
WARM_UP = {"M1": 3, "M5": 5, "M15": 10, "H1": 25, "H4": 90}
FETCH_PAUSE = 0.65  # only when Exness published no candle limit to queue on
# Waits between tries. A short outage at Exness must not throw away a half finished fetch.
RETRY_DELAYS = (0.5, 1.0, 2.0, 4.0, 5.0)
RATE_LIMIT_TRIES = 12
MAX_RETRY_AFTER = 30.0
CACHE_BARS = 150_000  # closed candles kept for the next test, oldest chunk dropped first
WORK_SLICE = 0.02  # seconds of calculation before the thread steps aside for the same time

LIMITATIONS = [
    "Sinyal dan aturan keluar bot diperiksa sekali per menit saat candle M1 ditutup. Bot asli "
    "memeriksanya beberapa detik sekali.",
    "Exness tidak memberi spread masa lalu, jadi spread saat uji dimulai dipakai terus.",
    "Tidak ada selisih harga eksekusi, order ditolak, swap, atau komisi.",
    "Satu posisi pada satu waktu. Jeda setelah rugi, batas harian, dan jeda berita tidak ikut "
    "dihitung.",
    "Bila Stop Loss dan Take Profit tersentuh di menit yang sama, dihitung kena Stop Loss.",
    "Keputusan AI tidak ikut diuji.",
]


class Cancelled(Exception):
    """The user stopped the test."""


class ReplayDesk:
    def __init__(self, eng: PyBotsEngine) -> None:
        self._eng = eng
        self._task: asyncio.Task[None] | None = None
        self._cancel = threading.Event()
        self._job: dict[str, Any] | None = None
        self._last: dict[str, dict[str, Any]] = {}
        self._chunks: OrderedDict[tuple[str, str, str, int], list[Bar]] = OrderedDict()

    def view(self, bot: str) -> dict[str, Any]:
        self._eng._check_bot(bot)  # noqa: SLF001
        last = self._last.get(bot, {})
        return {
            "running": dict(self._job) if self._job else None,
            "result": last.get("result"),
            "error": last.get("error"),
            "limitations": LIMITATIONS,
        }

    def start(self, bot: str, instrument: str | None, days: int) -> dict[str, Any]:
        from app.pybots.orchestrator import LifecycleError

        eng = self._eng
        eng._check_bot(bot)  # noqa: SLF001
        if self._job is not None:
            raise LifecycleError(409, "replay_running", "Uji lain masih berjalan. Tunggu selesai.")
        inst = normalize_instrument(instrument or eng.hub.active_instrument())
        runtime = eng._rt  # noqa: SLF001
        symbol = runtime._symbol_map.get(inst)  # noqa: SLF001
        if runtime.real is None or symbol is None:
            raise LifecycleError(
                409, "no_history", f"Candle {inst} belum tersedia: akun Exness belum tersambung."
            )
        self._job = {
            "botId": bot,
            "instrument": inst,
            "days": days,
            "phase": "candle",
            "progress": 0.0,
        }
        self._last.pop(bot, None)
        self._cancel.clear()
        self._task = asyncio.create_task(self._run(bot, inst, symbol, days))
        return self.view(bot)

    async def cancel(self, bot: str) -> dict[str, Any]:
        if self._job is not None and self._job["botId"] == bot:
            await self.stop()
        return self.view(bot)

    async def stop(self) -> None:
        self._cancel.set()
        if self._task is not None:
            # The thread ends at its next step; a cancelled task would leave it running unseen.
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    def forget(self, bot: str) -> None:
        self._last.pop(bot, None)
        if self._job is not None and self._job["botId"] == bot:
            self._cancel.set()

    async def _run(self, bot: str, inst: str, symbol: str, days: int) -> None:
        assert self._job is not None
        try:
            result = await self._replay(bot, inst, symbol, days)
            self._last[bot] = {"result": result}
        except Cancelled:
            pass
        except ExnessError as exc:
            self._last[bot] = {"error": f"Exness menolak permintaan candle: {exc}"}
        except httpx.TransportError as exc:
            logger.warning("replay of %s on %s lost Exness: %s", bot, inst, exc)
            self._last[bot] = {"error": "Exness tidak bisa dihubungi. Coba lagi sebentar."}
        except Exception:
            logger.exception("replay of %s on %s failed", bot, inst)
            self._last[bot] = {"error": "Uji gagal di server. Coba lagi."}
        finally:
            self._job = None
            self._task = None

    async def _replay(self, bot: str, inst: str, symbol: str, days: int) -> dict[str, Any]:
        eng, job = self._eng, self._job
        assert job is not None
        quote = await eng.hub.quote(inst)
        if quote is None:
            with contextlib.suppress(Exception), request_priority(Priority.REPLAY):
                await eng._rt.refresh_instrument_quote(inst)  # noqa: SLF001
                quote = await eng.hub.quote(inst)
        if quote is not None and quote.ask > quote.bid:
            spread = float(quote.ask - quote.bid)
        else:
            med = eng.hub.median_spread(inst)
            spread = float(med) if med and med > 0 else float(insights.pip_price(inst) * 2)
        until = datetime.now(UTC)
        since = until - timedelta(days=days)
        bars = await self._candles(symbol, since, until)
        first = next((b for b in bars["M1"] if b.t >= since.timestamp()), None)
        if first is None:
            return self._nothing(bot, inst, days, "Exness tidak mengirim candle untuk rentang ini.")
        job.update(phase="uji", progress=0.0)
        config, revision = eng.config(bot)
        eff = effective_config(config, inst, eng._account_profile())  # noqa: SLF001
        lo, hi = float(first.t), bars["M1"][-1].t + 60.0
        slice_start = time.perf_counter()

        def step(now: float) -> None:
            nonlocal slice_start
            if self._cancel.is_set():
                raise Cancelled
            worked = time.perf_counter() - slice_start
            if worked >= WORK_SLICE:
                job["progress"] = round(min(1.0, max(0.0, (now - lo) / (hi - lo))), 3)
                time.sleep(worked)
                slice_start = time.perf_counter()

        out = await asyncio.to_thread(
            lab._replay,  # noqa: SLF001
            bot,
            inst,
            eff,
            bars,
            lo,
            hi,
            spread,
            eng._contract_size(inst),  # noqa: SLF001
            0,
            eng,
            managed=True,
            step=step,
        )
        return {
            **out,
            "botId": bot,
            "instrument": inst,
            "days": days,
            "configRevision": revision,
            "assumedSpread": spread,
            "from": datetime.fromtimestamp(lo, UTC).isoformat(),
            "to": datetime.fromtimestamp(hi, UTC).isoformat(),
        }

    @staticmethod
    def _nothing(bot: str, inst: str, days: int, note: str) -> dict[str, Any]:
        return {
            "botId": bot,
            "instrument": inst,
            "days": days,
            "trades": 0,
            "analytics": None,
            "note": note,
        }

    async def _candles(
        self, symbol: str, since: datetime, until: datetime
    ) -> dict[str, list[Bar]]:
        rest = self._eng._rt.real.rest  # noqa: SLF001
        limit = int(
            rest.rate_limiter.get_operation_constant(
                "getCandleHistory", "max_candles_per_request"
            )
            or 1000
        )
        now = until.timestamp()
        age = rest.rate_limiter.get_operation_constant("getCandleHistory", "history_age_days")
        # Rounding a chunk down to the grid must not reach past what Exness keeps.
        oldest = until - timedelta(days=int(age or 365)) + timedelta(minutes=1)
        account = str(getattr(rest, "account_id", ""))
        # Chunks sit on a fixed grid, so the next test asks for the same ranges and finds them.
        plan: list[tuple[str, datetime, datetime, tuple[str, str, str, int] | None]] = []
        for tf, warm in WARM_UP.items():
            sec = TF_SECONDS[tf]
            span = sec * limit
            start = max(since - timedelta(days=warm), oldest)
            at = math.floor(start.timestamp() / span) * span
            while at < now:
                frm = datetime.fromtimestamp(at, UTC)
                closed = frm >= oldest and at + span + sec <= now
                key = (account, symbol, tf, at) if closed else None
                plan.append((tf, max(frm, oldest), min(frm + timedelta(seconds=span), until), key))
                at += span
        bars: dict[str, list[Bar]] = {tf: [] for tf in WARM_UP}
        pause = 0.0 if rest.rate_limiter.has_rule("getCandleHistory") else FETCH_PAUSE
        for n, (tf, frm, to, key) in enumerate(plan):
            got = self._chunks.get(key) if key else None
            if got is None:
                got = parse_bars(await self._part(rest, symbol, tf, frm, to))
                if key:
                    self._keep(key, got)
                await asyncio.sleep(pause)
            else:
                self._chunks.move_to_end(key)  # type: ignore[arg-type]
                if self._cancel.is_set():
                    raise Cancelled
            bars[tf] += got
            assert self._job is not None
            self._job["progress"] = round((n + 1) / len(plan), 3)
        # The bar that is still open would leak its later prices into earlier minutes.
        # Chunks share their boundary timestamp (to == next from), so deduplicate by bar time.
        out: dict[str, list[Bar]] = {}
        for tf, rows in bars.items():
            first = (since - timedelta(days=WARM_UP[tf])).timestamp()
            dedup = {b.t: b for b in rows if b.t >= first and b.t + TF_SECONDS[tf] <= now}
            out[tf] = [dedup[t] for t in sorted(dedup)]
        return out

    def _keep(self, key: tuple[str, str, str, int], bars: list[Bar]) -> None:
        self._chunks[key] = bars
        total = sum(len(v) for v in self._chunks.values())
        while total > CACHE_BARS and len(self._chunks) > 1:
            total -= len(self._chunks.popitem(last=False)[1])

    async def _part(
        self, rest: Any, symbol: str, tf: Any, frm: datetime, to: datetime
    ) -> list[dict[str, Any]]:
        limited = failed = 0
        while True:
            if self._cancel.is_set():
                raise Cancelled
            try:
                with request_priority(Priority.REPLAY):
                    rows: list[dict[str, Any]] = await rest.get_candles(
                        symbol, tf, from_ts=frm, to_ts=to, price_type="bid"
                    )
                return rows
            except ExnessRateLimitError as exc:
                limited += 1
                if limited >= RATE_LIMIT_TRIES:
                    raise
                await self._pause(exc.retry_after or min(5.0, 0.8 * limited))
            except ExnessError as exc:
                if exc.code == NO_QUOTES:
                    return []
                if not exc.is_retryable or failed >= len(RETRY_DELAYS):
                    raise
                await self._pause(exc.retry_after or RETRY_DELAYS[failed])
                failed += 1
            except httpx.TransportError:
                if failed >= len(RETRY_DELAYS):
                    raise
                await self._pause(RETRY_DELAYS[failed])
                failed += 1

    async def _pause(self, seconds: float) -> None:
        """Sleep in short steps so that stopping the test is felt at once."""
        seconds = min(seconds, MAX_RETRY_AFTER)
        steps = max(1, int(seconds / 0.1))
        for _ in range(steps):
            if self._cancel.is_set():
                raise Cancelled
            await asyncio.sleep(seconds / steps)
