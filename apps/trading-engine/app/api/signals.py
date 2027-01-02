"""Routes of app.pybots.signals: how the signals on the chart did."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field

from app.api.router import _problem, _rt
from app.pybots.orchestrator import LifecycleError

router = APIRouter(prefix="/v1/trading/signal-report", tags=["trading"])


class ReportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    instrument: str | None = Field(None, max_length=40)
    days: Literal[7, 14, 30] = 30


@router.get("")
async def read_report(request: Request) -> Any:
    return _rt(request).pybots.signals.view()


@router.post("")
async def start_report(request: Request, body: ReportRequest) -> Any:
    """Replay the signals of the last days, in the background. Sends no order."""
    try:
        return _rt(request).pybots.signals.start(body.instrument, body.days)
    except LifecycleError as exc:
        return _problem(exc.status, exc.code, "Report not started", str(exc))


@router.delete("")
async def stop_report(request: Request) -> Any:
    return await _rt(request).pybots.signals.cancel()
