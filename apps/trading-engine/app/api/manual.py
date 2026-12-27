"""Routes of app.manual: everything the user does by hand beyond a single order."""

from __future__ import annotations

import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Header, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from app.api.router import _problem, _rt
from app.instruments import is_supported_instrument
from app.no_account import NoAccountError
from app.schemas.trading import (
    TradingOperationAck,
    TradingOrdersHistoryResponse,
)

router = APIRouter(prefix="/v1/trading", tags=["trading"])

Key = Annotated[str | None, Header(alias="Idempotency-Key")]


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CloseManyRequest(_Body):
    which: Literal["all", "profit", "loss"]


class CloseByRequest(_Body):
    position_id: str = Field(alias="positionId", max_length=64)


class TrailingRequest(_Body):
    distance: str = Field(max_length=32)


class ScaleOutRequest(_Body):
    target_price: str = Field(alias="targetPrice", max_length=32)
    close_volume: str = Field(alias="closeVolume", max_length=32)
    move_sl_to_be: bool = Field(default=False, alias="moveSlToBe")


class LeverageRequest(_Body):
    leverage: int = Field(ge=1, le=2_100_000_000)


class ExecutionTypeRequest(_Body):
    execution_type: Literal["INSTANT", "MARKET"] = Field(alias="executionType")


class DepositRequest(_Body):
    # Docs (TrialDepositRequest): at most 19 digits, four of them behind the point.
    amount: str = Field(pattern=r"^\d{1,15}(\.\d{1,4})?$")


@router.post("/positions/close-many")
async def close_many(request: Request, body: CloseManyRequest, key: Key = None) -> Any:
    return await _rt(request).manual.close_many(body.which, key or str(uuid.uuid4()))


@router.post(
    "/positions/{position_id}/close-by",
    status_code=202,
    response_model=TradingOperationAck,
    response_model_by_alias=True,
)
async def close_by(
    request: Request, position_id: str, body: CloseByRequest, key: Key = None
) -> Any:
    try:
        return await _rt(request).manual.close_by(
            position_id, body.position_id, key or str(uuid.uuid4())
        )
    except KeyError:
        return _problem(404, "position_not_found", "Open position not found")
    except NoAccountError:
        raise
    except ValueError as exc:
        return _problem(422, "trading_rule_rejected", "Close by validation failed", str(exc))


@router.put("/positions/{position_id}/trailing")
async def set_trailing(request: Request, position_id: str, body: TrailingRequest) -> Any:
    try:
        return await _rt(request).manual.set_trailing(position_id, body.distance)
    except KeyError:
        return _problem(404, "position_not_found", "Open position not found")
    except ValueError as exc:
        return _problem(422, "trading_rule_rejected", "Trailing stop not set", str(exc))


@router.delete("/positions/{position_id}/trailing")
async def clear_trailing(request: Request, position_id: str) -> Any:
    return _rt(request).manual.clear_trailing(position_id)


@router.put("/positions/{position_id}/scale-out")
async def set_scale_out(request: Request, position_id: str, body: ScaleOutRequest) -> Any:
    try:
        return await _rt(request).manual.set_scale_out(
            position_id,
            body.target_price,
            body.close_volume,
            move_sl_to_be=body.move_sl_to_be,
        )
    except KeyError:
        return _problem(404, "position_not_found", "Open position not found")
    except ValueError as exc:
        return _problem(422, "trading_rule_rejected", "Scale-out TP1 not set", str(exc))


@router.delete("/positions/{position_id}/scale-out")
async def clear_scale_out(request: Request, position_id: str) -> Any:
    return _rt(request).manual.clear_scale_out(position_id)


@router.get(
    "/history/orders",
    response_model=TradingOrdersHistoryResponse,
    response_model_by_alias=True,
)
async def orders_history(
    request: Request,
    limit: int = Query(default=50, ge=1, le=100),
    cursor: str | None = Query(default=None, max_length=64),
) -> Any:
    rt = _rt(request)
    if rt.real is None:
        return TradingOrdersHistoryResponse(items=[], nextCursor=None)
    return await rt.real.list_orders_history(limit=limit, cursor=cursor)


@router.get("/instruments/{instrument}/conditions")
async def instrument_conditions(request: Request, instrument: str) -> Any:
    if not is_supported_instrument(instrument):
        return _problem(404, "instrument_not_supported", "Instrument not supported")
    return await _rt(request).manual.instrument_info(instrument)


@router.get("/exness-account")
async def account_info(request: Request) -> Any:
    return await _rt(request).manual.account_info()


@router.put("/exness-account/leverage")
async def set_leverage(request: Request, body: LeverageRequest, key: Key = None) -> Any:
    return await _rt(request).manual.set_leverage(body.leverage, key or str(uuid.uuid4()))


@router.put("/exness-account/execution-type")
async def set_execution_type(
    request: Request, body: ExecutionTypeRequest, key: Key = None
) -> Any:
    return await _rt(request).manual.set_execution_type(
        body.execution_type, key or str(uuid.uuid4())
    )


@router.post("/exness-account/deposit", status_code=202)
async def deposit(request: Request, body: DepositRequest, key: Key = None) -> Any:
    try:
        return await _rt(request).manual.deposit(body.amount, key or str(uuid.uuid4()))
    except NoAccountError:
        raise
    except ValueError as exc:
        return _problem(422, "demo_only", "Deposit refused", str(exc))
