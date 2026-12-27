"""Routes of app.journal: the trading journal of the active Exness account."""

from __future__ import annotations

import logging
from datetime import date
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from app.api.router import _problem, _rt
from app.exness.errors import ExnessError

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/v1/trading/journal", tags=["trading"])

Tag = Annotated[str, Field(min_length=1, max_length=30)]


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NoteRequest(_Body):
    note: str = Field(default="", max_length=2000)
    rating: int | None = Field(default=None, ge=1, le=5)
    tags: list[Tag] = Field(default_factory=list, max_length=10)


class DayRequest(_Body):
    note: str = Field(max_length=2000)


@router.get("")
async def read_journal(
    request: Request,
    start: Annotated[date | None, Query(alias="from")] = None,
    end: Annotated[date | None, Query(alias="to")] = None,
    instrument: Annotated[str | None, Query(max_length=32)] = None,
    bot: Annotated[str | None, Query(max_length=32)] = None,
    side: Literal["buy", "sell"] | None = None,
    result: Literal["win", "loss"] | None = None,
    tag: Annotated[str | None, Query(max_length=30)] = None,
    offset: Annotated[int, Query(ge=0, le=20_000)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
) -> Any:
    journal = _rt(request).journal
    complete = True
    if offset == 0:
        try:
            await journal.sync()
        except (ExnessError, OSError, ValueError) as exc:
            logger.warning("Journal read without the newest deals: %s", exc)
            complete = False
    data = journal.read(
        start=start, end=end, instrument=instrument, bot=bot, side=side,
        result=result, tag=tag, offset=offset, limit=limit,
    )  # fmt: skip
    return {**data, "upToDate": complete}


@router.put("/days/{day}")
async def write_day(request: Request, day: date, body: DayRequest) -> Any:
    return _rt(request).journal.write_day(day, body.note)


@router.get("/{position_id}")
async def read_trade(request: Request, position_id: str) -> Any:
    try:
        return _rt(request).journal.one(position_id)
    except KeyError:
        return _problem(404, "trade_not_found", "Trade ini tidak ada di jurnal akun ini")


@router.put("/{position_id}")
async def write_note(request: Request, position_id: str, body: NoteRequest) -> Any:
    try:
        return _rt(request).journal.write(position_id, body.note, body.rating, body.tags)
    except KeyError:
        return _problem(404, "trade_not_found", "Trade ini tidak ada di jurnal akun ini")
