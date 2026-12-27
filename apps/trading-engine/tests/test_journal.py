"""The trading journal: watched levels, booked trades, notes, figures, one journal per account."""

from __future__ import annotations

from typing import Any

import pytest

from app.journal import describe, insights, mark_reentries, summarize
from tests.test_manual import Desk, desk  # noqa: F401 - the fixture


def _row(net: str = "10.00", **over: Any) -> dict[str, Any]:
    return {
        "position_id": "1", "instrument": "XAUUSD", "side": "buy", "volume": "0.01",
        "entry_price": "2600.00", "exit_price": "2610.00", "commission": "0.00", "swap": "0.00",
        "net": net, "opened_at": "2026-01-05T07:00:00+00:00",
        "closed_at": "2026-01-05T07:30:00+00:00", "watched_from": "2026-01-05T07:00:01+00:00",
        "exit_reason": "TP_HIT", "closes": 1, "origin": "MANUAL", "bot_id": "manual",
        "bot_name": "Manual", "entry_reason": None, "first_sl": "2595.00", "first_tp": "2610.00",
        "last_sl": "2595.00", "last_tp": "2610.00", "best_price": "2611.00",
        "worst_price": "2597.50", **over,
    }  # fmt: skip


def test_a_trade_is_measured_against_its_first_stop_loss() -> None:
    t = describe(_row())
    assert (t["r"], t["durationSeconds"], t["session"]) == (2.0, 1800.0, "asia")
    assert t["best"] == {"price": "2611.00", "money": "11.00", "r": 2.2}
    assert t["worst"] == {"price": "2597.50", "money": "2.50", "r": 0.5}
    assert t["flags"] == ["GOOD_R"]
    sell = describe(_row(
        "-6.10", side="sell", exit_price="2605.00", commission="1.10", first_sl="2603.00",
        best_price="2596.00", worst_price="2605.20", exit_reason="SL_HIT",
    ))  # fmt: skip
    assert (sell["r"], sell["gross"], sell["best"]["r"]) == (-1.67, "-5.00", 1.33)
    assert sell["flags"] == ["GAVE_BACK", "BIG_LOSS"]


def test_what_cannot_be_known_is_not_made_up() -> None:
    t = describe(_row(first_sl=None, watched_from=None, best_price=None, worst_price=None))
    assert (t["r"], t["best"], t["worst"], t["flags"]) == (None, None, None, [])
    assert describe(_row(first_sl=None))["flags"] == ["NO_STOP"]
    assert describe(_row(first_sl="2601.00"))["r"] is None  # it already stood in profit
    past = describe(_row(best_price="2609.00"))["best"]
    assert past["price"] == "2610.00"  # the Take Profit was hit between two looks at the price
    flat = describe(_row("0.00", exit_price="2600.00"))
    assert (flat["best"]["money"], flat["best"]["r"]) == (None, 2.2)


def test_a_stop_loss_moved_away_or_removed_is_named() -> None:
    def flags(old: str, new: str | None) -> list[str]:
        moved = {"field": "sl", "from_value": old, "to_value": new}
        return describe(_row("5.00", exit_price="2605.00"), [moved])["flags"]

    assert flags("2595.00", "2590.00") == flags("2595.00", None) == ["SL_WIDENED"]
    assert flags("2595.00", "2600.00") == []


def test_a_quick_entry_after_a_loss_is_marked_for_manual_trades_only() -> None:
    trades = [
        describe(_row("-5.00", exit_price="2595.00")),
        describe(_row(position_id="2", opened_at="2026-01-05T07:35:00+00:00")),
        describe(_row(position_id="3", opened_at="2026-01-05T07:36:00+00:00", origin="PYTHON_BOT")),
        describe(_row(position_id="4", opened_at="2026-01-05T09:00:00+00:00")),
    ]
    mark_reentries(trades)
    assert [t["positionId"] for t in trades if "QUICK_REENTRY" in t["flags"]] == ["2"]


def test_figures_and_what_stands_out() -> None:
    hour = "2026-01-05T{:02d}:00:00+00:00"
    trades = [
        describe(_row(
            net, position_id=str(i), exit_price=leave, first_sl=None if i % 2 else "2595.00",
            opened_at=hour.format(1 if i < 6 else 14), closed_at=hour.format(2 if i < 6 else 18),
            watched_from=hour.format(1 if i < 6 else 14),
        ))
        for i, (net, leave) in enumerate([("10.00", "2610.00")] * 6 + [("-20.00", "2580.00")] * 6)
    ]  # fmt: skip
    s = summarize(trades)
    assert (s["trades"], s["wins"], s["net"], s["profitFactor"]) == (12, 6, "-60.00", 0.5)
    assert (s["maxDrawdown"], s["longestWins"], s["longestLosses"]) == ("120.00", 6, 6)
    assert (s["curve"][0], s["curve"][-1], s["averageWin"]) == (0.0, -60.0, "10.00")
    assert [g["key"] for g in s["groups"]["session"]] == ["asia", "ny"]
    # Per-group extended metrics, WIB heatmap, and MAE/MFE excursion
    bot_row = s["groups"]["bot"][0]
    assert (bot_row["winRate"], bot_row["profitFactor"], bot_row["maxDrawdown"]) == (
        0.5, 0.5, "120.00",
    )  # fmt: skip
    assert {(c["weekday"], c["hour"]): c["trades"] for c in s["heatmap"]} == {
        ("mon", "06"): 6,
        ("mon", "21"): 6,
    }
    ex = s["excursion"]
    assert (ex["count"], ex["countR"], ex["gaveBackCount"]) == (12, 6, 3)
    assert (ex["avgMaeWinR"], ex["avgMfeWinR"]) == (0.5, 2.2)
    assert ex["avgCapturePct"] == 90.9
    found = {(i["code"], i.get("by"), i["good"]): i for i in insights(trades, s)}
    assert found["PAYOFF", None, False]["needed"] == 0.6667
    assert ("HOLDS_LOSERS", None, False) in found and ("NO_STOP", None, False) in found
    assert found["GROUP", "session", False]["key"] == "ny"
    assert insights(trades[:3], summarize(trades[:3])) == []
    assert summarize([])["winRate"] is None


@pytest.mark.asyncio
async def test_a_trade_is_watched_booked_and_described(desk: Desk) -> None:  # noqa: F811
    j, http = desk.rt.journal, desk.http
    pid = await desk.open("buy", stopLoss="2640.00", takeProfit="2670.00")
    await desk.positions()
    assert j.watch() is False
    assert (await http.get("/v1/trading/journal")).json()["items"] == []
    await desk.quote("2665.00", "2665.20")
    j.watch()
    held = next(iter(desk.acc.orders))
    res = await http.patch(f"/v1/trading/orders/{held}", json={"stopLoss": "2650.20"})
    assert res.status_code == 202, res.text
    await desk.positions()
    j.watch()
    await desk.quote("2660.20", "2660.40")
    assert (await http.delete(f"/v1/trading/positions/{pid}")).status_code in (200, 202)
    await desk.positions()
    desk.rt.real._history_cache.clear()

    body = (await http.get("/v1/trading/journal")).json()
    [t] = body["items"]
    assert body["upToDate"] is True and body["currency"] == "USD"
    assert (t["positionId"], t["side"], t["botId"], t["origin"]) == (pid, "buy", "manual", "MANUAL")
    assert (t["net"], t["r"], t["best"]["price"]) == ("10.00", 0.98, "2665.00")
    assert (t["firstStopLoss"], t["lastStopLoss"], t["watched"]) == ("2640.00", "2650.20", True)
    assert (body["summary"]["trades"], body["days"][0]["net"]) == (1, "10.00")
    one = (await http.get(f"/v1/trading/journal/{pid}")).json()
    assert [(c["field"], c["from"], c["to"]) for c in one["changes"]] == [
        ("sl", "2640.00", "2650.20")
    ]
    assert await j.sync() == 0  # the same deals again change nothing


@pytest.mark.asyncio
async def test_an_unwatched_price_is_not_called_the_best(desk: Desk, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(desk.rt, "quote_for_instrument", lambda _s: None)
    pid = await desk.open("buy")
    await desk.positions()
    desk.rt.journal.watch()
    desk.rt.journal.watch()
    await desk.http.delete(f"/v1/trading/positions/{pid}")
    await desk.positions()
    desk.rt.real._history_cache.clear()
    [t] = (await desk.http.get("/v1/trading/journal")).json()["items"]
    assert (t["best"], t["worst"], t["flags"]) == (None, None, ["NO_STOP"])


@pytest.mark.asyncio
async def test_a_bot_trade_brings_its_reason_and_its_plan(desk: Desk) -> None:  # noqa: F811
    rt, key = desk.rt, desk.rt._origin_account_key()
    pid = await desk.open("buy")
    await desk.positions()
    with rt.store.transaction() as conn:
        conn.execute(
            "UPDATE position_origins SET origin = 'PYTHON_BOT' WHERE position_id = ?", (pid,)
        )
        conn.execute(
            "INSERT INTO python_bot_positions (id, bot_id, mode, account_key, position_id, "
            "instrument, side, volume, initial_volume, open_price, initial_sl, client_order_id, "
            "entry_reason, best_price, worst_price, opened_at) VALUES ('p1', 'mm_hunter', 'live', "
            "?, ?, 'XAUUSD', 'buy', 0.01, 0.01, 2650.2, 2640.0, 'c1', 'Sweep di low Asia', "
            "2656.0, 2649.0, '2026-01-05T07:00:00Z')",
            (key, pid),
        )
    await desk.http.delete(f"/v1/trading/positions/{pid}")
    await desk.positions()
    rt.real._history_cache.clear()
    [t] = (await desk.http.get("/v1/trading/journal")).json()["items"]
    assert (t["botId"], t["entryReason"]) == ("mm_hunter", "Sweep di low Asia")
    assert (float(t["firstStopLoss"]), float(t["best"]["price"])) == (2640.0, 2656.0)


@pytest.mark.asyncio
async def test_notes_stay_with_the_trade_and_the_account(desk: Desk) -> None:  # noqa: F811
    http, rt = desk.http, desk.rt
    pid = await desk.open("sell")
    await desk.positions()
    rt.journal.watch()
    assert (await http.put(f"/v1/trading/journal/{pid}", json={"note": "x"})).status_code == 404
    await http.delete(f"/v1/trading/positions/{pid}")
    await desk.positions()
    rt.real._history_cache.clear()
    day = (await http.get("/v1/trading/journal")).json()["days"][0]["day"]

    note = {"note": " Masuk terlalu cepat ", "rating": 2, "tags": ["FOMO", "FOMO", " "]}
    res = await http.put(f"/v1/trading/journal/{pid}", json=note)
    assert res.status_code == 200, res.text
    assert (res.json()["note"], res.json()["rating"], res.json()["tags"]) == (
        "Masuk terlalu cepat", 2, ["FOMO"],
    )  # fmt: skip
    res = await http.put(f"/v1/trading/journal/days/{day}", json={"note": "Hari tenang"})
    assert res.json() == {"day": day, "note": "Hari tenang"}
    for bad in ({"rating": 6}, {"tags": ["a" * 31]}, {"note": "a" * 2001}, {"lain": 1}):
        assert (await http.put(f"/v1/trading/journal/{pid}", json=bad)).status_code == 422

    async def read(query: str = "") -> dict[str, Any]:
        return (await http.get(f"/v1/trading/journal{query}")).json()

    body = await read(f"?from={day}&to={day}&tag=FOMO")
    assert [t["positionId"] for t in body["items"]] == [pid]
    assert (await read())["days"][0]["note"] == "Hari tenang"
    assert (await read("?tag=lain"))["items"] == []
    assert (await read("?to=2020-01-01"))["items"] == []
    assert (await read("?limit=1&offset=1"))["items"] == []

    # Another account has a journal of its own, and the first one is there again on return.
    first = rt.store.active_account_key
    rt.store.active_account_key = "akun-lain"
    assert rt.journal.read()["items"] == [] and rt.journal.read()["days"] == []
    with pytest.raises(KeyError):
        rt.journal.one(pid)
    rt.store.active_account_key = first
    assert rt.journal.read()["items"][0]["note"] == "Masuk terlalu cepat"


@pytest.mark.asyncio
async def test_a_restart_goes_on_with_what_was_seen(desk: Desk) -> None:  # noqa: F811
    from app.journal import Journal

    pid = await desk.open("buy", stopLoss="2640.00")
    await desk.positions()
    desk.rt.journal.watch()
    await desk.quote("2655.00", "2655.20")
    desk.rt.journal.watch()
    await desk.rt.journal.stop()
    again = Journal(desk.rt)
    await desk.quote("2652.00", "2652.20")
    again.watch()
    row = again._open[pid]
    assert (row["best_price"], row["first_sl"]) == ("2655.00", "2640.00")
