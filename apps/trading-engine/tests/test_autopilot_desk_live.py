"""Live desk wiring: Python Ratchet, sizing/slots, desk state machine and the AI role router.

Every order here goes to the demo simulator; no live broker is involved.
"""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.ai.client import ROLE_DEEP_AUDIT, ROLE_FAST_SCANNER, AIInvokeError, invoke_ai_detailed
from app.bot.state_machine import BotState, LlmRole
from app.config import Settings
from app.domain import TickSnapshot
from app.runtime import TradingRuntime
from app.schemas.trading import (
    TradingAutopilotUpdateRequest,
    TradingCandle,
    TradingCandlesResponse,
    TradingModifyOrderRequest,
    TradingOpenPositionRequest,
)
from tests.pg import db_url
from tests.sim_broker import SimRuntime, TradingDemoProfileUpdate


def _settings(tmp_path: Path, *, bridge: str = "") -> Settings:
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
        hermes_base_url="",
        hermes_api_key="",
        hermes_model="",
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


def _runtime(tmp_path: Path, *, bridge: str = "") -> TradingRuntime:
    rt = SimRuntime(_settings(tmp_path, bridge=bridge))
    rt.demo.update_profile(
        TradingDemoProfileUpdate(
            initialBalance="100.00",
            accountType="standard",
            leverage=2000,
            swapFree=True,
        )
    )
    rt.store.update_risk_limits(
        rt.store.get_risk_limits().model_copy(
            update={
                "max_open_positions": 3,
                "max_total_lots": "0.03",
                "max_daily_loss_usd": "20.00",
                "ratchet_profile": "USD",  # money curve under test
            }
        )
    )
    return rt


def _capture_events(rt: TradingRuntime) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    orig = rt.notifier.emit

    def emit(payload: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        events.append(dict(payload))
        return orig(payload, *args, **kwargs)

    rt.notifier.emit = emit  # type: ignore[method-assign]
    return events


async def _open(
    rt: TradingRuntime, *, source: str, sl: str = "3498.20", tp: str | None = None
) -> str:
    decision, ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="XAUUSD", side="buy", volume="0.01", stopLoss=sl, takeProfit=tp
        ),
        source=source,
    )
    assert decision.allowed, decision.reasons
    assert ack is not None and ack.position_id is not None
    return ack.position_id


async def _sl_of(rt: TradingRuntime, position_id: str) -> Decimal:
    positions = await rt.demo.list_positions(rt.market_data.latest_tick)
    pos = next(p for p in positions if p.id == position_id)
    return Decimal(pos.stop_loss or "0")


@pytest.mark.asyncio
async def test_ratchet_raises_ai_sl_monotonically_and_never_touches_manual(tmp_path: Path):
    rt = _runtime(tmp_path)
    events = _capture_events(rt)
    await rt.market_data.publish_tick(_tick("3500.00"))
    await rt.autopilot.start()
    assert rt.store.get_autopilot_config().fast_profit_guard is True  # Ratchet on by default

    ai_id = await _open(rt, source="autopilot")
    manual_id = await _open(rt, source="manual")

    ai_sls: list[Decimal] = []
    for bid in ("3501.00", "3502.20", "3503.20", "3502.60", "3505.20", "3504.00"):
        await rt.market_data.publish_tick(_tick(bid))
        ai_sls.append(await _sl_of(rt, ai_id))
        assert await _sl_of(rt, manual_id) == Decimal("3498.20")

    assert ai_sls == sorted(ai_sls)  # never loosened, pullbacks included
    assert ai_sls[0] == Decimal("3498.20")  # breathing below 1R
    assert ai_sls[-1] == Decimal("3503.65")  # $5 step locks $3.25 over true BE 3500.40

    ratchet_events = [e for e in events if e.get("event") == "ratchet"]
    assert ratchet_events and all(e["category"] == "ratchet" for e in ratchet_events)
    assert {e["severity"] for e in ratchet_events} == {"info"}

    # State is persisted per account + position and reloads after a cache drop.
    rt.autopilot.desk._ratchet.clear()
    state = rt.autopilot.desk._ratchet_state(ai_id)
    assert state.peak_floating_money >= 5.0
    with rt.store.connect() as conn:
        rows = {
            str(r["position_id"])
            for r in conn.execute("SELECT position_id FROM desk_ratchet_state").fetchall()
        }
    assert ai_id in rows and manual_id not in rows


@pytest.mark.asyncio
async def test_coupled_tp_release_raises_sl_in_same_request(tmp_path: Path):
    rt = _runtime(tmp_path)
    await rt.market_data.publish_tick(_tick("3500.00"))
    # Tick Ratchet off so the SL only moves through the coupled TP release.
    await rt.autopilot.start(TradingAutopilotUpdateRequest(fastProfitGuard=False))
    pid = await _open(rt, source="autopilot", tp="3510.00")
    await rt.market_data.publish_tick(_tick("3503.20"))  # +$3.00 -> lock floor 3502.30

    # Tightening the TP is not a release: SL untouched.
    pos = (await rt.demo.list_positions(rt.market_data.latest_tick))[0]
    d_tight, _ = await rt.modify_order_guarded(
        pos.sltp_order_id or pid,
        TradingModifyOrderRequest(takeProfit="3508.00"),
        source="autopilot",
    )
    assert d_tight.allowed
    assert await _sl_of(rt, pid) == Decimal("3498.20")

    # Removing the TP raises the SL to the ratchet floor in the same request.
    pos = (await rt.demo.list_positions(rt.market_data.latest_tick))[0]
    d_rel, ack = await rt.modify_order_guarded(
        pos.sltp_order_id or pid,
        TradingModifyOrderRequest(takeProfit=None),
        source="autopilot",
    )
    assert d_rel.allowed and ack is not None
    pos = (await rt.demo.list_positions(rt.market_data.latest_tick))[0]
    assert pos.take_profit is None
    assert Decimal(pos.stop_loss or "0") == Decimal("3502.30")
    assert any(d.kind == "RATCHET" for d in rt.autopilot.desk.telemetry().recent_decisions)


@pytest.mark.asyncio
async def test_sizing_skip_places_no_order_and_emits_bucket_low(tmp_path: Path):
    rt = _runtime(tmp_path)
    events = _capture_events(rt)
    await rt.market_data.publish_tick(_tick("3500.00"))
    await rt.autopilot.start()

    async def far_sl(_sys: str, _usr: str) -> tuple[str, str]:
        return "mock", json.dumps(
            {
                "analysis": "BUY",
                "actions": [
                    {
                        "action": "open_position",
                        "side": "buy",
                        "volume": "0.05",
                        "stopLoss": "3490.00",  # $10.20 at the min lot > $3.00 bucket cap
                    }
                ],
            }
        )

    rt.autopilot.set_decision_fn(far_sl)
    log = await rt.autopilot.run_cycle_once()
    assert log is not None
    assert any("dilewati (SKIP)" in r for r in log.receipts)
    assert await rt.demo.list_positions(rt.market_data.latest_tick) == []
    assert [o for o in await rt.demo.list_orders() if o.state == "placed"] == []
    low = [e for e in events if e.get("event") == "bucket_low"]
    assert low and low[0]["category"] == "system_health"


@pytest.mark.asyncio
async def test_slots_open_after_first_position_becomes_sl_plus_runner(tmp_path: Path):
    rt = _runtime(tmp_path)
    await rt.market_data.publish_tick(_tick("3500.00"))
    await rt.autopilot.start()
    first = await _open(rt, source="autopilot")

    blocked, ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="XAUUSD", side="buy", volume="0.01", stopLoss="3498.20"
        ),
        source="autopilot",
    )
    assert ack is None
    assert any(r.startswith("SLOT_LIMIT_REACHED:max_risk_positions") for r in blocked.reasons)

    await rt.market_data.publish_tick(_tick("3502.20"))  # 1R -> SL+ 3501.40 over true BE
    assert await _sl_of(rt, first) == Decimal("3501.40")

    second = await _open(rt, source="autopilot", sl="3500.60")
    assert second != first
    assert len(await rt.demo.list_positions(rt.market_data.latest_tick)) == 2


@pytest.mark.asyncio
async def test_two_ai_losses_audit_regime_mismatch_cooldown_blocks_entries_and_llm(
    tmp_path: Path,
):
    rt = _runtime(tmp_path)
    await rt.market_data.publish_tick(_tick("3500.00"))
    await rt.autopilot.start(TradingAutopilotUpdateRequest(fastProfitGuard=False))
    desk = rt.autopilot.desk

    for _ in range(2):
        await rt.market_data.publish_tick(_tick("3500.00"))
        pid = await _open(rt, source="autopilot")
        await rt.market_data.publish_tick(_tick("3499.40"))
        await rt.close_position_guarded(pid, quote=rt.market_data.latest_tick)
        await rt.autopilot.sync_trade_journal()

    assert desk.snapshot().state == BotState.SELF_AUDIT
    assert desk.entry_block_reason() is not None
    assert desk.llm_gate() == (True, LlmRole.DEEP_AUDIT_AND_REEVAL)

    prompts: list[str] = []

    async def audit_ai(sys_prompt: str, _usr: str) -> tuple[str, str]:
        prompts.append(sys_prompt)
        return "mock", json.dumps(
            {"classification": "REGIME_MISMATCH", "reasoning": "Rezim range, setup tren gagal."}
        )

    rt.autopilot.set_decision_fn(audit_ai)
    result = await desk.run_deep_task(rt.autopilot._invoke_ai_detailed)
    assert result == "REGIME_MISMATCH"
    snap = desk.snapshot()
    assert snap.state == BotState.COOLDOWN and snap.until is not None
    assert desk.llm_gate() == (False, None)  # no LLM call during cooldown
    pill = rt.autopilot.get_state().status_pill
    assert pill is not None and pill.until_wib is not None

    blocked, ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="XAUUSD", side="buy", volume="0.01", stopLoss="3497.60"
        ),
        source="autopilot",
    )
    assert ack is None
    assert any(r.startswith("AUTOPILOT_ENTRY_BLOCKED") for r in blocked.reasons)

    async def wants_entry(_sys: str, _usr: str) -> tuple[str, str]:
        return "mock", json.dumps(
            {
                "analysis": "BUY",
                "actions": [{"action": "open_position", "side": "buy", "stopLoss": "3497.60"}],
            }
        )

    rt.autopilot.set_decision_fn(wants_entry)
    log = await rt.autopilot.run_cycle_once(force=True)
    assert log is not None and any("ditahan" in r for r in log.receipts)
    assert await rt.demo.list_positions(rt.market_data.latest_tick) == []
    assert len(prompts) == 1


@pytest.mark.asyncio
async def test_waiting_zone_sleeps_llm_until_price_enters_zone_radius(tmp_path: Path):
    rt = _runtime(tmp_path)
    await rt.market_data.publish_tick(_tick("3500.00"))
    await rt.autopilot.start()
    desk = rt.autopilot.desk
    # No session gameplan window can interfere with the scanner decision in this test.
    desk.sm_config = dataclasses.replace(desk.sm_config, session_opens=lambda _day: ())

    now_ts = int(datetime.now(UTC).timestamp())
    last_closed = (now_ts // 900) * 900 - 900
    bars = [
        TradingCandle(
            time=last_closed - (29 - i) * 900,
            open="3500.00",
            high="3501.00",
            low="3499.00",
            close="3500.00",
            volume="100",
        )
        for i in range(30)
    ]  # ATR M15 = 2.00 -> sleep radius 3.00
    rt.market_data.get_candles = lambda tf, count=30: TradingCandlesResponse(  # type: ignore[method-assign]
        instrument="XAUUSD", timeframe=tf, source="exness_ws", items=bars[-count:]
    )

    desk.set_plan_zone(3490.0, 3491.0)
    await rt.market_data.publish_tick(_tick("3500.00"))  # 9.00 from zone
    assert desk.snapshot().state == BotState.WAITING_ZONE
    assert desk.llm_gate() == (False, None)
    await rt.market_data.publish_tick(_tick("3495.00"))  # 4.00 from zone: still asleep
    assert desk.llm_gate() == (False, None)
    assert desk.telemetry().next_llm_role is None

    await rt.market_data.publish_tick(_tick("3492.90"))  # inside 1.5x ATR radius
    assert desk.snapshot().state == BotState.ACTIVE_SCAN
    assert desk.llm_gate() == (True, LlmRole.FAST_SCANNER_AND_GUARD)


@pytest.mark.asyncio
async def test_hold_state_502_blocks_new_entries_and_sends_task_role(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    bodies: list[dict[str, Any]] = []

    async def gateway(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(
            502,
            headers={"X-Trading-AI-Hold": "1"},
            json={"ok": False, "error": "all_models_failed", "holdState": True},
        )

    transport = httpx.MockTransport(gateway)

    async def via_mock_gateway(settings, system_prompt, user_payload, **kwargs):  # type: ignore[no-untyped-def]
        return await invoke_ai_detailed(
            settings, system_prompt, user_payload, transport=transport, **kwargs
        )

    monkeypatch.setattr("app.bot.autopilot.invoke_ai_detailed", via_mock_gateway)
    rt = _runtime(tmp_path, bridge="http://gateway.local")
    events = _capture_events(rt)
    await rt.market_data.publish_tick(_tick("3500.00"))
    await rt.autopilot.start()

    log = await rt.autopilot.run_cycle_once()
    assert log is not None
    assert bodies and bodies[0]["taskRole"] == ROLE_FAST_SCANNER
    snap = rt.autopilot.desk.snapshot()
    assert snap.models_failed and snap.model_retry_at is not None
    assert "semua model AI gagal" in (rt.autopilot.desk.entry_block_reason() or "")
    failed = [e for e in events if e.get("event") == "llm_all_failed"]
    assert failed and failed[0]["severity"] == "critical"

    blocked, ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="XAUUSD", side="buy", volume="0.01", stopLoss="3498.20"
        ),
        source="autopilot",
    )
    assert ack is None
    assert any(r.startswith("AUTOPILOT_ENTRY_BLOCKED") for r in blocked.reasons)
    # Manual trading is not held by the AI hold state.
    manual, manual_ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="XAUUSD", side="buy", volume="0.01", stopLoss="3498.20"
        ),
        source="manual",
    )
    assert manual.allowed and manual_ack is not None


@pytest.mark.asyncio
async def test_invoke_ai_sends_task_role_and_maps_hold_502(tmp_path: Path):
    seen: list[dict[str, Any]] = []

    async def ok(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "content": '{"classification":"MARKET_NOISE"}',
                "mode": "cli",
                "modelName": "deep-model",
                "role": ROLE_DEEP_AUDIT,
            },
        )

    settings = _settings(tmp_path, bridge="http://gateway.local")
    meta = await invoke_ai_detailed(
        settings, "sys", "usr", transport=httpx.MockTransport(ok), task_role=ROLE_DEEP_AUDIT
    )
    assert seen[0]["taskRole"] == ROLE_DEEP_AUDIT
    assert meta["role"] == ROLE_DEEP_AUDIT

    async def hold(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            502,
            headers={"X-Trading-AI-Hold": "1"},
            json={"ok": False, "error": "all_models_failed", "holdState": True},
        )

    with pytest.raises(AIInvokeError) as exc:
        await invoke_ai_detailed(
            settings, "sys", "usr", transport=httpx.MockTransport(hold), task_role=ROLE_FAST_SCANNER
        )
    assert exc.value.hold_state
