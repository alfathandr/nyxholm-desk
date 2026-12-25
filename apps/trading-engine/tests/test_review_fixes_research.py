"""Regression tests: season reset and research API stay inside the active research account."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.ledger import season as season_ledger
from app.main import create_app
from app.research.api import build_research_router
from app.research.journal import ResearchJournalService
from app.research.store import SCHEMA as RESEARCH_SCHEMA
from app.research.wiring import research_account_key
from tests.test_autopilot_desk_live import _runtime, _tick
from tests.test_research_wiring import _settings

ACC_B = "acc-gw-b"


def _seed_research(rt: Any, account_key: str, tag: str) -> None:
    with rt.store.transaction() as conn:
        conn.executescript(RESEARCH_SCHEMA)
        conn.execute(
            "INSERT INTO self_audits VALUES (?,?,?,?,?,?,?,?,?)",
            (f"sa-{tag}", account_key, "2026-12-01T00:00:00+00:00", "t", "MARKET_NOISE",
             "{}", f"audit {tag}", None, None),
        )
        conn.execute(
            "INSERT INTO session_playbook VALUES (?,?,?,?,?,?,?)",
            (f"pb-{tag}", account_key, "2026-12-01T00:00:00+00:00",
             "2099-01-01T00:00:00+00:00", f"aturan {tag}", "user", 1),
        )
        conn.execute(
            "INSERT INTO research_journals VALUES (?,?,?,?,?,?,?,?,?,?)",
            (f"rj-{tag}", account_key, "2026-12-01", "2026-12-01T00:00:00+00:00", "m", None,
             "{}", f"jurnal {tag}", "{}", "auto"),
        )
        conn.execute(
            "INSERT INTO hypotheses VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (f"hy-{tag}", account_key, f"hipotesis {tag}", "[]", "t", "i", "x",
             "OBSERVATION", "2026-12-01", "2026-12-01", "{}", "[]"),
        )


def _rows(rt: Any, table: str, account_key: str) -> list[dict[str, Any]]:
    with rt.store.connect() as conn:
        return [
            dict(r)
            for r in conn.execute(
                f"SELECT * FROM {table} WHERE account_key = ?",  # noqa: S608 - test table names
                (account_key,),
            ).fetchall()
        ]


@pytest.mark.asyncio
async def test_season_reset_leaves_other_account_research_alone(tmp_path: Path) -> None:
    rt = _runtime(tmp_path)
    await rt.market_data.publish_tick(_tick("3500.00"))
    active = research_account_key(rt)
    assert active == "default"
    _seed_research(rt, active, "a")
    _seed_research(rt, ACC_B, "b")

    result = await season_ledger.reset_season(rt, note="uji isolasi riset")

    # Akun B: tidak terhapus, playbook tetap aktif.
    assert len(_rows(rt, "self_audits", ACC_B)) == 1
    assert [r["active"] for r in _rows(rt, "session_playbook", ACC_B)] == [1]
    assert len(_rows(rt, "research_journals", ACC_B)) == 1
    assert len(_rows(rt, "hypotheses", ACC_B)) == 1
    # Akun A: self audit dibersihkan, playbook dinonaktifkan.
    assert _rows(rt, "self_audits", active) == []
    assert [r["active"] for r in _rows(rt, "session_playbook", active)] == [0]
    assert result["cleared"]["self_audits"] == 1
    assert result["cleared"]["session_playbook_deactivated"] == 1

    # Arsip A hanya memuat data A.
    payload = season_ledger.get_archive_payload(rt.store, result["archiveId"])
    assert payload is not None
    dumped = json.dumps(payload)
    assert ACC_B not in dumped
    for label in ("selfAudits", "sessionPlaybook", "researchJournals", "hypotheses"):
        assert len(payload[label]) == 1
        assert {r["account_key"] for r in payload[label]} == {active}


def test_research_api_rejects_foreign_account_key(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path), auto_connect_exness=False)
    with TestClient(app) as client:
        for path in ("/v1/trading/journal", "/v1/trading/playbook", "/v1/trading/hypotheses"):
            resp = client.get(path, params={"accountKey": ACC_B})
            assert resp.status_code == 403, path
            assert "akun aktif" in resp.json()["detail"]
            assert "\u2014" not in resp.json()["detail"] and "\u2013" not in resp.json()["detail"]
        resp = client.post(
            "/v1/trading/playbook", json={"ruleMd": "Aturan asing", "accountKey": ACC_B}
        )
        assert resp.status_code == 403
        for alias in ("active", "default"):
            ok = client.get("/v1/trading/playbook", params={"accountKey": alias})
            assert ok.status_code == 200
        assert client.get("/v1/trading/playbook").json()["accountKey"] == "default"


def test_static_research_router_rejects_foreign_account_key() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    app = FastAPI()
    app.include_router(build_research_router(ResearchJournalService(conn)))
    c = TestClient(app)
    assert c.get("/v1/trading/journal", params={"accountKey": ACC_B}).status_code == 403
    assert c.get("/v1/trading/journal", params={"accountKey": "active"}).status_code == 200


def test_background_generate_is_capped_per_account_and_total() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    svc = ResearchJournalService(conn)
    release = threading.Event()
    started: list[tuple[str, str]] = []

    async def slow_generate(key: str, day: str, *, source: str) -> dict[str, Any]:
        started.append((key, day))
        while not release.is_set():
            await asyncio.sleep(0.01)
        return {}

    svc.generate_for = slow_generate  # type: ignore[method-assign]
    app = FastAPI()
    app.include_router(
        build_research_router(svc, account_key_fn=lambda req: (req or "acc-a").strip())
    )

    def gen(account: str, day: str) -> Any:
        return c.post(
            "/v1/trading/journal/generate",
            params={"wait": "false", "accountKey": account},
            json={"wibDate": day},
        )

    with TestClient(app) as c:
        assert gen("acc-a", "2026-12-01").status_code == 202
        # Same slot again: still the one running task, no second run.
        again = gen("acc-a", "2026-12-01")
        assert again.status_code == 202 and again.json()["running"] is True
        # Second day for the same account: refused.
        busy = gen("acc-a", "2026-12-02")
        assert busy.status_code == 429 and "akun ini" in busy.json()["detail"]
        assert gen("acc-b", "2026-12-01").status_code == 202
        assert gen("acc-c", "2026-12-01").status_code == 202
        full = gen("acc-d", "2026-12-01")
        assert full.status_code == 429 and "Terlalu banyak" in full.json()["detail"]
        for resp in (busy, full):
            assert "\u2014" not in resp.json()["detail"] and "\u2013" not in resp.json()["detail"]
        release.set()
        for _ in range(100):
            if gen("acc-d", "2026-12-01").status_code == 202:
                break
            time.sleep(0.02)
        else:
            raise AssertionError("slot tidak pernah dibebaskan")
        time.sleep(0.05)
    assert ("acc-a", "2026-12-02") not in started


@pytest.mark.asyncio
async def test_default_journal_context_skips_real_account_desk_events(monkeypatch) -> None:
    from app.mcp import provider as mcp_provider
    from app.research.wiring import ResearchWiring
    from tests.test_research_wiring import _fake_rt

    events = [
        {"id": "e1", "event": "ratchet", "message": "tanpa akun"},
        {"id": "e2", "event": "ratchet", "accountId": "acc-real", "accountType": "real",
         "message": "akun real"},
        {"id": "e3", "event": "ratchet", "accountId": "acc-real",
         "structuredPayload": {"mode": "real"}, "message": "akun real 2"},
        {"id": "e4", "event": "ratchet", "accountId": "acc-real",
         "structuredPayload": json.dumps({"mode": "demo_sim"}), "message": "demo"},
        {"id": "e5", "event": "ratchet", "accountId": "acc-x", "mode": "demo_sim",
         "message": "demo 2"},
    ]

    class FakeBridge:
        def __init__(self, url: str) -> None:
            self.url = url

        async def desk_events(self, params: dict[str, Any]) -> dict[str, Any]:
            return {"items": events}

    monkeypatch.setattr(mcp_provider, "GatewayBridge", FakeBridge)
    rt = _fake_rt()
    rt.settings.gateway_ai_bridge_url = "http://gateway.test/bridge"
    wiring = ResearchWiring(rt, db_path=":memory:")
    notes: list[str] = []
    got = await wiring._desk_events("2026-12-01", "default", notes)
    assert [e["id"] for e in got] == ["e1", "e4", "e5"]
    real = await wiring._desk_events("2026-12-01", "acc-real", notes)
    assert [e["id"] for e in real] == ["e1", "e2", "e3", "e4"]
    await wiring.stop()
