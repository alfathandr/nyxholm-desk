"""Exness stand-in over real HTTP and WebSocket, for tests that run whole engine processes.

    python -m tests.fake_exness 4600

Every account answers only to its own API key ("kunci-10010001" for 10010001), so an engine that
mixes two users up gets a 401 here. Accounts: 10010001, 10010003, 10010004 (USD), 10010002 (USC).
``GET /__uji/orders`` lists the orders received. ``POST /__uji/close/{account}/{position}/{reason}``
closes a position the way the broker does (sl, tp, so).

The shapes follow https://www.exness-api.com/openapi/trading.public.yaml: an order is only accepted
at first and its result comes as ``transaction_event`` or from the operation status, and the history
runs from old to new.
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

DIGITS = {"XAUUSD": 2, "BTCUSD": 2, "ETHUSD": 2, "EURUSD": 5, "XAGUSD": 3, "GBPUSD": 5, "USDJPY": 3}
BASE = {"XAUUSD": 2650.0, "BTCUSD": 95000.0, "ETHUSD": 3400.0, "EURUSD": 1.08,
        "XAGUSD": 42.6, "GBPUSD": 1.27, "USDJPY": 157.0}
CONTRACT = {"XAUUSD": 100, "BTCUSD": 1, "ETHUSD": 1, "EURUSD": 100000,
            "XAGUSD": 5000, "GBPUSD": 100000, "USDJPY": 100000}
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
        self.closed_orders: list[dict[str, Any]] = []
        self.operations: dict[str, dict[str, Any]] = {}
        self.streams: set[asyncio.Queue[dict[str, Any]]] = set()
        self.leverage, self.execution = "500", "market"
        self.refuse_next: tuple[int, str] | None = None  # accepted, then rejected

    def state(self) -> dict[str, str]:
        floating = sum(self.profit(p, float(p["volume"])) for p in self.positions.values())
        return {
            "balance": f"{self.balance:.2f}",
            "equity": f"{self.balance + floating:.2f}",
            "used_margin": "0.00",
        }

    def snapshot(self) -> dict[str, Any]:
        return {
            "account_state": self.state(),
            "positions": list(self.positions.values()),
            "orders": list(self.orders.values()),
        }

    def publish(self, event: dict[str, Any]) -> None:
        for queue in self.streams:
            queue.put_nowait(event)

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
        value = move * volume * CONTRACT[self.base(p["instrument"])]
        return value / bid if p["instrument"].startswith("USDJPY") else value


ACCOUNTS = {
    a.number: a
    for a in (
        Account("10010001", "USD", 5000),
        Account("10010002", "USC", 70000),
        Account("10010003", "USD", 900),
        Account("10010004", "USD", 1500),
        Account("10010005", "USD", 1500),
        Account("10010006", "USD", 800),
        Account("10010007", "USD", 1000),
        Account("10010008", "USD", 1200),
        Account("10010009", "USD", 3000),
    )
}
ORDERS: list[dict[str, Any]] = []
_ids = itertools.count(700100)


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


def finished(acc: Account, payload: dict[str, Any], request: Request | None = None) -> JSONResponse:
    """The ACK, and the result of the operation right after it."""
    event: dict[str, Any] = {
        "event_type": "transaction_event",
        "status": "success",
        "event_time": iso(time.time()),
        "payload": {**payload, "account_state": {**acc.state(), "leverage": acc.leverage}},
    }
    if request is None:  # the broker's own transaction
        acc.publish(event)
        return JSONResponse({"status": "closed"})
    ids = {
        "operation_id": str(next(_ids)),
        "client_request_id": request.headers.get("EXN-IDEMPOTENCY-KEY"),
    }
    now = iso(time.time())
    acc.operations[ids["operation_id"]] = {
        **ids, "status": "confirmed", "created_at": now, "updated_at": now,
    }
    asyncio.get_running_loop().call_later(0.05, acc.publish, {**event, **ids})
    return JSONResponse({**ids, "status": "accepted"}, status_code=202)


def refused(acc: Account, code: int, message: str, request: Request) -> JSONResponse:
    result = {
        "operation_id": str(next(_ids)),
        "client_request_id": request.headers.get("EXN-IDEMPOTENCY-KEY"),
        "status": "rejected",
        "error_code": code,
        "error_message": message,
    }
    acc.operations[str(result["operation_id"])] = result
    event = {**result, "event_type": "transaction_event", "payload": {}}
    asyncio.get_running_loop().call_later(0.05, acc.publish, event)
    ack = {k: result[k] for k in ("operation_id", "client_request_id")}
    return JSONResponse({**ack, "status": "accepted"}, status_code=202)


def filled(acc: Account, p: dict[str, Any], side: str, reason: str = "undefined") -> dict[str, Any]:
    order = {
        "order_id": str(next(_ids)),
        "order_type": "market" if reason == "undefined" else "sltp",
        "position_id": p["position_id"],
        "state": "filled",
        "direction": side,
        "instrument": p["instrument"],
        "reason": reason,
        "create_time": iso(time.time()),
    }
    acc.closed_orders.append({"event_time": iso(time.time()), "order": order})
    return order


def deal(
    acc: Account, kind: str, p: dict[str, Any], order: dict[str, Any], volume: str, at: str,
    profit: float,
) -> dict[str, Any]:
    now = iso(time.time())
    row = {
        "deal_id": str(next(_ids)),
        "order_id": order["order_id"],
        "position_id": p["position_id"],
        "type": kind,
        "direction": order["direction"],
        "instrument": p["instrument"],
        "volume": volume,
        "price": at,
        "profit": {"amount": f"{profit:.2f}", "currency": acc.currency},
        "commission": "0.00",
        "create_time": now,
    }
    acc.deals.append({"event_time": now, "deal": row})
    return row


def close(acc: Account, pid: str, volume: str | None, reason: str = "undefined") -> dict[str, Any]:
    p = acc.positions[pid]
    volume = volume or p["volume"]
    profit = acc.profit(p, float(volume))
    bid, ask = acc.quote(p["instrument"])
    buy = p["direction"] == "buy"
    order = filled(acc, p, "sell" if buy else "buy", reason)
    row = deal(acc, "close", p, order, volume, bid if buy else ask, profit)
    acc.balance += profit
    left = round(float(p["volume"]) - float(volume), 2)
    p["volume"] = f"{left:.2f}"
    if left <= 0:
        p["state"] = "closed"
        del acc.positions[pid]
        acc.orders = {k: o for k, o in acc.orders.items() if o.get("position_id") != pid}
    return {"orders": [order], "deals": [row], "positions": [dict(p)]}


def close_by(acc: Account, pid: str, other: str) -> dict[str, Any]:
    volume = min((acc.positions[x]["volume"] for x in (pid, other)), key=float)
    a, b = close(acc, pid, volume, "close_by"), close(acc, other, volume, "close_by")
    return {k: a[k] + b[k] for k in a}


async def account_api(request: Request) -> JSONResponse:
    """The Exness Account API: https://www.exness-api.com/accounts/guides/account-settings"""
    number, setting = (request.path_params[k] for k in ("number", "setting"))
    acc = account_of(request, number)
    if acc is None:
        return error(401, 1001, "AUTH_INVALID_SIGNATURE")
    body = json.loads(await request.body())
    if setting == "deposit" and request.method == "POST" and isinstance(body["amount"], str):
        key = request.headers["EXN-IDEMPOTENCY-KEY"]
        if key not in acc.operations:
            acc.operations[key] = body
            acc.balance += float(body["amount"])
        return JSONResponse({}, status_code=202)
    if setting == "leverage_desired" and request.method == "PATCH":
        acc.leverage = str(int(body["leverage_desired"]))
        return JSONResponse({})
    if setting == "execution_type" and body["execution_type"] in ("INSTANT", "MARKET"):
        acc.execution = body["execution_type"].lower()
        return JSONResponse({})
    return error(400, 3001, "REQUEST_INVALID_PARAMETERS")


async def broker_close(request: Request) -> JSONResponse:
    number, pid, reason = (request.path_params[k] for k in ("number", "pid", "reason"))
    acc = ACCOUNTS[number]
    return finished(acc, close(acc, pid, None, reason))


def place(acc: Account, body: dict[str, Any], request: Request) -> JSONResponse:
    """A limit or stop order, or the SL/TP of an open position."""
    oid, kind = str(next(_ids)), body["type"]
    order = {
        "order_id": oid,
        "order_type": kind,
        "state": "placed",
        "stop_loss_price": body.get("stop_loss_price"),
        "take_profit_price": body.get("take_profit_price"),
        "create_time": iso(time.time()),
    }
    if kind == "sltp":
        if body["position_id"] not in acc.positions:
            return error(404, 3013, "REQUEST_POSITION_NOT_FOUND")
        order["position_id"] = body["position_id"]
    else:
        order |= {k: body[k] for k in ("instrument", "volume", "price")}
        order["direction"] = body["side"]
    acc.orders[oid] = order
    return finished(acc, {"orders": [dict(order)]}, request)


def history(rows: list[dict[str, Any]], q: Any) -> JSONResponse:
    start = int(q["cursor"]) if "cursor" in q else 0
    if "cursor" not in q:
        since = datetime.fromisoformat(q["from"].replace("Z", "+00:00"))
        while start < len(rows) and (
            datetime.fromisoformat(rows[start]["event_time"].replace("Z", "+00:00")) < since
        ):
            start += 1
    end = start + int(q.get("limit", 100))
    more = end < len(rows)
    return JSONResponse(
        {"items": rows[start:end], "has_more": more, **({"next_cursor": str(end)} if more else {})}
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
            {
                "account_id": number,
                "account_type": "standard",
                "is_demo": True,
                "settings": {
                    "currency": acc.currency,
                    "leverage": acc.leverage,
                    "account_status": "active",
                    "trade_mode": "enabled",
                    "execution_mode": acc.execution,
                    "margin_call_level": "60",
                    "stopout_level": "0",
                },
            }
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
                "exec_mode": acc.execution,
                "swap_long": "-6.35",
                "swap_short": "2.14",
                "swap_multipliers": [{"day": "WED", "multiplier": 3}],
                "order_types": ["market", "limit", "stop"],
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
            ohlc = {"open": a, "high": hi, "low": lo, "close": b}
            side = {k: f"{v:.{d}f}" for k, v in ohlc.items()}
            if q.get("price_type") == "both":
                out.append({"time": t, "bid": side, "ask": side, "volume": 10})
            else:
                out.append({"time": t, **side, "volume": 10})
        return JSONResponse({"candles": out[: int(q.get("count", 1500))]})
    if rest == "snapshot":
        return JSONResponse(acc.snapshot())
    if rest == "deals":
        return history(acc.deals, request.query_params)
    if rest == "orders" and area == "history":
        return history(acc.closed_orders, request.query_params)
    if parts[0] == "operations" and parts[1] in acc.operations:
        return JSONResponse(acc.operations[parts[1]])

    body = json.loads(await request.body() or b"{}")
    now = iso(time.time())
    if acc.refuse_next is not None and request.method != "GET":
        (code, message), acc.refuse_next = acc.refuse_next, None
        return refused(acc, code, message, request)
    if rest == "positions" and request.method == "POST":
        ORDERS.append({"account": number, **body})
        bid, ask = acc.quote(body["instrument"])
        pid = f"{number}{next(_ids)}"  # tells whose it is
        p = {
            "position_id": pid,
            "instrument": body["instrument"],
            "direction": body["side"],
            "initial_volume": body["volume"],
            "volume": body["volume"],
            "state": "open",
            "open_price": ask if body["side"] == "buy" else bid,
            "swap": "0.00",
            "commission": "0.00",
            "create_time": now,
        }
        acc.positions[pid] = p
        orders = [filled(acc, p, p["direction"])]
        if body.get("stop_loss_price") or body.get("take_profit_price"):
            oid = str(next(_ids))
            acc.orders[oid] = {
                "order_id": oid,
                "order_type": "sltp",
                "position_id": pid,
                "state": "placed",
                "stop_loss_price": body.get("stop_loss_price"),
                "take_profit_price": body.get("take_profit_price"),
                "create_time": now,
            }
            orders.append(acc.orders[oid])
        row = deal(acc, "open", p, orders[0], p["volume"], p["open_price"], 0)
        return finished(acc, {"orders": orders, "deals": [row], "positions": [dict(p)]}, request)
    if parts[0] == "positions" and request.method == "DELETE":
        if parts[1] not in acc.positions:
            return error(404, 3013, "REQUEST_POSITION_NOT_FOUND")
        other = request.query_params.get("close_by_position_id")
        if other is not None:
            if other not in acc.positions:
                return error(404, 3013, "REQUEST_POSITION_NOT_FOUND")
            return finished(acc, close_by(acc, parts[1], other), request)
        return finished(acc, close(acc, parts[1], request.query_params.get("volume")), request)
    if rest == "orders" and request.method == "POST":
        return place(acc, body, request)
    if parts[0] == "orders" and request.method == "DELETE" and parts[1] in acc.orders:
        order = {**acc.orders.pop(parts[1]), "state": "cancelled"}
        acc.closed_orders.append({"event_time": now, "order": order})
        return finished(acc, {"orders": [order]}, request)
    if parts[0] == "orders" and request.method == "PATCH" and parts[1] in acc.orders:
        order = acc.orders[parts[1]]
        order.update(body)
        if order["order_type"] == "sltp" and not (
            order.get("stop_loss_price") or order.get("take_profit_price")
        ):
            return refused(acc, 3001, "REQUEST_INVALID_PARAMETERS", request)
        return finished(acc, {"orders": [dict(acc.orders[parts[1]])]}, request)
    return error(404, 2000, f"NOT_FOUND {request.method} {rest}")


async def stream(ws: WebSocket) -> None:
    acc = account_of(ws, ws.path_params["number"])
    if acc is None:
        await ws.close(1008)
        return
    await ws.accept()
    symbols: set[str] = set()
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    ticks = ws.path_params["kind"] == "ticks"

    async def listen() -> None:
        while True:
            message = json.loads(await ws.receive_text())
            text = json.dumps(message)
            symbols.update(b + acc.suffix for b in BASE if f'"{b + acc.suffix}"' in text)
            topic = (message.get("subscribe") or {}).get("event")
            if topic == "transactions":
                queue.put_nowait(
                    {"event_type": "trading_state_snapshot", "payload": acc.snapshot()}
                )
            elif topic == "hmr":
                queue.put_nowait({"event_type": "hmr_snapshot", "periods": []})

    task = asyncio.create_task(listen())
    if not ticks:
        acc.streams.add(queue)
    try:
        while not task.done():
            if ticks:
                for s in sorted(symbols):
                    bid, ask = acc.quote(s)
                    await ws.send_json(
                        {"instrument": s, "bid": bid, "ask": ask, "timestamp": iso(time.time())}
                    )
                await asyncio.sleep(0.5)
                continue
            try:
                event = await asyncio.wait_for(queue.get(), 2)
            except TimeoutError:
                event = {
                    "event_type": "account_state_event",
                    "event_time": iso(time.time()),
                    "payload": {"account_state": acc.state()},
                }
            await ws.send_json(event)
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        acc.streams.discard(queue)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


app = Starlette(
    routes=[
        Route("/__uji/orders", lambda _r: JSONResponse(ORDERS)),
        Route("/__uji/close/{number}/{pid}/{reason}", broker_close, methods=["POST"]),
        Route("/v1/trading/access-point", access_point),
        Route("/v1/accounts/{number}/{setting}", account_api, methods=["POST", "PATCH"]),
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
