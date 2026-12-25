"""Research journal: lifecycle, dedupe, deterministic fallback, playbook expiry, API."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.research.api import build_research_router
from app.research.journal import (
    DETERMINISTIC_MODEL,
    ResearchJournalService,
    build_day_context,
    next_run_at,
    validate_hypothesis,
)

NOW = datetime(2026, 3, 10, 5, 0, tzinfo=UTC)  # 12:00 WIB


def hyp(title="Sweep low Asia lalu reversal London", **kw):
    h = {
        "title": title,
        "conditions": ["Harga sweep low Asia 3300.50 antara 07:00-13:00 WIB", "RSI M15 < 30"],
        "trigger": "Close M5 di atas low yang disapu",
        "invalidation": "Close M5 di bawah 3299.00",
        "expectedTarget": "3312.00",
        "evidence": "terlihat 09:40 WIB",
    }
    h.update(kw)
    return h


def llm_returning(*hyps, obs=()):
    def invoke(*, role, system_prompt, payload):
        assert role == "daily_research_journal"
        return {
            "sessionMap": {"asia": {"wibHours": "06:00-14:00 WIB"}},
            "summary": "ringkas",
            "hypotheses": list(hyps),
            "observationsOnExisting": list(obs),
        }

    return invoke


@pytest.fixture
def svc():
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    return ResearchJournalService(conn, now_fn=lambda: NOW)


async def test_lifecycle_and_dedupe(svc):
    for day in ("2026-03-08", "2026-03-09"):
        await svc.generate("a", day, llm_returning(hyp(title="sweep Asia low reversal London")))
        await svc.generate("a", day, llm_returning(hyp()))  # same day regen still merges
    hs = svc.store.list_hypotheses("a")
    assert len(hs) == 1  # deduped by normalized title
    h = hs[0]
    assert h["stats"]["appeared"] == 4 and h["status"] == "CANDIDATE"
    svc.attach_backtest(h["id"], "run1", {"winrate": 0.6, "pf": 1.4})
    assert svc.store.get_hypothesis(h["id"])["status"] == "BACKTESTED"
    with pytest.raises(ValueError):
        svc.accept(h["id"])
    svc.propose(h["id"])
    assert svc.accept(h["id"])["status"] == "ACTIVE_PLAYBOOK"
    assert svc.store.get_hypothesis(h["id"])["stats"]["backtest"]["runId"] == "run1"


async def test_no_candidate_when_valid_ratio_low(svc):
    for i in range(3):
        await svc.generate("a", f"2026-03-0{i + 1}", llm_returning(hyp(outcome="failed")))
    assert svc.store.list_hypotheses("a")[0]["status"] == "OBSERVATION"


async def test_retire_on_failed_ratio_and_observations(svc):
    await svc.generate("a", "2026-03-01", llm_returning(hyp()))
    hid = svc.store.list_hypotheses("a")[0]["id"]
    for i in range(5):
        await svc.generate(
            "a",
            f"2026-03-0{i + 2}",
            llm_returning(obs=[{"hypothesisId": hid, "outcome": "failed"}]),
        )
    assert svc.store.get_hypothesis(hid)["status"] == "RETIRED"
    assert svc.retire(hid)["status"] == "RETIRED"


def test_validate_rejects_vague():
    assert validate_hypothesis(hyp(conditions=["pasar cenderung naik"]))[0] is None
    assert validate_hypothesis(hyp(trigger=""))[0] is None
    assert validate_hypothesis(hyp(invalidation="x"))[0] is None
    assert validate_hypothesis(hyp())[0] is not None


async def test_vague_rejected_in_generate(svc):
    j = await svc.generate("a", "2026-03-01", llm_returning(hyp(conditions=["naik terus"])))
    assert svc.store.list_hypotheses("a") == []
    assert len(j["raw"]["rejectedHypotheses"]) == 1


async def test_deterministic_fallback(svc):
    trades = [
        {"closedAt": "2026-03-10T02:00:00Z", "netPnl": 5},
        {"closedAt": "2026-03-10T08:00:00Z", "netPnl": -2},
    ]

    def boom(**_):
        raise RuntimeError("down")

    j = await svc.generate("a", "2026-03-10", boom, context={"trades": trades})
    assert j["model"] == DETERMINISTIC_MODEL
    assert svc.store.list_hypotheses("a") == []
    assert j["sessionMap"]["asia"]["stats"]["trades"] == 1  # 09:00 WIB
    assert j["sessionMap"]["overlap"]["stats"]["trades"] == 0
    j2 = await svc.generate("a", "2026-03-10", None)
    assert j2["model"] == DETERMINISTIC_MODEL
    assert len(svc.store.list_journals("a")) == 1


def test_build_day_context_pure():
    a = build_day_context(
        "a", "2026-03-10", [{"netPnl": 1, "closedAt": "2026-03-10T02:00:00Z"}], []
    )
    b = build_day_context(
        "a", "2026-03-10", [{"netPnl": 1, "closedAt": "2026-03-10T02:00:00Z"}], []
    )
    assert a == b and a["totals"]["trades"] == 1


def test_playbook_expiry_at_wib_day_boundary(svc):
    rule = svc.add_playbook_rule("a", "Hindari entry BUY sebelum 14:00 WIB", "user", now=NOW)
    assert rule["expiresAt"].startswith("2026-03-10T17:00:00")  # 00:00 WIB next day
    before = datetime(2026, 3, 10, 16, 59, tzinfo=UTC)
    after = datetime(2026, 3, 10, 17, 0, tzinfo=UTC)
    assert len(svc.active_playbook("a", before)) == 1
    assert "Active 24h Session Playbook" in svc.playbook_section_markdown("a", before)
    assert svc.active_playbook("a", after) == []
    assert svc.playbook_section_markdown("a", after) == ""
    # explicit expiry is capped at 24h
    far = svc.add_playbook_rule("a", "r", "user", NOW + timedelta(days=5), now=NOW)
    assert far["expiresAt"].startswith("2026-03-11T05:00:00")


def test_self_audit_creates_rule(svc):
    a = svc.record_self_audit(
        "a",
        trigger="loss_streak",
        classification="REGIME_MISMATCH",
        diagnostic={"losses": 3},
        ai_summary="rezim range",
        playbook_correction="Kurangi lot 50% sampai 20:00 WIB",
        now=NOW,
    )
    assert a["expiresAtWib"].endswith("+07:00")
    assert len(svc.active_playbook("a", NOW)) == 1
    with pytest.raises(ValueError):
        svc.record_self_audit(
            "a", trigger="t", classification="X", diagnostic={}, ai_summary="", now=NOW
        )


def test_next_run_at():
    n = next_run_at(NOW)
    assert n == datetime(2026, 3, 10, 16, 55, tzinfo=UTC)
    assert next_run_at(n) == datetime(2026, 3, 11, 16, 55, tzinfo=UTC)


def test_api(svc):
    svc.llm_invoke = llm_returning(hyp())
    svc.context_provider = lambda acc, day: {"trades": []}
    app = FastAPI()
    app.include_router(build_research_router(svc))
    c = TestClient(app)
    r = c.post("/v1/trading/journal/generate", json={"wibDate": "2026-03-10"})
    assert r.status_code == 200 and r.json()["source"] == "manual"
    assert c.get("/v1/trading/journal/2026-03-10").status_code == 200
    assert c.get("/v1/trading/journal/2026-03-09").status_code == 404
    assert c.get("/v1/trading/journal/bad").status_code == 422
    body = c.get("/v1/trading/journal", params={"from": "2026-03-01", "to": "2026-03-31"}).json()
    assert set(body) >= {"selfAudits", "activePlaybook", "researchJournals", "hypotheses"}
    assert body["accountKey"] == "default"
    hid = c.get("/v1/trading/hypotheses").json()["hypotheses"][0]["id"]
    assert c.post(f"/v1/trading/hypotheses/{hid}/propose").status_code == 409
    assert c.post("/v1/trading/hypotheses/zzz/accept").status_code == 404
    assert (
        c.post(
            f"/v1/trading/hypotheses/{hid}/attach-backtest", json={"runId": "r", "metrics": {}}
        ).status_code
        == 409
    )
    assert (
        c.post(f"/v1/trading/hypotheses/{hid}/retire").json()["hypothesis"]["status"] == "RETIRED"
    )
    rule = c.post("/v1/trading/playbook", json={"ruleMd": "Jangan entry saat NFP"}).json()["rule"]
    assert c.get("/v1/trading/journal").json()["activePlaybook"][0]["id"] == rule["id"]
    assert c.delete(f"/v1/trading/playbook/{rule['id']}").status_code == 200
    assert c.delete(f"/v1/trading/playbook/{rule['id']}").status_code == 404
