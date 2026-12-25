"""Position origins, Reset Season and Backtrade Lab runtime wiring."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.domain import TickSnapshot
from app.ledger.origins import (
    ORIGIN_AI,
    ORIGIN_EXTERNAL,
    ORIGIN_MANUAL,
    ai_autopilot_only,
    consecutive_ai_losses,
    parse_comment_tag,
    tag_comment,
)
from app.main import create_app
from app.schemas.trading import (
    TradingModifyOrderRequest,
    TradingOpenPositionRequest,
    TradingPlaceOrderRequest,
)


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
        hermes_base_url="",
        hermes_api_key="",
        hermes_model="hermes-agent",
    )


def _tick(bid: str, spread: str = "0.20") -> TickSnapshot:
    now = datetime.now(UTC)
    b = Decimal(bid)
    return TickSnapshot(
        instrument="XAUUSD",
        bid=b,
        ask=b + Decimal(spread),
        point_digits=2,
        source_timestamp=now,
        observed_at=now,
        source="exness_ws",
    )


def _loosen(rt: Any) -> None:
    limits = rt.store.get_risk_limits().model_copy(
        update={
            "max_open_positions": 10,
            "max_total_lots": "1.00",
            "max_lot_per_trade": "0.10",
            "max_daily_loss_usd": "1000.00",
            "max_risk_per_trade_usd": "100.00",
            "max_total_positions": 20,
            "max_risk_positions": 10,
        }
    )
    rt.store.update_risk_limits(limits)


async def _open(rt: Any, source: str, comment: str | None = None) -> str:
    decision, ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            side="buy", volume="0.01", stopLoss="3490.00", comment=comment
        ),
        source=source,
    )
    assert decision.allowed and ack is not None and ack.position_id
    return str(ack.position_id)


async def _positions(rt: Any) -> dict[str, Any]:
    items = await rt.active_adapter().list_positions(rt.market_data.latest_tick)
    return {p.id: p for p in items}


def _client(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


def test_comment_tag_roundtrip_and_limit() -> None:
    tag = tag_comment(ORIGIN_AI, "1a2b3c4d-0000", None)
    assert tag == "nyx:ai:1a2b3c4d"
    assert parse_comment_tag(tag) == (ORIGIN_AI, "1a2b3c4d")
    long_text = tag_comment(ORIGIN_MANUAL, "feedbeef", "x" * 80)
    assert len(long_text) <= 64
    assert parse_comment_tag(long_text) == (ORIGIN_MANUAL, "feedbeef")
    assert parse_comment_tag("plain broker comment") is None


@pytest.mark.asyncio
async def test_origin_tagging_manual_vs_ai(tmp_path: Path) -> None:
    rt = create_app(_settings(tmp_path), auto_connect_exness=False).state.runtime
    _loosen(rt)
    await rt.market_data.publish_tick(_tick("3500.00"))
    manual_id = await _open(rt, "manual")
    ai_id = await _open(rt, "autopilot")
    hermes_id = await _open(rt, "ai_agent")
    mcp_id = await _open(rt, "mcp")
    pos = await _positions(rt)

    assert rt.origins.get_origin(manual_id) == ORIGIN_MANUAL
    assert rt.origins.get_origin(ai_id) == ORIGIN_AI
    assert rt.origins.get_origin(hermes_id) == ORIGIN_AI
    assert rt.origins.get_origin(mcp_id) == "EXTERNAL_MCP"
    assert pos[manual_id].comment.startswith("nyx:man:")
    assert pos[ai_id].comment.startswith("nyx:ai:")
    assert pos[mcp_id].comment.startswith("nyx:mcp:")
    assert not rt.origins.is_manual_ratchet_allowed(manual_id)


@pytest.mark.asyncio
async def test_untracked_position_is_external_and_comment_tag_is_inferred(tmp_path: Path) -> None:
    rt = create_app(_settings(tmp_path), auto_connect_exness=False).state.runtime
    plain = SimpleNamespace(id="p-plain", comment="from phone")
    tagged = SimpleNamespace(id="p-tagged", comment="nyx:ai:0badc0de")
    created = rt.origins.reconcile([plain, tagged])
    assert created == 2
    assert rt.origins.get_origin("p-plain") == ORIGIN_EXTERNAL
    assert rt.origins.get_origin("p-tagged") == ORIGIN_AI
    assert rt.origins.get_origin("never-seen") == ORIGIN_EXTERNAL
    assert rt.origins.reconcile([plain]) == 0


@pytest.mark.asyncio
@pytest.mark.usefixtures("generic_pending_rules")
async def test_pending_order_origin_binds_when_demo_fill_happens(tmp_path: Path) -> None:
    rt = create_app(_settings(tmp_path), auto_connect_exness=False).state.runtime
    await rt.market_data.publish_tick(_tick("3500.00"))
    _loosen(rt)
    limits = rt.store.get_risk_limits().model_copy(update={"allow_pending_orders": True})
    rt.store.update_risk_limits(limits)
    decision, ack = await rt.place_order_guarded(
        TradingPlaceOrderRequest(
            orderType="limit",
            side="buy",
            volume="0.01",
            price="3499.00",
            stopLoss="3490.00",
            comment="nyx test",
        ),
        source="autopilot",
    )
    assert decision.allowed, decision.reasons
    assert ack is not None and ack.order_id
    assert rt.origins.origin_map().get(f"order:{ack.order_id}") == ORIGIN_AI
    assert rt.origins.bind_order(ack.order_id, "pos-filled")
    assert rt.origins.get_origin("pos-filled") == ORIGIN_AI


@pytest.mark.asyncio
async def test_guard_blocks_ai_close_and_sltp_on_manual_until_permitted(tmp_path: Path) -> None:
    rt = create_app(_settings(tmp_path), auto_connect_exness=False).state.runtime
    _loosen(rt)
    await rt.market_data.publish_tick(_tick("3500.00"))
    manual_id = await _open(rt, "manual")
    ai_id = await _open(rt, "autopilot")
    quote = rt.market_data.latest_tick
    assert quote is not None

    # AI may not move the SL of a manual position.
    decision, ack = await rt.place_order_guarded(
        TradingPlaceOrderRequest(
            orderType="sltp", positionId=manual_id, stopLoss="3495.00", takeProfit="3510.00"
        ),
        source="autopilot",
    )
    assert not decision.allowed and ack is None
    assert decision.reasons[0].startswith("MANUAL_POSITION_PROTECTED")

    # Modify through the protective order id is blocked as well.
    orders = await rt.active_adapter().list_orders()
    sltp = next(o for o in orders if o.position_id == manual_id and o.order_type == "sltp")
    mod_decision, mod_ack = await rt.modify_order_guarded(
        sltp.id, TradingModifyOrderRequest(stopLoss="3495.00"), source="ai_agent"
    )
    assert not mod_decision.allowed and mod_ack is None
    assert mod_decision.reasons[0].startswith("MANUAL_POSITION_PROTECTED")

    # AI close is rejected, the position stays open.
    close_ack = await rt.close_position_guarded(manual_id, quote=quote, source="autopilot")
    assert close_ack.status == "rejected"
    assert close_ack.reason_code == "MANUAL_POSITION_PROTECTED"
    assert manual_id in await _positions(rt)

    # AI-owned positions and manual actions on the manual position keep working.
    ok, ok_ack = await rt.place_order_guarded(
        TradingPlaceOrderRequest(
            orderType="sltp", positionId=ai_id, stopLoss="3495.00", takeProfit="3510.00"
        ),
        source="autopilot",
    )
    assert ok.allowed and ok_ack is not None
    man, man_ack = await rt.place_order_guarded(
        TradingPlaceOrderRequest(
            orderType="sltp", positionId=manual_id, stopLoss="3494.00", takeProfit="3510.00"
        ),
        source="manual",
    )
    assert man.allowed and man_ack is not None

    # Owner permission lifts the protection for that one position.
    assert rt.origins.set_manual_ratchet_allowed(manual_id, True)
    allowed, allowed_ack = await rt.place_order_guarded(
        TradingPlaceOrderRequest(
            orderType="sltp", positionId=manual_id, stopLoss="3496.00", takeProfit="3510.00"
        ),
        source="autopilot",
    )
    assert allowed.allowed and allowed_ack is not None


@pytest.mark.asyncio
async def test_ratchet_permission_endpoint_and_origin_filters(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path), auto_connect_exness=False)
    rt = app.state.runtime
    _loosen(rt)
    await rt.market_data.publish_tick(_tick("3500.00"))
    manual_id = await _open(rt, "manual")
    ai_id = await _open(rt, "autopilot")
    await rt.market_data.publish_tick(_tick("3501.00"))
    quote = rt.market_data.latest_tick
    assert quote is not None
    await rt.close_position_guarded(manual_id, quote=quote, source="manual")
    await rt.close_position_guarded(ai_id, quote=quote, source="autopilot")
    manual_open = await _open(rt, "manual")

    async with _client(app) as client:
        res = await client.post(
            f"/v1/trading/positions/{manual_open}/ratchet-permission", json={"allowed": True}
        )
        assert res.status_code == 200
        assert res.json()["manualRatchetAllowed"] is True
        listed = (await client.get("/v1/trading/positions")).json()["items"]
        row = next(p for p in listed if p["id"] == manual_open)
        assert row["origin"] == ORIGIN_MANUAL and row["manualRatchetAllowed"] is True
        missing = await client.post(
            "/v1/trading/positions/nope/ratchet-permission", json={"allowed": True}
        )
        assert missing.status_code == 404

        everything = (await client.get("/v1/trading/history?limit=50")).json()["items"]
        ai_only = (await client.get("/v1/trading/history?limit=50&origin=ai")).json()["items"]
        manual_only = (await client.get("/v1/trading/history?limit=50&origin=manual")).json()[
            "items"
        ]
        assert {i["positionOrigin"] for i in ai_only} == {ORIGIN_AI}
        assert ORIGIN_AI not in {i["positionOrigin"] for i in manual_only}
        assert len(ai_only) + len(manual_only) == len(everything)
        assert (await client.get("/v1/trading/history?origin=bogus")).status_code == 422

        perf = (await client.get("/v1/trading/performance/summary?origin=ai")).json()
        assert perf["origin"] == "ai"
        assert perf["byOrigin"]["ai"]["trades"] == 1
        assert perf["byOrigin"]["manual"]["trades"] == 1


def test_loss_streak_counts_ai_trades_only() -> None:
    entries = [
        {"id": "1", "positionId": "m1", "outcome": "loss", "pnlUsd": -3.0},
        {"id": "2", "positionId": "a1", "outcome": "loss", "pnlUsd": -1.0},
        {"id": "3", "positionId": "a2", "outcome": "loss", "pnlUsd": -1.0},
        {"id": "4", "positionId": "a3", "outcome": "win", "pnlUsd": 2.0},
        {"id": "5", "positionId": "a4", "outcome": "loss", "pnlUsd": -1.0},
    ]
    origins = {"m1": ORIGIN_MANUAL, **dict.fromkeys(("a1", "a2", "a3", "a4"), ORIGIN_AI)}
    ai = ai_autopilot_only(entries, origins)
    assert [e["id"] for e in ai] == ["2", "3", "4", "5"]
    assert consecutive_ai_losses(ai) == 2


@pytest.mark.asyncio
async def test_reset_season_archives_clears_and_locks_new_baseline(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path), auto_connect_exness=False)
    rt = app.state.runtime
    _loosen(rt)
    await rt.market_data.publish_tick(_tick("3500.00"))

    # Trading history of season 1: one manual win, one AI loss.
    manual_id = await _open(rt, "manual")
    ai_id = await _open(rt, "autopilot")
    await rt.market_data.publish_tick(_tick("3503.00"))
    quote = rt.market_data.latest_tick
    assert quote is not None
    await rt.close_position_guarded(manual_id, quote=quote, source="manual")
    await rt.close_position_guarded(ai_id, quote=quote, source="autopilot")

    now = datetime.now(UTC).isoformat()
    with rt.store.transaction() as conn:
        conn.execute(
            "INSERT INTO trade_journal (id, mode, instrument, side, volume, pnl_usd, outcome, "
            "position_id, lesson, closed_at, created_at) VALUES "
            "('j1', 'demo_sim', 'XAUUSD', 'buy', '0.01', -1.5, 'loss', ?, 'terlalu cepat', ?, ?)",
            (ai_id, now, now),
        )
        conn.execute(
            "INSERT INTO autopilot_logs (id, cycle_number, mode, provider_label, status, "
            "analysis, created_at) VALUES ('l1', 1, 'demo_sim', 'x', 'ok', 'analisa', ?)",
            (now,),
        )

    # market.db content that a reset must never touch.
    rt.backtest.store.insert_snapshot(
        "default", "XAUUSD", {"ts": 1_700_000_000, "bid": 1.0, "ask": 1.1, "spread": 0.1}
    )
    market_db = tmp_path / "market.db"

    def market_counts() -> tuple[int, int]:
        with sqlite3.connect(market_db) as c:
            return (
                c.execute("SELECT COUNT(*) FROM market_candles").fetchone()[0],
                c.execute("SELECT COUNT(*) FROM market_snapshots").fetchone()[0],
            )

    before_market = market_counts()
    assert before_market[1] == 1

    async with _client(app) as client:
        before_hist = (await client.get("/v1/trading/history?limit=50")).json()["items"]
        assert before_hist
        res = await client.post(
            "/v1/trading/season/reset", json={"clearLocalTxCache": True, "note": "uji"}
        )
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["seasonId"] == 2 and body["previousSeasonId"] == 1
        assert body["marketDataTouched"] is False
        assert body["archived"]["tradeJournal"] >= 1
        assert body["archived"]["autopilotLogs"] >= 1
        archive_id = body["archiveId"]

        listing = (await client.get("/v1/trading/season/archives")).json()
        assert listing["currentSeasonId"] == 2
        assert [a["id"] for a in listing["items"]] == [archive_id]
        assert listing["items"][0]["note"] == "uji"

        dl = await client.get(f"/v1/trading/season/archives/{archive_id}/download?format=json")
        payload = json.loads(dl.text)
        assert "terlalu cepat" in {r["lesson"] for r in payload["tradeJournal"]}
        assert "analisa" in {r["analysis"] for r in payload["autopilotLogs"]}
        assert payload["performanceSummary"]["seasonId"] == 1
        csv_dl = await client.get(f"/v1/trading/season/archives/{archive_id}/download?format=csv")
        assert "terlalu cepat" in csv_dl.text
        assert (await client.get("/v1/trading/season/archives/zzz/download")).status_code == 404

        # Working memory cleared, new baseline locked, KPIs and history start from zero.
        assert rt.store.list_trade_journal(mode="demo_sim") == []
        with rt.store.connect() as conn:
            assert conn.execute("SELECT COUNT(*) FROM autopilot_logs").fetchone()[0] == 0
        perf = (await client.get("/v1/trading/performance/summary")).json()
        assert perf["seasonId"] == 2
        assert perf["baselineSource"] == "season_reset"
        assert Decimal(perf["realizedPnl"]) == 0
        assert perf["kpis"]["trades"] == 0
        assert perf["periodStartAt"] >= now
        after_hist = (await client.get("/v1/trading/history?limit=50")).json()["items"]
        assert after_hist == []

        # The previous season is still reachable explicitly.
        old = (await client.get("/v1/trading/performance/summary?seasonId=1")).json()
        assert old["seasonId"] == 1 and old["kpis"]["trades"] == 2

    assert market_counts() == before_market


def test_backtest_router_mounted_and_runtime_lifecycle(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path))
    rt = app.state.runtime
    assert not rt.backtest.running
    with TestClient(app) as client:
        assert rt.backtest.recorder.running
        assert rt.llm_priority_gate is rt.backtest.gate
        assert rt.backtest.service.priority is rt.backtest.gate
        assert rt.backtest.service.llm_invoke is not None
        assert client.get("/v1/trading/backtest/reports").json() == {"items": []}
        cov = client.get("/v1/trading/backtest/data-coverage?symbol=XAUUSD")
        assert cov.status_code == 200
        synced = client.post("/v1/trading/backtest/sync")
        assert synced.status_code == 200
        assert synced.json()["status"] == "skipped"
        assert synced.json()["reason"] == "no_exness_credentials"
    assert not rt.backtest.running
    assert (tmp_path / "market.db").exists()


@pytest.mark.asyncio
async def test_candle_sync_now_stores_bars_with_active_rest_client(tmp_path: Path) -> None:
    rt = create_app(_settings(tmp_path), auto_connect_exness=False).state.runtime
    calls: list[tuple[str, str]] = []

    class FakeRest:
        instrument_spec = SimpleNamespace(instrument="XAUUSDm")

        async def get_candles(self, instrument: str, timeframe: str, *, from_ts: Any, to_ts: Any):
            calls.append((instrument, timeframe))
            start = int(from_ts.timestamp()) // 3600 * 3600
            return [
                {"time": start + i * 3600, "open": 1, "high": 2, "low": 0.5, "close": 1.5,
                 "volume": 3}
                for i in range(2)
            ]

    rt.real = SimpleNamespace(rest=FakeRest())  # type: ignore[assignment]
    rt._symbol_map = {}
    out = await rt.backtest.sync_now(days=1)
    assert out["status"] == "ok" and {r["timeframe"] for r in out["reports"]} == {
        "M1", "M5", "M15", "H1", "H4"
    }
    assert {c[0] for c in calls} == {"XAUUSDm"}
    cov = rt.backtest.service.data_coverage("XAUUSD", "default")
    assert cov is not None
    rt.real = None


@pytest.mark.asyncio
async def test_backtest_llm_bridge_uses_replay_task_role(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = create_app(_settings(tmp_path), auto_connect_exness=False).state.runtime
    seen: dict[str, Any] = {}

    async def fake_invoke(settings: Any, system_prompt: str, user_payload: str, **kw: Any) -> Any:
        seen.update(kw, system=system_prompt, payload=user_payload)
        return {
            "content": '{"action":"hold"}',
            "providerLabel": "x",
            "engineType": "bridge",
            "modelName": "m1",
            "latencyMs": 1,
            "usage": {"input": 5, "output": 2, "total": 7},
        }

    monkeypatch.setattr("app.backtest.wiring.invoke_ai_detailed", fake_invoke)
    result = await rt.backtest._llm_invoke(
        role="backtrade_replay_agent", system_prompt="sys", payload={"bar": 1}
    )
    assert seen["task_role"] == "backtrade_replay_agent"
    assert json.loads(seen["payload"]) == {"bar": 1}
    assert result["usage"] == {"inputTokens": 5, "outputTokens": 2}
