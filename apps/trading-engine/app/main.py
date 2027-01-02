"""FastAPI application entrypoint for Nyxholm trading-engine."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app import db
from app.access import AccessMiddleware
from app.api.accounts import router as accounts_router
from app.api.alerts import router as alerts_router
from app.api.journal import router as journal_router
from app.api.manual import router as manual_router
from app.api.public import router as public_router
from app.api.router import router as trading_router
from app.api.signals import router as signals_router
from app.api.strategies import router as strategies_router
from app.config import Settings
from app.exness.errors import (
    ExnessAuthError,
    ExnessError,
    ExnessRateLimitError,
    ExnessTradingRuleError,
)
from app.no_account import NO_ACCOUNT_CODE, NoAccountError
from app.pybots.api import request_validation_problem
from app.pybots.api import router as python_bots_router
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
    if not eager and cfg.env == "prod" and not cfg.engine_token:
        raise RuntimeError("NYX_ENGINE_TOKEN is required in production")
    _quiet_third_party_loggers()

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        logging.basicConfig(
            level=getattr(logging, cfg.log_level.upper(), logging.INFO),
            format=f"%(asctime)s %(levelname)s {cfg.log_label}%(name)s %(message)s",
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
        if auto_connect_exness:
            await rt.start()
        try:
            yield
        finally:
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
    application.add_middleware(
        AccessMiddleware, token=cfg.engine_token, ai_enabled=cfg.ai_enabled
    )
    application.state.settings = cfg
    application.state.runtime = TradingRuntime(cfg) if eager else None

    @application.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        # Python-bot routes get a structured 422 (path, received, allowed) instead of FastAPI's
        # bare "detail" list; every other route keeps the default behaviour.
        if request.url.path.startswith("/v1/trading/python-bots"):
            return request_validation_problem(list(exc.errors()))
        return await request_validation_exception_handler(request, exc)

    @application.exception_handler(NoAccountError)
    async def handle_no_account(_request: Request, exc: NoAccountError) -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content={
                "type": "about:blank",
                "title": "No Exness account",
                "status": 409,
                "code": NO_ACCOUNT_CODE,
                "detail": str(exc),
            },
            media_type="application/problem+json",
        )

    @application.exception_handler(db.Error)
    async def handle_database_error(_request: Request, exc: db.Error) -> JSONResponse:
        logger.error("Database error: %s: %s", type(exc).__name__, exc)
        return JSONResponse(
            status_code=503,
            content={
                "type": "about:blank",
                "title": "Database unavailable",
                "status": 503,
                "code": "database_unavailable",
                "detail": "Database trading sedang tidak bisa dipakai. Hasil permintaan ini tidak "
                "pasti: periksa posisi dan order sebelum mencoba lagi.",
            },
            media_type="application/problem+json",
        )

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
        # The supervisor passes the feed on to the health page of the admin. No account data here:
        # this route answers without a token.
        runtime = application.state.runtime
        return JSONResponse(
            content={"status": "ok", "feed": runtime.feed_health() if runtime else None},
            headers={"Cache-Control": "no-store"},
        )

    application.include_router(accounts_router)
    application.include_router(python_bots_router)
    application.include_router(trading_router)
    application.include_router(manual_router)
    application.include_router(journal_router)
    application.include_router(alerts_router)
    application.include_router(signals_router)
    application.include_router(public_router)
    application.include_router(strategies_router)
    return application


app = create_app()
