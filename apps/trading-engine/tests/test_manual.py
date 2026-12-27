"""Orders by hand against the Exness stand-in: close many, close by, trailing, account settings."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.domain import TickSnapshot
from app.exness.client import ExnessRestClient
from app.ledger.origins import ORIGIN_AI
from app.manual import ManualDesk, child_key, scale_out_due, trailed_stop
from app.runtime import TradingRuntime
from app.schemas.trading import TradingPosition
from tests import fake_exness as fake
from tests.sim_broker import sim_app
from tests.test_notifications import _make_real_test_runtime


def _tick(bid: str, ask: str) -> TickSnapshot:
    now = datetime.now(UTC)
    return TickSnapshot(
        instrument="XAUUSD", bid=Decimal(bid), ask=Decimal(ask), point_digits=2,
        source_timestamp=now, observed_at=now, source="exness_ws",
    )  # fmt: skip


class Desk:
    def __init__(self, rt: TradingRuntime, acc: fake.Account, http: Any, told: Any) -> None:
        self.rt, self.acc, self.http, self.told = rt, acc, http, told

    async def quote(self, bid: str, ask: str) -> None:
        self.bid_ask = (bid, ask)
        self.acc.quote = lambda _i: self.bid_ask  # type: ignore[method-assign]
        await self.rt.market_data.publish_tick(_tick(bid, ask))

    async def open(self, side: str, volume: str = "0.01", **extra: Any) -> str:
        body = {"side": side, "volume": volume, **extra}
        res = await self.http.post("/v1/trading/positions", json=body)
        assert res.status_code == 202, res.text
        return str(res.json()["positionId"])

    async def positions(self) -> dict[str, dict[str, Any]]:
        self.rt.real.invalidate_cache()
        items = (await self.http.get("/v1/trading/positions")).json()["items"]
        return {p["id"]: p for p in items}


@pytest_asyncio.fixture
async def desk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Desk]:
    acc = fake.Account("10010001", "USD", 5000)
    monkeypatch.setitem(fake.ACCOUNTS, "10010001", acc)
    rt, told = await _make_real_test_runtime(tmp_path, lambda _r: httpx.Response(500))
    await rt.real.rest.aclose()
    rest = rt.real._rest = ExnessRestClient(
        discovery_base_url="http://127.0.0.1:4600", api_key="kunci-10010001",
        private_key=Ed25519PrivateKey.generate(), account_id="10010001",
        transport=httpx.ASGITransport(app=fake.app),
    )  # fmt: skip
    await rest.bootstrap()
    limits = rt.store.get_risk_limits()
    rt.store.update_risk_limits(
        limits.model_copy(update={"max_lot_per_trade": "0.10", "max_total_lots": "0.50"})
    )
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    acc.streams.add(queue)

    async def events() -> None:
        while True:
            event = await queue.get()
            rt.real.apply_ws_event(event)
            await rt._on_exness_event(event)

    task = asyncio.create_task(events())
    app = sim_app(rt.settings, auto_connect_exness=False)
    app.state.runtime = rt
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://engine"
    ) as http:
        it = Desk(rt, acc, http, told)
        await it.quote("2650.00", "2650.20")
        yield it
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await rt.notifier.drain()
    await rest.aclose()


@pytest.mark.asyncio
async def test_a_manual_order_needs_no_stop_loss_and_says_nothing(desk: Desk) -> None:
    ids = [await desk.open("buy") for _ in range(8)]  # more than the bots' limit of positions
    assert set(await desk.positions()) == set(ids)
    res = await desk.http.post(
        "/v1/trading/orders",
        json={"orderType": "sltp", "positionId": ids[0], "stopLoss": "2640.00"},
    )
    assert res.status_code == 202, res.text
    held = res.json()["orderId"] or next(iter(desk.acc.orders))
    both = {"stopLoss": "2641.00", "takeProfit": "2660.00"}
    res = await desk.http.patch(f"/v1/trading/orders/{held}", json=both)
    assert res.status_code == 202, res.text
    pos = (await desk.positions())[ids[0]]
    assert (pos["stopLoss"], pos["takeProfit"]) == ("2641.00", "2660.00")
    # Taking the Stop Loss away leaves the Take Profit; taking that away too leaves no order.
    steps = [({"stopLoss": None}, (None, "2660.00")), ({"takeProfit": None}, (None, None))]
    for body, left in steps:
        res = await desk.http.patch(f"/v1/trading/orders/{held}", json=body)
        assert res.status_code == 202, res.text
        pos = (await desk.positions())[ids[0]]
        assert (pos["stopLoss"], pos["takeProfit"]) == left
    assert desk.acc.orders == {}
    await desk.rt.notifier.drain()
    assert desk.told == []


@pytest.mark.asyncio
async def test_a_limit_order_by_hand_is_placed_changed_and_withdrawn(desk: Desk) -> None:
    body = {"orderType": "limit", "side": "buy", "volume": "0.01", "price": "2600.00"}
    res = await desk.http.post("/v1/trading/orders", json=body)
    assert res.status_code == 202, res.text
    [oid] = desk.acc.orders
    res = await desk.http.patch(f"/v1/trading/orders/{oid}", json={"price": "2605.00"})
    assert res.status_code == 202, res.text
    assert desk.acc.orders[oid]["price"] == "2605.00"
    assert (await desk.http.delete(f"/v1/trading/orders/{oid}")).status_code == 202
    assert desk.acc.orders == {}
    [past] = (await desk.http.get("/v1/trading/history/orders")).json()["items"]
    assert (past["id"], past["state"], past["price"]) == (oid, "cancelled", "2605.00")


@pytest.mark.asyncio
@pytest.mark.parametrize("which", ["profit", "loss", "all"])
async def test_close_many_closes_only_the_ones_asked_for(desk: Desk, which: str) -> None:
    buy, sell = await desk.open("buy"), await desk.open("sell")
    limit = {"orderType": "limit", "side": "buy", "volume": "0.01", "price": "2600.00"}
    await desk.http.post("/v1/trading/orders", json=limit)
    await desk.quote("2655.00", "2655.20")  # the buy earns, the sell loses
    await desk.positions()
    res = await desk.http.post(
        "/v1/trading/positions/close-many",
        json={"which": which},
        headers={"Idempotency-Key": "tutup-0001"},
    )
    assert res.status_code == 200, res.text
    want = {"profit": {buy}, "loss": {sell}, "all": {buy, sell}}[which]
    assert (set(res.json()["closed"]), res.json()["failed"]) == (want, [])
    assert set(desk.acc.positions) == {buy, sell} - want
    assert len(desk.acc.orders) == 1  # the pending order is still there
    assert not desk.rt.kill_switch.status().active
    await asyncio.sleep(0.1)
    await desk.rt.notifier.drain()
    assert desk.told == []


@pytest.mark.asyncio
async def test_close_many_goes_on_after_a_refusal(desk: Desk) -> None:
    ids = {await desk.open("buy") for _ in range(3)}
    desk.acc.refuse_next = (4003, "MARKET_SESSION_CLOSED")
    res = (await desk.http.post("/v1/trading/positions/close-many", json={"which": "all"})).json()
    [failed] = res["failed"]
    assert failed["reason"] == "MARKET_SESSION_CLOSED"
    assert set(res["closed"]) == ids - {failed["positionId"]}
    assert set(desk.acc.positions) == {failed["positionId"]}
    assert child_key("a", "1") == child_key("a", "1") != child_key("a", "2")


@pytest.mark.asyncio
async def test_close_by_leaves_what_the_larger_position_has_more(desk: Desk) -> None:
    big, small = await desk.open("buy", "0.03"), await desk.open("sell", "0.01")
    same = await desk.open("buy")
    url = f"/v1/trading/positions/{big}/close-by"
    res = await desk.http.post(url, json={"positionId": same})
    assert res.status_code == 422
    assert (await desk.http.post(url, json={"positionId": "999"})).status_code == 404
    res = await desk.http.post(url, json={"positionId": small})
    assert (res.status_code, res.json()["status"]) == (202, "confirmed")
    left = await desk.positions()
    assert {k: p["volume"] for k, p in left.items()} == {big: "0.02", same: "0.01"}
    await asyncio.sleep(0.1)
    await desk.rt.notifier.drain()
    assert desk.told == []


@pytest.mark.asyncio
async def test_a_position_closed_by_its_stop_loss_is_told(desk: Desk) -> None:
    pid = await desk.open("buy", stopLoss="2640.00")
    await desk.positions()
    fake.finished(desk.acc, fake.close(desk.acc, pid, None, "sl"))
    await asyncio.sleep(0.1)
    await desk.rt.notifier.drain()
    [closed] = desk.told
    assert (closed["event"], closed["closeTrigger"]) == ("position_closed", "sl")


@pytest.mark.parametrize(
    ("side", "bid", "ask", "stop", "want"),
    [
        ("buy", "2654.99", "2655.19", None, None),  # not yet 5 in profit
        ("buy", "2655.00", "2655.20", None, "2650.00"),
        ("buy", "2658.00", "2658.20", "2654.00", None),  # never back
        ("buy", "2660.00", "2660.20", "2654.00", "2655.00"),
        ("sell", "2644.80", "2645.00", None, "2650.00"),
        ("sell", "2641.80", "2642.00", "2646.00", None),
        ("sell", "2639.80", "2640.00", "2646.00", "2645.00"),
    ],
)
def test_the_stop_follows_the_price_and_never_goes_back(
    side: str, bid: str, ask: str, stop: str | None, want: str | None
) -> None:
    pos = TradingPosition(
        id="1", mode="real", instrument="XAUUSD", side=side, volume="0.01", openPrice="2650.00",
        currentPrice=bid, stopLoss=stop, takeProfit=None, floatingPnl="0", commission="0",
        swap="0", usedMargin="0", openedAt=datetime.now(UTC),
    )  # fmt: skip
    assert trailed_stop(pos, _tick(bid, ask), Decimal(5)) == want


@pytest.mark.asyncio
async def test_trailing_moves_the_stop_quietly_and_survives_a_restart(desk: Desk) -> None:
    pid = await desk.open("buy")
    url = f"/v1/trading/positions/{pid}/trailing"
    assert (await desk.http.put(url, json={"distance": "0.10"})).status_code == 422  # < spread
    assert (await desk.http.put(url, json={"distance": "5"})).status_code == 200
    assert (await desk.positions())[pid]["trailingDistance"] == "5"
    desk.rt.manual = ManualDesk(desk.rt)  # as after a restart

    async def stop_at(bid: str, ask: str) -> str | None:
        await desk.quote(bid, ask)
        await desk.positions()
        await desk.rt._poll_real_positions_for_closes(None, force_refresh=True)
        desk.rt.manual._next_move.clear()
        await desk.rt.manual.step()
        return (await desk.positions())[pid]["stopLoss"]

    assert await stop_at("2652.00", "2652.20") is None
    assert await stop_at("2656.00", "2656.20") == "2651.00"
    assert await stop_at("2660.00", "2660.20") == "2655.00"
    assert await stop_at("2657.00", "2657.20") == "2655.00"
    assert (await desk.http.delete(url)).json()["trailingDistance"] is None
    assert await stop_at("2670.00", "2670.20") == "2655.00"
    await desk.rt.notifier.drain()
    assert desk.told == []


@pytest.mark.asyncio
async def test_trailing_is_not_for_a_position_of_a_bot(desk: Desk) -> None:
    pid = await desk.open("buy", stopLoss="2640.00")
    desk.rt.origins.register(pid, ORIGIN_AI)
    res = await desk.http.put(f"/v1/trading/positions/{pid}/trailing", json={"distance": "5"})
    assert res.status_code == 422


@pytest.mark.parametrize(
    ("side", "bid", "ask", "target", "want"),
    [
        ("buy", "2659.99", "2660.19", "2660.00", False),
        ("buy", "2660.00", "2660.20", "2660.00", True),
        ("sell", "2639.90", "2640.01", "2640.00", False),
        ("sell", "2639.80", "2640.00", "2640.00", True),
    ],
)
def test_scale_out_due_checks_executable_exit_side(
    side: str, bid: str, ask: str, target: str, want: bool
) -> None:
    pos = TradingPosition(
        id="1", mode="real", instrument="XAUUSD", side=side, volume="0.04", openPrice="2650.00",
        currentPrice=bid, stopLoss=None, takeProfit=None, floatingPnl="0", commission="0",
        swap="0", usedMargin="0", openedAt=datetime.now(UTC),
    )  # fmt: skip
    assert scale_out_due(pos, _tick(bid, ask), Decimal(target)) is want


@pytest.mark.asyncio
async def test_scale_out_closes_partial_moves_sl_to_be_once_and_survives_restart(
    desk: Desk,
) -> None:
    pid = await desk.open("buy", volume="0.04", stopLoss="2640.00")
    url = f"/v1/trading/positions/{pid}/scale-out"
    # Rejects target <= current price, full volume, and invalid remainder.
    assert (
        await desk.http.put(
            url, json={"targetPrice": "2649.00", "closeVolume": "0.02", "moveSlToBe": True}
        )
    ).status_code == 422
    assert (
        await desk.http.put(
            url, json={"targetPrice": "2660.00", "closeVolume": "0.04", "moveSlToBe": True}
        )
    ).status_code == 422
    res = await desk.http.put(
        url, json={"targetPrice": "2660.00", "closeVolume": "0.02", "moveSlToBe": True}
    )
    assert res.status_code == 200, res.text
    assert (await desk.positions())[pid]["scaleOut"] == {
        "targetPrice": "2660.00",
        "closeVolume": "0.02",
        "moveSlToBe": True,
    }
    # Survives restart
    desk.rt.manual = ManualDesk(desk.rt)

    async def step_at(bid: str, ask: str) -> dict[str, Any]:
        await desk.quote(bid, ask)
        await desk.positions()
        await desk.rt._poll_real_positions_for_closes(None, force_refresh=True)
        await desk.rt.manual.step()
        return (await desk.positions())[pid]

    before = await step_at("2658.00", "2658.20")
    assert before["volume"] == "0.04"
    assert before["stopLoss"] == "2640.00"
    assert before["scaleOut"] is not None

    hit = await step_at("2660.00", "2660.20")
    assert hit["volume"] == "0.02"
    assert hit["stopLoss"] == hit["openPrice"]
    assert hit["scaleOut"] is None

    # Must not fire a second time on subsequent ticks above TP1
    again = await step_at("2665.00", "2665.20")
    assert again["volume"] == "0.02"


@pytest.mark.asyncio
async def test_scale_out_can_be_cleared_and_refuses_bot_positions(desk: Desk) -> None:
    pid = await desk.open("buy", volume="0.04", stopLoss="2640.00")
    url = f"/v1/trading/positions/{pid}/scale-out"
    assert (
        await desk.http.put(
            url, json={"targetPrice": "2660.00", "closeVolume": "0.02", "moveSlToBe": False}
        )
    ).status_code == 200
    assert (await desk.http.delete(url)).json()["scaleOut"] is None
    assert (await desk.positions())[pid]["scaleOut"] is None

    bot_pid = await desk.open("buy", volume="0.04", stopLoss="2640.00")
    desk.rt.origins.register(bot_pid, ORIGIN_AI)
    res = await desk.http.put(
        f"/v1/trading/positions/{bot_pid}/scale-out",
        json={"targetPrice": "2660.00", "closeVolume": "0.02", "moveSlToBe": True},
    )
    assert res.status_code == 422


@pytest.mark.asyncio
async def test_the_account_at_exness(desk: Desk) -> None:
    base = "/v1/trading/exness-account"
    info = (await desk.http.get(base)).json()
    assert (info["isDemo"], info["leverage"], info["executionMode"]) == (True, "500", "market")
    res = await desk.http.put(f"{base}/leverage", json={"leverage": 200})
    assert (res.status_code, res.json()["leverage"]) == (200, "200")
    res = await desk.http.put(f"{base}/execution-type", json={"executionType": "INSTANT"})
    assert (res.status_code, res.json()["executionMode"]) == (200, "instant")
    for amount, status in (("100.25", 202), ("0", 422), ("1.00001", 422), ("-5", 422)):
        res = await desk.http.post(f"{base}/deposit", json={"amount": amount})
        assert res.status_code == status, res.text
    assert desk.acc.balance == 5100.25


@pytest.mark.asyncio
async def test_no_deposit_into_a_real_account(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    async def real_account() -> dict[str, Any]:
        return {"is_demo": False, "settings": {}}

    monkeypatch.setattr(desk.rt.real.rest, "get_account_details", real_account)
    res = await desk.http.post("/v1/trading/exness-account/deposit", json={"amount": "10"})
    assert (res.status_code, res.json()["code"]) == (422, "demo_only")
    assert desk.acc.balance == 5000


@pytest.mark.asyncio
async def test_the_conditions_of_an_instrument(desk: Desk) -> None:
    info = (await desk.http.get("/v1/trading/instruments/EURUSD/conditions")).json()
    assert (info["swapLong"], info["volumeMin"], info["orderTypes"]) == (
        "-6.35", "0.01", ["market", "limit", "stop"],
    )  # fmt: skip
    assert info["commission"] is None  # not sent: not made up
    assert (info["higherMarginNow"], info["higherMarginPeriods"]) == (False, [])
    assert desk.rt.active_instrument == "XAUUSD"
    assert (await desk.http.get("/v1/trading/instruments/ABC/conditions")).status_code == 404


@pytest.mark.asyncio
async def test_status_quote_reports_median_spread_and_spike_ratio(desk: Desk) -> None:
    # Seed 5 normal ticks (spread 0.20) in MarketDataHub so rolling median is established.
    for _ in range(5):
        desk.rt.pybots.hub.on_tick(_tick("2650.00", "2650.20"))
    await desk.quote("2650.00", "2650.60")  # 3x median spread
    desk.rt.pybots.hub.on_tick(_tick("2650.00", "2650.60"))
    quote = (await desk.http.get("/v1/trading/status")).json()["quote"]
    assert quote["medianSpreadPrice"] == "0.20"
    assert quote["spreadRatio"] == 3.0
