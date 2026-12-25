"""MCP router terpasang di app engine nyata dan jembatan stdio sebagai klien (butir A, Fase 4).

Rantai penuh Gateway (token, scope, redaksi) + engine nyata + bridge diuji di
``apps/gateway/internal/server/mcp_trading_e2e_test.go``. Tes ini menutup sisi engine tanpa Go:
app dari ``create_app`` dilayani uvicorn di port acak, bridge dijalankan sebagai proses terpisah.
"""

from __future__ import annotations

import http.server
import json
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.mcp.provider import RuntimeMcpProvider
from app.mcp.wiring import ENGINE_NOT_READY, AppStateMcpProvider

ROOT = Path(__file__).resolve().parents[1]
BRIDGE = ROOT / "scripts" / "mcp_stdio_bridge.py"
FAKE_KEY = "EXN-PYTEST-FAKE-KEY-5c1d"
FAKE_SECRET = "EXN-PYTEST-FAKE-SECRET-8e2f"  # noqa: S105 - nilai palsu
FAKE_JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJvd25lciJ9.c2lnbmF0dXJlLXBhbHN1"
PHONE = "081298765432"
INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t"}},
}


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        env="test",
        log_level="warning",
        http_host="127.0.0.1",
        http_port=0,
        data_dir=tmp_path,
        instrument="XAUUSD",
        exness_discovery_base_url="",
        exness_api_key=FAKE_KEY,
        exness_api_secret=FAKE_SECRET,
        exness_account_id="",
        egress_proxy_url="",
        hermes_base_url="",
        hermes_api_key="",
        hermes_model="hermes-agent",
        gateway_ai_bridge_url="",
    )


def _serve(app: Any) -> Iterator[str]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="on"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("uvicorn tidak mulai")
        time.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.fixture
def engine_url(tmp_path: Path) -> Iterator[str]:
    app = create_app(_settings(tmp_path), auto_connect_exness=False)
    app.state.runtime.strategies.create_proposal(
        "general",
        None,
        f"# Usulan uji\n\nKunci {FAKE_KEY}, rahasia {FAKE_SECRET}, sesi {FAKE_JWT}, WA {PHONE}.",
        rationale=f"telepon {PHONE}",
        created_by="pytest",
    )
    yield from _serve(app)


def _bridge(url: str, *messages: dict[str, Any], token: str = "nyx_mcp_pytest") -> list[dict]:  # noqa: S107
    env = {
        **os.environ,
        "NYX_MCP_URL": url,
        "NYX_MCP_TOKEN": token,
        "NYX_MCP_TIMEOUT": "30",
    }
    proc = subprocess.run(  # noqa: S603 - fixed script, test-only
        [sys.executable, str(BRIDGE)],
        input="\n".join(json.dumps(m) for m in messages) + "\n",
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=True,
    )
    out = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    assert all(m.get("jsonrpc") == "2.0" for m in out), proc.stdout
    return out


def test_bridge_calls_tools_on_real_engine_router(engine_url: str) -> None:
    out = _bridge(
        f"{engine_url}/mcp/trading",
        INIT,
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "get_all_strategies", "arguments": {}},
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "run_backtest_simulation", "arguments": {"params": {}}},
        },
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "list_backtest_reports", "arguments": {}},
        },
    )
    by_id = {m["id"]: m for m in out}
    assert by_id[1]["result"]["serverInfo"]["name"] == "nyxholm-trading"
    assert len(by_id[2]["result"]["tools"]) == 18
    call = by_id[3]["result"]
    assert call["isError"] is False
    text = call["content"][0]["text"]
    assert "Usulan uji" in text and "[disamarkan]" in text and "0812******32" in text
    raw = json.dumps(out)
    for leaked in (FAKE_KEY, FAKE_SECRET, FAKE_JWT, PHONE):
        assert leaked not in raw
    # Tanpa header scope dari Gateway, engine memakai read_only: tool tulis ditolak.
    err = by_id[4]["error"]
    assert err["code"] == -32001 and err["message"] == "scope tidak mengizinkan"
    # Provider membaca layanan backtest runtime (bukan error "belum terpasang").
    assert by_id[5]["result"]["isError"] is False
    assert by_id[5]["result"]["structuredContent"] == {"items": []}


class _ProblemHandler(http.server.BaseHTTPRequestHandler):
    status = 401

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        body = json.dumps({"status": self.status, "title": "Unauthorized"}).encode()
        self.send_response(self.status)
        self.send_header("Content-Type", "application/problem+json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_a: Any) -> None:
        return


@pytest.mark.parametrize(("status", "needle"), [(401, "dicabut"), (429, "Batas laju")])
def test_bridge_turns_gateway_problem_into_jsonrpc_error(status: int, needle: str) -> None:
    handler = type("H", (_ProblemHandler,), {"status": status})
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        out = _bridge(f"http://127.0.0.1:{srv.server_port}/mcp/trading", INIT)
    finally:
        srv.shutdown()
    assert len(out) == 1
    assert out[0]["id"] == 1 and out[0]["error"]["code"] == -32001
    assert needle in out[0]["error"]["message"]


def test_app_state_provider_tracks_runtime_research_and_backtest(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path), auto_connect_exness=False)
    holder = AppStateMcpProvider(app)
    before = holder.provider()
    assert isinstance(before, RuntimeMcpProvider)
    assert before._backtest is app.state.runtime.backtest.service
    assert before._research is None  # riset dipasang di lifespan
    with TestClient(app):
        during = holder.provider()
        assert during is not before
        assert during._research is app.state.runtime.research
        assert holder.provider() is during  # cache dipakai selama runtime dan riset sama
    assert FAKE_KEY in holder.sensitive_values()


def test_router_answers_engine_not_ready_without_runtime(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path), auto_connect_exness=False)
    app.state.runtime = None
    holder = AppStateMcpProvider(app)
    assert holder.sensitive_values() == ()
    client = TestClient(app)  # tanpa lifespan: runtime tetap kosong
    hdr = {"Accept": "application/json", "X-Nyx-Mcp-Token-Id": "t1"}
    init = client.post("/mcp/trading", json=INIT, headers=hdr)
    assert init.status_code == 200
    sid = init.headers["Mcp-Session-Id"]
    res = client.post(
        "/mcp/trading",
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "list_exness_accounts", "arguments": {}},
        },
        headers={**hdr, "Mcp-Session-Id": sid, "MCP-Protocol-Version": "2025-06-18"},
    )
    body = res.json()["result"]
    assert body["isError"] is True
    assert ENGINE_NOT_READY in body["content"][0]["text"]
