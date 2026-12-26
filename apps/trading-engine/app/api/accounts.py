"""/v1/trading/accounts/* engine endpoints used by the Gateway Exness account registry.

- POST /accounts/test-connection: read-only credential probe (always HTTP 200, ``ok`` flag).
- POST /accounts/active: hot-swap the engine to a Gateway registry account.
- POST /accounts/deactivate: detach the active account, engine mode back to ``none``.
- GET  /accounts/active: engine view of the active account (status, feed freshness).
- GET  /accounts/active/symbols: valid broker symbols with live quote snapshot and specs.

No endpoint returns or logs credentials.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from app.exness.connection_test import probe_exness_connection
from app.runtime import AccountSwitchError, TradingRuntime

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/v1/trading/accounts", tags=["trading-accounts"])


class AccountTestConnectionRequest(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    account_id: str = Field(alias="accountId", min_length=1, max_length=32)
    api_key: str = Field(alias="apiKey", min_length=1, max_length=4096, repr=False)
    api_secret: str = Field(alias="apiSecret", min_length=1, max_length=8192, repr=False)
    # Empty: the address of this server (EXN_DISCOVERY_BASE_URL).
    discovery_base_url: str = Field(default="", alias="discoveryBaseUrl", max_length=512)
    account_type_hint: str = Field(default="", alias="accountTypeHint", max_length=32)


class AccountActivateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    gateway_account_id: str = Field(alias="gatewayAccountId", min_length=1, max_length=128)


def _rt(request: Request) -> TradingRuntime:
    return request.app.state.runtime


def _problem(status: int, code: str, detail: str) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={
            "type": "about:blank",
            "title": "Trading account error",
            "status": status,
            "code": code,
            "detail": detail,
        },
        media_type="application/problem+json",
        headers={"Cache-Control": "no-store"},
    )


@router.post("/test-connection")
async def test_connection(request: Request, body: AccountTestConnectionRequest) -> JSONResponse:
    settings = request.app.state.settings
    discovery = body.discovery_base_url.strip() or settings.exness_discovery_base_url
    if not discovery:
        return _problem(503, "exness_not_configured", "Alamat API Exness belum diisi di server.")
    result: dict[str, Any] = await probe_exness_connection(
        account_id=body.account_id,
        api_key=body.api_key,
        api_secret=body.api_secret,
        discovery_base_url=discovery,
        account_type_hint=body.account_type_hint,
        proxy_url=settings.egress_proxy_url,
        transport=getattr(request.app.state, "exness_test_transport", None),
    )
    logger.info("Exness connection test finished ok=%s", result.get("ok"))
    return JSONResponse(content=result, headers={"Cache-Control": "no-store"})


@router.post("/active")
async def activate_account(request: Request, body: AccountActivateRequest) -> JSONResponse:
    try:
        view = await _rt(request).switch_active_account(body.gateway_account_id)
    except AccountSwitchError as exc:
        return _problem(exc.status, exc.code, str(exc))
    return JSONResponse(content=view, headers={"Cache-Control": "no-store"})


@router.post("/deactivate")
async def deactivate_account(request: Request) -> JSONResponse:
    view = await _rt(request).deactivate_account()
    return JSONResponse(content=view, headers={"Cache-Control": "no-store"})


@router.get("/active")
async def get_active_account(request: Request) -> JSONResponse:
    return JSONResponse(content=_rt(request).account_view(), headers={"Cache-Control": "no-store"})


@router.get("/active/symbols")
async def get_active_symbols(request: Request) -> JSONResponse:
    try:
        data = await _rt(request).active_account_symbols()
    except AccountSwitchError as exc:
        return _problem(exc.status, exc.code, str(exc))
    return JSONResponse(content=data, headers={"Cache-Control": "no-store"})
