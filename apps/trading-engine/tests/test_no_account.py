"""The engine before an Exness account is connected: market data works, orders are refused."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.domain import TickSnapshot
from app.main import create_app
from tests.pg import engine_settings


@pytest.fixture
def client(tmp_path: Path):
    app = create_app(
        engine_settings(tmp_path), auto_connect_exness=False
    )
    with TestClient(app) as c:
        yield c


async def _publish(client: TestClient) -> None:
    now = datetime.now(UTC)
    await client.app.state.runtime.market_data.publish_tick(
        TickSnapshot(
            instrument="XAUUSD", bid=Decimal("3650.00"), ask=Decimal("3650.20"), point_digits=2,
            source_timestamp=now, observed_at=now, source="exness_ws",
        )
    )


def test_status_and_lists_are_empty_not_invented(client: TestClient) -> None:
    status = client.get("/v1/trading/status").json()
    assert status["mode"] == "none" and status["realAccountConfigured"] is False
    for path in ("positions", "orders", "history"):
        res = client.get(f"/v1/trading/{path}")
        assert res.status_code == 200, res.text
        assert res.json()["items"] == []


def test_chart_data_still_works(client: TestClient) -> None:
    client.portal.call(_publish, client)
    res = client.get("/v1/trading/candles", params={"timeframe": "M5", "count": 10})
    assert res.status_code == 200, res.text
    assert res.json()["items"]
    assert client.get("/v1/trading/python-bots").status_code == 200


def test_prices_keep_streaming(client: TestClient) -> None:
    with client.websocket_connect("/v1/trading/ws") as ws:
        assert ws.receive_json()["status"]["mode"] == "none"
        for _ in range(2):
            client.portal.call(_publish, client)
            while (message := ws.receive_json())["type"] != "tick":
                pass
            assert message["quote"]["bid"] == "3650.00"
            assert "account" not in message


def test_account_and_orders_answer_409(client: TestClient) -> None:
    client.portal.call(_publish, client)
    order = {"side": "buy", "volume": "0.01", "stopLoss": "3645.00"}
    for res in (
        client.get("/v1/trading/account"),
        client.post("/v1/trading/positions", json=order),
    ):
        assert res.status_code == 409, res.text
        assert res.json()["code"] == "no_exness_account"
        assert "Hubungkan akun Exness" in res.text


def test_bots_and_kill_switch_do_not_crash(client: TestClient) -> None:
    client.portal.call(_publish, client)
    base = "/v1/trading/python-bots/mm_hunter"
    body = {"executionMode": "live", "confirmLive": True}
    assert client.post(f"{base}/start", json=body).status_code == 200
    out = client.post(f"{base}/run-once", json={"instrument": "XAUUSD"}).json()
    assert out["results"][0]["skipReason"] == "BLOCKED_MODE_MISMATCH"
    res = client.post("/v1/trading/kill-switch", json={"reason": "uji"})
    assert res.status_code == 200, res.text
    assert res.json()["closedPositions"] == 0 and res.json()["errors"] == []


def test_a_quiet_socket_sends_a_heartbeat(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr("app.api.router.WS_HEARTBEAT_SECONDS", 0.2)
    with client.websocket_connect("/v1/trading/ws") as ws:
        assert ws.receive_json()["type"] == "status"
        assert ws.receive_json() == {"type": "ping"}


def test_a_broker_change_sends_positions_and_orders(client: TestClient) -> None:
    rt = client.app.state.runtime
    with client.websocket_connect("/v1/trading/ws") as ws:
        assert ws.receive_json()["type"] == "status"
        client.portal.call(rt._on_exness_event, {"event_type": "position_event"})  # noqa: SLF001
        while (message := ws.receive_json())["type"] != "trading":
            pass
        assert message == {"type": "trading", "positions": [], "orders": []}
