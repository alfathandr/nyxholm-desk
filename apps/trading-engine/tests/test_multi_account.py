"""Multi-account runtime: connection test, account switch isolation, backfill, Pro requote, minLot.

Every Exness call goes to an in-process httpx.MockTransport. Order endpoints are asserted to be
untouched by the connection test and by account switching.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from app.accounts import GatewayCredentialSource
from app.config import Settings
from app.domain import InstrumentSpec, TickSnapshot
from app.exness.client import ExnessRealAdapter, ExnessRestClient
from app.exness.connection_test import probe_exness_connection
from app.exness.errors import ExnessError, ExnessTradingRuleError
from app.exness.requote import (
    close_retry_deviations,
    is_requote_ack,
    is_requote_error,
    pro_open_deviation_points,
)
from app.ledger.store import TradingStore
from app.main import create_app
from app.runtime import TradingRuntime
from app.schemas.trading import (
    TradingAutopilotUpdateRequest,
    TradingOpenPositionRequest,
    TradingPosition,
    TradingRiskLimits,
)


def _pem() -> str:
    return (
        Ed25519PrivateKey.generate()
        .private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        .decode("utf-8")
    )


@dataclass
class FakeAccount:
    account_id: str
    instruments: list[str]
    settings: dict[str, Any]
    conditions: dict[str, dict[str, Any]] = field(default_factory=dict)
    balance: str = "1000.00"
    equity: str = "1001.50"


class FakeExness:
    """Minimal Exness REST double serving several accounts; records every request."""

    def __init__(self, *accounts: FakeAccount) -> None:
        self.accounts = {a.account_id: a for a in accounts}
        self.requests: list[tuple[str, str]] = []
        self.discovery_status: int = 200

    @property
    def order_calls(self) -> list[tuple[str, str]]:
        return [
            (m, p) for m, p in self.requests
            if m != "GET" or "/positions" in p or "/orders" in p
        ]

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append((request.method, path))
        if path == "/v1/trading/access-point":
            if self.discovery_status != 200:
                return httpx.Response(
                    self.discovery_status,
                    json={"code": 1001, "error_message": "AUTH_INVALID_SIGNATURE"},
                )
            acc_id = request.url.params["account_id"]
            if acc_id not in self.accounts:
                return httpx.Response(404, json={"code": 2000, "error_message": "NOT_FOUND"})
            return httpx.Response(
                200, json={"access_point": f"https://ap-{acc_id}.exness.test", "account_id": acc_id}
            )
        parts = path.strip("/").split("/")
        acc_id = parts[3] if len(parts) > 3 else ""
        acc = self.accounts.get(acc_id)
        if acc is None:
            return httpx.Response(404, json={"code": 2000, "error_message": "ACCOUNT_NOT_FOUND"})
        if path.endswith("/limits"):
            return httpx.Response(200, json={"limits": {"rest": {"methods": []}}})
        if path.endswith("/account"):
            return httpx.Response(200, json={"account_id": acc_id, "settings": acc.settings})
        if path.endswith("/instruments"):
            return httpx.Response(200, json={"instruments": acc.instruments})
        if path.endswith("/conditions"):
            sym = parts[-2]
            cond = acc.conditions.get(sym)
            if cond is None:
                return httpx.Response(404, json={"code": 4000, "error_message": "NOT_FOUND"})
            return httpx.Response(200, json={"instrument": sym, **cond})
        if path.endswith("/snapshot"):
            return httpx.Response(
                200,
                json={
                    "account_state": {"balance": acc.balance, "equity": acc.equity},
                    "positions": [],
                    "orders": [],
                },
            )
        if path.endswith("/candles"):
            return httpx.Response(
                200,
                json={"candles": [{"time": 1764205200, "open": "1", "high": "1",
                                   "low": "1", "close": "2650.10", "volume": 1}]},
            )
        if path.endswith("/deals"):
            return httpx.Response(200, json={"deals": [], "next_cursor": None})
        return httpx.Response(500, json={"code": 3, "error_message": f"unexpected {path}"})


XAU_COND = {"point_digits": 2, "contract_size": "100", "volume_min": "0.01",
            "volume_max": "200", "volume_step": "0.01"}
BTC_COND = {"point_digits": 2, "contract_size": "1", "volume_min": "0.01",
            "volume_max": "100", "volume_step": "0.01"}
ETH_COND = {"point_digits": 2, "contract_size": "1", "volume_min": "0.10",
            "volume_max": "1000", "volume_step": "0.01"}
EUR_COND = {"point_digits": 5, "contract_size": "100000", "volume_min": "0.01",
            "volume_max": "200", "volume_step": "0.01"}


def _cent_account() -> FakeAccount:
    return FakeAccount(
        "111",
        ["XAUUSDc", "BTCUSDc", "USDJPYc"],
        {"currency": "USC", "leverage": "1:2000"},
        {"XAUUSDc": XAU_COND, "BTCUSDc": BTC_COND},
    )


def _pro_account() -> FakeAccount:
    return FakeAccount(
        "222",
        ["XAUUSD", "ETHUSD", "EURUSD"],
        {"currency": "USD", "leverage": "1:500", "account_type": "Pro"},
        {"XAUUSD": XAU_COND, "ETHUSD": ETH_COND, "EURUSD": EUR_COND},
    )


# -- test-connection ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_connection_success_returns_account_symbols_and_specs_read_only() -> None:
    broker = FakeExness(_cent_account())
    res = await probe_exness_connection(
        account_id="111",
        api_key="k",
        api_secret=_pem(),
        discovery_base_url="https://api.exness.test",
        transport=httpx.MockTransport(broker.handler),
    )
    assert res["ok"] is True, res
    assert res["currency"] == "USC"
    assert res["leverage"] == 2000
    assert res["balance"] == "1000.00" and res["equity"] == "1001.50"
    assert res["detectedAccountType"] == "standard_cent"
    assert res["symbols"] == ["XAUUSDc", "BTCUSDc"]
    xau = next(s for s in res["specs"] if s["symbolName"] == "XAUUSDc")
    assert xau["minLot"] == "0.01" and xau["lotStep"] == "0.01" and xau["digits"] == 2
    assert xau["tickSize"] == "0.01" and xau["tickValue"] == "1"
    assert xau["executionMode"] == "market"
    assert xau["commissionSource"] == "fallback" and xau["commissionPerLot"] == "0"
    assert (xau["marginCallPct"], xau["stopOutPct"]) == ("60", "0")
    assert all(method == "GET" for method, _ in broker.requests)
    assert broker.order_calls == []


@pytest.mark.asyncio
async def test_connection_pro_profile_instant_execution_and_levels() -> None:
    broker = FakeExness(_pro_account())
    res = await probe_exness_connection(
        account_id="222",
        api_key="k",
        api_secret=_pem(),
        discovery_base_url="https://api.exness.test",
        transport=httpx.MockTransport(broker.handler),
    )
    assert res["ok"] is True and res["detectedAccountType"] == "pro"
    modes = {s["canonical"]: s["executionMode"] for s in res["specs"]}
    assert modes == {"XAUUSD": "instant", "ETHUSD": "market", "EURUSD": "instant"}
    eth = next(s for s in res["specs"] if s["canonical"] == "ETHUSD")
    assert eth["minLot"] == "0.1"
    assert (eth["marginCallPct"], eth["stopOutPct"]) == ("30", "0")
    assert broker.order_calls == []


@pytest.mark.asyncio
async def test_connection_auth_failure_and_mismatch_and_bad_secret() -> None:
    broker = FakeExness(_cent_account())
    broker.discovery_status = 401
    res = await probe_exness_connection(
        account_id="111", api_key="k", api_secret=_pem(),
        discovery_base_url="https://api.exness.test",
        transport=httpx.MockTransport(broker.handler),
    )
    assert res["ok"] is False and "Autentikasi gagal" in res["message"]
    assert res["symbols"] == [] and res["specs"] == []
    assert broker.order_calls == []

    missing = await probe_exness_connection(
        account_id="999", api_key="k", api_secret=_pem(),
        discovery_base_url="https://api.exness.test",
        transport=httpx.MockTransport(FakeExness(_cent_account()).handler),
    )
    assert missing["ok"] is False and "Account ID" in missing["message"]

    bad = await probe_exness_connection(
        account_id="111", api_key="k", api_secret="not-a-key",  # noqa: S106 - malformed on purpose
        discovery_base_url="https://api.exness.test",
    )
    assert bad["ok"] is False and "API secret" in bad["message"]


def test_connection_endpoint_always_200_and_never_echoes_secret(tmp_path: Path) -> None:
    app = create_app(Settings.from_env({"TRADING_DATA_DIR": str(tmp_path)}),
                     auto_connect_exness=False)
    broker = FakeExness(_cent_account())
    app.state.exness_test_transport = httpx.MockTransport(broker.handler)
    secret = _pem()
    with TestClient(app) as client:
        resp = client.post(
            "/v1/trading/accounts/test-connection",
            json={"accountId": "111", "apiKey": "key-123", "apiSecret": secret,
                  "discoveryBaseUrl": "https://api.exness.test", "accountTypeHint": "auto"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True and body["symbols"] == ["XAUUSDc", "BTCUSDc"]
        assert "key-123" not in resp.text and "PRIVATE KEY" not in resp.text
        broker.discovery_status = 403
        failed = client.post(
            "/v1/trading/accounts/test-connection",
            json={"accountId": "111", "apiKey": "key-123", "apiSecret": secret,
                  "discoveryBaseUrl": "https://api.exness.test"},
        )
        assert failed.status_code == 200 and failed.json()["ok"] is False
    assert broker.order_calls == []


# -- account switch ----------------------------------------------------------------------


class _IdleWs:
    subprotocol = None

    async def __aenter__(self) -> _IdleWs:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def send(self, _data: str) -> None:
        return None

    def __aiter__(self) -> _IdleWs:
        return self

    async def __anext__(self) -> str:
        await asyncio.Event().wait()
        raise StopAsyncIteration


def _gateway_handler(creds: dict[str, dict[str, Any]], calls: list[str]):
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        gw_id = request.url.path.split("/")[-2]
        if gw_id == "active":
            gw_id = "acc-a"
        if gw_id not in creds:
            return httpx.Response(404, text="account not found")
        return httpx.Response(200, json=creds[gw_id])

    return handler


def _switch_runtime(tmp_path: Path) -> tuple[TradingRuntime, FakeExness, list[str]]:
    rt = TradingRuntime(
        Settings.from_env(
            {"TRADING_DATA_DIR": str(tmp_path), "NYX_TRADING_AI_BRIDGE_URL": "http://gw:8091"}
        )
    )
    broker = FakeExness(_cent_account(), _pro_account())
    creds = {
        "acc-a": {"id": "acc-a", "alias": "Cent", "accountId": "111", "apiKey": "ka",
                  "apiSecret": _pem(), "discoveryBaseUrl": "https://api.exness.test",
                  "accountType": "auto", "mode": "live"},
        "acc-b": {"id": "acc-b", "alias": "Pro", "accountId": "222", "apiKey": "kb",
                  "apiSecret": _pem(), "discoveryBaseUrl": "https://api.exness.test",
                  "accountType": "pro", "mode": "live"},
    }
    calls: list[str] = []
    rt.gateway_accounts = GatewayCredentialSource(
        "http://gw:8091", transport=httpx.MockTransport(_gateway_handler(creds, calls))
    )
    rt._exness_transport = httpx.MockTransport(broker.handler)
    rt._ws_connect = lambda _url, **_kw: _IdleWs()
    return rt, broker, calls


@pytest.mark.asyncio
async def test_account_switch_reloads_symbols_and_isolates_limits_and_autopilot(
    tmp_path: Path,
) -> None:
    rt, broker, gw_calls = _switch_runtime(tmp_path)
    try:
        await rt.start()  # registry active account = acc-a
        assert gw_calls == ["/internal/trading/accounts/active/credentials"]
        await asyncio.sleep(0.05)  # let the fake WS loops connect
        view = rt.account_view()
        assert view["gatewayAccountId"] == "acc-a" and view["accountType"] == "standard_cent"
        assert view["currency"] == "USC" and view["leverage"] == 2000
        assert view["symbols"] == ["XAUUSDc", "BTCUSDc"]
        assert view["connectionStatus"] == "connected" and view["feedStale"] is True
        assert "apiKey" not in json.dumps(view) and "111" not in json.dumps(view)
        rt.set_mode("real")
        assert rt.get_status().supported_instruments == ["XAUUSD", "BTCUSD"]

        rt.store.update_risk_limits(
            TradingRiskLimits(maxOpenPositions=5, maxDailyLossUsd="7.00", proDeviationFactor="0.30")
        )
        rt.store.update_autopilot_config(TradingAutopilotUpdateRequest(intervalSeconds=600))
        rt.store.set_autopilot_enabled(True)
        old_ws = rt.ws_client
        assert old_ws is not None and old_ws._tasks

        view_b = await rt.switch_active_account("acc-b")
        assert view_b["gatewayAccountId"] == "acc-b" and view_b["accountType"] == "pro"
        assert view_b["symbols"] == ["XAUUSD", "ETHUSD", "EURUSD"]
        assert rt.real is not None and rt.real.rest.account_id == "222"
        assert old_ws._tasks == []  # old account's WS loops stopped
        assert rt.market_data.instrument == "XAUUSD"
        assert rt.get_status().supported_instruments == ["XAUUSD", "ETHUSD", "EURUSD"]
        assert rt.real.rest.instrument_spec.exec_mode == "instant"
        assert rt._symbol_specs["ETHUSD"].volume_min == Decimal("0.10")
        with pytest.raises(ValueError, match="tidak tersedia"):
            await rt.set_instrument("BTCUSD")

        # First activation of B starts from a copy, autopilot always OFF after a switch
        cfg_b = rt.store.get_autopilot_config()
        assert cfg_b.enabled is False and cfg_b.interval_seconds == 600
        rt.store.update_risk_limits(TradingRiskLimits(maxOpenPositions=3, maxDailyLossUsd="2.50"))
        rt.store.update_autopilot_config(TradingAutopilotUpdateRequest(intervalSeconds=120))

        await rt.switch_active_account("acc-a")
        lim_a = rt.store.get_risk_limits()
        assert (lim_a.max_open_positions, lim_a.max_daily_loss_usd) == (5, "7.00")
        assert lim_a.pro_deviation_factor == "0.30"
        assert rt.store.get_autopilot_config().interval_seconds == 600
        assert rt.store.get_autopilot_config().enabled is False

        await rt.switch_active_account("acc-b")
        lim_b = rt.store.get_risk_limits()
        assert (lim_b.max_open_positions, lim_b.max_daily_loss_usd) == (3, "2.50")
        assert rt.store.get_autopilot_config().interval_seconds == 120

        with pytest.raises(Exception, match="tidak ditemukan"):
            await rt.switch_active_account("acc-missing")
        assert rt.real.rest.account_id == "222"  # failed switch keeps the current account

        symbols = await rt.active_account_symbols()
        eth = next(i for i in symbols["items"] if i["canonical"] == "ETHUSD")
        assert eth["minLot"] == "0.1" and eth["executionMode"] == "market"
        assert eth["bid"] == "2650.10" and eth["ask"] == "2650.10"
        # No position was closed and no order was sent by any switch
        assert broker.order_calls == []
    finally:
        await rt.stop()


def test_account_endpoints_report_engine_view(tmp_path: Path) -> None:
    app = create_app(
        Settings.from_env({"TRADING_DATA_DIR": str(tmp_path)}), auto_connect_exness=False
    )
    with TestClient(app) as client:
        view = client.get("/v1/trading/accounts/active").json()
        assert view["connectionStatus"] == "not_configured" and view["feedStale"] is True
        assert client.get("/v1/trading/accounts/active/symbols").status_code == 409
        resp = client.post("/v1/trading/accounts/active", json={"gatewayAccountId": "acc-a"})
        assert resp.status_code == 503


# -- backfill migration --------------------------------------------------------------------


def test_backfill_migration_assigns_existing_rows_and_isolates_queries(tmp_path: Path) -> None:
    store = TradingStore(tmp_path / "trading.db")
    store.record_pending_action(
        client_request_id="cid-old", mode="real", action_type="open_position",
        instrument="XAUUSD", side="buy", volume="0.01",
    )
    store.record_trade_journal_entry(
        {"id": "tj-old", "mode": "real", "instrument": "XAUUSD", "side": "buy",
         "volume": "0.01", "pnlUsd": 1.5}
    )
    store.record_trade_journal_entry(
        {"id": "tj-demo", "mode": "demo_sim", "instrument": "XAUUSD", "side": "sell",
         "volume": "0.01", "pnlUsd": -1.0}
    )
    result = store.activate_account_scope("env:123")
    assert result["changed"] is True and result["backfilled"] == 2
    with store.connect() as conn:
        keys = {
            r["id"]: r["account_key"]
            for r in conn.execute("SELECT id, account_key FROM trade_journal").fetchall()
        }
        mig = conn.execute(
            "SELECT 1 FROM schema_migrations WHERE name = 'account_key_backfill_v1'"
        ).fetchone()
    assert keys == {"tj-old": "env:123", "tj-demo": None} and mig is not None
    assert [a["client_request_id"] for a in store.list_unresolved_pending_actions()] == ["cid-old"]

    store.activate_account_scope("acc-b")
    assert store.list_unresolved_pending_actions() == []
    assert [j["id"] for j in store.list_trade_journal()] == ["tj-demo"]
    store.record_trade_journal_entry(
        {"id": "tj-b", "mode": "real", "instrument": "XAUUSD", "side": "buy",
         "volume": "0.01", "pnlUsd": 2.0}
    )
    assert {j["id"] for j in store.list_trade_journal(mode="real")} == {"tj-b"}

    # Reopening the DB keeps the active scope; switching back restores account history
    reopened = TradingStore(tmp_path / "trading.db")
    assert reopened.active_account_key == "acc-b"
    reopened.activate_account_scope("env:123")
    assert {j["id"] for j in reopened.list_trade_journal(mode="real")} == {"tj-old"}
    assert reopened.activate_account_scope("env:123")["changed"] is False


def test_real_daily_baseline_is_per_account(tmp_path: Path) -> None:
    store = TradingStore(tmp_path / "trading.db")
    start_a, _, _ = store.sync_real_daily_baseline(
        Decimal("100"), today="2026-12-12", account_key="111:USD"
    )
    start_b, _, _ = store.sync_real_daily_baseline(
        Decimal("5000"), today="2026-12-12", account_key="222:USC"
    )
    again_a, dd, _ = store.sync_real_daily_baseline(
        Decimal("90"), today="2026-12-12", account_key="111:USD"
    )
    assert (start_a, start_b, again_a) == (Decimal("100.00"), Decimal("5000.00"), Decimal("100.00"))
    assert dd == Decimal("10.00")


def test_pro_deviation_factor_validated_in_risk_limits(tmp_path: Path) -> None:
    store = TradingStore(tmp_path / "trading.db")
    assert store.get_risk_limits().pro_deviation_factor == "0.40"
    with pytest.raises(ValueError, match="0.30 dan 0.50"):
        store.update_risk_limits(TradingRiskLimits(proDeviationFactor="0.9"))
    assert store.update_risk_limits(
        TradingRiskLimits(proDeviationFactor="0.45")
    ).pro_deviation_factor == "0.45"


# -- Pro requote -----------------------------------------------------------------------------


def test_requote_predicate_and_deviation_math() -> None:
    assert is_requote_error(ExnessTradingRuleError("x", code=10004))
    assert is_requote_error(ExnessTradingRuleError("x", code=4010, error_message="REQUOTE"))
    assert is_requote_error(ExnessError("x", error_message="Price changed"))
    assert not is_requote_error(ExnessTradingRuleError("x", code=4004, error_message="NO_MONEY"))
    assert is_requote_ack({"status": "rejected", "message": "Requote 2400.45"})
    assert not is_requote_ack({"status": "accepted", "message": "requote"})
    assert not is_requote_ack({"status": "rejected", "message": "market closed"})
    assert pro_open_deviation_points(Decimal("0.60"), "0.40", 2) == 24
    assert pro_open_deviation_points(Decimal("0.60"), "0.90", 2) == 30  # clamped to 0.50
    assert pro_open_deviation_points(Decimal("0.60"), "0.10", 2) == 18  # clamped to 0.30
    assert pro_open_deviation_points(None, "0.40", 2) is None
    assert close_retry_deviations(24, Decimal("30")) == [42, 60]
    assert close_retry_deviations(None, Decimal("30")) == [30, 60]
    assert close_retry_deviations(80, Decimal("10")) == [80, 80]


def _quote(bid: str, ask: str) -> TickSnapshot:
    now = datetime.now(UTC)
    return TickSnapshot(
        instrument="XAUUSD", bid=Decimal(bid), ask=Decimal(ask), point_digits=2,
        source_timestamp=now, observed_at=now, source="exness_ws",
    )


def _pro_adapter(handler: Any) -> tuple[ExnessRealAdapter, ExnessRestClient]:
    rest = ExnessRestClient(
        discovery_base_url="https://api.exness.test",
        api_key="k",
        private_key=Ed25519PrivateKey.generate(),
        account_id="222",
        transport=httpx.MockTransport(handler),
    )
    rest.access_point = "https://ap.exness.test"
    rest._account_settings = {"currency": "USD", "account_type": "pro"}
    rest._instrument_spec = InstrumentSpec(instrument="XAUUSD", exec_mode="instant")
    adapter = ExnessRealAdapter(rest)
    adapter.deviation_provider = lambda _sym: 24
    return adapter, rest


def _requote() -> httpx.Response:
    return httpx.Response(422, json={"code": 4010, "error_message": "REQUOTE"})


@pytest.mark.asyncio
async def test_pro_open_requote_is_not_retried() -> None:
    posts: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        posts.append(json.loads(request.content))
        return _requote()

    adapter, rest = _pro_adapter(handler)
    try:
        ack = await adapter.open_position(
            TradingOpenPositionRequest(side="buy", volume="0.01", stopLoss="2490.00"),
            _quote("2500.00", "2500.30"),
            "cid-open",
        )
    finally:
        await rest.aclose()
    assert len(posts) == 1
    assert posts[0]["deviation"] == "24" and posts[0]["price"] == "2500.30"
    assert ack.status == "rejected" and ack.reason_code == "REQUOTE"
    assert ack.message is not None and ack.message.startswith("REQUOTE")


@pytest.mark.asyncio
async def test_pro_crypto_open_sends_no_deviation() -> None:
    posts: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        posts.append(json.loads(request.content))
        return httpx.Response(202, json={"operation_id": "op-1", "status": "accepted"})

    adapter, rest = _pro_adapter(handler)
    rest._instrument_spec = InstrumentSpec(instrument="BTCUSD", exec_mode="market")
    try:
        ack = await adapter.open_position(
            TradingOpenPositionRequest(side="buy", volume="0.01", stopLoss="90000.00"),
            _quote("95000.00", "95010.00"),
            "cid-btc",
        )
    finally:
        await rest.aclose()
    assert ack.status == "accepted" and "deviation" not in posts[0]


@pytest.mark.asyncio
async def test_pro_close_requote_retries_with_widening_deviation() -> None:
    deletes: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/snapshot"):
            return httpx.Response(200, json={"positions": [
                {"position_id": "77", "instrument": "XAUUSD", "direction": "buy"}
            ]})
        if "/operations/" in request.url.path:
            return httpx.Response(200, json={"operation_id": "op-close", "status": "accepted"})
        assert request.method == "DELETE"
        deletes.append(request)
        if len(deletes) < 3:
            return _requote()
        return httpx.Response(202, json={"operation_id": "op-close", "status": "accepted"})

    adapter, rest = _pro_adapter(handler)
    fresh = iter([_quote("2499.80", "2500.10"), _quote("2499.60", "2499.90")])
    adapter.quote_provider = lambda: next(fresh)
    try:
        ack = await adapter.close_position("77", None, _quote("2500.00", "2500.30"), "cid-close")
    finally:
        await rest.aclose()
    assert [r.url.params["deviation"] for r in deletes] == ["24", "42", "60"]
    assert [r.url.params["price"] for r in deletes] == ["2500.00", "2499.80", "2499.60"]
    keys = [r.headers["EXN-IDEMPOTENCY-KEY"] for r in deletes]
    assert keys == ["cid-close", "cid-close-rq1", "cid-close-rq2"]
    assert ack.status == "accepted" and ack.client_request_id == "cid-close"


@pytest.mark.asyncio
async def test_pro_close_requote_gives_up_after_two_retries() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        if request.url.path.endswith("/snapshot"):
            return httpx.Response(200, json={"positions": []})
        calls += 1
        return _requote()

    adapter, rest = _pro_adapter(handler)
    try:
        with pytest.raises(ExnessTradingRuleError):
            await adapter.close_position("77", None, _quote("2500.00", "2500.30"), "cid-x")
    finally:
        await rest.aclose()
    assert calls == 3


@pytest.mark.asyncio
async def test_runtime_pro_deviation_uses_max_chase_and_factor(tmp_path: Path) -> None:
    rt = TradingRuntime(Settings.from_env({"TRADING_DATA_DIR": str(tmp_path)}))
    limits = rt.store.get_risk_limits(instrument="XAUUSD")
    chase = Decimal(limits.instruments["XAUUSD"].max_chase_price or "0")
    assert chase > 0
    assert rt._pro_deviation_points("XAUUSD") == pro_open_deviation_points(chase, "0.40", 2)
    rt.store.update_risk_limits(TradingRiskLimits(proDeviationFactor="0.50"))
    assert rt._pro_deviation_points("XAUUSD") == pro_open_deviation_points(chase, "0.50", 2)


# -- minLot / lotStep partial close ------------------------------------------------------------


@pytest.mark.asyncio
async def test_partial_close_respects_broker_min_lot(tmp_path: Path) -> None:
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(f"{request.method} {request.url.path}")
        return httpx.Response(202, json={"operation_id": "op", "status": "accepted"})

    rt = TradingRuntime(Settings.from_env({"TRADING_DATA_DIR": str(tmp_path)}))
    rest = ExnessRestClient(
        discovery_base_url="https://api.exness.test", api_key="k",
        private_key=Ed25519PrivateKey.generate(), account_id="333",
        transport=httpx.MockTransport(handler),
    )
    rest.access_point = "https://ap.exness.test"
    rest._instrument_spec = InstrumentSpec(
        instrument="ETHUSDm", point_digits=2, contract_size=Decimal("1"),
        volume_min=Decimal("0.10"), volume_step=Decimal("0.01"),
    )
    rt.real = ExnessRealAdapter(rest)
    position = TradingPosition(
        id="55", mode="real", instrument="ETHUSDm", side="buy", volume="0.15",
        openPrice="3000.00", currentPrice="3010.00", floatingPnl="1.50", commission="0.00",
        swap="0.00", usedMargin="0.00", openedAt=datetime.now(UTC),
    )

    async def positions(_quote: Any) -> list[TradingPosition]:
        return [position]

    rt.real.list_positions = positions  # type: ignore[method-assign]
    rt.set_mode("real")
    quote = TickSnapshot(
        instrument="ETHUSDm", bid=Decimal("3010.00"), ask=Decimal("3010.50"), point_digits=2,
        source_timestamp=datetime.now(UTC), observed_at=datetime.now(UTC), source="exness_ws",
    )
    try:
        with pytest.raises(ValueError, match="sisa posisi 0.05 lot di bawah minimum broker 0.10"):
            await rt.close_position_guarded("55", volume=Decimal("0.10"), quote=quote)
        with pytest.raises(ValueError, match="di bawah minimum broker 0.10"):
            await rt.close_position_guarded("55", volume=Decimal("0.05"), quote=quote)
        with pytest.raises(ValueError, match="kelipatan lot step"):
            await rt.close_position_guarded("55", volume=Decimal("0.105"), quote=quote)
        assert sent == []
        rt._validate_partial_close(
            position.model_copy(update={"volume": "0.20"}), Decimal("0.10")
        )
    finally:
        await rest.aclose()
