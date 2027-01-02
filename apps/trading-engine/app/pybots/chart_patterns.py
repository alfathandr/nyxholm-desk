"""The candle patterns of the chart and their grade, in Python.

The chart computes them in the browser: ``apps/web/src/lib/desk/patterns.ts``, ``setup.ts`` and
``indicators.ts``. This is the same arithmetic, so that past signals can be graded on the server.
``tests/fixtures/chart_patterns.json`` is written from the TypeScript side and read by the tests of
both, so a change on one side alone fails there.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from statistics import median
from typing import Any

from app.pybots.indicators import Bar

Series = list[float | None]
ORDER = ("sweep", "engulfing", "tweezer", "hammer")
NAME = {"sweep": "Sweep", "engulfing": "Engulfing", "tweezer": "Tweezer", "hammer": "Hammer"}
MIN_SCORE = 70
SWING = 20
NEAR = 0.3
HOLD_BARS = 48
_STRONG = {"liquidity", "session", "vah", "val", "poc"}
_SESSION = re.compile(r"asia|london|new.?york|\bny\b|session|sesi", re.I | re.ASCII)


@dataclass(frozen=True)
class Level:
    kind: str
    label: str
    price: float
    swept: bool = False

    @property
    def strong(self) -> bool:
        return not self.swept and (self.kind in _STRONG or self.label in ("R3", "S3"))


@dataclass(frozen=True)
class Zone:
    start: int
    top: float
    bottom: float


@dataclass(frozen=True)
class Found:
    at: int
    side: str
    kind: str
    trend: str | None = None


@dataclass
class Context:
    levels: list[Level] = field(default_factory=list)
    zones: list[Zone] = field(default_factory=list)
    h1_trend: str | None = None
    m15_trend: str | None = None
    vah: float | None = None
    val: float | None = None
    events: Sequence[int] = ()
    spread: float = 0.0
    crypto: bool = False


@dataclass(frozen=True)
class Grade:
    passed: bool
    grade: str
    score: int
    hard_fail: str | None


@dataclass(frozen=True)
class Setup:
    side: str
    entry: float
    sl: float
    be: float
    tp: float
    at: int
    spread: float


# -- indicators (indicators.ts) --------------------------------------------------------------------


def _ema_of(values: Series, n: int) -> Series:
    start = next((i for i, x in enumerate(values) if x is not None), -1)
    k, e, total = 2 / (n + 1), None, 0.0
    out: Series = []
    for i, x in enumerate(values):
        if x is None or start < 0:
            out.append(None)
            continue
        seen = i - start + 1
        if seen < n:
            total += x
            out.append(None)
            continue
        e = (total + x) / n if e is None else x * k + e * (1 - k)
        out.append(e)
    return out


def ema(c: Sequence[Bar], n: int) -> Series:
    return _ema_of([b.c for b in c], n)


def bollinger(c: Sequence[Bar], n: int = 20, mult: float = 2) -> tuple[Series, Series]:
    upper: Series = []
    lower: Series = []
    total = 0.0
    for i, b in enumerate(c):
        total += b.c - (c[i - n].c if i >= n else 0)
        if i < n - 1:
            upper.append(None)
            lower.append(None)
            continue
        m = total / n
        sd = math.sqrt(sum((x.c - m) ** 2 for x in c[i - n + 1 : i + 1]) / n)
        upper.append(m + mult * sd)
        lower.append(m - mult * sd)
    return upper, lower


def vwap(c: Sequence[Bar]) -> Series | None:
    if not any(b.v for b in c):
        return None
    day, pv, vol = -1, 0.0, 0.0
    out: Series = []
    for b in c:
        d = b.t // 86_400
        if d != day:
            day, pv, vol = d, 0.0, 0.0
        pv += ((b.h + b.l + b.c) / 3) * b.v
        vol += b.v
        out.append(pv / vol if vol else None)
    return out


def rsi(c: Sequence[Bar], n: int = 14) -> Series:
    up = down = 0.0
    out: Series = []
    for i, b in enumerate(c):
        if not i:
            out.append(None)
            continue
        d = b.c - c[i - 1].c
        if i <= n:
            up += max(d, 0) / n
            down += max(-d, 0) / n
            if i < n:
                out.append(None)
                continue
        else:
            up += (max(d, 0) - up) / n
            down += (max(-d, 0) - down) / n
        out.append(50 if up + down == 0 else 100 * up / (up + down))
    return out


def macd_hist(c: Sequence[Bar]) -> Series:
    slow = ema(c, 26)
    line: Series = [
        None if f is None or s is None else f - s for f, s in zip(ema(c, 12), slow, strict=True)
    ]
    signal = _ema_of(line, 9)
    return [None if a is None or b is None else a - b for a, b in zip(line, signal, strict=True)]


def _tr(c: Sequence[Bar], i: int) -> float:
    return max(c[i].h - c[i].l, abs(c[i].h - c[i - 1].c), abs(c[i].l - c[i - 1].c))


def atr_series(c: Sequence[Bar], n: int = 14) -> Series:
    out: Series = [None] * len(c)
    if len(c) < n + 1:
        return out
    atr = total = 0.0
    for i in range(1, len(c)):
        tr = _tr(c, i)
        if i < n:
            total += tr
            continue
        atr = (total + tr) / n if i == n else (atr * (n - 1) + tr) / n
        out[i] = atr
    return out


def adx_series(c: Sequence[Bar], n: int = 14) -> Series:
    out: Series = [None] * len(c)
    if len(c) < 2 * n + 1:
        return out
    tr_s = plus_s = minus_s = dx_sum = adx = 0.0
    count = 0
    for idx in range(len(c) - 1):
        b, p = c[idx + 1], c[idx]
        up, down = b.h - p.h, p.l - b.l
        plus = up if up > down and up > 0 else 0.0
        minus = down if down > up and down > 0 else 0.0
        tr = _tr(c, idx + 1)
        if idx < n:
            tr_s, plus_s, minus_s = tr_s + tr, plus_s + plus, minus_s + minus
            if idx < n - 1:
                continue
        else:
            tr_s = tr_s - tr_s / n + tr
            plus_s = plus_s - plus_s / n + plus
            minus_s = minus_s - minus_s / n + minus
        pdi = 100 * plus_s / tr_s if tr_s > 0 else 0.0
        mdi = 100 * minus_s / tr_s if tr_s > 0 else 0.0
        total = pdi + mdi
        dx = 100 * abs(pdi - mdi) / total if total > 0 else 0.0
        count += 1
        if count < n:
            dx_sum += dx
            continue
        adx = (dx_sum + dx) / n if count == n else (adx * (n - 1) + dx) / n
        out[idx + 1] = adx
    return out


def rvol(c: Sequence[Bar], i: int, n: int = 20) -> float | None:
    if i < 1 or not c[i].v > 0:
        return None
    seen = [b.v for b in c[max(0, i - n) : i] if b.v > 0]
    return c[i].v / (sum(seen) / len(seen)) if seen else None


# -- what the server tells the chart (market.ts, layers.ts) ----------------------------------------


def index_at(c: Sequence[Bar], seconds: int) -> int:
    """Last candle that opened at or before ``seconds``."""
    if not c or seconds < c[0].t:
        return -1
    lo, hi = 0, len(c) - 1
    while lo < hi:
        m = (lo + hi + 1) // 2
        if c[m].t <= seconds:
            lo = m
        else:
            hi = m - 1
    return lo


def context_of(
    c: Sequence[Bar], structures: dict[str, Any], pivot: Any | None, **more: Any
) -> tuple[Context, list[Found]]:
    """The chart's levels and the patterns the server marked, from the answer the chart gets."""
    levels: list[Level] = []

    def add(kind: str, label: str, value: Any) -> None:
        if value not in (None, "") and float(value):
            levels.append(Level(kind, label, float(value)))

    if pivot is not None:
        for k in ("p", "r1", "r2", "r3", "s1", "s2", "s3"):
            add("pivot", k.upper(), getattr(pivot, k))
    for z in structures.get("liquidityZones") or []:
        kind = "session" if _SESSION.search(f"{z['kind']} {z['label']}") else "liquidity"
        levels.append(Level(kind, z["label"], float(z["price"]), z["status"] == "swept_rejected"))
    vp = structures.get("volumeProfile")
    if vp:
        for kind, label, key in (
            ("poc", "POC", "poc"), ("vah", "VAH", "vah"), ("val", "VAL", "val"),
            ("ppoc", "pPOC", "prevDayPoc"),
        ):  # fmt: skip
            add(kind, label, vp.get(key))
    market = structures.get("marketContext") or {}
    ctx = Context(
        levels=levels,
        zones=[
            Zone(max(0, index_at(c, int(f["formedAt"]))), float(f["high"]), float(f["low"]))
            for f in structures.get("fvgs") or []
        ],
        h1_trend=market.get("h1Trend"),
        m15_trend=market.get("m15Trend"),
        vah=float(vp["vah"]) if vp else None,
        val=float(vp["val"]) if vp else None,
        **more,
    )
    found = []
    for m in structures.get("patternMarkers") or []:
        i = index_at(c, int(m["time"]))
        if i >= 0:
            kind = "tweezer" if str(m["kind"]).startswith("tweezer") else "sweep"
            found.append(Found(i, m["side"], kind, m.get("trendContext")))
    return ctx, found


# -- patterns (patterns.ts) ------------------------------------------------------------------------


def shapes_at(c: Sequence[Bar], i: int, ctx: Context) -> list[Found]:
    """Engulfing, hammer and star on candle ``i``, near a level."""
    if i < SWING or i >= len(c) - 1:
        return []
    p, q = c[i - 1], c[i]
    rng = q.h - q.l
    unit = sum(_tr(c, k) for k in range(i - 13, i + 1)) / 14
    if not rng >= unit * 0.8:
        return []
    low, high = min(q.o, q.c), max(q.o, q.c)
    body = high - low
    out: list[Found] = []

    def near(side: str, far: float) -> bool:
        d = 1 if side == "buy" else -1
        edge = low if d > 0 else high
        before = c[i - SWING : i - 1]
        swing = min(b.l for b in before) if d > 0 else max(b.h for b in before)
        if (far - swing) * d <= NEAR * unit:
            return True
        if any(
            (v.price - far) * d >= -NEAR * unit and (edge - v.price) * d >= 0 for v in ctx.levels
        ):
            return True
        return _in_zone(ctx, i, far, edge)

    def add(kind: str, side: str, far: float) -> None:
        if near(side, far):
            out.append(Found(i, side, kind))

    strong = body >= unit * 0.6
    if strong and p.c < p.o and q.c > q.o and q.o <= p.c and q.c >= p.o:
        add("engulfing", "buy", min(p.l, q.l))
    if strong and p.c > p.o and q.c < q.o and q.o >= p.c and q.c <= p.o:
        add("engulfing", "sell", max(p.h, q.h))
    if low - q.l >= body * 2 and q.h - high <= rng * 0.25:
        add("hammer", "buy", q.l)
    if q.h - high >= body * 2 and low - q.l <= rng * 0.25:
        add("hammer", "sell", q.h)
    return out


def _in_zone(ctx: Context, i: int, far: float, edge: float) -> bool:
    a, b = min(far, edge), max(far, edge)
    return any(z.start < i and z.top >= a and z.bottom <= b for z in ctx.zones)


def pick(found: Sequence[Found], at: int) -> Found | None:
    """One pattern per candle: the strongest kind, and the first of two equal ones."""
    here = [f for f in found if f.at == at]
    return min(here, key=lambda f: ORDER.index(f.kind)) if here else None


def confirmed(c: Sequence[Bar], f: Found) -> bool:
    """Whether the next candle closed through the pattern."""
    p, n = c[f.at], c[f.at + 1]
    buy = f.side == "buy"
    if f.kind != "sweep":
        return n.c > p.h if buy else n.c < p.l
    if buy:
        return n.c > max(p.o, p.c) and n.l >= p.l
    return n.c < min(p.o, p.c) and n.h <= p.h


def _divergence(c: Sequence[Bar], values: Series, i: int, buy: bool) -> bool:
    now = values[i]
    if now is None or i < 6:
        return False
    at, price = -1, math.inf if buy else -math.inf
    for k in range(max(1, i - 20), i - 4):
        if c[k].l < price if buy else c[k].h > price:
            at, price = k, c[k].l if buy else c[k].h
    before = values[at] if at >= 0 else None
    if before is None:
        return False
    return c[i].l < price and now > before + 2 if buy else c[i].h > price and now < before - 2


def grade_of(score: int) -> str:
    return "A+" if score >= 85 else "A" if score >= 70 else "B" if score >= 55 else "C"


def evaluate(c: Sequence[Bar], f: Found, ctx: Context) -> Grade:
    """Hard gates, then eight weighted points scaled to 0..100. Reads up to the confirmation."""
    i = f.at + 1
    p, n = c[f.at], c[i]
    buy = f.side == "buy"
    d = 1 if buy else -1
    rng, body = max(0.0, n.h - n.l), abs(n.c - n.o)
    wick = n.h - max(n.o, n.c) if buy else min(n.o, n.c) - n.l
    atrs = atr_series(c)
    atr = atrs[i] or 0.0
    if not atr > 0:
        seen = [
            max(
                c[k].h - c[k].l,
                abs(c[k].h - (c[k - 1].c if k else c[k].o)),
                abs(c[k].l - (c[k - 1].c if k else c[k].o)),
            )
            for k in range(max(0, i - 13), i + 1)
        ]
        atr = sum(seen) / len(seen)
    adx = adx_series(c)[i]
    rsis = rsi(c)
    rsi_now = rsis[i]
    divergence = _divergence(c, rsis, f.at, buy)
    spread = ctx.spread

    recent = len(c) - 1 - i <= 24
    h1 = ctx.h1_trend if recent else None
    m15 = ctx.m15_trend if recent else None
    want, against = ("bullish", "bearish") if buy else ("bearish", "bullish")
    opposes = (
        (recent and f.trend == "counter_trend") or h1 == against or (m15 == against and h1 != want)
    )
    aligned = (
        (recent and f.trend == "trend_aligned") or h1 == want or (m15 == want and h1 != against)
    )
    e20s, e50 = ema(c, 20), ema(c, 50)[i]
    e20 = e20s[i]
    e20_before = e20s[i - 3] if i >= 3 else None
    local = False
    if e20 is not None and e50 is not None and e20_before is not None:
        local = (
            n.c < e50 and e20 < e50 and e20 < e20_before
            if buy
            else n.c > e50 and e20 > e50 and e20 > e20_before
        )
    strongly = opposes or (h1 is None and m15 is None and local)

    def news(window: int) -> bool:
        return n.t > 1e9 and any(abs(t - n.t) <= window for t in ctx.events)

    direction = n.c > n.o if buy else n.c < n.o
    wick_share = wick / rng if rng > 0 else 0.0
    extreme = rsi_now is not None and (rsi_now <= 35 if buy else rsi_now >= 65)
    wide_bar = atr > 0 and rng > 3 * atr
    hard: str | None = None
    if not confirmed(c, f):
        hard = "structure"
    elif not direction:
        hard = "direction"
    elif rng > 0 and wick_share > 0.5:
        hard = "wick"
    elif wide_bar:
        hard = "overextended"
    elif news(900):
        hard = "news"
    elif spread > 0 and atr > 0 and spread > 0.45 * atr:
        hard = "spread"
    elif (
        strongly and adx is not None and adx >= 32
        and not (f.kind == "sweep" and (divergence or extreme))
    ):  # fmt: skip
        hard = "trend"

    earned = most = 0

    def add(points: int, of: int) -> None:
        nonlocal earned, most
        earned += points
        most += of

    # 1. The confirming candle
    share = body / rng if rng > 0 else 0.0
    if not direction or (rng > 0 and wick_share > 0.5) or wide_bar:
        add(0, 15)
    elif share >= 0.55 and wick_share <= 0.25:
        add(15, 15)
    elif share >= 0.35 and wick_share <= 0.4:
        add(11, 15)
    else:
        add(5, 15)

    # 2. Trend and structure
    far = p.l if buy else p.h
    edge = min(p.o, p.c) if buy else max(p.o, p.c)
    at_level = (
        f.kind == "sweep"
        or any(
            v.strong and (v.price - far) * d >= -NEAR * atr and (edge - v.price) * d >= -0.1 * atr
            for v in ctx.levels
        )
        or _in_zone(ctx, f.at, far, edge)
    )
    if i >= 20 and e20 is not None:
        ema_ok = n.c > e20 if buy else n.c < e20
        cross = False
        if e50 is not None:
            ema_ok = ema_ok and (e20 >= e50 - 0.1 * atr if buy else e20 <= e50 + 0.1 * atr)
            cross = (
                n.c > e20 and n.c > e50 and p.c <= max(e20, e50)
                if buy
                else n.c < e20 and n.c < e50 and p.c >= min(e20, e50)
            )
        if not opposes and ema_ok:
            add(20, 20)
        elif (not aligned and not opposes) or cross:
            add(15, 20)
        else:
            add(8 if at_level else 0, 20)

    # 3. Regime
    if adx is not None and atr > 0:
        past = [a for a in atrs[max(0, i - 19) : i + 1] if a is not None and a > 0]
        ratio = atr / ((median(past) if past else 0) or atr)
        active = ratio >= 0.75 and ((not strongly and adx >= 16) or adx < 26)
        if ratio < 0.55 or (strongly and adx >= 32):
            add(0, 12)
        else:
            add(12 if active else 6, 12)

    # 4. Volume
    volumes = [rvol(c, f.at), rvol(c, i)]
    if any(v is not None for v in volumes):
        rv = max(v or 0.0 for v in volumes)
        add(13 if rv >= 1.25 else 9 if rv >= 0.9 else 4 if rv >= 0.7 else 0, 13)

    # 5. Momentum
    hist = macd_hist(c)
    now, before = hist[i], hist[i - 1]
    if rsi_now is not None and now is not None and before is not None:
        late = rsi_now > 72 if buy else rsi_now < 28
        rising = now > before if buy else now < before
        good = rising or (now > 0 if buy else now < 0)
        if not late and divergence and good:
            add(15, 15)
        elif not late and good and rising:
            add(12, 15)
        elif not late and (good or divergence):
            add(7, 15)
        else:
            add(0, 15)

    # 6. Location
    start = max(0, f.at - SWING)
    swing = c[start : max(start, f.at - 1)]
    at_swing = bool(swing) and (
        far - min(b.l for b in swing) <= NEAR * atr
        if buy
        else max(b.h for b in swing) - far <= NEAR * atr
    )
    upper, lower = bollinger(c)
    band = lower[f.at] if buy else upper[f.at]
    edge_of_value = ctx.val if buy else ctx.vah
    vw = (vwap(c) or [None] * len(c))[i]
    if buy:
        value = (
            (band is not None and p.l <= band + 0.1 * atr)
            or (edge_of_value is not None and p.l <= edge_of_value + 0.3 * atr)
            or (vw is not None and n.c >= vw)
        )
    else:
        value = (
            (band is not None and p.h >= band - 0.1 * atr)
            or (edge_of_value is not None and p.h >= edge_of_value - 0.3 * atr)
            or (vw is not None and n.c <= vw)
        )
    if at_level and (value or f.kind == "sweep"):
        add(12, 12)
    else:
        add(9 if at_level or at_swing else 3, 12)

    # 7. Room to the target
    entry = n.c + (spread if buy else 0)
    tip = min(p.l, n.l) if buy else max(p.h, n.h)
    risk = max(abs(entry - (tip - d * 0.35 * atr)), 0.8 * atr, 0.000001)
    gaps = sorted(g for v in ctx.levels if v.strong and (g := (v.price - entry) * d) > 0.1 * atr)
    gap = gaps[0] if gaps else None
    if gap is not None and gap < 0.35 * risk:
        add(0, 8)
    elif gap is not None and gap < 0.8 * risk and gap > 0.25 * atr:
        add(3, 8)
    else:
        add(8, 8)

    # 8. Session
    if n.t > 1e9:
        hour = datetime.fromtimestamp(n.t, UTC).hour
        poor = news(2700) or (spread > 0 and atr > 0 and spread > 0.25 * atr)
        if ctx.crypto:
            add(3 if poor else 5, 5)
        elif hour >= 21:
            add(0, 5)
        else:
            add(3 if hour < 7 or poor else 5, 5)

    score = math.floor(earned / most * 100 + 0.5) if most else 0
    return Grade(hard is None and score >= MIN_SCORE, grade_of(score), score, hard)


# -- entry, Stop Loss, Take Profit and what became of them (setup.ts) ------------------------------


def _swings(c: Sequence[Bar], i: int) -> list[float]:
    out: list[float] = []
    top, low = -math.inf, math.inf
    for k in range(i, max(3, i - 100) - 1, -1):
        if k <= i - 3:
            near = c[k - 3 : k + 4]
            if c[k].h > top and all(b.h <= c[k].h for b in near):
                out.append(c[k].h)
            if c[k].l < low and all(b.l >= c[k].l for b in near):
                out.append(c[k].l)
        top, low = max(top, c[k].h), min(low, c[k].l)
    return out


def setup_of(c: Sequence[Bar], f: Found, levels: Sequence[Level], spread: float) -> Setup | None:
    n = f.at + 1
    if f.at < 1 or n >= len(c):
        return None
    d = 1 if f.side == "buy" else -1
    start = max(1, n - 13)
    unit = sum(_tr(c, k) for k in range(start, n + 1)) / max(1, n - start + 1)
    if not unit > 0:
        return None
    entry = c[n].c + (spread if d > 0 else 0)
    part = c[f.at - 1 if f.kind in ("engulfing", "tweezer") else f.at : n + 1]
    tip = min(b.l for b in part) if d > 0 else max(b.h for b in part)
    marks = [v.price for v in levels if v.strong] + _swings(c, n)
    hunted = [m for m in marks if 0 < (tip - m) * d <= 0.5 * unit]
    far = (min(hunted) if d > 0 else max(hunted)) if hunted else tip
    least = max(3 * spread, 0.8 * unit)
    sl = far - d * 0.35 * unit + (spread if d < 0 else 0)
    if (entry - sl) * d < least:
        sl = entry - d * least
    risk = abs(entry - sl)
    goal = None
    for gap in sorted(g for m in marks if (g := (m - entry) * d) > 0):
        reach = gap - 0.1 * unit - (spread if d < 0 else 0)
        if 1.5 * risk <= reach <= 4 * risk:
            goal = reach
            break
    target = entry + d * (goal if goal is not None else 2 * risk)
    return Setup(f.side, entry, sl, entry + d * risk, target, c[n].t, spread)


def outcome_of(s: Setup, after: Sequence[Bar]) -> tuple[str, float | None, int | None]:
    """What the candles after the confirmation did: state, exit price and the candle it ended in."""
    d = 1 if s.side == "buy" else -1
    add = 0.0 if d > 0 else s.spread
    safe = False
    for i, b in enumerate(after):
        worst, best = (b.l, b.h) if d > 0 else (b.h + add, b.l + add)
        stop = s.entry if safe else s.sl
        if (worst - stop) * d <= 0:
            return ("even" if safe else "sl"), stop, b.t
        if (best - s.tp) * d >= 0:
            return "tp", s.tp, b.t
        if (best - s.be) * d >= 0:
            safe = True
        if i + 1 >= HOLD_BARS:
            return "expired", b.c + add, b.t
    return ("be" if safe else "open"), None, None
