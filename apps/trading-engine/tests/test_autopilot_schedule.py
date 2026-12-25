"""Tests for Always-On AI Autopilot scheduled active hours (auto-start/auto-stop)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app.bot.autopilot_schedule import evaluate_schedule_window
from app.config import Settings
from app.domain import TickSnapshot
from app.ledger.store import TradingStore
from app.main import create_app
from app.runtime import TradingRuntime
from app.schemas.trading import (
    TradingAutopilotConfig,
    TradingAutopilotUpdateRequest,
    TradingOpenPositionRequest,
)


def _settings(tmp_path: Path, *, instrument: str = "XAUUSD") -> Settings:
    return Settings(
        env="test",
        log_level="INFO",
        http_host="127.0.0.1",
        http_port=8091,
        data_dir=tmp_path,
        instrument=instrument,
        exness_discovery_base_url="https://api.example.com",
        exness_api_key="",
        exness_api_secret="",
        exness_account_id="",
        egress_proxy_url="",
        hermes_base_url="",
        hermes_api_key="",
        hermes_model="",
    )


def _tick(bid: str = "3500.00", ask: str = "3500.20") -> TickSnapshot:
    now = datetime.now(UTC)
    return TickSnapshot(
        instrument="XAUUSD",
        bid=Decimal(bid),
        ask=Decimal(ask),
        point_digits=2,
        source_timestamp=now,
        observed_at=now,
        source="exness_ws",
    )


def test_evaluate_schedule_window_same_day_overnight_and_timezones():
    wib = ZoneInfo("Asia/Jakarta")
    wita = ZoneInfo("Asia/Makassar")

    # 1. Same-day 08:00-22:00 WIB on Monday 2026-12-07: start inclusive, end exclusive
    before = datetime(2026, 12, 7, 7, 59, tzinfo=wib)
    at_start = datetime(2026, 12, 7, 8, 0, tzinfo=wib)
    mid_day = datetime(2026, 12, 7, 15, 30, tzinfo=wib)
    at_end = datetime(2026, 12, 7, 22, 0, tzinfo=wib)

    snap_before = evaluate_schedule_window(
        start_time="08:00",
        end_time="22:00",
        days=[0],
        timezone_name="Asia/Jakarta",
        now=before,
    )
    assert not snap_before.in_window
    assert snap_before.window_key is None
    assert snap_before.next_start_at == at_start.astimezone(UTC)
    assert snap_before.next_stop_at == at_end.astimezone(UTC)

    snap_start = evaluate_schedule_window(
        start_time="08:00",
        end_time="22:00",
        days=[0],
        timezone_name="Asia/Jakarta",
        now=at_start,
    )
    assert snap_start.in_window
    assert snap_start.window_key == at_start.astimezone(UTC).isoformat()
    assert snap_start.next_stop_at == at_end.astimezone(UTC)

    snap_mid = evaluate_schedule_window(
        start_time="08:00",
        end_time="22:00",
        days=[0],
        timezone_name="Asia/Jakarta",
        now=mid_day,
    )
    assert snap_mid.in_window
    assert snap_mid.window_key == snap_start.window_key

    snap_end = evaluate_schedule_window(
        start_time="08:00",
        end_time="22:00",
        days=[0],
        timezone_name="Asia/Jakarta",
        now=at_end,
    )
    assert not snap_end.in_window
    assert snap_end.next_start_at == (at_start + timedelta(days=7)).astimezone(UTC)

    # 2. Overnight 14:00-02:00 WIB on Mon-Fri ([0,1,2,3,4]):
    # Saturday 01:00 WIB belongs to Friday's session -> IN WINDOW
    sat_early = datetime(2026, 12, 12, 1, 0, tzinfo=wib)  # weekday() == 5 (Saturday)
    snap_sat_early = evaluate_schedule_window(
        start_time="14:00",
        end_time="02:00",
        days=[0, 1, 2, 3, 4],
        timezone_name="Asia/Jakarta",
        now=sat_early,
    )
    assert snap_sat_early.in_window
    assert snap_sat_early.window_start == datetime(2026, 12, 11, 14, 0, tzinfo=wib).astimezone(UTC)
    assert snap_sat_early.next_stop_at == datetime(2026, 12, 12, 2, 0, tzinfo=wib).astimezone(UTC)

    # Monday 01:00 WIB belongs to Sunday (day 6 not enabled) -> NOT in window
    mon_early = datetime(2026, 12, 7, 1, 0, tzinfo=wib)
    snap_mon_early = evaluate_schedule_window(
        start_time="14:00",
        end_time="02:00",
        days=[0, 1, 2, 3, 4],
        timezone_name="Asia/Jakarta",
        now=mon_early,
    )
    assert not snap_mon_early.in_window
    assert snap_mon_early.next_start_at == datetime(2026, 12, 7, 14, 0, tzinfo=wib).astimezone(UTC)

    # 3. Timezone conversion check: 08:30 WITA (UTC+8) = 07:30 WIB (UTC+7)
    t_0830_wita = datetime(2026, 12, 7, 8, 30, tzinfo=wita)
    snap_wita = evaluate_schedule_window(
        start_time="08:00",
        end_time="12:00",
        days=[0],
        timezone_name="Asia/Makassar",
        now=t_0830_wita,
    )
    assert snap_wita.in_window
    assert snap_wita.timezone_label == "WITA"


def test_schedule_schema_validation_rejects_invalid_inputs():
    with pytest.raises(ValueError, match="must differ"):
        TradingAutopilotConfig(
            scheduleEnabled=True,
            scheduleStartTime="09:00",
            scheduleEndTime="09:00",
        )
    with pytest.raises(ValueError, match="HH:MM"):
        TradingAutopilotConfig(scheduleStartTime="25:00")
    with pytest.raises(ValueError, match="Invalid schedule day"):
        TradingAutopilotConfig(scheduleDays=[7])
    with pytest.raises(ValueError, match="Unsupported timezone"):
        TradingAutopilotConfig(scheduleTimezone="Mars/Olympus")
    with pytest.raises(ValueError, match="at least one active weekday"):
        TradingAutopilotUpdateRequest(scheduleEnabled=True, scheduleDays=[])


@pytest.mark.asyncio
async def test_schedule_auto_start_stop_wind_down_and_manual_overrides(tmp_path: Path):
    wib = ZoneInfo("Asia/Jakarta")
    t_before = datetime(2026, 12, 7, 7, 50, tzinfo=wib)
    t_in_1 = datetime(2026, 12, 7, 8, 10, tzinfo=wib)
    t_in_2 = datetime(2026, 12, 7, 10, 0, tzinfo=wib)
    t_after_1 = datetime(2026, 12, 7, 22, 5, tzinfo=wib)
    t_next_day_in = datetime(2026, 12, 8, 8, 5, tzinfo=wib)

    settings = _settings(tmp_path)
    app = create_app(settings, auto_connect_exness=False)
    rt = app.state.runtime
    rt.store.update_risk_limits(
        rt.store.get_risk_limits().model_copy(update={"max_daily_loss_usd": "20.00"})
    )
    await rt.market_data.publish_tick(_tick("3500.00", "3500.20"))

    rt.store.update_autopilot_config(
        TradingAutopilotUpdateRequest(
            scheduleEnabled=True,
            scheduleStartTime="08:00",
            scheduleEndTime="22:00",
            scheduleDays=[0, 1, 2, 3, 4, 5, 6],
            scheduleTimezone="Asia/Jakarta",
        )
    )

    # 1. Outside window -> stays off
    assert not await rt.autopilot.evaluate_schedule(now=t_before)
    assert not rt.store.get_autopilot_config().enabled

    # 2. Enters window -> auto-starts!
    assert await rt.autopilot.evaluate_schedule(now=t_in_1)
    assert rt.store.get_autopilot_config().enabled
    st_in = rt.autopilot.get_state(now=t_in_1)
    assert st_in.phase == "active"
    assert st_in.schedule_active_now

    # 3. Exits window while flat -> auto-stops cleanly
    assert await rt.autopilot.evaluate_schedule(now=t_after_1)
    assert not rt.store.get_autopilot_config().enabled
    assert rt.autopilot.get_state(now=t_after_1).phase == "off"

    # 4. Exits window while position is open -> enters winding_down (schedule_off),
    # resumes active if re-entering window, then winds down and completes when flat
    assert await rt.autopilot.evaluate_schedule(now=t_in_1)
    d, ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="XAUUSD",
            side="buy",
            volume="0.01",
            stopLoss="3495.00",
            takeProfit="3510.00",
        ),
        source="autopilot",
    )
    assert d.allowed and ack is not None and ack.position_id is not None

    assert await rt.autopilot.evaluate_schedule(now=t_after_1)
    st_wd = rt.autopilot.get_state(now=t_after_1)
    assert st_wd.phase == "winding_down"
    assert st_wd.wind_down_reason == "schedule_off"

    # If window is active again while winding down for schedule_off -> resumes active!
    assert await rt.autopilot.evaluate_schedule(now=t_next_day_in)
    st_resumed = rt.autopilot.get_state(now=t_next_day_in)
    assert st_resumed.phase == "active"
    assert st_resumed.wind_down_reason is None

    # Exit window again -> winding_down(schedule_off), then close position -> completes to off
    assert await rt.autopilot.evaluate_schedule(now=t_after_1)
    await rt.close_position_guarded(
        ack.position_id, quote=_tick("3501.00", "3501.20"), source="manual"
    )
    assert not await rt.autopilot._evaluate_lifecycle_transitions(
        _tick("3501.00", "3501.20"), []
    )
    assert not rt.store.get_autopilot_config().enabled

    # 5. Manual OFF inside window suppresses restart until next window (persisted across reload)
    assert await rt.autopilot.evaluate_schedule(now=t_in_1)
    assert rt.store.get_autopilot_config().enabled
    await rt.autopilot.stop(reason="user_off", now=t_in_1)
    assert not rt.store.get_autopilot_config().enabled
    assert rt.autopilot.get_state(now=t_in_2).schedule_paused_until_next_window

    # Still suppressed on subsequent evaluation & across fresh TradingStore reload
    assert not await rt.autopilot.evaluate_schedule(now=t_in_2)
    reloaded = TradingStore(settings.data_dir / "trading.db")
    suppressed, _ = reloaded.get_autopilot_schedule_runtime()
    assert suppressed is not None

    # Exits window -> clears suppression; enters next day's window -> auto-starts!
    assert not await rt.autopilot.evaluate_schedule(now=t_after_1)
    assert await rt.autopilot.evaluate_schedule(now=t_next_day_in)
    assert rt.store.get_autopilot_config().enabled

    # 6. Manual ON outside window sets override_outside=True so scheduler does not auto-stop it,
    # until next window starts & later ends
    await rt.autopilot.stop(reason="user_off", now=t_next_day_in)
    assert not await rt.autopilot.evaluate_schedule(now=t_after_1)
    await rt.autopilot.start(reason="manual_start", now=t_after_1)
    assert rt.store.get_autopilot_config().enabled
    assert not await rt.autopilot.evaluate_schedule(now=t_after_1)
    assert rt.store.get_autopilot_config().enabled

    # Entering next window clears override_outside
    next_day_after = datetime(2026, 12, 8, 22, 5, tzinfo=wib)
    assert not await rt.autopilot.evaluate_schedule(now=t_next_day_in)
    assert await rt.autopilot.evaluate_schedule(now=next_day_after)
    assert not rt.store.get_autopilot_config().enabled


@pytest.mark.asyncio
async def test_schedule_safety_gates_and_api_roundtrip(tmp_path: Path):
    wib = ZoneInfo("Asia/Jakarta")
    t_in = datetime(2026, 12, 7, 10, 0, tzinfo=wib)
    app = create_app(_settings(tmp_path), auto_connect_exness=False)
    rt = app.state.runtime
    await rt.market_data.publish_tick(_tick("3500.00", "3500.20"))

    rt.store.update_autopilot_config(
        TradingAutopilotUpdateRequest(
            scheduleEnabled=True,
            scheduleStartTime="08:00",
            scheduleEndTime="22:00",
            scheduleDays=[0, 1, 2, 3, 4, 5, 6],
            scheduleTimezone="Asia/Jakarta",
        )
    )

    # 1. Kill switch blocks auto-start
    rt.kill_switch.trip(by="test", reason="emergency")
    assert not await rt.autopilot.evaluate_schedule(now=t_in)
    assert not rt.store.get_autopilot_config().enabled
    rt.kill_switch.clear(by="test")

    # 2. Daily loss limit reached -> auto-start deferred & suppressed for same window
    await rt.autopilot.evaluate_schedule(now=t_in)
    assert rt.store.get_autopilot_config().enabled
    d, ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="XAUUSD",
            side="buy",
            volume="0.01",
            stopLoss="3498.50",
            takeProfit="3503.50",
        ),
        source="autopilot",
    )
    assert d.allowed and ack is not None and ack.position_id is not None
    await rt.close_position_guarded(
        ack.position_id, quote=_tick("3497.50", "3497.70"), source="manual"
    )
    await rt.autopilot._evaluate_lifecycle_transitions(_tick("3497.50", "3497.70"), [])
    assert not rt.store.get_autopilot_config().enabled
    assert not await rt.autopilot.evaluate_schedule(now=t_in)

    # 3. Switching to real mode turns schedule_enabled off (requires explicit re-enable)
    rt.store.set_autopilot_schedule_enabled(True, reason="test_enable")
    rt.real = SimpleNamespace(rest=SimpleNamespace(access_point="ap-mock"))  # type: ignore[assignment]
    rt.settings = replace(
        rt.settings,
        exness_api_key=f"key-{tmp_path.name}",
        exness_api_secret=f"val-{tmp_path.name}",
        exness_account_id="123",
    )
    rt.set_mode("real")
    assert not rt.store.get_autopilot_config().schedule_enabled

    # 4. HTTP API round-trip & validation errors
    with TestClient(create_app(_settings(tmp_path / "api"), auto_connect_exness=False)) as client:
        res_ok = client.put(
            "/v1/trading/autopilot/config",
            json={
                "scheduleEnabled": True,
                "scheduleStartTime": "14:00",
                "scheduleEndTime": "02:00",
                "scheduleDays": [4, 0, 2],
                "scheduleTimezone": "Asia/Makassar",
            },
        )
        assert res_ok.status_code == 200
        body = res_ok.json()
        assert body["config"]["scheduleEnabled"] is True
        assert body["config"]["scheduleStartTime"] == "14:00"
        assert body["config"]["scheduleEndTime"] == "02:00"
        assert body["config"]["scheduleDays"] == [0, 2, 4]
        assert body["config"]["scheduleTimezone"] == "Asia/Makassar"

        res_state = client.get("/v1/trading/autopilot/state")
        assert res_state.status_code == 200
        assert "scheduleActiveNow" in res_state.json()

        res_bad = client.put(
            "/v1/trading/autopilot/config",
            json={
                "scheduleEnabled": True,
                "scheduleStartTime": "09:00",
                "scheduleEndTime": "09:00",
            },
        )
        assert res_bad.status_code == 422


@pytest.mark.asyncio
async def test_schedule_emits_wa_notifications_but_manual_does_not(tmp_path: Path) -> None:
    rt = TradingRuntime(_settings(tmp_path))
    await rt.market_data.publish_tick(_tick())

    captured: list[dict[str, object]] = []
    orig_emit = rt.notifier.emit

    def _capture(payload: dict[str, object], *, dedupe_key: str | None = None) -> None:
        captured.append(dict(payload))
        orig_emit(payload, dedupe_key=dedupe_key)

    rt.notifier.emit = _capture  # type: ignore[method-assign]

    rt.store.update_autopilot_config(
        TradingAutopilotUpdateRequest(
            scheduleEnabled=True,
            scheduleStartTime="08:00",
            scheduleEndTime="22:00",
            scheduleDays=[0, 1, 2, 3, 4, 5, 6],
            scheduleTimezone="Asia/Jakarta",
        )
    )

    # 1. Manual start & manual stop (flat) -> ZERO autopilot_schedule notifications
    t_out = datetime(2026, 6, 1, 0, 30, tzinfo=UTC)  # 07:30 WIB
    await rt.autopilot.start(now=t_out)
    await rt.autopilot.stop(reason="user_off", now=t_out)
    assert [e for e in captured if e.get("event") == "autopilot_schedule"] == []

    # 2. Manual start + open pos + manual stop + wind-down complete -> ZERO schedule alerts
    await rt.autopilot.start(now=t_out)
    dec, ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="XAUUSD",
            side="buy",
            volume="0.01",
            stopLoss="3498.50",
            takeProfit="3503.50",
        ),
        source="manual",
    )
    assert dec.allowed and ack is not None and ack.position_id is not None
    await rt.autopilot.stop(reason="user_off", now=t_out)
    await rt.close_position_guarded(ack.position_id, quote=_tick(), source="manual")
    await rt.autopilot._evaluate_lifecycle_transitions(_tick(), [])
    assert [e for e in captured if e.get("event") == "autopilot_schedule"] == []

    # 3. Scheduled start -> emits autopilot_schedule (started)
    t_in = datetime(2026, 6, 1, 1, 5, tzinfo=UTC)  # 08:05 WIB
    assert await rt.autopilot.evaluate_schedule(now=t_in)
    sched_events = [e for e in captured if e.get("event") == "autopilot_schedule"]
    assert len(sched_events) == 1
    assert sched_events[0]["changeKind"] == "started"
    assert sched_events[0]["scheduleWindow"] == "08:00-22:00 WIB"

    # 4. Scheduled stop when flat -> emits autopilot_schedule (stopped)
    t_end = datetime(2026, 6, 1, 15, 5, tzinfo=UTC)  # 22:05 WIB
    assert await rt.autopilot.evaluate_schedule(now=t_end)
    sched_events = [e for e in captured if e.get("event") == "autopilot_schedule"]
    assert len(sched_events) == 2
    assert sched_events[1]["changeKind"] == "stopped"

    # 5. Next day scheduled start + open pos + winding_down + wind-down complete (stopped)
    t_day2_in = datetime(2026, 6, 2, 1, 5, tzinfo=UTC)  # 08:05 WIB
    assert await rt.autopilot.evaluate_schedule(now=t_day2_in)
    dec2, ack2 = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="XAUUSD",
            side="buy",
            volume="0.01",
            stopLoss="3498.50",
            takeProfit="3503.50",
        ),
        source="autopilot",
    )
    assert dec2.allowed and ack2 is not None and ack2.position_id is not None

    t_day2_end = datetime(2026, 6, 2, 15, 5, tzinfo=UTC)  # 22:05 WIB
    assert await rt.autopilot.evaluate_schedule(now=t_day2_end)
    sched_events = [e for e in captured if e.get("event") == "autopilot_schedule"]
    assert [e["changeKind"] for e in sched_events] == [
        "started",
        "stopped",
        "started",
        "winding_down",
    ]
    assert sched_events[-1]["openPositions"] == 1

    # Re-entering next window while still winding_down -> emits resumed
    t_day3_in = datetime(2026, 6, 3, 1, 5, tzinfo=UTC)  # 08:05 WIB
    assert await rt.autopilot.evaluate_schedule(now=t_day3_in)
    sched_events = [e for e in captured if e.get("event") == "autopilot_schedule"]
    assert sched_events[-1]["changeKind"] == "resumed"

    # Leave window again -> winding_down, then close position -> wind-down complete emits stopped
    t_day3_end = datetime(2026, 6, 3, 15, 5, tzinfo=UTC)  # 22:05 WIB
    assert await rt.autopilot.evaluate_schedule(now=t_day3_end)
    await rt.close_position_guarded(ack2.position_id, quote=_tick(), source="manual")
    await rt.autopilot._evaluate_lifecycle_transitions(_tick(), [])
    sched_events = [e for e in captured if e.get("event") == "autopilot_schedule"]
    assert [e["changeKind"] for e in sched_events] == [
        "started",
        "stopped",
        "started",
        "winding_down",
        "resumed",
        "winding_down",
        "stopped",
    ]

