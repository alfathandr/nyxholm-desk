"""Account isolation, deactivation and the four-instrument boundary.

Every Exness call goes to an in-process httpx.MockTransport. The tests assert that no order
endpoint is touched and that no secret appears in any response.
"""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.domain import utc_now
from app.instruments import SUPPORTED_INSTRUMENTS, is_supported_instrument
from app.ledger import season as season_ledger
from app.ledger.performance import save_baseline
from app.main import create_app
from app.schemas.trading import TradingAutopilotUpdateRequest, TradingRiskLimits
from tests.test_multi_account import FakeExness, _switch_runtime

POSITIONS: dict[str, list[dict[str, Any]]] = {
    "111": [{"position_id": "P-A1", "instrument": "XAUUSDc", "direction": "buy",
             "volume": "0.01", "open_price": "2650.00"}],
    "222": [{"position_id": "P-B1", "instrument": "XAUUSD", "direction": "sell",
             "volume": "0.02", "open_price": "2660.00"},
            {"position_id": "P-B2", "instrument": "EURUSD", "direction": "buy",
             "volume": "0.03", "open_price": "1.08000"}],
}


def _with_positions(broker: FakeExness) -> FakeExness:
    base = broker.handler

    def handler(request: httpx.Request) -> httpx.Response:
        resp = base(request)
        if request.url.path.endswith("/snapshot") and resp.status_code == 200:
            acc_id = request.url.path.strip("/").split("/")[3]
            body = json.loads(resp.content)
            body["positions"] = POSITIONS.get(acc_id, [])
            return httpx.Response(200, json=body)
        return resp

    broker.handler = handler  # type: ignore[method-assign]
    return broker


def _journal(rt: Any, entry_id: str, position_id: str, pnl: float) -> None:
    rt.store.record_trade_journal_entry(
        {"id": entry_id, "mode": "real", "position_id": position_id, "instrument": "XAUUSD",
         "side": "buy", "volume": "0.01", "pnl_usd": pnl}
    )


# -- batas empat instrumen ---------------------------------------------------------------


def test_only_four_instruments_are_official() -> None:
    assert SUPPORTED_INSTRUMENTS == ("XAUUSD", "BTCUSD", "ETHUSD", "EURUSD")
    for ok in ("XAUUSD", "BTCUSDc", "eurusdm", "EUR/USD"):
        assert is_supported_instrument(ok)
    for bad in ("USDJPY", "GBPUSD", "DOGEUSD", "XAGUSD", ""):
        assert not is_supported_instrument(bad)


def test_unsupported_symbol_rejected_with_indonesian_message(tmp_path: Path) -> None:
    app = create_app(
        Settings.from_env({"TRADING_DATA_DIR": str(tmp_path)}), auto_connect_exness=False
    )
    with TestClient(app) as client:
        resp = client.put("/v1/trading/instrument", json={"instrument": "USDJPY"})
        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert "tidak didukung" in detail
        for sym in SUPPORTED_INSTRUMENTS:
            assert sym in detail
        assert "Unsupported" not in detail


@pytest.mark.asyncio
async def test_account_without_supported_symbols_is_rejected(tmp_path: Path) -> None:
    rt, broker, _ = _switch_runtime(tmp_path)
    broker.accounts["222"].instruments = ["USDJPY", "GBPUSD"]
    try:
        await rt.start()
        await asyncio.sleep(0.05)
        with pytest.raises(Exception, match="tidak memiliki simbol yang didukung"):
            await rt.switch_active_account("acc-b")
        assert rt.real is not None and rt.real.rest.account_id == "111"
        assert broker.order_calls == []
    finally:
        await rt.stop()


# -- isolasi per akun --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_state_does_not_leak_between_accounts(tmp_path: Path) -> None:
    rt, broker, _ = _switch_runtime(tmp_path)
    _with_positions(broker)
    rt._exness_transport = httpx.MockTransport(broker.handler)
    try:
        await rt.start()
        await asyncio.sleep(0.05)
        rt.set_mode("real")

        # Akun A: posisi, ledger, season, pengaturan risiko.
        pos_a = await rt.real.list_positions(None)
        assert [p.id for p in pos_a] == ["P-A1"]
        _journal(rt, "ja1", "P-A1", -2.0)
        save_baseline(rt.store, account_key="real:111:USC", balance=Decimal(1000),
                      timestamp=utc_now(), season_id=2, source="season_reset")
        rt.store.update_risk_limits(
            TradingRiskLimits(maxOpenPositions=5, maxDailyLossUsd="7.00", proDeviationFactor="0.30")
        )
        rt.store.update_autopilot_config(TradingAutopilotUpdateRequest(intervalSeconds=600))
        rt.autopilot._pending_partials["P-A1"] = object()  # type: ignore[assignment]

        await rt.switch_active_account("acc-b")
        rt.set_mode("real")
        # Posisi: hanya milik B, cache posisi A hilang.
        pos_b = await rt.real.list_positions(None)
        assert sorted(p.id for p in pos_b) == ["P-B1", "P-B2"]
        assert "P-A1" not in rt._known_real_positions
        assert not rt.autopilot._pending_partials
        # Ledger: B tidak melihat jurnal A.
        assert [e["id"] for e in rt.store.list_trade_journal(mode="real")] == []
        _journal(rt, "jb1", "P-B1", 3.0)
        assert [e["id"] for e in rt.store.list_trade_journal(mode="real")] == ["jb1"]
        # Season: baseline A tidak terbaca sebagai season B.
        assert season_ledger.current_season_id(rt.store, "real:222:USD") == 1
        assert season_ledger.current_season_id(rt.store, "real:111:USC") == 2
        # Pengaturan risiko: B memulai dari salinan, lalu berubah tanpa menyentuh A.
        rt.store.update_risk_limits(TradingRiskLimits(maxOpenPositions=3, maxDailyLossUsd="2.50"))

        # Reset season di B tidak boleh menghapus jurnal A.
        await season_ledger.reset_season(rt, note="uji isolasi")
        assert rt.store.list_trade_journal(mode="real") == []

        await rt.switch_active_account("acc-a")
        rt.set_mode("real")
        assert [e["id"] for e in rt.store.list_trade_journal(mode="real")] == ["ja1"]
        lim = rt.store.get_risk_limits()
        assert (lim.max_open_positions, lim.max_daily_loss_usd) == (5, "7.00")
        assert [p.id for p in await rt.real.list_positions(None)] == ["P-A1"]
        assert season_ledger.current_season_id(rt.store, "real:111:USC") == 2
        assert broker.order_calls == []
    finally:
        await rt.stop()


# -- nonaktifkan akun --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deactivate_account_stops_streams_and_returns_to_demo(tmp_path: Path) -> None:
    rt, broker, _ = _switch_runtime(tmp_path)
    try:
        await rt.start()
        await asyncio.sleep(0.05)
        rt.set_mode("real")
        rt.store.update_risk_limits(TradingRiskLimits(maxOpenPositions=5, maxDailyLossUsd="7.00"))
        rt.store.set_autopilot_enabled(True)
        old_ws = rt.ws_client
        assert old_ws is not None and old_ws._tasks

        view = await rt.deactivate_account()
        dumped = json.dumps(view)
        assert view["connectionStatus"] == "not_configured"
        assert view["gatewayAccountId"] is None and view["symbols"] == []
        assert "apiSecret" not in dumped and "111" not in dumped
        assert rt.real is None and rt.ws_client is None and old_ws._tasks == []
        assert rt.active_mode == "demo_sim"
        assert rt.store.get_autopilot_config().enabled is False
        assert any(r.event_type == "trading.account.deactivated"
                   for r in rt.store.list_audit_records())
        # Idempoten.
        again = await rt.deactivate_account()
        assert again["connectionStatus"] == "not_configured"

        # Mengaktifkan akun lagi memulihkan pengaturan risikonya.
        await rt.switch_active_account("acc-a")
        assert rt.store.get_risk_limits().max_daily_loss_usd == "7.00"
        assert broker.order_calls == []
    finally:
        await rt.stop()


def test_deactivate_endpoint_without_account(tmp_path: Path) -> None:
    app = create_app(
        Settings.from_env({"TRADING_DATA_DIR": str(tmp_path)}), auto_connect_exness=False
    )
    with TestClient(app) as client:
        resp = client.post("/v1/trading/accounts/deactivate")
        assert resp.status_code == 200
        assert resp.json()["connectionStatus"] == "not_configured"
