"""The bot test on past candles: its own exit rules, the background job, the news pause."""

from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.exness.errors import ExnessError
from app.pybots import lab, replay
from app.pybots.indicators import Bar
from app.pybots.strategies import EntrySignal, ManageAction
from tests.test_manual import Desk, desk  # noqa: F401 - the fixture

BOTS = "/v1/trading/python-bots"


def _bars(*ohlc: tuple[float, float, float, float]) -> list[Bar]:
    return [Bar(60 * i, *row, 1.0) for i, row in enumerate(ohlc)]


def _follow(
    monkeypatch: pytest.MonkeyPatch, side: str, bars: list[Bar], rules: Any = lambda _c, _p: []
) -> dict[str, Any]:
    monkeypatch.setattr(lab, "manage_actions", lambda _bot, ctx, pos: rules(ctx, pos))
    d = 1 if side == "buy" else -1
    sig = EntrySignal(side, 100.0, 100.0 - 2 * d, 100.0 + 4 * d, "uji", 0)
    eff = SimpleNamespace(instrument="XAUUSD")
    return lab._follow("mm_hunter", eff, sig, bars, 0, 0.5, 0.02, 100.0, lambda _b: None)[0]  # type: ignore[arg-type,return-value]


def test_a_trade_is_followed_bar_by_bar(monkeypatch: pytest.MonkeyPatch) -> None:
    both = _follow(monkeypatch, "buy", _bars((100, 105, 97, 101)))
    assert (both["outcome"], both["pnlUsd"]) == ("sl", -4.0)  # the worse one of the two
    gap = _follow(monkeypatch, "buy", _bars((100, 101, 99, 100), (95, 96, 94, 95)))
    assert (gap["exitPrice"], gap["rMultiple"]) == (95, -2.5)  # past the stop, not at it
    sell = _follow(monkeypatch, "sell", _bars((100, 101.4, 97, 98), (98, 98, 95.4, 96)))
    assert (sell["outcome"], sell["pnlUsd"]) == ("tp", 8.0)  # bought back at the ask
    stop = _follow(monkeypatch, "sell", _bars((100, 101.6, 97, 98)))
    assert stop["outcome"] == "sl"
    left = _follow(monkeypatch, "buy", _bars((100, 101, 99, 101)))
    assert (left["outcome"], left["pnlUsd"]) == ("open", 2.0)


def test_the_bots_own_rules_move_the_stop_and_split_the_trade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def rules(ctx: Any, pos: dict[str, Any]) -> list[ManageAction]:
        assert ctx.bid <= pos["best_price"]
        if not pos["partial_done"]:
            return [
                ManageAction("partial_close", "p", "PARTIAL_CLOSE", close_fraction=0.5,
                             mark_partial=True),
                ManageAction("modify_sl", "be", "SLTP_MODIFIED", new_sl=101.0, sl_state="be_plus"),
            ]  # fmt: skip
        assert pos["sl_state"] == "be_plus" and pos["volume"] == 0.01
        return []

    t = _follow(monkeypatch, "buy", _bars((100, 102, 99, 102), (102, 102, 100, 100)), rules)
    assert (t["outcome"], t["pnlUsd"], t["volume"]) == ("sl", 3.0, 0.02)  # 2 + 1

    leave = _follow(
        monkeypatch, "buy", _bars((100, 102, 99, 101)),
        lambda _c, _p: [ManageAction("close", "waktu habis", "TIME_STOP_EXIT")],
    )  # fmt: skip
    assert (leave["outcome"], leave["exitReason"], leave["pnlUsd"]) == ("bot", "waktu habis", 2.0)


async def _done(desk: Desk) -> dict[str, Any]:  # noqa: F811
    for _ in range(400):
        view: dict[str, Any] = (await desk.http.get(f"{BOTS}/mm_hunter/replay")).json()
        if view["running"] is None:
            return view
        await asyncio.sleep(0.05)
    raise AssertionError("uji tidak selesai")


@pytest.mark.asyncio
async def test_the_job_fetches_long_candles_and_reports(  # noqa: F811
    desk: Desk,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(replay, "FETCH_PAUSE", 0.0)
    monkeypatch.setattr(desk.rt, "_symbol_map", {"XAUUSD": "XAUUSDm"})
    rest, asked, seen = desk.rt.real.rest, [], {}
    now = datetime.now(UTC)

    async def candles(symbol: str, tf: str, **kw: Any) -> list[dict[str, Any]]:
        asked.append((symbol, tf, kw["from_ts"], kw["to_ts"]))
        if len(asked) == 1:
            raise ExnessError("tutup", code=replay.NO_QUOTES)
        flat = dict.fromkeys(("open", "high", "low", "close"), "2650")
        return [{"time": int(kw["from_ts"].timestamp()), **flat}, {"time": "rusak"}]

    def run(bot: str, inst: str, _eff: Any, bars: Any, lo: float, hi: float, *a: Any, **kw: Any):  # type: ignore[no-untyped-def]
        seen.update(bot=bot, inst=inst, bars=bars, lo=lo, hi=hi, spread=a[0])
        kw["step"]((lo + hi) / 2)
        return {"trades": 0, "sample": []}

    monkeypatch.setattr(rest, "get_candles", candles)
    monkeypatch.setattr(lab, "_replay", run)
    res = await desk.http.post(f"{BOTS}/mm_hunter/replay", json={"days": 7})
    assert res.status_code == 200, res.text
    assert res.json()["running"]["botId"] == "mm_hunter"
    second = await desk.http.post(f"{BOTS}/trend_runner/replay", json={"days": 7})
    assert (second.status_code, second.json()["code"]) == (409, "replay_running")
    view = await _done(desk)
    result = view["result"]
    assert (result["days"], result["instrument"], result["trades"]) == (7, "XAUUSD", 0)
    assert seen["spread"] == pytest.approx(0.2) and view["limitations"]

    for tf, warm in replay.WARM_UP.items():
        parts = [(f, t) for _s, x, f, t in asked if x == tf]
        assert parts[0][0] <= now - timedelta(days=6.9 + warm)
        assert all(a[1] == b[0] for a, b in zip(parts, parts[1:], strict=False))
        assert all((t - f).total_seconds() <= 1000 * lab.TF_SECONDS[tf] for f, t in parts)
        assert [b.t for b in seen["bars"][tf]] == sorted({b.t for b in seen["bars"][tf]})
    assert seen["lo"] >= (now - timedelta(days=7)).timestamp() - 60
    assert (await desk.http.get(f"{BOTS}/trend_runner/replay")).json()["result"] is None


@pytest.mark.asyncio
async def test_the_job_can_be_stopped_and_says_when_it_fails(  # noqa: F811
    desk: Desk,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(replay, "FETCH_PAUSE", 0.0)
    monkeypatch.setattr(desk.rt, "_symbol_map", {"XAUUSD": "XAUUSDm"})
    begun = threading.Event()

    async def candles(_symbol: str, _tf: str, **kw: Any) -> list[dict[str, Any]]:
        flat = dict.fromkeys(("open", "high", "low", "close"), "2650")
        return [{"time": int(kw["from_ts"].timestamp()), **flat}]

    def forever(*_a: Any, **kw: Any) -> None:
        begun.set()
        while True:
            kw["step"](0.0)

    monkeypatch.setattr(desk.rt.real.rest, "get_candles", candles)
    monkeypatch.setattr(lab, "_replay", forever)
    await desk.http.post(f"{BOTS}/mm_hunter/replay", json={"days": 7})
    for _ in range(500):
        if begun.is_set():
            break
        await asyncio.sleep(0.01)
    assert begun.is_set()
    view = (await desk.http.delete(f"{BOTS}/mm_hunter/replay")).json()
    assert (view["running"], view["result"], view["error"]) == (None, None, None)

    async def refused(*_a: Any, **_k: Any) -> None:
        raise ExnessError("kunci dicabut", code=1000)

    monkeypatch.setattr(desk.rt.real.rest, "get_candles", refused)
    await desk.http.post(f"{BOTS}/mm_hunter/replay", json={"days": 14})
    assert "kunci dicabut" in (await _done(desk))["error"]
    assert (await desk.http.post(f"{BOTS}/mm_hunter/replay", json={"days": 90})).status_code == 422
    assert (await desk.http.get(f"{BOTS}/ghost/replay")).status_code == 404


@pytest.mark.asyncio
async def test_a_real_run_over_the_stand_ins_candles(  # noqa: F811
    desk: Desk,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(replay, "FETCH_PAUSE", 0.0)
    monkeypatch.setattr(desk.rt, "_symbol_map", {"XAUUSD": "XAUUSDm"})
    now = int(datetime.now(UTC).timestamp()) // 60 * 60

    async def candles(_symbol: str, tf: str, **kw: Any) -> list[dict[str, Any]]:
        sec = lab.TF_SECONDS[tf]
        lo = max(int(kw["from_ts"].timestamp()), now - (400 * 60 if tf == "M1" else 330 * sec))
        first = -(-lo // sec) * sec
        out = []
        for t in range(first, min(int(kw["to_ts"].timestamp()), now), sec):
            o, c = 2650 + (t // sec) % 7, 2650 + (t // sec + 1) % 7
            row = {"open": o, "high": max(o, c) + 1, "low": min(o, c) - 1, "close": c}
            out.append({"time": t, "volume": 5, **row})
        return out

    monkeypatch.setattr(desk.rt.real.rest, "get_candles", candles)

    def entry(ctx: Any) -> EntrySignal:
        px = ctx.regime.quote.ask
        return EntrySignal("buy", px, px - 3, px + 3, "uji", int(ctx.now_ts // 60))

    monkeypatch.setitem(lab.ENTRY, "mm_hunter", entry)
    off = {
        "filters": {"activeHoursWib": ["00:00-23:59"]},
        "risk": {"fixedLot": 0.01, "riskPerTradeUsd": 10},
    }
    res = await desk.http.put(
        f"{BOTS}/mm_hunter/config", json={"config": off, "updatedBy": "user", "reason": "uji"}
    )
    assert res.status_code == 200, res.text
    await desk.http.post(f"{BOTS}/mm_hunter/replay", json={"days": 7})
    result = (await _done(desk))["result"]
    assert result["trades"] > 5 and sum(result["outcomes"].values()) == result["trades"]
    assert sum(d["trades"] for d in result["daily"]) == result["trades"]
    assert sum(d["pnlUsd"] for d in result["daily"]) == pytest.approx(
        result["summary"]["netPnlUsd"], abs=0.02
    )
    analytics = result["analytics"]
    assert analytics is not None
    assert sum(b["trades"] for b in analytics["byMarketCondition"]) == result["trades"]
    assert sum(b["trades"] for b in analytics["byVolatility"]) == result["trades"]
    assert sum(b["trades"] for b in analytics["bySession"]) == result["trades"]
    assert sum(b["trades"] for b in analytics["byDayOfWeek"]) == result["trades"]
    assert sum(b["trades"] for b in analytics["byHourWib"]) == result["trades"]
    assert sum(b["trades"] for b in analytics["bySide"]) == result["trades"]
    assert sum(b["trades"] for b in analytics["byOutcome"]) == result["trades"]
    assert analytics["holding"]["avgMinutes"] >= 0
    assert analytics["highlights"]["bestMarketCondition"] is not None
    assert analytics["highlights"]["bestSession"] is not None
    assert analytics["highlights"]["bestDayOfWeek"] is not None
    assert len(analytics["highlights"]["notes"]) >= 1
    assert desk.acc.positions == {}  # nothing reached the broker


@pytest.mark.asyncio
async def test_the_news_pause_follows_the_bots_settings(  # noqa: F811
    desk: Desk,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    eng, asked = desk.rt.pybots, []

    async def blackout(_now: datetime, before: timedelta, after: timedelta) -> Any:
        asked.append((before, after))
        return SimpleNamespace(name="CPI")

    monkeypatch.setattr(desk.rt.economic_calendar, "active_blackout", blackout)

    async def reason(**filters: Any) -> str | None:
        always = {"activeHoursWib": ["00:00-23:59"]}
        body = {"config": {"filters": always | filters}, "reason": "uji"}
        res = await desk.http.put(f"{BOTS}/mm_hunter/config", json=body)
        assert res.status_code == 200, res.text
        out = await eng.run_once("mm_hunter", "XAUUSD")
        return out["results"][0]["skipReason"]  # type: ignore[no-any-return]

    assert await reason(newsMinutesBefore=30, newsMinutesAfter=45) == "BLOCKED_NEWS"
    assert asked == [(timedelta(minutes=30), timedelta(minutes=45))]
    assert await reason(pauseOnNews=False) != "BLOCKED_NEWS"
    assert len(asked) == 1
