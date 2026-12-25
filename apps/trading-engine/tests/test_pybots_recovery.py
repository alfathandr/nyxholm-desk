"""UNKNOWN orders: never dropped, adopted on evidence, managed and counted like normal ones.

Everything runs against the demo simulator; no broker is contacted.
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.ledger.origins import ORIGIN_EXTERNAL, ORIGIN_PYTHON_BOT
from app.pybots import insights, recovery
from app.pybots import orchestrator as orch
from app.runtime import TradingRuntime
from app.schemas.trading import TradingHistoryItem, TradingOpenPositionRequest
from tests.test_execution_and_momentum_hardening import _tick
from tests.test_pybots import _flat_bars, _rt
from tests.test_pybots_e import TFS, _inst_limits, _open, _setup, _sig
from tests.test_pybots_f import FakeBroker, _adapter


def _ack_without_position_id(rt: TradingRuntime, monkeypatch: pytest.MonkeyPatch) -> None:
    """The broker fills the order but acks without a positionId and returns no comment."""
    real_open, real_list = rt.demo.open_position, rt.demo.list_positions

    async def fake_open(*a: Any, **kw: Any) -> Any:
        ack = await real_open(*a, **kw)
        return ack.model_copy(update={"status": "accepted", "position_id": None})

    async def no_comment(quote: Any) -> list[Any]:
        return [p.model_copy(update={"comment": None}) for p in await real_list(quote)]

    monkeypatch.setattr(rt.demo, "open_position", fake_open)
    monkeypatch.setattr(rt.demo, "list_positions", no_comment)


def _age_orders(rt: TradingRuntime, seconds: int = 600) -> None:
    old = (datetime.now(UTC) - timedelta(seconds=seconds)).isoformat()
    with rt.store.connect() as conn:
        conn.execute("UPDATE python_bot_orders SET created_at = ?", (old,))
        conn.commit()


def _status(rt: TradingRuntime) -> list[str]:
    with rt.store.connect() as conn:
        return [r["status"] for r in conn.execute("SELECT status FROM python_bot_orders")]


async def _broker(rt: TradingRuntime) -> list[Any]:
    return list(await rt.demo.list_positions(rt.market_data.latest_tick))


@pytest.mark.asyncio
async def test_ack_without_position_id_is_adopted_with_the_original_intent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = await _setup(tmp_path)
    eng = rt.pybots
    _ack_without_position_id(rt, monkeypatch)
    res = await _open(rt, "XAUUSD", "buy", 2.0)
    assert res.status == "UNKNOWN" and not eng.store.open_positions()
    [pos] = await _broker(rt)
    rt.origins.reconcile([pos])  # the position poll runs first and labels it EXTERNAL
    assert rt.origins.get_origin(pos.id) == ORIGIN_EXTERNAL

    await eng.reconcile()
    [row] = eng.store.open_positions(bot_id="mm_hunter")
    assert row["position_id"] == pos.id and row["mode"] == "demo_sim"
    assert row["initial_sl"] == pytest.approx(float(pos.stop_loss))
    assert row["config_revision"] == 1 and row["pyramid_group_id"] == row["id"]
    assert rt.origins.get_origin(pos.id) == ORIGIN_PYTHON_BOT
    assert eng.bridge.owner_of("demo_sim", pos.id) == "mm_hunter"
    assert eng._trades_last_hour("mm_hunter") == 1  # noqa: SLF001
    assert _status(rt) == ["CONFIRMED"]


@pytest.mark.asyncio
async def test_lost_ack_and_restart_still_adopt_exactly_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = await _setup(tmp_path)
    real_open = rt.demo.open_position

    async def fill_then_die(*a: Any, **kw: Any) -> Any:
        await real_open(*a, **kw)
        raise ConnectionError("socket closed")

    monkeypatch.setattr(rt.demo, "open_position", fill_then_die)
    assert (await _open(rt, "XAUUSD", "buy", 2.0)).status == "UNKNOWN"
    assert (await _open(rt, "XAUUSD", "buy", 2.0)).status == "DUPLICATE"  # same signal
    assert len(await _broker(rt)) == 1

    rt2 = _rt(tmp_path)  # engine restart on the same database
    await rt2.market_data.publish_tick(_tick("3650.000"))
    await asyncio.gather(rt2.pybots.reconcile(), rt2.pybots.reconcile())
    await rt2.pybots.reconcile()
    assert len(rt2.pybots.store.open_positions(bot_id="mm_hunter")) == 1
    assert _status(rt2) == ["CONFIRMED"]


@pytest.mark.asyncio
async def test_unexplained_order_is_kept_blocks_entries_and_owner_releases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = await _setup(tmp_path)
    eng = rt.pybots

    async def never_filled(*a: Any, **kw: Any) -> Any:
        raise ConnectionError("no answer")

    monkeypatch.setattr(rt.demo, "open_position", never_filled)
    assert (await _open(rt, "XAUUSD", "buy", 2.0)).status == "UNKNOWN"
    _age_orders(rt, 3600)
    await eng.reconcile()
    assert _status(rt) == ["UNKNOWN"]
    out = await eng._scan("mm_hunter", "XAUUSD", eng._state("mm_hunter"), dry_run=False)  # noqa: SLF001
    assert out["skipReason"] == "BLOCKED_PENDING_UNKNOWN"
    health = insights.health(eng)
    assert health["status"] == "degraded" and len(health["unknownOrders"]) == 1

    released = await eng.release_unknown_orders(
        "mm_hunter", instrument="XAUUSD", by="owner", reason="sudah dicek di broker"
    )
    assert len(released) == 1 and not eng.store.unknown_orders()


@pytest.mark.asyncio
async def test_manual_position_is_never_adopted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = await _setup(tmp_path)
    eng = rt.pybots

    async def never_filled(*a: Any, **kw: Any) -> Any:
        raise ConnectionError("no answer")

    real_open = rt.demo.open_position
    monkeypatch.setattr(rt.demo, "open_position", never_filled)
    res = await _open(rt, "XAUUSD", "buy", 2.0)
    assert res.status == "UNKNOWN"
    monkeypatch.setattr(rt.demo, "open_position", real_open)
    # same instrument, side, volume and minute, but the owner's own SL
    await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="XAUUSD", side="buy", volume="0.01", stopLoss="3645.000"
        ),
        source="manual",
    )
    [pos] = await _broker(rt)
    await eng.reconcile()
    assert not eng.store.open_positions() and _status(rt) == ["UNKNOWN"]
    assert eng.bridge.owner_of("demo_sim", pos.id) == "manual"
    # a manual position placed through Nyxholm is attributed, so it does not eat the quota
    assert await recovery.unattributed_count(eng, "XAUUSD") == 0


async def _adopt_one(
    rt: TradingRuntime, monkeypatch: pytest.MonkeyPatch, *, volume: float = 0.01
) -> dict[str, Any]:
    _ack_without_position_id(rt, monkeypatch)
    assert (await _open(rt, "XAUUSD", "buy", 2.0, volume=volume)).status == "UNKNOWN"
    await rt.pybots.reconcile()
    [row] = rt.pybots.store.open_positions(bot_id="mm_hunter")
    return row


@pytest.mark.asyncio
async def test_adopted_position_gets_partial_and_break_even(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = await _setup(tmp_path)
    eng = rt.pybots
    cfg = eng.config("mm_hunter")[0].model_dump(mode="json")
    cfg["management"].update(
        beEnabled=True, partialEnabled=True, partialAtR=1.0, partialPct=50
    )
    eng.update_config("mm_hunter", cfg, updated_by="test", reason="t")
    _inst_limits(rt, "XAUUSD", max_lot_per_trade="0.02")
    row = await _adopt_one(rt, monkeypatch, volume=0.02)
    bid = float(row["open_price"]) + 3.0  # 1.5R
    await rt.market_data.publish_tick(_tick(f"{bid:.3f}", f"{bid + 0.2:.3f}"))
    eng.regime._cache.clear()  # noqa: SLF001
    await eng._manage("mm_hunter", eng._state("mm_hunter"))  # noqa: SLF001
    events = {a["eventType"] for a in eng.store.audit_rows(bot_id="mm_hunter")}
    assert {"PARTIAL_CLOSE", "SLTP_MODIFIED"} <= events
    [after] = eng.store.open_positions(bot_id="mm_hunter")
    assert after["volume"] == pytest.approx(0.01) and after["stop_loss"] > row["open_price"]


@pytest.mark.asyncio
async def test_adopted_position_gets_time_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = await _setup(tmp_path)
    eng = rt.pybots
    row = await _adopt_one(rt, monkeypatch)
    old = (datetime.now(UTC) - timedelta(minutes=90)).isoformat()
    eng.store.update_position(row["id"], opened_at=old)
    await rt.market_data.publish_tick(_tick("3650.000"))
    eng.regime._cache.clear()  # noqa: SLF001
    await eng._manage("mm_hunter", eng._state("mm_hunter"))  # noqa: SLF001
    assert eng.store.audit_rows(bot_id="mm_hunter", event_type="TIME_STOP_EXIT")
    assert not eng.store.open_positions() and not await _broker(rt)


def _deal(pid: str, kind: str, *, entry: str | None = None, exit_: str | None = None) -> Any:
    return TradingHistoryItem(
        id=f"{kind}-{pid}",
        mode="real",
        kind=kind,
        positionId=pid,
        instrument="XAUUSD",
        volume="0.01",
        entryPrice=entry,
        exitPrice=exit_,
        commission="0.00",
        swap="0.00",
        netPnl="0.00",
        timestamp=datetime.now(UTC),
    )


def _live_row(rt: TradingRuntime, pid: str) -> dict[str, Any]:
    eng = rt.pybots
    eng.store.insert_position(
        {
            "bot_id": "mm_hunter",
            "mode": "live",
            "account_key": "real",
            "position_id": pid,
            "instrument": "XAUUSD",
            "side": "buy",
            "volume": 0.01,
            "initial_volume": 0.01,
            "open_price": 3650.0,
            "stop_loss": 3648.0,
            "take_profit": 3654.0,
            "initial_sl": 3648.0,
            "client_order_id": f"c-{pid}",
            "contract_size": 100.0,
        }
    )
    return next(r for r in eng.store.open_positions() if r["position_id"] == pid)


@pytest.mark.asyncio
async def test_broker_fills_drive_the_risk_counters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = await _setup(tmp_path)
    eng = rt.pybots
    deals: list[Any] = []

    async def history(_eng: Any) -> list[Any]:
        return deals

    monkeypatch.setattr(recovery, "history_items", history)
    quote = await eng.hub.quote("XAUUSD")
    row = _live_row(rt, "p0")
    await eng._broker_gone("mm_hunter", row, quote)  # noqa: SLF001
    assert len(eng.store.open_positions()) == 1  # no deal yet: wait, do not guess
    deals.append(_deal("p0", "sl", exit_="3647.5"))
    await eng._broker_gone("mm_hunter", row, quote)  # noqa: SLF001
    await eng._broker_gone("mm_hunter", row, quote)  # noqa: SLF001 - booked once only
    [closed] = eng.store.closed_positions(bot_id="mm_hunter", limit=5)
    assert closed["net_pnl_usd"] == pytest.approx(-2.5) and closed["close_price"] == 3647.5
    assert eng._state("mm_hunter")["consecutive_losses"] == 1  # noqa: SLF001
    assert eng._trades_last_hour("mm_hunter") == 1  # noqa: SLF001


@pytest.mark.asyncio
async def test_order_filled_and_closed_before_reconcile_is_booked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = await _setup(tmp_path)
    eng = rt.pybots

    async def lost(*a: Any, **kw: Any) -> Any:
        raise ConnectionError("no answer")

    monkeypatch.setattr(rt.demo, "open_position", lost)
    assert (await _open(rt, "XAUUSD", "buy", 2.0)).status == "UNKNOWN"
    with rt.store.connect() as conn:
        bcid = conn.execute("SELECT broker_cid FROM python_bot_orders").fetchone()[0]
    rt.origins.register("gone-1", ORIGIN_PYTHON_BOT, client_order_id=bcid)

    async def history(_eng: Any) -> list[Any]:
        return [
            _deal("gone-1", "open", entry="3650.0"),
            _deal("gone-1", "close", exit_="3648.0"),
        ]

    monkeypatch.setattr(recovery, "history_items", history)
    _age_orders(rt)
    await eng.reconcile()
    [closed] = eng.store.closed_positions(bot_id="mm_hunter", limit=5)
    assert closed["position_id"] == "gone-1" and closed["net_pnl_usd"] == pytest.approx(-2.0)
    assert eng._state("mm_hunter")["consecutive_losses"] == 1  # noqa: SLF001
    assert _status(rt) == ["CONFIRMED"]


@pytest.mark.asyncio
async def test_unattributed_broker_position_counts_against_the_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = await _setup(tmp_path)
    eng = rt.pybots
    for tf, sec in TFS:
        eng.hub.seed_candles("BTCUSD", tf, _flat_bars(300, 90000.0, sec, wiggle=50))
    eng.toggle_instrument("mm_hunter", "BTCUSD", True)

    def fake(ctx: Any) -> Any:
        return _sig("buy", float(ctx.regime.ask), 40.0, int(time.time()) // 60 * 60)

    monkeypatch.setitem(orch.ENTRY, "mm_hunter", fake)
    orphan = await _open(rt, "BTCUSD", "buy", 40.0, bar_ts=7)
    assert orphan.ok
    with rt.store.connect() as conn:  # the ledger never learned about it
        conn.execute("DELETE FROM python_bot_positions")
        conn.commit()
    assert await recovery.unattributed_count(eng, "BTCUSD") == 1
    cfg = eng.config("mm_hunter")[0].model_dump(mode="json")
    cfg["risk"]["maxPositionsPerInstrument"] = 1
    eng.update_config("mm_hunter", cfg, updated_by="test", reason="t")
    out = await eng._scan("mm_hunter", "BTCUSD", eng._state("mm_hunter"), dry_run=False)  # noqa: SLF001
    assert out["skipReason"] == "BLOCKED_SUBLIMIT", out
    assert len(await _broker(rt)) == 1


@pytest.mark.asyncio
async def test_exness_operation_status_supplies_the_position_id() -> None:
    broker = FakeBroker()
    real_handler = broker.handler

    def handler(request: httpx.Request) -> httpx.Response:
        if "/operations/" in request.url.path:
            return httpx.Response(
                200, json={"status": "completed", "position": {"position_id": "30561300"}}
            )
        return real_handler(request)

    broker.handler = handler  # type: ignore[method-assign]
    adapter, rest = _adapter(broker)
    eng = SimpleNamespace(_rt=SimpleNamespace(active_adapter=lambda: adapter))
    order = {"operation_id": "op-1", "broker_cid": "bcid-1"}
    try:
        assert await recovery._operation_status(eng, order) == ("completed", "30561300")  # noqa: SLF001
        assert not broker.mutations()  # reconciliation only reads
    finally:
        await rest.aclose()
