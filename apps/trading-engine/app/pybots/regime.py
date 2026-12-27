"""SharedRegimeEngine: one deterministic regime snapshot per instrument, shared by all bots.

Computed once per instrument per cycle window (cached ~2 s) so three bots scanning the same
symbol do not repeat the math.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

from app.instruments import evaluate_market_hours, normalize_instrument
from app.pybots import indicators as ind
from app.pybots.indicators import Bar
from app.pybots.market import TF_SECONDS, MarketDataHub, Quote

# Deep enough for the longest period an imported bot may use (app.pybots.rules).
BAR_COUNTS = {"M1": 320, "M5": 320, "M15": 320, "H1": 320, "H4": 320}
WIB_OFFSET_SECONDS = 7 * 3600


def session_label(now: datetime) -> str:
    h = now.astimezone(UTC).hour
    if 12 <= h < 16:
        return "LONDON_NY_OVERLAP"
    if 7 <= h < 12:
        return "LONDON"
    if 16 <= h < 21:
        return "NEW_YORK"
    if 0 <= h < 7:
        return "ASIA"
    return "OFF_HOURS"


def closed_bars(bars: list[Bar], timeframe: str, now_ts: float) -> list[Bar]:
    """Drop the still-forming last bar."""
    if bars and bars[-1].t + TF_SECONDS[timeframe] > now_ts:
        return bars[:-1]
    return bars


@dataclass
class RegimeSnapshot:
    instrument: str
    at: float
    stale: bool = True
    marketOpen: bool = True
    liveFeed: bool = False
    quoteAgeMs: int | None = None
    bid: float | None = None
    ask: float | None = None
    spreadPrice: float | None = None
    medianSpread: float | None = None
    spreadSpike: float | None = None
    session: str = "OFF_HOURS"
    wibMinute: int = 0
    wibWeekday: int = 0
    atrM1: float | None = None
    atrM5: float | None = None
    atrM15: float | None = None
    atrRatioM5: float | None = None
    atrRatioM15: float | None = None
    adxM15: float | None = None
    vrM5: float | None = None
    vrM15: float | None = None
    vwap: float | None = None
    vwapZM5: float | None = None
    vwapZM15: float | None = None
    tickImbalance15s: float | None = None
    tickCount15s: int = 0
    squeezeM15: bool | None = None
    bars: dict[str, list[Bar]] = field(default_factory=dict, repr=False)
    quote: Quote | None = field(default=None, repr=False)

    def public(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("bars", None)
        d.pop("quote", None)
        return {k: (round(v, 6) if isinstance(v, float) else v) for k, v in d.items()}

    def compact(self) -> dict[str, Any]:
        """Short snapshot stored with every signal / position."""
        keys = (
            "adxM15",
            "vrM5",
            "vrM15",
            "atrRatioM15",
            "atrRatioM5",
            "spreadPrice",
            "spreadSpike",
            "session",
            "vwapZM5",
            "tickImbalance15s",
        )
        pub = self.public()
        return {k: pub.get(k) for k in keys}


class SharedRegimeEngine:
    def __init__(self, hub: MarketDataHub, cache_seconds: float = 2.0) -> None:
        self._hub = hub
        self._cache: dict[str, tuple[float, RegimeSnapshot]] = {}
        self._cache_seconds = cache_seconds

    def last(self, instrument: str) -> RegimeSnapshot | None:
        hit = self._cache.get(normalize_instrument(instrument))
        return hit[1] if hit else None

    async def snapshot(self, instrument: str, *, max_quote_age_ms: int = 5000) -> RegimeSnapshot:
        canon = normalize_instrument(instrument)
        now_m = time.monotonic()
        hit = self._cache.get(canon)
        if hit is not None and now_m - hit[0] < self._cache_seconds:
            snap = hit[1]
            if snap.quote is not None:
                snap.quoteAgeMs = snap.quote.age_ms()
                snap.stale = snap.quoteAgeMs > max_quote_age_ms
            return snap
        tfs = list(BAR_COUNTS.items())
        fetched = await asyncio.gather(
            *(self._hub.candles(canon, tf, n) for tf, n in tfs),
            self._hub.quote(canon),
        )
        bars: dict[str, list[Bar]] = {
            tf: fetched[idx] for idx, (tf, _) in enumerate(tfs)
        }
        quote = fetched[-1]
        snap = compute_regime(
            canon,
            bars,
            quote,
            tick_mids=self._hub.tick_mids(canon, 15.0),
            median_spread=self._hub.median_spread(canon),
            max_quote_age_ms=max_quote_age_ms,
        )
        self._cache[canon] = (time.monotonic(), snap)
        return snap


def compute_regime(
    instrument: str,
    raw_bars: dict[str, list[Bar]],
    quote: Quote | None,
    *,
    tick_mids: list[float],
    median_spread: float | None,
    max_quote_age_ms: int,
    now: datetime | None = None,
) -> RegimeSnapshot:
    now_dt = now or datetime.now(UTC)
    now_ts = now_dt.timestamp()
    bars = {tf: closed_bars(list(b), tf, now_ts) for tf, b in raw_bars.items()}
    snap = RegimeSnapshot(instrument=instrument, at=now_ts, bars=bars, quote=quote)
    snap.session = session_label(now_dt)
    snap.wibMinute = int(((now_ts + WIB_OFFSET_SECONDS) % 86400) // 60)
    snap.wibWeekday = int((now_ts + WIB_OFFSET_SECONDS) // 86400 + 3) % 7  # 1970-01-01 = Thu
    try:
        snap.marketOpen = bool(evaluate_market_hours(instrument, now=now_dt).is_open)
    except Exception:
        snap.marketOpen = True
    if quote is not None:
        snap.liveFeed = quote.live
        snap.bid, snap.ask = quote.bid, quote.ask
        snap.quoteAgeMs = quote.age_ms(now_ts)
        snap.stale = snap.quoteAgeMs > max_quote_age_ms
        snap.spreadPrice = quote.spread
        snap.medianSpread = median_spread
        if median_spread and median_spread > 0:
            snap.spreadSpike = quote.spread / median_spread
    m1, m5, m15 = bars.get("M1", []), bars.get("M5", []), bars.get("M15", [])
    snap.atrM1 = ind.atr(m1)
    snap.atrM5 = ind.atr(m5)
    snap.atrM15 = ind.atr(m15)
    snap.atrRatioM5 = ind.atr_ratio(m5)
    snap.atrRatioM15 = ind.atr_ratio(m15)
    snap.adxM15 = ind.adx(m15)
    snap.vrM5 = ind.variance_ratio([b.c for b in m5], 4)
    snap.vrM15 = ind.variance_ratio([b.c for b in m15], 4)
    day_start = int(now_ts // 86400 * 86400)
    vwap_src = m5 or m15
    snap.vwap = ind.intraday_vwap(vwap_src, day_start)
    if snap.vwap is None and vwap_src:  # early in the UTC day: anchor on the last 24 bars
        snap.vwap = ind.intraday_vwap(vwap_src[-24:], 0)
    snap.vwapZM5 = ind.vwap_zscore(m5, snap.vwap)
    snap.vwapZM15 = ind.vwap_zscore(m15, snap.vwap)
    imb, n = ind.signed_tick_imbalance(tick_mids)
    snap.tickCount15s = n
    snap.tickImbalance15s = imb if n > 1 else None
    snap.squeezeM15 = ind.squeeze_on(m15)
    return snap
