"""Adversarial regression tests verifying audit fixes C-01..C-03, H-01..H-05, M-01..M-04."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
)
from fastapi.testclient import TestClient

from app.config import Settings, _read_secret_file
from app.domain import InstrumentSpec, TickSnapshot
from app.exness.client import ExnessRealAdapter, ExnessRestClient
from app.exness.errors import ExnessRateLimitError
from app.ledger.store import TradingStore
from app.main import create_app
from app.risk.guard import HardRiskGuard, RiskEvaluationInput
from app.risk.halt import DualKillSwitch
from app.schemas.trading import TradingDemoProfileUpdate, TradingOpenPositionRequest


def _tick(bid: str = "2650.00", ask: str = "2650.20") -> TickSnapshot:
    now = datetime.now(UTC)
    return TickSnapshot(
        instrument="XAUUSD",
        bid=Decimal(bid),
        ask=Decimal(ask),
        point_digits=2,
        source_timestamp=now,
        observed_at=now,
        source="exness_ws",
    )


def _ed25519_pem() -> str:
    pk = Ed25519PrivateKey.generate()
    return pk.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode("ascii")


def test_c01_orders_guarded_sl_protection_and_hedged_margin(tmp_path: Path) -> None:
    """[C-01 & M-01] /orders enforces HardRiskGuard, protects SL, and allows hedged margin."""
    cfg = Settings.from_env({"TRADING_DATA_DIR": str(tmp_path)})
    app = create_app(cfg, auto_connect_exness=False)
    rt = app.state.runtime

    with TestClient(app) as client:
        asyncio.run(rt.market_data.publish_tick(_tick("2650.00", "2650.20")))

        # 1. Pending limit order WITHOUT Stop Loss MUST be blocked by HardRiskGuard
        no_sl = client.post(
            "/v1/trading/orders",
            json={
                "orderType": "limit",
                "side": "buy",
                "volume": "0.05",
                "price": "2640.00",
            },
        )
        assert no_sl.status_code == 422
        assert no_sl.json()["code"] == "risk_guard_blocked"
        assert "STOP_LOSS_REQUIRED" in no_sl.json()["detail"]

        # 2. Pending limit order exceeding max lot (0.50 > 0.10) MUST be blocked
        big_lot = client.post(
            "/v1/trading/orders",
            json={
                "orderType": "limit",
                "side": "buy",
                "volume": "0.50",
                "price": "2640.00",
                "stopLoss": "2630.00",
            },
        )
        assert big_lot.status_code == 422
        assert "LOT_LIMIT_EXCEEDED" in big_lot.json()["detail"]

        # 3. Open a valid position with SL & TP -> creates an active sltp order
        opened = client.post(
            "/v1/trading/positions",
            json={
                "side": "buy",
                "volume": "0.01",
                "stopLoss": "2640.00",
                "takeProfit": "2670.00",
            },
        )
        assert opened.status_code == 202
        sltp_order_id = opened.json()["orderId"]
        assert sltp_order_id

        # 4. PATCH /orders/{sltp} attempting to clear stopLoss (null) MUST be blocked
        clear_sl = client.patch(
            f"/v1/trading/orders/{sltp_order_id}",
            json={"stopLoss": None},
        )
        assert clear_sl.status_code == 422
        assert clear_sl.json()["code"] == "risk_guard_blocked"
        assert "cannot_remove_stop_loss" in clear_sl.json()["detail"]

        # 5. DELETE /orders/{sltp} while parent position is still open MUST be blocked
        cancel_sl = client.delete(f"/v1/trading/orders/{sltp_order_id}")
        assert cancel_sl.status_code == 422
        assert cancel_sl.json()["code"] == "risk_guard_blocked"
        assert "cannot_cancel_sltp_on_open_position" in cancel_sl.json()["detail"]

        # 6. Clearing optional takeProfit while keeping valid stopLoss IS allowed
        clear_tp = client.patch(
            f"/v1/trading/orders/{sltp_order_id}",
            json={"takeProfit": None},
        )
        assert clear_tp.status_code == 202

        # 7. Hedged opposite position on tight margin ($80, 1:500) succeeds ($0 incremental)
        rt.store.update_risk_limits(
            rt.store.get_risk_limits().model_copy(
                update={
                    "max_lot_per_trade": "0.10",
                    "max_total_lots": "0.20",
                    "max_daily_loss_usd": "20.00",
                }
            )
        )
        rt.demo.update_profile(
            TradingDemoProfileUpdate(
                initialBalance="80.00",
                accountType="standard",
                leverage=500,
                swapFree=True,
            )
        )
        rt.demo.reset_demo()
        asyncio.run(rt.market_data.publish_tick(_tick("2650.00", "2650.20")))

        # 0.10 BUY uses ~$53.00 margin, leaving ~$27.00 free margin ($0 incremental for hedge)
        leg1 = client.post(
            "/v1/trading/positions",
            json={"side": "buy", "volume": "0.10", "stopLoss": "2640.00"},
        )
        assert leg1.status_code == 202

        leg2_hedge = client.post(
            "/v1/trading/positions",
            json={"side": "sell", "volume": "0.10", "stopLoss": "2660.00"},
        )
        assert leg2_hedge.status_code == 202
        acct_after = client.get("/v1/trading/account").json()
        assert acct_after["usedMargin"] == "0.00"


@pytest.mark.asyncio
async def test_c02_and_c03_real_daily_drawdown_and_ws_snapshot_cache(tmp_path: Path) -> None:
    """[C-02 & C-03] ExnessRealAdapter tracks daily drawdown & caches snapshot across ticks."""
    store = TradingStore(tmp_path / "trading.db")
    store.update_risk_limits(
        store.get_risk_limits().model_copy(
            update={"max_lot_per_trade": "0.10", "max_daily_drawdown_pct": "3.00"}
        )
    )
    ks = DualKillSwitch(tmp_path / "HALT", store)
    guard = HardRiskGuard(store, ks)

    snapshot_calls = 0

    def mock_handler(request: httpx.Request) -> httpx.Response:
        nonlocal snapshot_calls
        if request.url.path.endswith("/snapshot"):
            snapshot_calls += 1
            return httpx.Response(
                200,
                json={
                    "account_state": {
                        "balance": "1000.00",
                        "equity": "1000.00",
                        "used_margin": "53.00",
                    },
                    "positions": [
                        {
                            "position_id": "pos-real-1",
                            "instrument": "XAUUSD",
                            "direction": "buy",
                            "volume": "0.10",
                            "open_price": "2650.00",
                            "commission": "0.00",
                            "swap": "0.00",
                            "create_time": "2026-11-26T00:00:00Z",
                        }
                    ],
                    "orders": [],
                },
            )
        if request.url.path.endswith("/deals"):
            return httpx.Response(200, json={"deals": []})
        return httpx.Response(404)

    rest = ExnessRestClient(
        discovery_base_url="https://api.exness.com",
        api_key="test-key",
        private_key=Ed25519PrivateKey.generate(),
        account_id="12345678",
        transport=httpx.MockTransport(mock_handler),
    )
    rest.access_point = "https://ap-1.exness.com"
    rest._account_settings = {"currency": "USD"}
    rest._instrument_spec = InstrumentSpec(instrument="XAUUSD", contract_size=Decimal("100"))
    adapter = ExnessRealAdapter(rest, store=store, snapshot_ttl_seconds=10.0)

    # Initial tick at breakeven (Bid=2650.00 -> equity=$1000.00 -> baseline locked at $1000.00)
    acct0 = await adapter.get_account(_tick("2650.00", "2650.20"))
    assert acct0.equity == "1000.00"
    assert acct0.daily_drawdown_pct == "0.00"
    assert snapshot_calls == 1

    # Stream 20 rapid ticks dropping Bid down to 2646.00 (0.10 * -4.00 * 100 = -$40.00 -> 4.00% DD)
    last_acct = acct0
    for step in range(1, 21):
        bid = Decimal("2650.00") - (Decimal("0.20") * step)
        ask = bid + Decimal("0.20")
        last_acct = await adapter.get_account(_tick(f"{bid:.2f}", f"{ask:.2f}"))

    # [C-03] ZERO extra REST snapshot calls during the 20 ticks!
    assert snapshot_calls == 1
    # [C-02] Real daily drawdown accurately reflects 4.00% (> configured 3.00% maxDailyDrawdownPct)
    assert last_acct.equity == "960.00"
    assert last_acct.daily_drawdown_pct == "4.00"

    decision = guard.evaluate(
        RiskEvaluationInput(
            instrument="XAUUSD",
            side="buy",
            volume="0.01",
            stop_loss="2640.00",
        ),
        account=last_acct,
        quote=_tick("2646.00", "2646.20"),
    )
    assert decision.allowed is False
    assert any(r.startswith("DAILY_LOSS_LIMIT_REACHED") for r in decision.reasons)
    await rest.aclose()


def test_h01_kill_switch_trip_then_autopilot_start_clear_halt(tmp_path: Path) -> None:
    """[H-01] Verify kill-switch -> autopilot/start(clearHalt=True) succeeds cleanly."""
    cfg = Settings.from_env({"TRADING_DATA_DIR": str(tmp_path)})
    app = create_app(cfg, auto_connect_exness=False)
    rt = app.state.runtime

    with TestClient(app) as client:
        asyncio.run(rt.market_data.publish_tick(_tick("2650.00", "2650.20")))

        ks = client.post("/v1/trading/kill-switch", json={"reason": "drill"})
        assert ks.status_code == 200
        assert ks.json()["haltActive"] is True
        assert (tmp_path / "HALT").is_file()

        blocked = client.post(
            "/v1/trading/autopilot/start",
            json={"clearHalt": False},
        )
        assert blocked.status_code == 409

        resumed = client.post(
            "/v1/trading/autopilot/start",
            json={"clearHalt": True},
        )
        assert resumed.status_code == 200
        body = resumed.json()
        assert body["phase"] == "active"
        assert body["haltActive"] is False
        assert not (tmp_path / "HALT").exists()


def _real_env_with_secrets(
    tmp_path: Path, *, account_id: str, key: str = "key-1"
) -> dict[str, str]:
    sec_dir = tmp_path / "secrets"
    sec_dir.mkdir(parents=True, exist_ok=True)
    key_f = sec_dir / "exness_api_key"
    sec_f = sec_dir / "exness_api_secret"
    acc_f = sec_dir / "exness_account_id"
    key_f.write_text(key, encoding="utf-8")
    sec_f.write_text(_ed25519_pem(), encoding="utf-8")
    acc_f.write_text(account_id, encoding="utf-8")
    return {
        "TRADING_DATA_DIR": str(tmp_path / "data"),
        "EXN_DISCOVERY_BASE_URL": "https://api.exness.com",
        "EXN_API_KEY_FILE": str(key_f),
        "EXN_API_SECRET_FILE": str(sec_f),
        "EXN_ACCOUNT_ID_FILE": str(acc_f),
    }


def test_h02_real_mode_needs_no_stepup_header_and_expires_cross_mode_proposals(
    tmp_path: Path,
) -> None:
    """[H-02] Real mode order needs no step-up header; autopilot stops on mode switch."""
    cfg = Settings.from_env(_real_env_with_secrets(tmp_path, account_id="87654321"))
    app = create_app(cfg, auto_connect_exness=False)
    rt = app.state.runtime

    def mock_real(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/snapshot"):
            return httpx.Response(
                200,
                json={
                    "account_state": {
                        "balance": "2000.00",
                        "equity": "2000.00",
                        "used_margin": "0",
                    },
                    "positions": [],
                    "orders": [],
                },
            )
        if request.url.path.endswith("/positions") and request.method == "POST":
            return httpx.Response(
                202,
                json={
                    "operation_id": "op-real-1",
                    "client_request_id": request.headers.get("EXN-IDEMPOTENCY-KEY", "cid-1"),
                    "status": "accepted",
                },
            )
        return httpx.Response(200, json={})

    assert rt.real is not None
    asyncio.run(rt.real.rest.aclose())
    rt.real._rest = ExnessRestClient(
        discovery_base_url="https://api.exness.com",
        api_key="key-1",
        private_key=Ed25519PrivateKey.generate(),
        account_id="87654321",
        transport=httpx.MockTransport(mock_real),
    )
    rt.real.rest.access_point = "https://ap-real.exness.com"
    rt.real.rest._account_settings = {"currency": "USD"}

    with TestClient(app) as client:
        asyncio.run(rt.market_data.publish_tick(_tick("2650.00", "2650.20")))

        # Start Autopilot in demo_sim
        assert client.post("/v1/trading/autopilot/start", json={}).status_code == 200

        # Switch to real mode -> Autopilot stops so demo state cannot leak into real
        sw = client.put("/v1/trading/mode", json={"mode": "real"})
        assert sw.status_code == 200
        assert sw.json()["mode"] == "real"
        assert sw.json()["autopilotPhase"] == "off"

        # Real mode order succeeds with a plain session and no step-up header
        verified = client.post(
            "/v1/trading/positions",
            json={"side": "buy", "volume": "0.01", "stopLoss": "2642.00"},
        )
        assert verified.status_code == 202
        assert verified.json()["operationId"] == "op-real-1"


def test_h04_and_m04_unreadable_secret_fail_closed_and_settings_repr_scrubbed(
    tmp_path: Path,
) -> None:
    """[H-04 & M-04] Unreadable secret file fails closed without crashing & repr hides secrets."""
    secret_path = tmp_path / "exness_api_key"
    secret_path.write_text("TOP_SECRET_EXNESS_KEY", encoding="utf-8")

    with patch.object(Path, "read_text", side_effect=PermissionError("mode 0400 wrong uid")):
        val = _read_secret_file(str(secret_path))
    assert val == ""

    env_map = _real_env_with_secrets(tmp_path, account_id="99887766", key="SUPER_SECRET_KEY_VALUE")
    env_map["HERMES_DEFAULT_API_KEY"] = "SUPER_SECRET_HERMES_TOKEN"
    env_map["HTTPS_PROXY"] = "http://user:PROXY_PASS@gateway:8091"
    cfg = Settings.from_env(env_map)
    assert cfg.exness_api_key == "SUPER_SECRET_KEY_VALUE"
    rendered = repr(cfg)
    assert "SUPER_SECRET_KEY_VALUE" not in rendered
    assert "BEGIN PRIVATE KEY" not in rendered
    assert "99887766" not in rendered
    assert "SUPER_SECRET_HERMES_TOKEN" not in rendered
    assert "PROXY_PASS" not in rendered


def test_h05_accepted_pending_action_reconciliation_path_validation_and_exness_problem_json(
    tmp_path: Path,
) -> None:
    """[H-05] 202 Accepted stays unresolved, halts on startup ambiguity, & maps ExnessError."""
    cfg = Settings.from_env(_real_env_with_secrets(tmp_path, account_id="11223344", key="key-h05"))
    app = create_app(cfg, auto_connect_exness=False)
    rt = app.state.runtime

    rate_limited = False

    def mock_exness(request: httpx.Request) -> httpx.Response:
        if rate_limited:
            return httpx.Response(
                429,
                headers={"Retry-After": "9"},
                content=json.dumps({"code": 4290, "error_message": "TOO_MANY_REQUESTS"}).encode(),
            )
        if request.url.path.endswith("/snapshot"):
            return httpx.Response(
                200,
                json={
                    "account_state": {
                        "balance": "1500.00",
                        "equity": "1500.00",
                        "used_margin": "0",
                    },
                    "positions": [],
                    "orders": [],
                },
            )
        if request.url.path.endswith("/positions") and request.method == "POST":
            return httpx.Response(
                202,
                json={"operation_id": "op-acc-77", "status": "accepted"},
            )
        if "/operations/" in request.url.path:
            # Non-terminal processing state -> ambiguous when missing from snapshot!
            return httpx.Response(200, json={"operation_id": "op-acc-77", "status": "processing"})
        return httpx.Response(200, json={})

    assert rt.real is not None
    asyncio.run(rt.real.rest.aclose())
    rt.real._rest = ExnessRestClient(
        discovery_base_url="https://api.exness.com",
        api_key="key-h05",
        private_key=Ed25519PrivateKey.generate(),
        account_id="11223344",
        transport=httpx.MockTransport(mock_exness),
    )
    rt.real.rest.access_point = "https://ap-h05.exness.com"
    rt.real.rest._account_settings = {"currency": "USD"}

    # 1. Path traversal / injection in resource IDs MUST be rejected before signing/sending
    with pytest.raises(ValueError, match="Invalid position_id"):
        asyncio.run(rt.real.rest.close_position("../mcp", idempotency_key="bad-1"))

    with TestClient(app) as client:
        asyncio.run(rt.market_data.publish_tick(_tick("2650.00", "2650.20")))
        client.put("/v1/trading/mode", json={"mode": "real"})

        # 2. Submit real order -> returns 202 Accepted & MUST stay unresolved (status='accepted')!
        resp = client.post(
            "/v1/trading/positions",
            headers={"Idempotency-Key": "cid-acc-77"},
            json={"side": "buy", "volume": "0.01", "stopLoss": "2642.00"},
        )
        assert resp.status_code == 202
        unresolved = rt.store.list_unresolved_pending_actions(mode="real")
        assert len(unresolved) == 1
        assert unresolved[0]["status"] == "accepted"
        assert unresolved[0]["operation_id"] == "op-acc-77"

        # 3. Simulate crash before WS confirmation -> reconciler sees ambiguity & HALTS!
        asyncio.run(rt._reconcile_real_startup())
        assert rt.kill_switch.is_halted() is True

        # 4. ExnessRateLimitError -> structured 429 application/problem+json with Retry-After header
        rt.real.invalidate_cache()
        rate_limited = True
        rl_resp = client.get("/v1/trading/account")
        assert rl_resp.status_code == 429
        assert rl_resp.headers["content-type"].startswith("application/problem+json")
        assert rl_resp.headers.get("Retry-After") == "9"
        assert rl_resp.json()["code"] == "broker_rate_limited"
        assert isinstance(ExnessRateLimitError("x"), Exception)


@pytest.mark.asyncio
async def test_ws2_real_kill_switch_no_quote_reconciler_matched_mode_switch_and_lock(
    tmp_path: Path,
) -> None:
    cfg = Settings.from_env(_real_env_with_secrets(tmp_path, account_id="11223344", key="key-ws2"))
    app = create_app(cfg, auto_connect_exness=False)
    rt = app.state.runtime

    broker_positions: list[dict[str, object]] = [
        {
            "position_id": "pos-open-1",
            "instrument": "XAUUSD",
            "direction": "buy",
            "volume": "0.01",
            "open_price": "2650.00",
            "commission": "0.00",
            "swap": "0.00",
            "client_request_id": "cid-matched-1",
            "operation_id": "op-matched-1",
            "create_time": "2026-12-01T00:00:00Z",
        }
    ]
    closed_requests: list[str] = []

    def mock_exness(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/snapshot"):
            return httpx.Response(
                200,
                json={
                    "account_state": {
                        "balance": "1500.00",
                        "equity": "1500.00",
                        "used_margin": "0",
                    },
                    "positions": broker_positions,
                    "orders": [],
                },
            )
        if "/operations/" in request.url.path:
            return httpx.Response(
                200, json={"operation_id": "op-matched-1", "status": "processing"}
            )
        if request.url.path.endswith("/positions/pos-open-1") and request.method == "DELETE":
            closed_requests.append(request.headers["EXN-IDEMPOTENCY-KEY"])
            return httpx.Response(
                202, json={"operation_id": "op-ks-close", "status": "accepted"}
            )
        return httpx.Response(200, json={})

    assert rt.real is not None
    await rt.real.rest.aclose()
    rt.real._rest = ExnessRestClient(
        discovery_base_url="https://api.exness.com",
        api_key="key-ws2",
        private_key=Ed25519PrivateKey.generate(),
        account_id="11223344",
        transport=httpx.MockTransport(mock_exness),
    )
    rt.real.rest.access_point = "https://ap-ws2.exness.com"

    # 1. Reconciler resolves MATCHED actions so later close + reconnect does NOT halt
    rt.store.record_pending_action(
        client_request_id="cid-matched-1",
        mode="real",
        action_type="open_position",
        instrument="XAUUSD",
        side="buy",
        volume="0.01",
        operation_id="op-matched-1",
    )
    rt.store.mark_pending_action_accepted("cid-matched-1", operation_id="op-matched-1")
    await rt._reconcile_real_startup()
    assert rt.kill_switch.is_halted() is False
    assert rt.store.list_unresolved_pending_actions(mode="real") == []

    # Simulate position closed at broker & WS reconnect -> must NOT false-trip MID_ORDER_AMBIGUOUS
    broker_positions_after = list(broker_positions)
    broker_positions.clear()
    await rt._reconcile_real_startup()
    assert rt.kill_switch.is_halted() is False
    broker_positions.extend(broker_positions_after)

    # 2. Switch to real mode -> clears autopilot _active_session_id and _armed_plans
    rt.autopilot._active_session_id = "stale-demo-sess"
    rt.autopilot._armed_plans = [{"side": "buy", "trigger": 2650.0}]
    rt.set_mode("real")
    assert rt.active_mode == "real"
    assert rt.autopilot._active_session_id is None
    assert rt.autopilot._armed_plans == []

    # 3. _on_tick skips demo.on_tick when active_mode == "real"
    demo_tick_calls = 0
    orig_demo_on_tick = rt.demo.on_tick

    async def spy_demo_on_tick(tick: TickSnapshot):
        nonlocal demo_tick_calls
        demo_tick_calls += 1
        return await orig_demo_on_tick(tick)

    rt.demo.on_tick = spy_demo_on_tick  # type: ignore[method-assign]
    await rt._on_tick(_tick("2650.00", "2650.20"))
    assert demo_tick_calls == 0

    # 4. Kill switch in real mode with latest_tick is None STILL closes real Exness position!
    assert rt.market_data.latest_tick is None
    ks_res = await rt.trigger_kill_switch(by="test", reason="disconnect_emergency")
    assert ks_res.halt_active is True
    assert ks_res.closed_positions == 1
    assert ks_res.errors == []
    assert len(closed_requests) == 1

    # 5. _order_entry_lock prevents TOCTOU race on concurrent open_position_guarded
    rt.kill_switch.clear(by="test")
    rt.set_mode("demo_sim")
    rt.store.update_risk_limits(
        rt.store.get_risk_limits().model_copy(
            update={"max_open_positions": 1, "max_daily_loss_usd": "10.00"}
        )
    )
    await rt.market_data.publish_tick(_tick("2650.00", "2650.20"))
    assert demo_tick_calls == 1

    orig_list_pos = rt.demo.list_positions

    async def slow_list_positions(quote: TickSnapshot | None):
        await asyncio.sleep(0.02)
        return await orig_list_pos(quote)

    rt.demo.list_positions = slow_list_positions  # type: ignore[method-assign]
    req = TradingOpenPositionRequest(side="buy", volume="0.01", stopLoss="2645.00")
    (d1, ack1), (d2, ack2) = await asyncio.gather(
        rt.open_position_guarded(req, source="manual", client_request_id="race-1"),
        rt.open_position_guarded(req, source="manual", client_request_id="race-2"),
    )
    allowed_count = int(d1.allowed) + int(d2.allowed)
    assert allowed_count == 1
    assert (ack1 is not None) != (ack2 is not None)
    blocked_decision = d2 if d1.allowed else d1
    assert any("MAX_OPEN_POSITIONS_REACHED" in r for r in blocked_decision.reasons)
