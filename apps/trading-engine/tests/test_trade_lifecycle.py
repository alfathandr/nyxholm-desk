"""Private audit correlation for demo execution and broker messages."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.bot.audit import build_audit_report
from app.public_chart import active_cycle_log_id
from app.schemas.trading import TradingOpenPositionRequest, TradingPlaceOrderRequest
from tests.sim_broker import SimRuntime
from tests.test_execution_and_momentum_hardening import _settings, _tick


@pytest.mark.asyncio
@pytest.mark.usefixtures("generic_pending_rules")
async def test_private_audit_tracks_limit_fill_and_stop_change(tmp_path: Path) -> None:
    rt = SimRuntime(_settings(tmp_path))
    rt.store.update_risk_limits(
        rt.store.get_risk_limits().model_copy(
            update={"allow_pending_orders": True}
        )
    )
    await rt.market_data.publish_tick(_tick("3650.000"))
    cycle = rt.store.record_autopilot_cycle(
        mode="real",
        provider_label="Hermes",
        status="ok",
        price_bid=None,
        price_ask=None,
        analysis="",
        actions=[],
        receipts=[],
        engine_type="hermes",
    )
    token = active_cycle_log_id.set(cycle.id)
    try:
        decision, ack = await rt.place_order_guarded(
            TradingPlaceOrderRequest(
                instrument="XAUUSD",
                orderType="limit",
                side="buy",
                volume="0.01",
                price="3648.000",
                stopLoss="3646.500",
            ),
            source="ai_agent",
            reason="private decision detail",
        )
    finally:
        active_cycle_log_id.reset(token)
    assert decision.allowed and ack and ack.order_id
    await rt.market_data.publish_tick(_tick("3647.800", "3648.000"))
    position = (await rt.demo.list_positions(rt.market_data.latest_tick))[0]
    await rt._on_exness_event(
        {
            "event_type": "order_event",
            "state": "filled",
            "order_id": ack.order_id,
            "position_id": position.id,
            "fill_price": position.open_price,
        }
    )
    decision, ack_change = await rt.place_order_guarded(
        TradingPlaceOrderRequest(
            orderType="sltp",
            positionId=position.id,
            stopLoss="3647.000",
        ),
        reason="private stop rationale",
    )
    assert decision.allowed and ack_change
    [trace] = build_audit_report(rt.store, mode="real", engine_type="hermes")["tradeLifecycle"]
    assert trace["entryType"] == "ai_limit"
    assert trace["cycleNumber"] == cycle.cycle_number
    assert trace["orderIds"] == [ack.order_id]
    assert trace["positionIds"] == [position.id]
    assert [event["status"] for event in trace["events"]] == [
        "submitted",
        "placed",
        "filled",
        "submitted",
        "changed",
    ]
    change = trace["events"][-1]
    assert change["previousStopLoss"] == "3646.500"
    assert change["stopLoss"] == "3647.000"
    assert change["reason"] == "private stop rationale"
    public = rt.chart_activity.snapshot("real", "XAUUSD", [position]).model_dump_json()
    assert "private decision detail" not in public and "private stop rationale" not in public


@pytest.mark.asyncio
async def test_private_audit_correlates_broker_out_of_order_and_deduplicates(
    tmp_path: Path,
) -> None:
    rt = SimRuntime(_settings(tmp_path))
    now = datetime(2026, 8, 4, 12, tzinfo=UTC)
    rt._trace(
        "real",
        "place",
        "submitted",
        entry_type="ai_limit",
        request_id="request-real",
        timestamp=now,
    )
    rt._trace(
        "real",
        "place",
        "accepted",
        request_id="request-real",
        operation_id="operation-real",
        timestamp=now + timedelta(seconds=1),
    )
    fill = {
        "event_type": "order_event",
        "state": "filled",
        "order_id": "order-123",
        "position_id": "position-123",
        "timestamp": (now + timedelta(seconds=3)).isoformat(),
        "fill_price": "3648.00",
    }
    await rt._on_exness_event(fill)
    await rt._on_exness_event(fill)
    await rt._on_exness_event(
        {
            "event_type": "transaction_event",
            "status": "confirmed",
            "operation_id": "operation-real",
            "order_id": "order-123",
            "timestamp": (now + timedelta(seconds=2)).isoformat(),
        }
    )
    [trace] = build_audit_report(rt.store, mode="real", date_to="2026-08-04")["tradeLifecycle"]
    assert trace["orderIds"] == ["order-123"]
    assert trace["positionIds"] == ["position-123"]
    assert [event["status"] for event in trace["events"]] == [
        "submitted",
        "accepted",
        "placed",
        "filled",
    ]
    assert build_audit_report(rt.store, mode="real", date_to="2026-08-03")["tradeLifecycle"] == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("generic_pending_rules")
async def test_audit_distinguishes_armed_cancel_from_market_rejection(tmp_path: Path) -> None:
    rt = SimRuntime(_settings(tmp_path))
    rt.store.update_risk_limits(
        rt.store.get_risk_limits().model_copy(
            update={"allow_pending_orders": True}
        )
    )
    await rt.market_data.publish_tick(_tick("3650.000", "3650.200"))
    cycle = rt.store.record_autopilot_cycle(
        mode="real",
        provider_label="Hermes",
        status="ok",
        price_bid=None,
        price_ask=None,
        analysis="",
        actions=[],
        receipts=[],
        engine_type="hermes",
    )
    _, ack = await rt.place_order_guarded(
        TradingPlaceOrderRequest(
            orderType="limit",
            side="buy",
            volume="0.01",
            price="3648.000",
            stopLoss="3646.500",
        ),
        source="autopilot",
        armed_plan=True,
        entry_cycle_log_id=cycle.id,
    )
    assert ack and ack.order_id
    await rt.cancel_order_guarded(ack.order_id, reason="expired armed setup")
    decision, ack_market = await rt.open_position_guarded(
        TradingOpenPositionRequest(side="buy", volume="0.01", stopLoss="3651.000"),
        source="ai_agent",
        reason="market entry",
    )
    assert not decision.allowed and ack_market is None
    market, armed = build_audit_report(rt.store, mode="real")["tradeLifecycle"]
    assert market["entryType"] == "market"
    assert market["events"][-1]["status"] == "rejected"
    assert "INVALID_STOP_LOSS" in market["events"][-1]["reason"]
    assert market["positionIds"] == []
    assert armed["cycleNumber"] == cycle.cycle_number
    assert armed["entryType"] == "armed_plan"
    assert armed["events"][-1]["status"] == "cancelled"
    assert armed["events"][-1]["reason"] == "expired armed setup"
