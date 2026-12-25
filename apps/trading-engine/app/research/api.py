"""FastAPI router for the research journal, hypotheses and session playbook.

Every route is scoped to the active research account. ``accountKey`` in the query (or body) may
be omitted, ``active`` or the active key itself; ``account_key_fn`` maps it to the active
account, which in the live engine is the Gateway registry id of the active real account or
``default`` for the demo simulator. Any other explicit account answers 403, and hypotheses and
playbook rules of another account answer 404.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from app.research.journal import ResearchJournalService
from app.research.store import HYPOTHESIS_STATUSES
from app.timeutil import parse_ts, wib_date_str

logger = logging.getLogger("nyxholm.trading.research")

DEFAULT_ACCOUNT_KEY = "default"
# Background (``wait=false``) generate runs: at most one per account and this many in total.
MAX_BACKGROUND_PER_ACCOUNT = 1
MAX_BACKGROUND_TOTAL = 3
AccountKeyFn = Callable[[str | None], str]


def _static_account_key(requested: str | None) -> str:
    """Without a runtime only ``default`` exists: any other explicit account is refused."""
    text = (requested or "").strip()
    if text.lower() in ("", "active") or text == DEFAULT_ACCOUNT_KEY:
        return DEFAULT_ACCOUNT_KEY
    raise HTTPException(
        403,
        "accountKey hanya boleh akun aktif atau 'active'. Data riset akun lain tidak dapat "
        "diakses dari akun ini; aktifkan akun tersebut terlebih dahulu.",
    )


class _Body(BaseModel):
    model_config = ConfigDict(populate_by_name=True)


class GenerateBody(_Body):
    wib_date: str | None = Field(default=None, alias="wibDate")
    account_key: str | None = Field(default=None, alias="accountKey")


class AttachBacktestBody(_Body):
    run_id: str = Field(alias="runId")
    metrics: dict[str, Any] = Field(default_factory=dict)


class PlaybookBody(_Body):
    rule_md: str = Field(alias="ruleMd", max_length=2000)
    expires_at: datetime | None = Field(default=None, alias="expiresAt")
    account_key: str | None = Field(default=None, alias="accountKey")


def _check_date(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError as exc:
        raise HTTPException(422, "format tanggal harus YYYY-MM-DD") from exc
    return value


def build_research_router(
    service: ResearchJournalService, *, account_key_fn: AccountKeyFn | None = None
) -> APIRouter:
    router = APIRouter(prefix="/v1/trading", tags=["research"])
    resolve = account_key_fn or _static_account_key

    def owned_hypothesis(hyp_id: str, account_key: str) -> None:
        h = service.store.get_hypothesis(hyp_id)
        if h is None or h["accountKey"] != account_key:
            raise HTTPException(404, "hipotesis tidak ditemukan")

    def lifecycle(fn: Any, hyp_id: str, account_key: str | None, *args: Any) -> dict[str, Any]:
        owned_hypothesis(hyp_id, resolve(account_key))
        try:
            return {"hypothesis": fn(hyp_id, *args)}
        except KeyError as exc:
            raise HTTPException(404, "hipotesis tidak ditemukan") from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.get("/journal")
    def get_journal(
        account_key: str | None = Query(None, alias="accountKey"),
        date_from: str | None = Query(None, alias="from"),
        date_to: str | None = Query(None, alias="to"),
    ) -> dict[str, Any]:
        key = resolve(account_key)
        d_from, d_to = _check_date(date_from), _check_date(date_to)
        audits = service.store.list_self_audits(key)
        if d_from or d_to:
            audits = [
                a
                for a in audits
                if (not d_from or wib_date_str(a["ts"]) >= d_from)
                and (not d_to or wib_date_str(a["ts"]) <= d_to)
            ]
        return {
            "accountKey": key,
            "todayWib": wib_date_str(service.now_fn()),
            "selfAudits": audits,
            "activePlaybook": service.active_playbook(key),
            "researchJournals": service.store.list_journals(key, d_from, d_to),
            "hypotheses": service.store.list_hypotheses(key),
        }

    @router.get("/journal/{date}")
    def get_journal_day(
        date: str, account_key: str | None = Query(None, alias="accountKey")
    ) -> dict[str, Any]:
        _check_date(date)
        journal = service.store.get_journal(resolve(account_key), date)
        if journal is None:
            raise HTTPException(404, "jurnal untuk tanggal ini belum ada")
        return journal

    running: dict[tuple[str, str], asyncio.Task[Any]] = {}

    @router.post("/journal/generate", response_model=None)
    async def generate(
        body: GenerateBody | None = None,
        account_key: str | None = Query(None, alias="accountKey"),
        wait: bool = Query(True),
    ) -> dict[str, Any] | JSONResponse:
        """``wait=false`` starts the run in the background and answers 202 at once.

        The LLM role may need several minutes; the web UI uses the background mode and polls
        ``GET /journal`` so the Gateway request timeout never cuts the run.
        """
        body = body or GenerateBody()
        day = _check_date(body.wib_date) or wib_date_str(service.now_fn())
        key = resolve(body.account_key or account_key)
        if wait:
            return await service.generate_for(key, day, source="manual")
        slot = (key, day)
        task = running.get(slot)
        already = task is not None and not task.done()
        if not already:
            active = [s for s, t in running.items() if not t.done()]
            if sum(1 for s in active if s[0] == key) >= MAX_BACKGROUND_PER_ACCOUNT:
                raise HTTPException(
                    429,
                    "Jurnal riset untuk akun ini masih dibuat. Tunggu sampai selesai, lalu "
                    "coba lagi.",
                )
            if len(active) >= MAX_BACKGROUND_TOTAL:
                raise HTTPException(
                    429,
                    "Terlalu banyak jurnal riset yang sedang dibuat. Coba lagi beberapa menit "
                    "lagi.",
                )

            async def run() -> None:
                try:
                    await service.generate_for(key, day, source="manual")
                except Exception as exc:
                    logger.warning("Jurnal riset manual %s %s gagal: %s", key, day, exc)
                finally:
                    running.pop(slot, None)

            running[slot] = asyncio.create_task(run(), name=f"research-manual-{day}")
        return JSONResponse(
            status_code=202,
            content={"accepted": True, "running": already, "accountKey": key, "wibDate": day},
        )

    @router.get("/hypotheses")
    def list_hypotheses(
        account_key: str | None = Query(None, alias="accountKey"),
        status: str | None = None,
    ) -> dict[str, Any]:
        if status is not None and status not in HYPOTHESIS_STATUSES:
            raise HTTPException(422, "status hipotesis tidak dikenal")
        key = resolve(account_key)
        return {"accountKey": key, "hypotheses": service.store.list_hypotheses(key, status)}

    @router.post("/hypotheses/{hyp_id}/propose")
    def propose(
        hyp_id: str, account_key: str | None = Query(None, alias="accountKey")
    ) -> dict[str, Any]:
        return lifecycle(service.propose, hyp_id, account_key)

    @router.post("/hypotheses/{hyp_id}/accept")
    def accept(
        hyp_id: str, account_key: str | None = Query(None, alias="accountKey")
    ) -> dict[str, Any]:
        return lifecycle(service.accept, hyp_id, account_key)

    @router.post("/hypotheses/{hyp_id}/retire")
    def retire(
        hyp_id: str, account_key: str | None = Query(None, alias="accountKey")
    ) -> dict[str, Any]:
        return lifecycle(service.retire, hyp_id, account_key)

    @router.post("/hypotheses/{hyp_id}/attach-backtest")
    def attach(
        hyp_id: str,
        body: AttachBacktestBody,
        account_key: str | None = Query(None, alias="accountKey"),
    ) -> dict[str, Any]:
        return lifecycle(service.attach_backtest, hyp_id, account_key, body.run_id, body.metrics)

    @router.get("/playbook")
    def list_rules(account_key: str | None = Query(None, alias="accountKey")) -> dict[str, Any]:
        key = resolve(account_key)
        return {"accountKey": key, "rules": service.active_playbook(key)}

    @router.post("/playbook")
    def add_rule(
        body: PlaybookBody, account_key: str | None = Query(None, alias="accountKey")
    ) -> dict[str, Any]:
        try:
            expires = parse_ts(body.expires_at) if body.expires_at else None
            return {
                "rule": service.add_playbook_rule(
                    resolve(body.account_key or account_key), body.rule_md, "user", expires
                )
            }
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.delete("/playbook/{rule_id}")
    def delete_rule(
        rule_id: str, account_key: str | None = Query(None, alias="accountKey")
    ) -> dict[str, Any]:
        rule = service.store.get_rule(rule_id)
        if rule is None or rule["accountKey"] != resolve(account_key):
            raise HTTPException(404, "aturan tidak ditemukan atau sudah nonaktif")
        if not service.remove_playbook_rule(rule_id):
            raise HTTPException(404, "aturan tidak ditemukan atau sudah nonaktif")
        return {"ok": True}

    return router
