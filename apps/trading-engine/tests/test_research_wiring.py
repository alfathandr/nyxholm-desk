"""Research journal wiring: lifespan router, daily run, LLM failure, desk sink, account scope."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.ai.client import AIInvokeError
from app.backtest.bars import Bar
from app.backtest.storage import MarketStore
from app.config import Settings
from app.main import create_app
from app.research import wiring as research_wiring
from app.research.api import build_research_router
from app.research.journal import DETERMINISTIC_MODEL, ResearchJournalService, run_daily
from app.research.wiring import (
    ResearchWiring,
    parse_journal_json,
    research_account_key,
    resolve_account_key,
    summarize_candles_by_session,
)
from app.strategies.assembly import session_playbook_from_runtime

DAY = "2026-03-10"
CLOSE_UTC = datetime(2026, 3, 10, 16, 55, tzinfo=UTC)  # 23:55 WIB


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        env="test",
        log_level="warning",
        http_host="127.0.0.1",
        http_port=8090,
        data_dir=tmp_path,
        instrument="XAUUSD",
        exness_discovery_base_url="",
        exness_api_key="",
        exness_api_secret="",
        exness_account_id="",
        egress_proxy_url="",
        hermes_base_url="http://mock-hermes.local/v1",
        hermes_api_key="test-key",
        hermes_model="hermes-agent",
    )


def _fake_rt(*, mode: str = "demo_sim", gateway_id: str = "") -> Any:
    creds = SimpleNamespace(account_key=gateway_id) if gateway_id else None

    def no_adapter() -> Any:
        raise RuntimeError("adapter tidak tersedia di tes")

    return SimpleNamespace(
        settings=SimpleNamespace(db_path=":memory:", gateway_ai_bridge_url=""),
        active_credentials=creds,
        active_mode=mode,
        market_data=SimpleNamespace(instrument="XAUUSD"),
        backtest=SimpleNamespace(store=MarketStore(":memory:")),
        autopilot=SimpleNamespace(desk=SimpleNamespace(playbook_rule_sink=None)),
        active_adapter=no_adapter,
    )


def _journal_json() -> str:
    return json.dumps(
        {
            "sessionMap": {"london": {"wibHours": "14:00-19:00 WIB"}},
            "summary": "London menyapu low Asia 3300.5 lalu naik 12 poin.",
            "hypotheses": [
                {
                    "title": "Sweep low Asia lalu reversal London",
                    "conditions": ["Sweep low Asia 3300.50 antara 14:00-15:00 WIB"],
                    "trigger": "Close M5 di atas low yang disapu",
                    "invalidation": "Close M5 di bawah 3299.00",
                    "expectedTarget": "3312.00",
                    "outcome": "valid",
                }
            ],
        }
    )


# -- lifespan ---------------------------------------------------------------------------------


def test_lifespan_mounts_router_and_installs_research(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path), auto_connect_exness=False)
    paths = {getattr(r, "path", "") for r in app.routes}
    assert {"/v1/trading/journal", "/v1/trading/hypotheses", "/v1/trading/playbook"} <= paths

    outside = TestClient(app)  # no lifespan: research not ready yet
    assert outside.get("/v1/trading/journal").status_code == 503

    with TestClient(app) as client:
        research = app.state.research
        rt = app.state.runtime
        assert isinstance(research, ResearchWiring)
        assert rt.research is research
        assert rt.autopilot.desk.playbook_rule_sink == research.playbook_sink
        assert research._task is not None and not research._task.done()

        body = client.get("/v1/trading/journal").json()
        assert body["accountKey"] == "default"
        rule = client.post("/v1/trading/playbook", json={"ruleMd": "Tidak entry 19:25-19:35 WIB"})
        assert rule.status_code == 200, rule.text
        assert client.get("/v1/trading/playbook").json()["rules"][0]["ruleMd"].startswith("Tidak")

        preview = client.get("/v1/trading/strategies/preview").json()
        assert "Tidak entry 19:25-19:35 WIB" in preview["compiledPrompt"]

        task = research._task
    assert task is not None and task.done()
    assert app.state.research is None
    # the playbook row lives in trading.db next to the ledger (Reset Season can archive it)
    conn = sqlite3.connect(tmp_path / "trading.db")
    try:
        assert conn.execute("SELECT COUNT(*) FROM session_playbook").fetchone()[0] == 1
    finally:
        conn.close()


# -- run_daily ----------------------------------------------------------------------------------


class _Clock:
    def __init__(self, start: datetime) -> None:
        self.values = [start, CLOSE_UTC]

    def __call__(self) -> datetime:
        return self.values.pop(0) if len(self.values) > 1 else self.values[0]


@pytest.mark.asyncio
async def test_run_daily_with_fake_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    stop = asyncio.Event()

    async def fake_invoke(settings: Any, system_prompt: str, user_payload: str, **kw: Any) -> Any:
        calls.append({"role": kw.get("task_role"), "payload": json.loads(user_payload)})
        stop.set()
        return {
            "content": f"Berikut jurnalnya:\n```json\n{_journal_json()}\n```",
            "modelName": "gemini-4-neon",
            "routerModel": "gemini-4-neon",
            "effort": "xhigh",
            "fallbackUsed": False,
        }

    monkeypatch.setattr(research_wiring, "invoke_ai_detailed", fake_invoke)
    wiring = ResearchWiring(_fake_rt(), db_path=":memory:")

    async def no_trades(day: str) -> list[dict[str, Any]]:
        return [{"positionId": "p1", "netPnl": "12.5", "closedAt": "2026-03-10T08:10:00+00:00"}]

    monkeypatch.setattr(wiring, "_paired_trades", no_trades)
    await asyncio.wait_for(
        run_daily(
            wiring.service,
            wiring.account_keys,
            stop=stop,
            now_fn=_Clock(CLOSE_UTC - timedelta(milliseconds=20)),
        ),
        timeout=5,
    )
    assert calls and calls[0]["role"] == "daily_research_journal"
    assert calls[0]["payload"]["totals"]["trades"] == 1
    journal = wiring.get_journal("default", DAY)
    assert journal is not None
    assert journal["model"] == "gemini-4-neon" and journal["effort"] == "xhigh"
    assert journal["source"] == "auto"
    hyps = wiring.list_hypotheses("default")
    assert len(hyps) == 1 and hyps[0]["status"] == "OBSERVATION"
    await wiring.stop()


@pytest.mark.asyncio
async def test_all_models_failed_falls_back_without_breaking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = 0

    async def failing(*_a: Any, **_kw: Any) -> Any:
        nonlocal attempts
        attempts += 1
        raise AIInvokeError("semua model AI gagal", category="all_models_failed")

    monkeypatch.setattr(research_wiring, "invoke_ai_detailed", failing)
    wiring = ResearchWiring(_fake_rt(), db_path=":memory:")
    journal = await wiring.service.generate_for("default", DAY)
    assert attempts == 1
    assert journal["model"] == DETERMINISTIC_MODEL
    assert "tanpa AI" in journal["summaryMd"]
    assert wiring.list_hypotheses("default") == []

    async def garbage(*_a: Any, **_kw: Any) -> Any:
        return {"content": "maaf, tidak bisa", "modelName": "x"}

    monkeypatch.setattr(research_wiring, "invoke_ai_detailed", garbage)
    again = await wiring.service.generate_for("default", DAY)
    assert again["model"] == DETERMINISTIC_MODEL
    assert len(wiring.list_journals("default")) == 1  # one journal per account and WIB day

    # the loop keeps going after a failing account
    stop = asyncio.Event()
    errors: list[str] = []

    async def boom(key: str, day: str, *, source: str = "auto") -> Any:
        errors.append(key)
        stop.set()
        raise RuntimeError("db terkunci")

    svc = SimpleNamespace(generate_for=boom)
    await asyncio.wait_for(
        run_daily(
            svc,  # type: ignore[arg-type]
            lambda: ["default"],
            stop=stop,
            now_fn=_Clock(CLOSE_UTC - timedelta(milliseconds=20)),
            on_error=lambda key, exc: errors.append(f"err:{key}"),
        ),
        timeout=5,
    )
    assert errors == ["default", "err:default"]
    await wiring.stop()


@pytest.mark.asyncio
async def test_start_stop_is_clean() -> None:
    wiring = ResearchWiring(_fake_rt(), db_path=":memory:")
    wiring.start()
    await asyncio.sleep(0)
    await asyncio.wait_for(wiring.stop(), timeout=2)
    assert wiring._task is None


# -- desk sink and Layer 4 ----------------------------------------------------------------------


def test_desk_sink_records_audit_and_feeds_assembly() -> None:
    rt = _fake_rt(mode="real", gateway_id="acc-gw-1")
    wiring = ResearchWiring(rt, db_path=":memory:")
    wiring.install()
    assert rt.research is wiring
    sink = rt.autopilot.desk.playbook_rule_sink
    audit = sink(
        "Jangan entry ulang dalam 15 menit setelah SL",
        {"accountId": "demo_sim", "source": "self_audit", "failedTradeIds": ["p1", "p2"]},
    )
    assert audit["accountKey"] == "acc-gw-1"
    assert audit["classification"] == "EXECUTION_ERROR"
    rules = wiring.service.active_playbook("acc-gw-1")
    assert len(rules) == 1 and rules[0]["source"] == "audit"
    text = session_playbook_from_runtime(rt)
    assert text is not None and "Jangan entry ulang" in text
    assert session_playbook_from_runtime(SimpleNamespace()) is None


# -- account scope ------------------------------------------------------------------------------


def test_account_key_follows_active_gateway_account() -> None:
    assert research_account_key(_fake_rt()) == "default"
    assert research_account_key(_fake_rt(mode="real", gateway_id="acc-gw-1")) == "acc-gw-1"
    assert research_account_key(_fake_rt(mode="demo_sim", gateway_id="acc-gw-1")) == "default"
    rt = _fake_rt(mode="real", gateway_id="acc-gw-1")
    assert resolve_account_key(rt, None) == "acc-gw-1"
    assert resolve_account_key(rt, "active") == "acc-gw-1"
    assert resolve_account_key(rt, "acc-gw-1") == "acc-gw-1"
    for foreign in ("acc-lain", "default"):
        with pytest.raises(HTTPException) as err:
            resolve_account_key(rt, foreign)
        assert err.value.status_code == 403 and "akun aktif" in str(err.value.detail)
    with pytest.raises(HTTPException):
        resolve_account_key(_fake_rt(), "acc-gw-1")


def test_api_scopes_hypotheses_and_rules_per_account() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    svc = ResearchJournalService(conn, now_fn=lambda: CLOSE_UTC - timedelta(hours=6))
    active = {"key": "acc-a"}
    app = FastAPI()
    app.include_router(
        build_research_router(
            svc, account_key_fn=lambda req: req if req and req != "active" else active["key"]
        )
    )
    c = TestClient(app)
    rule_a = c.post("/v1/trading/playbook", json={"ruleMd": "Aturan akun A"}).json()["rule"]
    assert rule_a["accountKey"] == "acc-a"
    active["key"] = "acc-b"
    assert c.get("/v1/trading/playbook").json() == {"accountKey": "acc-b", "rules": []}
    assert c.delete(f"/v1/trading/playbook/{rule_a['id']}").status_code == 404
    assert c.get("/v1/trading/playbook", params={"accountKey": "acc-a"}).json()["rules"]
    svc.store.insert_hypothesis(
        {
            "id": "h-a",
            "accountKey": "acc-a",
            "title": "Uji",
            "conditions": ["RSI < 30"],
            "trigger": "t",
            "invalidation": "i",
            "expectedTarget": "x",
            "status": "OBSERVATION",
            "firstSeenWib": DAY,
            "lastSeenWib": DAY,
            "stats": {},
            "history": [],
        }
    )
    assert c.post("/v1/trading/hypotheses/h-a/retire").status_code == 404
    ok = c.post("/v1/trading/hypotheses/h-a/retire", params={"accountKey": "acc-a"})
    assert ok.status_code == 200 and ok.json()["hypothesis"]["status"] == "RETIRED"
    assert c.get("/v1/trading/hypotheses", params={"status": "SALAH"}).status_code == 422
    assert c.delete(
        f"/v1/trading/playbook/{rule_a['id']}", params={"accountKey": "acc-a"}
    ).status_code == 200


# -- context ------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_context_provider_summarizes_candles_per_session() -> None:
    rt = _fake_rt()
    base = int(datetime(2026, 3, 10, 0, 0, tzinfo=UTC).timestamp())  # 07:00 WIB (asia)
    london = int(datetime(2026, 3, 10, 8, 0, tzinfo=UTC).timestamp())  # 15:00 WIB
    rt.backtest.store.upsert_candles(
        "default",
        "XAUUSD",
        "M15",
        [
            Bar(base, 3300.0, 3305.0, 3298.0, 3302.0),
            Bar(base + 900, 3302.0, 3310.0, 3301.0, 3309.0),
            Bar(london, 3309.0, 3315.0, 3290.0, 3292.0),
        ],
    )
    wiring = ResearchWiring(rt, db_path=":memory:")
    ctx = await wiring.context_provider("acc-tidak-aktif", DAY)
    candles = ctx["candlesBySession"]
    assert candles["asia"]["bars"] == 2 and candles["asia"]["high"] == 3310.0
    assert candles["asia"]["open"] == 3300.0 and candles["asia"]["close"] == 3309.0
    assert candles["london"]["range"] == 25.0
    assert ctx["trades"] == []
    assert any("tidak aktif" in n for n in candles["_notes"])
    await wiring.stop()


def test_helpers() -> None:
    assert parse_journal_json('teks {"summary": "a"} akhir') == {"summary": "a"}
    assert parse_journal_json("bukan json") is None
    assert summarize_candles_by_session([]) == {}


def test_generate_in_background_answers_202() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    svc = ResearchJournalService(conn, now_fn=lambda: CLOSE_UTC)
    app = FastAPI()
    app.include_router(build_research_router(svc))
    with TestClient(app) as c:
        r = c.post("/v1/trading/journal/generate", params={"wait": "false"}, json={"wibDate": DAY})
        assert r.status_code == 202
        assert r.json() == {
            "accepted": True,
            "running": False,
            "accountKey": "default",
            "wibDate": DAY,
        }
        for _ in range(50):
            if c.get(f"/v1/trading/journal/{DAY}").status_code == 200:
                break
            time.sleep(0.02)
        day = c.get(f"/v1/trading/journal/{DAY}").json()
        assert day["source"] == "manual" and day["model"] == DETERMINISTIC_MODEL
