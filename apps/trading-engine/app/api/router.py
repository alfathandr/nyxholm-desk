"""FastAPI /v1/trading/* router backed by TradingRuntime (Milestone 2)."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Coroutine
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal, get_args

from fastapi import APIRouter, Body, Header, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, StrictBool, ValidationError

from app.bot.audit import build_audit_report, format_audit_csv
from app.bot.journal import evaluate_trade_journal
from app.bot.quant import build_chart_structures
from app.chat.hermes import TradingChatRequest
from app.domain import parse_decimal, utc_now
from app.exness.rate_limit import Priority
from app.exness.rate_limit import priority as request_priority
from app.indicator_settings import (
    DEFAULT_ACCOUNT_KEY,
    IndicatorSettings,
    IndicatorSettingsRecord,
    get_indicator_settings,
)
from app.instruments import CanonicalInstrument, get_instrument_profile, normalize_instrument
from app.ledger.origins import (
    ORIGIN_EXTERNAL,
    ai_autopilot_only,
    filter_by_origin,
    normalize_origin_filter,
)
from app.ledger.store import OptimisticConcurrencyError
from app.no_account import NoAccountError
from app.public_board import guest_activity
from app.public_chart import PublicChartActivity
from app.runtime import TradingRuntime
from app.schemas.trading import (
    Timeframe,
    TradingAccount,
    TradingAutopilotState,
    TradingAutopilotUpdateRequest,
    TradingCandle,
    TradingCandlesResponse,
    TradingChartStructures,
    TradingHistoryResponse,
    TradingInstrumentRiskLimits,
    TradingInstrumentSetRequest,
    TradingKillSwitchRequest,
    TradingKillSwitchResetRequest,
    TradingKillSwitchResetResult,
    TradingKillSwitchResult,
    TradingMode,
    TradingModifyOrderRequest,
    TradingOpenPositionRequest,
    TradingOperationAck,
    TradingOrderBookResponse,
    TradingOrdersResponse,
    TradingPlaceOrderRequest,
    TradingPositionsResponse,
    TradingRiskLimits,
    TradingStatus,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/v1/trading", tags=["trading"])


def _rt(request: Request) -> TradingRuntime:
    return request.app.state.runtime


def _bot_fields(
    rt: TradingRuntime,
    position_id: str,
    origin: str | None,
    *,
    owners: dict[str, str] | None = None,
) -> dict[str, str]:
    """botId/botName for a broker position: the Python bot whose ledger holds it, else by origin.
    A bot position whose owner is not booked yet says so instead of claiming ``manual``."""
    from app.pybots.config import BOT_NAMES

    bot = owners.get(position_id) if owners is not None else rt.position_bot(position_id)
    if bot is None:
        bot = {"AI_AUTOPILOT": "ai_autopilot", "PYTHON_BOT": "python_bot"}.get(
            origin or "", "manual"
        )
    return {"bot_id": bot, "bot_name": BOT_NAMES.get(bot, bot)}


def _problem(status: int, code: str, title: str, detail: str | None = None) -> JSONResponse:
    body: dict[str, Any] = {
        "type": "about:blank",
        "title": title,
        "status": status,
        "code": code,
    }
    if detail:
        body["detail"] = detail
    return JSONResponse(status_code=status, content=body, media_type="application/problem+json")


@router.get("/status", response_model=TradingStatus, response_model_by_alias=True)
async def get_status(request: Request) -> TradingStatus:
    return _rt(request).get_status()


@router.put("/instrument", response_model=TradingStatus, response_model_by_alias=True)
async def set_instrument(request: Request, body: TradingInstrumentSetRequest) -> Any:
    try:
        return await _rt(request).set_instrument(body.instrument)
    except ValueError as exc:
        return _problem(400, "unsupported_instrument", "Unsupported instrument", str(exc))
    except RuntimeError as exc:
        return _problem(409, "instrument_switch_blocked", "Instrument switch blocked", str(exc))


@router.get("/account", response_model=TradingAccount, response_model_by_alias=True)
async def get_account(request: Request) -> TradingAccount:
    rt = _rt(request)
    return await rt.active_adapter().get_account(rt.market_data.latest_tick)


@router.get("/quote")
async def get_symbol_quote(
    request: Request,
    symbol: Annotated[str, Query(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9._/-]+$")],
) -> Any:
    """Read-only bid/ask snapshot ``{symbol, bid, ask, time}`` (time in RFC3339 UTC).

    Used by the gateway FX provider (USDIDR). 404 when the broker does not offer the symbol for
    the active account; this endpoint never places, modifies or closes anything.
    """
    quote = await _rt(request).symbol_quote(symbol)
    if quote is None:
        return _problem(
            404,
            "symbol_unavailable",
            "Symbol not available",
            f"Broker akun aktif tidak menyediakan quote {symbol.strip().upper()}.",
        )
    return quote


@router.get("/orderbook", response_model=TradingOrderBookResponse, response_model_by_alias=True)
async def get_orderbook(
    request: Request,
    depth: Annotated[int, Query(ge=5, le=50)] = 20,
) -> TradingOrderBookResponse:
    return await _rt(request).get_orderbook(depth=depth)


HELPER_WAIT_SECONDS = 0.3
_helpers: set[asyncio.Task[Any]] = set()  # keeps late helpers alive until they finish
# Last H1 candles and pivot per runtime and instrument, shown while a newer pair is still coming.
_last_helpers: dict[tuple[int, str], tuple[list[TradingCandle], Any]] = {}


def _in_background(work: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
    task = asyncio.create_task(work)
    _helpers.add(task)

    def done(t: asyncio.Task[Any]) -> None:
        _helpers.discard(t)
        if not t.cancelled() and t.exception() is not None:
            logger.debug("chart helper failed: %s", t.exception())

    task.add_done_callback(done)
    return task


async def _safe_h1_candles(rt: TradingRuntime) -> list[TradingCandle]:
    try:
        res = await rt.active_adapter().get_candles("H1", count=72)
        if res.items:
            return list(res.items)
    except Exception as exc:
        logger.debug("H1 candles fetch failed for chart structures: %s", exc)
    try:
        return list(rt.market_data.get_candles("H1", count=72).items)
    except Exception as exc:
        logger.debug("Local H1 fallback unavailable for chart structures: %s", exc)
        return []


@router.get(
    "/indicator-settings",
    response_model=IndicatorSettingsRecord,
    response_model_by_alias=True,
)
async def get_indicator_settings_endpoint(request: Request) -> IndicatorSettingsRecord:
    record = _rt(request).store.get_indicator_settings(DEFAULT_ACCOUNT_KEY)
    if record is not None:
        return record
    return IndicatorSettingsRecord(
        settings=get_indicator_settings(DEFAULT_ACCOUNT_KEY), revision=0, updated_at=""
    )


@router.put(
    "/indicator-settings",
    response_model=IndicatorSettingsRecord,
    response_model_by_alias=True,
)
async def put_indicator_settings_endpoint(
    request: Request,
    body: IndicatorSettings,
    expected_revision: Annotated[int | None, Query(alias="expectedRevision", ge=0)] = None,
) -> Any:
    try:
        return _rt(request).store.put_indicator_settings(
            DEFAULT_ACCOUNT_KEY, body, expected_revision=expected_revision
        )
    except OptimisticConcurrencyError as exc:
        return _problem(409, "indicator_settings_conflict", "Revision tidak cocok", str(exc))


@router.get("/candles", response_model=TradingCandlesResponse, response_model_by_alias=True)
async def get_candles(
    request: Request,
    timeframe: Annotated[Timeframe, Query()],
    count: Annotated[int, Query(ge=1, le=1000)] = 200,
    start: Annotated[datetime | None, Query(alias="from")] = None,
    end: Annotated[datetime | None, Query(alias="to")] = None,
) -> TradingCandlesResponse:
    rt = _rt(request)
    now = utc_now()
    ind_cfg = get_indicator_settings()

    async def _maybe_pivot() -> Any:
        return await rt.daily_pivot() if ind_cfg.daily_pivot_enabled else None

    seen = (id(rt), rt.active_instrument)
    with request_priority(Priority.CHART):
        # Tasks keep the priority they were started with. The candles take the first slot.
        shown = asyncio.create_task(
            rt.active_adapter().get_candles(timeframe, count=count, start=start, end=end)
        )
        h1 = None if timeframe == "H1" else _in_background(_safe_h1_candles(rt))
        daily = _in_background(_maybe_pivot())
    candles, schedule = await asyncio.gather(shown, rt.economic_calendar.snapshot(now))
    # The helpers only draw zones and pivot lines: the candles do not wait long for them. A late
    # one finishes on its own and is there, from the cache, at the next refresh.
    helpers = [t for t in (h1, daily) if t is not None]
    await asyncio.wait(helpers, timeout=HELPER_WAIT_SECONDS)
    old_h1, old_pivot = _last_helpers.get(seen, ([], None))
    if h1 is None:
        h1_items = list(candles.items)
    else:
        h1_items = h1.result() if h1.done() else old_h1
    pivot = daily.result() if daily.done() and daily.exception() is None else old_pivot
    _last_helpers[seen] = (h1_items, pivot)
    raw_structures = build_chart_structures(
        candles.items,
        timeframe,
        h1_candles=h1_items,
        now=now,
        instrument=rt.active_instrument,
        settings=ind_cfg,
    )
    structures = TradingChartStructures.model_validate(raw_structures)
    return candles.model_copy(
        update={
            "daily_pivot": pivot if ind_cfg.daily_pivot_enabled else None,
            "economic_calendar": schedule,
            "structures": structures,
        }
    )


@router.get(
    "/public-chart/activity",
    response_model=PublicChartActivity,
    response_model_by_alias=True,
)
async def get_public_chart_activity(
    request: Request,
    instrument: Annotated[CanonicalInstrument | None, Query()] = None,
) -> PublicChartActivity:
    rt = _rt(request)
    adapter = rt.active_adapter()
    tick = rt.market_data.latest_tick
    positions = await adapter.list_positions(tick)
    if instrument is not None:
        own = rt.quote_for_instrument(instrument)
        return guest_activity(rt, rt.chart_activity.snapshot(
            adapter.mode,
            instrument,
            positions,
            live_mid=float((own.bid + own.ask) / Decimal("2")) if own is not None else None,
            only_instrument=True,
            include_untagged=instrument == normalize_instrument(rt.market_data.instrument),
        ))
    live_mid = float((tick.bid + tick.ask) / Decimal("2")) if tick is not None else None
    return guest_activity(rt, rt.chart_activity.snapshot(
        adapter.mode, rt.market_data.instrument, positions, live_mid=live_mid
    ))


@router.get("/positions", response_model=TradingPositionsResponse, response_model_by_alias=True)
async def list_positions(request: Request) -> TradingPositionsResponse:
    rt = _rt(request)
    adapter = rt.active_adapter()
    items = await adapter.list_positions(rt.market_data.latest_tick)
    try:
        rt.origins.reconcile(items)
    except Exception as exc:
        logger.warning("Position origin reconcile skipped: %s", exc)
    described = rt.origins.describe_many(items)
    owners = rt.position_bots_map()
    items = [
        p.model_copy(
            update={
                "origin": (
                    info := described.get(str(p.id)) or rt.origins.describe(p.id, p.comment)
                )["origin"],
                "manual_ratchet_allowed": info["manualRatchetAllowed"],
                **_bot_fields(rt, str(p.id), info["origin"], owners=owners),
                "trailing_distance": rt.manual.trailing_distance(p.id),
                "scale_out": rt.manual.scale_out_of(p.id),
            }
        )
        for p in items
    ]
    return TradingPositionsResponse(mode=adapter.mode, items=items)


class RatchetPermissionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    allowed: StrictBool


@router.post("/positions/{position_id}/ratchet-permission")
async def set_ratchet_permission(
    request: Request, position_id: str, body: RatchetPermissionRequest
) -> Any:
    """Owner toggle: let the Python ratchet and AI guard a MANUAL/EXTERNAL position."""
    rt = _rt(request)
    adapter = rt.active_adapter()
    positions = await adapter.list_positions(rt.market_data.latest_tick)
    pos = next((p for p in positions if p.id == position_id), None)
    if pos is None:
        return _problem(404, "position_not_found", "Open position not found")
    rt.origins.reconcile([pos])
    rt.origins.set_manual_ratchet_allowed(position_id, body.allowed)
    rt.store.append_audit(
        "trading.position.ratchet_permission",
        {"positionId": position_id, "allowed": body.allowed},
    )
    info = rt.origins.describe(position_id, pos.comment)
    return {"positionId": position_id, **info}


@router.post(
    "/positions",
    status_code=202,
    response_model=TradingOperationAck,
    response_model_by_alias=True,
)
async def open_position(
    request: Request,
    body: TradingOpenPositionRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> Any:
    rt = _rt(request)
    try:
        decision, ack = await rt.open_position_guarded(
            body,
            source="manual",
            client_request_id=idempotency_key or str(uuid.uuid4()),
        )
    except OptimisticConcurrencyError as exc:
        return _problem(409, "stale_version", "Concurrent ledger modification", str(exc))
    except NoAccountError:
        raise
    except ValueError as exc:
        return _problem(422, "trading_rule_rejected", "Order validation failed", str(exc))

    if not decision.allowed or ack is None:
        return _problem(
            422,
            "risk_guard_blocked",
            "Blocked by Hard Risk Guard",
            "; ".join(decision.reasons),
        )
    return ack


@router.delete(
    "/positions/{position_id}",
    status_code=202,
    response_model=TradingOperationAck,
    response_model_by_alias=True,
)
async def close_position(
    request: Request,
    position_id: str,
    volume: str | None = Query(default=None),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> Any:
    rt = _rt(request)
    try:
        vol_dec = parse_decimal(volume, name="volume") if volume is not None else None
        return await rt.close_position_guarded(
            position_id,
            volume=vol_dec,
            quote=rt.market_data.latest_tick,
            client_request_id=idempotency_key or str(uuid.uuid4()),
        )
    except KeyError:
        return _problem(404, "position_not_found", "Open position not found")
    except OptimisticConcurrencyError as exc:
        return _problem(409, "stale_version", "Concurrent ledger modification", str(exc))
    except NoAccountError:
        raise
    except ValueError as exc:
        return _problem(422, "trading_rule_rejected", "Close validation failed", str(exc))


@router.get("/orders", response_model=TradingOrdersResponse, response_model_by_alias=True)
async def list_orders(request: Request) -> TradingOrdersResponse:
    rt = _rt(request)
    adapter = rt.active_adapter()
    items = await adapter.list_orders()
    return TradingOrdersResponse(mode=adapter.mode, items=items)


@router.post(
    "/orders",
    status_code=202,
    response_model=TradingOperationAck,
    response_model_by_alias=True,
)
async def place_order(
    request: Request,
    body: TradingPlaceOrderRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> Any:
    rt = _rt(request)
    if rt.market_data.latest_tick is None:
        profile = get_instrument_profile(rt.active_instrument)
        return _problem(
            503, "no_market_quote", f"No live {profile.display_name} quote available"
        )
    try:
        decision, ack = await rt.place_order_guarded(
            body,
            source="manual",
            client_request_id=idempotency_key or str(uuid.uuid4()),
        )
    except KeyError:
        return _problem(404, "position_not_found", "Target position not found")
    except NoAccountError:
        raise
    except ValueError as exc:
        return _problem(422, "trading_rule_rejected", "Order validation failed", str(exc))

    if not decision.allowed or ack is None:
        return _problem(
            422,
            "risk_guard_blocked",
            "Blocked by Hard Risk Guard",
            "; ".join(decision.reasons),
        )
    return ack


@router.patch(
    "/orders/{order_id}",
    status_code=202,
    response_model=TradingOperationAck,
    response_model_by_alias=True,
)
async def modify_order(
    request: Request,
    order_id: str,
    body: TradingModifyOrderRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> Any:
    rt = _rt(request)
    try:
        decision, ack = await rt.modify_order_guarded(
            order_id,
            body,
            source="manual",
            client_request_id=idempotency_key or str(uuid.uuid4()),
        )
    except KeyError:
        return _problem(404, "order_not_found", "Active order not found")
    except NoAccountError:
        raise
    except ValueError as exc:
        return _problem(422, "trading_rule_rejected", "Order modify failed", str(exc))

    if not decision.allowed or ack is None:
        return _problem(
            422,
            "risk_guard_blocked",
            "Blocked by Hard Risk Guard",
            "; ".join(decision.reasons),
        )
    return ack


@router.delete(
    "/orders/{order_id}",
    status_code=202,
    response_model=TradingOperationAck,
    response_model_by_alias=True,
)
async def cancel_order(
    request: Request,
    order_id: str,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> Any:
    rt = _rt(request)
    try:
        decision, ack = await rt.cancel_order_guarded(
            order_id,
            source="manual",
            client_request_id=idempotency_key or str(uuid.uuid4()),
        )
    except KeyError:
        return _problem(404, "order_not_found", "Active order not found")
    except NoAccountError:
        raise
    except ValueError as exc:
        return _problem(422, "trading_rule_rejected", "Order cancel failed", str(exc))

    if not decision.allowed or ack is None:
        return _problem(
            422,
            "risk_guard_blocked",
            "Blocked by Hard Risk Guard",
            "; ".join(decision.reasons),
        )
    return ack


@router.get("/history", response_model=TradingHistoryResponse, response_model_by_alias=True)
async def list_history(
    request: Request,
    limit: int = Query(default=50, ge=1, le=100),
    cursor: str | None = Query(default=None),
    kind: str = Query(default="all"),
    origin: str = Query(default="all"),
) -> Any:
    rt = _rt(request)
    try:
        flt = normalize_origin_filter(origin)
    except ValueError as exc:
        return _problem(422, "invalid_origin", "Invalid origin filter", str(exc))
    page = await rt.active_adapter().list_history(limit=limit, cursor=cursor, kind=kind)
    items = list(page.items)
    next_cursor = page.next_cursor
    origins = rt.origins.origin_map()
    owners = rt.position_bots_map()
    items = [
        i.model_copy(
            update={
                "position_origin": origins.get(str(i.position_id), ORIGIN_EXTERNAL)
                if i.position_id
                else None,
                **(
                    _bot_fields(
                        rt,
                        str(i.position_id),
                        origins.get(str(i.position_id), ORIGIN_EXTERNAL),
                        owners=owners,
                    )
                    if i.position_id
                    else {}
                ),
            }
        )
        for i in items
    ]
    if flt != "all":
        items = filter_by_origin(items, origins, flt)
    return page.model_copy(update={"items": items, "next_cursor": next_cursor})


@router.get("/performance/summary")
async def get_performance_summary(
    request: Request,
    origin: str = Query(default="all"),
) -> Any:
    """Period Start Balance, portfolio growth (trading PnL only), equity curve and max DD.

    ``origin`` = all | ai | manual selects which KPI block is returned under ``kpis``.
    """
    try:
        normalize_origin_filter(origin)
    except ValueError as exc:
        return _problem(422, "invalid_origin", "Invalid origin filter", str(exc))
    return await _rt(request).performance_summary(origin=origin)


@router.get("/risk-limits", response_model=TradingRiskLimits, response_model_by_alias=True)
async def get_risk_limits(
    request: Request,
    instrument: Annotated[str | None, Query()] = None,
) -> TradingRiskLimits:
    return _rt(request).store.get_risk_limits(instrument=instrument)


def _drop_null_required(model: type[BaseModel], data: dict[str, Any]) -> dict[str, Any]:
    """Remove ``null`` values of fields that cannot hold null (empty = keep the current value);
    a null on a nullable field keeps its meaning (for example: clear that limit)."""
    out = dict(data)
    for name, field in model.model_fields.items():
        if type(None) in get_args(field.annotation):
            continue
        for key in {name, field.alias or name}:
            if key in out and out[key] is None:
                out.pop(key)
    return out


def prepare_risk_limits_body(raw: dict[str, Any], current: TradingRiskLimits) -> dict[str, Any]:
    """PUT /risk-limits: nothing is mandatory. Omitted or null scalars keep the stored value
    (the store merges on ``model_fields_set``); inside ``instruments.<SYM>`` the formerly
    required ``instrument`` defaults to the map key and ``maxLotPerTrade`` to the stored lot.
    Values that ARE sent are validated exactly as before."""
    data = _drop_null_required(TradingRiskLimits, raw)
    insts = data.get("instruments")
    if isinstance(insts, dict):
        fixed: dict[str, Any] = {}
        for sym, item in insts.items():
            if not isinstance(item, dict):
                fixed[sym] = item
                continue
            entry = _drop_null_required(TradingInstrumentRiskLimits, item)
            canon = normalize_instrument(str(entry.get("instrument") or sym))
            entry.setdefault("instrument", canon)
            if "maxLotPerTrade" not in entry and "max_lot_per_trade" not in entry:
                cur = current.instruments.get(canon)
                if cur is not None:
                    entry["maxLotPerTrade"] = cur.max_lot_per_trade
            fixed[sym] = entry
        data["instruments"] = fixed
    return data


@router.put("/risk-limits", response_model=TradingRiskLimits, response_model_by_alias=True)
async def update_risk_limits(
    request: Request,
    body: Annotated[dict[str, Any], Body()],
    instrument: Annotated[str | None, Query()] = None,
) -> Any:
    store = _rt(request).store
    try:
        limits = TradingRiskLimits.model_validate(
            prepare_risk_limits_body(body, store.get_risk_limits(instrument=instrument))
        )
    except ValidationError as exc:
        raise RequestValidationError(
            [{**e, "loc": ("body", *e.get("loc", ()))} for e in exc.errors(include_url=False)]
        ) from exc
    try:
        return store.update_risk_limits(limits, instrument=instrument)
    except ValueError as exc:
        return _problem(422, "invalid_risk_limits", "Invalid risk limits", str(exc))


@router.post(
    "/kill-switch",
    response_model=TradingKillSwitchResult,
    response_model_by_alias=True,
)
async def trigger_kill_switch(
    request: Request,
    body: TradingKillSwitchRequest | None = None,
) -> TradingKillSwitchResult:
    reason = body.reason if body and body.reason else "manual_kill_switch"
    return await _rt(request).trigger_kill_switch(by="api", reason=reason)


@router.post(
    "/kill-switch/reset",
    response_model=TradingKillSwitchResetResult,
    response_model_by_alias=True,
)
async def reset_kill_switch(
    request: Request,
    body: TradingKillSwitchResetRequest | None = None,
) -> TradingKillSwitchResetResult:
    reason = body.reason if body and body.reason else None
    return await _rt(request).reset_kill_switch(by="api", reason=reason)


@router.get("/autopilot/public-chart")
async def get_public_chart_visibility(request: Request) -> dict[str, bool]:
    return {"enabled": bool(_rt(request).store.get_app_state()["public_chart_enabled"])}


@router.put("/autopilot/public-chart")
async def set_public_chart_visibility(
    request: Request, enabled: Annotated[StrictBool, Body(embed=True)]
) -> dict[str, bool]:
    return {"enabled": _rt(request).store.set_public_chart_enabled(enabled)}


@router.get("/autopilot/history-view")
async def get_history_view(request: Request, mode: TradingMode | None = None) -> dict[str, str]:
    rt = _rt(request)
    return rt.store.get_view_resets(mode or rt.active_adapter().mode)


@router.post("/autopilot/history-view")
async def reset_history_view(
    request: Request,
    section: Annotated[Literal["chat", "ledger", "performance"], Body(embed=True)],
    mode: TradingMode | None = None,
) -> dict[str, str]:
    rt = _rt(request)
    return rt.store.reset_view(mode or rt.active_adapter().mode, section)


@router.get("/autopilot/state", response_model=TradingAutopilotState, response_model_by_alias=True)
async def get_autopilot_state(
    request: Request,
    log_limit: Annotated[int, Query(alias="logLimit", ge=1, le=100)] = 50,
) -> TradingAutopilotState:
    return _rt(request).autopilot.get_state(log_limit=log_limit)


@router.get("/autopilot/config")
async def get_autopilot_config(request: Request) -> dict[str, Any]:
    """Stored Autopilot settings (also embedded in GET /autopilot/state -> config)."""
    return _rt(request).store.get_autopilot_config().model_dump(mode="json", by_alias=True)


@router.put("/autopilot/config", response_model=TradingAutopilotState, response_model_by_alias=True)
async def update_autopilot_config(
    request: Request,
    body: TradingAutopilotUpdateRequest,
) -> Any:
    rt = _rt(request)
    try:
        return await rt.autopilot.update_config(body)
    except ValueError as exc:
        return _problem(409, "autopilot_update_blocked", "Autopilot update rejected", str(exc))


@router.post("/autopilot/start", response_model=TradingAutopilotState, response_model_by_alias=True)
async def start_autopilot(
    request: Request,
    body: TradingAutopilotUpdateRequest | None = None,
) -> Any:
    rt = _rt(request)
    try:
        return await rt.autopilot.start(body)
    except ValueError as exc:
        return _problem(409, "autopilot_start_blocked", "Autopilot start rejected", str(exc))


@router.post("/autopilot/stop", response_model=TradingAutopilotState, response_model_by_alias=True)
async def stop_autopilot(request: Request) -> Any:
    rt = _rt(request)
    return await rt.autopilot.stop(reason="manual_stop")


@router.post(
    "/autopilot/run-now",
    response_model=TradingAutopilotState,
    response_model_by_alias=True,
)
async def run_autopilot_now(request: Request) -> Any:
    rt = _rt(request)
    await rt.autopilot.run_cycle_once(force=True)
    return rt.autopilot.get_state(log_limit=50)


@router.post(
    "/autopilot/reset-analysis",
    response_model=TradingAutopilotState,
    response_model_by_alias=True,
)
async def reset_autopilot_analysis(request: Request) -> Any:
    rt = _rt(request)
    return rt.autopilot.reset_analysis()


@router.post(
    "/autopilot/halt-reset",
    response_model=TradingAutopilotState,
    response_model_by_alias=True,
)
async def halt_reset_autopilot(request: Request) -> Any:
    """Owner Halt Reset: lift a loss halt and restart the daily-loss window."""
    rt = _rt(request)
    return await rt.autopilot.halt_reset()


class AutopilotOverrideBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["turn_on", "turn_off", "skip_cooldown", "reevaluate_now"]


@router.post(
    "/autopilot/reevaluate-now",
    response_model=TradingAutopilotState,
    response_model_by_alias=True,
)
async def reevaluate_autopilot_now(request: Request) -> Any:
    """Owner asks for an early re-evaluation of a (non-forced) cooldown."""
    rt = _rt(request)
    rt.autopilot.desk.user_override("reevaluate_now")
    rt.autopilot._wake_event.set()
    return rt.autopilot.get_state(log_limit=50)


@router.post(
    "/autopilot/override",
    response_model=TradingAutopilotState,
    response_model_by_alias=True,
)
async def override_autopilot(request: Request, body: AutopilotOverrideBody) -> Any:
    """Owner override of the desk state machine (turn on/off, skip cooldown, re-evaluate)."""
    rt = _rt(request)
    if body.action == "turn_on":
        try:
            return await rt.autopilot.start(reason="manual_start")
        except ValueError as exc:
            return _problem(409, "autopilot_start_blocked", "Autopilot start rejected", str(exc))
    if body.action == "turn_off":
        return await rt.autopilot.stop(reason="manual_stop")
    rt.autopilot.desk.user_override(body.action)
    rt.autopilot._wake_event.set()
    return rt.autopilot.get_state(log_limit=50)


@router.get("/autopilot/journal")
async def get_autopilot_journal(
    request: Request,
    limit: Annotated[int, Query(ge=1, le=200)] = 30,
    mode: TradingMode | None = None,
    origin: str = "all",
) -> Any:
    rt = _rt(request)
    try:
        flt = normalize_origin_filter(origin)
    except ValueError as exc:
        return _problem(422, "invalid_origin", "Invalid origin filter", str(exc))
    target_mode = mode or rt.active_adapter().mode
    if target_mode == rt.active_adapter().mode:
        try:
            await rt.autopilot.sync_trade_journal()
        except Exception as exc:
            logger.debug("Trade journal sync skipped on read: %s", exc)
    entries = rt.store.list_trade_journal(mode=target_mode, limit=limit)
    origins = rt.origins.origin_map()
    ai_entries = ai_autopilot_only(entries, origins)
    ai_ids = {str(e["id"]) for e in ai_entries}
    for entry in entries:
        entry["origin"] = (
            "AI_AUTOPILOT"
            if str(entry["id"]) in ai_ids
            else origins.get(str(entry.get("positionId")), ORIGIN_EXTERNAL)
        )
    shown = (
        entries
        if flt == "all"
        else [e for e in entries if (e["origin"] == "AI_AUTOPILOT") == (flt == "ai")]
    )
    # The AI evaluation (win rate, mistakes, lessons) only learns from AI_AUTOPILOT trades.
    summary = evaluate_trade_journal(ai_entries)
    return {
        "mode": target_mode,
        "origin": flt,
        "summary": summary,
        "entries": shown,
    }


@router.get("/autopilot/audit")
async def get_autopilot_audit(
    request: Request,
    mode: TradingMode | None = None,
    session_id: Annotated[str | None, Query(alias="sessionId")] = None,
    engine_type: Annotated[str | None, Query(alias="engineType")] = None,
    model_name: Annotated[str | None, Query(alias="modelName")] = None,
    date_from: Annotated[str | None, Query(alias="from")] = None,
    date_to: Annotated[str | None, Query(alias="to")] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 300,
    origin: str = "all",
) -> Any:
    rt = _rt(request)
    try:
        flt = normalize_origin_filter(origin)
    except ValueError as exc:
        return _problem(422, "invalid_origin", "Invalid origin filter", str(exc))
    if mode is None or mode == rt.active_adapter().mode:
        try:
            await rt.autopilot.sync_trade_journal()
        except Exception as exc:
            logger.debug("Audit trade journal sync skipped on read: %s", exc)
    return build_audit_report(
        rt.store,
        mode=mode,
        session_id=session_id,
        engine_type=engine_type,
        model_name=model_name,
        date_from=date_from,
        date_to=date_to,
        limit=limit,
        origin=flt,
        origins=rt.origins.origin_map(),
    )


@router.get("/autopilot/audit/session-logs")
async def get_autopilot_session_logs(
    request: Request,
    session_id: Annotated[str, Query(alias="sessionId", min_length=1, max_length=128)],
    after: Annotated[int, Query(ge=0, le=2**63 - 1)] = 0,
    through: Annotated[int | None, Query(ge=0, le=2**63 - 1)] = None,
):
    page = _rt(request).store.export_autopilot_session_logs(session_id, after, through)
    if page is None:
        return _problem(404, "autopilot_session_missing", "Autopilot session not found")
    return page


@router.get("/autopilot/audit/export")
async def export_autopilot_audit(
    request: Request,
    fmt: Annotated[Literal["json", "csv"], Query(alias="format")] = "json",
    scope: Literal["trades", "cycles"] = "trades",
    mode: TradingMode | None = None,
    session_id: Annotated[str | None, Query(alias="sessionId")] = None,
    engine_type: Annotated[str | None, Query(alias="engineType")] = None,
    model_name: Annotated[str | None, Query(alias="modelName")] = None,
    date_from: Annotated[str | None, Query(alias="from")] = None,
    date_to: Annotated[str | None, Query(alias="to")] = None,
    limit: Annotated[int, Query(ge=1, le=2000)] = 1000,
    origin: str = "all",
) -> Response:
    rt = _rt(request)
    try:
        flt = normalize_origin_filter(origin)
    except ValueError as exc:
        return _problem(422, "invalid_origin", "Invalid origin filter", str(exc))
    if mode is None or mode == rt.active_adapter().mode:
        try:
            await rt.autopilot.sync_trade_journal()
        except Exception as exc:
            logger.debug("Audit export journal sync skipped on read: %s", exc)
    report = build_audit_report(
        rt.store,
        mode=mode,
        session_id=session_id,
        engine_type=engine_type,
        model_name=model_name,
        date_from=date_from,
        date_to=date_to,
        limit=limit,
        origin=flt,
        origins=rt.origins.origin_map(),
    )
    stamp = utc_now().strftime("%Y-%m-%d-%H-%M-%S")
    if fmt == "csv":
        body = format_audit_csv(report, scope=scope)
        filename = f"nyxholm-trading-audit-{scope}-{stamp}.csv"
        return Response(
            content=body,
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "no-store",
            },
        )
    body = json.dumps(report, indent=2, ensure_ascii=False)
    filename = f"nyxholm-trading-audit-{stamp}.json"
    return Response(
        content=body,
        media_type="application/json; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@router.post("/chat/stream")
async def chat_stream(request: Request, body: TradingChatRequest) -> StreamingResponse:
    rt = _rt(request)
    return StreamingResponse(
        rt.chat.stream_reply(body),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.websocket("/ws")
async def trading_ws(websocket: WebSocket) -> None:
    await websocket.accept()
    rt: TradingRuntime = websocket.app.state.runtime
    tick_q = rt.market_data.subscribe_queue()
    extra_tick_q = rt.market_data.subscribe_extra_queue()
    event_q = rt.subscribe_ws_events()
    try:
        send_lock = asyncio.Lock()

        async def _send_json(payload: dict[str, Any]) -> None:
            async with send_lock:
                await websocket.send_json(payload)

        # Send initial status & latest quote immediately
        await _send_json(
            {"type": "status", "status": rt.get_status().model_dump(mode="json", by_alias=True)}
        )

        limits_cache: dict[str, tuple[float, Any]] = {}

        def _get_limits(instrument: str) -> Any:
            now_m = time.monotonic()
            cached = limits_cache.get(instrument)
            if cached is not None and now_m - cached[0] < 2.0:
                return cached[1]
            limits = rt.store.get_risk_limits(instrument=instrument)
            limits_cache[instrument] = (now_m, limits)
            return limits

        async def _forward_ticks() -> None:
            last_acct_at = 0.0
            while True:
                tick = await tick_q.get()
                while not tick_q.empty():
                    try:
                        tick = tick_q.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                now_m = time.monotonic()
                limits = _get_limits(tick.instrument)
                acct = None
                if now_m - last_acct_at >= 0.25 and rt.real is not None:
                    try:
                        acct = rt.real.get_account_cached_only(tick)
                    except Exception as exc:
                        logger.debug("WS cached account skipped: %s", exc)
                        acct = None
                    if acct is not None:
                        last_acct_at = now_m
                eff_cs = None
                if acct is not None:
                    try:
                        units_per_usd = max(
                            Decimal("1"), parse_decimal(acct.account_units_per_usd or "1")
                        )
                        eff_cs = parse_decimal(acct.contract_size) / units_per_usd
                    except ValueError:
                        eff_cs = None
                try:
                    ref_lot = parse_decimal(limits.max_lot_per_trade)
                except ValueError:
                    ref_lot = None
                message: dict[str, Any] = {
                    "type": "tick",
                    "quote": tick.to_schema(
                        max_age_ms=limits.max_quote_age_ms,
                        contract_size=eff_cs,
                        ref_lot=ref_lot,
                        median_spread=rt.median_spread_for(tick.instrument),
                    ).model_dump(mode="json", by_alias=True),
                }
                message["bars"] = rt.market_data.live_bars(tick.instrument)
                message["barsEpoch"] = rt.market_data.live_epoch
                if acct is not None:
                    message["account"] = acct.model_dump(mode="json", by_alias=True)
                await _send_json(message)

        async def _forward_extra_ticks() -> None:
            while True:
                first = await extra_tick_q.get()
                latest_by_inst: dict[str, Any] = {first.instrument: first}
                while not extra_tick_q.empty():
                    try:
                        t = extra_tick_q.get_nowait()
                        latest_by_inst[t.instrument] = t
                    except asyncio.QueueEmpty:
                        break
                for tick in latest_by_inst.values():
                    limits = _get_limits(tick.instrument)
                    await _send_json(
                        {
                            "type": "extra_tick",
                            "quote": tick.to_schema(
                                max_age_ms=limits.max_quote_age_ms,
                                median_spread=rt.median_spread_for(tick.instrument),
                            ).model_dump(mode="json", by_alias=True),
                            "bars": rt.market_data.live_bars(tick.instrument),
                            "barsEpoch": rt.market_data.live_epoch,
                        }
                    )
                await asyncio.sleep(0.05)

        async def _forward_events() -> None:
            while True:
                ev = await event_q.get()
                await _send_json(ev)

        async def _drain_client() -> None:
            while True:
                await websocket.receive_text()

        tasks = [
            asyncio.create_task(_forward_ticks()),
            asyncio.create_task(_forward_extra_ticks()),
            asyncio.create_task(_forward_events()),
            asyncio.create_task(_drain_client()),
        ]
        try:
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for p in pending:
                p.cancel()
            for d in done:
                exc = d.exception()
                if exc and not isinstance(exc, WebSocketDisconnect):
                    raise exc
        finally:
            for t in tasks:
                if not t.done():
                    t.cancel()
    except WebSocketDisconnect:
        pass
    finally:
        rt.market_data.unsubscribe_queue(tick_q)
        rt.market_data.unsubscribe_extra_queue(extra_tick_q)
        rt.unsubscribe_ws_events(event_q)


