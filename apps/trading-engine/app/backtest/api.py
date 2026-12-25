"""FastAPI router factory for backtest reports, runs, replay control and data coverage."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.backtest.service import BacktestService
from app.instruments import SUPPORTED_INSTRUMENTS, normalize_instrument

CANDLE_TIMEFRAMES = ("M1", "M5", "M15", "H1", "H4")
CANDLE_LIMIT = 5000


class CompareRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    a: str
    b: str


class ControlRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["play", "pause", "step", "speed"]
    value: float | None = None


class DiagnosticRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    symbol: str = "XAUUSD"
    hours: int = Field(default=12, ge=6, le=24)
    failed_trades: list[dict[str, Any]] = Field(default_factory=list, alias="failedTrades")
    account_key: str = Field(default="default", alias="accountKey")


def _epoch_param(raw: str, name: str) -> int:
    detail = f"{name} must be a UTC epoch in seconds"
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=detail) from exc
    if value < 0:
        raise HTTPException(status_code=400, detail=detail)
    return value


def build_backtest_router(service: BacktestService) -> APIRouter:
    router = APIRouter(prefix="/v1/trading/backtest", tags=["backtest"])

    @router.get("/reports")
    def list_reports(
        limit: int = Query(default=50, ge=1, le=500), symbol: str | None = None
    ) -> dict[str, Any]:
        return {"items": service.list_runs(limit=limit, symbol=symbol)}

    @router.get("/reports/{run_id}")
    def get_report(run_id: str) -> dict[str, Any]:
        run = service.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="backtest run not found")
        return run

    @router.post("/runs", status_code=202)
    async def create_run(body: dict[str, Any]) -> dict[str, Any]:
        try:
            return await service.create_run(body)
        except ValidationError as exc:
            raise HTTPException(
                status_code=422, detail=exc.errors(include_url=False, include_context=False)
            ) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/runs/{run_id}/cancel")
    def cancel_run(run_id: str) -> dict[str, Any]:
        try:
            return service.cancel(run_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="backtest run not found") from exc

    @router.post("/compare")
    def compare(body: CompareRequest) -> dict[str, Any]:
        try:
            return service.compare(body.a, body.b)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="backtest run not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.post("/replay/{run_id}/control")
    def control(run_id: str, body: ControlRequest) -> dict[str, Any]:
        try:
            return service.control(run_id, body.action, body.value)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="no active replay for this run") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/data-coverage")
    def data_coverage(
        symbol: str = Query(default="XAUUSD"), account_key: str = Query(default="default")
    ) -> dict[str, Any]:
        try:
            return service.data_coverage(symbol, account_key)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/candles")
    def candles(
        symbol: str = Query(default=""),
        timeframe: str = Query(default=""),
        from_ts: str = Query(default="", alias="from"),
        to_ts: str = Query(default="", alias="to"),
        account_key: str = Query(default="default", alias="accountKey"),
    ) -> dict[str, Any]:
        raw_symbol = symbol.strip().upper().replace("/", "").replace(" ", "")
        sym = normalize_instrument(raw_symbol)
        if not raw_symbol or sym not in SUPPORTED_INSTRUMENTS or not raw_symbol.startswith(sym):
            raise HTTPException(status_code=400, detail="unsupported or missing symbol")
        tf = timeframe.strip().upper()
        if tf not in CANDLE_TIMEFRAMES:
            raise HTTPException(status_code=400, detail="timeframe must be one of M1,M5,M15,H1,H4")
        start = _epoch_param(from_ts, "from")
        end = _epoch_param(to_ts, "to")
        if end <= start:
            raise HTTPException(status_code=400, detail="to must be greater than from")
        bars = service.store.load_candles(
            account_key.strip() or "default", sym, tf, start, end, limit=CANDLE_LIMIT
        )
        items = [
            {
                "time": b.ts,
                "open": b.o,
                "high": b.h,
                "low": b.lo,
                "close": b.c,
                "volume": b.volume,
            }
            for b in bars
        ]
        return {"items": items}

    @router.post("/diagnostic")
    def diagnostic(body: DiagnosticRequest) -> dict[str, Any]:
        try:
            return service.diagnostic_backtest(
                body.symbol, body.hours, body.failed_trades, account_key=body.account_key
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    return router
