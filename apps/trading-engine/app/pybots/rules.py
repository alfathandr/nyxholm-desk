"""Imported bots: trading rules written as JSON, checked and evaluated here.

A definition is data. It is parsed into a small expression tree and walked; no part of it is ever
run as code. ``parse`` turns the text a user pasted into a ``Program`` or a list of readable
problems. ``rules_entry`` and ``rules_manage`` give a ``Program`` the same interface the built-in
strategies have, so sizing, limits, schedule, kill switch and execution are shared with them.

Every condition is judged on closed candles only, so a signal does not appear and vanish.
"""

from __future__ import annotations

import json
import math
import re
from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass, field
from difflib import get_close_matches
from typing import Any

from app.instruments import (
    SUPPORTED_INSTRUMENTS,
    get_instrument_profile,
    is_supported_instrument,
    normalize_instrument,
)
from app.pybots import indicators as ind
from app.pybots.indicators import Bar
from app.pybots.market import TF_SECONDS, TIMEFRAMES
from app.pybots.strategies import EntrySignal, ManageAction, Skip, StrategyContext
from app.timeutil import parse_ts

FORMAT_VERSION = 1
MAX_TEXT = 32_000
MAX_CONDITIONS = 60
MAX_DEPTH = 6
MAX_EXPRESSION = 200
MAX_PERIOD = 250
MAX_OFFSET = 50
MAX_LOOKBACK = 100
MAX_CANDLES = 310  # what a snapshot holds of one timeframe (regime.BAR_COUNTS), less some room
DAY = 86400

# name -> (number of arguments, words for the summary). ``{0}`` is the first argument.
SERIES: dict[str, tuple[int, str]] = {
    "open": (0, "harga open"),
    "high": (0, "harga high"),
    "low": (0, "harga low"),
    "close": (0, "harga close"),
    "volume": (0, "volume"),
    "badan": (0, "badan candle"),
    "rentang": (0, "rentang candle"),
    "sumbu_atas": (0, "sumbu atas"),
    "sumbu_bawah": (0, "sumbu bawah"),
    "ema": (1, "EMA {0}"),
    "sma": (1, "SMA {0}"),
    "rsi": (1, "RSI {0}"),
    "atr": (1, "ATR {0}"),
    "adx": (1, "ADX {0}"),
    "stoch": (1, "Stochastic %K {0}"),
    "bb_atas": (2, "Bollinger atas ({0}, {1})"),
    "bb_tengah": (2, "Bollinger tengah ({0}, {1})"),
    "bb_bawah": (2, "Bollinger bawah ({0}, {1})"),
    "macd": (3, "MACD ({0}, {1}, {2})"),
    "macd_sinyal": (3, "sinyal MACD ({0}, {1}, {2})"),
    "macd_hist": (3, "histogram MACD ({0}, {1}, {2})"),
    "tertinggi": (1, "high tertinggi {0} candle sebelumnya"),
    "terendah": (1, "low terendah {0} candle sebelumnya"),
    "swing_high": (1, "swing high terakhir ({0} candle)"),
    "swing_low": (1, "swing low terakhir ({0} candle)"),
    "vwap": (0, "VWAP hari ini"),
    "open_harian": (0, "harga buka hari ini"),
    "high_harian": (1, "high harian {0} hari lalu"),
    "low_harian": (1, "low harian {0} hari lalu"),
    "close_harian": (1, "close harian {0} hari lalu"),
    "spread": (0, "spread sekarang"),
}
# Read from a fixed timeframe, or no timeframe at all: ``@TF`` and ``[n]`` mean nothing there.
FIXED = {"vwap", "open_harian", "high_harian", "low_harian", "close_harian", "spread"}
DAILY = {"high_harian", "low_harian", "close_harian"}
MATH = {"abs": 1, "min": 2, "max": 2}

OPS = {
    ">": "di atas",
    "<": "di bawah",
    ">=": "di atas atau sama dengan",
    "<=": "di bawah atau sama dengan",
    "memotong_naik": "memotong naik",
    "memotong_turun": "memotong turun",
}
PATTERNS = {
    "engulfing_naik": "engulfing naik",
    "engulfing_turun": "engulfing turun",
    "pin_bar_naik": "pin bar naik (sumbu bawah panjang)",
    "pin_bar_turun": "pin bar turun (sumbu atas panjang)",
    "inside_bar": "inside bar",
    "doji": "doji",
    "tiga_candle_naik": "tiga candle naik beruntun",
    "tiga_candle_turun": "tiga candle turun beruntun",
}

TOP_KEYS = (
    "versi", "nama", "keterangan", "instrumen", "timeframe", "syarat", "buy", "sell",
    "stopLoss", "takeProfit", "jaga", "keluar", "jam", "maksSpread",
)
CONDITION_KEYS = (
    "kiri", "semua", "salah_satu", "bukan", "urutan", "pernah", "pola", "fvg", "sweep",
)
GUARD_KEYS = (
    "breakEvenDiR", "trailingAtr", "trailingMulaiR", "partialDiR", "partialPersen", "maksCandle",
)

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ()+._/-]{1,39}$")
_TOKEN = re.compile(r"\s*(?:(\d+(?:\.\d+)?)|([A-Za-z_][A-Za-z0-9_]*)|(.))")
_HOURS = re.compile(r"^([01]?\d|2[0-3]):[0-5]\d$")
_DAY = r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)"
_DAYS = re.compile(rf"^{_DAY}(?:-{_DAY})?(?:,{_DAY}(?:-{_DAY})?)*$")
_DAY_NAMES = {
    "Mon": "Sen", "Tue": "Sel", "Wed": "Rab", "Thu": "Kam", "Fri": "Jum", "Sat": "Sab", "Sun": "Min"
}  # fmt: skip


class NoData(Exception):
    """Not enough candles for this value yet."""


class Problem(ValueError):
    """One thing wrong with an expression; the caller knows where it stands."""


Node = tuple[Any, ...]


# ---------------------------------------------------------------------------------------------
# expressions
# ---------------------------------------------------------------------------------------------


def _suggest(word: str, options: Any) -> str:
    near = get_close_matches(word.lower(), [str(o).lower() for o in options], n=1, cutoff=0.6)
    exact = next((o for o in options if near and str(o).lower() == near[0]), None)
    return f" Mungkin maksudnya {exact!r}." if exact else ""


class _Parser:
    """``ema(20)@H1[1] + 0.5 * atr(14)`` -> tree. Precedence: ``* /`` before ``+ -``."""

    def __init__(self, text: str, timeframe: str) -> None:
        self.tf = timeframe
        self.tokens: list[str] = []
        for m in _TOKEN.finditer(text):
            tok = m.group(1) or m.group(2) or m.group(3)
            if tok and not tok.isspace():
                self.tokens.append(tok)
        self.i = 0
        self.depth = 0

    def _peek(self) -> str:
        return self.tokens[self.i] if self.i < len(self.tokens) else ""

    def _next(self) -> str:
        tok = self._peek()
        self.i += 1
        return tok

    def _expect(self, want: str) -> None:
        got = self._next()
        if got != want:
            found = f", yang ada {got!r}" if got else " di akhir"
            raise Problem(f"seharusnya ada {want!r}{found}")

    def parse(self) -> Node:
        if not self.tokens:
            raise Problem("kosong")
        node = self._sum()
        if self._peek():
            raise Problem(f"bagian {self._peek()!r} tidak dimengerti")
        return node

    def _sum(self) -> Node:
        node = self._product()
        while self._peek() in ("+", "-"):
            node = ("bin", self._next(), node, self._product())
        return node

    def _product(self) -> Node:
        node = self._unary()
        while self._peek() in ("*", "/"):
            node = ("bin", self._next(), node, self._unary())
        return node

    def _unary(self) -> Node:
        self.depth += 1
        if self.depth > 30:
            raise Problem("rumusnya terlalu bersarang")
        try:
            if self._peek() == "-":
                self._next()
                return ("neg", self._unary())
            return self._leaf()
        finally:
            self.depth -= 1

    def _leaf(self) -> Node:
        tok = self._next()
        if tok == "(":
            node = self._sum()
            self._expect(")")
            return node
        if re.fullmatch(r"\d+(\.\d+)?", tok):
            return ("num", float(tok))
        if not re.fullmatch(r"[A-Za-z_]\w*", tok or ""):
            raise Problem(f"bagian {tok!r} tidak dimengerti" if tok else "rumusnya belum selesai")
        name = tok.lower()
        if name in MATH:
            self._expect("(")
            args = [self._sum()]
            while self._peek() == ",":
                self._next()
                args.append(self._sum())
            self._expect(")")
            if len(args) != MATH[name]:
                raise Problem(f"{name}() butuh {MATH[name]} nilai, yang diisi {len(args)}")
            return ("fn", name, tuple(args))
        if name not in SERIES:
            raise Problem(f"{tok!r} tidak dikenal.{_suggest(tok, [*SERIES, *MATH])}")
        return self._series(name)

    def _series(self, name: str) -> Node:
        want = SERIES[name][0]
        args: list[float] = []
        if self._peek() == "(":
            self._next()
            while self._peek() != ")":
                raw = self._next()
                if not re.fullmatch(r"\d+(\.\d+)?", raw):
                    raise Problem(f"isi {name}() harus angka biasa")
                args.append(float(raw))
                if self._peek() == ",":
                    self._next()
                elif self._peek() != ")":
                    raise Problem(f"tanda kurung {name}() belum ditutup")
            self._next()
        if len(args) != want:
            example = name + ("", "(14)", "(20, 2)", "(12, 26, 9)")[want]
            raise Problem(f"{name} ditulis seperti {example!r}")
        self._check_args(name, args)
        tf, offset = self.tf, 0
        if self._peek() == "@":
            self._next()
            tf = self._next().upper()
            if name in FIXED:
                raise Problem(f"{name} tidak memakai timeframe")
            if tf not in TIMEFRAMES:
                raise Problem(f"timeframe {tf!r} tidak ada. Pilihannya {', '.join(TIMEFRAMES)}")
        if self._peek() == "[":
            self._next()
            raw = self._next()
            self._expect("]")
            if name in FIXED:
                raise Problem(f"{name} tidak bisa digeser dengan [n]")
            if not raw.isdigit() or int(raw) > MAX_OFFSET:
                raise Problem(f"geseran [n] harus angka bulat 0 sampai {MAX_OFFSET}")
            offset = int(raw)
        return ("var", name, tuple(args), tf, offset)

    @staticmethod
    def _check_args(name: str, args: list[float]) -> None:
        whole = args[:1] if name.startswith("bb_") else args
        top = 5 if name in DAILY else MAX_PERIOD
        for a in whole:
            if a != int(a) or not 1 <= a <= top:
                raise Problem(f"angka di {name}() harus bulat, 1 sampai {top}")
        if name.startswith("bb_") and not 0 < args[1] <= 10:
            raise Problem(f"lebar di {name}() harus di atas 0 sampai 10")
        if name.startswith("bb_") and args[0] < 2:
            raise Problem(f"periode {name}() minimal 2")
        if name.startswith("macd") and args[0] >= args[1]:
            raise Problem(f"angka pertama {name}() harus lebih kecil dari angka kedua")


def expression(raw: Any, timeframe: str) -> Node:
    if isinstance(raw, bool) or not isinstance(raw, int | float | str):
        raise Problem("harus angka atau rumus dalam tanda kutip")
    if isinstance(raw, int | float):
        if not abs(raw) <= 1e12:
            raise Problem("angkanya terlalu besar")
        return ("num", float(raw))
    if len(raw) > MAX_EXPRESSION:
        raise Problem(f"rumus terlalu panjang, maksimal {MAX_EXPRESSION} huruf")
    return _Parser(raw, timeframe).parse()


def reach(node: Node, base: str, back: int) -> tuple[int, str]:
    """(candles, timeframe) of the value that looks back the furthest, from ``back`` base candles
    ago. A value beyond what a snapshot holds would never be known, so the bot would never trade."""
    if node[0] in ("num",):
        return 0, base
    if node[0] == "var":
        _, name, args, tf, off = node
        if name in FIXED:
            return 0, base
        n = int(max(args[:1], default=0))
        if name.startswith("macd"):
            n = int(args[1] + args[2])
        elif name == "adx":
            n *= 2
        elif name.startswith("swing_"):
            n += 5
        return n + off + math.ceil(back * TF_SECONDS[base] / TF_SECONDS[tf]) + 2, tf
    kids = node[2] if node[0] == "fn" else node[1:] if node[0] == "neg" else node[2:]
    return max((reach(k, base, back) for k in kids), default=(0, base))


def _num(v: float) -> str:
    return f"{v:g}"


def words(node: Node, base: str) -> str:
    """The expression in plain words, for the summary."""
    kind = node[0]
    if kind == "num":
        return _num(node[1])
    if kind == "neg":
        return f"-{words(node[1], base)}"
    if kind == "bin":
        return f"({words(node[2], base)} {node[1]} {words(node[3], base)})"
    if kind == "fn":
        return f"{node[1]}({', '.join(words(a, base) for a in node[2])})"
    _, name, args, tf, off = node
    text = SERIES[name][1].format(*(_num(a) for a in args))
    if name in DAILY and args[0] == 1:
        text = text.replace("1 hari lalu", "kemarin")
    if tf != base:
        text += f" di {tf}"
    if off:
        text += f" {off} candle lalu"
    return text


# ---------------------------------------------------------------------------------------------
# reading candles
# ---------------------------------------------------------------------------------------------


def _pad(series: list[float], size: int) -> list[float | None]:
    return [None] * (size - len(series)) + list(series)


def rsi_series(closes: list[float], period: int) -> list[float]:
    """Wilder RSI; first value after ``period`` changes."""
    if len(closes) < period + 1:
        return []
    moves = [b - a for a, b in zip(closes, closes[1:], strict=False)]
    up = sum(max(m, 0.0) for m in moves[:period]) / period
    down = sum(max(-m, 0.0) for m in moves[:period]) / period

    def value() -> float:
        if down <= ind.EPS:
            return 50.0 if up <= ind.EPS else 100.0
        return 100.0 - 100.0 / (1.0 + up / down)

    out = [value()]
    for m in moves[period:]:
        up = (up * (period - 1) + max(m, 0.0)) / period
        down = (down * (period - 1) + max(-m, 0.0)) / period
        out.append(value())
    return out


class View:
    """Closed candles of one instrument, read ``back`` candles of the base timeframe ago."""

    def __init__(self, bars: dict[str, list[Bar]], base: str, spread: float) -> None:
        self.bars = bars
        self.base = base
        self.spread = spread
        self._closes: dict[str, list[int]] = {}
        self._memo: dict[tuple[Any, ...], Any] = {}

    def index(self, tf: str, back: int) -> int:
        """Newest candle of ``tf`` that was closed when the base candle ``back`` ago closed."""
        rows = self.bars.get(self.base) or []
        i = len(rows) - 1 - back
        if i < 0:
            raise NoData(self.base)
        if tf == self.base:
            return i
        at = rows[i].t + TF_SECONDS[self.base]
        if tf not in self._closes:
            sec = TF_SECONDS[tf]
            self._closes[tf] = [b.t + sec for b in self.bars.get(tf) or []]
        j = bisect_right(self._closes[tf], at) - 1
        if j < 0:
            raise NoData(tf)
        return j

    def bar(self, back: int, tf: str | None = None) -> Bar:
        tf = tf or self.base
        return self.bars[tf][self.index(tf, back)]

    def _cached(self, key: tuple[Any, ...], make: Callable[[], Any]) -> Any:
        if key not in self._memo:
            self._memo[key] = make()
        return self._memo[key]

    def value(self, node: Node, back: int) -> float:
        kind = node[0]
        if kind == "num":
            return float(node[1])
        if kind == "neg":
            return -self.value(node[1], back)
        if kind == "fn":
            vals = [self.value(a, back) for a in node[2]]
            return abs(vals[0]) if node[1] == "abs" else (min if node[1] == "min" else max)(vals)
        if kind == "bin":
            a, b = self.value(node[2], back), self.value(node[3], back)
            if node[1] == "+":
                return a + b
            if node[1] == "-":
                return a - b
            if node[1] == "*":
                return a * b
            if abs(b) <= ind.EPS:
                raise NoData("pembagian dengan nol")
            return a / b
        _, name, args, tf, off = node
        if name == "spread":
            return self.spread
        if name == "vwap":
            return self._vwap(back)
        if name.endswith("_harian"):
            return self._daily(name, int(args[0]) if args else 0, back)
        j = self.index(tf, back) - off
        got = self._series(name, args, tf, j) if j >= 0 else None
        if got is None:
            raise NoData(f"{name} {tf}")
        return float(got)

    def _series(self, name: str, args: tuple[float, ...], tf: str, j: int) -> float | None:
        rows = self.bars[tf]
        b = rows[j]
        if name in ("open", "high", "low", "close", "volume"):
            return {"open": b.o, "high": b.h, "low": b.l, "close": b.c, "volume": b.v}[name]
        if name in ("badan", "rentang", "sumbu_atas", "sumbu_bawah"):
            return {
                "badan": b.body, "rentang": b.range,
                "sumbu_atas": b.upper_wick, "sumbu_bawah": b.lower_wick,
            }[name]
        n = int(args[0])
        size = len(rows)
        if name in ("ema", "rsi", "atr") or name.startswith("macd"):
            return self._cached((name, args, tf), lambda: self._whole(name, args, tf, size))[j]
        # Window values, kept per candle.
        return self._cached((name, args, tf, j), lambda: self._window(name, args, rows, j, n))

    def _whole(
        self, name: str, args: tuple[float, ...], tf: str, size: int
    ) -> list[float | None]:
        rows = self.bars[tf]
        closes = self._cached(("closes", tf), lambda: [b.c for b in rows])
        n = int(args[0])
        if name == "ema":
            return _pad(ind.ema_series(closes, n), size)
        if name == "rsi":
            return _pad(rsi_series(closes, n), size)
        if name == "atr":
            return _pad(ind.atr_series(rows, n), size)
        slow = ind.ema_series(closes, int(args[1]))
        fast = ind.ema_series(closes, n)[-len(slow):] if slow else []
        line = [a - b for a, b in zip(fast, slow, strict=True)]
        if name == "macd":
            return _pad(line, size)
        signal = ind.ema_series(line, int(args[2]))
        if name == "macd_sinyal":
            return _pad(signal, size)
        tail = line[-len(signal):] if signal else []
        return _pad([a - b for a, b in zip(tail, signal, strict=True)], size)

    @staticmethod
    def _window(
        name: str, args: tuple[float, ...], rows: list[Bar], j: int, n: int
    ) -> float | None:
        if name == "adx":
            return ind.adx(rows[: j + 1], n)
        if name in ("swing_high", "swing_low"):
            hi, lo = ind.swing_levels(rows[: j + 1], n)
            return hi if name == "swing_high" else lo
        if name in ("tertinggi", "terendah"):
            if j < n:
                return None
            before = rows[j - n : j]
            return max(b.h for b in before) if name == "tertinggi" else min(b.l for b in before)
        if j + 1 < n:
            return None
        window = rows[j + 1 - n : j + 1]
        if name == "sma":
            return sum(b.c for b in window) / n
        if name == "stoch":
            top, low = max(b.h for b in window), min(b.l for b in window)
            return 50.0 if top - low <= ind.EPS else 100.0 * (rows[j].c - low) / (top - low)
        band = ind.bollinger([b.c for b in window], n, args[1])
        if band is None:
            return None
        return band[{"bb_bawah": 0, "bb_tengah": 1, "bb_atas": 2}[name]]

    def _vwap(self, back: int) -> float:
        rows = self.bars.get("M5") or []
        j = self.index("M5", back)

        def make() -> float | None:
            start = rows[j].t // DAY * DAY
            if rows[0].t > start:
                return None  # the day began before the first candle we hold
            return ind.intraday_vwap(rows[: j + 1], start)

        got = self._cached(("vwap", j), make)
        if got is None:
            raise NoData("vwap")
        return float(got)

    def _daily(self, name: str, days: int, back: int) -> float:
        rows = self.bars.get("H1") or []

        def group() -> list[tuple[int, list[Bar]]]:
            out: dict[int, list[Bar]] = {}
            for b in rows:
                out.setdefault(b.t // DAY, []).append(b)
            return sorted(out.items())

        base = self.bar(back)
        today = (base.t + TF_SECONDS[self.base] - 1) // DAY
        grouped = self._cached(("days",), group)
        if name == "open_harian":
            for day, items in grouped:
                if day == today:
                    return items[0].o
            raise NoData(name)
        past = [items for day, items in grouped if day < today]
        # The oldest day may have started before the first candle we hold.
        if len(past) < days + 1:
            raise NoData(name)
        items = past[-days]
        if name == "high_harian":
            return max(b.h for b in items)
        return min(b.l for b in items) if name == "low_harian" else items[-1].c


# ---------------------------------------------------------------------------------------------
# conditions
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Condition:
    kind: str
    parts: tuple[Any, ...]
    text: str

    def holds(self, view: View, back: int = 0) -> bool:
        k, p = self.kind, self.parts
        if k == "compare":
            return _compare(view, p[0], p[1], p[2], back)
        if k == "semua":
            return all(c.holds(view, back) for c in p)
        if k == "salah_satu":
            return any(c.holds(view, back) for c in p)
        if k == "bukan":
            return not p[0].holds(view, back)
        if k == "pernah":
            return _latest(view, p[0], back, back + p[1] - 1) is not None
        if k == "urutan":
            steps, within = p
            at: int | None = back
            if not steps[-1].holds(view, back):
                return False
            for step in reversed(steps[:-1]):
                at = _latest(view, step, at + 1, back + within)
                if at is None:
                    return False
            return True
        if k == "pola":
            return _pattern(p[0], view, back)
        if k == "fvg":
            return _fvg(view, p[0], p[1], back)
        return _sweep(view, p[0], p[1], back)


def _latest(view: View, cond: Condition, start: int, end: int) -> int | None:
    """Smallest ``back`` in start..end where ``cond`` held. No more candles ends the search."""
    for k in range(start, end + 1):
        try:
            if cond.holds(view, k):
                return k
        except NoData:
            return None
    return None


def _compare(view: View, left: Node, op: str, right: Node, back: int) -> bool:
    a, b = view.value(left, back), view.value(right, back)
    if op == ">":
        return a > b
    if op == "<":
        return a < b
    if op == ">=":
        return a >= b
    if op == "<=":
        return a <= b
    a1, b1 = view.value(left, back + 1), view.value(right, back + 1)
    return (a1 <= b1 and a > b) if op == "memotong_naik" else (a1 >= b1 and a < b)


def _pattern(name: str, view: View, back: int) -> bool:
    c, p = view.bar(back), view.bar(back + 1)
    if name == "inside_bar":
        return c.h < p.h and c.l > p.l
    if name == "doji":
        return c.range > 0 and c.body <= 0.1 * c.range
    if name.startswith("engulfing"):
        up = name.endswith("naik")
        turned = (c.c > c.o and p.c < p.o) if up else (c.c < c.o and p.c > p.o)
        return turned and c.body > p.body and max(c.o, c.c) >= max(p.o, p.c) and (
            min(c.o, c.c) <= min(p.o, p.c)
        )
    if name.startswith("pin_bar"):
        up = name.endswith("naik")
        long, short = (c.lower_wick, c.upper_wick) if up else (c.upper_wick, c.lower_wick)
        return c.range > 0 and long >= 0.6 * c.range and short <= 0.25 * c.range
    three = [view.bar(back + i) for i in range(3)]
    d = 1 if name.endswith("naik") else -1
    return all((b.c - b.o) * d > 0 for b in three) and all(
        (new.c - old.c) * d > 0 for new, old in zip(three, three[1:], strict=False)
    )


def _fvg(view: View, side: str, within: int, back: int) -> bool:
    """The candle came back into a gap of the last ``within`` candles that is not filled yet."""
    now = view.bar(back)
    up = side == "naik"
    for k in range(back + 1, back + within + 1):
        try:
            new, old = view.bar(k), view.bar(k + 2)
        except NoData:
            return False
        low, high = (old.h, new.l) if up else (new.h, old.l)
        if high <= low:
            continue
        between = [view.bar(x) for x in range(back + 1, k)]
        if any((b.c < low) if up else (b.c > high) for b in between):
            continue
        if (now.l <= high and now.c >= low) if up else (now.h >= low and now.c <= high):
            return True
    return False


def _sweep(view: View, side: str, lookback: int, back: int) -> bool:
    """The candle pierced the last swing level and closed back inside."""
    i = view.index(view.base, back)
    rows = view.bars[view.base]
    hi, lo = ind.swing_levels(rows[: i + 1], lookback)
    if hi is None or lo is None:
        raise NoData("swing")
    c = rows[i]
    return (c.l < lo < c.c) if side == "low" else (c.h > hi > c.c)


# ---------------------------------------------------------------------------------------------
# the definition
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Program:
    """One checked definition, ready to run."""

    name: str
    note: str
    instruments: tuple[str, ...]
    timeframe: str
    both: tuple[Condition, ...]
    buy: tuple[Condition, ...]
    sell: tuple[Condition, ...]
    stop: tuple[Any, ...]
    target: tuple[Any, ...] | None
    exit_buy: tuple[Condition, ...]
    exit_sell: tuple[Condition, ...]
    guard: dict[str, float]
    hours: tuple[str, ...]
    max_spread: float | None
    definition: dict[str, Any] = field(repr=False)

    def config(self) -> dict[str, Any]:
        """Bot config sections that follow from the definition. Lot and risk are not among them:
        those are the user's own settings."""
        g = self.guard
        management: dict[str, Any] = {
            "beEnabled": "breakEvenDiR" in g,
            "trailEnabled": "trailingAtr" in g,
            "partialEnabled": "partialDiR" in g,
            "noTpRunner": self.target is None,
        }
        if "breakEvenDiR" in g:
            management |= {"beTriggerUnit": "r", "beTriggerValue": g["breakEvenDiR"]}
        if "trailingAtr" in g:
            management |= {
                "trailMode": "atr_chandelier",
                "trailAtrMultiplier": g["trailingAtr"],
                "trailArmUnit": "r",
                "trailArmValue": g.get("trailingMulaiR", 1.0),
            }
        if "partialDiR" in g:
            management |= {
                "partialAtR": g["partialDiR"],
                "partialPct": g.get("partialPersen", 50.0),
            }
        return {
            "instruments": list(self.instruments),
            "filters": {
                "maxQuoteAgeMs": 5000,
                "minTpToSpreadMultiplier": 1.5,
                "maxSpreadSpikeMultiplier": 3.0,
                "maxSpreadPrice": self.max_spread,
                "activeHoursWib": list(self.hours),
            },
            "strategy": {"maxHoldBars": int(g["maksCandle"]) if "maksCandle" in g else None},
            "management": management,
        }

    def summary(self) -> list[str]:
        names = ", ".join(self.instruments)
        out = [f"Instrumen {names}, dibaca di candle {self.timeframe} yang sudah selesai."]
        for label, conds in (("Buy", self.buy), ("Sell", self.sell)):
            if conds:
                out.append(f"{label} bila {'; '.join(c.text for c in (*self.both, *conds))}.")
        out.append(f"Stop Loss: {_level_words(self.stop, self.timeframe, stop=True)}.")
        out.append(
            f"Take Profit: {_level_words(self.target, self.timeframe, stop=False)}."
            if self.target
            else "Tanpa Take Profit: posisi ditutup oleh trailing Stop Loss."
        )
        g = self.guard
        if "breakEvenDiR" in g:
            out.append(f"Stop Loss pindah ke break even saat untung {_num(g['breakEvenDiR'])}R.")
        if "partialDiR" in g:
            pct = _num(g.get("partialPersen", 50.0))
            out.append(f"Tutup {pct}% lot saat untung {_num(g['partialDiR'])}R.")
        if "trailingAtr" in g:
            out.append(
                f"Trailing Stop berjarak {_num(g['trailingAtr'])} x ATR M15, mulai saat untung "
                f"{_num(g.get('trailingMulaiR', 1.0))}R."
            )
        if "maksCandle" in g:
            out.append(f"Posisi ditutup setelah {_num(g['maksCandle'])} candle {self.timeframe}.")
        for label, conds in (("Buy", self.exit_buy), ("Sell", self.exit_sell)):
            if conds:
                out.append(f"Tutup {label} lebih awal bila {'; '.join(c.text for c in conds)}.")
        if self.hours:
            hours = re.sub(_DAY, lambda m: _DAY_NAMES[m[0]], ", ".join(self.hours))
            out.append(f"Aktif {hours} WIB.")
        if self.max_spread:
            out.append(f"Tidak entry bila spread di atas {_num(self.max_spread)}.")
        return out


def _level_words(level: tuple[Any, ...], base: str, *, stop: bool) -> str:
    kind = level[0]
    if kind == "rr":
        return f"{_num(level[1])} x jarak Stop Loss"
    if kind == "atr":
        return f"{_num(level[1])} x ATR {level[2]} {base} dari entry"
    if kind == "harga":
        return f"{_num(level[1])} (satuan harga) dari entry"
    if kind == "swing":
        extra = f", ditambah {_num(level[2])} x ATR 14" if level[2] else ""
        return f"di luar swing terakhir dalam {level[1]} candle{extra}"
    sides = [
        f"{label} di {words(node, base)}"
        for label, node in (("Buy", level[1]), ("Sell", level[2]))
        if node is not None
    ]
    return ", ".join(sides)


class DefinitionError(ValueError):
    """``items`` = [{path, message}], in the order they were found."""

    def __init__(self, items: list[dict[str, str]]) -> None:
        super().__init__("; ".join(f"{i['path']}: {i['message']}" for i in items))
        self.items = items


class _Checker:
    def __init__(self) -> None:
        self.items: list[dict[str, str]] = []
        self.count = 0
        self.tf = "M5"
        self.back = 0  # how far back the conditions being read are looked up

    def bad(self, path: str, message: str) -> None:
        if len(self.items) < 30:
            self.items.append({"path": path, "message": message})

    def keys(self, path: str, raw: dict[str, Any], allowed: Any) -> None:
        for k in raw:
            if k not in allowed:
                where = f"{path}.{k}" if path else str(k)
                self.bad(where, f"bagian ini tidak dikenal.{_suggest(str(k), allowed)}")

    def number(
        self, path: str, raw: Any, low: float, high: float, *, whole: bool = False
    ) -> float | None:
        ok = isinstance(raw, int | float) and not isinstance(raw, bool)
        if not ok or not low <= raw <= high or (whole and raw != int(raw)):
            kind = "angka bulat" if whole else "angka"
            self.bad(path, f"harus {kind} {_num(low)} sampai {_num(high)}, yang diisi {raw!r}")
            return None
        return float(raw)

    def node(self, path: str, raw: Any) -> Node | None:
        try:
            node = expression(raw, self.tf)
            need, tf = reach(node, self.tf, self.back)
            if need > MAX_CANDLES:
                raise Problem(
                    f"butuh sekitar {need} candle {tf}, yang tersedia {MAX_CANDLES}. Kecilkan "
                    "periodenya, geserannya, atau 'dalam'"
                )
            return node
        except Problem as exc:
            self.bad(path, f"{exc} (yang diisi {str(raw)[:60]!r})")
            return None

    # -- conditions --------------------------------------------------------------------------

    def many(self, path: str, raw: Any, depth: int = 0) -> tuple[Condition, ...]:
        if raw is None:
            return ()
        if isinstance(raw, dict):  # a single condition without the list around it
            raw = [raw]
        if not isinstance(raw, list):
            self.bad(path, "harus daftar syarat dalam tanda [ ]")
            return ()
        found = [self.one(f"{path}[{i}]", c, depth) for i, c in enumerate(raw)]
        return tuple(c for c in found if c is not None)

    def one(self, path: str, raw: Any, depth: int) -> Condition | None:
        self.count += 1
        if self.count == MAX_CONDITIONS + 1:
            self.bad(path, f"terlalu banyak syarat, maksimal {MAX_CONDITIONS}")
        if self.count > MAX_CONDITIONS:
            return None
        if depth > MAX_DEPTH:
            self.bad(path, f"syarat terlalu bersarang, maksimal {MAX_DEPTH} tingkat")
            return None
        if not isinstance(raw, dict):
            self.bad(path, 'harus seperti {"kiri": "ema(20)", "op": ">", "kanan": "ema(50)"}')
            return None
        kinds = [k for k in CONDITION_KEYS if k in raw]
        if len(kinds) != 1:
            self.bad(
                path,
                f"satu syarat memakai salah satu dari: {', '.join(CONDITION_KEYS)}"
                + (f". Yang ada: {', '.join(map(str, raw))[:80]}" if raw else ""),
            )
            return None
        return getattr(self, f"_{kinds[0]}")(path, raw, depth)

    def _kiri(self, path: str, raw: dict[str, Any], _depth: int) -> Condition | None:
        self.keys(path, raw, ("kiri", "op", "kanan"))
        op = str(raw.get("op", ""))
        if op not in OPS:
            self.bad(f"{path}.op", f"{op!r} tidak ada. Pilihannya: {', '.join(OPS)}")
        if "kanan" not in raw:
            self.bad(f"{path}.kanan", "belum diisi")
        left = self.node(f"{path}.kiri", raw["kiri"])
        right = self.node(f"{path}.kanan", raw["kanan"]) if "kanan" in raw else None
        if left is None or right is None or op not in OPS:
            return None
        text = f"{words(left, self.tf)} {OPS[op]} {words(right, self.tf)}"
        return Condition("compare", (left, op, right), text)

    def _group(self, path: str, raw: dict[str, Any], depth: int, kind: str) -> Condition | None:
        self.keys(path, raw, (kind,))
        parts = self.many(f"{path}.{kind}", raw[kind], depth + 1)
        if not parts:
            if raw[kind] in (None, [], {}):
                self.bad(f"{path}.{kind}", "daftarnya kosong")
            return None
        joint = " dan " if kind == "semua" else " atau "
        return Condition(kind, parts, "(" + joint.join(c.text for c in parts) + ")")

    def _semua(self, path: str, raw: dict[str, Any], depth: int) -> Condition | None:
        return self._group(path, raw, depth, "semua")

    def _salah_satu(self, path: str, raw: dict[str, Any], depth: int) -> Condition | None:
        return self._group(path, raw, depth, "salah_satu")

    def _bukan(self, path: str, raw: dict[str, Any], depth: int) -> Condition | None:
        self.keys(path, raw, ("bukan",))
        got = self.one(f"{path}.bukan", raw["bukan"], depth + 1)
        return Condition("bukan", (got,), f"tidak ({got.text})") if got else None

    def _within(self, path: str, raw: dict[str, Any], default: int) -> int:
        got = self.number(f"{path}.dalam", raw.get("dalam", default), 1, MAX_LOOKBACK, whole=True)
        return int(got) if got else default

    def _search(self, path: str, raw: Any) -> bool:
        """A search inside a search would multiply the work of every cycle."""
        if any(f"'{k}'" in repr(raw) for k in ("urutan", "pernah", "fvg")):
            self.bad(path, "urutan, pernah, dan fvg tidak bisa berada di dalam urutan atau pernah")
            return False
        return True

    def _pernah(self, path: str, raw: dict[str, Any], depth: int) -> Condition | None:
        self.keys(path, raw, ("pernah", "dalam"))
        within = self._within(path, raw, 10)
        if not self._search(path, raw["pernah"]):
            return None
        self.back = within
        got = self.one(f"{path}.pernah", raw["pernah"], depth + 1)
        self.back = 0
        if got is None:
            return None
        text = f"dalam {within} candle terakhir pernah {got.text}"
        return Condition("pernah", (got, within), text)

    def _urutan(self, path: str, raw: dict[str, Any], depth: int) -> Condition | None:
        self.keys(path, raw, ("urutan", "dalam"))
        within = self._within(path, raw, 10)
        if not isinstance(raw["urutan"], list) or not 2 <= len(raw["urutan"]) <= 6:
            self.bad(f"{path}.urutan", "harus daftar 2 sampai 6 langkah")
            return None
        if not self._search(path, raw["urutan"]):
            return None
        self.back = within
        steps = self.many(f"{path}.urutan", raw["urutan"], depth + 1)
        self.back = 0
        if len(steps) != len(raw["urutan"]):
            return None
        text = f"{', lalu '.join(c.text for c in steps)} (dalam {within} candle)"
        return Condition("urutan", (steps, within), text)

    def _pola(self, path: str, raw: dict[str, Any], _depth: int) -> Condition | None:
        self.keys(path, raw, ("pola",))
        name = str(raw["pola"])
        if name not in PATTERNS:
            self.bad(f"{path}.pola", f"{name!r} tidak ada. Pilihannya: {', '.join(PATTERNS)}")
            return None
        return Condition("pola", (name,), f"terbentuk {PATTERNS[name]}")

    def _fvg(self, path: str, raw: dict[str, Any], _depth: int) -> Condition | None:
        self.keys(path, raw, ("fvg", "dalam"))
        within = self._within(path, raw, 20)
        if raw["fvg"] not in ("naik", "turun"):
            self.bad(f"{path}.fvg", "harus 'naik' atau 'turun'")
            return None
        text = f"harga kembali ke celah FVG {raw['fvg']} dari {within} candle terakhir"
        return Condition("fvg", (raw["fvg"], within), text)

    def _sweep(self, path: str, raw: dict[str, Any], _depth: int) -> Condition | None:
        self.keys(path, raw, ("sweep", "lihat"))
        n = self.number(f"{path}.lihat", raw.get("lihat", 24), 6, MAX_LOOKBACK, whole=True)
        if raw["sweep"] not in ("low", "high"):
            self.bad(f"{path}.sweep", "harus 'low' atau 'high'")
            return None
        if n is None:
            return None
        text = f"swing {raw['sweep']} dalam {int(n)} candle ditembus lalu candle menutup kembali"
        return Condition("sweep", (raw["sweep"], int(n)), text)

    # -- levels ------------------------------------------------------------------------------

    def level(self, path: str, raw: Any, sides: tuple[bool, bool], *, stop: bool) -> Any:
        ways = ("atr", "harga", "swing", "buy/sell") if stop else ("rr", "atr", "harga", "buy/sell")
        if not isinstance(raw, dict) or not raw:
            self.bad(path, f"harus salah satu dari: {', '.join(ways)}. Contoh " + (
                '{"atr": 1.5}' if stop else '{"rr": 2}'
            ))
            return None
        if "buy" in raw or "sell" in raw:
            self.keys(path, raw, ("buy", "sell"))
            nodes: list[Node | None] = []
            for side, used in zip(("buy", "sell"), sides, strict=True):
                if side in raw:
                    nodes.append(self.node(f"{path}.{side}", raw[side]))
                else:
                    nodes.append(None)
                    if used:
                        self.bad(f"{path}.{side}", f"belum diisi, padahal ada syarat {side}")
            return ("level", nodes[0], nodes[1])
        kind = next((w for w in ways if w in raw), None)
        if kind is None:
            self.bad(path, f"harus salah satu dari: {', '.join(ways)}")
            return None
        extra = {"atr": ("periode",), "swing": ("bufferAtr",)}.get(kind, ())
        self.keys(path, raw, (kind, *extra))
        if kind == "swing":
            n = self.number(f"{path}.swing", raw["swing"], 6, MAX_LOOKBACK, whole=True)
            b = self.number(f"{path}.bufferAtr", raw.get("bufferAtr", 0.2), 0, 5)
            return None if n is None or b is None else ("swing", int(n), b)
        top = {"rr": 50, "atr": 50, "harga": 1e6}[kind]
        size = self.number(f"{path}.{kind}", raw[kind], 0.01 if kind != "harga" else 1e-5, top)
        if size is None:
            return None
        if kind == "atr":
            n = self.number(f"{path}.periode", raw.get("periode", 14), 2, 100, whole=True)
            return None if n is None else ("atr", size, int(n))
        return (kind, size)

    # -- the rest ----------------------------------------------------------------------------

    def hours(self, raw: Any) -> tuple[str, ...]:
        if raw is None:
            return ()
        out: list[str] = []
        many = isinstance(raw, list)
        for i, w in enumerate(raw if many else [raw]):
            path = f"jam[{i}]" if many else "jam"
            if not isinstance(w, dict):
                self.bad(path, 'harus seperti {"mulai": "14:00", "selesai": "23:00"}')
                continue
            self.keys(path, w, ("mulai", "selesai", "hari"))
            a, b, days = str(w.get("mulai")), str(w.get("selesai")), w.get("hari")
            if not _HOURS.match(a) or not _HOURS.match(b) or a == b:
                self.bad(path, "mulai dan selesai ditulis seperti '14:00', dan tidak boleh sama")
                continue
            if days is not None and not _DAYS.match(str(days)):
                self.bad(f"{path}.hari", "ditulis seperti 'Mon-Fri' atau 'Mon,Wed'")
                continue
            out.append(f"{f'{days} ' if days else ''}{a.zfill(5)}-{b.zfill(5)}")
        if len(out) > 10:
            self.bad("jam", "maksimal 10 rentang")
        return tuple(out)

    def guard(self, raw: Any) -> dict[str, float]:
        if raw is None:
            return {}
        if not isinstance(raw, dict):
            self.bad("jaga", 'harus seperti {"breakEvenDiR": 1}')
            return {}
        self.keys("jaga", raw, GUARD_KEYS)
        bounds = {
            "breakEvenDiR": (0.1, 50, False),
            "trailingAtr": (0.1, 10, False),
            "trailingMulaiR": (0.1, 50, False),
            "partialDiR": (0.1, 20, False),
            "partialPersen": (1, 99, False),
            "maksCandle": (1, 2000, True),
        }
        out: dict[str, float] = {}
        for key, (low, high, whole) in bounds.items():
            if raw.get(key) is None:
                continue
            got = self.number(f"jaga.{key}", raw[key], low, high, whole=whole)
            if got is not None:
                out[key] = got
        for key, need in (("trailingMulaiR", "trailingAtr"), ("partialPersen", "partialDiR")):
            if key in out and raw.get(need) is None:
                self.bad(f"jaga.{key}", f"hanya berlaku bersama {need}")
        return out

    def program(self, raw: Any) -> Program:
        if not isinstance(raw, dict):
            raise _whole("isinya harus satu objek JSON { }")
        self.keys("", raw, TOP_KEYS)
        if raw.get("versi") != FORMAT_VERSION:
            self.bad("versi", f"harus {FORMAT_VERSION}")
        name = raw.get("nama")
        name = " ".join(name.split()) if isinstance(name, str) else ""
        if not _NAME.match(name):
            self.bad("nama", "2 sampai 40 huruf, angka, spasi, atau tanda ( ) + . _ / -")
        note = raw.get("keterangan", "")
        if not isinstance(note, str) or len(note) > 300:
            self.bad("keterangan", "harus teks, maksimal 300 huruf")
            note = ""
        insts = self._instruments(raw.get("instrumen"))
        tf = str(raw.get("timeframe", "")).upper()
        if tf not in TIMEFRAMES:
            self.bad("timeframe", f"harus salah satu dari {', '.join(TIMEFRAMES)}")
        else:
            self.tf = tf
        both = self.many("syarat", raw.get("syarat"))
        buy, sell = self.many("buy", raw.get("buy")), self.many("sell", raw.get("sell"))
        if not raw.get("buy") and not raw.get("sell"):
            self.bad("buy", "isi syarat buy, sell, atau keduanya")
        sides = (bool(raw.get("buy")), bool(raw.get("sell")))
        if raw.get("stopLoss") is None:
            self.bad("stopLoss", 'wajib diisi. Contoh {"atr": 1.5}')
            stop: Any = None
        else:
            stop = self.level("stopLoss", raw["stopLoss"], sides, stop=True)
        guard = self.guard(raw.get("jaga"))
        target: Any = None
        if raw.get("takeProfit") is not None:
            target = self.level("takeProfit", raw["takeProfit"], sides, stop=False)
        elif not (isinstance(raw.get("jaga"), dict) and raw["jaga"].get("trailingAtr")):
            self.bad("takeProfit", "wajib diisi, kecuali jaga.trailingAtr dipakai")
        leave = raw.get("keluar") or {}
        if not isinstance(leave, dict):
            self.bad("keluar", 'harus seperti {"buy": [syarat], "sell": [syarat]}')
            leave = {}
        self.keys("keluar", leave, ("buy", "sell"))
        exits = [self.many(f"keluar.{s}", leave.get(s)) for s in ("buy", "sell")]
        hours = self.hours(raw.get("jam"))
        spread = None
        if raw.get("maksSpread") is not None:
            spread = self.number("maksSpread", raw["maksSpread"], 1e-6, 1e5)
        if self.items:
            raise DefinitionError(self.items)
        return Program(
            name=name, note=note.strip(), instruments=insts, timeframe=tf, both=both, buy=buy,
            sell=sell, stop=stop, target=target, exit_buy=exits[0], exit_sell=exits[1],
            guard=guard, hours=hours, max_spread=spread, definition=raw,
        )

    def _instruments(self, raw: Any) -> tuple[str, ...]:
        rows = [raw] if isinstance(raw, str) else raw
        if not isinstance(rows, list) or not rows:
            self.bad("instrumen", f"isi daftar dari {', '.join(SUPPORTED_INSTRUMENTS)}")
            return ()
        out: list[str] = []
        for i, item in enumerate(rows):
            canon = normalize_instrument(str(item))
            if not is_supported_instrument(str(item)):
                names = ", ".join(SUPPORTED_INSTRUMENTS)
                self.bad(f"instrumen[{i}]", f"{item!r} tidak ada. Pilihannya {names}")
            elif canon not in out:
                out.append(canon)
        return tuple(out)


def _whole(message: str) -> DefinitionError:
    """A problem with the text as a whole."""
    return DefinitionError([{"path": "", "message": message}])


def _json_from(text: str) -> Any:
    """AI answers often wrap the JSON in a code fence or a sentence: take the object out of it."""
    if len(text) > MAX_TEXT:
        raise _whole(f"teks terlalu panjang, maksimal {MAX_TEXT} huruf")
    body = text.strip()
    a, b = body.find("{"), body.rfind("}")
    if a < 0:
        raise _whole("tidak ada JSON di teks ini. JSON diawali tanda {")
    if b < a:
        raise _whole("JSON belum selesai: tanda } penutup tidak ada")
    start = body[:a].count("\n")
    try:
        return json.loads(body[a : b + 1], parse_constant=lambda c: _refuse(c))
    except json.JSONDecodeError as exc:
        raise DefinitionError(
            [{
                "path": f"baris {exc.lineno + start}",
                "message": f"JSON tidak bisa dibaca di huruf ke-{exc.colno}. Periksa koma, tanda "
                "kutip ganda, dan tanda kurung. Komentar tidak boleh ada di JSON",
            }]
        ) from exc
    except RecursionError as exc:
        raise _whole("JSON terlalu bersarang") from exc


def _refuse(constant: str) -> None:
    raise _whole(f"{constant} bukan angka yang boleh dipakai")


def parse(source: str | dict[str, Any]) -> Program:
    """Text or object -> ``Program``. Raises ``DefinitionError`` with everything that is wrong."""
    raw = _json_from(source) if isinstance(source, str) else source
    return _Checker().program(raw)


# ---------------------------------------------------------------------------------------------
# running
# ---------------------------------------------------------------------------------------------


def _view(program: Program, ctx: StrategyContext) -> View:
    return View(ctx.regime.bars, program.timeframe, ctx.spread)


def _distance(
    program: Program, view: View, level: tuple[Any, ...], buy: bool, entry: float
) -> float:
    """Price distance of a stop from ``entry``; negative = the level is on the wrong side."""
    kind = level[0]
    if kind == "atr":
        return level[1] * view.value(("var", "atr", (float(level[2]),), program.timeframe, 0), 0)
    if kind == "harga":
        return float(level[1])
    d = 1 if buy else -1
    if kind == "swing":
        side = "swing_low" if buy else "swing_high"
        at = view.value(("var", side, (float(level[1]),), program.timeframe, 0), 0)
        last = view.bar(0)
        at = min(at, last.l) if buy else max(at, last.h)
        pad = level[2] * view.value(("var", "atr", (14.0,), program.timeframe, 0), 0)
        return (entry - at) * d + pad
    return (entry - view.value(level[1] if buy else level[2], 0)) * d


def rules_entry(program: Program, ctx: StrategyContext) -> EntrySignal | Skip:
    rows = ctx.bars(program.timeframe)
    if not rows:
        return Skip("BLOCKED_NO_DATA", f"candle {program.timeframe} belum ada")
    sec = TF_SECONDS[program.timeframe]
    late = ctx.now_ts - (rows[-1].t + sec)
    # Switched on, or a cooldown ended, in the middle of a candle: the setup is already old.
    if late > max(60.0, sec * 0.2):
        return Skip("NO_SETUP", f"menunggu candle {program.timeframe} berikutnya selesai")
    view = _view(program, ctx)
    try:
        if not all(c.holds(view) for c in program.both):
            return Skip("NO_SETUP", "syarat umum belum terpenuhi")
        sides = [
            s
            for s, conds in (("buy", program.buy), ("sell", program.sell))
            if conds and all(c.holds(view) for c in conds)
        ]
        if not sides:
            return Skip("NO_SETUP", "syarat Buy dan Sell belum terpenuhi")
        if len(sides) == 2:
            return Skip("NO_SETUP", "syarat Buy dan Sell terpenuhi bersamaan, tidak ada arah")
        buy = sides[0] == "buy"
        d = 1 if buy else -1
        entry = ctx.ask if buy else ctx.bid
        dist = _distance(program, view, program.stop, buy, entry)
        if dist <= 0:
            return Skip("NO_SETUP", "Stop Loss berada di sisi yang salah dari entry")
        floor = float(ctx.cfg.strategy.minSlSpreadMultiplier) * ctx.spread
        dist = max(dist, floor, float(get_instrument_profile(ctx.instrument).min_sl_floor) * 1.05)
        goal: float | None = None
        t = program.target
        if t is not None:
            if t[0] == "rr":
                goal = t[1] * dist
            elif t[0] == "level":
                goal = -_distance(program, view, t, buy, entry)
            else:
                goal = _distance(program, view, t, buy, entry)
            if goal <= 0:
                return Skip("NO_SETUP", "Take Profit berada di sisi yang salah dari entry")
            need = ctx.cfg.filters.minTpToSpreadMultiplier * ctx.spread
            if goal < need:
                return Skip(
                    "BLOCKED_SPREAD_RATIO", f"jarak Take Profit {goal:.5g} di bawah {need:.5g}"
                )
    except NoData as exc:
        return Skip("BLOCKED_NO_DATA", f"candle belum cukup untuk {exc}")
    conds = (*program.both, *(program.buy if buy else program.sell))
    return EntrySignal(
        side=sides[0],
        entry=entry,
        stop_loss=entry - d * dist,
        take_profit=None if goal is None else entry + d * goal,
        reason="; ".join(c.text for c in conds)[:300],
        bar_ts=rows[-1].t,
    )


def rules_manage(program: Program, ctx: StrategyContext, pos: dict[str, Any]) -> list[ManageAction]:
    """Forced exits of the definition. Break even, trailing and partial are ``management.*``."""
    rows = ctx.bars(program.timeframe)
    opened = parse_ts(pos.get("opened_at"))
    if not rows or opened is None:
        return []
    sec = TF_SECONDS[program.timeframe]
    hold = ctx.cfg.strategy.maxHoldBars
    if hold and ctx.now_ts - opened.timestamp() >= hold * sec:
        text = f"sudah {hold} candle {program.timeframe}"
        return [ManageAction("close", text, "TIME_STOP_EXIT")]
    leave = program.exit_buy if pos["side"] == "buy" else program.exit_sell
    # Only a candle that closed after the entry can end the trade.
    if not leave or rows[-1].t + sec <= opened.timestamp():
        return []
    view = _view(program, ctx)
    try:
        if all(c.holds(view) for c in leave):
            text = "; ".join(c.text for c in leave)[:200]
            return [ManageAction("close", f"syarat keluar: {text}", "POSITION_CLOSED")]
    except NoData:
        return []
    return []
