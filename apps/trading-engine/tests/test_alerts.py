"""Price alarms and the margin warning, against the Exness stand-in."""

from __future__ import annotations

import pytest

from app.alerts import AlertDesk
from tests.test_manual import Desk, desk  # noqa: F401 - the fixture

ALARMS = "/v1/trading/alarms"


async def told(desk: Desk) -> list[str]:  # noqa: F811
    await desk.rt.notifier.drain()
    return [e["event"] for e in desk.told]


@pytest.mark.asyncio
async def test_an_alarm_goes_off_once_from_either_side(desk: Desk) -> None:  # noqa: F811
    up = (await desk.http.post(ALARMS, json={"instrument": "XAUUSD", "price": "2655"})).json()
    down = (await desk.http.post(ALARMS, json={"instrument": "XAUUSDm", "price": "2645.5"})).json()
    assert (up["price"], up["direction"]) == ("2655.00", "above")
    assert (down["price"], down["direction"]) == ("2645.50", "below")
    # The same request again is the same alarm.
    again = await desk.http.post(ALARMS, json={"instrument": "XAUUSD", "price": "2655.00"})
    assert again.status_code == 201 and again.json()["id"] == up["id"]

    await desk.quote("2654.99", "2655.19")
    assert await told(desk) == []
    await desk.quote("2656.10", "2656.30")
    await desk.quote("2654.00", "2654.20")
    await desk.quote("2657.00", "2657.20")
    assert await told(desk) == ["price_alarm"]
    [event] = desk.told
    assert (event["alarmPrice"], event["currentPrice"]) == ("2655.00", "2656.10")
    assert (event["instrument"], event["category"]) == ("XAUUSD", "alarm")

    items = {a["id"]: a for a in (await desk.http.get(ALARMS)).json()["items"]}
    assert items[up["id"]]["triggeredPrice"] == "2656.10"
    assert items[down["id"]]["triggeredAt"] is None

    # Moving it makes it wait again, now from the other side.
    moved = (await desk.http.put(f"{ALARMS}/{up['id']}", json={"price": "2650"})).json()
    assert (moved["direction"], moved["triggeredAt"]) == ("below", None)
    await desk.quote("2649.00", "2649.20")
    assert await told(desk) == ["price_alarm"] * 2

    # A restart reads them back.
    assert AlertDesk(desk.rt).view() == desk.rt.alerts.view()
    left = (await desk.http.delete(f"{ALARMS}/{down['id']}")).json()["items"]
    assert [a["id"] for a in left] == [up["id"]]


@pytest.mark.asyncio
async def test_an_alarm_needs_a_price_that_can_be_reached(desk: Desk) -> None:  # noqa: F811
    for body in (
        {"instrument": "XAUUSD", "price": "2650"},
        {"instrument": "XAUUSD", "price": "-1"},
        {"instrument": "XAUUSD", "price": "abc"},
        {"instrument": "DOGEUSD", "price": "1"},
    ):
        res = await desk.http.post(ALARMS, json=body)
        assert res.status_code == 422 and res.json()["detail"], body
    assert (await desk.http.put(f"{ALARMS}/tidak-ada", json={"price": "1"})).status_code == 404
    assert (await desk.http.get(ALARMS)).json()["items"] == []


@pytest.mark.asyncio
async def test_the_margin_warning_comes_once_per_stage(  # noqa: F811
    desk: Desk,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await desk.open("buy", "0.05")
    await desk.positions()
    account = await desk.rt.real.get_account(desk.rt.market_data.latest_tick)
    level = "400.00"

    async def get_account(_tick: object) -> object:
        return account.model_copy(update={"margin_level_pct": level})

    monkeypatch.setattr(desk.rt.real, "get_account", get_account)
    check = desk.rt.alerts.check_margin
    assert (await desk.http.get(ALARMS)).json()["marginLevelPct"] == 150
    await check()
    assert await told(desk) == []
    for level in ("149.00", "140.00", "160.00", "130.00"):  # noqa: B007 - read by get_account
        await check()
    assert await told(desk) == ["margin_low"]
    first = desk.told[0]
    assert (first["marginLevel"], first["marginCall"]) == ("149.00", False)
    assert first["stopOutLevel"] and first["openPositions"] == 1
    level = "20.00"
    await check()
    await check()
    assert await told(desk) == ["margin_low"] * 2 and desk.told[1]["marginCall"] is True
    level = "300.00"
    await check()
    level = "120.00"
    await check()
    assert len(await told(desk)) == 3

    off = await desk.http.put(f"{ALARMS}/margin", json={"levelPct": None})
    assert off.json()["marginLevelPct"] is None
    level = "15.00"
    await check()
    assert len(await told(desk)) == 3
    assert (await desk.http.put(f"{ALARMS}/margin", json={"levelPct": 5})).status_code == 422
    assert AlertDesk(desk.rt).view()["marginLevelPct"] is None
