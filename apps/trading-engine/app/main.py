"""FastAPI application entrypoint for Nyxholm trading-engine."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.api.accounts import router as accounts_router
from app.api.public import router as public_router
from app.api.router import router as trading_router
from app.api.strategies import router as strategies_router
from app.backtest import build_backtest_router
from app.backtest.wiring import LazyBacktestService, build_sync_router
from app.config import Settings
from app.exness.errors import (
    ExnessAuthError,
    ExnessError,
    ExnessRateLimitError,
    ExnessTradingRuleError,
)
from app.mcp.trading_server import build_mcp_trading_router
from app.mcp.wiring import AppStateMcpProvider
from app.pybots.api import request_validation_problem
from app.pybots.api import router as python_bots_router
from app.research.api import build_research_router
from app.research.wiring import LazyResearchService, ResearchWiring, active_key_resolver
from app.runtime import TradingRuntime

logger = logging.getLogger("nyxholm.trading")


def _quiet_third_party_loggers() -> None:
    """Prevent httpx/httpcore/websockets from logging signed URLs or headers at INFO/DEBUG."""
    for name in ("httpx", "httpcore", "websockets", "websockets.client"):
        logging.getLogger(name).setLevel(logging.WARNING)


def create_app(
    settings: Settings | None = None,
    *,
    auto_connect_exness: bool = True,
) -> FastAPI:
    eager = settings is not None
    cfg = settings or Settings.from_env()
    _quiet_third_party_loggers()

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        logging.basicConfig(
            level=getattr(logging, cfg.log_level.upper(), logging.INFO),
            format="%(asctime)s %(levelname)s %(name)s %(message)s",
        )
        _quiet_third_party_loggers()
        if getattr(application.state, "runtime", None) is None:
            application.state.runtime = TradingRuntime(cfg)
        rt: TradingRuntime = application.state.runtime
        logger.info(
            "trading-engine starting (env=%s instrument=%s real_configured=%s)",
            cfg.env,
            cfg.instrument,
            cfg.real_account_configured,
        )
        research = ResearchWiring(rt)
        research.install()
        application.state.research = research
        if auto_connect_exness:
            await rt.start()
        research.start()
        try:
            yield
        finally:
            await research.stop()
            application.state.research = None
            await rt.stop()
            logger.info("trading-engine stopped")

    application = FastAPI(
        title="Nyxholm Trading Engine",
        version="0.1.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    application.state.settings = cfg
    application.state.runtime = TradingRuntime(cfg) if eager else None
    application.state.research = None

    @application.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        # Python-bot routes get a structured 422 (path, received, allowed) instead of FastAPI's
        # bare "detail" list; every other route keeps the default behaviour.
        if request.url.path.startswith("/v1/trading/python-bots"):
            return request_validation_problem(list(exc.errors()))
        return await request_validation_exception_handler(request, exc)

    @application.exception_handler(ExnessError)
    async def handle_exness_error(_request: Request, exc: ExnessError) -> JSONResponse:
        headers: dict[str, str] = {}
        if isinstance(exc, ExnessRateLimitError):
            status = 429
            code = "broker_rate_limited"
            title = "Exness API rate limit exceeded"
            detail = exc.error_message or str(exc)
            if exc.retry_after is not None:
                headers["Retry-After"] = str(max(1, int(exc.retry_after)))
        elif isinstance(exc, ExnessTradingRuleError):
            status = 422
            code = "broker_trading_rule_rejected"
            title = "Exness trading rule rejected order"
            detail = exc.error_message or str(exc)
        elif isinstance(exc, ExnessAuthError):
            status = 502
            code = "broker_auth_error"
            title = "Broker authentication error"
            detail = "Exness API rejected credentials or request signature."
        else:
            status = 502
            code = "broker_upstream_error"
            title = "Exness upstream API error"
            detail = exc.error_message or "Upstream broker request failed."
        return JSONResponse(
            status_code=status,
            content={
                "type": "about:blank",
                "title": title,
                "status": status,
                "code": code,
                "detail": detail,
            },
            headers=headers,
            media_type="application/problem+json",
        )

    @application.get("/healthz")
    async def healthz() -> JSONResponse:
        return JSONResponse(
            content={"status": "ok"},
            headers={"Cache-Control": "no-store"},
        )

    application.include_router(accounts_router)
    application.include_router(python_bots_router)
    application.include_router(trading_router)
    application.include_router(public_router)
    application.include_router(strategies_router)
    application.include_router(build_backtest_router(LazyBacktestService(application)))
    application.include_router(build_sync_router(application))
    application.include_router(
        build_research_router(
            LazyResearchService(application),  # type: ignore[arg-type]
            account_key_fn=active_key_resolver(application),
        )
    )
    # MCP publik lewat Gateway (token Bearer, scope di header X-Nyx-Mcp-*). Route lama ``/mcp``
    # tanpa token dan tanpa scope tidak lagi dipasang: Gateway dan deploy tidak memakainya.
    application.include_router(build_mcp_trading_router(AppStateMcpProvider(application)))
    return application


app = create_app()
