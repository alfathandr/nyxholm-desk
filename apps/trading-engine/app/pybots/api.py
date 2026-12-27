"""REST control & audit plane for the Python bots: ``/v1/trading/python-bots/*``.

Hermes (through the Gateway ``trading`` module) and the web UI tune, start/stop, audit and roll
back the bots here; config changes are hot-reloaded on the next cycle without a restart.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Literal, get_args

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from app.instruments import normalize_instrument
from app.pybots import custom_guide, insights, lab, rules
from app.pybots.config import BOT_IDS, ConfigError, config_schema
from app.pybots.execution import OwnershipViolation
from app.pybots.mandates import MandateBody, MandatePolicy
from app.pybots.orchestrator import LifecycleError, PyBotsEngine

_TS_KEY = re.compile(r"(At|Until|Ts)$")


def _stamp(obj: Any) -> Any:
    """Make every timestamp explicit UTC (+00:00) and add a ``<key>Wib`` (+07:00) companion."""
    if isinstance(obj, list):
        for x in obj:
            _stamp(x)
    elif isinstance(obj, dict):
        for k in list(obj):
            v = obj[k]
            if isinstance(v, str) and _TS_KEY.search(k) and not k.endswith("Wib") and len(v) >= 16:
                try:
                    datetime.fromisoformat(v.replace("Z", "+00:00"))
                except ValueError:
                    continue
                obj[k] = insights.utc_iso(v)
                obj.setdefault(f"{k}Wib", insights.wib_iso(v))
            else:
                _stamp(v)
    return obj


class UtcRoute(APIRoute):
    """Post-process JSON bodies of successful responses so timestamps are consistent (B7)."""

    def get_route_handler(self) -> Callable[[Request], Any]:
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            resp = await original(request)
            if resp.status_code < 300 and "application/json" in (resp.media_type or ""):
                try:
                    body = _stamp(json.loads(resp.body))
                except (ValueError, TypeError):
                    return resp
                headers = {k: v for k, v in resp.headers.items() if k.lower() != "content-length"}
                return JSONResponse(body, status_code=resp.status_code, headers=headers)
            return resp

        return handler


router = APIRouter(prefix="/v1/trading/python-bots", tags=["python-bots"], route_class=UtcRoute)


def _engine(request: Request) -> PyBotsEngine:
    return request.app.state.runtime.pybots


def _agent(body: Any) -> dict[str, Any]:
    return {"viaAgent": bool(body.viaAgent), "mandateId": body.mandateId}


def _problem(status: int, code: str, title: str, detail: Any = None) -> JSONResponse:
    body: dict[str, Any] = {"type": "about:blank", "title": title, "status": status, "code": code}
    if detail is not None:
        body["detail"] = detail
    return JSONResponse(body, status_code=status, media_type="application/problem+json")


def _with_errors(resp: JSONResponse, items: list[dict[str, Any]]) -> JSONResponse:
    """Add the structured ``errors`` list (path, received, allowed, message) to a problem body."""
    body = json.loads(resp.body)
    body["errors"] = items
    return JSONResponse(body, status_code=resp.status_code, media_type="application/problem+json")


def validation_problem(errors: list[dict[str, Any]]) -> JSONResponse:
    body = {
        "type": "about:blank",
        "title": "Request tidak valid",
        "status": 422,
        "code": "validation_error",
        "detail": [f"{e['path']}: {e['message']}" for e in errors],
        "errors": errors,
    }
    return JSONResponse(body, status_code=422, media_type="application/problem+json")


def request_validation_problem(errors: list[Any]) -> JSONResponse:
    """FastAPI RequestValidationError.errors() -> validation_error problem with allowed values."""
    items: list[dict[str, Any]] = []
    for e in errors:
        loc = [str(x) for x in e.get("loc", ())]
        if loc and loc[0] == "body":
            loc = loc[1:]
        item: dict[str, Any] = {"path": ".".join(loc), "message": str(e.get("msg"))}
        inp = e.get("input")
        if isinstance(inp, str | int | float | bool) or inp is None:
            item["received"] = inp
        ctx = e.get("ctx") or {}
        if e.get("type") == "literal_error" and isinstance(ctx.get("expected"), str):
            item["allowed"] = re.findall(r"'([^']+)'", ctx["expected"])
        for key, name in (("ge", "min"), ("gt", "min"), ("le", "max"), ("lt", "max")):
            if key in ctx:
                item[name] = ctx[key]
        items.append(item)
    return validation_problem(items)


def _handle(exc: Exception) -> JSONResponse:
    if isinstance(exc, ConfigError):
        resp = _problem(422, "invalid_config", "Konfigurasi tidak valid", exc.errors)
        return _with_errors(resp, exc.items)
    if isinstance(exc, LifecycleError):
        return _problem(exc.status, exc.code, str(exc))
    if isinstance(exc, OwnershipViolation):
        return _problem(403, "OWNERSHIP_VIOLATION", str(exc))
    if isinstance(exc, RuntimeError):
        return _problem(409, "conflict", str(exc))
    raise exc


class _Body(BaseModel):
    """Every optional field may be left out or sent as ``null`` (= its default); a blank
    ``updatedBy`` falls back to the default too. Only genuinely required fields stay required."""

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def _null_is_default(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        out = dict(data)
        for name, field in cls.model_fields.items():
            if name not in out or field.is_required():
                continue
            val = out[name]
            nullable = type(None) in get_args(field.annotation)
            if (val is None and not nullable) or (
                name == "updatedBy" and isinstance(val, str) and not val.strip()
            ):
                out.pop(name)
        return out


class ConfigUpdate(_Body):
    updatedBy: str = Field("user", min_length=1, max_length=40)
    reason: str = Field("", max_length=500)
    config: dict[str, Any]
    replace: bool = False
    confirmLive: bool = False
    viaAgent: bool = Field(False, description="diisi gateway untuk panggilan Hermes")
    mandateId: str | None = Field(None, max_length=40)


class Rollback(_Body):
    revision: int = Field(..., ge=1)
    updatedBy: str = Field("user", min_length=1, max_length=40)
    reason: str = Field("rollback", max_length=500)
    confirmLive: bool = False
    viaAgent: bool = Field(False, description="diisi gateway untuk panggilan Hermes")
    mandateId: str | None = Field(None, max_length=40)


class ResetDailyBody(_Body):
    updatedBy: str = Field("user", min_length=1, max_length=40)
    reason: str = Field("", max_length=500)
    confirmLive: bool = False


class StartBody(_Body):
    executionMode: Literal["live"] | None = None
    confirmLive: bool = False
    updatedBy: str | None = Field(None, max_length=40)


class StopBody(_Body):
    closeOpenPositions: bool = False
    updatedBy: str | None = Field(None, max_length=40)


class ReasonBody(_Body):
    reason: str = Field("", max_length=500)
    updatedBy: str | None = Field(None, max_length=40)


class RunOnceBody(_Body):
    instrument: str | None = Field(None, max_length=16)


class CoordinationBody(_Body):
    """Partial update; valid values are listed in GET /coordination -> configSchema."""

    oppositeDirectionPolicy: str | None = None
    sameDirectionStackingPolicy: str | None = None
    maxCombinedInstrumentRiskUsd: float | None = None
    maxTotalOpenPositionsAllBots: int | None = None
    perExecutionModeOverrides: dict[str, Any] | None = None
    botPriority: list[str] | None = None
    updatedBy: str = Field("user", min_length=1, max_length=40)
    reason: str = Field("", max_length=500)
    confirmLive: bool = False
    viaAgent: bool = Field(False, description="diisi gateway untuk panggilan Hermes")
    mandateId: str | None = Field(None, max_length=40)


class CoordinationRollback(_Body):
    revision: int = Field(..., ge=1)
    updatedBy: str = Field("user", min_length=1, max_length=40)
    reason: str = Field("rollback", max_length=500)
    confirmLive: bool = False
    viaAgent: bool = Field(False, description="diisi gateway untuk panggilan Hermes")
    mandateId: str | None = Field(None, max_length=40)


@router.get("")
async def overview(request: Request) -> Any:
    return _engine(request).overview()


class BatchItem(_Body):
    botId: str = Field(..., min_length=1, max_length=40)
    config: dict[str, Any]
    replace: bool = False


class ConfigBatch(_Body):
    items: list[BatchItem] = Field(..., min_length=1, max_length=10)
    updatedBy: str = Field("user", min_length=1, max_length=40)
    reason: str = Field("", max_length=500)
    confirmLive: bool = False
    viaAgent: bool = False
    mandateId: str | None = Field(None, max_length=40)


@router.get("/capabilities")
async def capabilities(request: Request) -> Any:
    return _engine(request).capabilities()


class LiveMultiBody(_Body):
    enabled: bool
    updatedBy: str = Field("user", min_length=1, max_length=40)
    reason: str = Field("", max_length=500)
    confirmLive: bool = False
    viaAgent: bool = False


def _live_multi_view(rt: Any) -> dict[str, Any]:
    state = rt.live_multi_instrument_state()
    active = normalize_instrument(rt.market_data.instrument)
    per: dict[str, Any] = {}
    for inst in rt.tradable_instruments():
        canon = normalize_instrument(inst)
        if canon == active:
            per[canon] = {"active": True, "liveExecutable": True, "reason": None}
            continue
        why = rt.live_cross_problem(canon)
        per[canon] = {
            "active": False,
            "liveExecutable": why is None,
            "reason": why,
            "brokerSymbol": rt._symbol_map.get(canon),  # noqa: SLF001
            "lastVerification": rt.live_symbol_check(canon),
        }
    return {**state, "activeInstrument": active, "instruments": per}


@router.get("/live-multi-instrument")
async def get_live_multi_instrument(request: Request) -> Any:
    return _live_multi_view(request.app.state.runtime)


@router.put("/live-multi-instrument")
async def put_live_multi_instrument(request: Request, body: LiveMultiBody) -> Any:
    """Backwards-compatible endpoint: live multi-instrument is always enabled for active bot
    instruments; calling this refreshes cached broker symbol verifications."""
    rt = request.app.state.runtime
    rt.set_live_multi_instrument(
        True,
        by=("hermes:" if body.viaAgent else "") + (body.updatedBy or "user"),
        reason=body.reason,
    )
    return _live_multi_view(rt)


@router.post("/config/batch")
async def config_batch(
    request: Request,
    body: ConfigBatch,
    dryRun: bool = Query(False),  # noqa: N803
) -> Any:
    try:
        return _engine(request).config_batch(
            [i.model_dump() for i in body.items],
            updated_by=body.updatedBy,
            reason=body.reason,
            confirm_live=body.confirmLive,
            dry_run=dryRun,
            agent=_agent(body),
        )
    except Exception as exc:
        return _handle(exc)


@router.get("/coordination")
async def get_coordination(request: Request) -> Any:
    return _engine(request).coordination_view()


@router.put("/coordination")
async def put_coordination(
    request: Request,
    body: CoordinationBody,
    dryRun: bool = Query(False),  # noqa: N803
) -> Any:
    try:
        patch = body.model_dump(
            exclude_unset=True,
            exclude={"updatedBy", "reason", "confirmLive", "viaAgent", "mandateId"},
        )
        return _engine(request).set_coordination(
            patch,
            body.updatedBy,
            reason=body.reason,
            dry_run=dryRun,
            confirm_live=body.confirmLive,
            agent=_agent(body),
        )
    except Exception as exc:
        return _handle(exc)


@router.get("/coordination/history")
async def coordination_history(request: Request, limit: int = Query(50, ge=1, le=200)) -> Any:
    return {"items": _engine(request).coordination_history(limit)}


@router.post("/coordination/rollback")
async def coordination_rollback(request: Request, body: CoordinationRollback) -> Any:
    try:
        return _engine(request).coordination_rollback(
            body.revision,
            updated_by=body.updatedBy,
            reason=body.reason,
            confirm_live=body.confirmLive,
            agent=_agent(body),
        )
    except Exception as exc:
        return _handle(exc)


@router.post("/pause-all")
async def pause_all(request: Request, body: ReasonBody | None = None) -> Any:
    b = body or ReasonBody()
    return {"paused": _engine(request).pause_all(by=b.updatedBy or "user", reason=b.reason)}


@router.get("/audit")
async def audit(
    request: Request,
    botId: str | None = Query(None, max_length=32),  # noqa: N803 - API casing
    instrument: str | None = Query(None, max_length=16),
    eventType: str | None = Query(None, max_length=40),  # noqa: N803
    skipReason: str | None = Query(None, max_length=40),  # noqa: N803
    limit: int = Query(100, ge=1, le=1000),
    since: str | None = Query(None, max_length=40),
    until: str | None = Query(None, max_length=40),
    cursor: int | None = Query(None, ge=1),
) -> Any:
    """Audit log, newest first. ``nextCursor`` (an event id) goes into ``?cursor=`` for the next
    page; ``skipReason``/``until`` filter reliably in SQL."""
    try:
        return insights.audit_page(
            _engine(request),
            bot_id=botId,
            instrument=instrument.upper() if instrument else None,
            event_type=eventType,
            skip_reason=skipReason,
            since=insights.require_ts(since, "since"),
            until=insights.require_ts(until, "until"),
            limit=limit,
            cursor=cursor,
        )
    except Exception as exc:
        return _handle(exc)


@router.get("/audit/summary")
async def audit_summary(
    request: Request,
    window: str = Query("24h", max_length=4),
    botId: str | None = Query(None, max_length=32),  # noqa: N803
    since: str | None = Query(None, max_length=40),
    until: str | None = Query(None, max_length=40),
) -> Any:
    """Counts of eventType and skipReason per bot, aggregated server side (no truncation)."""
    try:
        secs = {"1h": 3600, "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400}.get(window)
        if secs is None and not since:
            raise LifecycleError(422, "invalid_window", "window harus 1h|24h|7d|30d")
        since_iso = insights.require_ts(since, "since") or (
            datetime.fromtimestamp(time.time() - (secs or 86400), UTC).isoformat()
        )
        return insights.audit_summary(
            _engine(request),
            since=since_iso,
            until=insights.require_ts(until, "until"),
            bot_id=botId,
            window="custom" if since else window,
        )
    except Exception as exc:
        return _handle(exc)


@router.get("/telemetry")
async def telemetry(
    request: Request,
    botId: str | None = Query(None, max_length=32),  # noqa: N803
    mode: str | None = Query(None, max_length=16),
    window: str = Query("24h", max_length=4),
    since: str | None = Query(None, max_length=40),
    until: str | None = Query(None, max_length=40),
    breakdown: bool = Query(False),
    minSample: int = Query(insights.MIN_SAMPLE_DEFAULT, ge=1, le=1000),  # noqa: N803
) -> Any:
    """``breakdown=true`` adds per session (WIB), hour, regime, direction, exit reason and skip
    reason, each with n, win rate (95% CI) and ``sufficientSample``."""
    try:
        return _engine(request).telemetry(
            botId,
            mode,
            window,
            since=since,
            until=until,
            breakdown=breakdown,
            min_sample=minSample,
        )
    except Exception as exc:
        return _handle(exc)


@router.get("/trades")
async def trades(
    request: Request,
    botId: str | None = Query(None, max_length=32),  # noqa: N803
    mode: str | None = Query(None, max_length=16),
    since: str | None = Query(None, max_length=40),
    until: str | None = Query(None, max_length=40),
    limit: int = Query(50, ge=1, le=500),
    cursor: str | None = Query(None, max_length=200),
) -> Any:
    try:
        if mode is not None and mode != "live":
            raise LifecycleError(422, "invalid_mode", "mode harus live")
        return insights.trades(
            _engine(request),
            bot_id=botId,
            mode=mode,
            since=insights.require_ts(since, "since"),
            until=insights.require_ts(until, "until"),
            limit=limit,
            cursor=cursor,
        )
    except Exception as exc:
        return _handle(exc)


@router.get("/health")
async def health(request: Request) -> Any:
    return insights.health(_engine(request))


@router.get("/quote-stats")
async def quote_stats(request: Request) -> Any:
    return insights.quote_stats(_engine(request))


@router.get("/instruments/specs")
async def instrument_specs(
    request: Request, instrument: str | None = Query(None, max_length=16)
) -> Any:
    try:
        return insights.contract_specs(_engine(request), instrument)
    except Exception as exc:
        return _handle(exc)


@router.get("/history")
async def history_all(request: Request, limit: int = Query(100, ge=1, le=500)) -> Any:
    return _engine(request).history_all(limit)


@router.get("/coordination/exposure")
async def exposure(request: Request) -> Any:
    return await insights.exposure(_engine(request))


@router.get("/pause-status")
async def pause_status(request: Request) -> Any:
    return _engine(request).pause_status()


class ResumeAllBody(_Body):
    updatedBy: str = Field("user", min_length=1, max_length=40)
    reason: str = Field("", max_length=500)
    confirm: bool = False
    confirmLive: bool = False


@router.post("/resume-all")
async def resume_all(request: Request, body: ResumeAllBody) -> Any:
    try:
        return _engine(request).resume_all(
            by=body.updatedBy,
            reason=body.reason,
            confirm=body.confirm,
            confirm_live=body.confirmLive,
        )
    except Exception as exc:
        return _handle(exc)


@router.get("/blocked-signals")
async def blocked_signals(
    request: Request,
    botId: str | None = Query(None, max_length=32),  # noqa: N803
    skipReason: str | None = Query(None, max_length=40),  # noqa: N803
    since: str | None = Query(None, max_length=40),
    limit: int = Query(50, ge=1, le=500),
    minSample: int = Query(insights.MIN_SAMPLE_DEFAULT, ge=1, le=1000),  # noqa: N803
) -> Any:
    """whatIfBlocked: hypothetical outcome of signals the filters refused, per skipReason."""
    try:
        return lab.blocked_report(
            _engine(request),
            bot_id=botId,
            skip_reason=skipReason,
            since=insights.require_ts(since, "since"),
            limit=limit,
            min_sample=minSample,
        )
    except Exception as exc:
        return _handle(exc)


# -- AI Autopilot on the bot's positions -----------------------------------------------------------


class AiAutopilotBody(BaseModel):
    """One switch. Unknown fields a proxy adds are ignored, so nothing can block the toggle."""

    model_config = ConfigDict(extra="ignore")

    enabled: StrictBool
    updatedBy: str = Field("user", min_length=1, max_length=40)  # noqa: N815


@router.put("/{bot_id}/ai-autopilot")
async def put_ai_autopilot(request: Request, bot_id: str, body: AiAutopilotBody) -> Any:
    try:
        return _engine(request).set_ai_autopilot(
            bot_id, body.enabled, updated_by=body.updatedBy
        )
    except Exception as exc:
        return _handle(exc)


# -- imported bots -------------------------------------------------------------------------------


class DefinitionText(_Body):
    """What the user pasted or the file they picked, as it is. The checker finds the JSON in it."""

    text: str = Field(..., min_length=1, max_length=rules.MAX_TEXT)
    updatedBy: str = Field("user", min_length=1, max_length=40)  # noqa: N815


class ImportBody(DefinitionText):
    replaceBotId: str | None = Field(None, max_length=32)  # noqa: N815


def _parsed(text: str) -> rules.Program | JSONResponse:
    try:
        return rules.parse(text)
    except rules.DefinitionError as exc:
        resp = _with_errors(
            _problem(422, "invalid_definition", "JSON bot tidak valid", str(exc)), exc.items
        )
        body = json.loads(resp.body)
        body["fixText"] = custom_guide.error_text(exc.items)
        return JSONResponse(body, status_code=422, media_type="application/problem+json")


@router.get("/custom")
async def custom_bots(request: Request) -> Any:
    return _engine(request).custom_view()


@router.get("/custom/guide")
async def guide_for_ai() -> Any:
    return {"text": custom_guide.guide(), "examples": custom_guide.EXAMPLES}


@router.post("/custom/check")
async def check_custom_bot(request: Request, body: ImportBody) -> Any:
    """Read a definition without storing it: the rules in plain words, or what is wrong."""
    program = _parsed(body.text)
    if isinstance(program, JSONResponse):
        return program
    problem = _engine(request).custom.name_problem(program.name, replacing=body.replaceBotId)
    if problem is not None:
        return _handle(ConfigError([f"nama: {problem}"]))
    return {
        "name": program.name,
        "note": program.note,
        "definition": program.definition,
        "summary": program.summary(),
    }


@router.post("/custom")
async def import_custom_bot(request: Request, body: ImportBody) -> Any:
    program = _parsed(body.text)
    if isinstance(program, JSONResponse):
        return program
    try:
        return _engine(request).import_bot(
            program, replace_bot=body.replaceBotId, by=body.updatedBy
        )
    except Exception as exc:
        return _handle(exc)


@router.delete("/custom/{bot_id}")
async def delete_custom_bot(request: Request, bot_id: str) -> Any:
    try:
        _engine(request).delete_bot(bot_id, by="user")
        return {"deleted": bot_id}
    except Exception as exc:
        return _handle(exc)


# -- blackout calendar ---------------------------------------------------------------------------


class BlackoutBody(_Body):
    label: str = Field(..., min_length=1, max_length=80)
    startAt: str = Field(..., max_length=40)  # noqa: N815
    endAt: str = Field(..., max_length=40)  # noqa: N815
    botIds: list[str] = Field(default_factory=list, max_length=3)  # noqa: N815
    instruments: list[str] = Field(default_factory=list, max_length=8)
    updatedBy: str = Field("user", min_length=1, max_length=40)  # noqa: N815


@router.get("/blackouts")
async def list_blackouts(request: Request) -> Any:
    return {"items": _engine(request).store.blackouts()}


@router.post("/blackouts")
async def add_blackout(request: Request, body: BlackoutBody) -> Any:
    try:
        eng = _engine(request)
        s, e = insights.parse_ts(body.startAt), insights.parse_ts(body.endAt)
        if s is None or e is None or e <= s:
            raise LifecycleError(422, "invalid_range", "startAt/endAt ISO-8601 dan endAt > startAt")
        if (e - s).total_seconds() > 7 * 86400:
            raise LifecycleError(422, "invalid_range", "blackout maksimal 7 hari")
        from app.instruments import normalize_instrument

        for b in body.botIds:
            eng._check_bot(b)  # noqa: SLF001
        insts = [normalize_instrument(i) for i in body.instruments]
        bid = eng.store.add_blackout(
            body.label, s.isoformat(), e.isoformat(), body.botIds, insts, body.updatedBy
        )
        for b in body.botIds or list(BOT_IDS):
            eng.store.audit(
                b, "LIFECYCLE", f"blackout '{body.label}' {s.isoformat()} - {e.isoformat()}"
            )
        return next(x for x in eng.store.blackouts() if x["id"] == bid)
    except Exception as exc:
        return _handle(exc)


@router.delete("/blackouts/{blackout_id}")
async def delete_blackout(request: Request, blackout_id: str) -> Any:
    if not _engine(request).store.delete_blackout(blackout_id):
        return _problem(404, "blackout_not_found", "Not Found", "blackout tidak ada")
    return {"deleted": blackout_id}


# -- presets -------------------------------------------------------------------------------------


class PresetBody(_Body):
    name: str = Field(..., pattern=r"^[A-Za-z0-9_.-]{1,40}$")
    botId: str = Field(..., max_length=40)  # noqa: N815
    config: dict[str, Any]
    description: str = Field("", max_length=300)
    updatedBy: str = Field("user", min_length=1, max_length=40)  # noqa: N815


class PresetApply(_Body):
    botId: str = Field(..., max_length=40)  # noqa: N815
    version: int | None = Field(None, ge=1)
    updatedBy: str = Field("user", min_length=1, max_length=40)  # noqa: N815
    reason: str = Field("", max_length=500)
    confirmLive: bool = False  # noqa: N815
    viaAgent: bool = False  # noqa: N815
    mandateId: str | None = Field(None, max_length=40)  # noqa: N815


@router.get("/presets")
async def list_presets(request: Request, allVersions: bool = Query(False)) -> Any:  # noqa: N803
    return {"items": _engine(request).store.presets(all_versions=allVersions)}


@router.post("/presets")
async def save_preset(request: Request, body: PresetBody) -> Any:
    try:
        return lab.save_preset(
            _engine(request), body.name, body.botId, body.config, body.description, body.updatedBy
        )
    except Exception as exc:
        return _handle(exc)


@router.post("/presets/{name}/apply")
async def apply_preset(request: Request, name: str, body: PresetApply) -> Any:
    try:
        eng = _engine(request)
        eng._check_bot(body.botId)  # noqa: SLF001
        found = [
            p
            for p in eng.store.presets(name, all_versions=True)
            if (body.version is None or p["version"] == body.version) and not p["deleted"]
        ]
        if not found:
            raise LifecycleError(404, "preset_not_found", f"preset tidak ada: {name}")
        preset = found[0]
        if preset["botId"] != body.botId:
            raise LifecycleError(
                422, "preset_bot_mismatch", f"preset {name} untuk {preset['botId']}"
            )
        out = eng.update_config(
            body.botId,
            preset["config"],
            updated_by=body.updatedBy,
            reason=f"preset {name} v{preset['version']}"
            + (f": {body.reason}" if body.reason.strip() else ""),
            confirm_live=body.confirmLive,
            agent=_agent(body),
        )
        out["preset"] = {"name": name, "version": preset["version"]}
        return out
    except Exception as exc:
        return _handle(exc)


@router.delete("/presets/{name}")
async def delete_preset(request: Request, name: str) -> Any:
    if not _engine(request).store.delete_preset(name):
        return _problem(404, "preset_not_found", "Not Found", "preset tidak ada")
    return {"deleted": name}


# -- tuning mandates (owner only through the gateway; the agent may read and pause) -------------


class MandateExtend(_Body):
    expiresAt: str = Field(..., max_length=40)  # noqa: N815
    updatedBy: str = Field("owner", min_length=1, max_length=40)  # noqa: N815


class MandateReason(_Body):
    updatedBy: str = Field("owner", min_length=1, max_length=40)  # noqa: N815
    reason: str = Field("", max_length=300)


@router.get("/mandates")
async def list_mandates(request: Request) -> Any:
    return _engine(request).mandates.list()


@router.put("/mandates/policy")
async def set_mandate_policy(request: Request, body: MandatePolicy) -> Any:
    return _engine(request).mandates.set_policy(body)


@router.post("/mandates/pause-all")
async def pause_all_mandates(request: Request, body: MandateReason | None = None) -> Any:
    b = body or MandateReason()
    return _engine(request).mandates.pause_all(b.updatedBy, b.reason)


@router.post("/mandates")
async def create_mandate(request: Request, body: MandateBody) -> Any:
    try:
        return _engine(request).mandates.create(body)
    except Exception as exc:
        return _handle(exc)


@router.get("/mandates/{mandate_id}")
async def get_mandate(request: Request, mandate_id: str) -> Any:
    try:
        return _engine(request).mandates.get(mandate_id)
    except Exception as exc:
        return _handle(exc)


@router.post("/mandates/{mandate_id}/extend")
async def extend_mandate(request: Request, mandate_id: str, body: MandateExtend) -> Any:
    try:
        return _engine(request).mandates.extend(mandate_id, body.expiresAt, body.updatedBy)
    except Exception as exc:
        return _handle(exc)


@router.post("/mandates/{mandate_id}/{action}")
async def mandate_action(
    request: Request,
    mandate_id: str,
    action: Literal["pause", "resume", "revoke"],
    body: MandateReason | None = None,
) -> Any:
    b = body or MandateReason()
    status = {"pause": "paused", "resume": "active", "revoke": "revoked"}[action]
    try:
        return _engine(request).mandates.set_status(mandate_id, status, b.updatedBy, b.reason)
    except Exception as exc:
        return _handle(exc)


@router.get("/chart-activity")
async def chart_activity(
    request: Request,
    instrument: str | None = Query(None, max_length=16),
    limit: int = Query(200, ge=1, le=1000),
) -> Any:
    eng = _engine(request)
    out = eng.chart_activity(instrument or eng.hub.active_instrument(), limit)
    return {**out, "exitPlans": await eng.autopilot_exit_plans(out["instrument"])}


@router.get("/watch-chart")
async def watch_chart(
    request: Request,
    instrument: str = Query(..., min_length=3, max_length=16),
    timeframe: Literal["M1", "M5", "M15", "H1", "H4"] = "M5",
    count: int = Query(120, ge=20, le=500),
) -> Any:
    """Candle + kuotasi read-only untuk kartu pantau; tidak memengaruhi AI atau bot."""
    from app.instruments import SUPPORTED_INSTRUMENTS, normalize_instrument

    canon = normalize_instrument(instrument)
    raw = instrument.strip().upper().replace("/", "")
    if canon not in SUPPORTED_INSTRUMENTS or not raw.startswith(canon):
        return JSONResponse(
            status_code=422,
            content={"code": "invalid_instrument", "title": "Instrumen tidak didukung"},
        )
    eng = _engine(request)
    bars = await eng.hub.candles(canon, timeframe, count)
    quote = await eng.hub.quote(canon)
    return {
        "instrument": canon,
        "timeframe": timeframe,
        "active": canon == eng.hub.active_instrument(),
        "available": bool(bars),
        "reason": None if bars else "no_feed",
        "bars": [{"time": b.t, "open": b.o, "high": b.h, "low": b.l, "close": b.c} for b in bars],
        "quote": {"bid": quote.bid, "ask": quote.ask, "at": quote.observed_at}
        if quote is not None
        else None,
    }


class ExperimentBody(_Body):
    name: str = Field(..., min_length=1, max_length=60)
    config: dict[str, Any]
    updatedBy: str = Field("user", min_length=1, max_length=40)  # noqa: N815


class BacktestBody(_Body):
    config: dict[str, Any] = Field(default_factory=dict)
    replace: bool = False
    instrument: str | None = Field(None, max_length=16)
    fromTs: str | None = Field(None, max_length=40)  # noqa: N815
    toTs: str | None = Field(None, max_length=40)  # noqa: N815
    assumedSpread: float | None = Field(None, gt=0, le=100)  # noqa: N815
    maxHoldMinutes: int = Field(240, ge=1, le=1440)  # noqa: N815


@router.get("/{bot_id}/experiments")
async def list_experiments(
    request: Request,
    bot_id: str,
    minSample: int = Query(insights.MIN_SAMPLE_DEFAULT, ge=1, le=1000),  # noqa: N803
) -> Any:
    try:
        eng = _engine(request)
        eng._check_bot(bot_id)  # noqa: SLF001
        return lab.list_experiments(eng, bot_id, minSample)
    except Exception as exc:
        return _handle(exc)


@router.post("/{bot_id}/experiments")
async def create_experiment(request: Request, bot_id: str, body: ExperimentBody) -> Any:
    try:
        return lab.create_experiment(
            _engine(request), bot_id, body.name, body.config, body.updatedBy
        )
    except Exception as exc:
        return _handle(exc)


@router.post("/{bot_id}/experiments/{experiment_id}/stop")
async def stop_experiment(request: Request, bot_id: str, experiment_id: str) -> Any:
    try:
        _engine(request)._check_bot(bot_id)  # noqa: SLF001
        return lab.stop_experiment(_engine(request), experiment_id, "api")
    except Exception as exc:
        return _handle(exc)


@router.post("/{bot_id}/backtest")
async def run_backtest(request: Request, bot_id: str, body: BacktestBody) -> Any:
    """Replay a candidate config over stored candles; never writes config or touches positions."""
    try:
        return await lab.backtest(
            _engine(request),
            bot_id,
            patch=body.config,
            instrument=body.instrument,
            from_ts=insights.parse_ts(insights.require_ts(body.fromTs, "fromTs")),
            to_ts=insights.parse_ts(insights.require_ts(body.toTs, "toTs")),
            assumed_spread=body.assumedSpread,
            max_hold_minutes=body.maxHoldMinutes,
            replace_config=body.replace,
        )
    except Exception as exc:
        return _handle(exc)


class InstrumentBody(_Body):
    instrument: str = Field(..., max_length=40)
    updatedBy: str = Field("user", min_length=1, max_length=40)  # noqa: N815
    reason: str = Field("", max_length=500)
    confirmLive: bool = False  # noqa: N815
    viaAgent: bool = Field(False, description="diisi gateway untuk panggilan Hermes")  # noqa: N815
    mandateId: str | None = Field(None, max_length=40)  # noqa: N815


class InstrumentSettingsBody(_Body):
    config: dict[str, Any] = Field(default_factory=dict)
    replace: bool = False
    updatedBy: str = Field("user", min_length=1, max_length=40)  # noqa: N815
    reason: str = Field("", max_length=500)
    confirmLive: bool = False  # noqa: N815
    viaAgent: bool = Field(False, description="diisi gateway untuk panggilan Hermes")  # noqa: N815
    mandateId: str | None = Field(None, max_length=40)  # noqa: N815


class InstrumentSettingsReset(_Body):
    updatedBy: str = Field("user", min_length=1, max_length=40)  # noqa: N815
    reason: str = Field("", max_length=500)
    confirmLive: bool = False  # noqa: N815
    viaAgent: bool = Field(False, description="diisi gateway untuk panggilan Hermes")  # noqa: N815
    mandateId: str | None = Field(None, max_length=40)  # noqa: N815


@router.put("/{bot_id}/instrument")
async def put_instrument(
    request: Request,
    bot_id: str,
    body: InstrumentBody,
    dryRun: bool = Query(False),  # noqa: N803
) -> Any:
    """Dropdown instrumen: bot memindai tepat satu instrumen (``instruments=[instrument]``)."""
    try:
        return _engine(request).set_instrument(
            bot_id,
            body.instrument,
            updated_by=body.updatedBy,
            reason=body.reason,
            confirm_live=body.confirmLive,
            dry_run=dryRun,
            agent=_agent(body),
        )
    except Exception as exc:
        return _handle(exc)


class InstrumentToggleBody(_Body):
    enabled: bool
    updatedBy: str = Field("user", min_length=1, max_length=40)  # noqa: N815
    reason: str = Field("", max_length=500)
    confirmLive: bool = False  # noqa: N815
    viaAgent: bool = Field(False, description="diisi gateway untuk panggilan Hermes")  # noqa: N815
    mandateId: str | None = Field(None, max_length=40)  # noqa: N815


@router.put("/{bot_id}/instruments/{instrument}")
async def put_instrument_toggle(
    request: Request,
    bot_id: str,
    instrument: str,
    body: InstrumentToggleBody,
    dryRun: bool = Query(False),  # noqa: N803
) -> Any:
    """Toggle on/off satu instrumen; bot memindai semua instrumen yang ON sekaligus."""
    try:
        return _engine(request).toggle_instrument(
            bot_id,
            instrument,
            body.enabled,
            updated_by=body.updatedBy,
            reason=body.reason,
            confirm_live=body.confirmLive,
            dry_run=dryRun,
            agent=_agent(body),
        )
    except Exception as exc:
        return _handle(exc)


@router.get("/{bot_id}/instrument-settings")
async def get_instrument_settings(request: Request, bot_id: str) -> Any:
    try:
        return _engine(request).instrument_settings(bot_id)
    except Exception as exc:
        return _handle(exc)


@router.put("/{bot_id}/instrument-settings/{instrument}")
async def put_instrument_settings(
    request: Request,
    bot_id: str,
    instrument: str,
    body: InstrumentSettingsBody,
    dryRun: bool = Query(False),  # noqa: N803
) -> Any:
    """Merge flat keys into ``instrumentOverrides[instrument]``; ``null`` removes a key."""
    try:
        return _engine(request).update_instrument_settings(
            bot_id,
            instrument,
            body.config,
            replace=body.replace,
            updated_by=body.updatedBy,
            reason=body.reason,
            confirm_live=body.confirmLive,
            dry_run=dryRun,
            agent=_agent(body),
        )
    except Exception as exc:
        return _handle(exc)


@router.delete("/{bot_id}/instrument-settings/{instrument}")
async def delete_instrument_settings(
    request: Request,
    bot_id: str,
    instrument: str,
    body: InstrumentSettingsReset | None = None,
    dryRun: bool = Query(False),  # noqa: N803
) -> Any:
    b = body or InstrumentSettingsReset()
    try:
        return _engine(request).update_instrument_settings(
            bot_id,
            instrument,
            {},
            reset=True,
            updated_by=b.updatedBy,
            reason=b.reason,
            confirm_live=b.confirmLive,
            dry_run=dryRun,
            agent=_agent(b),
        )
    except Exception as exc:
        return _handle(exc)


@router.get("/{bot_id}/health")
async def bot_health(request: Request, bot_id: str) -> Any:
    try:
        return insights.bot_health(_engine(request), bot_id)
    except Exception as exc:
        return _handle(exc)


@router.get("/{bot_id}/effective-config")
async def effective_config_view(
    request: Request,
    bot_id: str,
    instrument: str | None = Query(None, max_length=16),
    accountProfile: str | None = Query(None, max_length=20),  # noqa: N803
) -> Any:
    try:
        return _engine(request).effective_view(bot_id, instrument, accountProfile)
    except Exception as exc:
        return _handle(exc)


@router.get("/{bot_id}")
async def detail(
    request: Request,
    bot_id: str,
    fields: str | None = Query(None, max_length=200),
    includeSchema: bool = Query(True),  # noqa: N803 - API casing
) -> Any:
    """Bot detail. ``?fields=activeConfig,runtimeState`` keeps only those top-level keys (plus
    botId) and ``?includeSchema=false`` drops the large configSchema, so Hermes' reads are not
    truncated by the gateway."""
    try:
        out = _engine(request).detail(bot_id)
        if not includeSchema:
            out.pop("configSchema", None)
        if fields:
            want = [f.strip() for f in fields.split(",") if f.strip()]
            bad = [f for f in want if f not in out]
            if bad:
                return validation_problem(
                    [
                        {
                            "path": "fields",
                            "received": f,
                            "allowed": sorted(out),
                            "message": "field detail tidak dikenal",
                        }
                        for f in bad
                    ]
                )
            out = {k: v for k, v in out.items() if k in want or k == "botId"}
        return out
    except Exception as exc:
        return _handle(exc)


@router.get("/{bot_id}/config/schema")
async def config_schema_route(request: Request, bot_id: str) -> Any:
    try:
        eng = _engine(request)
        eng._check_bot(bot_id)  # noqa: SLF001
        return {"botId": bot_id, "configSchema": config_schema(bot_id)}
    except Exception as exc:
        return _handle(exc)


@router.put("/{bot_id}/config")
async def put_config(
    request: Request,
    bot_id: str,
    body: ConfigUpdate,
    dryRun: bool = Query(False),  # noqa: N803
) -> Any:
    try:
        return _engine(request).update_config(
            bot_id,
            body.config,
            updated_by=body.updatedBy,
            reason=body.reason,
            replace=body.replace,
            confirm_live=body.confirmLive,
            dry_run=dryRun,
            agent=_agent(body),
        )
    except Exception as exc:
        return _handle(exc)


@router.put("/{bot_id}/config/validate")
async def validate_config_route(request: Request, bot_id: str, body: ConfigUpdate) -> Any:
    """Dry run: validates and returns diff/warnings, never writes."""
    try:
        return _engine(request).update_config(
            bot_id,
            body.config,
            updated_by=body.updatedBy,
            reason=body.reason,
            replace=body.replace,
            confirm_live=body.confirmLive,
            dry_run=True,
            agent=_agent(body),
        )
    except Exception as exc:
        return _handle(exc)


@router.get("/{bot_id}/config/history")
async def config_history(
    request: Request, bot_id: str, limit: int = Query(50, ge=1, le=500)
) -> Any:
    eng = _engine(request)
    try:
        eng._check_bot(bot_id)  # noqa: SLF001
    except Exception as exc:
        return _handle(exc)
    return {"items": eng.store.config_history(bot_id, limit)}


@router.post("/{bot_id}/config/rollback")
async def rollback(request: Request, bot_id: str, body: Rollback) -> Any:
    try:
        return _engine(request).rollback(
            bot_id,
            body.revision,
            updated_by=body.updatedBy,
            reason=body.reason,
            confirm_live=body.confirmLive,
            agent=_agent(body),
        )
    except Exception as exc:
        return _handle(exc)


@router.post("/{bot_id}/start")
async def start(request: Request, bot_id: str, body: StartBody | None = None) -> Any:
    b = body or StartBody()
    try:
        return _engine(request).start_bot(
            bot_id, b.executionMode, confirm_live=b.confirmLive, by=b.updatedBy or "user"
        )
    except Exception as exc:
        return _handle(exc)


@router.post("/{bot_id}/stop")
async def stop(request: Request, bot_id: str, body: StopBody | None = None) -> Any:
    b = body or StopBody()
    try:
        return await _engine(request).stop_bot(
            bot_id, close_positions=b.closeOpenPositions, by=b.updatedBy or "user"
        )
    except Exception as exc:
        return _handle(exc)


@router.post("/{bot_id}/pause")
async def pause(request: Request, bot_id: str, body: ReasonBody | None = None) -> Any:
    b = body or ReasonBody()
    try:
        return _engine(request).pause_bot(bot_id, by=b.updatedBy or "user", paused=True)
    except Exception as exc:
        return _handle(exc)


@router.post("/{bot_id}/resume")
async def resume(request: Request, bot_id: str, body: ReasonBody | None = None) -> Any:
    b = body or ReasonBody()
    try:
        return _engine(request).pause_bot(bot_id, by=b.updatedBy or "user", paused=False)
    except Exception as exc:
        return _handle(exc)


@router.post("/{bot_id}/reset-cooldown")
async def reset_cooldown(request: Request, bot_id: str, body: ReasonBody | None = None) -> Any:
    b = body or ReasonBody()
    try:
        return _engine(request).reset_cooldown(bot_id, by=b.updatedBy or "user", reason=b.reason)
    except Exception as exc:
        return _handle(exc)


class ReleaseUnknownBody(BaseModel):
    confirm: bool = False
    reason: str = Field("", max_length=200)
    instrument: str | None = None
    updatedBy: str | None = None
    acknowledgePositionIds: list[str] = Field(default_factory=list, max_length=20)


@router.post("/{bot_id}/release-unknown-orders")
async def release_unknown_orders(
    request: Request, bot_id: str, body: ReleaseUnknownBody
) -> Any:
    """Owner only: unblock an instrument after checking the broker by hand."""
    if not body.confirm:
        return JSONResponse(
            status_code=400,
            content={"error": {"code": "CONFIRM_REQUIRED", "message": "confirm=true wajib"}},
        )
    try:
        released = await _engine(request).release_unknown_orders(
            bot_id,
            instrument=body.instrument.upper() if body.instrument else None,
            by=body.updatedBy or "user",
            reason=body.reason,
            acknowledged=body.acknowledgePositionIds,
        )
    except Exception as exc:
        return _handle(exc)
    return {"released": released}


@router.post("/reset-daily-state-all")
async def reset_daily_state_all(request: Request, body: ResetDailyBody) -> Any:
    try:
        return _engine(request).reset_daily_state_all(
            by=body.updatedBy, reason=body.reason, confirm_live=body.confirmLive
        )
    except Exception as exc:
        return _handle(exc)


@router.post("/{bot_id}/reset-daily-state")
async def reset_daily_state(request: Request, bot_id: str, body: ResetDailyBody) -> Any:
    try:
        return _engine(request).reset_daily_state(
            bot_id, by=body.updatedBy, reason=body.reason, confirm_live=body.confirmLive
        )
    except Exception as exc:
        return _handle(exc)


@router.post("/{bot_id}/close-positions")
async def close_positions(request: Request, bot_id: str, body: ReasonBody | None = None) -> Any:
    b = body or ReasonBody()
    try:
        return await _engine(request).close_bot_positions(
            bot_id, reason=b.reason or f"close-positions oleh {b.updatedBy or 'user'}"
        )
    except Exception as exc:
        return _handle(exc)


@router.post("/{bot_id}/run-once")
async def run_once(request: Request, bot_id: str, body: RunOnceBody | None = None) -> Any:
    b = body or RunOnceBody()
    try:
        return await _engine(request).run_once(bot_id, b.instrument)
    except Exception as exc:
        return _handle(exc)
