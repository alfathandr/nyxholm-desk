"""Tests for the single Always-On AI Autopilot lifecycle, AI-managed SL/TP, and safety belt."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.bot import autopilot_context
from app.config import Settings
from app.domain import TickSnapshot
from app.schemas.trading import (
    TradingAutopilotUpdateRequest,
    TradingCandle,
    TradingOpenPositionRequest,
    TradingPlaceOrderRequest,
)
from tests.pg import db_url
from tests.sim_broker import sim_app


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        env="test",
        log_level="warning",
        http_host="127.0.0.1",
        http_port=8090,
        data_dir=tmp_path,
        database_url=db_url(tmp_path),
        instrument="XAUUSD",
        exness_discovery_base_url="",
        exness_api_key="",
        exness_api_secret="",
        exness_account_id="",
        egress_proxy_url="",
        hermes_base_url="http://mock-hermes.local/v1",
        hermes_api_key="test-key",
        hermes_model="hermes-agent",
    )


def _tick(bid: str, spread: str = "0.20") -> TickSnapshot:
    now = datetime.now(UTC)
    b = Decimal(bid)
    return TickSnapshot(
        instrument="XAUUSD",
        bid=b,
        ask=b + Decimal(spread),
        point_digits=2,
        source_timestamp=now,
        observed_at=now,
        source="exness_ws",
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("generic_pending_rules")
async def test_pending_entry_reserves_market_entry_slot(tmp_path: Path):
    rt = sim_app(_settings(tmp_path), auto_connect_exness=False).state.runtime
    await rt.market_data.publish_tick(_tick("3500"))
    limits = rt.store.get_risk_limits().model_copy(
        update={"max_open_positions": 1, "allow_pending_orders": True}
    )
    rt.store.update_risk_limits(limits)
    placed, _ = await rt.place_order_guarded(
        TradingPlaceOrderRequest(
            orderType="limit", side="buy", volume="0.01", price="3499", stopLoss="3497.50"
        ),
        source="ai_agent",
    )
    assert placed.allowed
    decision, ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(side="buy", volume="0.01", stopLoss="3497"), source="ai_agent"
    )
    assert ack is None
    # AI entries count the resting pending entry as a risk slot (Slot Guard).
    assert any(reason.startswith("SLOT_LIMIT_REACHED") for reason in decision.reasons)


@pytest.mark.asyncio
async def test_autopilot_uses_only_closed_bars_for_structure(tmp_path: Path, monkeypatch):
    rt = sim_app(_settings(tmp_path), auto_connect_exness=False).state.runtime
    now = datetime(2026, 12, 1, 10, 5, tzinfo=UTC)
    timestamp = int(now.timestamp())

    async def candles(_rt, tf, _count):
        if tf != "M5":
            return []
        return [
            TradingCandle(time=timestamp - 300, open="2", high="2", low="1", close="1"),
            TradingCandle(time=timestamp, open="1", high="3", low="1", close="3"),
        ]

    monkeypatch.setattr(autopilot_context, "_candles", candles)
    monkeypatch.setattr(autopilot_context, "utc_now", lambda: now)
    ctx = await autopilot_context.build_context(
        rt,
        cfg=rt.store.get_autopilot_config(),
        tracks={},
        phase="active",
        wind_down_reason=None,
        effective_interval_seconds=60,
    )
    assert [c["t"] for c in ctx["recentCandles"]["M5"]] == [timestamp - 300]
    assert set(ctx["indicators"]) == {"M5"}
    assert ctx["indicators"]["M5"]["barsCount"] == 1
    assert Decimal(ctx["indicators"]["M5"]["lastClose"]) == 1
    assert ctx["recentCandles"]["H1"] == []


@pytest.mark.asyncio
async def test_autopilot_full_ai_discretion_open_be_sl_plus_remove_tp_and_close(tmp_path: Path):
    """AI opens BUY, moves SL to BE, raises SL+, removes TP to let profit run, then closes."""
    app = sim_app(_settings(tmp_path), auto_connect_exness=False)
    rt = app.state.runtime
    await rt.market_data.publish_tick(_tick("3500.00"))
    # The tick Ratchet is on by default; switch it off so every SL move here is the AI's own.
    await rt.autopilot.start(TradingAutopilotUpdateRequest(fastProfitGuard=False))

    captured_ctx: list[dict] = []

    async def fake_ai(_sys: str, user_payload: str) -> tuple[str, str]:
        marker = "LIVE_XAUUSD_TELEMETRY_JSON:\n"
        ctx = json.loads(user_payload.split(marker, 1)[1])
        captured_ctx.append(ctx)
        step = len(captured_ctx)

        if step == 1:
            return "mock", json.dumps(
                {
                    "analysis": "- **Kondisi Pasar:** M1/M5/M15 bullish.\n- **Keputusan:** BUY.",
                    "strategy": "scalping",
                    "actions": [
                        {
                            "action": "open_position",
                            "side": "buy",
                            "volume": "0.01",
                            "stopLoss": "3498.50",
                            "takeProfit": "3503.00",
                            "reason": "M1 breakout",
                        }
                    ],
                }
            )
        pos_id = ctx["openPositions"][0]["id"]
        if step == 2:
            # AI decides on its own to move SL to BE
            return "mock", json.dumps(
                {
                    "analysis": "Harga naik, geser SL ke BE.",
                    "strategy": "manage_only",
                    "actions": [
                        {
                            "action": "modify_sltp",
                            "positionId": pos_id,
                            "stopLoss": "3500.30",
                            "reason": "BE aman",
                        }
                    ],
                }
            )
        if step == 3:
            # AI raises SL+ and removes TP to let profit run
            return "mock", json.dumps(
                {
                    "analysis": "Momentum kuat, naikkan SL+ dan cabut TP.",
                    "strategy": "manage_only",
                    "actions": [
                        {
                            "action": "modify_sltp",
                            "positionId": pos_id,
                            "stopLoss": "3502.50",
                            "reason": "SL+ kunci profit",
                        },
                        {
                            "action": "remove_tp",
                            "positionId": pos_id,
                            "reason": "tren kuat lanjut",
                        },
                    ],
                }
            )
        return "mock", json.dumps(
            {
                "analysis": "Momentum habis, tutup posisi.",
                "strategy": "manage_only",
                "actions": [{"action": "close_position", "positionId": pos_id, "reason": "exit"}],
            }
        )

    rt.autopilot.set_decision_fn(fake_ai)

    # 1. Open BUY
    await rt.autopilot.run_cycle_once()
    assert "M1" in captured_ctx[0]["recentCandles"]
    assert "M5" in captured_ctx[0]["recentCandles"]
    assert "M15" in captured_ctx[0]["recentCandles"]
    assert len(await rt.active_adapter().list_positions(rt.market_data.latest_tick)) == 1

    # 2. Price rises -> the AI requests BE and the fee buffer raises the stop to BE+.
    await rt.market_data.publish_tick(_tick("3502.00"))
    await rt.autopilot.run_cycle_once()
    pos2 = (await rt.active_adapter().list_positions(rt.market_data.latest_tick))[0]
    assert pos2.stop_loss == "3500.35"
    assert pos2.take_profit == "3503.00"

    # 3. Price nears TP (3502.70 < 3503.00) -> AI raises SL+ and removes TP
    await rt.market_data.publish_tick(_tick("3502.70"))
    await rt.autopilot.run_cycle_once()
    pos3 = (await rt.active_adapter().list_positions(rt.market_data.latest_tick))[0]
    assert pos3.stop_loss == "3502.50"
    assert pos3.take_profit is None
    # MFE/peak profit and SL/TP history were tracked in context
    assert captured_ctx[2]["openPositions"][0]["peakProfitUsd"] >= 2.0
    assert len(captured_ctx[2]["openPositions"][0]["recentSlTpChanges"]) >= 1

    # 3b. Price breaks past old TP (3504.00) and position stays open because TP was removed
    await rt.market_data.publish_tick(_tick("3504.00"))
    assert len(await rt.active_adapter().list_positions(rt.market_data.latest_tick)) == 1

    # 4. Close position
    await rt.autopilot.run_cycle_once()
    assert len(await rt.active_adapter().list_positions(rt.market_data.latest_tick)) == 0


@pytest.mark.asyncio
async def test_user_off_enters_winding_down_and_stops_when_positions_finish(tmp_path: Path):
    """Pressing OFF with open positions keeps Autopilot managing them until all close."""
    app = sim_app(_settings(tmp_path), auto_connect_exness=False)
    rt = app.state.runtime
    await rt.market_data.publish_tick(_tick("3500.00"))
    await rt.autopilot.start()

    # Open 1 position manually / via AI
    async def open_fn(_s: str, _u: str) -> tuple[str, str]:
        return "mock", json.dumps(
            {
                "analysis": "BUY",
                "actions": [
                    {
                        "action": "open_position",
                        "side": "buy",
                        "volume": "0.01",
                        "stopLoss": "3498.50",
                    }
                ],
            }
        )

    rt.autopilot.set_decision_fn(open_fn)
    await rt.autopilot.run_cycle_once()
    assert len(await rt.active_adapter().list_positions(rt.market_data.latest_tick)) == 1

    # User presses OFF -> enters winding_down, stays enabled while position is open
    st = await rt.autopilot.stop(reason="user_off")
    assert st.phase == "winding_down"
    assert st.wind_down_reason == "user_off"
    assert st.config.enabled is True

    # During winding_down, new open_position from AI is skipped, modify/close still allowed
    async def wind_fn(_s: str, u: str) -> tuple[str, str]:
        ctx = json.loads(u.split("LIVE_XAUUSD_TELEMETRY_JSON:\n", 1)[1])
        pos_id = ctx["openPositions"][0]["id"]
        return "mock", json.dumps(
            {
                "analysis": "Tutup posisi saat wind-down.",
                "actions": [
                    {
                        "action": "open_position",
                        "side": "sell",
                        "volume": "0.01",
                        "stopLoss": "3505.00",
                    },
                    {"action": "close_position", "positionId": pos_id},
                ],
            }
        )

    rt.autopilot.set_decision_fn(wind_fn)
    log = await rt.autopilot.run_cycle_once()
    assert log is not None
    assert any("dilewati" in r for r in log.receipts)
    assert len(await rt.active_adapter().list_positions(rt.market_data.latest_tick)) == 0

    # Once all positions finish, Autopilot automatically transitions to OFF
    final_state = rt.autopilot.get_state()
    assert final_state.phase == "off"
    assert final_state.config.enabled is False


@pytest.mark.asyncio
async def test_daily_loss_limit_triggers_reanalysis_wind_down(tmp_path: Path):
    """Hitting $2 daily loss enters daily_loss_limit wind-down so AI re-analyses open positions."""
    app = sim_app(_settings(tmp_path), auto_connect_exness=False)
    rt = app.state.runtime
    await rt.market_data.publish_tick(_tick("3500.00"))
    await rt.autopilot.start()

    # A pre-existing manual trade can still move the account beyond its daily limit.
    decision, ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(side="buy", volume="0.01", stopLoss="3495.00")
    )
    assert decision.allowed and ack is not None
    # AI may only close this manual position because the owner granted Python protection.
    assert rt.origins.set_manual_ratchet_allowed(str(ack.position_id), True)

    # Price drops -$2.50 -> daily loss $2.70 >= $2.00 limit
    await rt.market_data.publish_tick(_tick("3497.50"))
    st = rt.autopilot.get_state()
    assert st.phase == "winding_down"
    assert st.wind_down_reason == "daily_loss_limit"
    assert st.daily_loss_limit_reached is True

    # AI re-analyses and decides reversal potential is weak -> closes position -> auto OFF
    async def close_fn(_s: str, u: str) -> tuple[str, str]:
        ctx = json.loads(u.split("LIVE_XAUUSD_TELEMETRY_JSON:\n", 1)[1])
        assert ctx["windDownReason"] == "daily_loss_limit"
        pos_id = ctx["openPositions"][0]["id"]
        return "mock", json.dumps(
            {
                "analysis": "Potensi balik arah lemah, tutup posisi.",
                "actions": [{"action": "close_position", "positionId": pos_id}],
            }
        )

    rt.autopilot.set_decision_fn(close_fn)
    await rt.autopilot.run_cycle_once()
    assert rt.autopilot.get_state().phase == "off"
    assert rt.autopilot.get_state().config.enabled is False


@pytest.mark.asyncio
async def test_public_actions_resets_and_three_digit_spread(tmp_path: Path):
    rt = sim_app(_settings(tmp_path), auto_connect_exness=False).state.runtime
    tick = TickSnapshot(
        instrument="XAUUSD", bid=Decimal("3500.000"), ask=Decimal("3500.200"),
        point_digits=3, source_timestamp=datetime.now(UTC), observed_at=datetime.now(UTC),
        source="exness_ws",
    )
    await rt.market_data.publish_tick(tick)
    blocked, _ = await rt.open_position_guarded(
        TradingOpenPositionRequest(side="buy", volume="0.01", stopLoss="3494"),
        source="ai_agent",
    )
    assert any(reason.startswith("ENTRY_STOP_RISK_EXCEEDS_BUDGET") for reason in blocked.reasons)
    await rt.autopilot.start()

    async def decide(_system: str, _user: str) -> tuple[str, str]:
        return "mock", json.dumps({
            "analysis": "BUY saat pantulan.",
            "actions": [{
                "action": "open_position", "side": "buy", "volume": "0.01",
                "stopLoss": "3499.00", "takeProfit": "3502.50",
            }],
        })

    rt.autopilot.set_decision_fn(decide)
    log = await rt.autopilot.run_cycle_once()
    assert log is not None
    public = rt.chart_activity.snapshot("real", "XAUUSD", [])
    assert [item.kind for item in public.actions] == ["open"]
    assert public.chat_actions[log.cycle_number] == public.actions
    deal = (await rt.active_adapter().list_history()).items[0]
    assert Decimal(deal.spread_usd) == Decimal("0.20")
    assert Decimal(deal.spread_points) == Decimal("200")

    assert "ledger" in rt.store.reset_view("real", "ledger")
    public = rt.chart_activity.snapshot("real", "XAUUSD", [])
    assert not public.actions
    assert public.chat_actions[log.cycle_number]
    rt.store.reset_view("real", "chat")
    assert not rt.chart_activity.snapshot("real", "XAUUSD", []).decisions
    assert set(rt.store.get_view_resets("real")) == {"chat", "ledger"}
    assert (await rt.active_adapter().list_history()).items[0].id == deal.id
    updated = TickSnapshot(
        instrument="XAUUSD", bid=Decimal("3501.000"), ask=Decimal("3501.200"),
        point_digits=3, source_timestamp=datetime.now(UTC), observed_at=datetime.now(UTC),
        source="exness_ws",
    )
    await rt.market_data.publish_tick(updated)
    assert deal.position_id is not None
    await rt.close_position_guarded(deal.position_id, quote=updated)
    close = (await rt.active_adapter().list_history()).items[0]
    assert Decimal(close.spread_usd) == Decimal("0.20")
    assert Decimal(close.net_pnl) == Decimal("0.80")
    await rt.autopilot.stop()


def test_autopilot_rest_api_and_safety_belt_lot_cap(tmp_path: Path):
    app = sim_app(_settings(tmp_path), auto_connect_exness=False)
    rt = app.state.runtime
    with TestClient(app) as client:
        st = client.get("/v1/trading/autopilot/state")
        assert st.status_code == 200
        assert st.json()["phase"] == "off"

        # Legacy bot/proposal endpoints are gone
        assert client.get("/v1/trading/bot/state").status_code == 404
        assert client.get("/v1/trading/proposals").status_code == 404

        started = client.post("/v1/trading/autopilot/start", json={"intervalSeconds": 60})
        assert started.status_code == 200
        assert started.json()["phase"] == "active"
        assert started.json()["config"]["enabled"] is True

        # Persists across restart
        app2 = sim_app(_settings(tmp_path), auto_connect_exness=False)
        assert app2.state.runtime.autopilot.get_state().phase == "active"

        # Safety belt rejects lot > 0.01 even if AI emits 0.50
        import asyncio

        asyncio.run(rt.market_data.publish_tick(_tick("3500.00")))

        async def bad_lot(_s: str, _u: str) -> tuple[str, str]:
            return "mock", json.dumps(
                {
                    "analysis": "Coba lot 0.50",
                    "actions": [
                        {
                            "action": "open_position",
                            "side": "buy",
                            "volume": "0.50",
                            "stopLoss": "3498.50",
                        }
                    ],
                }
            )

        rt.autopilot.set_decision_fn(bad_lot)
        ran = client.post("/v1/trading/autopilot/run-now")
        assert ran.status_code == 200
        # Python sizing owns the lot size: the AI's 0.50 is replaced by the bucket-sized lot.
        receipts = "\n".join(ran.json()["recentLogs"][0]["receipts"])
        assert "Sizing menetapkan 0.01 lot" in receipts
        positions = asyncio.run(rt.active_adapter().list_positions(rt.market_data.latest_tick))
        assert [p.volume for p in positions] == ["0.01"]


def test_public_chart_switch_persists_and_requires_boolean(tmp_path: Path):
    settings = _settings(tmp_path)
    endpoint = "/v1/trading/autopilot/public-chart"
    with TestClient(sim_app(settings, auto_connect_exness=False)) as client:
        assert client.get(endpoint).json() == {"enabled": True}
        assert client.put(endpoint, json={"enabled": "false"}).status_code == 422
        assert client.put(endpoint, json={"enabled": False}).json() == {"enabled": False}

    with TestClient(sim_app(settings, auto_connect_exness=False)) as client:
        assert client.get(endpoint).json() == {"enabled": False}
        assert client.put(endpoint, json={"enabled": True}).json() == {"enabled": True}


@pytest.mark.asyncio
@pytest.mark.usefixtures("generic_pending_rules")
async def test_stop_and_daily_loss_wind_down_cancel_resting_pending_orders(tmp_path: Path):
    from app.bot.autopilot import URGENT_TRIGGER_COOLDOWN_SECONDS
    from app.instruments import get_instrument_profile

    # Urgent move threshold comes from the instrument profile, not a module literal.
    assert get_instrument_profile("XAUUSD").urgent_price_move == Decimal("1.20")
    assert URGENT_TRIGGER_COOLDOWN_SECONDS == 15

    app = sim_app(_settings(tmp_path), auto_connect_exness=False)
    rt = app.state.runtime
    rt.store.update_risk_limits(
        rt.store.get_risk_limits().model_copy(
            update={
                "max_open_positions": 3,
                "max_total_lots": "0.03",
                "max_daily_loss_usd": "2.00",
                "allow_pending_orders": True,
            }
        )
    )
    await rt.market_data.publish_tick(_tick("3500.00"))
    await rt.autopilot.start()

    # 1. Place a resting [AutoLimit] order while flat, then stop() -> must cancel it
    d_ord1, ack_ord1 = await rt.place_order_guarded(
        TradingPlaceOrderRequest(
            orderType="limit",
            side="buy",
            volume="0.01",
            price="3498.00",
            stopLoss="3496.80",
            comment="[AutoLimit]",
        ),
        source="ai_agent",
    )
    assert d_ord1.allowed and ack_ord1 is not None
    await rt.autopilot.stop(reason="user_off")
    orders_after_stop = await rt.active_adapter().list_orders()
    assert not any(
        o.order_type in ("limit", "stop") and o.state in ("placed", "pending_new")
        for o in orders_after_stop
    )

    # 2. Restart, open 1 position + 1 resting limit, then hit daily_loss_limit -> cancels limit
    await rt.autopilot.start()
    d_ord2, ack_ord2 = await rt.place_order_guarded(
        TradingPlaceOrderRequest(
            orderType="limit",
            side="buy",
            volume="0.01",
            price="3496.00",
            stopLoss="3494.80",
            comment="[AutoLimit]",
        ),
        source="ai_agent",
    )
    assert d_ord2.allowed and ack_ord2 is not None
    d_pos, ack_pos = await rt.open_position_guarded(
        TradingOpenPositionRequest(side="buy", volume="0.01", stopLoss="3495.00"),
    )
    assert d_pos.allowed and ack_pos is not None
    # The user's own limit order is not the Autopilot's to cancel.
    d_man, ack_man = await rt.place_order_guarded(
        TradingPlaceOrderRequest(orderType="limit", side="buy", volume="0.01", price="3490.00"),
        source="manual",
    )
    assert d_man.allowed and ack_man is not None

    # Drop price -$2.50 -> triggers daily_loss_limit wind-down and cancels resting limit
    await rt.market_data.publish_tick(_tick("3497.50"))
    st = rt.autopilot.get_state()
    assert st.phase == "winding_down"
    assert st.wind_down_reason == "daily_loss_limit"
    orders_after_dl = await rt.active_adapter().list_orders()
    assert [
        o.id
        for o in orders_after_dl
        if o.order_type in ("limit", "stop") and o.state in ("placed", "pending_new")
    ] == [ack_man.order_id]


def test_autopilot_config_accepts_long_preset_strategy_prompt(tmp_path: Path):
    settings = _settings(tmp_path)
    long_prompt = "XAU/USD Pro Liquidity + Volume + Runner " + ("A" * 2600)
    with TestClient(sim_app(settings, auto_connect_exness=False)) as client:
        res = client.put(
            "/v1/trading/autopilot/config",
            json={"intervalSeconds": 300, "strategyPrompt": long_prompt},
        )
        assert res.status_code == 200
        assert res.json()["config"]["strategyPrompt"] == long_prompt
        assert res.json()["config"]["intervalSeconds"] == 300


def test_copy_session_log_pages_include_only_selected_session(tmp_path: Path):
    app = sim_app(_settings(tmp_path), auto_connect_exness=False)
    store = app.state.runtime.store
    session = store.start_autopilot_session("real")
    other = store.start_autopilot_session("real")

    def record(owner: str, index: int):
        store.record_autopilot_cycle(
            mode="real", provider_label="test", status="ok", price_bid=None, price_ask=None,
            analysis=f"Cycle {index} " + "a" * 2400, actions=[{"action": "hold"}],
            receipts=["result"], session_id=owner,
        )

    for index in range(62):
        record(session, index)
    record(other, 100)
    with TestClient(app) as client:
        endpoint = "/v1/trading/autopilot/audit/session-logs"
        first = client.get(endpoint, params={"sessionId": session}).json()
        assert first["session"]["id"] == session
        assert len(first["logs"]) == 50
        assert len(first["logs"][0]["analysis"]) > 2400
        record(session, 62)
        page = client.get(endpoint, params={
            "sessionId": session, "after": first["nextAfter"], "through": first["through"],
        }).json()
        assert len(page["logs"]) == 12
        assert page["nextAfter"] is None
        assert all(log["sessionId"] == session for log in first["logs"] + page["logs"])
        assert page["logs"][-1]["analysis"].startswith("Cycle 61 ")
        assert page["logs"][-1]["receipts"] == ["result"]
        assert client.get(endpoint, params={"sessionId": "missing"}).status_code == 404
