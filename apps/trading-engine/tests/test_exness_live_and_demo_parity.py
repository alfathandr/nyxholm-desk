"""Tests for Exness Live compliance (4 bots) and Demo Simulator parity."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.config import Settings
from app.domain import InstrumentSpec, TickSnapshot
from app.exness.client import ExnessRealAdapter, ExnessRestClient, ExnessWsClient
from app.instruments import effective_exness_leverage, is_demo_hmr_window
from app.ledger.origins import ORIGIN_PYTHON_BOT
from app.ledger.store import TradingStore
from app.market_data.gateway import MarketDataGateway
from app.pybots.execution import ExecutionBridge
from app.pybots.market import Quote
from app.pybots.store import PyBotStore
from app.pybots.strategies import EntrySignal
from app.risk.guard import HardRiskGuard, RiskEvaluationInput, compute_committed_risk_usd
from app.risk.halt import DualKillSwitch
from app.runtime import TradingRuntime
from app.schemas.trading import (
    TradingAccount,
    TradingDemoProfileUpdate,
    TradingOpenPositionRequest,
    TradingPlaceOrderRequest,
    TradingPosition,
)
from app.simulator.engine import DemoSimulatorAdapter


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        env="test",
        log_level="warning",
        http_host="127.0.0.1",
        http_port=8090,
        data_dir=tmp_path,
        instrument="XAUUSD",
        exness_discovery_base_url="",
        exness_api_key="",
        exness_api_secret="",
        exness_account_id="",
        egress_proxy_url="",
        hermes_base_url="",
        hermes_api_key="",
        hermes_model="hermes-agent",
        bot_eval_cooldown_seconds=120,
        bot_loop_interval_seconds=60,
    )


def _tick(inst: str, bid: str, ask: str, *, digits: int = 2) -> TickSnapshot:
    now = datetime.now(UTC)
    return TickSnapshot(
        instrument=inst,
        bid=Decimal(bid),
        ask=Decimal(ask),
        point_digits=digits,
        source_timestamp=now,
        observed_at=now,
        source="exness_ws",
    )


def _rest_client(handler: Any, *, spec: InstrumentSpec | None = None) -> ExnessRestClient:
    client = ExnessRestClient(
        discovery_base_url="https://api.exness.com",
        api_key="exnsk_test",
        private_key=Ed25519PrivateKey.generate(),
        account_id="123456",
        transport=httpx.MockTransport(handler),
    )
    client.access_point = "https://ap.example.com"
    if spec is not None:
        client._instrument_spec = spec
    client._account_settings = {
        "currency": "USD",
        "leverage": "1:500",
        "margin_call_level": "60",
        "stop_out_level": "0",
    }
    return client


@pytest.mark.asyncio
async def test_exness_open_position_202_resolves_via_ws_event_and_pybot_confirms(
    tmp_path: Path,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/positions"):
            return httpx.Response(
                202,
                json={
                    "operation_id": "op-ws-1",
                    "client_request_id": request.headers["EXN-IDEMPOTENCY-KEY"],
                    "status": "accepted",
                },
            )
        return httpx.Response(404, json={"code": 2000, "error_message": "NOT_FOUND"})

    rest = _rest_client(handler, spec=InstrumentSpec(instrument="XAUUSDm", point_digits=2))
    adapter = ExnessRealAdapter(rest)
    adapter.async_op_timeout_seconds = 1.0

    async def fake_open_guarded(
        req: TradingOpenPositionRequest, *, client_request_id: str, **_kw: Any
    ) -> tuple[Any, Any]:
        ack = await adapter.open_position(
            req, _tick("XAUUSDm", "2600.00", "2600.20"), client_request_id
        )
        return SimpleNamespace(allowed=True, reasons=[]), ack

    rt = SimpleNamespace(
        open_position_guarded=fake_open_guarded,
        _origin_account_key=lambda: "acct:123456",
    )
    store = TradingStore(tmp_path / "trading.db", audit_jsonl_path=tmp_path / "audit.jsonl")
    bridge = ExecutionBridge(rt, PyBotStore(store))

    async def push_ws() -> None:
        await asyncio.sleep(0.05)
        adapter.apply_ws_event(
            {
                "event_type": "transaction_event",
                "operation_id": "op-ws-1",
                "status": "success",
                "position_id": "pos-live-99",
                "order_id": "ord-live-99",
            }
        )

    ws_task = asyncio.create_task(push_ws())
    sig = EntrySignal(
        side="buy",
        entry=2600.20,
        stop_loss=2598.00,
        take_profit=2604.00,
        reason="test",
        bar_ts=1764000000,
        layer=1,
    )
    t_snap = _tick("XAUUSD", "2600.00", "2600.20")
    quote = Quote(
        instrument="XAUUSD",
        bid=2600.00,
        ask=2600.20,
        observed_at=t_snap.observed_at.timestamp(),
        point_digits=2,
        live=True,
        tick=t_snap,
    )
    res = await bridge.open(
        bot_id="mm_hunter",
        instrument="XAUUSD",
        signal=sig,
        volume=0.01,
        mode="live",
        quote=quote,
        contract_size=100.0,
        config_revision=1,
        regime={},
    )
    await ws_task
    await rest.aclose()

    assert res.ok is True
    assert res.status == "CONFIRMED"
    assert res.position_id == "pos-live-99"


@pytest.mark.asyncio
async def test_exness_open_position_202_resolves_via_operation_status_polling() -> None:
    poll_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_count
        if request.method == "POST" and request.url.path.endswith("/positions"):
            return httpx.Response(202, json={"operation_id": "op-poll-1", "status": "accepted"})
        if request.method == "GET" and request.url.path.endswith("/operations/op-poll-1"):
            poll_count += 1
            return httpx.Response(
                200,
                json={
                    "operation_id": "op-poll-1",
                    "status": "completed",
                    "position_id": "pos-poll-42",
                },
            )
        return httpx.Response(404)

    rest = _rest_client(handler, spec=InstrumentSpec(instrument="XAUUSDm", point_digits=2))
    adapter = ExnessRealAdapter(rest)
    adapter.async_op_timeout_seconds = 0.05  # skip WS wait quickly, fall back to REST poll

    ack = await adapter.open_position(
        TradingOpenPositionRequest(side="buy", volume="0.01", stopLoss="2595.00"),
        _tick("XAUUSDm", "2600.00", "2600.20"),
        client_request_id="cid-poll-1",
    )
    await rest.aclose()

    assert poll_count == 1
    assert ack.status == "confirmed"
    assert ack.position_id == "pos-poll-42"


@pytest.mark.asyncio
async def test_exness_list_positions_preserves_comment_and_used_margin_and_stop_out_level() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/snapshot"):
            return httpx.Response(
                200,
                json={
                    "account_state": {
                        "balance": "1000.00",
                        "equity": "1000.00",
                        "used_margin": "50.00",
                        "free_margin": "950.00",
                    },
                    "positions": [
                        {
                            "position_id": "p-1",
                            "instrument": "XAUUSDm",
                            "direction": "buy",
                            "volume": "0.10",
                            "open_price": "2500.00",
                            "swap": "0.00",
                            "commission": "0.00",
                            "comment": "MM L1 nyx:py:1234abcd",
                            "create_time": "2026-12-21T00:00:00Z",
                        }
                    ],
                    "orders": [],
                },
            )
        if request.url.path.endswith("/deals"):
            return httpx.Response(200, json={"items": [], "next_cursor": None})
        return httpx.Response(404)

    rest = _rest_client(handler, spec=InstrumentSpec(instrument="XAUUSDm", point_digits=2))
    rest._account_settings["stop_out_level"] = "25"
    adapter = ExnessRealAdapter(rest)

    acct = await adapter.get_account(_tick("XAUUSDm", "2500.00", "2500.20"))
    positions = await adapter.list_positions(_tick("XAUUSDm", "2500.00", "2500.20"))
    await rest.aclose()

    assert acct.stop_out_level_pct == "25"
    assert len(positions) == 1
    assert positions[0].comment == "MM L1 nyx:py:1234abcd"
    assert positions[0].used_margin == "50.00"


def test_exness_ws_events_subscriptions_include_extra_symbols_and_instruments() -> None:
    rest = _rest_client(lambda _r: httpx.Response(200, json={}))
    ws_client = ExnessWsClient(rest_client=rest)
    subs = ws_client.build_events_subscriptions("XAUUSDm", ["BTCUSDm", "EURUSDm"])
    by_event = {s["subscribe"]["event"]: s["subscribe"] for s in subs}
    assert set(by_event) == {"transactions", "account_state", "hmr", "instruments"}
    assert by_event["hmr"]["instruments"] == ["XAUUSDm", "BTCUSDm", "EURUSDm"]
    assert by_event["instruments"]["instruments"] == ["XAUUSDm", "BTCUSDm", "EURUSDm"]


@pytest.mark.asyncio
async def test_runtime_binds_parked_origins_and_tracks_per_instrument_hmr(
    tmp_path: Path,
) -> None:
    rt = TradingRuntime(_make_settings(tmp_path))
    rt.origins.register(None, ORIGIN_PYTHON_BOT, client_order_id="cid-py-7")

    await rt._on_exness_event(
        {
            "event_type": "transaction_event",
            "client_request_id": "cid-py-7",
            "operation_id": "op-py-7",
            "status": "success",
            "position_id": "pos-py-7",
        }
    )
    assert rt.origins.get_origin("pos-py-7") == ORIGIN_PYTHON_BOT

    await rt._on_exness_event(
        {"event_type": "hmr_event", "instrument": "XAUUSDm", "active": True}
    )
    assert rt.is_hmr_active("XAUUSD", mode="real") is True
    assert rt.is_hmr_active("BTCUSD", mode="real") is False


def test_guard_hedged_margin_matches_suffixed_symbols_and_cent_committed_risk(
    tmp_path: Path,
) -> None:
    store = TradingStore(tmp_path / "trading.db", audit_jsonl_path=tmp_path / "audit.jsonl")
    ks = DualKillSwitch(tmp_path / "HALT", store)
    guard = HardRiskGuard(store, ks, InstrumentSpec(instrument="XAUUSDm", point_digits=2))

    # Open 0.01 BUY on suffixed broker symbol XAUUSDm; hedging with 0.01 SELL on normalized XAUUSD
    # must recognize 0% hedged incremental margin instead of double-charging margin.
    open_buy = TradingPosition(
        id="p1",
        mode="real",
        instrument="XAUUSDm",
        side="buy",
        volume="0.01",
        openPrice="2600.00",
        currentPrice="2600.00",
        stopLoss="2595.00",
        floatingPnl="0.00",
        commission="0.00",
        swap="0.00",
        usedMargin="13.00",
        openedAt=datetime.now(UTC),
    )
    account = TradingAccount(
        mode="real",
        accountType="standard",
        currency="USD",
        accountUnitsPerUsd="1",
        contractSize="100",
        leverage=200,
        balance="100.00",
        equity="100.00",
        usedMargin="13.00",
        freeMargin="1.00",  # enough for spread ($0.20) ONLY if hedged margin is $0
        floatingPnl="0.00",
        realizedPnlToday="0.00",
        dailyDrawdownPct="0.00",
        dailyProfitPct="0.00",
        marginCallLevelPct="60",
        stopOutLevelPct="0",
        openPositionsCount=1,
        revision=1,
        updatedAt=datetime.now(UTC),
    )
    # Use a manual order so risk-slots/lot-cap allow testing the margin rule cleanly
    limits = store.get_risk_limits(instrument="XAUUSD").model_copy(
        update={"max_total_lots": "0.10", "max_open_positions": 5, "max_total_positions": 5}
    )
    dec = guard.evaluate(
        RiskEvaluationInput(
            instrument="XAUUSD",
            side="sell",
            volume="0.01",
            stop_loss="2605.00",
            source="manual",
            order_type="market",
        ),
        account=account,
        quote=_tick("XAUUSD", "2600.00", "2600.20"),
        open_positions=[open_buy],
        limits=limits,
        record_audit=False,
    )
    assert "INSUFFICIENT_FREE_MARGIN" not in " ".join(dec.reasons)

    # Cent committed risk on non-active EURUSD uses cent_contract_size (1000, not 100000)
    eur_pos = TradingPosition(
        id="p-eur",
        mode="real",
        instrument="EURUSDc",
        side="buy",
        volume="0.01",
        openPrice="1.10000",
        currentPrice="1.10000",
        stopLoss="1.09000",
        floatingPnl="0.00",
        commission="0.00",
        swap="0.00",
        usedMargin="0.00",
        openedAt=datetime.now(UTC),
    )
    cent_risk = compute_committed_risk_usd(
        open_positions=[eur_pos],
        contract_size=Decimal("1"),
        active_instrument="XAUUSD",
        account_type="standard_cent",
    )
    # 0.01 * (1.10 - 1.09) * 1000 = $0.10 (NOT $10.00!)
    assert cent_risk == Decimal("0.1000000")


@pytest.mark.asyncio
async def test_demo_simulator_cent_pending_risk_per_instrument_swap_hmr_and_margin_call(
    tmp_path: Path,
) -> None:
    store = TradingStore(tmp_path / "trading.db", audit_jsonl_path=tmp_path / "audit.jsonl")
    md = MarketDataGateway("XAUUSD")
    sim = DemoSimulatorAdapter(store, md)

    # 1. Per-instrument swap rates: XAUUSD long = -18.50, BTCUSD = 0.00
    sim.update_profile(
        TradingDemoProfileUpdate(
            initialBalance="10000.00", accountType="standard", leverage=2000, swapFree=False
        )
    )
    await sim.open_position(
        TradingOpenPositionRequest(
            instrument="XAUUSD", side="buy", volume="0.10", stopLoss="2400.00"
        ),
        _tick("XAUUSD", "2500.00", "2500.20"),
        client_request_id="sw-xau",
    )
    await sim.open_position(
        TradingOpenPositionRequest(
            instrument="BTCUSD", side="buy", volume="0.10", stopLoss="80000.00"
        ),
        _tick("BTCUSD", "90000.00", "90020.00"),
        client_request_id="sw-btc",
    )
    swap = sim.apply_daily_swap(triple_swap_day=False)
    assert swap == Decimal("-1.85")  # only XAUUSD pays swap; BTCUSD swap is 0.00

    # 2. HMR leverage cap (1:200) and Pro requote simulation
    sim.hmr_provider = lambda _inst: True
    acct_hmr = await sim.get_account(_tick("XAUUSD", "2500.00", "2500.20"))
    # XAUUSD 0.10 * 100 * 2500.20 / 200 = 125.01; BTCUSD 0.10 * 1 * 90020 / 200 = 45.01
    assert Decimal(acct_hmr.used_margin) == Decimal("170.02")
    sim.hmr_provider = None

    # 3. Dynamic leverage & HMR window helpers
    assert effective_exness_leverage(2000, equity_usd=Decimal("500"), instrument="XAUUSD") == 2000
    assert effective_exness_leverage(2000, equity_usd=Decimal("6000"), instrument="XAUUSD") == 1000
    assert effective_exness_leverage(2000, equity_usd=Decimal("50000"), instrument="XAUUSD") == 500
    assert (
        effective_exness_leverage(
            2000, equity_usd=Decimal("500"), instrument="XAUUSD", hmr_active=True
        )
        == 200
    )
    # Friday 20:00 UTC = 15:00 NY (EST) -> pre-weekend HMR window for XAUUSD, not BTCUSD
    fri_pre_close = datetime(2026, 12, 18, 20, 0, tzinfo=UTC)
    assert is_demo_hmr_window("XAUUSD", fri_pre_close) is True
    assert is_demo_hmr_window("BTCUSD", fri_pre_close) is False
    assert is_demo_hmr_window("BTCUSD", fri_pre_close, calendar_blackout=True) is True

    # 4. Cent pending order risk check (no 100x undercount)
    store2 = TradingStore(tmp_path / "cent.db", audit_jsonl_path=tmp_path / "cent.jsonl")
    md2 = MarketDataGateway("XAUUSD")
    sim2 = DemoSimulatorAdapter(store2, md2)
    sim2.update_profile(
        TradingDemoProfileUpdate(
            initialBalance="10000.00",
            accountType="standard_cent",
            currency="USC",
            leverage=1000,
            swapFree=True,
        )
    )
    store2.update_risk_limits(
        store2.get_risk_limits().model_copy(update={"max_risk_per_trade_usd": "1.00"})
    )
    await sim2.place_order(
        TradingPlaceOrderRequest(
            instrument="XAUUSD",
            orderType="limit",
            side="buy",
            volume="1.00",
            price="2500.00",
            stopLoss="2490.00",  # risk = 1.00 * 10 * 1 = 10.00 > 1.00 cap!
        ),
        _tick("XAUUSD", "2505.00", "2505.20"),
        client_request_id="cent-lim",
    )
    cent_events = await sim2.on_tick(_tick("XAUUSD", "2499.80", "2500.00"))
    assert len(cent_events) == 1
    assert cent_events[0]["event"] == "pending_rejected"
    assert "ENTRY_STOP_RISK_EXCEEDS_PER_TRADE_CAP" in cent_events[0]["reason"]

    # 5. Margin call event fires once between stop_out and margin_call_level
    store3 = TradingStore(tmp_path / "mc.db", audit_jsonl_path=tmp_path / "mc.jsonl")
    md3 = MarketDataGateway("XAUUSD")
    sim3 = DemoSimulatorAdapter(store3, md3)
    sim3.update_profile(
        TradingDemoProfileUpdate(
            initialBalance="100.00", accountType="standard", leverage=200, swapFree=True
        )
    )
    # 0.05 * 100 * 2500 / 200 = $62.50 used margin
    await sim3.open_position(
        TradingOpenPositionRequest(side="buy", volume="0.05", stopLoss="2400.00"),
        _tick("XAUUSD", "2499.80", "2500.00"),
        client_request_id="mc-open",
    )
    # Drop $13 -> floating = -$65 -> equity = $35 -> margin level = 56% <= 60% margin call!
    mc_events = await sim3.on_tick(_tick("XAUUSD", "2487.00", "2487.20"))
    assert any(e["event"] == "margin_call" for e in mc_events)
    # Subsequent tick still in margin call must NOT duplicate the event
    mc_events_2 = await sim3.on_tick(_tick("XAUUSD", "2486.80", "2487.00"))
    assert not any(e["event"] == "margin_call" for e in mc_events_2)

    # 6. Pro instant execution requote rejection
    store4 = TradingStore(tmp_path / "pro.db", audit_jsonl_path=tmp_path / "pro.jsonl")
    md4 = MarketDataGateway("XAUUSD")
    sim4 = DemoSimulatorAdapter(store4, md4)
    sim4.update_profile(
        TradingDemoProfileUpdate(
            initialBalance="1000.00", accountType="pro", leverage=500, swapFree=True
        )
    )
    rq_ack = await sim4.open_position(
        TradingOpenPositionRequest(
            side="buy", volume="0.01", stopLoss="2490.00", deviationPoints=10
        ),
        _tick("XAUUSD", "2500.30", "2500.50"),
        client_request_id="pro-rq-1",
        requested_price="2500.00",  # moved 50 pts > 10 pts deviation
    )
    assert rq_ack.status == "rejected"
    assert rq_ack.reason_code == "REQUOTE"


@pytest.mark.asyncio
async def test_runtime_demo_pro_requote_and_margin_call_notification(tmp_path: Path) -> None:
    rt = TradingRuntime(_make_settings(tmp_path))
    rt.demo.update_profile(
        TradingDemoProfileUpdate(
            initialBalance="1000.00", accountType="pro", leverage=500, swapFree=True
        )
    )
    now_tick = _tick("XAUUSD", "2500.30", "2500.50")
    rt.market_data._latest = now_tick
    # default maxChasePrice=0.60, pro_deviation_factor=0.40 -> deviation=24 pts ($0.24)
    # expected_entry_price=2500.00 vs live ask=2500.50 -> drift 50 pts > 24 pts -> REQUOTE
    decision, ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(side="buy", volume="0.01", stopLoss="2495.00"),
        source="manual",
        client_request_id="rt-pro-rq",
        expected_entry_price="2500.00",
    )
    assert decision.allowed is True
    assert ack is not None
    assert ack.status == "rejected"
    assert ack.reason_code == "REQUOTE"

    emitted: list[dict[str, Any]] = []
    orig_emit = rt.notifier.emit
    rt.notifier.emit = lambda payload, dedupe_key=None: emitted.append(payload)  # type: ignore[method-assign]
    try:
        rt._emit_demo_tick_notifications(
            [
                {
                    "event": "margin_call",
                    "marginLevelPct": "55.00",
                    "marginCallLevelPct": "60.00",
                    "equity": "55.00",
                }
            ]
        )
    finally:
        rt.notifier.emit = orig_emit  # type: ignore[method-assign]
    assert len(emitted) == 1
    assert emitted[0]["event"] == "margin_call"
    assert emitted[0]["mode"] == "demo_sim"
    assert emitted[0]["marginLevelPct"] == "55.00"


@pytest.mark.asyncio
async def test_exness_close_position_retries_on_async_requote() -> None:
    attempts = 0
    seen_devs: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        if request.url.path.endswith("/snapshot"):
            return httpx.Response(
                200,
                json={
                    "positions": [
                        {
                            "position_id": "pos-rq-1",
                            "instrument": "XAUUSD",
                            "direction": "buy",
                        }
                    ]
                },
            )
        if request.method == "DELETE" and "/positions/pos-rq-1" in request.url.path:
            attempts += 1
            seen_devs.append(request.url.params.get("deviation"))
            return httpx.Response(
                202, json={"operation_id": f"op-cl-{attempts}", "status": "accepted"}
            )
        if request.method == "GET" and request.url.path.endswith("/operations/op-cl-1"):
            return httpx.Response(
                200,
                json={
                    "operation_id": "op-cl-1",
                    "status": "rejected",
                    "code": 10004,
                    "message": "requote",
                },
            )
        if request.method == "GET" and request.url.path.endswith("/operations/op-cl-2"):
            return httpx.Response(
                200,
                json={
                    "operation_id": "op-cl-2",
                    "status": "completed",
                    "position_id": "pos-rq-1",
                },
            )
        return httpx.Response(404)

    rest = _rest_client(
        handler, spec=InstrumentSpec(instrument="XAUUSD", point_digits=2, exec_mode="instant")
    )
    rest._account_settings["account_type"] = "pro"
    adapter = ExnessRealAdapter(rest)
    adapter.async_op_timeout_seconds = 0.05
    adapter.deviation_provider = lambda _sym: 10
    quote = _tick("XAUUSD", "2500.00", "2500.20")
    adapter.quote_provider = lambda: quote

    ack = await adapter.close_position("pos-rq-1", None, quote, "cid-cl-rq")
    await rest.aclose()

    assert attempts == 2
    assert seen_devs[0] == "10"
    assert int(seen_devs[1] or "0") > 10
    assert ack.status == "confirmed"


@pytest.mark.asyncio
async def test_kill_switch_trigger_and_reset(tmp_path: Path) -> None:
    rt = TradingRuntime(_make_settings(tmp_path))
    assert rt.kill_switch.status().active is False

    tripped = await rt.trigger_kill_switch(by="api", reason="uji_darurat")
    assert tripped.halt_active is True
    assert rt.kill_switch.halt_path.exists()
    assert rt.kill_switch.status().db_active is True
    assert rt.kill_switch.status().reason == "uji_darurat"

    reset = await rt.reset_kill_switch(by="api", reason="manual_reset")
    assert reset.halt_active is False
    assert reset.was_active is True
    assert reset.previous_reason == "uji_darurat"
    assert not rt.kill_switch.halt_path.exists()
    assert rt.kill_switch.status().active is False
    assert rt.kill_switch.status().db_active is False

    reset_again = await rt.reset_kill_switch(by="api")
    assert reset_again.halt_active is False
    assert reset_again.was_active is False
    assert reset_again.previous_reason is None


