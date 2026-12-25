"""Regression tests for desk review findings: TP1 partial idempotency and ratchet peak merge.

Simulator only (demo_sim): no order ever reaches a real broker.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

import app.bot.desk as desk_mod
from app.schemas.trading import TradingOpenPositionRequest, TradingOperationAck
from tests.test_autopilot_desk_live import _runtime, _tick


async def _open_two_lots(rt: Any) -> str:
    rt.store.update_risk_limits(
        rt.store.get_risk_limits().model_copy(
            update={"max_lot_per_trade": "0.02", "max_spread_cost_usd": ""}
        )
    )

    decision, ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="XAUUSD", side="buy", volume="0.02", stopLoss="3498.20"
        ),
        source="autopilot",
    )
    assert decision.allowed, decision.reasons
    assert ack is not None and ack.position_id is not None
    return str(ack.position_id)

async def _positions(rt: Any) -> list[Any]:
    return list(await rt.demo.list_positions(rt.market_data.latest_tick))

@pytest.mark.asyncio
async def test_tp1_unknown_outcome_never_closes_twice(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(desk_mod, "PARTIAL_RETRY_SECONDS", 0.0)
    rt = _runtime(tmp_path)
    await rt.market_data.publish_tick(_tick("3500.00"))
    pid = await _open_two_lots(rt)
    desk = rt.autopilot.desk
    desk.register_partial_plan(pid, tp1=3501.0, close_volume="0.01", side="buy")

    orig = rt.close_position_guarded
    calls: list[str | None] = []

    async def executed_then_lost(position_id: str, **kwargs: Any) -> TradingOperationAck:
        calls.append(kwargs.get("client_request_id"))
        await orig(position_id, **kwargs)  # the broker executes ...
        raise TimeoutError("ack lost")  # ... but the engine never sees the ack

    monkeypatch.setattr(rt, "close_position_guarded", executed_then_lost)
    tick = _tick("3502.00")
    await rt.market_data.publish_tick(tick)
    await desk.apply_partial_exits(tick, await _positions(rt))
    await desk.apply_partial_exits(tick, await _positions(rt))
    await desk.apply_partial_exits(tick, await _positions(rt))

    assert len(calls) == 1
    pos = next(p for p in await _positions(rt) if str(p.id) == pid)
    assert Decimal(str(pos.volume)) == Decimal("0.01")
    assert desk._partial_plans[pid]["done"] is True

@pytest.mark.asyncio
async def test_tp1_unknown_outcome_is_not_resent_automatically(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(desk_mod, "PARTIAL_RETRY_SECONDS", 0.0)
    rt = _runtime(tmp_path)
    await rt.market_data.publish_tick(_tick("3500.00"))
    pid = await _open_two_lots(rt)
    desk = rt.autopilot.desk
    desk.register_partial_plan(pid, tp1=3501.0, close_volume="0.01", side="buy")
    calls: list[str | None] = []

    async def lost(position_id: str, **kwargs: Any) -> TradingOperationAck:
        calls.append(kwargs.get("client_request_id"))
        raise TimeoutError("unknown")

    monkeypatch.setattr(rt, "close_position_guarded", lost)
    tick = _tick("3502.00")
    await desk.apply_partial_exits(tick, await _positions(rt))
    await desk.apply_partial_exits(tick, await _positions(rt))
    assert len(calls) == 1
    assert desk._partial_plans[pid]["unknown"] is True

@pytest.mark.asyncio
async def test_tp1_rejected_retry_reuses_client_request_id(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(desk_mod, "PARTIAL_RETRY_SECONDS", 0.0)
    rt = _runtime(tmp_path)
    await rt.market_data.publish_tick(_tick("3500.00"))
    pid = await _open_two_lots(rt)
    desk = rt.autopilot.desk
    desk.register_partial_plan(pid, tp1=3501.0, close_volume="0.01", side="buy")
    orig = rt.close_position_guarded
    calls: list[str | None] = []

    async def reject_first(position_id: str, **kwargs: Any) -> TradingOperationAck:
        cid = kwargs.get("client_request_id")
        calls.append(cid)
        if len(calls) == 1:
            return TradingOperationAck(
                operationId=str(cid),
                clientRequestId=str(cid),
                status="rejected",
                mode="demo_sim",
                positionId=position_id,
                message="ditolak",
            )
        return await orig(position_id, **kwargs)

    monkeypatch.setattr(rt, "close_position_guarded", reject_first)
    tick = _tick("3502.00")
    await rt.market_data.publish_tick(tick)
    await desk.apply_partial_exits(tick, await _positions(rt))
    out = await desk.apply_partial_exits(tick, await _positions(rt))
    assert out == [f"{pid}:tp1_partial"]
    assert len(calls) == 2 and calls[0] == calls[1]
    pos = next(p for p in await _positions(rt) if str(p.id) == pid)
    assert Decimal(str(pos.volume)) == Decimal("0.01")

@pytest.mark.parametrize("applied", [True, False])
@pytest.mark.asyncio
async def test_ratchet_keeps_peak_raised_during_broker_await(
    tmp_path: Path, monkeypatch, applied: bool
):
    rt = _runtime(tmp_path)
    await rt.market_data.publish_tick(_tick("3500.00"))
    decision, ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="XAUUSD", side="buy", volume="0.01", stopLoss="3498.20"
        ),
        source="autopilot",
    )
    assert ack is not None and ack.position_id is not None
    pid = str(ack.position_id)
    desk = rt.autopilot.desk
    account = desk.account_id()
    spike = 999.0

    async def slow_modify(pos: Any, new_sl: str, reason: str) -> bool:
        # track_peak runs on ticks dropped while the modify is awaited.
        st = desk._ratchet[(account, pid)]
        desk._ratchet[(account, pid)] = desk_mod.replace(st, peak_floating_money=spike)
        return applied

    monkeypatch.setattr(desk, "_apply_sl", slow_modify)
    tick = _tick("3505.20")
    await rt.market_data.publish_tick(tick)
    await desk.apply_ratchet(tick, await _positions(rt), mode=rt.active_mode)
    assert desk._ratchet[(account, pid)].peak_floating_money >= spike

@pytest.mark.asyncio
async def test_ratchet_close_keeps_peak_raised_during_broker_await(tmp_path: Path, monkeypatch):
    rt = _runtime(tmp_path)
    await rt.market_data.publish_tick(_tick("3500.00"))

    _d, ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="XAUUSD", side="buy", volume="0.01", stopLoss="3498.20"
        ),
        source="autopilot",
    )
    assert ack is not None and ack.position_id is not None
    pid = str(ack.position_id)
    desk = rt.autopilot.desk
    account = desk.account_id()
    spike = 777.0

    real_on_tick = desk_mod.on_tick

    def forced_close(*args: Any, **kwargs: Any) -> Any:
        dec = real_on_tick(*args, **kwargs)
        return desk_mod.replace(dec, close_position=True)

    async def slow_close(pos: Any, tick: Any, reason: str, gw: Any = None) -> bool:
        st = desk._ratchet[(account, pid)]
        desk._ratchet[(account, pid)] = desk_mod.replace(st, peak_floating_money=spike)
        return False

    monkeypatch.setattr(desk_mod, "on_tick", forced_close)
    monkeypatch.setattr(desk, "_ratchet_close", slow_close)
    tick = _tick("3505.20")
    await rt.market_data.publish_tick(tick)
    await desk.apply_ratchet(tick, await _positions(rt), mode=rt.active_mode)
    assert desk._ratchet[(account, pid)].peak_floating_money >= spike
