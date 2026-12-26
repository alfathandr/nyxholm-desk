"""Exness stand-in over real HTTP and WebSocket, for tests that run whole engine processes.

    python -m tests.fake_exness 4600

Every account answers only to its own API key ("kunci-10010001" for 10010001), so an engine that
mixes two users up gets a 401 here. Accounts: 10010001, 10010003, 10010004 (USD), 10010002 (USC).
``GET /__uji/orders`` lists the orders received.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import math
import sys
import time
from datetime import UTC, datetime
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

DIGITS = {"XAUUSD": 2, "BTCUSD": 2, "ETHUSD": 2, "EURUSD": 5}
BASE = {"XAUUSD": 2650.0, "BTCUSD": 95000.0, "ETHUSD": 3400.0, "EURUSD": 1.08}
CONTRACT = {"XAUUSD": 100, "BTCUSD": 1, "ETHUSD": 1, "EURUSD": 100000}
STEP = {"M1": 60, "M5": 300, "M15": 900, "M30": 1800, "H1": 3600, "H4": 14400, "D1": 86400}


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat().replace("+00:00", "Z")


def price(base: str, ts: float) -> float:
    return BASE[base] * (1 + 0.0008 * math.sin(ts / 700) + 0.0001 * math.sin(ts / 17))


class Account:
    def __init__(self, number: str, currency: str, balance: float) -> None:
        self.number, self.currency, self.balance = number, currency, balance
        self.suffix = "c" if currency == "USC" else ""
        self.positions: dict[str, dict[str, Any]] = {}
        self.orders: dict[str, dict[str, Any]] = {}
        self.deals: list[dict[str, Any]] = []

    def base(self, instrument: str) -> str:
        return instrument.removesuffix("c") if self.suffix else instrument

    def quote(self, instrument: str) -> tuple[str, str]:
        base = self.base(instrument)
        bid, d = price(base, time.time()), DIGITS[base]
        return f"{bid:.{d}f}", f"{bid + 2 * 10**-d * 10**(d == 2):.{d}f}"

    def profit(self, p: dict[str, Any], volume: float) -> float:
        bid, ask = (float(x) for x in self.quote(p["instrument"]))
        move = (
            bid - float(p["open_price"])
            if p["direction"] == "buy"
            else float(p["open_price"]) - ask
        )
        # On a cent account a lot is a hundredth, and the amounts are in cents: the same number.
        return move * volume * CONTRACT[self.base(p["instrument"])]


ACCOUNTS = {
    a.number: a
    for a in (
        Account("10010001", "USD", 5000),
        Account("10010002", "USC", 70000),
        Account("10010003", "USD", 900),
        Account("10010004", "USD", 1500),
    )
}
ORDERS: list[dict[str, Any]] = []
_ids = itertools.count(1)


def error(status: int, code: int, message: str) -> JSONResponse:
    return JSONResponse({"code": code, "error_message": message}, status_code=status)


def account_of(conn: Request | WebSocket, number: str) -> Account | None:
    acc = ACCOUNTS.get(number)
    return acc if acc and conn.headers.get("EXN-API-KEY") == f"kunci-{number}" else None


def access_point(request: Request) -> JSONResponse:
    number = request.query_params["account_id"]
    if account_of(request, number) is None:
        return error(401, 1001, "AUTH_INVALID_SIGNATURE")
    return JSONResponse({"access_point": str(request.base_url).rstrip("/"), "account_id": number})


def deal(acc: Account, kind: str, p: dict[str, Any], volume: str, at: str, profit: float) -> None:
    acc.deals.insert(
        0,
        {
            "deal_id": f"d-{next(_ids)}",
            "type": kind,
            "position_id": p["position_id"],
            "instrument": p["instrument"],
            "direction": p["direction"],
            "volume": volume,
            "price": at,
            "profit": f"{profit:.2f}",
            "commission": "0.00",
            "swap": "0.00",
            "event_time": iso(time.time()),
        },
    )


async def api(request: Request) -> JSONResponse:
    area, number, rest = (request.path_params[k] for k in ("area", "number", "rest"))
    acc = account_of(request, number)
    if acc is None:
        return error(401, 1001, "AUTH_INVALID_SIGNATURE")
    parts = rest.split("/")
    if rest == "limits":
        return JSONResponse({"limits": {"rest": {"methods": []}}})
    if rest == "account":
        return JSONResponse(
            {"account_id": number, "settings": {"currency": acc.currency, "leverage": "1:500"}}
        )
    if rest == "instruments":
        return JSONResponse({"instruments": [b + acc.suffix for b in BASE]})
    if parts[0] == "instruments" and parts[-1] == "conditions":
        base = acc.base(parts[1])
        return JSONResponse(
            {
                "instrument": parts[1],
                "point_digits": DIGITS[base],
                "contract_size": str(CONTRACT[base]),
                "volume_min": "0.10" if base == "ETHUSD" else "0.01",
                "volume_max": "100",
                "volume_step": "0.01",
            }
        )
    if rest == "candles":
        q = request.query_params
        base, step = acc.base(q["instrument"]), STEP.get(q["timeframe"], 60)
        start = datetime.fromisoformat(q["from"].replace("Z", "+00:00")).timestamp()
        end = (
            datetime.fromisoformat(q["to"].replace("Z", "+00:00")).timestamp()
            if "to" in q
            else time.time()
        )
        first = math.ceil(max(start, end - step * 1500) / step) * step
        out, d = [], DIGITS[base]
        for t in range(int(first), int(min(end, time.time())), step):
            a, b = price(base, t), price(base, min(t + step, time.time()))
            hi, lo = max(a, b) * 1.0002, min(a, b) * 0.9998
            out.append(
                {
                    "time": t,
                    "open": f"{a:.{d}f}",
                    "high": f"{hi:.{d}f}",
                    "low": f"{lo:.{d}f}",
                    "close": f"{b:.{d}f}",
                    "volume": 10,
                }
            )
        return JSONResponse({"candles": out[: int(q.get("count", 1500))]})
    if rest == "snapshot":
        floating = sum(acc.profit(p, float(p["volume"])) for p in acc.positions.values())
        state = {
            "balance": f"{acc.balance:.2f}",
            "equity": f"{acc.balance + floating:.2f}",
            "used_margin": "0.00",
        }
        return JSONResponse(
            {
                "account_state": state,
                "positions": list(acc.positions.values()),
                "orders": list(acc.orders.values()),
            }
        )
    if rest == "deals":
        q = request.query_params
        since = q.get("from", "")
        return JSONResponse(
            {"deals": [x for x in acc.deals if x["event_time"] >= since], "next_cursor": None}
        )
    if rest == "orders" and area == "history":
        return JSONResponse({"orders": [], "next_cursor": None})

    body = json.loads(await request.body() or b"{}")
    now = iso(time.time())
    if rest == "positions" and request.method == "POST":
        ORDERS.append({"account": number, **body})
        bid, ask = acc.quote(body["instrument"])
        pid = f"p-{number}-{next(_ids)}"
        p = {
            "position_id": pid,
            "instrument": body["instrument"],
            "direction": body["side"],
            "volume": body["volume"],
            "open_price": ask if body["side"] == "buy" else bid,
            "swap": "0.00",
            "commission": "0.00",
            "comment": body.get("comment"),
            "create_time": now,
        }
        acc.positions[pid] = p
        if body.get("stop_loss_price") or body.get("take_profit_price"):
            oid = f"o-{next(_ids)}"
            acc.orders[oid] = {
                "order_id": oid,
                "order_type": "sltp",
                "position_id": pid,
                "state": "placed",
                "instrument": p["instrument"],
                "stop_loss_price": body.get("stop_loss_price"),
                "take_profit_price": body.get("take_profit_price"),
                "create_time": now,
            }
        deal(acc, "open", p, p["volume"], p["open_price"], 0)
        return JSONResponse(
            {"operation_id": f"op-{next(_ids)}", "status": "confirmed", "position_id": pid}
        )
    if parts[0] == "positions" and request.method == "DELETE":
        p = acc.positions.get(parts[1])
        if p is None:
            return error(404, 5000, "POSITION_NOT_FOUND")
        volume = request.query_params.get("volume") or p["volume"]
        profit = acc.profit(p, float(volume))
        bid, ask = acc.quote(p["instrument"])
        deal(acc, "close", p, volume, bid if p["direction"] == "buy" else ask, profit)
        acc.balance += profit
        left = round(float(p["volume"]) - float(volume), 2)
        if left > 0:
            p["volume"] = f"{left:.2f}"
        else:
            del acc.positions[parts[1]]
            acc.orders = {k: o for k, o in acc.orders.items() if o.get("position_id") != parts[1]}
        return JSONResponse({"operation_id": f"op-{next(_ids)}", "status": "confirmed"})
    if parts[0] == "orders" and request.method == "PATCH" and parts[1] in acc.orders:
        acc.orders[parts[1]].update(body)
        return JSONResponse({"operation_id": f"op-{next(_ids)}", "status": "confirmed"})
    return error(404, 2000, f"NOT_FOUND {request.method} {rest}")


async def stream(ws: WebSocket) -> None:
    acc = account_of(ws, ws.path_params["number"])
    if acc is None:
        await ws.close(1008)
        return
    await ws.accept()
    symbols: set[str] = set()

    async def listen() -> None:
        while True:
            text = json.dumps(json.loads(await ws.receive_text()))
            symbols.update(b + acc.suffix for b in BASE if f'"{b + acc.suffix}"' in text)

    task = asyncio.create_task(listen())
    try:
        while not task.done():
            if ws.path_params["kind"] == "ticks":
                for s in sorted(symbols):
                    bid, ask = acc.quote(s)
                    await ws.send_json(
                        {"instrument": s, "bid": bid, "ask": ask, "timestamp": iso(time.time())}
                    )
            await asyncio.sleep(0.5)
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


app = Starlette(
    routes=[
        Route("/__uji/orders", lambda _r: JSONResponse(ORDERS)),
        Route("/v1/trading/access-point", access_point),
        Route(
            "/v1/{area}/accounts/{number}/{rest:path}",
            api,
            methods=["GET", "POST", "PATCH", "DELETE"],
        ),
        WebSocketRoute("/v1/server-events/accounts/{number}/ws/{kind}", stream),
    ]
)

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[1]), log_level="warning")
