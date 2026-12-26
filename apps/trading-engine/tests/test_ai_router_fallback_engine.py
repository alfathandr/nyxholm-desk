"""Engine side of the AI router: fallback models, Argon -> Neon, hold state, timeouts.

The gateway router itself is covered in apps/gateway/internal/tradingx (router tests). Here the
gateway is a mock transport; every order goes to the demo simulator.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.ai.client import (
    ROLE_FAST_SCANNER,
    ROLE_SESSION_GAMEPLAN,
    AIInvokeError,
    invoke_ai_detailed,
    role_client_timeout,
)
from app.config import Settings
from app.domain import TickSnapshot
from app.runtime import TradingRuntime
from app.schemas.trading import TradingOpenPositionRequest
from tests.pg import db_url
from tests.sim_broker import SimRuntime, TradingDemoProfileUpdate


def _settings(tmp_path: Path, *, bridge: str = "", hermes: str = "") -> Settings:
    return Settings(
        env="test",
        log_level="warning",
        http_host="127.0.0.1",
        http_port=8090,
        data_dir=tmp_path,
        database_url=db_url(tmp_path),
        instrument="XAUUSD",
        exness_discovery_base_url="",
        exness_api_key="",
        exness_api_secret="",
        exness_account_id="",
        egress_proxy_url="",
        hermes_base_url=hermes,
        hermes_api_key="",
        hermes_model="hermes-trading" if hermes else "",
        gateway_ai_bridge_url=bridge,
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


def _runtime(tmp_path: Path, **kw: str) -> TradingRuntime:
    rt = SimRuntime(_settings(tmp_path, **kw))
    rt.demo.update_profile(
        TradingDemoProfileUpdate(
            initialBalance="100.00", accountType="standard", leverage=2000, swapFree=True
        )
    )
    rt.store.update_risk_limits(
        rt.store.get_risk_limits().model_copy(
            update={
                "max_open_positions": 3,
                "max_total_lots": "0.03",
                "max_daily_loss_usd": "20",
                "ratchet_profile": "USD",  # money curve under test
            }
        )
    )
    return rt


def _capture_events(rt: TradingRuntime) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []

    def emit(payload: dict[str, Any], *args: Any, **kwargs: Any) -> None:
        events.append(dict(payload))

    rt.notifier.emit = emit  # type: ignore[method-assign]
    return events


def _route_engine_through(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    transport = httpx.MockTransport(handler)

    async def via_mock(settings, system_prompt, user_payload, **kwargs):  # type: ignore[no-untyped-def]
        return await invoke_ai_detailed(
            settings, system_prompt, user_payload, transport=transport, **kwargs
        )

    monkeypatch.setattr("app.bot.autopilot.invoke_ai_detailed", via_mock)


@pytest.mark.asyncio
async def test_quota_exhausted_primary_falls_back_to_reserve_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The gateway answered from fallback1 after the primary hit its quota: the cycle runs."""
    seen: list[dict[str, Any]] = []

    async def gateway(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "content": json.dumps({"analysis": "WAIT", "actions": []}),
                "mode": "cli",
                "modelName": "gemini-4-neon",
                "role": ROLE_FAST_SCANNER,
                "routerModel": "gemini-4-neon",
                "effort": "low",
                "fallbackUsed": True,
            },
        )

    _route_engine_through(monkeypatch, gateway)
    rt = _runtime(tmp_path, bridge="http://gateway.local")
    await rt.market_data.publish_tick(_tick("3500.00"))
    await rt.autopilot.start()

    log = await rt.autopilot.run_cycle_once()
    assert log is not None and log.status != "error"
    assert seen and seen[0]["taskRole"] == ROLE_FAST_SCANNER
    desk = rt.autopilot.desk
    assert not desk.snapshot().models_failed
    assert desk.entry_block_reason() is None
    decisions = [d.reason for d in desk.telemetry().recent_decisions]
    assert any("model cadangan gemini-4-neon" in r for r in decisions)


@pytest.mark.asyncio
async def test_argon_answer_migrated_to_neon_is_reported_as_fallback():
    """Gemini 4 Argon is retired: the gateway answers from Neon and flags the fallback."""

    async def gateway(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["taskRole"] == ROLE_SESSION_GAMEPLAN
        return httpx.Response(
            200,
            json={
                "content": "{}",
                "mode": "cli",
                "modelName": "gemini-4-neon",
                "role": ROLE_SESSION_GAMEPLAN,
                "routerModel": "gemini-4-neon",
                "effort": "medium",
                "fallbackUsed": True,
            },
        )

    settings = _settings(Path("."), bridge="http://gateway.local")
    meta = await invoke_ai_detailed(
        settings,
        "sys",
        "usr",
        transport=httpx.MockTransport(gateway),
        task_role=ROLE_SESSION_GAMEPLAN,
    )
    assert meta["routerModel"] == "gemini-4-neon"
    assert meta["fallbackUsed"] is True
    assert meta["effort"] == "medium"
    assert "argon" not in str(meta).lower()


@pytest.mark.asyncio
async def test_direct_hermes_quota_exhausted_opens_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    async def hermes(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429, text='{"error":"RESOURCE_EXHAUSTED: quota exceeded, resets in 2h"}'
        )

    _route_engine_through(monkeypatch, hermes)
    rt = _runtime(tmp_path, hermes="http://hermes.local/v1")
    await rt.market_data.publish_tick(_tick("3500.00"))
    await rt.autopilot.start()
    log = await rt.autopilot.run_cycle_once()
    assert log is not None and log.status == "error"
    assert log.error_category == "quota_exhausted"
    assert log.retry_at is not None
    assert await rt.demo.list_positions(rt.market_data.latest_tick) == []


@pytest.mark.asyncio
async def test_all_models_failed_holds_entries_but_ratchet_keeps_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    calls = {"n": 0}

    async def gateway(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(
            502,
            headers={"X-Trading-AI-Hold": "1"},
            json={"ok": False, "error": "all_models_failed", "holdState": True},
        )

    _route_engine_through(monkeypatch, gateway)
    rt = _runtime(tmp_path, bridge="http://gateway.local")
    events = _capture_events(rt)
    await rt.market_data.publish_tick(_tick("3500.00"))
    await rt.autopilot.start()
    decision, ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="XAUUSD", side="buy", volume="0.01", stopLoss="3498.20"
        ),
        source="autopilot",
    )
    assert decision.allowed and ack is not None and ack.position_id is not None
    pid = ack.position_id

    log = await rt.autopilot.run_cycle_once()
    assert log is not None and calls["n"] == 1
    desk = rt.autopilot.desk
    assert desk.snapshot().models_failed
    assert [e for e in events if e.get("event") == "llm_all_failed"][0]["severity"] == "critical"

    # No new AI position while every model is down.
    blocked, blocked_ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="XAUUSD", side="buy", volume="0.01", stopLoss="3498.20"
        ),
        source="autopilot",
    )
    assert blocked_ack is None
    assert any(r.startswith("AUTOPILOT_ENTRY_BLOCKED") for r in blocked.reasons)
    assert len(await rt.demo.list_positions(rt.market_data.latest_tick)) == 1

    # The Python Ratchet still moves the SL of the open AI position (no LLM involved).
    for bid in ("3502.20", "3505.20"):
        await rt.market_data.publish_tick(_tick(bid))
    pos = (await rt.demo.list_positions(rt.market_data.latest_tick))[0]
    assert pos.id == pid and Decimal(pos.stop_loss or "0") == Decimal("3503.65")
    assert calls["n"] == 1  # the ticks did not call the AI


@pytest.mark.asyncio
async def test_bridge_timeout_emits_llm_timeout_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    async def slow(_request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("model did not answer")

    _route_engine_through(monkeypatch, slow)
    rt = _runtime(tmp_path, bridge="http://gateway.local")
    events = _capture_events(rt)
    await rt.market_data.publish_tick(_tick("3500.00"))
    await rt.autopilot.start()
    log = await rt.autopilot.run_cycle_once()
    assert log is not None and log.error_category == "timeout"
    (ev,) = [e for e in events if e.get("event") == "llm_timeout"]
    assert ev["category"] == "system_health" and ev["severity"] == "warning"
    expected = f"{role_client_timeout(ROLE_FAST_SCANNER):.0f}"
    assert ev["timeoutSeconds"] == expected
    assert f"{expected} detik" in ev["reason"] and "Python Ratchet" in ev["reason"]
    assert await rt.demo.list_positions(rt.market_data.latest_tick) == []


def test_hold_error_is_distinct_from_quota_error() -> None:
    hold = AIInvokeError("x", category="all_models_failed")
    quota = AIInvokeError("y", category="quota_exhausted")
    assert hold.hold_state and not quota.hold_state


@pytest.mark.asyncio
async def test_quota_notice_returned_as_success_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    async def hermes(_request: httpx.Request) -> httpx.Response:
        text = "Individual quota reached. Contact your administrator. Resets in 124h3m."
        return httpx.Response(200, json={"choices": [{"message": {"content": text}}]})

    _route_engine_through(monkeypatch, hermes)
    rt = _runtime(tmp_path, hermes="http://hermes.local/v1")
    await rt.market_data.publish_tick(_tick("3500.00"))
    await rt.autopilot.start()
    log = await rt.autopilot.run_cycle_once()
    assert log is not None and log.status == "error"
    assert log.error_category == "quota_exhausted"
    assert await rt.demo.list_positions(rt.market_data.latest_tick) == []
