"""Autopilot desk state machine: loss streak flows, cooldowns, AI sleep, rollover, persistence."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from app.bot.state_machine import (
    AllModelsFailed,
    AuditClass,
    AuditResult,
    BotState,
    CooldownExpired,
    DailyLossHit,
    Event,
    Heartbeat,
    LlmCalled,
    LlmRole,
    MachineSnapshot,
    ModelsRecovered,
    PlanZoneSet,
    PositionClosed,
    PositionOpened,
    PriceTick,
    ReevalResult,
    StateMachineConfig,
    TransitionLogEntry,
    UserOverride,
    UserReevaluateNow,
    WibDayRollover,
    can_open_new_position,
    due_events,
    entry_block_reason,
    should_call_llm,
    status_pill,
    transition,
)

# 2026-12-14 10:30 WIB (Asia session, outside any session-open window)
T0 = datetime(2026, 12, 14, 3, 30, tzinfo=UTC)
CFG = StateMachineConfig()


def _apply(
    snap: MachineSnapshot, events: list[Event], now: datetime, cfg: StateMachineConfig = CFG
) -> tuple[MachineSnapshot, list[TransitionLogEntry]]:
    log: list[TransitionLogEntry] = []
    for ev in events:
        res = transition(snap, ev, now, cfg)
        snap = res.snapshot
        log.extend(res.log)
    return snap, log


def _on(now: datetime = T0) -> MachineSnapshot:
    snap, _ = _apply(MachineSnapshot.new("acc-1", now), [UserOverride("turn_on")], now)
    assert snap.state == BotState.ACTIVE_SCAN
    return snap


def _ai_trade(ticket: str, pnl: float) -> list[Event]:
    return [PositionOpened(ticket, "AI_AUTOPILOT"), PositionClosed(ticket, pnl, "AI_AUTOPILOT")]


def _two_losses(snap: MachineSnapshot, now: datetime) -> MachineSnapshot:
    snap, _ = _apply(snap, _ai_trade("A", -1.0) + _ai_trade("B", -1.2), now)
    assert snap.state == BotState.SELF_AUDIT
    return snap


def test_market_noise_flow_mini_cooldown_then_forced_third_loss() -> None:
    snap = _on()
    snap, log = _apply(snap, _ai_trade("A", -1.0), T0)
    assert snap.state == BotState.ACTIVE_SCAN and snap.consecutive_ai_losses == 1
    assert [e.to_state for e in log] == [BotState.IN_POSITION, BotState.ACTIVE_SCAN]
    snap, log = _apply(snap, _ai_trade("B", -1.2), T0)
    assert snap.state == BotState.SELF_AUDIT
    assert log[-1].text == (
        "Autopilot masuk SELF AUDIT setelah 2 kerugian AI beruntun; entry baru diblokir"
    )
    assert not can_open_new_position(snap)
    assert should_call_llm(snap, T0) == (True, LlmRole.DEEP_AUDIT_AND_REEVAL)
    snap, _ = _apply(snap, [LlmCalled(LlmRole.DEEP_AUDIT_AND_REEVAL)], T0)
    assert should_call_llm(snap, T0) == (False, None)  # one deep audit per entry

    snap, _ = _apply(snap, [AuditResult(AuditClass.MARKET_NOISE)], T0)
    assert snap.state == BotState.MINI_COOLDOWN and snap.mini_cooldowns_today == 1
    assert snap.until == T0 + timedelta(minutes=20)
    assert status_pill(snap)["label"] == "MINI COOLDOWN · Cek ulang 10:50 WIB"
    assert should_call_llm(snap, T0) == (False, None)
    early, _ = _apply(snap, [CooldownExpired()], T0 + timedelta(minutes=5))
    assert early.state == BotState.MINI_COOLDOWN
    t1 = T0 + timedelta(minutes=20)
    assert CooldownExpired() in due_events(snap, t1)
    snap, _ = _apply(snap, [CooldownExpired()], t1)
    assert snap.state == BotState.ACTIVE_SCAN and snap.consecutive_ai_losses == 2

    snap, log = _apply(snap, _ai_trade("C", -0.5), t1)
    assert snap.state == BotState.COOLDOWN and snap.cooldown_forced
    assert snap.cooldown_kind == "FORCED_LOSS_STREAK"
    assert snap.until == t1 + timedelta(minutes=180)
    assert "3 kerugian AI beruntun" in log[-1].text
    assert status_pill(snap)["label"] == "COOLDOWN · Cek ulang 13:50 WIB (paksa)"
    for ev in (UserOverride("skip_cooldown"), UserReevaluateNow()):
        same, log = _apply(snap, [ev], t1)
        assert same.state == BotState.COOLDOWN and "menolak" in log[-1].text

    t2 = t1 + timedelta(minutes=180)
    snap, _ = _apply(snap, [CooldownExpired()], t2)
    assert snap.state == BotState.RE_EVALUATION
    assert should_call_llm(snap, t2) == (True, LlmRole.DEEP_AUDIT_AND_REEVAL)
    snap, _ = _apply(snap, [ReevalResult(True)], t2)
    assert snap.state == BotState.ACTIVE_SCAN and snap.consecutive_ai_losses == 0
    assert can_open_new_position(snap)


def test_market_noise_daily_cap_and_rollover_reset() -> None:
    snap = _two_losses(_on(), T0)
    snap, _ = _apply(snap, [AuditResult(AuditClass.MARKET_NOISE)], T0)
    t1 = T0 + timedelta(minutes=20)
    snap, _ = _apply(snap, [CooldownExpired()] + _ai_trade("W", 2.0), t1)
    assert snap.consecutive_ai_losses == 0  # a win resets the streak
    snap = _two_losses(snap, t1)
    snap, log = _apply(snap, [AuditResult(AuditClass.MARKET_NOISE)], t1)
    assert snap.state == BotState.COOLDOWN and snap.cooldown_kind == "MARKET_NOISE_CAP"
    assert not snap.cooldown_forced and "kuota mini cooldown" in log[-1].text

    # next WIB day: mini cooldown quota is fresh again
    next_day = datetime(2026, 12, 15, 3, 0, tzinfo=UTC)
    snap, _ = _apply(snap, [UserOverride("skip_cooldown")], t1)
    assert snap.state == BotState.ACTIVE_SCAN
    assert due_events(snap, next_day) == [WibDayRollover("2026-12-15")]
    snap, _ = _apply(snap, [WibDayRollover()], next_day)
    assert snap.wib_day == "2026-12-15" and snap.mini_cooldowns_today == 0
    snap = _two_losses(snap, next_day)
    snap, _ = _apply(snap, [AuditResult(AuditClass.MARKET_NOISE)], next_day)
    assert snap.state == BotState.MINI_COOLDOWN


def test_regime_mismatch_cooldown_until_session_change_then_day_halt() -> None:
    snap = _two_losses(_on(), T0)
    snap, log = _apply(snap, [AuditResult(AuditClass.REGIME_MISMATCH)], T0)
    assert snap.state == BotState.COOLDOWN and snap.cooldown_kind == "REGIME_MISMATCH"
    assert snap.until == T0 + timedelta(minutes=180)  # earlier than London 14:00 WIB
    assert "menghentikan scan" in log[-1].text
    assert should_call_llm(snap, T0) == (False, None)
    assert not can_open_new_position(snap)

    # 13:00 WIB: London opens at 14:00 WIB, sooner than 180 minutes
    late = datetime(2026, 12, 14, 6, 0, tzinfo=UTC)
    near = _two_losses(_on(late), late)
    near, _ = _apply(near, [AuditResult(AuditClass.REGIME_MISMATCH)], late)
    assert near.until == datetime(2026, 12, 14, 7, 0, tzinfo=UTC)
    # 13:50 WIB: session in 10 minutes, the 30-minute floor wins
    edge = datetime(2026, 12, 14, 6, 50, tzinfo=UTC)
    floor = _two_losses(_on(edge), edge)
    floor, _ = _apply(floor, [AuditResult(AuditClass.REGIME_MISMATCH)], edge)
    assert floor.until == edge + timedelta(minutes=30)

    t1 = snap.until
    assert t1 is not None
    snap, _ = _apply(snap, [CooldownExpired(), ReevalResult(False)], t1)
    assert snap.state == BotState.COOLDOWN and snap.reeval_failures == 1
    assert snap.cooldown_kind == "REEVAL_EXTEND" and snap.until == t1 + timedelta(minutes=60)
    t2 = t1 + timedelta(minutes=60)
    snap, log = _apply(snap, [CooldownExpired(), ReevalResult(False)], t2)
    assert snap.state == BotState.DAY_HALTED
    assert "gagal 2 kali" in log[-1].text
    assert status_pill(snap) == {
        "label_id": "DAY_HALTED",
        "label": "DAY HALTED · Lanjut 00:00 WIB",
        "until_wib": "00:00 WIB",
    }
    assert should_call_llm(snap, t2) == (False, None)
    assert entry_block_reason(snap) == "Autopilot memblokir entry baru: status DAY_HALTED"
    nxt = datetime(2026, 12, 14, 17, 0, 1, tzinfo=UTC)  # 00:00:01 WIB next day
    snap, log = _apply(snap, due_events(snap, nxt), nxt)
    assert snap.state == BotState.ACTIVE_SCAN and snap.reeval_failures == 0
    assert log[0].text == "Autopilot membuka hari WIB 2026-12-15 dan kembali memindai"


def test_execution_error_cooldown_and_playbook_correction_expiry() -> None:
    snap = _two_losses(_on(), T0)
    snap, log = _apply(
        snap, [AuditResult(AuditClass.EXECUTION_ERROR, "Jangan entry saat spread > 0.4")], T0
    )
    assert snap.state == BotState.COOLDOWN and snap.cooldown_kind == "EXECUTION_ERROR"
    assert "koreksi playbook" in log[-1].text
    (corr,) = snap.active_playbook_corrections(T0)
    assert corr.text == "Jangan entry saat spread > 0.4"
    assert corr.expires_at == T0 + timedelta(hours=24)
    assert snap.active_playbook_corrections(T0 + timedelta(hours=24)) == ()

    wib_cfg = StateMachineConfig(playbook_expiry="wib_day")
    snap2, _ = _apply(
        _two_losses(_on(), T0), [AuditResult(AuditClass.EXECUTION_ERROR)], T0, wib_cfg
    )
    (c2,) = snap2.playbook_corrections
    assert c2.expires_at == datetime(2026, 12, 14, 17, 0, tzinfo=UTC)
    assert c2.text == "Koreksi eksekusi dari audit AI"
    rolled, _ = _apply(snap2, [WibDayRollover()], datetime(2026, 12, 14, 17, 5, tzinfo=UTC))
    assert rolled.playbook_corrections == ()


def test_manual_trades_are_ignored_by_loss_streak() -> None:
    snap = _on()
    for i in range(3):
        snap, log = _apply(
            snap,
            [PositionOpened(f"M{i}", "MANUAL"), PositionClosed(f"M{i}", -5.0, "manual")],
            T0,
        )
        assert snap.state == BotState.ACTIVE_SCAN and snap.consecutive_ai_losses == 0
    assert log[-1].text == "Autopilot mengabaikan penutupan posisi manual #M2"
    snap, _ = _apply(snap, _ai_trade("A", -1.0) + [PositionClosed("M9", -3.0, "MANUAL")], T0)
    assert snap.consecutive_ai_losses == 1 and snap.state == BotState.ACTIVE_SCAN


def test_waiting_zone_sleep_and_wake_conditions_with_heartbeat() -> None:
    snap = _on()
    snap, _ = _apply(snap, [PlanZoneSet(2000.0, 2002.0), PriceTick(2010.0, atr_m15=2.0)], T0)
    assert snap.state == BotState.WAITING_ZONE and snap.ai_sleeping
    assert status_pill(snap)["label"] == "WAITING ZONE · AI Sleep"
    assert should_call_llm(snap, T0) == (False, None)
    assert can_open_new_position(snap)
    assert due_events(snap, T0 + timedelta(minutes=39)) == []

    t1 = T0 + timedelta(minutes=40)
    assert due_events(snap, t1) == [Heartbeat()]
    snap, log = _apply(snap, [Heartbeat()], t1)
    assert snap.heartbeat_pending and log[-1].text.startswith("Heartbeat membangunkan AI")
    assert should_call_llm(snap, t1) == (True, LlmRole.FAST_SCANNER_AND_GUARD)
    snap, _ = _apply(snap, [LlmCalled(LlmRole.FAST_SCANNER_AND_GUARD)], t1)
    assert should_call_llm(snap, t1) == (False, None)
    assert snap.state == BotState.WAITING_ZONE

    far = snap
    still, _ = _apply(far, [PriceTick(2006.0, atr_m15=2.0)], t1)
    assert still.state == BotState.WAITING_ZONE
    near, log = _apply(far, [PriceTick(2004.5, atr_m15=2.0)], t1)
    assert near.state == BotState.ACTIVE_SCAN and log[-1].text_id == "wake_zone"
    bos, log = _apply(far, [PriceTick(2010.0, atr_m15=2.0, structure_break=True)], t1)
    assert bos.state == BotState.ACTIVE_SCAN and log[-1].text_id == "wake_bos"
    spike, log = _apply(far, [PriceTick(2010.0, atr_m15=2.0, candle_range=4.5)], t1)
    assert spike.state == BotState.ACTIVE_SCAN and log[-1].text_id == "wake_spike"
    flag, _ = _apply(far, [PriceTick(2010.0, atr_m15=2.0, volatility_spike=True)], t1)
    assert flag.state == BotState.ACTIVE_SCAN
    cleared, _ = _apply(far, [PlanZoneSet(None)], t1)
    assert cleared.state == BotState.ACTIVE_SCAN and cleared.zone is None
    # an open AI position keeps the bot IN_POSITION, never asleep
    pos, _ = _apply(far, [PositionOpened("A", "AI_AUTOPILOT"), PriceTick(2010.0, 2.0)], t1)
    assert pos.state == BotState.IN_POSITION
    assert status_pill(pos, ratchet_phase="TICK_RATCHET")["label"] == "IN POSITION · Ratchet Fase 2"


def test_session_open_calls_gameplan_role_once() -> None:
    london = datetime(2026, 12, 14, 7, 5, tzinfo=UTC)  # 14:05 WIB
    snap = _on(london)
    assert should_call_llm(snap, london) == (True, LlmRole.SESSION_GAMEPLAN_AND_FLIP)
    snap, _ = _apply(snap, [LlmCalled(LlmRole.SESSION_GAMEPLAN_AND_FLIP)], london)
    assert snap.session_gameplan_key == "2026-12-14:london"
    assert should_call_llm(snap, london) == (True, LlmRole.FAST_SCANNER_AND_GUARD)
    ny = datetime(2026, 12, 14, 12, 1, tzinfo=UTC)  # 19:01 WIB
    assert should_call_llm(snap, ny) == (True, LlmRole.SESSION_GAMEPLAN_AND_FLIP)


def test_all_models_failed_blocks_entries_with_retry_schedule() -> None:
    snap = _on()
    snap, log = _apply(snap, [AllModelsFailed()], T0)
    assert snap.state == BotState.ACTIVE_SCAN and snap.models_failed
    assert not can_open_new_position(snap)
    assert snap.model_retry_at == T0 + timedelta(seconds=60)
    assert "coba lagi 10:31 WIB" in status_pill(snap)["label"]
    assert should_call_llm(snap, T0 + timedelta(seconds=30)) == (False, None)
    assert should_call_llm(snap, T0 + timedelta(seconds=60))[0]
    t1 = T0 + timedelta(seconds=60)
    snap, _ = _apply(snap, [AllModelsFailed()], t1)
    assert snap.model_retry_at == t1 + timedelta(seconds=120)
    snap, log = _apply(snap, [ModelsRecovered()], t1)
    assert can_open_new_position(snap) and snap.model_retry_attempt == 0
    assert log[-1].text == "Model AI pulih; Autopilot membuka kembali entry"


def test_daily_loss_halt_survives_off_on_toggle_and_rollover() -> None:
    snap = _on()
    snap, _ = _apply(snap, [PositionOpened("A", "AI_AUTOPILOT"), DailyLossHit()], T0)
    assert snap.state == BotState.DAY_HALTED
    snap, _ = _apply(snap, [UserOverride("turn_off")], T0)
    assert snap.state == BotState.OFF and snap.resume_state == BotState.DAY_HALTED
    snap, log = _apply(snap, [UserOverride("turn_on")], T0)
    assert snap.state == BotState.DAY_HALTED and "melanjutkan DAY_HALTED" in log[-1].text
    rolled, _ = _apply(snap, [WibDayRollover("2026-12-15")], T0 + timedelta(days=1))
    assert rolled.state == BotState.IN_POSITION  # an AI ticket is still open


def test_user_skip_and_reevaluate_now_on_regular_cooldown() -> None:
    snap = _two_losses(_on(), T0)
    snap, _ = _apply(snap, [AuditResult(AuditClass.EXECUTION_ERROR)], T0)
    re, log = _apply(snap, [UserReevaluateNow()], T0)
    assert re.state == BotState.RE_EVALUATION and log[-1].text_id == "user_reevaluate"
    skip, _ = _apply(snap, [UserOverride("skip_cooldown")], T0)
    assert skip.state == BotState.ACTIVE_SCAN and skip.consecutive_ai_losses == 0
    halted = _apply(_on(), [DailyLossHit(), UserReevaluateNow()], T0)[0]
    assert halted.state == BotState.DAY_HALTED


def test_snapshot_persistence_roundtrip_and_desk_event() -> None:
    snap = _two_losses(_on(), T0)
    snap, log = _apply(
        snap,
        [
            PlanZoneSet(1990.0, 1985.0),
            AllModelsFailed(),
            AuditResult(AuditClass.EXECUTION_ERROR, "Kurangi chase"),
            PositionOpened("Z", "AI_AUTOPILOT"),
        ],
        T0,
    )
    raw = json.loads(json.dumps(snap.to_dict()))
    restored = MachineSnapshot.from_dict(raw)
    assert restored == snap
    assert restored.zone is not None and restored.zone.low == 1985.0
    assert restored.to_dict() == raw
    ev = log[-1].to_desk_event()
    assert ev["accountId"] == "acc-1" and ev["type"] == "autopilot_state"
    assert ev["at"] == T0.isoformat() and isinstance(ev["text"], str)


def test_off_state_ignores_market_events_and_config_validation() -> None:
    snap = MachineSnapshot.new("acc-1", T0)
    same, log = _apply(snap, [PriceTick(2000.0, 2.0), Heartbeat(), CooldownExpired()], T0)
    assert same == snap and log == []
    assert should_call_llm(snap, T0) == (False, None)
    assert status_pill(snap)["label"] == "OFF · Autopilot nonaktif"
    with pytest.raises(ValueError):
        StateMachineConfig(heartbeat_minutes=10)
    with pytest.raises(ValueError):
        StateMachineConfig(mini_cooldown_minutes=45)
    with pytest.raises(ValueError):
        StateMachineConfig(cooldown_minutes=60)


def test_halt_reset_lifts_day_halt_cooldown_and_pending_resume() -> None:
    halted, _ = _apply(_on(), [DailyLossHit()], T0)
    assert halted.state == BotState.DAY_HALTED
    out, log = _apply(halted, [UserOverride("halt_reset")], T0)
    assert out.state == BotState.ACTIVE_SCAN and out.until is None
    assert log[-1].text_id == "user_halt_reset"

    cooled = _two_losses(_on(), T0)
    assert cooled.state != BotState.ACTIVE_SCAN
    out, _ = _apply(cooled, [UserOverride("halt_reset")], T0)
    assert out.state == BotState.ACTIVE_SCAN and out.consecutive_ai_losses == 0

    off, _ = _apply(halted, [UserOverride("turn_off")], T0)
    assert off.state == BotState.OFF and off.resume_state == BotState.DAY_HALTED
    out, _ = _apply(off, [UserOverride("halt_reset")], T0)
    assert out.state == BotState.OFF and out.resume_state is None
    on, _ = _apply(out, [UserOverride("turn_on")], T0)
    assert on.state == BotState.ACTIVE_SCAN


def test_halt_reset_without_active_halt_only_clears_counters() -> None:
    snap, log = _apply(_on(), [UserOverride("halt_reset")], T0)
    assert snap.state == BotState.ACTIVE_SCAN and log[-1].text_id == "user_halt_reset_noop"


# -- per-instrument loss streak (owner decision 16 Des 2026) ----------------------------------


def _inst_trade(ticket: str, pnl: float, inst: str) -> list[Event]:
    return [
        PositionOpened(ticket, "AI_AUTOPILOT"),
        PositionClosed(ticket, pnl, "AI_AUTOPILOT", inst),
    ]


def test_losses_on_different_instruments_do_not_trigger_self_audit() -> None:
    """15 Des: XAU -3.46 at 16:20 then BTC -0.76 at 23:50 is one loss per instrument."""
    snap = _on()
    snap, _ = _apply(snap, _inst_trade("X1", -3.46, "XAUUSD"), T0)
    snap, _ = _apply(snap, _inst_trade("B1", -0.76, "BTCUSD"), T0 + timedelta(hours=7, minutes=30))
    assert snap.state == BotState.ACTIVE_SCAN
    assert dict(snap.losses_by_instrument) == {"BTCUSD": 1, "XAUUSD": 1}
    assert snap.consecutive_ai_losses == 1 and snap.loss_streak_instrument == "BTCUSD"

    # A BTC win resets only BTC; a second XAU loss then trips SELF_AUDIT for XAU.
    snap, _ = _apply(snap, _inst_trade("B2", 0.80, "BTCUSD"), T0 + timedelta(hours=8))
    assert dict(snap.losses_by_instrument) == {"XAUUSD": 1}
    snap, log = _apply(snap, _inst_trade("X2", -1.10, "XAUUSD"), T0 + timedelta(hours=9))
    assert snap.state == BotState.SELF_AUDIT
    assert snap.consecutive_ai_losses == 2 and snap.loss_streak_instrument == "XAUUSD"
    assert any("2 kerugian AI beruntun di XAUUSD" in e.text for e in log)


def test_forced_cooldown_counts_the_same_instrument_only() -> None:
    snap = _on()
    snap, _ = _apply(snap, _inst_trade("X1", -1.0, "XAUUSD"), T0)
    snap, _ = _apply(snap, _inst_trade("X2", -1.0, "XAUUSD"), T0)
    assert snap.state == BotState.SELF_AUDIT
    snap, _ = _apply(snap, [AuditResult(AuditClass.MARKET_NOISE, "noise")], T0)
    assert snap.state == BotState.MINI_COOLDOWN
    snap, _ = _apply(snap, [CooldownExpired()], snap.until or T0)
    assert snap.state == BotState.ACTIVE_SCAN
    # A BTC loss is the first BTC loss, not the forced third.
    snap, _ = _apply(snap, _inst_trade("B1", -1.0, "BTCUSD"), T0 + timedelta(hours=1))
    assert snap.state == BotState.ACTIVE_SCAN
    snap, _ = _apply(snap, _inst_trade("X3", -1.0, "XAUUSD"), T0 + timedelta(hours=1))
    assert snap.state == BotState.COOLDOWN and snap.cooldown_forced


def test_instrument_streaks_persist_and_reset_together() -> None:
    snap = _on()
    snap, _ = _apply(snap, _inst_trade("X1", -1.0, "XAUUSD"), T0)
    snap, _ = _apply(snap, _inst_trade("B1", -1.0, "BTCUSD"), T0)
    back = MachineSnapshot.from_dict(json.loads(json.dumps(snap.to_dict())))
    assert back.losses_by_instrument == snap.losses_by_instrument
    assert back.loss_streak_instrument == "BTCUSD"
    # Snapshots saved before this change load with no per-instrument streaks.
    old = snap.to_dict()
    old.pop("lossesByInstrument")
    old.pop("lossStreakInstrument")
    assert MachineSnapshot.from_dict(old).losses_by_instrument == ()
    rolled, _ = _apply(snap, [WibDayRollover("2026-12-15")], T0 + timedelta(days=1))
    assert rolled.losses_by_instrument == () and rolled.consecutive_ai_losses == 0
