"""The shared getCandleHistory quota and the test on past candles that lives inside it."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from app.exness.errors import ExnessError, ExnessRateLimitError
from app.exness.rate_limit import ExnessRateLimiter, Priority, priority
from app.pybots import lab, replay
from tests.test_manual import Desk, desk  # noqa: F401 - the fixture

OP = "getCandleHistory"
BOTS = "/v1/trading/python-bots"


def _limiter(limit: int = 2, window: float = 0.2) -> ExnessRateLimiter:
    lim = ExnessRateLimiter()
    rule = {"api_operation_id": OP, "rate_limit": {"limit": limit, "window_seconds": window}}
    lim.configure_from_response({"limits": {"rest": {"methods": [rule]}}})
    return lim


async def test_the_chart_gets_the_next_slot_before_the_replay() -> None:
    lim, order = _limiter(), []
    await lim.acquire(OP)
    await lim.acquire(OP)  # the window is now full

    async def ask(level: Priority, name: str) -> None:
        with priority(level):
            await lim.acquire(OP)
        order.append(name)

    later = [asyncio.create_task(ask(Priority.REPLAY, f"uji{i}")) for i in range(2)]
    await asyncio.sleep(0.02)  # the replay is already queueing when the chart asks
    chart = asyncio.create_task(ask(Priority.CHART, "chart"))
    await asyncio.wait_for(asyncio.gather(chart, *later), 3)
    assert order[0] == "chart"


async def test_a_background_poll_never_waits_and_leaves_one_slot() -> None:
    lim = _limiter(window=5.0)
    with priority(Priority.BACKGROUND):
        await lim.acquire(OP)
        with pytest.raises(ExnessRateLimitError):
            await lim.acquire(OP)
    await asyncio.wait_for(lim.acquire(OP), 0.5)  # the slot it left is free at once


async def test_a_full_window_still_refuses_after_the_wait_limit() -> None:
    lim = _limiter(limit=1, window=30.0)
    await lim.acquire(OP)
    with pytest.raises(ExnessRateLimitError):
        await lim.acquire(OP)


async def _finished(desk: Desk) -> dict[str, Any]:  # noqa: F811
    for _ in range(400):
        view: dict[str, Any] = (await desk.http.get(f"{BOTS}/mm_hunter/replay")).json()
        if view["running"] is None:
            return view
        await asyncio.sleep(0.05)
    raise AssertionError("uji tidak selesai")


def _prepare(desk: Desk, monkeypatch: pytest.MonkeyPatch, candles: Any) -> None:  # noqa: F811
    monkeypatch.setattr(replay, "FETCH_PAUSE", 0.0)
    monkeypatch.setattr(replay, "RETRY_DELAYS", (0.01, 0.01, 0.01))
    monkeypatch.setattr(desk.rt, "_symbol_map", {"XAUUSD": "XAUUSDm"})
    monkeypatch.setattr(desk.rt.real.rest, "get_candles", candles)
    monkeypatch.setattr(lab, "_replay", lambda *_a, **_k: {"trades": 0, "sample": []})


def _row(kw: dict[str, Any]) -> list[dict[str, Any]]:
    flat = dict.fromkeys(("open", "high", "low", "close"), "2650")
    since = datetime.now(UTC) - timedelta(days=1)
    return [{"time": int(max(kw["from_ts"], since).timestamp()), **flat}]


async def test_a_short_outage_does_not_fail_the_test(  # noqa: F811
    desk: Desk,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    async def candles(_symbol: str, _tf: str, **kw: Any) -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        if calls == 3:
            raise ExnessError("SYSTEM_TEMPORARY_UNAVAILABLE", http_status=503, code=5000)
        if calls == 5:
            raise httpx.ReadTimeout("diam")
        return _row(kw)

    _prepare(desk, monkeypatch, candles)
    await desk.http.post(f"{BOTS}/mm_hunter/replay", json={"days": 30})
    view = await _finished(desk)
    assert view["error"] is None and view["result"]["days"] == 30


async def test_a_long_outage_is_reported(  # noqa: F811
    desk: Desk,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def candles(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        raise httpx.ConnectError("putus")

    _prepare(desk, monkeypatch, candles)
    await desk.http.post(f"{BOTS}/mm_hunter/replay", json={"days": 7})
    assert "tidak bisa dihubungi" in (await _finished(desk))["error"]


async def test_the_next_test_reuses_the_closed_candles(  # noqa: F811
    desk: Desk,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[str] = []

    async def candles(_symbol: str, tf: str, **kw: Any) -> list[dict[str, Any]]:
        asked.append(tf)
        return _row(kw)

    _prepare(desk, monkeypatch, candles)
    await desk.http.post(f"{BOTS}/mm_hunter/replay", json={"days": 14})
    await _finished(desk)
    first = len(asked)
    await desk.http.post(f"{BOTS}/mm_hunter/replay", json={"days": 14})
    assert (await _finished(desk))["error"] is None
    again = len(asked) - first
    # Only the chunk that is still open is asked for again, one per timeframe at most.
    assert again <= len(replay.WARM_UP) < first


async def test_a_slow_helper_does_not_hold_the_candles_back(  # noqa: F811
    desk: Desk,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = asyncio.Event()

    async def pivot() -> None:
        await release.wait()

    monkeypatch.setattr(desk.rt, "daily_pivot", pivot)
    url = "/v1/trading/candles?timeframe=M5&count=20"
    res = await asyncio.wait_for(desk.http.get(url), 3)
    assert res.status_code == 200 and res.json().get("dailyPivot") is None
    release.set()
