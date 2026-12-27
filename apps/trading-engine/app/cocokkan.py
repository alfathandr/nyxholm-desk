"""Compares what the bots booked with the deal history of Exness, for every engine running here.

    docker compose exec desk-engine python -m app.cocokkan [days, 1 to 6]

It only reads, through the same two routes the app shows. Exness returns seven days of deals, so the
window ends there. Exit code 1 means there is a difference, 2 that an engine could not be read.
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from collections import defaultdict
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

CLOSES = ("close", "sl", "tp", "stop_out")
FEES = ("swap_fee", "commission")
CENT = Decimal("0.01")
MAX_PAGES = 100


@dataclass(frozen=True, slots=True)
class Running:
    label: str
    port: int
    token: str


def running(proc: Path = Path("/proc")) -> list[Running]:
    """The engines of this container, from their own environment. Asking the gateway for the list
    would replace the report of the supervisor."""
    found = {}
    for environ in proc.glob("[0-9]*/environ"):
        try:
            raw = environ.read_bytes().decode(errors="replace")
        except OSError:
            continue
        env = dict(p.split("=", 1) for p in raw.split("\0") if "=" in p)
        if env.get("NYX_ENGINE_TOKEN") and env.get("TRADING_HTTP_PORT", "").isdigit():
            port = int(env["TRADING_HTTP_PORT"])
            found[port] = Running(env.get("NYX_ENGINE_LABEL", "?"), port, env["NYX_ENGINE_TOKEN"])
    return [found[p] for p in sorted(found)]


class Client:
    def __init__(self, engine: Running) -> None:
        self._base = f"http://127.0.0.1:{engine.port}/v1/trading"
        self._auth = {"Authorization": f"Bearer {engine.token}"}
        self._http = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def get(self, path: str, **query: Any) -> dict[str, Any]:
        url = f"{self._base}{path}?{urlencode({k: v for k, v in query.items() if v is not None})}"
        request = urllib.request.Request(url, headers=self._auth)  # noqa: S310
        with self._http.open(request, timeout=60) as resp:
            return json.load(resp)  # type: ignore[no-any-return]

    def pages(self, path: str, **query: Any) -> Iterator[dict[str, Any]]:
        cursor = None
        for _ in range(MAX_PAGES):
            page = self.get(path, cursor=cursor, **query)
            yield from page["items"]
            cursor = page.get("nextCursor")
            if not cursor:
                return
        raise ValueError("terlalu banyak halaman")


def compare(
    trades: list[Mapping[str, Any]],
    deals: list[Mapping[str, Any]],
    open_ids: set[str],
    units_per_usd: Decimal,
) -> tuple[int, list[str], Decimal]:
    """(trades that match, differences, broker costs that the bots do not count)."""
    by_position: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for d in deals:
        if d.get("positionId"):
            by_position[str(d["positionId"])].append(d)
    matched, costs, wrong = 0, Decimal(0), []
    for t in trades:
        pid = str(t["positionId"])
        name = f"{t['botName']} {t['instrument']} {t['side']} posisi {pid}"
        mine = by_position.get(pid, [])
        opened = [d for d in mine if d["kind"] == "open"]
        closed = [d for d in mine if d["kind"] in CLOSES]
        if not closed:
            wrong.append(f"{name}: tercatat ditutup bot, tidak ada penutupannya di Exness")
            continue
        problems = []
        volume = sum((Decimal(d["volume"]) for d in closed), Decimal(0))
        if volume != Decimal(str(t["volume"])):
            problems.append(f"lot bot {t['volume']}, Exness {volume}")
        prices = {Decimal(d["entryPrice"]) for d in opened if d.get("entryPrice")}
        if prices and Decimal(str(t["entryPrice"])) not in prices:
            problems.append(f"harga buka bot {t['entryPrice']}, Exness {min(prices)}")
        # netPnl of a deal is profit - commission + swap. Bots book the price movement only.
        # A swap or admin fee is also a deal of its own, and then all of it is a cost.
        cost = sum(
            (
                Decimal(d["netPnl"])
                if d["kind"] in FEES
                else Decimal(d["swap"]) - Decimal(d["commission"])
                for d in mine
            ),
            Decimal(0),
        )
        profit = sum((Decimal(d["netPnl"]) for d in mine), Decimal(0)) - cost
        booked = Decimal(str(t["netPnlUsd"])) * units_per_usd
        # Exness rounds every deal to a cent.
        if abs(profit - booked) > CENT * len(closed):
            problems.append(f"hasil bot {booked:.2f}, Exness {profit:.2f}")
        if problems:
            wrong.append(f"{name}: {'; '.join(problems)}")
        else:
            matched += 1
        costs += cost
    known = {str(t["positionId"]) for t in trades} | open_ids
    for pid, mine in by_position.items():
        bot = next((d for d in mine if d.get("positionOrigin") == "PYTHON_BOT"), None)
        if bot and pid not in known and any(d["kind"] in CLOSES for d in mine):
            name = f"{bot['instrument']} posisi {pid}"
            wrong.append(f"{name}: ditutup di Exness, tidak tercatat di bot")
    return matched, wrong, costs


def check(client: Client, since: datetime) -> tuple[int, list[str], Decimal, str]:
    account = client.get("/account")
    currency = str(account["currency"])
    units = Decimal(1) if currency == "USD" else Decimal(account.get("accountUnitsPerUsd") or 0)
    if units <= 0:
        raise ValueError(f"kurs {currency} terhadap USD belum diisi di akun")
    # A position that opened before the first deal Exness returns has only half of its deals here.
    trades = [
        t
        for t in client.pages("/python-bots/trades", since=since.isoformat(), limit=500)
        if datetime.fromisoformat(t["openedAt"]) >= since
    ]
    deals = [
        d
        for d in client.pages("/history", limit=100)
        if datetime.fromisoformat(d["timestamp"]) >= since
    ]
    opened = {str(d["positionId"]) for d in deals if d["kind"] == "open"}
    ids = {str(t["positionId"]) for t in trades}
    deals = [d for d in deals if str(d.get("positionId")) in opened | ids]
    open_ids = {str(p["id"]) for p in client.get("/positions")["items"]}
    return *compare(trades, deals, open_ids, units), currency


def main(argv: list[str]) -> int:
    try:
        days = int(argv[0]) if argv else 6
    except ValueError:
        days = 0
    if not 1 <= days <= 6:
        print("pemakaian: python -m app.cocokkan [jumlah hari, 1 sampai 6]", file=sys.stderr)
        return 2
    engines = running()
    if not engines:
        print("tidak ada engine yang berjalan", file=sys.stderr)
        return 2
    since = datetime.now(UTC) - timedelta(days=days)
    code = 0
    for e in engines:
        try:
            matched, wrong, costs, currency = check(Client(e), since)
        except urllib.error.HTTPError as exc:
            if exc.code == 409:  # NoAccountError
                print(f"engine {e.label}: belum ada akun Exness yang aktif")
                continue
            print(f"engine {e.label}: tidak bisa diperiksa ({exc})")
            code = 2
            continue
        except (OSError, KeyError, ValueError, ArithmeticError) as exc:
            print(f"engine {e.label}: tidak bisa diperiksa ({exc})")
            code = 2
            continue
        print(
            f"engine {e.label}: {matched} trade bot cocok, {len(wrong)} selisih, {days} hari. "
            f"Komisi dan swap di luar hitungan bot: {costs:.2f} {currency}"
        )
        for line in wrong:
            print(f"  {line}")
        if wrong:
            code = max(code, 1)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
