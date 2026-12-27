"""Tests for WhatsApp trade notification emission from TradingRuntime."""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from app.bot.autopilot_context import parse_ai_cycle_response, public_cycle_details
from app.config import Settings
from app.domain import TickSnapshot, utc_now
from app.notifications import TradeNotifier
from app.public_chart import PublicDecisionReason
from app.schemas.trading import (
    TradingModifyOrderRequest,
    TradingOpenPositionRequest,
    TradingPlaceOrderRequest,
)
from tests.pg import db_url
from tests.sim_broker import SimRuntime


def _make_settings(tmp_path: Path) -> Settings:
    return Settings.from_env(
        {
            "NYX_ENV": "test",
            "TRADING_DATA_DIR": str(tmp_path),
            "TRADING_DATABASE_URL": db_url(tmp_path),
            "NYX_TRADING_AI_BRIDGE_URL": "http://gateway:8091",
        }
    )


def _tick(bid: str, ask: str) -> TickSnapshot:
    now = utc_now()
    return TickSnapshot(
        instrument="XAUUSD",
        bid=Decimal(bid),
        ask=Decimal(ask),
        point_digits=2,
        source_timestamp=now,
        observed_at=now,
        source="exness_ws",
    )


@pytest.mark.asyncio
async def test_emits_whatsapp_notifications_on_open_close_and_tp_hit(tmp_path: Path) -> None:
    captured: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/internal/trading/notifications/event"
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"ok": True, "sentCount": 2, "failedCount": 0})

    settings = _make_settings(tmp_path)
    rt = SimRuntime(settings)
    rt.store.update_risk_limits(
        rt.store.get_risk_limits().model_copy(update={"max_daily_loss_usd": "10"})
    )
    rt.notifier = TradeNotifier(settings, transport=httpx.MockTransport(handler))

    # 1. Seed initial tick and open a BUY position manually
    await rt.market_data.publish_tick(_tick("2640.00", "2640.20"))
    decision, ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="XAUUSD",
            side="buy",
            volume="0.01",
            stopLoss="2635.00",
            takeProfit="2650.00",
        ),
        source="manual",
    )
    assert decision.allowed and ack is not None
    await rt.notifier.drain()

    assert captured == []  # the user opened it: nothing to tell them
    positions = await rt.active_adapter().list_positions(rt.market_data.latest_tick)
    public = rt.chart_activity.snapshot("real", "XAUUSD", positions)
    assert not public.autopilot_active
    assert public.autopilot_phase == "off"
    assert not any(
        v
        for k, v in public.model_dump().items()
        if k not in ("autopilot_active", "autopilot_phase")
    )

    # 2. Move the SL and close manually -> still silent
    await rt.place_order_guarded(
        TradingPlaceOrderRequest(
            orderType="sltp", positionId=ack.position_id, stopLoss="2636.00", takeProfit="2650.00"
        ),
        source="manual",
    )
    await rt.market_data.publish_tick(_tick("2644.20", "2644.40"))
    assert ack.position_id is not None
    await rt.close_position_guarded(
        ack.position_id,
        quote=rt.market_data.latest_tick,  # type: ignore[arg-type]
        source="manual",
    )
    await rt.notifier.drain()

    assert captured == []

    # 2b. A trigger on a manual position is reported
    _, hit = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="XAUUSD", side="buy", volume="0.01", takeProfit="2646.00"
        ),
        source="manual",
    )
    assert hit is not None
    await rt.market_data.publish_tick(_tick("2646.10", "2646.30"))
    await rt.notifier.drain()
    [told] = captured
    assert (told["event"], told["closeTrigger"]) == ("position_closed", "tp")
    assert told["positionId"] == hit.position_id
    assert told["netPnl"] != "" and told["balance"] != ""
    captured.clear()
    await rt.market_data.publish_tick(_tick("2644.20", "2644.40"))

    # 3. Open second position via AI and hit Take Profit on live tick -> emits open + tp close
    _, ack2 = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="XAUUSD",
            side="buy",
            volume="0.01",
            stopLoss="2640.00",
            takeProfit="2652.00",
        ),
        source="ai_agent",
    )
    assert ack2 is not None
    await rt.notifier.drain()
    assert len(captured) == 1
    assert captured[0]["event"] == "position_opened"
    assert captured[0]["source"] == "ai_agent"

    await rt.market_data.publish_tick(_tick("2652.50", "2652.70"))
    await rt.notifier.drain()

    assert len(captured) == 2
    assert captured[1]["event"] == "position_closed"
    assert captured[1]["source"] == "tp"
    assert captured[1]["closeTrigger"] == "tp"
    assert captured[1]["exitPrice"] == "2652.50"


def test_compute_true_breakeven_covers_platform_fees() -> None:
    from app.domain import compute_true_breakeven

    # Standard ($0 commission) 0.01 lot BUY @ 3650.00 -> covers lot-scaled slippage ($0.15)
    # without double-counting entry spread or adding phantom commission
    be_std, buf_std = compute_true_breakeven(
        side="buy",
        open_price=Decimal("3650.00"),
        volume=Decimal("0.01"),
        spread_usd=Decimal("0.20"),
        commission_usd=Decimal("0.00"),
        account_type="standard",
    )
    assert buf_std == Decimal("0.15")
    assert be_std == Decimal("3650.15")

    # 0.01 lot BUY @ 3650.00 with commission -> covers round-trip comm ($0.08) + slippage ($0.15)
    be_buy, buf_buy = compute_true_breakeven(
        side="buy",
        open_price=Decimal("3650.00"),
        volume=Decimal("0.01"),
        spread_usd=Decimal("0.20"),
        commission_usd=Decimal("-0.04"),
    )
    assert buf_buy == Decimal("0.23")
    assert be_buy == Decimal("3650.23")

    # 0.01 lot SELL @ 3650.00 with commission -> sits below entry by $0.23
    be_sell, buf_sell = compute_true_breakeven(
        side="sell",
        open_price=Decimal("3650.00"),
        volume=Decimal("0.01"),
        spread_usd=Decimal("0.20"),
        commission_usd=Decimal("-0.04"),
    )
    assert buf_sell == Decimal("0.23")
    assert be_sell == Decimal("3649.77")

    # 0.05 lot BUY @ 3650.00 -> scales round-trip commission ($0.36) + slippage ($0.75) = $1.11
    be_larger, buf_larger = compute_true_breakeven(
        side="buy",
        open_price=Decimal("3650.00"),
        volume=Decimal("0.05"),
        spread_usd=Decimal("0.20"),
        commission_usd=Decimal("-0.18"),
    )
    assert buf_larger == Decimal("1.11")
    assert be_larger == Decimal("3650.23")


@pytest.mark.asyncio
async def test_ai_be_auto_buffer_sltp_notifications_and_detailed_close_triggers(
    tmp_path: Path,
) -> None:
    captured: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"ok": True, "sentCount": 1, "failedCount": 0})

    settings = _make_settings(tmp_path)
    rt = SimRuntime(settings)
    rt.store.update_risk_limits(
        rt.store.get_risk_limits().model_copy(update={"max_daily_loss_usd": "10"})
    )
    rt.notifier = TradeNotifier(settings, transport=httpx.MockTransport(handler))

    # 1. Open BUY 0.01 @ 3650.20 (ask)
    await rt.market_data.publish_tick(_tick("3650.00", "3650.20"))
    decision, ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="XAUUSD",
            side="buy",
            volume="0.01",
            stopLoss="3646.00",
            takeProfit="3662.00",
        ),
        source="ai_agent",
    )
    assert decision.allowed and ack is not None and ack.position_id is not None
    pos_id = ack.position_id
    await rt.notifier.drain()

    # 2. Price rises to 3653.00; AI tries to set raw BE literally at openPrice (3650.20)
    # -> Hermes safety net auto-bumps SL to fee-buffered BE+ (3650.35) and emits sltp_modified!
    await rt.market_data.publish_tick(_tick("3653.00", "3653.20"))
    receipt = await rt.chat._run_single_trade_action(
        {
            "action": "modify_sltp",
            "positionId": pos_id,
            "stopLoss": "3650.20",
            "reason": "Move SL to break even",
        }
    )
    await rt.notifier.drain()
    assert "auto BE+ fee buffer" in receipt
    be_event = next(e for e in captured if e.get("event") == "sltp_modified")
    assert be_event["changeKind"] == "break_even"
    assert Decimal(str(be_event["stopLoss"])) == Decimal("3650.35")
    assert Decimal(str(be_event["lockedPnl"])) >= Decimal("0.00")
    assert be_event["source"] == "ai_agent"

    # 3. Price rises to 3656.00; AI ratchets SL to SL+ (3653.50) and removes TP
    await rt.market_data.publish_tick(_tick("3656.00", "3656.20"))
    await rt.chat._run_single_trade_action(
        {
            "action": "modify_sltp",
            "positionId": pos_id,
            "stopLoss": "3653.50",
            "takeProfit": "3664.00",
            "reason": "Kunci profit SL+",
        }
    )
    await rt.chat._run_single_trade_action(
        {
            "action": "remove_tp",
            "positionId": pos_id,
            "reason": "Momentum kuat, biarkan profit berjalan",
        }
    )
    await rt.notifier.drain()
    sltp_events = [e for e in captured if e.get("event") == "sltp_modified"]
    assert len(sltp_events) == 3
    assert sltp_events[1]["changeKind"] == "sl_plus"
    assert sltp_events[2]["changeKind"] == "tp_removed"

    positions = await rt.active_adapter().list_positions(rt.market_data.latest_tick)
    public = rt.chart_activity.snapshot("real", "XAUUSD", positions).model_dump(by_alias=True)
    assert public["positions"] == [
        {
            "side": "buy",
            "entryPrice": 3650.20,
            "stopLoss": 3653.50,
            "takeProfit": None,
            "stopKind": "sl_plus",
        }
    ]
    assert [marker["kind"] for marker in public["markers"]] == [
        "open",
        "break_even",
        "sl_plus",
        "tp",
        "remove_tp",
    ]
    assert all(set(marker) == {"time", "kind", "side"} for marker in public["markers"])

    # 4. Price pulls back and hits SL+ @ 3653.40 -> closeTrigger must be "sl_plus"
    await rt.market_data.publish_tick(_tick("3653.40", "3653.60"))
    await rt.notifier.drain()
    closed = [e for e in captured if e.get("event") == "position_closed"]
    assert len(closed) == 1
    assert closed[0]["closeTrigger"] == "sl_plus"
    assert Decimal(str(closed[0]["netPnl"])) > Decimal("0")
    assert not await rt.active_adapter().list_positions(rt.market_data.latest_tick)
    public = rt.chart_activity.snapshot("real", "XAUUSD", [])
    assert public.positions == []
    assert [marker.kind for marker in public.markers] == ["open", "close"]
    actions = {action.kind: action for action in public.actions}
    assert actions["open"].side == "buy"
    assert actions["sl_plus"].previous_price == float(str(be_event["stopLoss"]))
    assert actions["sl_plus"].price == 3653.50
    assert (actions["tp"].previous_price, actions["tp"].price) == (3662.00, 3664.00)
    assert actions["remove_tp"].previous_price == 3664.00


@pytest.mark.asyncio
async def test_chart_waits_for_correlated_broker_confirmation(tmp_path: Path) -> None:
    rt = SimRuntime(_make_settings(tmp_path))
    rt.chart_activity.record(
        "real", "", "XAUUSD", "sell", "open", "open:open-request", request_id="open-request"
    )
    assert rt.chart_activity.snapshot("real", "XAUUSD", []).markers == []
    await rt._on_exness_event(
        {
            "event_type": "transaction_event",
            "client_request_id": "open-request",
            "status": "confirmed",
        }
    )
    assert rt.chart_activity.snapshot("real", "XAUUSD", []).markers == []
    await rt._on_exness_event(
        {
            "event_type": "position_event",
            "client_request_id": "open-request",
            "position_id": "private-broker-id",
            "state": "open",
        }
    )
    rt.chart_activity.record(
        "real", "", "XAUUSD", "buy", "open", "open:rejected", request_id="rejected"
    )
    await rt._on_exness_event(
        {
            "event_type": "transaction_event",
            "client_request_id": "rejected",
            "position_id": "another-private-id",
            "status": "rejected",
        }
    )
    markers = rt.chart_activity.snapshot("real", "XAUUSD", []).markers
    assert [(marker.kind, marker.side) for marker in markers] == [("open", "sell")]


def test_public_decisions_publish_only_fixed_fields(tmp_path: Path) -> None:
    rt = SimRuntime(_make_settings(tmp_path))
    raw = json.dumps({
        "analysis": "Private owner@example.org", "actions": [], "publicReason": "short_term_rebound"
    })
    analysis, actions, reason = parse_ai_cycle_response(raw)
    assert reason is PublicDecisionReason.SHORT_TERM_REBOUND
    _, _, invalid_reason = parse_ai_cycle_response(
        raw.replace("short_term_rebound", "owner@example.org")
    )
    assert invalid_reason is None
    details = public_cycle_details(
        {
            "quote": _tick("3650.25", "3650.45").to_schema().model_dump(mode="json", by_alias=True),
            "account": {"accountType": "real", "email": "owner@example.org"},
            "indicators": {
                "M5": {"lastClose": "3650", "ema20": "3652.00", "rsi14": "30.36",
                       "trendBias": "bearish"},
                "M15": {"barsCount": 2},
            },
            "recentCandles": {"M5": [{"o": "3649", "c": "3650"}]},
            "openPositions": [],
            "pendingOrders": [],
        },
        reason,
    )
    rt.store.record_autopilot_cycle(
        mode="real",
        provider_label="PRIVATE_PROVIDER",
        status="ok",
        price_bid="3650.25",
        price_ask="3650.45",
        analysis=analysis,
        actions=actions,
        receipts=[],
        public_details=details,
    )
    rt.store.record_autopilot_cycle(
        mode="real",
        provider_label="PRIVATE_PROVIDER",
        status="ok",
        price_bid="3651.25",
        price_ask="3651.45",
        analysis="Private owner@example.org",
        actions=[{"action": "open_position", "reason": "Private prompt"}],
        receipts=["Private broker identifier"],
    )

    first = next(
        d for d in rt.chart_activity.snapshot("real", "XAUUSD", []).decisions if d.details
    )
    decision = first.model_dump(mode="json", by_alias=True)
    assert set(decision) == {"cycle", "time", "bid", "outcome", "details", "commentary"}
    assert decision["bid"] == 3650.25
    assert decision["outcome"] == "watching"
    assert decision["commentary"] is None
    assert decision["details"]["m5Ema20"] == "below"
    assert decision["details"]["m5Rsi"] == 30.36
    assert decision["details"]["m5Candle"] == "bullish"
    assert decision["details"]["m15Bars"] == 2
    assert decision["details"]["spread"] == 0.20
    assert decision["details"]["reason"] == "short_term_rebound"
    snapshot = rt.chart_activity.snapshot("real", "XAUUSD", [])
    assert len(snapshot.decisions) == 2
    [other] = [d for d in snapshot.decisions if d.details is None]
    assert other.outcome == "reviewed"
    payload = snapshot.model_dump_json().lower()
    assert not any(word in payload for word in ("private", "owner@", "real", "mode"))


def test_public_chart_uses_the_autopilot_commentary_without_private_fields(tmp_path: Path) -> None:
    rt = SimRuntime(_make_settings(tmp_path))
    market = (
        "Spread $0.20 dan kuotasi segar. M5 masih ranging; M15 datanya terbatas "
        "(2 candle), sehingga arah belum terkonfirmasi."
    )
    positions = "Tidak ada posisi terbuka atau order tertunda."
    decision = "Tunggu konfirmasi; sinyal yang tersedia belum menunjukkan arah M5 yang jelas."
    analyses = (
        ("ok", f"1. **Kondisi Pasar:** {market}\n2. **Status Posisi:** {positions}\n"
         f"3. **Keputusan:** {decision}\n\nCatatan pribadi: 12345678"),
        ("ok", f"- **Kondisi Pasar**: {market}\n- **Status Posisi / Peluang:** Akun demo_sim.\n"
         "- **Keputusan:** Hubungi owner@example.org."),
        ("error", f"**Kondisi Pasar:** {market}"),
    )
    for status, analysis in analyses:
        rt.store.record_autopilot_cycle(
            mode="real",
            provider_label="test",
            status=status,
            price_bid="3650.25",
            price_ask="3650.45",
            analysis=analysis,
            actions=[],
            receipts=["private positionId pos-1"],
        )

    snapshot = rt.chart_activity.snapshot("real", "XAUUSD", [])
    commentary = [
        item.commentary.model_dump() if item.commentary else None for item in snapshot.decisions
    ]
    assert commentary == [
        None,
        {"market": market, "positions": None, "decision": None},
        {"market": market, "positions": positions, "decision": decision},
    ]
    payload = snapshot.model_dump_json()
    assert not any(word in payload for word in ("owner@", "real", "12345678", "pos-1"))


@pytest.mark.asyncio
@pytest.mark.usefixtures("generic_pending_rules")
async def test_public_order_events_include_only_confirmed_ai_changes(tmp_path: Path) -> None:
    rt = SimRuntime(_make_settings(tmp_path))
    rt.store.update_risk_limits(
        rt.store.get_risk_limits().model_copy(
            update={"max_daily_loss_usd": "10", "allow_pending_orders": True}
        )
    )
    await rt.market_data.publish_tick(_tick("3650.00", "3650.20"))
    request = TradingPlaceOrderRequest(
        side="buy", orderType="limit", volume="0.01", price="3649.00", stopLoss="3645.00",
        takeProfit="3660.00", comment="private-order-note",
    )
    _, manual = await rt.place_order_guarded(request)
    assert manual is not None and manual.order_id
    await rt.cancel_order_guarded(manual.order_id)
    assert not rt.chart_activity.snapshot("real", "XAUUSD", []).actions

    _, order = await rt.place_order_guarded(request, source="ai_agent")
    assert order is not None and order.status == "confirmed" and order.order_id
    await rt.modify_order_guarded(
        order.order_id, TradingModifyOrderRequest(price="3649"), source="ai_agent"
    )
    await rt.modify_order_guarded(
        order.order_id, TradingModifyOrderRequest(price="3648.00"), source="ai_agent"
    )
    await rt.cancel_order_guarded(order.order_id, source="ai_agent")

    activity = rt.chart_activity.snapshot("real", "XAUUSD", [])
    assert activity.markers == []
    assert [action.kind for action in activity.actions] == [
        "order_cancelled", "order_modified", "order_placed",
    ]
    modified = activity.actions[1]
    assert (modified.previous_price, modified.price, modified.stop_loss) == (3649, 3648, 3645)
    ids = [action.event_id for action in activity.actions]
    assert len(set(ids)) == 3 and all(len(event_id) == 32 for event_id in ids)
    assert [a.event_id for a in rt.chart_activity.snapshot("real", "XAUUSD", []).actions] == ids
    payload = activity.model_dump_json(by_alias=True)
    assert all(value not in payload for value in (order.order_id, "private-order-note", "real"))


def test_pending_broker_order_is_not_public_until_confirmed(tmp_path: Path) -> None:
    rt = SimRuntime(_make_settings(tmp_path))
    rt.chart_activity.record(
        "real", "private-order", "XAUUSD", "sell", "order_placed", "order_placed:request",
        request_id="request", price="3655",
    )
    assert not rt.chart_activity.snapshot("real", "XAUUSD", []).actions
    rt.chart_activity.settle("request", "confirmed")
    assert [event.kind for event in rt.chart_activity.snapshot("real", "XAUUSD", []).actions] == [
        "order_placed",
    ]


@pytest.mark.parametrize(
    ("trigger_bid", "expected_net", "expected_kind"),
    [
        ("3650.59", Decimal("0.15"), "break_even"),
        ("3650.14", Decimal("-0.30"), "sl"),
    ],
)
async def test_fee_buffered_stop_reports_trade_net_at_executable_bid(
    tmp_path: Path, trigger_bid: str, expected_net: Decimal, expected_kind: str,
) -> None:
    from tests.sim_broker import TradingDemoProfileUpdate

    captured: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"ok": True, "sentCount": 1, "failedCount": 0})

    settings = _make_settings(tmp_path)
    rt = SimRuntime(settings)
    rt.notifier = TradeNotifier(settings, transport=httpx.MockTransport(handler))

    rt.demo.update_profile(TradingDemoProfileUpdate(
        accountType="raw_spread", initialBalance="2000.00", currency="IDR",
        accountUnitsPerUsd="2", leverage=500, commissionPerLotSide="12.00",
        swapFree=True,
    ))
    await rt.market_data.publish_tick(_tick("3650.00", "3650.20"))
    decision, ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="XAUUSD", side="buy", volume="0.01", stopLoss="3649.00",
        ),
        source="ai_agent",
    )
    assert decision.allowed and ack is not None and ack.position_id
    pos_id = ack.position_id

    # Entry and exit charges are USD 0.12 each, even though the open position displays IDR 0.24.
    action = {
        "action": "modify_sltp",
        "positionId": pos_id,
        "stopLoss": "3650.20",
        "reason": "Move to break even",
    }
    await rt.market_data.publish_tick(_tick("3650.62", "3650.82"))
    deferred = await rt.chat._run_single_trade_action(action)
    assert "ditunda" in deferred
    positions = await rt.active_adapter().list_positions(rt.market_data.latest_tick)
    assert positions[0].commission == "0.24"
    assert positions[0].stop_loss == "3649.00"

    await rt.market_data.publish_tick(_tick("3652.00", "3652.20"))
    modified = await rt.chat._run_single_trade_action(action)
    assert "auto BE+ fee buffer" in modified
    positions = await rt.active_adapter().list_positions(rt.market_data.latest_tick)
    assert positions[0].stop_loss == "3650.59"

    trigger_ask = str(Decimal(trigger_bid) + Decimal("0.20"))
    await rt.market_data.publish_tick(_tick(trigger_bid, trigger_ask))
    await rt.notifier.drain()
    closed = next(e for e in captured if e["event"] == "position_closed")
    assert closed["closeTrigger"] == expected_kind
    assert closed["exitPrice"] == trigger_bid
    assert (Decimal(str(closed["netPnl"])) > 0) is (expected_net > 0)
    account = await rt.active_adapter().get_account(rt.market_data.latest_tick)
    assert Decimal(account.balance) == Decimal("2000.00") + expected_net * 2


def test_fee_buffer_uses_cent_contract_and_accounts_for_swap_drag() -> None:
    from app.domain import compute_true_breakeven

    stop, fee_buffer = compute_true_breakeven(
        side="sell",
        open_price=Decimal("3650.00"),
        volume=Decimal("0.01"),
        contract_size=Decimal("1"),
        account_type="standard_cent",
        commission_usd=Decimal("0.0003"),
        close_commission_usd=Decimal("0.0005"),
        swap_usd=Decimal("-0.0004"),
        spread_usd=Decimal("0.40"),
    )
    assert stop == Decimal("3649.73")
    assert fee_buffer == Decimal("0.0027")


@pytest.mark.asyncio
async def test_trade_notifier_retries_transient_failures_and_releases_failed_dedupe(
    tmp_path: Path,
) -> None:
    settings = _make_settings(tmp_path)
    calls = {"n": 0}

    def handler_eventual_success(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(502, text="bad gateway")
        if calls["n"] == 2:
            return httpx.Response(
                200, json={"ok": False, "sentCount": 0, "failedCount": 1, "detail": "OpenWA busy"}
            )
        return httpx.Response(200, json={"ok": True, "sentCount": 1, "failedCount": 0})

    notifier = TradeNotifier(
        settings,
        transport=httpx.MockTransport(handler_eventual_success),
        retry_delays=(0.0, 0.0),
    )
    payload = {"event": "position_closed", "positionId": "p-retry"}
    notifier.emit(payload, dedupe_key="close:p-retry")
    # In-flight dedupe blocks duplicate emit while retries run
    notifier.emit(payload, dedupe_key="close:p-retry")
    await notifier.drain()

    assert calls["n"] == 3
    assert notifier.is_delivered_or_pending("close:p-retry") is True
    notifier.emit(payload, dedupe_key="close:p-retry")
    await notifier.drain()
    assert calls["n"] == 3

    # When all retries fail (timeout), dedupe key is released so a fallback emit can retry
    calls2 = {"n": 0}

    def handler_fail_twice_then_ok(request: httpx.Request) -> httpx.Response:
        calls2["n"] += 1
        if calls2["n"] <= 2:
            raise httpx.ReadTimeout("gateway slow", request=request)
        return httpx.Response(200, json={"ok": True, "sentCount": 1, "failedCount": 0})

    notifier2 = TradeNotifier(
        settings,
        transport=httpx.MockTransport(handler_fail_twice_then_ok),
        retry_delays=(0.0,),
    )
    rel_payload = {"event": "position_closed", "positionId": "p-release"}
    notifier2.emit(rel_payload, dedupe_key="close:p-release")
    await notifier2.drain()
    assert calls2["n"] == 2
    assert notifier2.is_delivered_or_pending("close:p-release") is False

    notifier2.emit(rel_payload, dedupe_key="close:p-release")
    await notifier2.drain()
    assert calls2["n"] == 3
    assert notifier2.is_delivered_or_pending("close:p-release") is True


@pytest.mark.asyncio
async def test_trade_notifier_serializes_concurrent_sends_chronologically(tmp_path: Path) -> None:
    class SlowAsyncTransport(httpx.AsyncBaseTransport):
        def __init__(self) -> None:
            self.in_flight = 0
            self.max_concurrent = 0
            self.events: list[str] = []

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            self.in_flight += 1
            self.max_concurrent = max(self.max_concurrent, self.in_flight)
            try:
                body = json.loads(request.content.decode("utf-8"))
                await asyncio.sleep(0.01)
                self.events.append(str(body["event"]))
                return httpx.Response(200, json={"ok": True, "sentCount": 1, "failedCount": 0})
            finally:
                self.in_flight -= 1

    settings = _make_settings(tmp_path)
    transport = SlowAsyncTransport()
    notifier = TradeNotifier(settings, transport=transport, retry_delays=())

    notifier.emit({"event": "sltp_modified", "positionId": "p1"}, dedupe_key="sltp:p1:1")
    notifier.emit({"event": "position_closed", "positionId": "p1"}, dedupe_key="close:p1")
    await notifier.drain()

    assert transport.max_concurrent == 1
    assert transport.events == ["sltp_modified", "position_closed"]


async def _make_real_test_runtime(tmp_path: Path, exness_handler):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from app.exness.client import ExnessRestClient

    priv_key = Ed25519PrivateKey.generate()
    pem_secret = priv_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")

    key_file = tmp_path / "exn_api_key"
    sec_file = tmp_path / "exn_api_secret"
    acct_file = tmp_path / "exn_account_id"
    key_file.write_text("key-real-notif", encoding="utf-8")
    sec_file.write_text(pem_secret, encoding="utf-8")
    acct_file.write_text("998877", encoding="utf-8")

    settings = Settings.from_env(
        {
            "NYX_ENV": "test",
            "TRADING_DATA_DIR": str(tmp_path),
            "TRADING_DATABASE_URL": db_url(tmp_path),
            "NYX_TRADING_AI_BRIDGE_URL": "http://gateway:8091",
            "EXN_DISCOVERY_BASE_URL": "https://api.exness.com",
            "EXN_API_KEY_FILE": str(key_file),
            "EXN_API_SECRET_FILE": str(sec_file),
            "EXN_ACCOUNT_ID_FILE": str(acct_file),
        }
    )
    rt = SimRuntime(settings)
    captured: list[dict[str, object]] = []

    def wa_handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"ok": True, "sentCount": 1, "failedCount": 0})

    rt.notifier = TradeNotifier(
        settings,
        transport=httpx.MockTransport(wa_handler),
        retry_delays=(0.0,),
    )
    assert rt.real is not None
    await rt.real.rest.aclose()
    rest = ExnessRestClient(
        discovery_base_url="https://api.exness.com",
        api_key="key-real-notif",
        private_key=priv_key,
        account_id="998877",
        transport=httpx.MockTransport(exness_handler),
    )
    rest.access_point = "https://ap-test.exness.com"
    rest._account_settings = {"account_type": "standard", "currency": "USD"}
    rt.real._rest = rest
    return rt, captured


@pytest.mark.asyncio
async def test_real_nested_transaction_event_emits_position_closed_with_sl_plus(
    tmp_path: Path,
) -> None:
    from app.schemas.trading import TradingPosition

    broker_positions: list[dict[str, object]] = [
        {
            "position_id": "ex-pos-1",
            "instrument": "XAUUSD",
            "direction": "buy",
            "volume": "0.01",
            "open_price": "3650.20",
            "commission": "0",
            "swap": "0",
        }
    ]
    broker_orders: list[dict[str, object]] = [
        {
            "order_id": "ord-sltp-1",
            "order_type": "sltp",
            "position_id": "ex-pos-1",
            "stop_loss_price": "3653.50",
            "take_profit_price": None,
        }
    ]

    def exness_mock(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/snapshot"):
            return httpx.Response(
                200,
                json={
                    "account_state": {
                        "balance": "1003.30",
                        "equity": "1003.30",
                        "used_margin": "0",
                    },
                    "positions": broker_positions,
                    "orders": broker_orders,
                },
            )
        return httpx.Response(200, json={"items": []})

    rt, captured = await _make_real_test_runtime(tmp_path, exness_mock)
    assert rt.real is not None
    try:
        rt._known_real_positions["ex-pos-1"] = TradingPosition(
            id="ex-pos-1",
            mode="real",
            instrument="XAUUSD",
            side="buy",
            volume="0.01",
            openPrice="3650.20",
            currentPrice="3654.00",
            stopLoss="3653.50",
            takeProfit=None,
            floatingPnl="3.80",
            commission="0.00",
            swap="0.00",
            usedMargin="0.00",
            openedAt=utc_now(),
        )
        rt._real_positions_seeded = True

        # Order-fill transaction_event for an opening trade must NOT emit position_closed
        await rt._on_exness_event(
            {
                "event_type": "transaction_event",
                "status": "filled",
                "position_id": "ex-pos-1",
                "type": "open",
            }
        )
        await rt.notifier.drain()
        assert captured == []

        broker_positions.clear()
        broker_orders.clear()
        await rt._on_exness_event(
            {
                "event_type": "transaction_event",
                "payload": {
                    "operation_id": "op-close-1",
                    "status": "success",
                    "deal": {
                        "position_id": "ex-pos-1",
                        "type": "close",
                        "price": "3653.50",
                        "profit": "3.30",
                        "commission": "0.00",
                    },
                },
            }
        )
        await rt.notifier.drain()

        closed = [e for e in captured if e.get("event") == "position_closed"]
        assert len(closed) == 1
        assert closed[0]["positionId"] == "ex-pos-1"
        assert closed[0]["closeTrigger"] == "sl_plus"
        assert closed[0]["exitPrice"] == "3653.50"
        assert closed[0]["netPnl"] == "3.30"
    finally:
        await rt.real.rest.aclose()


@pytest.mark.asyncio
async def test_real_disappeared_position_fallback_emits_close_notification_with_autopilot_off(
    tmp_path: Path,
) -> None:
    broker_positions: list[dict[str, object]] = [
        {
            "position_id": "ex-pos-2",
            "instrument": "XAUUSD",
            "direction": "buy",
            "volume": "0.01",
            "open_price": "3650.20",
            "commission": "0",
            "swap": "0",
        }
    ]
    broker_orders: list[dict[str, object]] = [
        {
            "order_id": "ord-sltp-2",
            "order_type": "sltp",
            "position_id": "ex-pos-2",
            "stop_loss_price": "3653.50",
            "take_profit_price": None,
        }
    ]
    deals: list[dict[str, object]] = []
    balance = {"v": "1000.00"}

    def exness_mock(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/snapshot"):
            return httpx.Response(
                200,
                json={
                    "account_state": {
                        "balance": balance["v"],
                        "equity": balance["v"],
                        "used_margin": "0",
                    },
                    "positions": broker_positions,
                    "orders": broker_orders,
                },
            )
        if "/deals" in request.url.path or "/history" in request.url.path:
            return httpx.Response(200, json={"items": deals})
        return httpx.Response(200, json={})

    rt, captured = await _make_real_test_runtime(tmp_path, exness_mock)
    assert rt.real is not None
    assert rt.store.get_autopilot_config().enabled is False
    try:
        # Tick 1: seeds open position with SL+ = 3653.50
        await rt._on_tick(_tick("3654.00", "3654.20"))
        await rt.notifier.drain()
        assert captured == []

        # Broker closes at SL+ without emitting a WS position_event
        broker_positions.clear()
        broker_orders.clear()
        balance["v"] = "1003.30"
        deals.append(
            {
                "deal_id": "d-close-2",
                "position_id": "ex-pos-2",
                "type": "close",
                "instrument": "XAUUSD",
                "direction": "buy",
                "volume": "0.01",
                "price": "3653.50",
                "profit": "3.30",
                "commission": "0",
                "swap": "0",
                "event_time": utc_now().isoformat(),
            }
        )
        rt._last_real_position_poll_at = 0.0
        rt.real.invalidate_cache()
        await rt._on_tick(_tick("3653.40", "3653.60"))
        await rt.notifier.drain()

        closed = [e for e in captured if e.get("event") == "position_closed"]
        assert len(closed) == 1
        assert closed[0]["positionId"] == "ex-pos-2"
        assert closed[0]["closeTrigger"] == "sl_plus"
        assert closed[0]["exitPrice"] == "3653.50"
        assert closed[0]["netPnl"] == "3.30"
        assert closed[0]["balance"] == "1003.30"

        # Late duplicate WS position_event must NOT duplicate WhatsApp notification
        await rt._on_exness_event(
            {
                "event_type": "position_event",
                "position_id": "ex-pos-2",
                "state": "closed",
                "direction": "buy",
                "open_price": "3650.20",
                "close_price": "3653.50",
                "volume": "0.01",
                "profit": "3.30",
                "reason": "sl_triggered",
            }
        )
        await rt.notifier.drain()
        assert len([e for e in captured if e.get("event") == "position_closed"]) == 1
    finally:
        await rt.real.rest.aclose()


@pytest.mark.asyncio
async def test_real_disappeared_position_waits_for_delayed_history_then_emits_fallback(
    tmp_path: Path,
) -> None:
    from time import monotonic

    from app.schemas.trading import TradingPosition

    deals: list[dict[str, object]] = []

    def exness_mock(request: httpx.Request) -> httpx.Response:
        if "/deals" in request.url.path or "/history" in request.url.path:
            return httpx.Response(200, json={"items": deals})
        return httpx.Response(200, json={})

    rt, captured = await _make_real_test_runtime(tmp_path, exness_mock)
    assert rt.real is not None
    try:
        pos3 = TradingPosition(
            id="ex-pos-3",
            mode="real",
            instrument="XAUUSD",
            side="buy",
            volume="0.01",
            openPrice="3650.20",
            currentPrice="3646.00",
            stopLoss="3646.00",
            takeProfit="3660.00",
            floatingPnl="-4.20",
            commission="0.00",
            swap="0.00",
            usedMargin="0.00",
            openedAt=utc_now(),
        )
        await rt.observe_real_positions([pos3], _tick("3650.00", "3650.20"))
        # Poll 1: position gone, deals history lags behind (empty)
        await rt.observe_real_positions([], _tick("3645.90", "3646.10"))
        await rt.notifier.drain()
        assert captured == []

        # Poll 2: deal history becomes available -> emits accurately with netPnl and trigger=sl
        deals.append(
            {
                "deal_id": "d-close-3",
                "position_id": "ex-pos-3",
                "type": "close",
                "instrument": "XAUUSD",
                "direction": "buy",
                "volume": "0.01",
                "price": "3646.00",
                "profit": "-4.20",
                "commission": "0",
                "swap": "0",
                "event_time": utc_now().isoformat(),
            }
        )
        await rt.observe_real_positions([], _tick("3645.90", "3646.10"))
        await rt.notifier.drain()
        closed3 = [e for e in captured if e.get("positionId") == "ex-pos-3"]
        assert len(closed3) == 1
        assert closed3[0]["closeTrigger"] == "sl"
        assert closed3[0]["netPnl"] == "-4.20"

        # If history stays empty past 8s, emit quote-based fallback close alert
        pos4 = pos3.model_copy(update={"id": "ex-pos-4"})
        rt._missing_real_positions["ex-pos-4"] = (pos4, monotonic() - 9.0)
        await rt.observe_real_positions([], _tick("3645.90", "3646.10"))
        await rt.notifier.drain()
        closed4 = [e for e in captured if e.get("positionId") == "ex-pos-4"]
        assert len(closed4) == 1
        assert closed4[0]["closeTrigger"] == "sl"
        assert closed4[0]["exitPrice"] == "3645.90"
    finally:
        await rt.real.rest.aclose()


@pytest.mark.asyncio
async def test_real_sparse_ws_close_enriches_history_balance_and_defers_empty(
    tmp_path: Path,
) -> None:
    from app.schemas.trading import TradingPosition

    deals: list[dict[str, object]] = []
    balance = {"v": "68.89"}

    def exness_mock(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/snapshot"):
            return httpx.Response(
                200,
                json={
                    "account_state": {
                        "balance": balance["v"],
                        "equity": balance["v"],
                        "used_margin": "0",
                    },
                    "positions": [],
                    "orders": [],
                },
            )
        if "/deals" in request.url.path or "/history" in request.url.path:
            return httpx.Response(200, json={"items": deals})
        return httpx.Response(200, json={})

    rt, captured = await _make_real_test_runtime(tmp_path, exness_mock)
    assert rt.real is not None
    try:
        pos = TradingPosition(
            id="ex-pos-sparse-1",
            mode="real",
            instrument="BTCUSD",
            side="buy",
            volume="0.02",
            openPrice="49308.91",
            currentPrice="49800.00",
            stopLoss="49200.00",
            takeProfit="49869.19",
            floatingPnl="9.82",
            commission="0.00",
            swap="0.00",
            usedMargin="0.00",
            openedAt=utc_now(),
        )
        await rt.observe_real_positions([pos], _tick("49800.00", "49802.00"))

        # Broker closes at TP; deal history already has close details, while WS event is sparse
        deals.append(
            {
                "deal_id": "d-close-sparse-1",
                "position_id": "ex-pos-sparse-1",
                "type": "close",
                "instrument": "BTCUSD",
                "direction": "buy",
                "volume": "0.02",
                "open_price": "49308.91",
                "price": "49869.19",
                "profit": "11.21",
                "commission": "0",
                "swap": "0",
                "reason": "[tp]",
                "event_time": utc_now().isoformat(),
            }
        )
        await rt._on_exness_event(
            {
                "event_type": "position_event",
                "position_id": "ex-pos-sparse-1",
                "state": "closed",
                "close_price": "49869.19",
            }
        )
        await rt.notifier.drain()

        closed = [e for e in captured if e.get("positionId") == "ex-pos-sparse-1"]
        assert len(closed) == 1
        assert closed[0]["entryPrice"] == "49308.91"
        assert closed[0]["exitPrice"] == "49869.19"
        assert closed[0]["netPnl"] == "11.21"
        assert closed[0]["balance"] == "68.89"
        assert closed[0]["currency"] == "USD"
        assert closed[0]["closeTrigger"] == "tp"

        # Ultra-sparse WS close without profit/price/side while history is empty defers
        # to observe_real_positions rather than sending a blank WhatsApp message.
        deals.clear()
        await rt._on_exness_event(
            {
                "event_type": "position_event",
                "position_id": "ex-pos-deferred-2",
                "state": "closed",
            }
        )
        await rt.notifier.drain()
        assert [e for e in captured if e.get("positionId") == "ex-pos-deferred-2"] == []

        deals.extend(
            [
                {
                    "deal_id": "d-open-def-2",
                    "position_id": "ex-pos-deferred-2",
                    "type": "open",
                    "instrument": "BTCUSD",
                    "direction": "buy",
                    "volume": "0.01",
                    "price": "49000.00",
                    "profit": "0",
                    "commission": "0",
                    "swap": "0",
                    "event_time": utc_now().isoformat(),
                },
                {
                    "deal_id": "d-close-def-2",
                    "position_id": "ex-pos-deferred-2",
                    "type": "close",
                    "instrument": "BTCUSD",
                    "direction": "buy",
                    "volume": "0.01",
                    "price": "49500.00",
                    "profit": "5.00",
                    "commission": "0",
                    "swap": "0",
                    "reason": "[tp]",
                    "event_time": utc_now().isoformat(),
                },
            ]
        )
        await rt.observe_real_positions([], _tick("49500.00", "49502.00"))
        await rt.notifier.drain()
        deferred = [e for e in captured if e.get("positionId") == "ex-pos-deferred-2"]
        assert len(deferred) == 1
        assert deferred[0]["volume"] == "0.01"
        assert deferred[0]["entryPrice"] == "49000.00"
        assert deferred[0]["exitPrice"] == "49500.00"
        assert deferred[0]["netPnl"] == "5.00"
        assert deferred[0]["balance"] == "68.89"
        assert deferred[0]["closeTrigger"] == "tp"
    finally:
        await rt.real.rest.aclose()


@pytest.mark.asyncio
async def test_real_idr_account_without_rate_preserves_native_currency_and_sl_plus(
    tmp_path: Path,
) -> None:
    from app.schemas.trading import TradingPosition

    deals: list[dict[str, object]] = []
    balance = {"v": "1500000"}

    def exness_mock(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/snapshot"):
            return httpx.Response(
                200,
                json={
                    "account_state": {
                        "balance": balance["v"],
                        "equity": balance["v"],
                        "used_margin": "0",
                    },
                    "positions": [],
                    "orders": [],
                },
            )
        if "/deals" in request.url.path or "/history" in request.url.path:
            return httpx.Response(200, json={"items": deals})
        return httpx.Response(200, json={})

    rt, captured = await _make_real_test_runtime(tmp_path, exness_mock)
    assert rt.real is not None
    rt.real.rest._account_settings = {"account_type": "standard", "currency": "IDR"}
    try:
        pos_idr = TradingPosition(
            id="ex-pos-idr-1",
            mode="real",
            instrument="BTCUSD",
            side="buy",
            volume="0.01",
            openPrice="49308.91",
            currentPrice="49650.00",
            stopLoss="49600.00",
            takeProfit=None,
            floatingPnl="48500",
            commission="0",
            swap="0",
            usedMargin="0",
            openedAt=utc_now(),
        )
        await rt.observe_real_positions([pos_idr], _tick("49650.00", "49652.00"))

        balance["v"] = "1548500"
        deals.append(
            {
                "deal_id": "d-close-idr-1",
                "position_id": "ex-pos-idr-1",
                "type": "close",
                "instrument": "BTCUSD",
                "direction": "buy",
                "volume": "0.01",
                "open_price": "49308.91",
                "price": "49600.00",
                "profit": "48500",
                "commission": "0",
                "swap": "0",
                "reason": "[sl]",
                "event_time": utc_now().isoformat(),
            }
        )
        await rt.observe_real_positions([], _tick("49600.00", "49602.00"))
        await rt.notifier.drain()

        closed = [e for e in captured if e.get("positionId") == "ex-pos-idr-1"]
        assert len(closed) == 1
        assert closed[0]["currency"] == "IDR"
        assert closed[0]["netPnl"] == "48500.00"
        assert closed[0]["balance"] == "1548500.00"
        assert closed[0]["closeTrigger"] == "sl_plus"
    finally:
        await rt.real.rest.aclose()


@pytest.mark.asyncio
async def test_real_guarded_close_populates_net_pnl_and_post_close_balance(
    tmp_path: Path,
) -> None:
    broker_positions: list[dict[str, object]] = [
        {
            "position_id": "ex-pos-manual-1",
            "instrument": "BTCUSD",
            "direction": "buy",
            "volume": "0.02",
            "open_price": "49308.91",
            "profit": "11.21",
            "commission": "0",
            "swap": "0",
        }
    ]
    balance = {"v": "57.68"}

    def exness_mock(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/snapshot"):
            return httpx.Response(
                200,
                json={
                    "account_state": {
                        "balance": balance["v"],
                        "equity": balance["v"],
                        "used_margin": "0",
                    },
                    "positions": broker_positions,
                    "orders": [],
                },
            )
        if request.method == "DELETE" and "/positions/" in request.url.path:
            broker_positions.clear()
            balance["v"] = "68.89"
            return httpx.Response(200, json={"operation_id": "op-close-1", "status": "confirmed"})
        if "/deals" in request.url.path or "/history" in request.url.path:
            return httpx.Response(200, json={"items": []})
        return httpx.Response(200, json={})

    rt, captured = await _make_real_test_runtime(tmp_path, exness_mock)
    assert rt.real is not None
    try:
        btc_tick = TickSnapshot(
            instrument="BTCUSD",
            bid=Decimal("49869.19"),
            ask=Decimal("49870.19"),
            point_digits=2,
            source_timestamp=utc_now(),
            observed_at=utc_now(),
            source="exness_ws",
        )
        await rt.market_data.publish_tick(btc_tick)
        rt.origins.register("ex-pos-manual-1", "MANUAL", manual_ratchet_allowed=True)
        await rt.close_position_guarded(
            "ex-pos-manual-1",
            quote=btc_tick,
            source="ai_agent",
            reason="take_profit_early",
        )
        await rt.notifier.drain()

        closed = [e for e in captured if e.get("event") == "position_closed"]
        assert len(closed) == 1
        assert closed[0]["positionId"] == "ex-pos-manual-1"
        assert closed[0]["instrument"] == "BTCUSD"
        assert closed[0]["volume"] == "0.02"
        assert closed[0]["entryPrice"] == "49308.91"
        assert closed[0]["exitPrice"] == "49869.19"
        assert closed[0]["netPnl"] == "11.21"
        assert closed[0]["balance"] == "68.89"
        assert closed[0]["currency"] == "USD"
        assert closed[0]["closeTrigger"] == "ai_close"
    finally:
        await rt.real.rest.aclose()
