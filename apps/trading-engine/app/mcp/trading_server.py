"""MCP Streamable HTTP server (spec 2025-06-18, accepts 2025-03-26) at ``/mcp/trading``.

The Gateway terminates the public Bearer token and forwards to this engine path with
``X-Nyx-Mcp-Scope`` (``read_only`` | ``read_backtest_proposals``) and ``X-Nyx-Mcp-Token-Id``.
This router:

* answers JSON-RPC requests, notifications and batches over ``POST`` with ``application/json``;
* issues ``Mcp-Session-Id`` on ``initialize``, then requires it (400 when missing, 404 when
  unknown or bound to another token); ``DELETE`` ends a session; ``GET`` is 405 (no
  server-initiated stream);
* enforces the scope before every write tool (JSON-RPC error -32001);
* redacts secrets and masks phone numbers in every result as a second line of defence.

Wiring: ``app.include_router(build_mcp_trading_router(RuntimeMcpProvider(runtime, ...)))``.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from app.mcp.provider import McpNotFound, McpToolError, TradingMcpProvider
from app.mcp.schemas import (
    KNOWN_SCOPES,
    PROMPTS,
    PROMPTS_BY_NAME,
    RESOURCE_TEMPLATES,
    RESOURCES,
    SCOPE_READ_ONLY,
    TOOLS,
    TOOLS_BY_NAME,
    redact,
    scope_allows,
)
from app.timeutil import wib_date_str

logger = logging.getLogger("nyxholm.trading.mcp.http")

MCP_PATH = "/mcp/trading"
SERVER_NAME = "nyxholm-trading"
SERVER_VERSION = "1.0.0"
LATEST_PROTOCOL = "2025-06-18"
SUPPORTED_PROTOCOLS: tuple[str, ...] = ("2025-06-18", "2025-03-26")
DEFAULT_HEADER_PROTOCOL = "2025-03-26"
MAX_SESSIONS = 256
SESSION_TTL_SECONDS = 12 * 3600
MAX_BATCH = 32

SCOPE_HEADER = "X-Nyx-Mcp-Scope"
TOKEN_HEADER = "X-Nyx-Mcp-Token-Id"  # noqa: S105 - header name, not a secret
SESSION_HEADER = "Mcp-Session-Id"
PROTOCOL_HEADER = "MCP-Protocol-Version"

ERR_PARSE = -32700
ERR_INVALID_REQUEST = -32600
ERR_METHOD_NOT_FOUND = -32601
ERR_INVALID_PARAMS = -32602
ERR_INTERNAL = -32603
ERR_SCOPE = -32001
ERR_RESOURCE_NOT_FOUND = -32002

INSTRUCTIONS = (
    "Server MCP Nyxholm Trading. Data akun, pasar, posisi, riwayat, strategi, risk guard, "
    "autopilot, event desk, riset dan backtest. Semua waktu laporan memakai WIB (UTC+7). "
    "Tidak ada tool untuk membuka, mengubah atau menutup posisi. Tool tulis (backtest, "
    "usulan strategi, pengaturan indikator, routing AI) membutuhkan scope "
    "read_backtest_proposals."
)


class RpcError(Exception):
    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


@dataclass
class McpSession:
    session_id: str
    protocol_version: str
    token_id: str
    scope: str
    created_at: float = field(default_factory=time.monotonic)
    last_seen: float = field(default_factory=time.monotonic)
    initialized: bool = False


@dataclass
class CallContext:
    scope: str
    token_id: str
    session: McpSession | None


def _scope_from(request: Request) -> str:
    raw = (request.headers.get(SCOPE_HEADER) or "").strip().lower()
    return raw if raw in KNOWN_SCOPES else SCOPE_READ_ONLY


def _error(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _negotiate(requested: Any) -> str:
    return requested if requested in SUPPORTED_PROTOCOLS else LATEST_PROTOCOL


def _validation_detail(exc: ValidationError) -> list[dict[str, Any]]:
    return [
        {"loc": list(e["loc"]), "msg": e["msg"], "type": e["type"]}
        for e in exc.errors(include_url=False, include_context=False)
    ]


class McpTradingServer:
    """Protocol core, independent of FastAPI so tests can drive it directly."""

    def __init__(self, provider: TradingMcpProvider, *, max_sessions: int = MAX_SESSIONS) -> None:
        self.provider = provider
        self.max_sessions = max_sessions
        self.sessions: OrderedDict[str, McpSession] = OrderedDict()

    # ---- sessions ----------------------------------------------------------------------------
    def _prune(self) -> None:
        now = time.monotonic()
        for sid in [s for s, v in self.sessions.items() if now - v.last_seen > SESSION_TTL_SECONDS]:
            self.sessions.pop(sid, None)
        while len(self.sessions) > self.max_sessions:
            self.sessions.popitem(last=False)

    def new_session(self, protocol_version: str, token_id: str, scope: str) -> McpSession:
        sid = uuid.uuid4().hex + uuid.uuid4().hex[:8]
        sess = McpSession(sid, protocol_version, token_id, scope)
        self.sessions[sid] = sess
        self._prune()
        return sess

    def lookup(self, session_id: str, token_id: str) -> McpSession | None:
        sess = self.sessions.get(session_id)
        if sess is None or sess.token_id != token_id:
            return None
        if time.monotonic() - sess.last_seen > SESSION_TTL_SECONDS:
            self.sessions.pop(session_id, None)
            return None
        sess.last_seen = time.monotonic()
        self.sessions.move_to_end(session_id)
        return sess

    def end(self, session_id: str, token_id: str) -> bool:
        sess = self.sessions.get(session_id)
        if sess is None or sess.token_id != token_id:
            return False
        self.sessions.pop(session_id, None)
        return True

    # ---- output ------------------------------------------------------------------------------
    def _secrets(self) -> tuple[str, ...]:
        fn = getattr(self.provider, "sensitive_values", None)
        try:
            return tuple(fn()) if callable(fn) else ()
        except Exception:
            return ()

    def safe(self, value: Any) -> Any:
        return redact(value, secrets=self._secrets())

    def _tool_result(self, data: dict[str, Any], *, is_error: bool = False) -> dict[str, Any]:
        clean = self.safe(data)
        text = json.dumps(clean, ensure_ascii=False, default=str)
        result: dict[str, Any] = {"content": [{"type": "text", "text": text}], "isError": is_error}
        if not is_error:
            result["structuredContent"] = json.loads(text)
        return result

    # ---- dispatch ----------------------------------------------------------------------------
    async def handle_message(self, msg: Any, ctx: CallContext) -> dict[str, Any] | None:
        """Handle one JSON-RPC message; ``None`` for notifications and responses."""
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return _error(None, ERR_INVALID_REQUEST, "Invalid JSON-RPC 2.0 message")
        if "method" not in msg:
            # A client response (to a server request we never send): accept and ignore.
            return None
        req_id = msg.get("id")
        is_notification = "id" not in msg
        method = msg.get("method")
        params = msg.get("params")
        if params is None:
            params = {}
        if not isinstance(method, str) or not isinstance(params, dict):
            if is_notification:
                return None
            return _error(req_id, ERR_INVALID_REQUEST, "method must be a string, params an object")
        if is_notification:
            if method == "notifications/initialized" and ctx.session is not None:
                ctx.session.initialized = True
            return None
        try:
            result = await self._dispatch(method, params, ctx)
        except RpcError as exc:
            return _error(req_id, exc.code, exc.message, exc.data)
        except Exception:
            logger.exception("mcp_internal_error method=%s", method)
            return _error(req_id, ERR_INTERNAL, "Internal error")
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    async def _dispatch(self, method: str, params: dict[str, Any], ctx: CallContext) -> Any:
        if method == "ping":
            return {}
        if method == "initialize":
            raise RpcError(ERR_INVALID_REQUEST, "initialize must be sent alone, without a session")
        if method == "tools/list":
            return {"tools": [t.to_mcp() for t in TOOLS]}
        if method == "tools/call":
            return await self._call_tool(params, ctx)
        if method == "resources/list":
            return {"resources": list(RESOURCES)}
        if method == "resources/templates/list":
            return {"resourceTemplates": list(RESOURCE_TEMPLATES)}
        if method == "resources/read":
            return await self._read_resource(params)
        if method == "prompts/list":
            return {"prompts": [p.to_mcp() for p in PROMPTS]}
        if method == "prompts/get":
            return self._get_prompt(params)
        raise RpcError(ERR_METHOD_NOT_FOUND, f"Method not found: {method}")

    def initialize_result(self, params: dict[str, Any]) -> tuple[dict[str, Any], str]:
        version = _negotiate(params.get("protocolVersion"))
        return (
            {
                "protocolVersion": version,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"listChanged": False, "subscribe": False},
                    "prompts": {"listChanged": False},
                },
                "serverInfo": {
                    "name": SERVER_NAME,
                    "title": "Nyxholm Trading",
                    "version": SERVER_VERSION,
                },
                "instructions": INSTRUCTIONS,
            },
            version,
        )

    # ---- tools -------------------------------------------------------------------------------
    async def _call_tool(self, params: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
        name = params.get("name")
        raw_args = params.get("arguments")
        if raw_args is None:
            raw_args = {}
        if not isinstance(name, str) or name not in TOOLS_BY_NAME:
            raise RpcError(ERR_INVALID_PARAMS, f"Unknown tool: {name}")
        if not isinstance(raw_args, dict):
            raise RpcError(ERR_INVALID_PARAMS, "arguments must be an object")
        spec = TOOLS_BY_NAME[name]
        if not scope_allows(ctx.scope, spec):
            raise RpcError(
                ERR_SCOPE,
                "scope tidak mengizinkan",
                {"tool": name, "scope": ctx.scope, "required": "read_backtest_proposals"},
            )
        try:
            args = spec.args.model_validate(raw_args)
        except ValidationError as exc:
            raise RpcError(
                ERR_INVALID_PARAMS, "Argumen tidak valid", _validation_detail(exc)
            ) from exc
        try:
            data = await self._run_tool(name, args, ctx)
        except McpToolError as exc:
            return self._tool_result({"error": str(exc)}, is_error=True)
        logger.info("mcp_tool_call tool=%s scope=%s", name, ctx.scope)
        return self._tool_result(data)

    async def _run_tool(self, name: str, a: Any, ctx: CallContext) -> dict[str, Any]:
        p = self.provider
        match name:
            case "list_exness_accounts":
                return await p.list_exness_accounts()
            case "get_live_market_snapshot":
                return await p.get_live_market_snapshot(a.symbol)
            case "get_account_portfolio":
                return await p.get_account_portfolio()
            case "get_open_positions":
                return await p.get_open_positions()
            case "get_pending_orders":
                return await p.get_pending_orders()
            case "get_paired_trade_history":
                return await p.get_paired_trade_history(
                    from_wib=a.from_wib,
                    to_wib=a.to_wib,
                    instrument=a.instrument,
                    direction=a.direction,
                    origin=a.origin,
                    session=a.session,
                    limit=a.limit,
                )
            case "get_chart_candles_and_indicators":
                return await p.get_chart_candles_and_indicators(a.symbol, a.timeframe, a.limit)
            case "get_indicator_settings":
                return await p.get_indicator_settings()
            case "get_all_strategies":
                return await p.get_all_strategies(a.instrument)
            case "propose_strategy_update":
                return await p.propose_strategy_update(
                    scope=a.scope,
                    profile_key=a.profile_key,
                    markdown=a.markdown,
                    rationale=a.rationale,
                    created_by=f"mcp:{ctx.token_id}"[:120] if ctx.token_id else "mcp",
                )
            case "get_risk_guard_and_ratchet_config":
                return await p.get_risk_guard_and_ratchet_config(a.instrument)
            case "get_autopilot_telemetry":
                return await p.get_autopilot_telemetry(a.log_limit)
            case "query_desk_events":
                return await p.query_desk_events(a.model_dump(by_alias=True, exclude_none=True))
            case "get_research_journal_and_hypotheses":
                return await p.get_research_journal_and_hypotheses(
                    wib_date=a.wib_date,
                    date_from=a.date_from,
                    date_to=a.date_to,
                    hypothesis_status=a.hypothesis_status,
                )
            case "list_backtest_reports":
                return await p.list_backtest_reports(a.limit, a.symbol)
            case "get_backtest_report_detail":
                return await p.get_backtest_report_detail(a.run_id, a.max_decisions)
            case "run_backtest_simulation":
                return await p.run_backtest_simulation(a.params)
            case "get_ai_model_routing_config":
                return await p.get_ai_model_routing_config()
        raise RpcError(ERR_INVALID_PARAMS, f"Unknown tool: {name}")  # pragma: no cover

    # ---- resources ---------------------------------------------------------------------------
    async def _read_resource(self, params: dict[str, Any]) -> dict[str, Any]:
        uri = params.get("uri")
        if not isinstance(uri, str) or not uri.startswith("nyx://"):
            raise RpcError(ERR_INVALID_PARAMS, "uri must be a nyx:// resource URI")
        p = self.provider
        path = uri[len("nyx://") :]
        try:
            if path == "accounts":
                data = await p.list_exness_accounts()
            elif path == "strategies/general":
                data = await p.get_strategy_document("general", None)
            elif path.startswith("strategies/profile/") and path.count("/") == 2:
                data = await p.get_strategy_document("profile", path.rsplit("/", 1)[1])
            elif path == "events/today":
                data = await p.query_desk_events({"dateWib": wib_date_str(), "limit": 200})
            elif path.startswith("backtest/") and path.count("/") == 1:
                data = await p.get_backtest_report_detail(path.split("/", 1)[1], 200)
            elif path.startswith("journal/") and path.count("/") == 1:
                day = path.split("/", 1)[1]
                if len(day) != 10:
                    raise RpcError(ERR_INVALID_PARAMS, "wibDate must be YYYY-MM-DD")
                data = await p.get_research_journal_and_hypotheses(
                    wib_date=day, date_from=None, date_to=None, hypothesis_status=None
                )
            else:
                raise RpcError(ERR_RESOURCE_NOT_FOUND, "Resource not found", {"uri": uri})
        except McpNotFound as exc:
            raise RpcError(ERR_RESOURCE_NOT_FOUND, str(exc), {"uri": uri}) from exc
        except McpToolError as exc:
            raise RpcError(ERR_INTERNAL, str(exc), {"uri": uri}) from exc
        text = json.dumps(self.safe(data), ensure_ascii=False, default=str)
        return {"contents": [{"uri": uri, "mimeType": "application/json", "text": text}]}

    # ---- prompts -----------------------------------------------------------------------------
    def _get_prompt(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        spec = PROMPTS_BY_NAME.get(name) if isinstance(name, str) else None
        if spec is None:
            raise RpcError(ERR_INVALID_PARAMS, f"Unknown prompt: {name}")
        raw = params.get("arguments") or {}
        if not isinstance(raw, dict):
            raise RpcError(ERR_INVALID_PARAMS, "arguments must be an object")
        args = {k: str(v)[:64] for k, v in raw.items() if isinstance(k, str)}
        missing = [n for n, _d, req in spec.arguments if req and not args.get(n)]
        if missing:
            raise RpcError(ERR_INVALID_PARAMS, f"Missing required arguments: {', '.join(missing)}")
        if spec.name == "discover_market_maker_patterns":
            try:
                days = int(args["days"])
            except ValueError as exc:
                raise RpcError(ERR_INVALID_PARAMS, "days must be an integer") from exc
            if not 1 <= days <= 30:
                raise RpcError(ERR_INVALID_PARAMS, "days must be between 1 and 30")
        return {
            "description": spec.description,
            "messages": [{"role": "user", "content": {"type": "text", "text": spec.render(args)}}],
        }


def build_mcp_trading_router(
    provider: TradingMcpProvider, *, max_sessions: int = MAX_SESSIONS
) -> APIRouter:
    """FastAPI router serving the Streamable HTTP endpoint at ``/mcp/trading``."""
    server = McpTradingServer(provider, max_sessions=max_sessions)
    router = APIRouter(tags=["mcp-trading"])
    no_store = {"Cache-Control": "no-store"}

    def plain(status: int, message: str) -> JSONResponse:
        return JSONResponse(
            status_code=status,
            content=_error(None, ERR_INVALID_REQUEST, message),
            headers=no_store,
        )

    @router.get(MCP_PATH)
    async def mcp_get() -> Response:
        return Response(status_code=405, headers={"Allow": "POST, DELETE", **no_store})

    @router.delete(MCP_PATH)
    async def mcp_delete(request: Request) -> Response:
        sid = request.headers.get(SESSION_HEADER)
        if not sid:
            return plain(400, "Missing Mcp-Session-Id header")
        if not server.end(sid, request.headers.get(TOKEN_HEADER) or ""):
            return Response(status_code=404, headers=no_store)
        return Response(status_code=204, headers=no_store)

    @router.post(MCP_PATH)
    async def mcp_post(request: Request) -> Response:
        accept = (request.headers.get("accept") or "").lower()
        if accept and not any(t in accept for t in ("application/json", "*/*", "text/event")):
            return plain(406, "Accept must include application/json")
        try:
            body = json.loads(await request.body())
        except (ValueError, UnicodeDecodeError):
            return JSONResponse(
                status_code=400, content=_error(None, ERR_PARSE, "Parse error"), headers=no_store
            )
        token_id = (request.headers.get(TOKEN_HEADER) or "").strip()
        scope = _scope_from(request)

        # initialize: single request, no session yet
        if isinstance(body, dict) and body.get("method") == "initialize":
            if "id" not in body:
                return plain(400, "initialize must be a request with an id")
            params = body.get("params") if isinstance(body.get("params"), dict) else {}
            result, version = server.initialize_result(params)
            sess = server.new_session(version, token_id, scope)
            return JSONResponse(
                content={"jsonrpc": "2.0", "id": body.get("id"), "result": result},
                headers={SESSION_HEADER: sess.session_id, **no_store},
            )

        sid = request.headers.get(SESSION_HEADER)
        if not sid:
            return plain(400, "Missing Mcp-Session-Id header; call initialize first")
        session = server.lookup(sid, token_id)
        if session is None:
            return JSONResponse(
                status_code=404,
                content=_error(None, ERR_INVALID_REQUEST, "Unknown or expired session"),
                headers=no_store,
            )
        header_version = request.headers.get(PROTOCOL_HEADER) or DEFAULT_HEADER_PROTOCOL
        if header_version not in SUPPORTED_PROTOCOLS:
            return plain(400, f"Unsupported MCP-Protocol-Version: {header_version}")

        # Scope comes from the Gateway on every request; never widen beyond the session's.
        if session.scope == SCOPE_READ_ONLY:
            scope = SCOPE_READ_ONLY
        ctx = CallContext(scope=scope, token_id=token_id, session=session)

        if isinstance(body, list):
            if not body:
                return JSONResponse(
                    status_code=400,
                    content=_error(None, ERR_INVALID_REQUEST, "Empty batch"),
                    headers=no_store,
                )
            if len(body) > MAX_BATCH:
                return plain(400, f"Batch limited to {MAX_BATCH} messages")
            if any(isinstance(m, dict) and m.get("method") == "initialize" for m in body):
                return plain(400, "initialize cannot be batched")
            responses = [r for m in body if (r := await server.handle_message(m, ctx)) is not None]
            if not responses:
                return Response(status_code=202, headers=no_store)
            return JSONResponse(content=responses, headers=no_store)

        reply = await server.handle_message(body, ctx)
        if reply is None:
            return Response(status_code=202, headers=no_store)
        return JSONResponse(content=reply, headers=no_store)

    return router
