"""Routes of app.alerts: price alarms and the margin warning."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field

from app.api.router import _problem, _rt

router = APIRouter(prefix="/v1/trading/alarms", tags=["trading"])


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AlarmRequest(_Body):
    instrument: str = Field(max_length=32)
    price: str = Field(max_length=32)


class PriceRequest(_Body):
    price: str = Field(max_length=32)


class MarginRequest(_Body):
    level_pct: int | None = Field(alias="levelPct", ge=10, le=10_000)


def _refused(exc: ValueError) -> Any:
    return _problem(422, "trading_rule_rejected", "Alarm not set", str(exc))


@router.get("")
async def read_alarms(request: Request) -> Any:
    return _rt(request).alerts.view()


@router.post("", status_code=201)
async def add_alarm(request: Request, body: AlarmRequest) -> Any:
    try:
        return _rt(request).alerts.add(body.instrument, body.price)
    except ValueError as exc:
        return _refused(exc)


@router.put("/margin")
async def set_margin(request: Request, body: MarginRequest) -> Any:
    return _rt(request).alerts.set_margin_level(body.level_pct)


@router.put("/{alarm_id}")
async def move_alarm(request: Request, alarm_id: str, body: PriceRequest) -> Any:
    try:
        return _rt(request).alerts.move(alarm_id, body.price)
    except KeyError:
        return _problem(404, "alarm_not_found", "Alarm not found")
    except ValueError as exc:
        return _refused(exc)


@router.delete("/{alarm_id}")
async def remove_alarm(request: Request, alarm_id: str) -> Any:
    desk = _rt(request).alerts
    desk.remove(alarm_id)
    return desk.view()
