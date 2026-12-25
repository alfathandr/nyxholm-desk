"""Trading Desk vs plan alignment: self audit persistence, research journal context, AI timeout
text and simulator SL fills.

Every order goes to the demo simulator (``demo_sim``); no live broker is involved and no
request leaves the process (the Gateway bridge is stubbed).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.ai import client as ai_client
from app.backtest.bars import Bar
from app.backtest.storage import MarketStore
from app.bot.state_machine import BotState
from app.research.journal import ResearchJournalService, validate_hypothesis
from app.research.wiring import ResearchWiring
from app.schemas.trading import TradingAutopilotUpdateRequest, TradingOpenPositionRequest
from app.timeutil import WIB
from tests.test_demo_simulator import _make_sim
from tests.test_demo_simulator import _tick as _sim_tick
from tests.test_desk_risk_scenarios import _capture_events, _open, _runtime, _tick

# 15 Des 2026 23:50 WIB (16:50 UTC): the live SELF_AUDIT that left activePlaybook empty.
AUDIT_AT = datetime(2026, 12, 15, 16, 50, tzinfo=UTC)


async def _two_ai_losses(rt: Any) -> None:
    await rt.market_data.publish_tick(_tick("3500.00"))
    await rt.autopilot.start(TradingAutopilotUpdateRequest(fastProfitGuard=False))
    for _ in range(2):
        await rt.market_data.publish_tick(_tick("3500.00"))
        pid = await _open(rt, side="buy", sl="3498.20")
        await rt.market_data.publish_tick(_tick("3499.40"))
        await rt.close_position_guarded(pid, quote=rt.market_data.latest_tick)
        await rt.autopilot.sync_trade_journal()
    assert rt.autopilot.desk.snapshot().state == BotState.SELF_AUDIT


def _reply(rt: Any, payload: dict[str, Any]) -> None:
    async def deep_ai(_sys: str, _usr: str) -> tuple[str, str]:
        return "mock", json.dumps(payload)

    rt.autopilot.set_decision_fn(deep_ai)


# ------------------------------------------------------------------------------------------------
# Point 4: self audit persistence
# ------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_execution_error_correction_survives_wib_midnight(tmp_path: Path) -> None:
    """An audit at 23:50 WIB keeps its correction for the state machine's 24 jam, not 10 menit."""
    rt = _runtime(tmp_path)
    research = ResearchWiring(rt, db_path=":memory:")
    research.install()
    await _two_ai_losses(rt)
    _reply(
        rt,
        {
            "classification": "EXECUTION_ERROR",
            "reasoning": "Entry ulang 4 menit setelah SL.",
            "playbookCorrection": "Tunggu 15 menit setelah SL sebelum entry searah.",
        },
    )
    desk = rt.autopilot.desk
    assert await desk.run_deep_task(rt.autopilot._invoke_ai_detailed, AUDIT_AT) == (
        "EXECUTION_ERROR"
    )
    snap = desk.snapshot()
    assert snap.state == BotState.COOLDOWN
    sm_expiry = snap.playbook_corrections[-1].expires_at
    assert sm_expiry == AUDIT_AT + timedelta(hours=24)

    key = research.account_key()
    svc = research.service
    # 00:30 WIB the next day: the old day-end cap would already have dropped the rule.
    rules = svc.active_playbook(key, AUDIT_AT + timedelta(minutes=40))
    assert [r["ruleMd"] for r in rules] == ["Tunggu 15 menit setelah SL sebelum entry searah."]
    assert rules[0]["source"] == "audit"
    assert datetime.fromisoformat(rules[0]["expiresAt"]) == sm_expiry
    assert svc.active_playbook(key, sm_expiry + timedelta(seconds=1)) == []

    (audit,) = svc.store.list_self_audits(key)
    assert audit["classification"] == "EXECUTION_ERROR"
    assert audit["aiSummary"] == "Entry ulang 4 menit setelah SL."
    assert audit["playbookCorrection"] == "Tunggu 15 menit setelah SL sebelum entry searah."
    assert datetime.fromisoformat(audit["expiresAtWib"]) == sm_expiry.astimezone(WIB)
    assert audit["diagnostic"]["cooldownUntil"]
    assert audit["diagnostic"]["consecutiveAiLosses"] == 2


@pytest.mark.asyncio
async def test_regime_mismatch_audit_is_recorded_without_playbook_rule(tmp_path: Path) -> None:
    rt = _runtime(tmp_path)
    research = ResearchWiring(rt, db_path=":memory:")
    research.install()
    await _two_ai_losses(rt)
    _reply(rt, {"classification": "REGIME_MISMATCH", "reasoning": "Rezim range, CI 58."})
    desk = rt.autopilot.desk
    assert await desk.run_deep_task(rt.autopilot._invoke_ai_detailed, AUDIT_AT) == (
        "REGIME_MISMATCH"
    )
    key = research.account_key()
    (audit,) = research.service.store.list_self_audits(key)
    assert audit["classification"] == "REGIME_MISMATCH"
    assert audit["aiSummary"] == "Rezim range, CI 58."
    assert audit["playbookCorrection"] is None and audit["expiresAtWib"] is None
    assert research.service.active_playbook(key, AUDIT_AT) == []


def test_sink_keeps_market_noise_out_of_playbook() -> None:
    rt = SimpleNamespace(active_credentials=None, active_mode="demo_sim", autopilot=None)
    research = ResearchWiring(rt, db_path=":memory:")  # type: ignore[arg-type]
    audit = research.playbook_sink(
        "Noise pasar",
        {"classification": "MARKET_NOISE", "reasoning": "Spike berita 1 menit", "source": "x"},
    )
    assert audit["classification"] == "MARKET_NOISE" and audit["playbookCorrection"] is None
    assert research.service.active_playbook("default", AUDIT_AT) == []


def test_journal_expiry_is_capped_at_24h() -> None:
    import sqlite3

    svc = ResearchJournalService(sqlite3.connect(":memory:"), now_fn=lambda: AUDIT_AT)
    svc.record_self_audit(
        "a",
        trigger="self_audit",
        classification="EXECUTION_ERROR",
        diagnostic={},
        ai_summary="x",
        playbook_correction="Koreksi sementara",
        now=AUDIT_AT,
        expires_at=AUDIT_AT + timedelta(days=3),
    )
    (rule,) = svc.active_playbook("a", AUDIT_AT)
    assert datetime.fromisoformat(rule["expiresAt"]) == AUDIT_AT + timedelta(hours=24)


# ------------------------------------------------------------------------------------------------
# Point 5: research journal context
# ------------------------------------------------------------------------------------------------


def _research_rt(store: MarketStore, *, bridge: str = "http://gw.test") -> Any:
    def no_adapter() -> Any:
        raise RuntimeError("adapter tidak tersedia di tes")

    return SimpleNamespace(
        settings=SimpleNamespace(db_path=":memory:", gateway_ai_bridge_url=bridge),
        active_credentials=None,
        active_mode="demo_sim",
        market_data=SimpleNamespace(instrument="BTCUSD"),
        backtest=SimpleNamespace(store=store),
        autopilot=SimpleNamespace(desk=SimpleNamespace(playbook_rule_sink=None)),
        active_adapter=no_adapter,
    )


@pytest.mark.asyncio
async def test_context_reads_gateway_desk_events_and_every_traded_instrument(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.backtest.wiring import DEFAULT_ACCOUNT_KEY
    from app.mcp.provider import GatewayBridge

    store = MarketStore(":memory:")
    base = int(datetime(2026, 12, 15, 9, 0, tzinfo=UTC).timestamp())  # 16:00 WIB, London
    for sym, px in (("XAUUSD", 3700.0), ("BTCUSD", 45100.0)):
        store.upsert_candles(
            DEFAULT_ACCOUNT_KEY,
            sym,
            "M15",
            [Bar(base + i * 900, px, px + 2, px - 2, px + 1) for i in range(3)],
        )
    seen: list[dict[str, Any]] = []

    async def fake_events(self: Any, params: dict[str, Any]) -> Any:
        seen.append(params)
        return {
            "events": [
                {"id": "e1", "event": "cooldown_started", "category": "audit_cooldown"},
                {"id": "e2", "event": "llm_timeout", "category": "system_health"},
            ],
            "nextCursor": "",
        }

    monkeypatch.setattr(GatewayBridge, "desk_events", fake_events)
    rt = _research_rt(store)
    research = ResearchWiring(rt, db_path=":memory:")
    trades = [
        {"instrument": "XAUUSD", "netPnl": -3.46},
        {"instrument": "BTCUSDm", "netPnl": -0.76},
    ]

    async def paired(_day: str) -> list[dict[str, Any]]:
        return trades

    monkeypatch.setattr(research, "_paired_trades", paired)
    ctx = await research.context_provider("default", "2026-12-15")

    assert seen == [{"dateWib": "2026-12-15", "limit": 200}]
    assert [e["id"] for e in ctx["deskEvents"]] == ["e1", "e2"]
    candles = ctx["candlesBySession"]
    assert candles["symbols"] == ["XAUUSD", "BTCUSD"]
    assert set(candles["bySymbol"]) == {"XAUUSD", "BTCUSD"}
    assert candles["bySymbol"]["XAUUSD"]["london"]["bars"] == 3
    assert candles["bySymbol"]["BTCUSD"]["london"]["open"] == 45100.0
    assert "_notes" not in candles


def test_mixed_hypothesis_is_not_a_bare_failure() -> None:
    raw = {
        "title": "Sweep low Asia lalu reversal London",
        "conditions": ["Sweep low Asia 3300.50 antara 14:00-15:00 WIB"],
        "trigger": "Close M5 di atas low yang disapu",
        "invalidation": "Close M5 di bawah 3299.00",
        "expectedTarget": "3312.00",
        "outcome": "failed",
        "wins": 2,
        "losses": 1,
    }
    clean, reason = validate_hypothesis(raw)
    assert reason is None and clean is not None
    assert clean["outcome"] == "valid"
    assert clean["evidence"].startswith("Hasil campuran: menang 2 / kalah 1")

    worse, _ = validate_hypothesis({**raw, "wins": 1, "losses": 3})
    assert worse is not None and worse["outcome"] == "failed"
    assert "menang 1 / kalah 3" in worse["evidence"]


@pytest.mark.asyncio
async def test_merged_mixed_hypothesis_keeps_win_loss_counts() -> None:
    import sqlite3

    svc = ResearchJournalService(sqlite3.connect(":memory:"), now_fn=lambda: AUDIT_AT)
    hyp = {
        "title": "Sweep low Asia lalu reversal London",
        "conditions": ["Sweep low Asia 3300.50 antara 14:00-15:00 WIB"],
        "trigger": "Close M5 di atas low yang disapu",
        "invalidation": "Close M5 di bawah 3299.00",
        "expectedTarget": "3312.00",
        "outcome": "failed",
        "wins": 1,
        "losses": 2,
    }

    def llm(**_kw: Any) -> dict[str, Any]:
        return {"summary": "x", "hypotheses": [hyp], "model": "mock"}

    journal = await svc.generate("a", "2026-12-15", llm, context={"trades": []})
    (h,) = journal["hypotheses"]
    last = h["history"][-1]
    assert (last["wins"], last["losses"], last["outcome"]) == (1, 2, "failed")
    assert "menang 1 / kalah 2" in last["note"]
    assert h["stats"]["tradeWins"] == 1 and h["stats"]["tradeLosses"] == 2


# ------------------------------------------------------------------------------------------------
# Point 7: AI timeout text names both limits, and the armed plans that stay live
# ------------------------------------------------------------------------------------------------


@pytest.fixture
def router_45s() -> Any:
    ai_client.set_router_timeouts({"fast_scanner_and_guard": {"timeoutSeconds": 45}})
    yield
    ai_client.set_router_timeouts({})


def test_describe_role_timeout_matches_router_config(router_45s: Any) -> None:
    assert ai_client.role_client_timeout("fast_scanner_and_guard") == 60.0
    assert ai_client.role_router_timeout("fast_scanner_and_guard") == (45.0, 1)
    text = ai_client.describe_role_timeout("fast_scanner_and_guard")
    assert text.startswith("60 detik")
    assert "router 45 detik per model x 1 model + margin 15 detik" in text


@pytest.mark.asyncio
async def test_llm_timeout_event_names_router_timeout_and_armed_plans(
    tmp_path: Path, router_45s: Any
) -> None:
    rt = _runtime(tmp_path)
    events = _capture_events(rt)
    await rt.market_data.publish_tick(_tick("3500.00"))
    rt.autopilot._armed_plans = [{"side": "buy", "expiresAtTs": 0}]
    exc = ai_client.AIInvokeError("timeout", category="timeout", model="deepseek-v4.1-flash")
    rt.autopilot.desk.note_llm_timeout("fast_scanner_and_guard", exc)
    (ev,) = [e for e in events if e.get("event") == "llm_timeout"]
    assert ev["timeoutSeconds"] == "60" and ev["routerTimeoutSeconds"] == "45"
    assert "router 45 detik per model" in ev["reason"]
    assert "1 armed plan" in ev["reason"]
    assert "semua cek dihitung ulang pada harga saat itu dan lolos" in ev["reason"]
    assert ev["armedPlans"] == 1


# ------------------------------------------------------------------------------------------------
# Point 7 (owner decision): an armed plan runs after an AI timeout only under full revalidation
# at the live price; a failed check or a repeated timeout cancels the entry; TTL is configurable
# ------------------------------------------------------------------------------------------------

_SELL_PLAN: dict[str, Any] = {
    "side": "sell",
    "kind": "pullback_bounce",
    "zoneLow": 3601.00,
    "zoneHigh": 3603.00,
    "sl": 3602.00,
    "tp": 3597.80,
    "maxChaseUsd": 1.20,
    "confirmTf": "M5",
}


async def _armed_sell_runtime(tmp_path: Path, **cfg: Any) -> tuple[Any, float]:
    """demo_sim runtime with a closed M5 bearish rejection off 3601-3603 and one armed sell."""
    from app.runtime import TradingRuntime
    from app.schemas.trading import TradingCandle, TradingCandlesResponse
    from tests.test_xau_pro_optimizations import _settings
    from tests.test_xau_pro_optimizations import _tick as _xau_tick

    rt = TradingRuntime(_settings(tmp_path))
    closed_bar_time = (int(datetime.now(UTC).timestamp()) // 300) * 300 - 300
    rt.market_data.get_candles = lambda tf, count=6: TradingCandlesResponse(  # type: ignore[method-assign]
        instrument="XAUUSD",
        timeframe="M5",
        source="exness_ws",
        items=[
            TradingCandle(
                time=closed_bar_time,
                open="3602.40",
                high="3602.80",
                low="3600.20",
                close="3600.60",
            )
        ],
    )
    await rt.market_data.publish_tick(_xau_tick("3600.50"))
    await rt.autopilot.start(
        TradingAutopilotUpdateRequest(autoExecutePlans=True, fastProfitGuard=False, **cfg)
    )
    rt.autopilot._arm_plans_from_cycle(
        plan_visuals=[dict(_SELL_PLAN)],
        cfg=rt.store.get_autopilot_config(),
        wind_down_reason=None,
        open_positions_count=0,
        cycle_number=12,
        now_ts=float(closed_bar_time),
    )
    assert len(rt.autopilot._armed_plans) == 1
    return rt, float(closed_bar_time)


def _timeout_decision(rt: Any) -> None:
    async def timed_out(_sys: str, _usr: str) -> tuple[str, str]:
        raise ai_client.AIInvokeError("timeout", category="timeout", model="deepseek-v4.1-flash")

    rt.autopilot.set_decision_fn(timed_out)


@pytest.mark.asyncio
async def test_armed_plan_after_one_timeout_executes_when_revalidation_passes(
    tmp_path: Path,
) -> None:
    from tests.test_xau_pro_optimizations import _tick as _xau_tick

    rt, _ = await _armed_sell_runtime(tmp_path)
    events = _capture_events(rt)
    _timeout_decision(rt)
    log = await rt.autopilot.run_cycle_once()
    assert log is not None and log.error_category == "timeout"
    plans = rt.autopilot._armed_plans
    assert len(plans) == 1 and plans[0]["postTimeout"] is True
    (ev,) = [e for e in events if e.get("event") == "llm_timeout"]
    assert ev["armedPlans"] == 1 and "dihitung ulang" in ev["reason"]

    tick = _xau_tick("3600.50")
    await rt.market_data.publish_tick(tick)
    await rt.autopilot.on_tick(tick)
    positions = await rt.active_adapter().list_positions(tick)
    assert len(positions) == 1 and positions[0].side == "sell"
    assert rt.autopilot._armed_plans == []


@pytest.mark.asyncio
async def test_armed_plan_after_timeout_is_cancelled_when_a_check_fails(tmp_path: Path) -> None:
    from tests.test_xau_pro_optimizations import _tick as _xau_tick

    rt, _ = await _armed_sell_runtime(tmp_path)
    _timeout_decision(rt)
    await rt.autopilot.run_cycle_once()
    assert rt.autopilot._armed_plans[0]["postTimeout"] is True

    # Price ran $2.50 past the zone: the max chase check fails at the live price.
    chase = _xau_tick("3598.50")
    await rt.market_data.publish_tick(chase)
    assert await rt.autopilot.on_tick(chase) == []
    assert rt.autopilot._armed_plans == []
    assert await rt.active_adapter().list_positions(chase) == []
    reasons = [d.reason for d in rt.autopilot.desk._decisions]
    assert any("setelah AI timeout dibatalkan" in r for r in reasons)

    # Price returns into a valid setup: the cancelled plan does not come back.
    back = _xau_tick("3600.50")
    await rt.market_data.publish_tick(back)
    await rt.autopilot.on_tick(back)
    assert await rt.active_adapter().list_positions(back) == []


@pytest.mark.asyncio
async def test_guard_rejection_after_timeout_cancels_instead_of_retrying(tmp_path: Path) -> None:
    """Before a timeout a guard rejection keeps the plan for the next tick; after one it ends it."""
    from app.risk.guard import RiskDecision
    from tests.test_xau_pro_optimizations import _tick as _xau_tick

    tick = _xau_tick("3600.50")
    kept: list[int] = []
    for with_timeout in (False, True):
        rt, _ = await _armed_sell_runtime(tmp_path / str(with_timeout))
        calls = {"n": 0}

        async def deny(*_a: Any, _calls: dict[str, int] = calls, **_k: Any) -> Any:
            _calls["n"] += 1
            return RiskDecision(allowed=False, reasons=["SPREAD_TOO_WIDE"]), None

        if with_timeout:
            _timeout_decision(rt)
            await rt.autopilot.run_cycle_once()
        rt.open_position_guarded = deny  # type: ignore[method-assign]
        await rt.market_data.publish_tick(tick)
        await rt.autopilot.on_tick(tick)
        assert calls["n"] == 1
        kept.append(len(rt.autopilot._armed_plans))
    assert kept == [1, 0]


@pytest.mark.asyncio
async def test_repeated_ai_timeout_cancels_armed_plans(tmp_path: Path) -> None:
    from tests.test_xau_pro_optimizations import _tick as _xau_tick

    rt, _ = await _armed_sell_runtime(tmp_path)
    events = _capture_events(rt)
    _timeout_decision(rt)
    await rt.autopilot.run_cycle_once()
    assert len(rt.autopilot._armed_plans) == 1
    await rt.autopilot.run_cycle_once()
    assert rt.autopilot._armed_plans == []
    last = [e for e in events if e.get("event") == "llm_timeout"][-1]
    assert last["cancelledArmedPlans"] == 1 and last["timeoutStreak"] == 2
    assert "Timeout berulang (2 kali berturut-turut)" in last["reason"]

    # A setup that would have confirmed opens nothing.
    tick = _xau_tick("3600.50")
    await rt.market_data.publish_tick(tick)
    await rt.autopilot.on_tick(tick)
    assert await rt.active_adapter().list_positions(tick) == []


def test_timeout_streak_resets_after_a_successful_cycle(tmp_path: Path) -> None:
    from app.runtime import TradingRuntime
    from tests.test_xau_pro_optimizations import _settings

    ap = TradingRuntime(_settings(tmp_path)).autopilot
    ap._armed_plans = [{"side": "buy"}]
    assert ap._note_ai_timeout_for_armed_plans() == (1, 0)
    ap._ai_timeout_streak = 0  # what a successful AI cycle does
    ap._armed_plans = [{"side": "buy"}]
    assert ap._note_ai_timeout_for_armed_plans() == (1, 0)
    assert ap._note_ai_timeout_for_armed_plans() == (0, 1)


@pytest.mark.asyncio
async def test_armed_plan_ttl_is_configurable(tmp_path: Path) -> None:
    from pydantic import ValidationError

    rt, created = await _armed_sell_runtime(tmp_path, armedPlanTtlMinutes=5)
    cfg = rt.store.get_autopilot_config()
    assert cfg.armed_plan_ttl_minutes == 5
    assert cfg.model_dump(by_alias=True)["armedPlanTtlMinutes"] == 5
    assert rt.autopilot._armed_plans[0]["expiresAtTs"] == created + 5 * 60

    await rt.autopilot.update_config(TradingAutopilotUpdateRequest(armedPlanTtlMinutes=45))
    assert rt.store.get_autopilot_config().armed_plan_ttl_minutes == 45
    for bad in (0, 121):
        with pytest.raises(ValidationError):
            TradingAutopilotUpdateRequest(armedPlanTtlMinutes=bad)
    # Default stays 20 menit.
    from app.schemas.trading import TradingAutopilotConfig

    assert TradingAutopilotConfig().armed_plan_ttl_minutes == 20


# ------------------------------------------------------------------------------------------------
# Point 8: simulator SL fill model (market fill at the crossing tick)
# ------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sim_sl_fills_at_crossing_tick_with_gap_slippage(tmp_path: Path) -> None:
    _store, _md, sim = _make_sim(tmp_path)
    await sim.open_position(
        TradingOpenPositionRequest(side="buy", volume="0.01", stopLoss="3698.50"),
        _sim_tick("3700.00", "3700.20", digits=3),
        client_request_id="buy-gap",
    )
    # Bid jumps from above the SL straight to 3698.272: the SL fills there, 0.228 worse.
    assert await sim.on_tick(_sim_tick("3699.000", "3699.200", digits=3)) == []
    (ev,) = await sim.on_tick(_sim_tick("3698.272", "3698.472", digits=3))
    assert ev["event"] == "sl_triggered" and ev["exitPrice"] == "3698.272"
    assert Decimal(ev["exitPrice"]) < Decimal("3698.500")

    await sim.open_position(
        TradingOpenPositionRequest(side="sell", volume="0.01", stopLoss="3702.00"),
        _sim_tick("3700.00", "3700.20", digits=3),
        client_request_id="sell-gap",
    )
    # Sell SL triggers on Ask and fills at that Ask (above the SL when price gaps).
    (ev,) = await sim.on_tick(_sim_tick("3701.900", "3702.130", digits=3))
    assert ev["event"] == "sl_triggered" and ev["exitPrice"] == "3702.130"


@pytest.mark.asyncio
async def test_sim_sl_fills_at_the_level_when_the_tick_touches_it(tmp_path: Path) -> None:
    _store, _md, sim = _make_sim(tmp_path)
    await sim.open_position(
        TradingOpenPositionRequest(side="buy", volume="0.01", stopLoss="3698.50"),
        _sim_tick("3700.00", "3700.20"),
        client_request_id="buy-touch",
    )
    (ev,) = await sim.on_tick(_sim_tick("3698.50", "3698.70"))
    assert ev["exitPrice"] == "3698.50"


# ------------------------------------------------------------------------------------------------
# Point 2 (owner decision): ratchet profile R, steps in multiples of the initial SL distance
# ------------------------------------------------------------------------------------------------


def _xau_r_case(peak_bid: float) -> Any:
    """XAU 08:09 WIB: BUY 0.01 lot, SL 2.86 below entry (R = $2.86)."""
    from app.risk.desk_settings import ratchet_curve
    from app.risk.ratchet import PositionGuardState, RatchetPosition, TickInput, on_tick
    from app.risk.sizing import ContractSpec
    from app.schemas.trading import TradingRiskLimits

    spec = ContractSpec(
        contract_size=100, tick_size=0.01, tick_value=1.0, min_lot=0.01, max_lot=200, lot_step=0.01
    )
    limits = TradingRiskLimits.model_validate({"riskMode": "FIXED_BUCKET", "riskValue": "1.50"})
    assert limits.ratchet_profile == "R"
    curve = ratchet_curve(limits, "USD", units_per_usd=1.0)
    assert curve.mode == "r"
    pos = RatchetPosition(
        ticket="xau-0809", side="buy", entry=3700.00, volume=0.01, sl=3697.14,
        initial_sl=3697.14,
    )
    return on_tick(
        PositionGuardState.new("xau-0809"),
        pos,
        TickInput(bid=peak_bid, ask=peak_bid + 0.20),
        curve=curve,
        spec=spec,
        min_stop_distance_price=0.10,
    )


@pytest.mark.parametrize("peak_money", [1.67, 2.45])
def test_profile_r_holds_sl_below_one_r(peak_money: float) -> None:
    """The live +$1.67 and +$2.45 peaks are under 1R ($2.86): no SL+ at all."""
    d = _xau_r_case(3700.00 + peak_money)
    assert d.new_sl is None


def test_profile_r_moves_to_be_plus_at_one_r() -> None:
    d = _xau_r_case(3700.00 + 2.90)  # +$2.90 >= 1R
    assert d.new_sl is not None and d.new_sl > 3700.00
    assert d.lock_money == pytest.approx(0.1 * 2.86, abs=0.01)


def test_migration_moves_stored_money_profile_to_r(tmp_path: Path) -> None:
    import sqlite3

    from app.ledger.store import TradingStore
    from app.schemas.trading import TradingRiskLimits

    db = tmp_path / "trading.db"
    store = TradingStore(db)
    store.update_risk_limits(
        TradingRiskLimits.model_validate(
            {
                "maxDailyLossUsd": "7.50",
                "ratchetProfile": "USD",
                "ratchetSteps": [[1.5, 0.5], [2.0, 1.0]],
                "bigRunnerMoney": "10",
            }
        )
    )
    assert store.get_risk_limits().ratchet_profile == "USD"
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM schema_migrations WHERE name = 'ratchet_profile_r_v1'")
    store = TradingStore(db)
    lim = store.get_risk_limits()
    assert lim.ratchet_profile == "R"
    assert lim.ratchet_steps is None and lim.big_runner_money is None
    assert lim.max_daily_loss_usd == "7.50"

    # One-off: the owner can choose USD again and it sticks.
    store.update_risk_limits(lim.model_copy(update={"ratchet_profile": "USD"}))
    assert TradingStore(db).get_risk_limits().ratchet_profile == "USD"


def test_mcp_estimate_follows_active_r_curve() -> None:
    from app.mcp.provider import estimate_ratchet
    from app.risk.desk_settings import ratchet_curve
    from app.schemas.trading import TradingRiskLimits

    curve = ratchet_curve(TradingRiskLimits.model_validate({}), "USD", units_per_usd=1.0)
    assert estimate_ratchet(2.45, "USD", curve=curve, risk_money=2.86)["phase"] == "BREATHING"
    tick = estimate_ratchet(2.90, "USD", curve=curve, risk_money=2.86)
    assert tick["phase"] == "TICK_RATCHET" and tick["lockedProfit"] is not None
    # Without a curve the shared money curve still answers (MCP callers without a desk).
    assert estimate_ratchet(2.2, "USD")["phase"] == "TICK_RATCHET"


@pytest.mark.asyncio
async def test_desk_counts_journal_losses_per_instrument(tmp_path: Path) -> None:
    """The journal sync passes the deal instrument, so the streak is filed under XAUUSD."""
    rt = _runtime(tmp_path)
    await _two_ai_losses(rt)
    snap = rt.autopilot.desk.snapshot()
    assert dict(snap.losses_by_instrument) == {"XAUUSD": 2}
    assert snap.loss_streak_instrument == "XAUUSD"
    failed = rt.autopilot.desk._failed_ai_trades(2)
    assert len(failed) == 2 and {t["instrument"] for t in failed} == {"XAUUSD"}
