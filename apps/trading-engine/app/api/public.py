"""Read-only data for guests. The gateway serves it without a login, so every answer is a
guest-only model (``app.public_board``) and nothing here changes state."""

from __future__ import annotations

import asyncio
import logging
from decimal import Decimal
from typing import TYPE_CHECKING, Annotated, Literal

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from app.bot.quant import build_chart_structures, compute_fibonacci_pivots
from app.domain import fmt_price, utc_now
from app.indicator_settings import get_indicator_settings
from app.instruments import CanonicalInstrument, get_instrument_profile
from app.public_board import HUB_CANDLES, PublicBoard
from app.schemas.trading import (
    TradingCandle,
    TradingChartStructures,
    TradingDailyPivot,
    TradingEconomicCalendar,
    TradingQuote,
)

if TYPE_CHECKING:
    from app.pybots.indicators import Bar
    from app.runtime import TradingRuntime

logger = logging.getLogger("nyxholm.trading.public")
router = APIRouter(prefix="/v1/trading/public-chart", tags=["public"])


class PublicMarket(BaseModel):
    """Chart data of one instrument, whether or not it is the active one."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    instrument: CanonicalInstrument
    timeframe: str
    items: list[TradingCandle]
    quote: TradingQuote | None = None
    daily_pivot: TradingDailyPivot | None = Field(default=None, alias="dailyPivot")
    economic_calendar: TradingEconomicCalendar | None = Field(
        default=None, alias="economicCalendar"
    )
    structures: TradingChartStructures | None = None


@router.get("/board", response_model=PublicBoard, response_model_by_alias=True)
async def get_public_board(request: Request) -> object:
    rt: TradingRuntime = request.app.state.runtime
    try:
        return await rt.public_board.build()
    except Exception:
        # All or nothing: a partial board would read as "no positions".
        logger.warning("Guest board unavailable", exc_info=True)
        return JSONResponse(status_code=503, content={"code": "board_unavailable"})


def _candles(bars: list[Bar], digits: int) -> list[TradingCandle]:
    def px(v: float) -> str:
        return fmt_price(Decimal(str(v)), digits)

    return [
        TradingCandle(
            time=b.t, open=px(b.o), high=px(b.h), low=px(b.l), close=px(b.c),
            volume=f"{b.v:g}" if b.v > 0 else None,  # the feed uses 0 for "not reported"
        )
        for b in bars
    ]


@router.get(
    "/market",
    response_model=PublicMarket,
    response_model_by_alias=True,
    response_model_exclude_none=True,
)
async def get_public_market(
    request: Request,
    instrument: Annotated[CanonicalInstrument, Query()],
    timeframe: Annotated[Literal["M1", "M5", "M15", "H1", "H4"], Query()] = "M15",
    count: Annotated[int, Query(ge=1, le=HUB_CANDLES)] = 300,
) -> PublicMarket:
    """Candles and quote through the same hub as ``watch-chart``; the active instrument stays."""
    rt: TradingRuntime = request.app.state.runtime
    hub, now = rt.pybots.hub, utc_now()
    digits = get_instrument_profile(instrument).point_digits
    bars, h1_bars, quote, schedule = await asyncio.gather(
        hub.candles(instrument, timeframe, HUB_CANDLES),
        hub.candles(instrument, "H1", HUB_CANDLES),
        hub.quote(instrument),
        rt.economic_calendar.snapshot(now),
    )
    items, h1 = _candles(bars, digits)[-count:], _candles(h1_bars, digits)
    cfg = get_indicator_settings()
    pivot, structures = None, None
    try:
        if cfg.daily_pivot_enabled and h1:
            pivot = compute_fibonacci_pivots(h1, now=now, instrument=instrument)
        if items:
            structures = TradingChartStructures.model_validate(
                build_chart_structures(
                    items, timeframe, h1_candles=h1, now=now, instrument=instrument, settings=cfg
                )
            )
    except Exception:
        logger.warning("Guest chart levels of %s unavailable", instrument, exc_info=True)
    max_age = rt.store.get_risk_limits(instrument=instrument).max_quote_age_ms
    return PublicMarket(
        instrument=instrument,
        timeframe=timeframe,
        items=items,
        quote=quote.tick.to_schema(max_age_ms=max_age).model_copy(
            # The cost of the spread is stated for a lot size of the owner; guests do not get it.
            update={"instrument": instrument, "spread_cost_usd": None, "spread_cost_lot": None}
        )
        if quote is not None and quote.tick is not None
        else None,
        daily_pivot=pivot,
        economic_calendar=schedule,
        structures=structures,
    )
