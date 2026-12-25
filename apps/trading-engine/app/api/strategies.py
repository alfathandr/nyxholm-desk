"""/v1/trading/strategies: strategy documents, proposals, import and compiled prompt preview."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from app.instruments import is_supported_instrument
from app.runtime import TradingRuntime
from app.strategies.runtime_vars import PROFILE_KEYS
from app.strategies.service import build_live_runtime_vars, compile_strategy_prompt
from app.strategies.store import (
    MAX_MARKDOWN_CHARS,
    MAX_RATIONALE_CHARS,
    ProposalNotPending,
    StrategyNotFound,
    StrategyVersionConflict,
)

router = APIRouter(prefix="/v1/trading/strategies", tags=["trading-strategies"])


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class StrategyUpdateRequest(_Body):
    markdown: str = Field(min_length=1, max_length=MAX_MARKDOWN_CHARS)
    expected_version: int = Field(alias="expectedVersion", ge=0)
    updated_by: str | None = Field(default=None, alias="updatedBy", max_length=120)


class StrategyProposalRequest(_Body):
    scope: Literal["general", "profile"]
    profile_key: str | None = Field(default=None, alias="profileKey")
    markdown: str = Field(min_length=1, max_length=MAX_MARKDOWN_CHARS)
    rationale: str = Field(default="", max_length=MAX_RATIONALE_CHARS)
    created_by: str | None = Field(default=None, alias="createdBy", max_length=120)


class StrategyImportRequest(_Body):
    scope: Literal["general", "profile"]
    profile_key: str | None = Field(default=None, alias="profileKey")
    markdown: str = Field(min_length=1, max_length=MAX_MARKDOWN_CHARS)
    updated_by: str | None = Field(default=None, alias="updatedBy", max_length=120)


class StrategyResolveRequest(_Body):
    resolved_by: str | None = Field(default=None, alias="resolvedBy", max_length=120)


def _rt(request: Request) -> TradingRuntime:
    return request.app.state.runtime


def _problem(status: int, code: str, title: str, detail: str | None = None) -> JSONResponse:
    body: dict[str, Any] = {"type": "about:blank", "title": title, "status": status, "code": code}
    if detail:
        body["detail"] = detail
    return JSONResponse(status_code=status, content=body, media_type="application/problem+json")


def _no_store(payload: Any, status: int = 200) -> JSONResponse:
    return JSONResponse(status_code=status, content=payload, headers={"Cache-Control": "no-store"})


@router.get("")
async def list_strategies(request: Request) -> JSONResponse:
    store = _rt(request).strategies
    payload = store.list_active()
    payload["proposals"] = store.list_proposals()
    return _no_store(payload)


def _save(
    request: Request, scope: str, profile_key: str | None, body: StrategyUpdateRequest
) -> JSONResponse:
    try:
        doc = _rt(request).strategies.save(
            scope,
            profile_key,
            body.markdown,
            expected_version=body.expected_version,
            updated_by=body.updated_by or "owner",
            source="user",
        )
    except StrategyVersionConflict as exc:
        return _problem(409, "strategy_version_conflict", "Versi dokumen berubah", str(exc))
    except ValueError as exc:
        return _problem(422, "invalid_strategy", "Dokumen strategi tidak valid", str(exc))
    return _no_store(doc.to_dict())


@router.put("/general")
async def put_general(request: Request, body: StrategyUpdateRequest) -> JSONResponse:
    return _save(request, "general", None, body)


@router.put("/profiles/{profile_key}")
async def put_profile(
    request: Request, profile_key: str, body: StrategyUpdateRequest
) -> JSONResponse:
    if profile_key not in PROFILE_KEYS:
        return _problem(404, "strategy_profile_not_found", "Profile tidak dikenal", profile_key)
    return _save(request, "profile", profile_key, body)


@router.get("/preview")
async def preview(
    request: Request,
    profile_key: Annotated[str | None, Query(alias="profileKey")] = None,
    instrument: Annotated[str | None, Query()] = None,
) -> JSONResponse:
    if profile_key is not None and profile_key not in PROFILE_KEYS:
        return _problem(422, "invalid_profile_key", "Profile tidak dikenal", profile_key)
    if instrument is not None and not is_supported_instrument(instrument):
        return _problem(422, "unsupported_instrument", "Instrumen tidak didukung", instrument)
    rt = _rt(request)
    rv = await build_live_runtime_vars(rt, instrument=instrument)
    assembled = compile_strategy_prompt(rt, rv, profile_key=profile_key)
    payload = assembled.preview()
    payload["profileKey"] = profile_key or rv.profile_key
    payload["detectedProfileKey"] = rv.profile_key
    payload["instrument"] = rv.canonical_instrument
    return _no_store(payload)


@router.post("/proposals")
async def create_proposal(request: Request, body: StrategyProposalRequest) -> JSONResponse:
    try:
        proposal = _rt(request).strategies.create_proposal(
            body.scope,
            body.profile_key,
            body.markdown,
            rationale=body.rationale,
            created_by=body.created_by or "mcp",
        )
    except ValueError as exc:
        return _problem(422, "invalid_strategy_proposal", "Usulan tidak valid", str(exc))
    return _no_store(proposal, status=201)


def _resolve(request: Request, proposal_id: str, *, accept: bool, by: str | None) -> JSONResponse:
    try:
        proposal, doc = _rt(request).strategies.resolve_proposal(
            proposal_id, accept=accept, resolved_by=by or "owner"
        )
    except StrategyNotFound:
        return _problem(404, "strategy_proposal_not_found", "Usulan tidak ditemukan")
    except ProposalNotPending as exc:
        return _problem(409, "strategy_proposal_resolved", "Usulan sudah diproses", str(exc))
    except ValueError as exc:
        return _problem(422, "invalid_strategy_proposal", "Usulan tidak valid", str(exc))
    return _no_store({"proposal": proposal, "document": doc.to_dict() if doc else None})


@router.post("/proposals/{proposal_id}/accept")
async def accept_proposal(
    request: Request, proposal_id: str, body: StrategyResolveRequest | None = None
) -> JSONResponse:
    return _resolve(request, proposal_id, accept=True, by=body.resolved_by if body else None)


@router.post("/proposals/{proposal_id}/reject")
async def reject_proposal(
    request: Request, proposal_id: str, body: StrategyResolveRequest | None = None
) -> JSONResponse:
    return _resolve(request, proposal_id, accept=False, by=body.resolved_by if body else None)


@router.post("/import")
async def import_strategy(request: Request, body: StrategyImportRequest) -> JSONResponse:
    try:
        doc = _rt(request).strategies.save(
            body.scope,
            body.profile_key,
            body.markdown,
            expected_version=None,
            updated_by=body.updated_by or "owner",
            source="user",
        )
    except ValueError as exc:
        return _problem(422, "invalid_strategy", "Dokumen strategi tidak valid", str(exc))
    return _no_store(doc.to_dict(), status=201)
