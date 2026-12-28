"""Multi-instrument quote feed: WebSocket ticks win, REST is a fast fallback, health is honest.

Covers the ``BTCUSD`` / ``ETHUSD`` / ``EURUSD`` feeds that stayed on ``exness_rest`` and went
stale while ``streamConnected`` read true.
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app import runtime as runtime_mod
from app.domain import TickSnapshot
from app.exness.client import ExnessWsClient
from app.pybots import insights
from tests.test_pybots import _rt
from tests.test_pybots_f import FakeBroker, _adapter, _FakeWs


def _tick(
    inst: str, source: str, *, age_s: float = 0.0, bid: str = "100.00", ask: str = "100.10"
) -> TickSnapshot:
    at = datetime.now(UTC) - timedelta(seconds=age_s)
    return TickSnapshot(
        instrument=inst,
        bid=Decimal(bid),
        ask=Decimal(ask),
        point_digits=2,
        source_timestamp=at,
        observed_at=at,
        source=source,  # type: ignore[arg-type]
    )


# -- WebSocket client ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_live_extra_ticks_are_timed_by_arrival_not_a_skewed_server_clock() -> None:
    """Only the first tick after subscribing can be an old snapshot. Later ticks carry a
    timestamp 20 s behind our clock (offset), yet they are live and must not read stale."""
    _, rest = _adapter(FakeBroker())
    extra: list[TickSnapshot] = []

    async def on_tick(_t: TickSnapshot) -> None:
        return None

    async def on_extra(t: TickSnapshot) -> None:
        extra.append(t)

    skewed = (datetime.now(UTC) - timedelta(seconds=20)).isoformat()
    frames = [
        {"instrument": "ETHUSDm", "bid": 3000.0, "ask": 3000.5, "timestamp": skewed},
        {"instrument": "ETHUSDm", "bid": 3001.0, "ask": 3001.5, "timestamp": skewed},
        {"instrument": "ETHUSDm", "bid": 3002.0, "ask": 3002.5, "timestamp": skewed},
    ]
    client = ExnessWsClient(rest_client=rest, on_tick=on_tick)
    client._ws_connect = lambda _u, **_k: _FakeWs(client, frames)  # noqa: SLF001
    client.on_extra_tick = on_extra
    client.digits_provider = lambda sym: 2 if sym == "ETHUSDm" else None
    await client.set_extra_symbols(["ETHUSDm"])
    try:
        await client._run_ticks_loop("XAUUSDm")  # noqa: SLF001
    finally:
        await rest.aclose()
    assert len(extra) == 3
    assert extra[0].age_ms() >= 19_000  # possible snapshot: keeps its own age
    assert all(t.age_ms() < 2_000 for t in extra[1:])
    assert client.extra_tick_age_ms("ethusdm") is not None
    assert client.extra_tick_age_ms("BTCUSDm") is None


# -- per-instrument book ordering ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_ws_tick_replaces_a_slightly_later_rest_quote(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    rest_q = _tick("BTCUSD", "exness_rest")
    await rt.ingest_instrument_quote(rest_q)
    ws_q = _tick("BTCUSD", "exness_ws", age_s=1.0, bid="101.00", ask="101.10")
    await rt.ingest_instrument_quote(ws_q, streamed=True)
    assert rt.quote_for_instrument("BTCUSD").source == "exness_ws"
    # an old snapshot tick never regresses a fresh REST quote
    rt._instrument_quotes["BTCUSD"] = _tick("BTCUSD", "exness_rest")  # noqa: SLF001
    await rt.ingest_instrument_quote(_tick("BTCUSD", "exness_ws", age_s=30.0), streamed=True)
    assert rt.quote_for_instrument("BTCUSD").source == "exness_rest"
    # REST never overwrites a newer WebSocket quote
    rt._instrument_quotes["BTCUSD"] = _tick("BTCUSD", "exness_ws")  # noqa: SLF001
    await rt.ingest_instrument_quote(_tick("BTCUSD", "exness_rest", age_s=1.0))
    assert rt.quote_for_instrument("BTCUSD").source == "exness_ws"


# -- REST fallback ------------------------------------------------------------------------------


def _live_rt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, polls: list[str]) -> Any:
    rt = _rt(tmp_path)

    async def get_candles(symbol: str, tf: str, **kw: Any) -> list[dict[str, Any]]:
        polls.append(symbol)
        assert kw["price_type"] == "both"  # one request, not two
        bid, ask = {"close": "3000.00"}, {"close": "3000.50"}
        return [{"time": int(time.time()) // 60 * 60, "bid": bid, "ask": ask}]

    rt.real = SimpleNamespace(rest=SimpleNamespace(get_candles=get_candles))
    rt._symbol_map = {"XAUUSD": "XAUUSDm", "ETHUSD": "ETHUSDm"}  # noqa: SLF001
    monkeypatch.setattr(runtime_mod, "INSTRUMENT_QUOTE_POLL_SECONDS", 0.0)
    return rt


def _fake_ws(*, connected: bool = True, subscribed: bool = True, tick_age_ms: Any = None) -> Any:
    state = {"age": tick_age_ms}
    ws = SimpleNamespace(
        extra_streamed=lambda _s: connected and subscribed,
        ticks_connected=connected,
        extra_tick_age_ms=lambda _s: state["age"],
    )
    ws.state = state
    return ws


@pytest.mark.asyncio
async def test_streaming_ws_symbol_keeps_its_quote_and_rest_stays_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BTC ticks every ~2 s: between ticks REST used to take the book over (quoteSource
    flipped to exness_rest). While the connection is up and the symbol streams, the last WS
    price holds (Exness pushes only changes) and is kept current."""
    polls: list[str] = []
    rt = _live_rt(tmp_path, monkeypatch, polls)
    rt.ws_client = _fake_ws(tick_age_ms=2_050)
    rt._instrument_quotes["ETHUSD"] = _tick("ETHUSD", "exness_ws", age_s=2.05)  # noqa: SLF001
    q = await rt.refresh_instrument_quote("ETHUSD")
    assert polls == []
    assert q is not None and q.source == "exness_ws" and q.age_ms() < 500
    assert rt.instrument_stream_live("ETHUSD") and rt.instrument_ws_subscribed("ETHUSD")


@pytest.mark.asyncio
async def test_reconnect_blip_falls_back_to_rest_but_stays_streaming_within_grace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    polls: list[str] = []
    rt = _live_rt(tmp_path, monkeypatch, polls)
    ws = _fake_ws(connected=False, tick_age_ms=4_000)  # reconnecting: subscription set empty
    rt.ws_client = ws
    rt._instrument_quotes["ETHUSD"] = _tick("ETHUSD", "exness_ws", age_s=4.0)  # noqa: SLF001
    q = await rt.refresh_instrument_quote("ETHUSD")
    assert polls and q is not None and q.source == "exness_rest" and q.age_ms() < 2_000
    assert rt.instrument_stream_live("ETHUSD")  # last tick 4 s ago: still within grace
    assert rt.instrument_ws_subscribed("ETHUSD")
    ws.state["age"] = 20_000
    assert not rt.instrument_stream_live("ETHUSD")


@pytest.mark.asyncio
async def test_symbol_the_gateway_never_ticked_falls_back_to_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    polls: list[str] = []
    rt = _live_rt(tmp_path, monkeypatch, polls)
    rt.ws_client = _fake_ws(tick_age_ms=None)  # subscribed, but no tick ever
    rt._instrument_quotes["ETHUSD"] = _tick("ETHUSD", "exness_ws", age_s=4.0)  # noqa: SLF001
    q = await rt.refresh_instrument_quote("ETHUSD")
    assert polls and q is not None and q.source == "exness_rest"
    assert not rt.instrument_stream_live("ETHUSD")


@pytest.mark.asyncio
async def test_no_live_stream_only_after_the_grace_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = _live_rt(tmp_path, monkeypatch, [])
    monkeypatch.setattr(rt, "broker_spec", lambda _c: object())
    rt.ws_client = _fake_ws(connected=False, subscribed=False, tick_age_ms=None)
    rt._instrument_quotes.pop("ETHUSD", None)  # noqa: SLF001
    assert rt.live_cross_problem("ETHUSD") is None  # blip: stays executable
    rt._no_stream_since["ETHUSD"] -= runtime_mod.WS_STREAM_GRACE_SECONDS + 1  # noqa: SLF001
    assert rt.live_cross_problem("ETHUSD") == "NO_LIVE_STREAM:ETHUSD"
    rt.ws_client.state["age"] = 300
    assert rt.live_cross_problem("ETHUSD") is None  # ticks are back
    assert "ETHUSD" not in rt._no_stream_since  # noqa: SLF001


@pytest.mark.asyncio
async def test_closed_market_is_polled_rarely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    polls: list[str] = []
    rt = _live_rt(tmp_path, monkeypatch, polls)
    rt.ws_client = None
    closed = SimpleNamespace(is_open=False)
    monkeypatch.setattr(runtime_mod, "evaluate_market_hours", lambda _s: closed)
    monkeypatch.setattr(runtime_mod, "INSTRUMENT_QUOTE_CLOSED_POLL_SECONDS", 3600.0)
    await rt.refresh_instrument_quote("ETHUSD")
    first = len(polls)
    await rt.refresh_instrument_quote("ETHUSD")
    assert first > 0 and len(polls) == first


@pytest.mark.asyncio
async def test_quote_loop_keeps_non_active_instruments_fresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    polls: list[str] = []
    rt = _live_rt(tmp_path, monkeypatch, polls)
    rt.ws_client = None
    monkeypatch.setattr(runtime_mod, "INSTRUMENT_QUOTE_LOOP_SECONDS", 0.01)
    rt._ensure_instrument_quote_loop()  # noqa: SLF001
    try:
        for _ in range(100):
            if rt.quote_for_instrument("ETHUSD") is not None:
                break
            await asyncio.sleep(0.02)
    finally:
        task = rt._instrument_quote_task  # noqa: SLF001
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert rt.quote_for_instrument("ETHUSD").source == "exness_rest"
    assert set(polls) == {"ETHUSDm"}  # the active XAUUSD is left to its WebSocket


# -- health honesty -----------------------------------------------------------------------------


def _eth_row(rt: Any) -> dict[str, Any]:
    rows = {r["instrument"]: r for r in insights._instrument_feeds(rt.pybots)}  # noqa: SLF001
    return rows["ETHUSD"]


@pytest.mark.asyncio
async def test_health_stream_connected_means_ticks_not_just_subscription(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = _live_rt(tmp_path, monkeypatch, [])
    monkeypatch.setattr(rt, "broker_spec", lambda _c: object())
    ws = _fake_ws(tick_age_ms=None)
    rt.ws_client = ws
    monkeypatch.setattr(
        insights, "evaluate_market_hours",
        lambda _s: SimpleNamespace(is_open=True, status="open"),
    )
    rt._instrument_quotes["ETHUSD"] = _tick("ETHUSD", "exness_rest")  # noqa: SLF001
    row = _eth_row(rt)
    assert row["wsSubscribed"] is True
    assert row["streamConnected"] is False  # subscribed, but no tick ever arrived
    assert row["quoteSource"] == "exness_rest"

    ws.state["age"] = 700
    rt._instrument_quotes["ETHUSD"] = _tick("ETHUSD", "exness_ws")  # noqa: SLF001
    row = _eth_row(rt)
    assert row["streamConnected"] is True and row["status"] == "ok"
    assert row["quoteSource"] == "exness_ws" and row["lastWsTickAgeMs"] == 700

    # reconnect blip: the subscription set is empty, yet the symbol still counts as streaming
    rt.ws_client = _fake_ws(connected=False, subscribed=False, tick_age_ms=3_000)
    row = _eth_row(rt)
    assert row["wsSubscribed"] is True and row["streamConnected"] is True
    assert row["liveExecutable"] is True


@pytest.mark.asyncio
async def test_health_marks_closed_market_instead_of_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = _live_rt(tmp_path, monkeypatch, [])
    rt.ws_client = None
    monkeypatch.setattr(
        insights, "evaluate_market_hours",
        lambda _s: SimpleNamespace(is_open=False, status="closed_weekend"),
    )
    rt._instrument_quotes["ETHUSD"] = _tick("ETHUSD", "exness_rest", age_s=600)  # noqa: SLF001
    row = _eth_row(rt)
    assert row["status"] == "market_closed"
    assert row["marketOpen"] is False and row["marketStatus"] == "closed_weekend"


@pytest.mark.asyncio
async def test_health_feeds_survive_a_live_active_quote_and_a_broken_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: the active instrument's hub Quote has no ``source``; health used to 500."""
    rt = _live_rt(tmp_path, monkeypatch, [])
    rt.ws_client = SimpleNamespace(  # type: ignore[assignment]
        extra_streamed=lambda _s: True, ticks_connected=True
    )
    await rt.market_data.publish_tick(_tick("XAUUSDm", "exness_ws"))
    await rt.pybots.hub.quote(rt.market_data.instrument)  # records the hub Quote (no .source)
    rows = {r["instrument"]: r for r in insights._instrument_feeds(rt.pybots)}  # noqa: SLF001
    assert rows["XAUUSD"]["quoteSource"] == "exness_ws"
    assert rows["XAUUSD"]["status"] in {"ok", "market_closed"}
    # a row that raises is reported as an error row instead of failing the whole endpoint
    monkeypatch.setattr(
        insights, "evaluate_market_hours",
        lambda s: (_ for _ in ()).throw(RuntimeError("boom")) if s == "EURUSD" else
        SimpleNamespace(is_open=True, status="open"),
    )
    rows = {r["instrument"]: r for r in insights._instrument_feeds(rt.pybots)}  # noqa: SLF001
    assert rows["EURUSD"]["status"] in {"ok", "no_data", "stale", "error"}
    assert insights.health(rt.pybots)["instrumentFeeds"]


# -- WebSocket robustness -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tick_named_without_account_suffix_still_reaches_its_symbol() -> None:
    _, rest = _adapter(FakeBroker())
    extra: list[TickSnapshot] = []
    active: list[TickSnapshot] = []

    async def on_tick(t: TickSnapshot) -> None:
        active.append(t)

    async def on_extra(t: TickSnapshot) -> None:
        extra.append(t)

    frames = [
        {"status": "subscribed", "id": "x"},
        {"instrument": "ETHUSD", "bid": 3000.0, "ask": 3000.5},
        {"instrument": "XAUUSD", "bid": 3650.0, "ask": 3650.3},
        {"instrument": "USDJPYm", "bid": 150.1, "ask": 150.2},
    ]
    client = ExnessWsClient(rest_client=rest, on_tick=on_tick)
    client._ws_connect = lambda _u, **_k: _FakeWs(client, frames)  # noqa: SLF001
    client.on_extra_tick = on_extra
    client.digits_provider = lambda sym: 2 if sym == "ETHUSDm" else None
    await client.set_extra_symbols(["ETHUSDm"])
    try:
        await client._run_ticks_loop("XAUUSDm")  # noqa: SLF001
    finally:
        await rest.aclose()
    assert [t.instrument for t in extra] == ["ETHUSDm"]
    assert len(active) == 1
    assert client.extra_tick_counts == {"ETHUSDm": 1}
    assert client.unrouted_instruments == {"USDJPYm": 1}
    assert client.control_frames and client.control_frames[0]["status"] == "subscribed"


@pytest.mark.asyncio
async def test_silent_symbol_gets_the_subscription_resent() -> None:
    _, rest = _adapter(FakeBroker())
    client = ExnessWsClient(rest_client=rest)
    sent: list[str] = []

    class _Ws:
        async def send(self, data: str) -> None:
            sent.append(data)

    client._ticks_ws = _Ws()  # noqa: SLF001
    client.ticks_connected = True
    client._active_symbol = "XAUUSDm"  # noqa: SLF001
    client._extra_symbols = {"BTCUSDm", "ETHUSDm"}  # noqa: SLF001
    client._subscribed_extra = {"BTCUSDm", "ETHUSDm"}  # noqa: SLF001
    client._ticks_connected_at = datetime.now(UTC) - timedelta(seconds=60)  # noqa: SLF001
    client.extra_last_tick_at["BTCUSDm"] = datetime.now(UTC)  # BTC flows, ETH is silent
    try:
        assert client.silent_extra_symbols(10.0) == ["ETHUSDm"]
        assert await client.resubscribe_extras() is True
        assert await client.resubscribe_extras() is False  # rate limited
    finally:
        await rest.aclose()
    assert len(sent) == 1
    assert '"BTCUSDm"' in sent[0] and '"ETHUSDm"' in sent[0] and "send-last-ticks" in sent[0]


@pytest.mark.asyncio
async def test_extra_ticks_reach_the_runtime_book_without_dropping_the_connection(
    tmp_path: Path,
) -> None:
    """Regression: the runtime's extra-tick handler called ``model_copy`` on the TickSnapshot
    dataclass. Every BTC/ETH/EUR tick raised, the exception tore the ticks connection down
    (ticksConnected flapping, subscription set emptied -> wsSubscribed false), and the book
    never held an exness_ws quote. Account symbols without suffix, as on the live account."""
    rt = _rt(tmp_path)
    rt._symbol_map = {"XAUUSD": "XAUUSD", "BTCUSD": "BTCUSD"}  # noqa: SLF001
    _, rest = _adapter(FakeBroker())
    frames = [
        {"instrument": "BTCUSD", "bid": 90000.0, "ask": 90010.0},
        {"instrument": "BTCUSD", "bid": 90001.0, "ask": 90011.0},
        {"instrument": "XAUUSD", "bid": 3650.0, "ask": 3650.3},
    ]
    connects = {"n": 0}

    async def on_tick(_t: TickSnapshot) -> None:
        return None

    client = ExnessWsClient(rest_client=rest, on_tick=on_tick)

    def connect(_u: str, **_k: Any) -> _FakeWs:
        connects["n"] += 1
        return _FakeWs(client, frames)

    client._ws_connect = connect  # noqa: SLF001
    client.on_extra_tick = rt._on_extra_stream_tick  # noqa: SLF001
    client.digits_provider = rt._broker_symbol_digits  # noqa: SLF001
    rt.ws_client = client
    await client.set_extra_symbols(["BTCUSD"])
    try:
        await client._run_ticks_loop("XAUUSD")  # noqa: SLF001
    finally:
        await rest.aclose()
    book = rt.quote_for_instrument("BTCUSD")
    assert book is not None and book.source == "exness_ws" and book.bid == Decimal("90001.0")
    assert client.extra_tick_counts == {"BTCUSD": 2}
    assert client.extra_tick_errors == {}
    assert connects["n"] == 1  # one connection, never torn down by a tick


@pytest.mark.asyncio
async def test_switching_to_a_rest_quoted_symbol_keeps_the_status_valid(tmp_path: Path) -> None:
    """The status only knows live sources: a polled quote must not become the active feed."""
    rt = _rt(tmp_path)
    rt._instrument_quotes["BTCUSD"] = _tick("BTCUSD", "exness_rest")  # noqa: SLF001
    status = await rt.set_instrument("BTCUSD")
    assert status.instrument == "BTCUSD"
    assert status.market_feed_source == "disconnected"
