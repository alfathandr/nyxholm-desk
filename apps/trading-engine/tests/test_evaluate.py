"""What a test says about itself: costs, two periods, live trades, earlier tests, signal report."""

from __future__ import annotations

import asyncio
import math
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from app.pybots import evaluate, lab, replay, signals
from app.pybots.indicators import Bar
from app.pybots.strategies import EntrySignal
from tests.test_manual import Desk, desk  # noqa: F401 - the fixture

BOTS = "/v1/trading/python-bots"
REPORT = "/v1/trading/signal-report"
NOW = datetime(2026, 12, 21, 12, tzinfo=UTC)


def test_costs_come_off_the_trade_and_its_r() -> None:
    costs = evaluate.Costs(7.0, "live", 0.5, 9)
    trade = {
        "entry": 100.0, "stopLoss": 98.0, "volume": 0.1, "outcome": "sl", "pnlUsd": -20.0,
        "rMultiple": -1.0, "exitVolume": 0.05, "gap": 0.2,
    }  # fmt: skip
    lab._charge(trade, costs, 100.0)
    # 0.70 commission on 0.1 lot; half of the position left, 0.3 more than the gap already took.
    assert (trade["commissionUsd"], trade["slippageUsd"]) == (0.7, 1.5)
    assert (trade["grossPnlUsd"], trade["pnlUsd"]) == (-20.0, -22.2)
    assert trade["rMultiple"] == pytest.approx(-1.11)
    won = {**trade, "outcome": "tp", "pnlUsd": 40.0, "rMultiple": 2.0}
    lab._charge(won, costs, 100.0)
    assert (won["slippageUsd"], won["pnlUsd"]) == (0.0, 39.3)


def test_a_swap_is_only_possible_past_the_end_of_the_broker_day() -> None:
    def held(start: str, end: str) -> bool:
        return evaluate.crosses_rollover(f"2026-12-{start}:00+00:00", f"2026-12-{end}:00+00:00")

    assert not held("21T10:00", "21T20:59")
    assert held("21T20:59", "21T21:00")
    assert held("21T22:00", "22T21:30") and not held("21T22:00", "22T20:00")


def _trades(first: list[float], second: list[float]) -> list[dict[str, Any]]:
    return [
        {"openedAt": (NOW + timedelta(days=day, minutes=i)).isoformat(), "rMultiple": r}
        for day, rs in ((1, first), (8, second))
        for i, r in enumerate(rs)
    ]


@pytest.mark.parametrize(
    ("first", "second", "verdict"),
    [
        ([1, 1, -1] * 10, [1, 1, -1] * 10, "both_positive"),
        ([1, 1, -1] * 10, [1, -1, -1] * 10, "only_first"),
        ([1, -1, -1] * 10, [1, 1, -1] * 10, "only_second"),
        ([1, -1, -1] * 10, [1, -1, -1] * 10, "both_negative"),
        ([1, 1, -1] * 10, [1] * 5, "few_trades"),
    ],
)
def test_the_range_is_judged_in_two_parts(
    first: list[float], second: list[float], verdict: str
) -> None:
    out = evaluate.periods(_trades(first, second), NOW, NOW + timedelta(days=10))
    assert out["splitAt"] == (NOW + timedelta(days=7)).isoformat()
    assert (out["first"]["trades"], out["second"]["trades"]) == (len(first), len(second))
    assert out["verdict"] == verdict


def test_live_results_are_flagged_only_past_chance() -> None:
    good, bad = [1.0, 1.0, -1.0] * 20, [-1.0, -1.0, 1.0] * 20
    assert evaluate.compare_live(good, bad)["verdict"] == "below"
    assert evaluate.compare_live(bad, good)["verdict"] == "above"
    assert evaluate.compare_live(good, good[:24])["verdict"] == "in_line"
    assert evaluate.compare_live(good, bad[:19])["verdict"] == "few_trades"
    assert evaluate.compare_live([], [])["live"]["expectancyR"] is None


def _closed(desk: Desk, n: int, **more: Any) -> None:  # noqa: F811
    """Closed trades of MM Hunter in the database, as the bot books them."""
    row = {
        "account_key": desk.rt.pybots.bridge.account_key("live"), "bot_id": "mm_hunter",
        "instrument": "XAUUSD", "mode": "live", "side": "buy", "status": "closed",
        "open_price": 100.0, "initial_sl": 98.0, "stop_loss": 98.0, "initial_volume": 0.1,
        "volume": 0.0, "contract_size": 100.0, "net_pnl_usd": -20.0, "config_revision": 1,
        "exit_planned_kind": "sl", "exit_slippage_price": 0.3,
        "opened_at": datetime.now(UTC).isoformat(), "closed_at": datetime.now(UTC).isoformat(),
    } | more  # fmt: skip
    for i in range(n):
        desk.rt.pybots.store.insert_position(
            {"position_id": f"t{i}", "client_order_id": f"c{i}", **row}
        )


@pytest.mark.asyncio
async def test_costs_are_measured_on_this_account_or_said_to_be_missing(
    desk: Desk,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    eng = desk.rt.pybots
    spec = SimpleNamespace(commission_roundtrip=Decimal("700"), instrument="XAUUSDc")
    monkeypatch.setattr(desk.rt, "broker_spec", lambda _i: spec)
    monkeypatch.setattr(desk.rt, "account_rate", lambda: Decimal(100))  # a cent account
    _closed(desk, 4)
    few = evaluate.measure_costs(eng, "XAUUSD")
    assert (few.commission_per_lot, few.stop_slippage, few.slippage_sample) == (7.0, 0.0, 4)
    assert few.view()["stopSlippage"] is None and few.view()["commissionSource"] == "live"
    _closed(desk, 3, exit_slippage_price=0.5)
    _closed(desk, 9, exit_planned_kind="tp", exit_slippage_price=9.0)
    _closed(desk, 9, account_key="lain", exit_slippage_price=9.0)
    assert evaluate.measure_costs(eng, "XAUUSD").view()["stopSlippage"] == 0.3
    spec.commission_roundtrip = None
    assert evaluate.measure_costs(eng, "XAUUSD").commission_source == "fallback"


def _candles(hours: int) -> Any:
    """A wave with noise. Same numbers for every timeframe, so the candles fit each other."""

    def price(t: int) -> float:
        x = t / 60
        return 2650 + 12 * math.sin(x / 190) + 4 * math.sin(x / 23) + 1.5 * math.sin(x * 1.7)

    now = int(datetime.now(UTC).timestamp()) // 60 * 60

    async def candles(_symbol: str, tf: str, **kw: Any) -> list[dict[str, Any]]:
        sec = lab.TF_SECONDS[tf]
        lo = int(kw["from_ts"].timestamp())
        if tf == "M1":
            lo = max(lo, now - hours * 3600)
        out = []
        for t in range(-(-lo // sec) * sec, min(int(kw["to_ts"].timestamp()), now), sec):
            seen = [price(t + k * max(60, sec // 12)) for k in range(13)]
            row = {"open": seen[0], "high": max(seen), "low": min(seen), "close": seen[-1]}
            out.append({"time": t, "volume": 50 + t // sec % 90, **row})
        return out

    return candles


async def _wait(desk: Desk, path: str) -> dict[str, Any]:  # noqa: F811
    for _ in range(1200):
        view: dict[str, Any] = (await desk.http.get(path)).json()
        if view["running"] is None:
            return view
        await asyncio.sleep(0.05)
    raise AssertionError("tidak selesai")


@pytest.mark.asyncio
async def test_tests_are_kept_and_compared_with_the_bots_live_trades(
    desk: Desk,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(replay, "FETCH_PAUSE", 0.0)
    monkeypatch.setattr(desk.rt, "_symbol_map", {"XAUUSD": "XAUUSDm"})
    monkeypatch.setattr(desk.rt.real.rest, "get_candles", _candles(6))

    def entry(ctx: Any) -> EntrySignal:
        px = ctx.regime.quote.ask
        return EntrySignal("buy", px, px - 3, px + 3, "uji", int(ctx.now_ts // 60))

    monkeypatch.setitem(lab.ENTRY, "mm_hunter", entry)
    body = {
        "filters": {"activeHoursWib": ["00:00-23:59"]},
        "risk": {"fixedLot": 0.01, "riskPerTradeUsd": 10},
    }
    res = await desk.http.put(
        f"{BOTS}/mm_hunter/config", json={"config": body, "updatedBy": "user", "reason": "uji"}
    )
    assert res.status_code == 200, res.text
    path = f"{BOTS}/mm_hunter/replay"
    await desk.http.post(path, json={"days": 7})
    view = await _wait(desk, path)
    result = view["result"]
    assert "rs" not in result and result["trades"] > 5
    costs, periods = result["costs"], result["periods"]
    paid = costs["commissionUsd"] + costs["slippageUsd"]
    assert costs["grossPnlUsd"] - paid == pytest.approx(result["summary"]["netPnlUsd"], abs=0.03)
    assert periods["first"]["trades"] + periods["second"]["trades"] == result["trades"]
    assert result["live"]["verdict"] == "few_trades"

    _closed(desk, 25, opened_at=datetime.now(UTC).isoformat(), net_pnl_usd=-60.0)
    _closed(desk, 25, opened_at="2020-01-01T00:00:00+00:00")  # before the tested range
    live = (await desk.http.get(path)).json()["result"]["live"]
    assert (live["results"]["trades"], live["results"]["expectancyR"]) == (25, -3.0)
    assert live["otherSettings"] == 25
    if result["trades"] >= 20:
        assert live["verdict"] == "below"

    # A new engine still knows them, another account does not, and only the newest stay.
    eng = desk.rt.pybots
    account = eng.bridge.account_key("live")
    (kept,) = replay.ReplayDesk(eng).view("mm_hunter")["history"]
    assert kept.items() <= view["history"][0].items() and eng.store.tests("lain", "mm_hunter") == []
    for _ in range(25):
        eng.store.add_test(account, {**result, "botId": "mm_hunter"})
    assert len(eng.store.tests(account, "mm_hunter")) == 20
    eng.replay.forget("mm_hunter")
    assert (await desk.http.get(path)).json()["history"] == []


@pytest.mark.asyncio
async def test_the_signal_report_grades_past_signals_and_sends_nothing(
    desk: Desk,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(replay, "FETCH_PAUSE", 0.0)
    monkeypatch.setattr(desk.rt, "_symbol_map", {"XAUUSD": "XAUUSDm"})
    monkeypatch.setattr(desk.rt.real.rest, "get_candles", _candles(6))
    monkeypatch.setattr(signals, "TIMEFRAMES", ("M15", "H1"))
    assert (await desk.http.get(REPORT)).json()["reports"] == []
    res = await desk.http.post(REPORT, json={"instrument": "XAUUSD", "days": 7})
    assert res.status_code == 200, res.text
    assert res.json()["running"]["botId"] == signals.OWNER
    busy = await desk.http.post(f"{BOTS}/mm_hunter/replay", json={"days": 7})
    assert (busy.status_code, busy.json()["code"]) == (409, "replay_running")
    assert (await desk.http.post(REPORT, json={"days": 7})).status_code == 409
    view = await _wait(desk, REPORT)
    assert view["error"] is None and view["limitations"]
    (report,) = view["reports"]
    assert (report["instrument"], report["days"]) == ("XAUUSD", 7)
    patterns = report["patterns"]
    total, groups = patterns["total"], patterns["groups"]
    assert total["trades"] > 0
    assert total["sufficientSample"] == (total["trades"] >= 20)
    shown = [g for g in groups["grade"] if g["key"] in ("A", "A+")]
    for rows in (shown, groups["timeframe"], groups["session"], groups["kind"]):
        assert sum(g["trades"] for g in rows) == total["trades"]
    assert {g["key"] for g in groups["timeframe"]} <= {"M15", "H1"}
    assert report["entry"]["total"]["trades"] >= 0
    assert (await desk.http.post(REPORT, json={"instrument": "DOGE"})).status_code == 422
    assert (await desk.http.post(REPORT, json={"days": 90})).status_code == 422
    assert desk.acc.positions == {}


def test_a_pattern_is_graded_without_the_candles_after_it() -> None:
    """Cutting the history right after a confirmation must not change what was found before."""

    def price(t: int) -> float:
        x = t / 60
        return 2650 + 12 * math.sin(x / 190) + 4 * math.sin(x / 23) + 1.5 * math.sin(x * 1.7)

    def series(sec: int, until: int) -> list[Bar]:
        out = []
        for t in range(until - 500 * sec, until, sec):
            seen = [price(t + k * sec // 12) for k in range(13)]
            out.append(Bar(t, seen[0], max(seen), min(seen), seen[-1], 50.0 + t // sec % 90))
        return out

    until = int(NOW.timestamp())
    full = {tf: series(lab.TF_SECONDS[tf], until) for tf in signals.TIMEFRAMES}
    since = until - 20 * 3600.0
    every = list(signals.pattern_trades("XAUUSD", full, since, 0.2, lambda _s: 0.0, []))
    assert every
    cut = until - 8 * 3600
    short = {tf: [b for b in rows if b.t + lab.TF_SECONDS[tf] <= cut] for tf, rows in full.items()}
    early = list(signals.pattern_trades("XAUUSD", short, since, 0.2, lambda _s: 0.0, []))
    ended = [
        t for t in every if datetime.fromisoformat(t["closedAt"]).timestamp() <= cut
    ]  # fmt: skip
    assert early == ended
