"""Trading MCP server (/mcp/trading): protocol, sessions, scopes, redaction, provider mapping."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config import Settings
from app.mcp.provider import (
    GatewayBridge,
    McpNotFound,
    McpToolError,
    RuntimeMcpProvider,
    TradingMcpProvider,
    estimate_ratchet,
    parse_wib_bound,
    trade_stats,
)
from app.mcp.schemas import REDACTED, TOOLS, WRITE_TOOLS, mask_phone, redact
from app.mcp.trading_server import build_mcp_trading_router
from app.runtime import TradingRuntime

EXPECTED_TOOLS = {
    "list_exness_accounts",
    "get_live_market_snapshot",
    "get_account_portfolio",
    "get_open_positions",
    "get_pending_orders",
    "get_paired_trade_history",
    "get_chart_candles_and_indicators",
    "get_indicator_settings",
    "get_all_strategies",
    "propose_strategy_update",
    "get_risk_guard_and_ratchet_config",
    "get_autopilot_telemetry",
    "query_desk_events",
    "get_research_journal_and_hypotheses",
    "list_backtest_reports",
    "get_backtest_report_detail",
    "run_backtest_simulation",
    "get_ai_model_routing_config",
}


class FakeProvider:
    """In-memory provider recording calls; feeds secrets to test redaction."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    def _rec(self, name: str, payload: Any = None) -> None:
        self.calls.append((name, payload))

    def sensitive_values(self) -> tuple[str, ...]:
        return ("literal-exness-secret-value",)

    async def list_exness_accounts(self) -> dict[str, Any]:
        self._rec("list_exness_accounts")
        return {
            "activeAccount": {
                "accountIdMasked": "****1234",
                "apiKey": "EXN-KEY-123456",
                "api_secret": "EXN-SECRET-999",
                "note": "uses literal-exness-secret-value internally",
            },
            "owner": {"phone": "+6281234567890", "label": "hubungi 081234567890"},
        }

    async def get_live_market_snapshot(self, symbol: str | None) -> dict[str, Any]:
        self._rec("get_live_market_snapshot", symbol)
        return {"instrument": symbol or "XAUUSD", "quote": {"bid": "2650.10", "ask": "2650.30"}}

    async def get_account_portfolio(self) -> dict[str, Any]:
        self._rec("get_account_portfolio")
        return {"money": {"balance": {"account": "1000.00", "usd": "1000.00", "idr": None}}}

    async def get_open_positions(self) -> dict[str, Any]:
        self._rec("get_open_positions")
        return {"items": [{"id": "p1", "origin": "AI", "peakFloatingPnLUsd": "3.10"}]}

    async def get_pending_orders(self) -> dict[str, Any]:
        self._rec("get_pending_orders")
        return {"items": []}

    async def get_paired_trade_history(self, **kw: Any) -> dict[str, Any]:
        self._rec("get_paired_trade_history", kw)
        return {"stats": {"count": 0}, "trades": []}

    async def get_chart_candles_and_indicators(
        self, symbol: str | None, timeframe: str, limit: int
    ) -> dict[str, Any]:
        self._rec("get_chart_candles_and_indicators", (symbol, timeframe, limit))
        return {"timeframe": timeframe, "candles": []}

    async def get_indicator_settings(self) -> dict[str, Any]:
        self._rec("get_indicator_settings")
        return {"settings": {"atrPeriod": 14}, "revision": 1}

    async def update_indicator_settings(
        self, patch: dict[str, Any], expected_revision: int | None
    ) -> dict[str, Any]:
        self._rec("update_indicator_settings", (patch, expected_revision))
        return {"settings": patch, "revision": 2}

    async def get_all_strategies(self, instrument: str | None) -> dict[str, Any]:
        self._rec("get_all_strategies", instrument)
        return {"general": {"markdown": "# Umum"}, "profiles": {}}

    async def get_strategy_document(self, scope: str, profile_key: str | None) -> dict[str, Any]:
        self._rec("get_strategy_document", (scope, profile_key))
        if profile_key == "nope":
            raise McpNotFound("Profil strategi tidak dikenal: nope")
        return {"docKey": scope if scope == "general" else f"profile:{profile_key}"}

    async def propose_strategy_update(self, **kw: Any) -> dict[str, Any]:
        self._rec("propose_strategy_update", kw)
        return {"proposal": {"id": "prop-1", "status": "pending"}}

    async def get_risk_guard_and_ratchet_config(self, instrument: str | None) -> dict[str, Any]:
        self._rec("get_risk_guard_and_ratchet_config", instrument)
        return {"riskLimits": {}}

    async def get_autopilot_telemetry(self, log_limit: int) -> dict[str, Any]:
        self._rec("get_autopilot_telemetry", log_limit)
        return {"state": {}}

    async def query_desk_events(self, filters: dict[str, Any]) -> dict[str, Any]:
        self._rec("query_desk_events", filters)
        return {"items": [{"event": "x", "waDeliveryDetail": {"recipient": "6281298765432"}}]}

    async def get_research_journal_and_hypotheses(self, **kw: Any) -> dict[str, Any]:
        self._rec("get_research_journal_and_hypotheses", kw)
        if kw.get("wib_date") == "2026-01-01":
            raise McpNotFound("Jurnal riset 2026-01-01 belum ada.")
        return {"journals": [{"wibDate": kw.get("wib_date")}], "hypotheses": []}

    async def list_backtest_reports(self, limit: int, symbol: str | None) -> dict[str, Any]:
        self._rec("list_backtest_reports", (limit, symbol))
        return {"items": []}

    async def get_backtest_report_detail(self, run_id: str, max_decisions: int) -> dict[str, Any]:
        self._rec("get_backtest_report_detail", (run_id, max_decisions))
        return {"id": run_id, "status": "done"}

    async def run_backtest_simulation(self, params: dict[str, Any]) -> dict[str, Any]:
        self._rec("run_backtest_simulation", params)
        return {"run": {"id": "bt-1", "status": "queued"}}

    async def get_ai_model_routing_config(self) -> dict[str, Any]:
        self._rec("get_ai_model_routing_config")
        raise McpToolError("AI router: endpoint Gateway belum tersedia (HTTP 404).")

    async def update_ai_model_routing_config(self, config: dict[str, Any]) -> dict[str, Any]:
        self._rec("update_ai_model_routing_config", config)
        return {"config": config}


def _client(provider: Any | None = None) -> tuple[TestClient, FakeProvider]:
    prov = provider or FakeProvider()
    app = FastAPI()
    app.include_router(build_mcp_trading_router(prov))
    return TestClient(app), prov


def _headers(scope: str = "read_only", tok: str = "tok-1", **extra: str) -> dict[str, str]:
    h = {
        "X-Nyx-Mcp-Scope": scope,
        "X-Nyx-Mcp-Token-Id": tok,
        "Accept": "application/json, text/event-stream",
    }
    h.update(extra)
    return h


def _init(
    client: TestClient, scope: str = "read_only", version: str = "2025-06-18", tok: str = "tok-1"
) -> tuple[str, dict[str, Any]]:
    resp = client.post(
        "/mcp/trading",
        headers=_headers(scope, tok),
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": version,
                "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "0"},
            },
        },
    )
    assert resp.status_code == 200
    sid = resp.headers["Mcp-Session-Id"]
    client.post(
        "/mcp/trading",
        headers=_headers(scope, tok, **{"Mcp-Session-Id": sid}),
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    return sid, resp.json()


def _rpc(
    client: TestClient,
    sid: str,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    scope: str = "read_only",
    tok: str = "tok-1",
    req_id: int = 7,
) -> dict[str, Any]:
    resp = client.post(
        "/mcp/trading",
        headers=_headers(
            scope, tok, **{"Mcp-Session-Id": sid, "MCP-Protocol-Version": "2025-06-18"}
        ),
        json={"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _call(client: TestClient, sid: str, name: str, args: dict[str, Any], **kw: Any) -> Any:
    return _rpc(client, sid, "tools/call", {"name": name, "arguments": args}, **kw)


# --------------------------------------------------------------------------------------------
# Protocol and sessions
# --------------------------------------------------------------------------------------------


def test_initialize_and_session_flow() -> None:
    client, _ = _client()
    sid, body = _init(client)
    result = body["result"]
    assert result["protocolVersion"] == "2025-06-18"
    assert result["serverInfo"]["name"] == "nyxholm-trading"
    assert result["serverInfo"]["version"]
    caps = result["capabilities"]
    assert caps["tools"] == {"listChanged": False}
    assert caps["prompts"] == {"listChanged": False}
    assert caps["resources"]["listChanged"] is False
    assert _rpc(client, sid, "ping")["result"] == {}

    # notification only -> 202 without body
    resp = client.post(
        "/mcp/trading",
        headers=_headers(**{"Mcp-Session-Id": sid}),
        json={"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {}},
    )
    assert resp.status_code == 202

    # DELETE ends the session; reuse is 404
    resp = client.delete("/mcp/trading", headers=_headers(**{"Mcp-Session-Id": sid}))
    assert resp.status_code == 204
    resp = client.post(
        "/mcp/trading",
        headers=_headers(**{"Mcp-Session-Id": sid}),
        json={"jsonrpc": "2.0", "id": 2, "method": "ping"},
    )
    assert resp.status_code == 404


def test_protocol_version_negotiation() -> None:
    client, _ = _client()
    _, body = _init(client, version="2025-03-26")
    assert body["result"]["protocolVersion"] == "2025-03-26"
    _, body = _init(client, version="1999-01-01")
    assert body["result"]["protocolVersion"] == "2025-06-18"

    sid, _ = _init(client)
    resp = client.post(
        "/mcp/trading",
        headers=_headers(**{"Mcp-Session-Id": sid, "MCP-Protocol-Version": "2000-01-01"}),
        json={"jsonrpc": "2.0", "id": 3, "method": "ping"},
    )
    assert resp.status_code == 400
    # Missing header falls back to 2025-03-26 (accepted)
    resp = client.post(
        "/mcp/trading",
        headers=_headers(**{"Mcp-Session-Id": sid}),
        json={"jsonrpc": "2.0", "id": 4, "method": "ping"},
    )
    assert resp.status_code == 200


def test_unknown_or_missing_session() -> None:
    client, _ = _client()
    resp = client.post(
        "/mcp/trading",
        headers=_headers(**{"Mcp-Session-Id": "does-not-exist"}),
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert resp.status_code == 404
    resp = client.post(
        "/mcp/trading", headers=_headers(), json={"jsonrpc": "2.0", "id": 1, "method": "ping"}
    )
    assert resp.status_code == 400
    # A session is bound to the token that created it
    sid, _ = _init(client, tok="tok-A")
    resp = client.post(
        "/mcp/trading",
        headers=_headers(tok="tok-B", **{"Mcp-Session-Id": sid}),
        json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
    )
    assert resp.status_code == 404
    assert (
        client.delete("/mcp/trading", headers=_headers(**{"Mcp-Session-Id": "x"})).status_code
        == 404
    )


def test_get_is_405_and_parse_error() -> None:
    client, _ = _client()
    assert client.get("/mcp/trading", headers={"Accept": "text/event-stream"}).status_code == 405
    resp = client.post(
        "/mcp/trading",
        headers=_headers(**{"Content-Type": "application/json"}),
        content=b"{not json",
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == -32700


def test_batch_request() -> None:
    client, prov = _client()
    sid, _ = _init(client)
    resp = client.post(
        "/mcp/trading",
        headers=_headers(**{"Mcp-Session-Id": sid}),
        json=[
            {"jsonrpc": "2.0", "id": 10, "method": "ping"},
            {"jsonrpc": "2.0", "method": "notifications/progress", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {"name": "get_pending_orders", "arguments": {}},
            },
            {"jsonrpc": "2.0", "id": 12, "method": "nope/unknown"},
        ],
    )
    assert resp.status_code == 200
    replies = {r["id"]: r for r in resp.json()}
    assert set(replies) == {10, 11, 12}
    assert replies[10]["result"] == {}
    assert replies[11]["result"]["isError"] is False
    assert replies[12]["error"]["code"] == -32601
    assert ("get_pending_orders", None) in prov.calls


def test_tools_list_contains_all_tools() -> None:
    client, _ = _client()
    sid, _ = _init(client)
    tools = _rpc(client, sid, "tools/list")["result"]["tools"]
    names = {t["name"] for t in tools}
    assert names == EXPECTED_TOOLS
    assert len(TOOLS) == len(EXPECTED_TOOLS)
    for t in tools:
        assert t["inputSchema"]["type"] == "object"
        assert t["description"]
        assert t["annotations"]["readOnlyHint"] is (t["name"] not in WRITE_TOOLS)
    hist = next(t for t in tools if t["name"] == "get_paired_trade_history")
    assert {"from_wib", "to_wib", "instrument", "direction", "origin", "session"} <= set(
        hist["inputSchema"]["properties"]
    )


# --------------------------------------------------------------------------------------------
# Scopes, validation, redaction
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("run_backtest_simulation", {"params": {"fromTs": 1, "toTs": 2}}),
        ("propose_strategy_update", {"scope": "general", "markdown": "# x"}),
    ],
)
def test_read_only_scope_blocks_write_tools(tool: str, args: dict[str, Any]) -> None:
    client, prov = _client()
    sid, _ = _init(client, scope="read_only")
    body = _call(client, sid, tool, args)
    assert body["error"]["code"] == -32001
    assert body["error"]["message"] == "scope tidak mengizinkan"
    assert not [c for c in prov.calls if c[0] == tool]


def test_write_scope_allows_writes_and_session_scope_cannot_be_widened() -> None:
    client, prov = _client()
    sid, _ = _init(client, scope="read_backtest_proposals")
    body = _call(
        client,
        sid,
        "propose_strategy_update",
        {"scope": "profile", "profileKey": "pro", "markdown": "# Pro", "rationale": "data"},
        scope="read_backtest_proposals",
    )
    assert body["result"]["structuredContent"]["proposal"]["status"] == "pending"
    name, kw = prov.calls[-1]
    assert name == "propose_strategy_update"
    assert kw["profile_key"] == "pro" and kw["created_by"] == "mcp:tok-1"

    # Gateway later reports read_only for the same session: write is blocked again.
    body = _call(client, sid, "run_backtest_simulation", {"params": {}}, scope="read_only")
    assert body["error"]["code"] == -32001

    # A read_only session never gets widened by a header.
    sid_ro, _ = _init(client, scope="read_only")
    body = _call(
        client, sid_ro, "run_backtest_simulation", {"params": {}}, scope="read_backtest_proposals"
    )
    assert body["error"]["code"] == -32001


def test_invalid_arguments_and_unknown_tool() -> None:
    client, _ = _client()
    sid, _ = _init(client)
    body = _call(client, sid, "get_chart_candles_and_indicators", {"timeframe": "W1"})
    assert body["error"]["code"] == -32602
    body = _call(client, sid, "get_pending_orders", {"unexpected": 1})
    assert body["error"]["code"] == -32602
    body = _call(client, sid, "place_order", {})
    assert body["error"]["code"] == -32602


def test_secret_redaction_in_tool_output() -> None:
    client, _ = _client()
    sid, _ = _init(client)
    body = _call(client, sid, "list_exness_accounts", {})
    result = body["result"]
    text = result["content"][0]["text"]
    assert result["content"][0]["type"] == "text"
    for leaked in (
        "EXN-KEY-123456",
        "EXN-SECRET-999",
        "literal-exness-secret-value",
        "6281234567890",
        "081234567890",
    ):
        assert leaked not in text
    data = result["structuredContent"]
    assert data["activeAccount"]["apiKey"] == REDACTED
    assert data["activeAccount"]["api_secret"] == REDACTED
    assert data["activeAccount"]["accountIdMasked"] == "****1234"
    assert data["owner"]["phone"].startswith("+6281") and "*" in data["owner"]["phone"]
    assert json.loads(text) == data

    body = _call(client, sid, "query_desk_events", {"dateWib": "2026-12-12"})
    detail = body["result"]["structuredContent"]["items"][0]["waDeliveryDetail"]
    assert "6281298765432" not in detail["recipient"]


def test_redact_helpers() -> None:
    assert mask_phone("+6281234567890") == "+6281*******90"
    out = redact(
        {
            "token": "abc",
            "tokensIn": 1200,
            "price": "2650.12",
            "ts": 1764000000,
            "msg": "Bearer abcdefghijkl and nyx_mcp_ABCDEFGHIJKLMNOP",
        },
        secrets=["supersecret"],
    )
    assert out["token"] == REDACTED
    assert out["tokensIn"] == 1200
    assert out["price"] == "2650.12" and out["ts"] == 1764000000
    assert "abcdefghijkl" not in out["msg"] and "nyx_mcp_ABC" not in out["msg"]


# --------------------------------------------------------------------------------------------
# Tool happy paths, resources, prompts
# --------------------------------------------------------------------------------------------


def test_tool_calls_dispatch_to_provider() -> None:
    client, prov = _client()
    sid, _ = _init(client)
    body = _call(client, sid, "get_live_market_snapshot", {"symbol": "XAUUSD"})
    assert body["result"]["structuredContent"]["quote"]["bid"] == "2650.10"
    _call(client, sid, "get_chart_candles_and_indicators", {"timeframe": "D1", "limit": 50})
    assert ("get_chart_candles_and_indicators", (None, "D1", 50)) in prov.calls
    _call(
        client,
        sid,
        "get_paired_trade_history",
        {"from_wib": "2026-12-01", "to_wib": "2026-12-12", "direction": "buy", "session": "london"},
    )
    name, kw = prov.calls[-1]
    assert kw["from_wib"] == "2026-12-01" and kw["session"] == "london" and kw["limit"] == 200
    _call(client, sid, "get_autopilot_telemetry", {"logLimit": 5})
    assert prov.calls[-1] == ("get_autopilot_telemetry", 5)
    _call(client, sid, "get_backtest_report_detail", {"runId": "bt-9"})
    assert prov.calls[-1] == ("get_backtest_report_detail", ("bt-9", 200))
    _call(client, sid, "query_desk_events", {"from": "2026-12-01", "severity": "CRITICAL"})
    assert prov.calls[-1][1] == {"from": "2026-12-01", "severity": "CRITICAL", "limit": 100}

    body = _call(client, sid, "get_ai_model_routing_config", {})
    assert body["result"]["isError"] is True
    assert "404" in body["result"]["content"][0]["text"]
    assert "structuredContent" not in body["result"]


def test_resources_list_and_read() -> None:
    client, prov = _client()
    sid, _ = _init(client)
    uris = {r["uri"] for r in _rpc(client, sid, "resources/list")["result"]["resources"]}
    assert uris == {"nyx://accounts", "nyx://strategies/general", "nyx://events/today"}
    templates = _rpc(client, sid, "resources/templates/list")["result"]["resourceTemplates"]
    assert {t["uriTemplate"] for t in templates} == {
        "nyx://strategies/profile/{profileKey}",
        "nyx://backtest/{runId}",
        "nyx://journal/{wibDate}",
    }
    body = _rpc(client, sid, "resources/read", {"uri": "nyx://strategies/profile/pro"})
    content = body["result"]["contents"][0]
    assert content["mimeType"] == "application/json"
    assert json.loads(content["text"])["docKey"] == "profile:pro"

    body = _rpc(client, sid, "resources/read", {"uri": "nyx://accounts"})
    assert "EXN-KEY-123456" not in body["result"]["contents"][0]["text"]

    body = _rpc(client, sid, "resources/read", {"uri": "nyx://journal/2026-12-11"})
    assert json.loads(body["result"]["contents"][0]["text"])["journals"][0]["wibDate"] == (
        "2026-12-11"
    )
    body = _rpc(client, sid, "resources/read", {"uri": "nyx://backtest/bt-1"})
    assert json.loads(body["result"]["contents"][0]["text"])["id"] == "bt-1"
    _rpc(client, sid, "resources/read", {"uri": "nyx://events/today"})
    assert prov.calls[-1][0] == "query_desk_events"

    assert (
        _rpc(client, sid, "resources/read", {"uri": "nyx://journal/2026-01-01"})["error"]["code"]
        == -32002
    )
    assert (
        _rpc(client, sid, "resources/read", {"uri": "nyx://strategies/profile/nope"})["error"][
            "code"
        ]
        == -32002
    )
    assert _rpc(client, sid, "resources/read", {"uri": "nyx://nothing"})["error"]["code"] == -32002


def test_prompts_list_and_get() -> None:
    client, _ = _client()
    sid, _ = _init(client)
    prompts = _rpc(client, sid, "prompts/list")["result"]["prompts"]
    assert {p["name"] for p in prompts} == {
        "audit_trading_window",
        "analyze_chart_and_indicators",
        "review_and_improve_profile_strategy",
        "discover_market_maker_patterns",
    }
    body = _rpc(
        client,
        sid,
        "prompts/get",
        {
            "name": "audit_trading_window",
            "arguments": {"from_wib": "2026-12-01", "to_wib": "2026-12-07"},
        },
    )
    msg = body["result"]["messages"][0]
    assert msg["role"] == "user"
    assert "2026-12-01" in msg["content"]["text"]
    assert "get_paired_trade_history" in msg["content"]["text"]
    assert (
        _rpc(client, sid, "prompts/get", {"name": "audit_trading_window", "arguments": {}})[
            "error"
        ]["code"]
        == -32602
    )
    assert (
        _rpc(
            client,
            sid,
            "prompts/get",
            {"name": "discover_market_maker_patterns", "arguments": {"days": "90"}},
        )["error"]["code"]
        == -32602
    )
    body = _rpc(
        client,
        sid,
        "prompts/get",
        {"name": "review_and_improve_profile_strategy", "arguments": {"profileKey": "pro"}},
    )
    assert "propose_strategy_update" in body["result"]["messages"][0]["content"]["text"]


# --------------------------------------------------------------------------------------------
# Pure helpers
# --------------------------------------------------------------------------------------------


def test_wib_bounds_stats_and_ratchet_estimate() -> None:
    start = parse_wib_bound("2026-12-12", end=False)
    stop = parse_wib_bound("2026-12-12", end=True)
    assert start is not None and stop is not None
    assert start.isoformat() == "2026-12-11T17:00:00+00:00"
    assert (stop - start).total_seconds() == 86400
    at = parse_wib_bound("2026-12-12T14:30", end=False)
    assert at is not None and at.hour == 7 and at.minute == 30
    with pytest.raises(McpToolError):
        parse_wib_bound("12/12/2026", end=False)

    stats = trade_stats(
        [
            {"netPnl": "3.00", "direction": "buy", "session": "london", "exitReason": "tp"},
            {"netPnl": "-1.00", "direction": "sell", "session": "london", "exitReason": "sl"},
        ]
    )
    assert stats["count"] == 2 and stats["winRatePct"] == "50.0"
    assert stats["profitFactor"] == "3.00"
    assert stats["bySession"]["london"]["count"] == 2

    assert estimate_ratchet(0.5, "USD")["phase"] == "BREATHING"
    tick = estimate_ratchet(2.2, "USD")
    assert tick["phase"] == "TICK_RATCHET" and tick["lockedProfit"] is not None
    assert estimate_ratchet(12.0, "USD")["phase"] == "BIG_RUNNER"


# --------------------------------------------------------------------------------------------
# RuntimeMcpProvider against the demo runtime
# --------------------------------------------------------------------------------------------


def _settings(tmp_path: Path) -> Settings:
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
        gateway_ai_bridge_url="http://gateway.test:8091",
        bot_eval_cooldown_seconds=120,
        bot_loop_interval_seconds=60,
    )


class _FakeBacktest:
    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []

    def list_runs(self, limit: int = 50, symbol: str | None = None) -> list[dict[str, Any]]:
        return [{"id": "bt-1", "symbol": symbol or "XAUUSD", "status": "done"}][:limit]

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        if run_id != "bt-1":
            return None
        return {"id": "bt-1", "decisions": [{"seq": i} for i in range(10)], "trades": []}

    async def create_run(self, params: dict[str, Any], *, start: bool = True) -> dict[str, Any]:
        from app.backtest.service import BacktestRunParams

        BacktestRunParams.model_validate(params)
        self.created.append(params)
        return {"id": "bt-2", "status": "queued"}


class _FakeResearch:
    def get_journal(self, account_key: str, wib_date: str) -> dict[str, Any] | None:
        return (
            {"accountKey": account_key, "wibDate": wib_date} if wib_date == "2026-12-11" else None
        )

    def list_journals(
        self, account_key: str, date_from: str | None = None, date_to: str | None = None
    ) -> list[dict[str, Any]]:
        return [{"accountKey": account_key, "wibDate": "2026-12-11"}]

    def list_hypotheses(self, account_key: str, status: str | None = None) -> list[dict[str, Any]]:
        return [{"id": "h1", "status": status or "active"}]


def _gateway_transport(seen: list[httpx.Request]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path = request.url.path
        if path == "/internal/trading/events":
            return httpx.Response(
                200, json={"items": [{"id": "e1", "waDeliveryDetail": {"phone": "6281234567890"}}]}
            )
        if path == "/internal/trading/fx":
            return httpx.Response(200, json={"usdIdr": 16250.0, "source": "test"})
        return httpx.Response(404, text="not found")

    return httpx.MockTransport(handler)


async def test_runtime_provider_maps_real_runtime_methods(tmp_path: Path) -> None:
    rt = TradingRuntime(_settings(tmp_path))
    seen: list[httpx.Request] = []
    backtest = _FakeBacktest()
    provider = RuntimeMcpProvider(
        rt,
        backtest=backtest,
        research=_FakeResearch(),
        gateway=GatewayBridge("http://gateway.test:8091", transport=_gateway_transport(seen)),
    )
    assert isinstance(provider, TradingMcpProvider)

    accounts = await provider.list_exness_accounts()
    assert accounts["activeMode"] == "demo_sim"
    assert accounts["symbols"] is None and accounts["symbolsError"]
    assert "XAUUSD" in accounts["tradableInstruments"]

    settings = await provider.get_indicator_settings()
    assert settings["settings"]["emaPeriods"] == [20, 50, 200]
    updated = await provider.update_indicator_settings({"atrPeriod": 21}, settings["revision"])
    assert updated["settings"]["atrPeriod"] == 21 and updated["settings"]["rsiPeriod"] == 14
    with pytest.raises(McpToolError):
        await provider.update_indicator_settings({"emaPeriods": [50, 20, 200]}, None)
    with pytest.raises(McpToolError):
        await provider.update_indicator_settings({"atrPeriod": 30}, 0)

    strategies = await provider.get_all_strategies(None)
    assert strategies["activeProfileKey"] in strategies["profileKeys"]
    assert "compiledPrompt" in strategies["compiledRuntimePrompt"]
    proposal = await provider.propose_strategy_update(
        scope="profile", profile_key="pro", markdown="# Pro\nuji", rationale="r", created_by="mcp:t"
    )
    assert proposal["proposal"]["status"] == "pending"
    with pytest.raises(McpToolError):
        await provider.propose_strategy_update(
            scope="profile", profile_key="bogus", markdown="# x", rationale="", created_by="mcp"
        )

    risk = await provider.get_risk_guard_and_ratchet_config(None)
    assert risk["instrument"] == "XAUUSD"
    assert risk["killSwitch"]["active"] is False
    assert risk["ratchet"]["moneyCurve"]["steps"]

    telemetry = await provider.get_autopilot_telemetry(5)
    assert "phase" in telemetry["state"]
    assert isinstance(telemetry["recentDecisions"], list)

    assert (await provider.get_open_positions())["items"] == []
    assert (await provider.get_pending_orders())["items"] == []
    hist = await provider.get_paired_trade_history(
        from_wib="2026-12-01",
        to_wib=None,
        instrument=None,
        direction=None,
        origin=None,
        session=None,
        limit=10,
    )
    assert hist["stats"]["count"] == 0 and hist["trades"] == []

    portfolio = await provider.get_account_portfolio()
    assert portfolio["mode"] == "demo_sim"
    assert portfolio["fx"]["usdIdr"] == 16250.0
    assert portfolio["money"]["balance"]["idr"] is not None

    snap = await provider.get_live_market_snapshot(None)
    assert snap["instrument"] == "XAUUSD" and snap["session"]["wib"]
    with pytest.raises(McpToolError):
        await provider.get_live_market_snapshot("BTCUSD")
    with pytest.raises(McpToolError):
        await provider.get_chart_candles_and_indicators("ETHUSD", "M15", 50)

    events = await provider.query_desk_events({"dateWib": "2026-12-12", "limit": 5})
    assert events["items"][0]["id"] == "e1"
    ev_req = next(r for r in seen if r.url.path == "/internal/trading/events")
    # The Gateway filters on dateWib (deskQueryFromRequest); "date" would be ignored.
    assert ev_req.url.params["dateWib"] == "2026-12-12" and "cursor" not in ev_req.url.params
    assert "date" not in ev_req.url.params
    with pytest.raises(McpToolError, match="404"):
        await provider.get_ai_model_routing_config()

    research = await provider.get_research_journal_and_hypotheses(
        wib_date="2026-12-11", date_from=None, date_to=None, hypothesis_status=None
    )
    assert research["journals"][0]["wibDate"] == "2026-12-11"
    with pytest.raises(McpNotFound):
        await provider.get_research_journal_and_hypotheses(
            wib_date="2026-12-10", date_from=None, date_to=None, hypothesis_status=None
        )

    assert (await provider.list_backtest_reports(5, None))["items"][0]["id"] == "bt-1"
    detail = await provider.get_backtest_report_detail("bt-1", 3)
    assert len(detail["decisions"]) == 3 and detail["decisionsTotal"] == 10
    with pytest.raises(McpNotFound):
        await provider.get_backtest_report_detail("missing", 3)
    with pytest.raises(McpToolError):
        await provider.run_backtest_simulation({"fromTs": 10, "toTs": 5})
    run = await provider.run_backtest_simulation({"fromTs": 1_700_000_000, "toTs": 1_700_086_400})
    assert run["run"]["status"] == "queued" and backtest.created

    # Without injection the runtime's own BacktestWiring.service is used.
    no_extras = RuntimeMcpProvider(rt, gateway=GatewayBridge(""))
    assert (await no_extras.list_backtest_reports(5, None))["items"] == []
    with pytest.raises(McpNotFound):
        await no_extras.get_backtest_report_detail("missing", 3)
    with pytest.raises(McpToolError):
        await no_extras.get_research_journal_and_hypotheses(
            wib_date=None, date_from=None, date_to=None, hypothesis_status=None
        )
    with pytest.raises(McpToolError, match="belum dikonfigurasi"):
        await no_extras.query_desk_events({})
    assert (await no_extras.get_account_portfolio())["fx"] is None


def test_runtime_provider_through_http_router(tmp_path: Path) -> None:
    rt = TradingRuntime(_settings(tmp_path))
    seen: list[httpx.Request] = []
    provider = RuntimeMcpProvider(
        rt, gateway=GatewayBridge("http://gateway.test:8091", transport=_gateway_transport(seen))
    )
    client, _ = _client(provider)
    sid, _ = _init(client)
    body = _call(client, sid, "get_risk_guard_and_ratchet_config", {})
    assert body["result"]["isError"] is False
    body = _call(client, sid, "query_desk_events", {"dateWib": "2026-12-12"})
    text = body["result"]["content"][0]["text"]
    assert "6281234567890" not in text
    body = _call(client, sid, "list_backtest_reports", {})
    assert body["result"]["structuredContent"] == {"items": []}
    body = _call(client, sid, "get_research_journal_and_hypotheses", {})
    assert body["result"]["isError"] is True


async def test_runtime_provider_chart_with_candles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.schemas.trading import TradingCandle, TradingCandlesResponse

    rt = TradingRuntime(_settings(tmp_path))
    step = {"M15": 900, "H1": 3600, "H4": 14400}

    async def fake_candles(timeframe: str, count: int = 200, **_: Any) -> TradingCandlesResponse:
        sec = step[timeframe]
        items = []
        price = 2600.0
        for i in range(count):
            o = price
            price += 1.2 if i % 4 else -0.8
            items.append(
                TradingCandle(
                    time=1_764_000_000 + i * sec,
                    open=f"{o:.2f}",
                    high=f"{max(o, price) + 0.5:.2f}",
                    low=f"{min(o, price) - 0.5:.2f}",
                    close=f"{price:.2f}",
                    volume="100",
                )
            )
        return TradingCandlesResponse(
            instrument="XAUUSD", timeframe=timeframe, source="test", items=items
        )

    monkeypatch.setattr(rt.demo, "get_candles", fake_candles)
    provider = RuntimeMcpProvider(rt, gateway=GatewayBridge(""))
    m15 = await provider.get_chart_candles_and_indicators("XAUUSD", "M15", 220)
    assert len(m15["candles"]) == 220
    assert m15["indicators"]["ema20"] and m15["indicators"]["ema200"]
    assert m15["indicators"]["atr14"] and m15["indicators"]["rsi14"]
    assert m15["trendContext"] == m15["indicators"]["trendBias"]
    assert set(m15["structures"]) >= {"liquidityZones", "volumeProfile"}
    assert {"planVisuals", "markers"} <= set(m15["aiPlanAndTradeMarkers"])
    d1 = await provider.get_chart_candles_and_indicators(None, "D1", 20)
    assert d1["timeframe"] == "D1" and 0 < len(d1["candles"]) <= 20
    assert d1["candles"][1]["time"] - d1["candles"][0]["time"] == 86400
