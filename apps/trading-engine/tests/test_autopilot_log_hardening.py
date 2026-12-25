"""Regression tests covering autopilot trading log hardening and efficiency fixes."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.ai.client import AIInvokeError, invoke_ai_detailed
from app.bot.autopilot_context import build_context, reconcile_analysis_with_live_positions
from app.config import Settings
from app.domain import TickSnapshot
from app.ledger.store import TradingStore
from app.main import create_app
from app.market_data.gateway import _Bar
from app.risk.guard import RiskDecision
from app.schemas.trading import (
    TradingDemoProfileUpdate,
    TradingModifyOrderRequest,
    TradingOpenPositionRequest,
    TradingOperationAck,
    TradingOrder,
    TradingPlaceOrderRequest,
)


def _settings(tmp_path: Path, *, instrument: str = "BTCUSD") -> Settings:
    return Settings(
        env="test",
        log_level="INFO",
        http_host="127.0.0.1",
        http_port=8091,
        data_dir=tmp_path,
        instrument=instrument,
        exness_discovery_base_url="https://api.example.com",
        exness_api_key="",
        exness_api_secret="",
        exness_account_id="",
        egress_proxy_url="",
        hermes_base_url="",
        hermes_api_key="",
        hermes_model="",
    )


def _tick(
    bid: str,
    ask: str | None = None,
    *,
    spread: str = "6.40",
    instrument: str = "BTCUSD",
    ts: datetime | None = None,
) -> TickSnapshot:
    now = ts or datetime.now(UTC)
    bid_d = Decimal(bid)
    ask_d = Decimal(ask) if ask is not None else (bid_d + Decimal(spread))
    return TickSnapshot(
        instrument=instrument,
        bid=bid_d,
        ask=ask_d,
        point_digits=2,
        source_timestamp=now,
        observed_at=now,
        source="exness_ws",
    )


async def _setup_btcusd_runtime(tmp_path: Path):
    app = create_app(_settings(tmp_path, instrument="BTCUSD"), auto_connect_exness=False)
    rt = app.state.runtime
    await rt.set_instrument("BTCUSD")
    rt.demo.update_profile(
        TradingDemoProfileUpdate(
            initialBalance="1000.00",
            accountType="standard",
            currency="USD",
            leverage=2000,
            swapFree=True,
        )
    )
    limits = rt.store.get_risk_limits()
    rt.store.update_risk_limits(
        limits.model_copy(
            update={
                "max_open_positions": 2,
                "max_daily_loss_usd": "50.00",
                "allow_pending_orders": True,
                "ratchet_profile": "USD",  # money curve under test
            }
        )
    )
    return rt


def _seed_m5_bars(rt, *, count: int = 20, base_close: float = 48200.0, range_usd: float = 200.0):
    now_ts = int(datetime.now(UTC).timestamp())
    end_bucket = ((now_ts // 300) - 2) * 300
    ring = rt.market_data._bars["M5"]
    ring.clear()
    for i in range(count):
        b_ts = end_bucket - (count - 1 - i) * 300
        mid = Decimal(f"{base_close:.2f}")
        half = Decimal(f"{range_usd / 2:.2f}")
        ring.append(
            _Bar(
                bucket=b_ts,
                open=mid - Decimal("10.00"),
                high=mid + half,
                low=mid - half,
                close=mid + Decimal("10.00"),
                ticks=10,
            )
        )


@pytest.mark.asyncio
async def test_deep_pullback_limit_survival_reap_threshold_and_feedback(tmp_path: Path):
    rt = await _setup_btcusd_runtime(tmp_path)

    # 1a. BUY LIMIT @ 48210, TP 48620 placed when live bid=48434.62 (past naive 50% = 48415)
    # Remaining run threshold = 48434.62 + 0.5*(48620 - 48434.62) = 48527.31
    await rt.market_data.publish_tick(_tick("48434.62", "48441.02"))
    await rt.autopilot.start()

    d_buy, ack_buy = await rt.place_order_guarded(
        TradingPlaceOrderRequest(
            instrument="BTCUSD",
            orderType="limit",
            side="buy",
            volume="0.01",
            price="48210.00",
            stopLoss="48005.00",
            takeProfit="48620.00",
        ),
        source="autopilot",
    )
    assert d_buy.allowed and ack_buy is not None and ack_buy.order_id is not None

    for surviving_bid in ("48434.62", "48414.38", "48520.00"):
        await rt.market_data.publish_tick(_tick(surviving_bid))
        orders = await rt.demo.list_orders()
        assert len(orders) == 1, f"BUY limit falsely reaped at {surviving_bid}"

    await rt.market_data.publish_tick(_tick("48527.31"))
    assert await rt.demo.list_orders() == []
    assert any(
        "target_run_50pct" in fb and ack_buy.order_id in fb
        for fb in rt.autopilot._last_action_feedback
    )

    # 1b. Symmetric SELL LIMIT deep pullback: SELL @ 48600, TP 48200 (naive 48400),
    # placed at ask=48355 -> effective threshold = 48355 - 0.5*(48355 - 48200) = 48277.50
    rt.autopilot._last_action_feedback.clear()
    await rt.market_data.publish_tick(_tick("48348.60", "48355.00"))
    d_sell, ack_sell = await rt.place_order_guarded(
        TradingPlaceOrderRequest(
            instrument="BTCUSD",
            orderType="limit",
            side="sell",
            volume="0.01",
            price="48600.00",
            stopLoss="48800.00",
            takeProfit="48200.00",
        ),
        source="autopilot",
    )
    assert d_sell.allowed and ack_sell is not None and ack_sell.order_id is not None

    await rt.market_data.publish_tick(_tick("48272.00", "48280.00"))
    assert len(await rt.demo.list_orders()) == 1
    await rt.market_data.publish_tick(_tick("48271.10", "48277.50"))
    assert await rt.demo.list_orders() == []
    assert any(
        "target_run_50pct" in fb and ack_sell.order_id in fb
        for fb in rt.autopilot._last_action_feedback
    )

    # 1c. Real-mode _reap_stale_pending_orders also populates _last_action_feedback
    rt.autopilot._last_action_feedback.clear()
    real_ord = TradingOrder(
        id="real-ord-1",
        mode="real",
        instrument="BTCUSD",
        side="buy",
        orderType="limit",
        state="placed",
        volume="0.01",
        price="48210.00",
        stopLoss="48005.00",
        takeProfit="48620.00",
        createdAt=datetime.now(UTC),
    )
    rt.autopilot.capture_pending_order_context(
        order_id="real-ord-1",
        side="buy",
        price="48210.00",
        stop_loss="48005.00",
        take_profit="48620.00",
        placed_price="48434.62",
    )
    rt.autopilot._last_pending_reap_at = 0.0
    fake_adapter = SimpleNamespace(
        mode="real",
        list_orders=AsyncMock(return_value=[real_ord]),
    )
    rt.active_adapter = lambda: fake_adapter  # type: ignore[method-assign]
    rt.cancel_order_guarded = AsyncMock(  # type: ignore[method-assign]
        return_value=(
            RiskDecision(allowed=True),
            TradingOperationAck(
                operationId="op-reap",
                status="confirmed",
                mode="real",
                orderId="real-ord-1",
            ),
        )
    )
    cfg = rt.store.get_autopilot_config()
    reaped_below = await rt.autopilot._reap_stale_pending_orders(_tick("48520.00"), cfg)
    assert reaped_below == []
    rt.autopilot._last_pending_reap_at = 0.0
    reaped_hit = await rt.autopilot._reap_stale_pending_orders(_tick("48527.31"), cfg)
    assert reaped_hit == ["reap:real-ord-1:target_run_50pct"]
    assert any(
        "real-ord-1" in fb and "target_run_50pct" in fb
        for fb in rt.autopilot._last_action_feedback
    )


def test_active_guard_interval_default_and_migration(tmp_path: Path):
    fresh_db = tmp_path / "fresh.db"
    fresh_store = TradingStore(fresh_db)
    assert fresh_store.get_autopilot_config().active_position_interval_seconds == 180

    mig_db = tmp_path / "legacy15.db"
    TradingStore(mig_db)
    with sqlite3.connect(mig_db) as conn:
        conn.execute(
            "UPDATE autopilot_config SET active_position_interval_seconds = 15 WHERE id = 1"
        )
        conn.execute(
            "DELETE FROM schema_migrations WHERE name = 'autopilot_stable_active_guard_v1'"
        )
        conn.commit()
    reopened = TradingStore(mig_db)
    assert reopened.get_autopilot_config().active_position_interval_seconds == 180

    custom_db = tmp_path / "custom60.db"
    TradingStore(custom_db)
    with sqlite3.connect(custom_db) as conn:
        conn.execute(
            "UPDATE autopilot_config SET active_position_interval_seconds = 60 WHERE id = 1"
        )
        conn.execute(
            "DELETE FROM schema_migrations WHERE name = 'autopilot_stable_active_guard_v1'"
        )
        conn.commit()
    reopened_custom = TradingStore(custom_db)
    assert reopened_custom.get_autopilot_config().active_position_interval_seconds == 60


@pytest.mark.asyncio
async def test_urgent_wakeup_filters_protected_positions_and_fast_guard_redundancies(
    tmp_path: Path,
):
    rt = await _setup_btcusd_runtime(tmp_path)
    await rt.market_data.publish_tick(_tick("48200.00"))
    await rt.autopilot.start()

    # Open position WITH stopLoss -> on_tick must NOT wake urgently for "new position"
    d, ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="BTCUSD",
            side="buy",
            volume="0.01",
            stopLoss="48000.00",
            takeProfit="48600.00",
        ),
        source="autopilot",
    )
    assert d.allowed and ack is not None
    await rt.autopilot.on_tick(_tick("48201.00"))
    assert rt.autopilot._pending_urgent_reason is None

    # Second position WITHOUT stopLoss (simulated external open) -> MUST wake urgently
    pos1 = (await rt.demo.list_positions(_tick("48201.00")))[0]
    ext_no_sl = pos1.model_copy(update={"id": "ext-no-sl", "stop_loss": None})
    orig_list_positions = rt.demo.list_positions
    rt.demo.list_positions = AsyncMock(return_value=[pos1, ext_no_sl])  # type: ignore[method-assign]
    try:
        await rt.autopilot.on_tick(_tick("48203.00"))
    finally:
        rt.demo.list_positions = orig_list_positions  # type: ignore[method-assign]
    assert rt.autopilot._pending_urgent_reason is not None
    assert "tanpa SL" in rt.autopilot._pending_urgent_reason

    # Test _check_urgent_position_wakeup with fast_profit_guard=True directly
    rt.autopilot._pending_urgent_reason = None
    rt.autopilot._last_urgent_wake_at = None
    rt.autopilot.position_tracks.clear()
    rt.autopilot._last_cycle_price = Decimal("48200.00")
    pos = (await rt.demo.list_positions(_tick("48200.00")))[0]
    rate = Decimal("1")

    # Near SL (<= urgent_sl_tp_proximity $40) suppressed when fast_profit_guard=True
    near_sl_pos = pos.model_copy(update={"floating_pnl": "-1.70"})
    await rt.autopilot._check_urgent_position_wakeup(
        _tick("48030.00"), [near_sl_pos], rate, fast_profit_guard=True
    )
    assert rt.autopilot._pending_urgent_reason is None

    # Near TP (<= urgent_sl_tp_proximity $40) suppressed when fast_profit_guard=True
    rt.autopilot._last_cycle_price = Decimal("48550.00")
    near_tp_pos = pos.model_copy(update={"floating_pnl": "1.50"})
    await rt.autopilot._check_urgent_position_wakeup(
        _tick("48570.00"), [near_tp_pos], rate, fast_profit_guard=True
    )
    assert rt.autopilot._pending_urgent_reason is None
    rt.autopilot._last_cycle_price = Decimal("48200.00")

    # $1.00 & $1.80 milestones suppressed when fast_profit_guard=True
    p_100 = pos.model_copy(update={"floating_pnl": "1.20"})
    await rt.autopilot._check_urgent_position_wakeup(
        _tick("48320.00"), [p_100], rate, fast_profit_guard=True
    )
    assert rt.autopilot._pending_urgent_reason is None

    p_180 = pos.model_copy(update={"floating_pnl": "1.85"})
    await rt.autopilot._check_urgent_position_wakeup(
        _tick("48385.00"), [p_180], rate, fast_profit_guard=True
    )
    assert rt.autopilot._pending_urgent_reason is None

    # $2.40 (cabut TP runner) still wakes!
    p_240 = pos.model_copy(update={"floating_pnl": "2.45"})
    await rt.autopilot._check_urgent_position_wakeup(
        _tick("48445.00"), [p_240], rate, fast_profit_guard=True
    )
    assert rt.autopilot._pending_urgent_reason is not None
    assert "cabut TP runner" in rt.autopilot._pending_urgent_reason

    # Price move threshold scales to 2.5 * fib_unit ($250 for BTCUSD) when fast_profit_guard=True
    rt.autopilot._pending_urgent_reason = None
    rt.autopilot._last_urgent_wake_at = None
    p_flat = pos.model_copy(update={"floating_pnl": "0.50"})
    await rt.autopilot._check_urgent_position_wakeup(
        _tick("48350.00"), [p_flat], rate, fast_profit_guard=True  # $150 < $250
    )
    assert rt.autopilot._pending_urgent_reason is None

    await rt.autopilot._check_urgent_position_wakeup(
        _tick("48455.00"), [p_flat], rate, fast_profit_guard=True  # $255 >= $250
    )
    assert rt.autopilot._pending_urgent_reason is not None
    assert "Pergerakan cepat" in rt.autopilot._pending_urgent_reason


@pytest.mark.asyncio
async def test_ghost_position_skip_and_fast_guard_sl_race(tmp_path: Path):
    rt = await _setup_btcusd_runtime(tmp_path)
    await rt.market_data.publish_tick(_tick("48200.00"))

    # 4a. Ghost position skip when position closes while AI is thinking
    d1, ack1 = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="BTCUSD",
            side="buy",
            volume="0.01",
            stopLoss="48000.00",
            takeProfit="48600.00",
        ),
        source="autopilot",
    )
    assert d1.allowed and ack1 is not None and ack1.position_id is not None
    pos1_id = ack1.position_id

    async def ai_ghost(_sys: str, _usr: str) -> tuple[str, str]:
        await rt.close_position_guarded(
            pos1_id,
            quote=_tick("48200.00"),
            source="manual",
            reason="hit SL externally",
        )
        return "mock", json.dumps(
            {
                "analysis": "**STATUS:** Mengawal posisi aktif.",
                "strategy": "manage_only",
                "actions": [
                    {
                        "action": "modify_sltp",
                        "positionId": pos1_id,
                        "stopLoss": "48100.00",
                    },
                    {
                        "action": "close_position",
                        "positionId": pos1_id,
                    },
                ],
            }
        )

    rt.autopilot.set_decision_fn(ai_ghost)
    log_ghost = await rt.autopilot.run_cycle_once(force=True)
    assert log_ghost is not None
    joined_ghost = "\n".join(log_ghost.receipts)
    assert "sudah tertutup selama proses analisa" in joined_ghost
    assert "sudah tidak aktif" in joined_ghost
    assert "gagal" not in joined_ghost.lower()
    assert "diblokir" not in joined_ghost.lower()

    # 4b. Fast-Guard SL race: pure stale SL modify skipped cleanly without SL_WIDENING_BLOCKED
    d2, ack2 = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="BTCUSD",
            side="buy",
            volume="0.01",
            stopLoss="48000.00",
            takeProfit="48600.00",
        ),
        source="autopilot",
    )
    assert d2.allowed and ack2 is not None and ack2.position_id is not None
    pos2_id = ack2.position_id
    await rt.market_data.publish_tick(_tick("48450.00"))

    async def ai_stale_sl(_sys: str, _usr: str) -> tuple[str, str]:
        pos_now = (await rt.demo.list_positions(_tick("48450.00")))[0]
        await rt.modify_order_guarded(
            pos_now.sltp_order_id or pos2_id,
            TradingModifyOrderRequest(stopLoss="48220.00"),
            source="autopilot",
            reason="Fast Guard BE+",
        )
        return "mock", json.dumps(
            {
                "analysis": "**STATUS:** Mengawal posisi.",
                "strategy": "manage_only",
                "actions": [
                    {
                        "action": "modify_sltp",
                        "positionId": pos2_id,
                        "stopLoss": "48050.00",
                        "takeProfit": "48600.00",
                    }
                ],
            }
        )

    rt.autopilot.set_decision_fn(ai_stale_sl)
    log_stale = await rt.autopilot.run_cycle_once(force=True)
    assert log_stale is not None
    assert not any("SL_WIDENING_BLOCKED" in r for r in log_stale.receipts)
    assert any("sudah sama/lebih ketat" in r for r in log_stale.receipts)
    pos_after_stale = (await rt.demo.list_positions(_tick("48450.00")))[0]
    assert Decimal(pos_after_stale.stop_loss or "0") == Decimal("48220.00")

    # 4c. Fast-Guard SL race with new TP -> strips stale SL and updates TP cleanly
    async def ai_stale_sl_new_tp(_sys: str, _usr: str) -> tuple[str, str]:
        pos_now = (await rt.demo.list_positions(_tick("48450.00")))[0]
        await rt.modify_order_guarded(
            pos_now.sltp_order_id or pos2_id,
            TradingModifyOrderRequest(stopLoss="48300.00"),
            source="autopilot",
            reason="Fast Guard SL+ Fib 3",
        )
        return "mock", json.dumps(
            {
                "analysis": "**STATUS:** Mengawal posisi.",
                "strategy": "manage_only",
                "actions": [
                    {
                        "action": "modify_sltp",
                        "positionId": pos2_id,
                        "stopLoss": "48220.00",
                        "takeProfit": "48850.00",
                    }
                ],
            }
        )

    rt.autopilot.set_decision_fn(ai_stale_sl_new_tp)
    log_tp_only = await rt.autopilot.run_cycle_once(force=True)
    assert log_tp_only is not None
    assert not any("SL_WIDENING_BLOCKED" in r for r in log_tp_only.receipts)
    assert any("update TP tetap dijalankan" in r for r in log_tp_only.receipts)
    pos_after_tp = (await rt.demo.list_positions(_tick("48450.00")))[0]
    # Extending TP is a coupled TP release: the SL is raised to the Ratchet floor
    # (true BE + $1.00 lock at +$2.50 peak) in the same request.
    assert Decimal(pos_after_tp.stop_loss or "0") == Decimal("48312.80")
    assert Decimal(pos_after_tp.take_profit or "0") == Decimal("48850.00")

    # 4d. Hermes TP-only fallback when ord_id (sltp_order_id) is None preserves existing SL
    live_pos = (await rt.demo.list_positions(_tick("48450.00")))[0]
    no_ord_pos = live_pos.model_copy(update={"sltp_order_id": None})
    fake_adapter = SimpleNamespace(
        mode="demo_sim",
        list_positions=AsyncMock(return_value=[no_ord_pos]),
    )
    orig_active_adapter = rt.active_adapter
    orig_place_guarded = rt.place_order_guarded
    rt.active_adapter = lambda: fake_adapter  # type: ignore[method-assign]
    rt.place_order_guarded = AsyncMock(  # type: ignore[method-assign]
        return_value=(
            RiskDecision(allowed=True),
            TradingOperationAck(
                operationId="op-sltp",
                status="confirmed",
                mode="demo_sim",
                orderId="sltp-new",
            ),
        )
    )
    try:
        receipt = await rt.chat._run_single_trade_action(
            {
                "action": "modify_sltp",
                "positionId": live_pos.id,
                "takeProfit": "48950.00",
                "reason": "Raise TP only",
            }
        )
        assert "SL/TP Dipasang" in receipt
        sent_req = rt.place_order_guarded.call_args.args[0]
        assert sent_req.stop_loss == "48312.80"
        assert sent_req.take_profit == "48950.00"
    finally:
        rt.active_adapter = orig_active_adapter  # type: ignore[method-assign]
        rt.place_order_guarded = orig_place_guarded  # type: ignore[method-assign]


@pytest.mark.asyncio
async def test_anti_choke_trailing_sl_guard_with_m5_atr(tmp_path: Path):
    rt = await _setup_btcusd_runtime(tmp_path)
    await rt.market_data.publish_tick(_tick("48200.00"))
    _seed_m5_bars(rt, count=20, base_close=48200.0, range_usd=200.0)  # ATR14 ~ 200 -> 0.60x = 120

    d, ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="BTCUSD",
            side="buy",
            volume="0.01",
            stopLoss="48000.00",
            takeProfit="48800.00",
        ),
        source="autopilot",
    )
    assert d.allowed and ack is not None and ack.position_id is not None
    pos_id = ack.position_id
    await rt.market_data.publish_tick(_tick("48450.00"))

    # A. Tightening SL too close (48450 - 48360 = 90 < 120) -> blocked + feedback
    async def ai_choke_sl(_sys: str, _usr: str) -> tuple[str, str]:
        return "mock", json.dumps(
            {
                "analysis": "**STATUS:** Mengawal posisi.",
                "strategy": "manage_only",
                "actions": [
                    {
                        "action": "modify_sltp",
                        "positionId": pos_id,
                        "stopLoss": "48360.00",
                    }
                ],
            }
        )

    rt.autopilot.set_decision_fn(ai_choke_sl)
    log_a = await rt.autopilot.run_cycle_once(force=True)
    assert log_a is not None
    assert any("Anti-Choke" in r for r in log_a.receipts)
    assert any("Anti-Choke" in fb for fb in rt.autopilot._last_action_feedback)
    pos_a = (await rt.demo.list_positions(_tick("48450.00")))[0]
    assert Decimal(pos_a.stop_loss or "0") == Decimal("48000.00")

    # B. Choke SL + new TP -> SL rejected, TP updated
    async def ai_choke_sl_with_tp(_sys: str, _usr: str) -> tuple[str, str]:
        return "mock", json.dumps(
            {
                "analysis": "**STATUS:** Mengawal posisi.",
                "strategy": "manage_only",
                "actions": [
                    {
                        "action": "modify_sltp",
                        "positionId": pos_id,
                        "stopLoss": "48360.00",
                        "takeProfit": "48900.00",
                    }
                ],
            }
        )

    rt.autopilot.set_decision_fn(ai_choke_sl_with_tp)
    log_b = await rt.autopilot.run_cycle_once(force=True)
    assert log_b is not None
    assert any("Anti-Choke" in r and "update TP tetap dijalankan" in r for r in log_b.receipts)
    pos_b = (await rt.demo.list_positions(_tick("48450.00")))[0]
    # The choke SL is rejected, but extending TP raises the SL to the Ratchet floor.
    assert Decimal(pos_b.stop_loss or "0") == Decimal("48312.80")
    assert Decimal(pos_b.take_profit or "0") == Decimal("48900.00")

    # C. Valid trailing SL (48450 - 48320 = 130 >= 120) -> accepted
    async def ai_valid_sl(_sys: str, _usr: str) -> tuple[str, str]:
        return "mock", json.dumps(
            {
                "analysis": "**STATUS:** Mengawal posisi.",
                "strategy": "manage_only",
                "actions": [
                    {
                        "action": "modify_sltp",
                        "positionId": pos_id,
                        "stopLoss": "48320.00",
                    }
                ],
            }
        )

    rt.autopilot.set_decision_fn(ai_valid_sl)
    log_c = await rt.autopilot.run_cycle_once(force=True)
    assert log_c is not None
    assert not any("Anti-Choke" in r for r in log_c.receipts)
    pos_c = (await rt.demo.list_positions(_tick("48450.00")))[0]
    assert Decimal(pos_c.stop_loss or "0") == Decimal("48320.00")

    # D. TP-only update without stopLoss -> accepted
    async def ai_tp_only(_sys: str, _usr: str) -> tuple[str, str]:
        return "mock", json.dumps(
            {
                "analysis": "**STATUS:** Mengawal posisi.",
                "strategy": "manage_only",
                "actions": [
                    {
                        "action": "modify_sltp",
                        "positionId": pos_id,
                        "takeProfit": "49000.00",
                    }
                ],
            }
        )

    rt.autopilot.set_decision_fn(ai_tp_only)
    await rt.autopilot.run_cycle_once(force=True)
    pos_d = (await rt.demo.list_positions(_tick("48450.00")))[0]
    assert Decimal(pos_d.stop_loss or "0") == Decimal("48320.00")
    assert Decimal(pos_d.take_profit or "0") == Decimal("49000.00")


@pytest.mark.asyncio
async def test_plan_lock_clamps_drifted_place_order_and_respects_zone_or_replace_lock(
    tmp_path: Path,
):
    rt = await _setup_btcusd_runtime(tmp_path)
    await rt.market_data.publish_tick(_tick("48430.00"))

    locked_seed = {
        "side": "buy",
        "priority": "primary",
        "kind": "pullback_bounce",
        "label": "Buy Pullback FVG M5 CE",
        "zoneLow": 48162.0,
        "zoneHigh": 48258.0,
        "trigger": 48210.0,
        "sl": 48005.0,
        "tp": 48620.0,
        "invalidation": 47980.0,
        "lockedAtTs": datetime.now(UTC).timestamp(),
    }

    # Case A: Drifted outside zone without replaceLock -> clamped to locked trigger/SL/TP
    rt.autopilot._locked_plans = [dict(locked_seed)]

    async def ai_drifted(_sys: str, _usr: str) -> tuple[str, str]:
        return "mock", json.dumps(
            {
                "analysis": "**STATUS:** Pasang limit.",
                "strategy": "trend_pullback",
                "planVisuals": [
                    {
                        "side": "buy",
                        "priority": "primary",
                        "kind": "pullback_bounce",
                        "label": "Buy Drifted",
                        "zoneLow": 48280.0,
                        "zoneHigh": 48360.0,
                        "trigger": 48320.0,
                        "sl": 48115.0,
                        "tp": 48730.0,
                        "invalidation": 48090.0,
                    }
                ],
                "actions": [
                    {
                        "action": "place_order",
                        "orderType": "limit",
                        "side": "buy",
                        "volume": "0.01",
                        "price": "48320.00",
                        "stopLoss": "48115.00",
                        "takeProfit": "48730.00",
                    }
                ],
            }
        )

    rt.autopilot.set_decision_fn(ai_drifted)
    log_clamped = await rt.autopilot.run_cycle_once(force=True)
    assert log_clamped is not None
    assert any("Plan Lock Clamp (BUY LIMIT)" in r for r in log_clamped.receipts)
    orders_a = await rt.demo.list_orders()
    assert len(orders_a) == 1
    assert Decimal(orders_a[0].price or "0") == Decimal("48210.00")
    assert Decimal(orders_a[0].stop_loss or "0") == Decimal("48005.00")
    assert Decimal(orders_a[0].take_profit or "0") == Decimal("48620.00")
    await rt.cancel_order_guarded(orders_a[0].id, source="manual")

    # Case B: Price inside [zoneLow, zoneHigh] even if planVisuals shifted -> NOT clamped
    rt.autopilot._locked_plans = [dict(locked_seed)]

    async def ai_inside_zone(_sys: str, _usr: str) -> tuple[str, str]:
        return "mock", json.dumps(
            {
                "analysis": "**STATUS:** Pasang limit dalam zona.",
                "strategy": "trend_pullback",
                "planVisuals": [
                    {
                        "side": "buy",
                        "priority": "primary",
                        "kind": "pullback_bounce",
                        "label": "Buy Drifted",
                        "trigger": 48320.0,
                        "sl": 48115.0,
                        "tp": 48730.0,
                        "invalidation": 48090.0,
                    }
                ],
                "actions": [
                    {
                        "action": "place_order",
                        "orderType": "limit",
                        "side": "buy",
                        "volume": "0.01",
                        "price": "48230.00",
                        "stopLoss": "48025.00",
                        "takeProfit": "48650.00",
                    }
                ],
            }
        )

    rt.autopilot.set_decision_fn(ai_inside_zone)
    log_zone = await rt.autopilot.run_cycle_once(force=True)
    assert log_zone is not None
    assert not any("Plan Lock Clamp" in r for r in log_zone.receipts)
    orders_b = await rt.demo.list_orders()
    assert len(orders_b) == 1
    assert Decimal(orders_b[0].price or "0") == Decimal("48230.00")
    await rt.cancel_order_guarded(orders_b[0].id, source="manual")

    # Case C: replaceLock=True releases Plan Lock -> passes through unclamped
    rt.autopilot._locked_plans = [dict(locked_seed)]

    async def ai_replace_lock(_sys: str, _usr: str) -> tuple[str, str]:
        return "mock", json.dumps(
            {
                "analysis": "**STATUS:** Ganti level dengan struktur baru.",
                "strategy": "trend_pullback",
                "planVisuals": [
                    {
                        "side": "buy",
                        "priority": "primary",
                        "kind": "pullback_bounce",
                        "label": "Buy New Zone",
                        "replaceLock": True,
                        "trigger": 48320.0,
                        "sl": 48115.0,
                        "tp": 48730.0,
                        "invalidation": 48090.0,
                    }
                ],
                "actions": [
                    {
                        "action": "place_order",
                        "orderType": "limit",
                        "side": "buy",
                        "volume": "0.01",
                        "price": "48320.00",
                        "stopLoss": "48115.00",
                        "takeProfit": "48730.00",
                    }
                ],
            }
        )

    rt.autopilot.set_decision_fn(ai_replace_lock)
    log_rep = await rt.autopilot.run_cycle_once(force=True)
    assert log_rep is not None
    assert not any("Plan Lock Clamp" in r for r in log_rep.receipts)
    orders_c = await rt.demo.list_orders()
    assert len(orders_c) == 1
    assert Decimal(orders_c[0].price or "0") == Decimal("48320.00")


async def _drifted_xau_entry_receipt(tmp_path: Path) -> tuple[object, str]:
    app = create_app(_settings(tmp_path, instrument="XAUUSD"), auto_connect_exness=False)
    rt = app.state.runtime
    rt.store.update_risk_limits(
        rt.store.get_risk_limits().model_copy(
            update={"max_daily_loss_usd": "20.00", "allow_pending_orders": True}
        )
    )

    decision_quote = _tick("3500.00", "3500.20", instrument="XAUUSD")
    # Publish drifted live quote (+0.65 > 0.60 drift cap): live ask=3500.85,
    # SL=3499.30 (risk=1.55 <= 1.80 cap), TP=3501.70 (reward=0.85 -> R:R 0.548 < 1.618).
    await rt.market_data.publish_tick(_tick("3500.65", "3500.85", instrument="XAUUSD"))

    receipt = await rt.chat._run_single_trade_action(
        {
            "action": "open_position",
            "side": "buy",
            "volume": "0.01",
            "stopLoss": "3499.30",
            "takeProfit": "3501.70",
            "reason": "Entry breakout pullback",
        },
        decision_quote=decision_quote,
    )
    return rt, receipt


@pytest.mark.asyncio
async def test_gold_drift_is_rejected_without_auto_limit_fallback(tmp_path: Path):
    rt, receipt = await _drifted_xau_entry_receipt(tmp_path)
    assert "Auto Limit Fallback" not in receipt
    assert "ENTRY_PRICE_DRIFT_EXCEEDED" in receipt
    assert await rt.demo.list_orders() == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("generic_pending_rules")
async def test_auto_limit_fallback_on_drift_and_insufficient_rr(tmp_path: Path):
    rt, receipt = await _drifted_xau_entry_receipt(tmp_path)
    assert "Auto Limit Fallback" in receipt
    orders = await rt.demo.list_orders()
    assert len(orders) == 1
    assert orders[0].order_type == "limit"
    assert Decimal(orders[0].price or "0") == Decimal("3500.20")
    assert "[AutoLimit]" in (orders[0].comment or "")


@pytest.mark.asyncio
async def test_timeout_errors_never_produce_empty_strings(tmp_path: Path):
    async def timeout_handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("")

    transport = httpx.MockTransport(timeout_handler)

    bridge_settings = replace(_settings(tmp_path), gateway_ai_bridge_url="http://bridge.local")
    with pytest.raises(AIInvokeError) as bridge_exc:
        await invoke_ai_detailed(bridge_settings, "sys", "usr", transport=transport)
    assert bridge_exc.value.category == "timeout"
    assert str(bridge_exc.value) == "AI Bridge timeout (ReadTimeout)"

    hermes_settings = replace(
        _settings(tmp_path),
        gateway_ai_bridge_url="",
        hermes_base_url="http://hermes.local",
        hermes_api_key="k",
        hermes_model="m1",
    )
    with pytest.raises(AIInvokeError) as hermes_exc:
        await invoke_ai_detailed(hermes_settings, "sys", "usr", transport=transport)
    assert hermes_exc.value.category == "timeout"
    assert str(hermes_exc.value) == "Hermes timeout (ReadTimeout)"

    # run_cycle_once with empty TimeoutError() records class name rather than empty string
    rt = await _setup_btcusd_runtime(tmp_path)
    await rt.market_data.publish_tick(_tick("48200.00"))

    async def empty_timeout(_sys: str, _usr: str) -> tuple[str, str]:
        raise TimeoutError()

    rt.autopilot.set_decision_fn(empty_timeout)
    err_log = await rt.autopilot.run_cycle_once(force=True)
    assert err_log is not None
    assert err_log.status == "error"
    assert "TimeoutError" in err_log.analysis


@pytest.mark.asyncio
async def test_enrich_position_price_vs_account_usd_and_reconcile_regex(tmp_path: Path):
    rt = await _setup_btcusd_runtime(tmp_path)
    await rt.market_data.publish_tick(_tick("48200.00", "48206.40"))

    d, ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="BTCUSD",
            side="buy",
            volume="0.01",
            stopLoss="48000.00",
            takeProfit="48600.00",
        ),
        source="autopilot",
    )
    assert d.allowed and ack is not None

    cfg = rt.store.get_autopilot_config()
    ctx = await build_context(
        rt,
        cfg=cfg,
        tracks=rt.autopilot.position_tracks,
        phase="active",
        wind_down_reason=None,
        effective_interval_seconds=180,
    )
    assert len(ctx["openPositions"]) == 1
    ep = ctx["openPositions"][0]
    assert "distanceToSlUsd" not in ep
    assert "distanceToTpUsd" not in ep
    assert ep["distanceToSlPrice"] == 200.0
    assert ep["distanceToTpPrice"] == 400.0
    assert ep["pnlDeltaToSlAccountUsd"] == 2.0
    assert ep["pnlDeltaToTpAccountUsd"] == 4.0

    # Reconcile regex must leave qualified new/additional phrases untouched
    open_list = ctx["openPositions"]
    ok1 = "**STATUS:** Posisi aktif tetap dikawal; tidak ada posisi/pending baru."
    assert reconcile_analysis_with_live_positions(ok1, open_list, instrument="BTCUSD") == ok1

    ok2 = "**STATUS:** Hold posisi berjalan; tidak ada posisi tambahan."
    assert reconcile_analysis_with_live_positions(ok2, open_list, instrument="BTCUSD") == ok2

    ok3 = "**STATUS:** Tidak ada posisi terbuka baru."
    assert reconcile_analysis_with_live_positions(ok3, open_list, instrument="BTCUSD") == ok3

    # Hallucinated flat status must still be reconciled
    bad = "**STATUS:** Tidak ada posisi terbuka saat ini."
    fixed = reconcile_analysis_with_live_positions(bad, open_list, instrument="BTCUSD")
    assert "Mengawal 1 posisi aktif:" in fixed
