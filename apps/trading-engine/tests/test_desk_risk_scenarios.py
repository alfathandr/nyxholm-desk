"""Risk desk scenarios on the demo simulator: 03:16 WIB reversal, audit flow, Big Runner, L2.

Every order goes to the demo simulator; no live broker is involved.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from app.bot.desk import _BarCache
from app.bot.state_machine import BotState, LlmRole
from app.config import Settings
from app.domain import TickSnapshot
from app.runtime import TradingRuntime
from app.schemas.trading import TradingAutopilotUpdateRequest, TradingOpenPositionRequest
from tests.pg import db_url
from tests.sim_broker import SimRuntime, TradingDemoProfileUpdate


def _settings(tmp_path: Path) -> Settings:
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
        gateway_ai_bridge_url="",
    )


def _tick(bid: str, spread: str = "0.20", at: datetime | None = None) -> TickSnapshot:
    now = at or datetime.now(UTC)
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


def _runtime(tmp_path: Path, **limits: Any) -> TradingRuntime:
    rt = SimRuntime(_settings(tmp_path))
    rt.demo.update_profile(
        TradingDemoProfileUpdate(
            initialBalance="100.00", accountType="standard", leverage=2000, swapFree=True
        )
    )
    update = {
        "max_open_positions": 3,
        "max_total_lots": "0.03",
        "max_daily_loss_usd": "20.00",
        "ratchet_profile": "USD",  # money curve scenarios; R has its own tests
    }
    update.update(limits)
    rt.store.update_risk_limits(rt.store.get_risk_limits().model_copy(update=update))
    return rt


def _capture_events(rt: TradingRuntime) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    orig = rt.notifier.emit

    def emit(payload: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        events.append(dict(payload))
        return orig(payload, *args, **kwargs)

    rt.notifier.emit = emit  # type: ignore[method-assign]
    return events


async def _open(rt: TradingRuntime, *, side: str, sl: str, source: str = "autopilot") -> str:
    decision, ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(instrument="XAUUSD", side=side, volume="0.01", stopLoss=sl),
        source=source,
    )
    assert decision.allowed, decision.reasons
    assert ack is not None and ack.position_id is not None
    return ack.position_id


async def _position(rt: TradingRuntime, pid: str) -> Any | None:
    positions = await rt.demo.list_positions(rt.market_data.latest_tick)
    return next((p for p in positions if p.id == pid), None)


async def _sl(rt: TradingRuntime, pid: str) -> Decimal:
    pos = await _position(rt, pid)
    assert pos is not None
    return Decimal(pos.stop_loss or "0")


async def _balance(rt: TradingRuntime) -> Decimal:
    acct = await rt.demo.get_account(rt.market_data.latest_tick)
    return Decimal(acct.balance)


# ------------------------------------------------------------------------------------------------
# (a) 03:16 WIB: profit rises then reverses; SL+ must already be raised before the reversal
# ------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_0316_wib_buy_sl_plus_raised_before_reversal_closes_in_profit(tmp_path: Path):
    rt = _runtime(tmp_path)
    events = _capture_events(rt)
    await rt.market_data.publish_tick(_tick("3500.00"))
    await rt.autopilot.start()
    pid = await _open(rt, side="buy", sl="3498.20")  # entry 3500.20, 1R = $2.00
    start_balance = await _balance(rt)

    # Profit climbs to +$5.00 (peak). Every step raises the SL+ while price is still rising.
    sls: list[Decimal] = []
    for bid in ("3501.00", "3502.20", "3503.20", "3504.20", "3505.20"):
        await rt.market_data.publish_tick(_tick(bid))
        sls.append(await _sl(rt, pid))
    assert sls == sorted(sls)
    peak_sl = sls[-1]
    assert peak_sl == Decimal("3503.65")  # $5 step locks $3.25 over true BE 3500.40
    assert peak_sl > Decimal("3500.40")  # already in profit before the reversal starts

    # Reversal: price falls through the SL+. The SL never moves down on the way.
    await rt.market_data.publish_tick(_tick("3504.40"))
    assert await _sl(rt, pid) == peak_sl
    await rt.market_data.publish_tick(_tick("3503.40"))  # below SL+ 3503.65: closed by SL+
    assert await _position(rt, pid) is None
    assert await _balance(rt) > start_balance  # the reversal closed in profit

    ratchets = [e for e in events if e.get("event") == "ratchet"]
    assert ratchets and all(e["category"] == "ratchet" for e in ratchets)
    assert all(e["severity"] in ("info", "warning") for e in ratchets)
    assert all("\u2014" not in e["reason"] and "\u2013" not in e["reason"] for e in ratchets)


@pytest.mark.asyncio
async def test_0316_wib_sell_sl_plus_lowered_before_reversal_closes_in_profit(tmp_path: Path):
    rt = _runtime(tmp_path)
    await rt.market_data.publish_tick(_tick("3500.00"))
    await rt.autopilot.start()
    pid = await _open(rt, side="sell", sl="3502.00")  # entry 3500.00 (bid), 1R = $2.00
    start_balance = await _balance(rt)

    sls: list[Decimal] = []
    for bid in ("3499.00", "3497.80", "3496.80", "3495.80", "3494.80"):
        await rt.market_data.publish_tick(_tick(bid))
        sls.append(await _sl(rt, pid))
    # SELL: the SL only moves DOWN (toward more locked profit), never up.
    assert sls == sorted(sls, reverse=True)
    peak_sl = sls[-1]
    # True BE for the sell = 3500.00 - spread 0.20 = 3499.80; $5 peak locks $3.25 below it.
    assert peak_sl == Decimal("3496.55")
    assert peak_sl < Decimal("3499.80")

    await rt.market_data.publish_tick(_tick("3495.60"))  # pullback: SL holds
    assert await _sl(rt, pid) == peak_sl
    await rt.market_data.publish_tick(_tick("3496.50"))  # ask 3496.70 >= SL+: closed by SL+
    assert await _position(rt, pid) is None
    assert await _balance(rt) > start_balance


@pytest.mark.asyncio
async def test_peak_seen_while_tick_lock_busy_is_not_lost(tmp_path: Path):
    """A spike that arrives while a ratchet pass awaits the broker still sets the peak."""
    rt = _runtime(tmp_path)
    await rt.market_data.publish_tick(_tick("3500.00"))
    await rt.autopilot.start()
    desk = rt.autopilot.desk
    pid = await _open(rt, side="buy", sl="3498.20")
    await rt.market_data.publish_tick(_tick("3502.20"))  # 1R: first SL+ and peak memory
    assert await _sl(rt, pid) == Decimal("3501.40")

    # Spike to +$5 while the tick lock is held: the tick handler drops it but tracks the peak.
    async with rt.autopilot._tick_lock:
        await rt.market_data.publish_tick(_tick("3505.20"))
    state = desk._ratchet_state(pid)
    assert state.peak_floating_money == pytest.approx(5.0)
    assert await _sl(rt, pid) == Decimal("3501.40")  # broker untouched while locked

    # Price already pulled back: the next pass still locks from the +$5 peak (clamped to the
    # live price minus the minimum stop distance), not from the +$3 tick it sees now.
    await rt.market_data.publish_tick(_tick("3503.80"))
    sl_after = await _sl(rt, pid)
    assert sl_after > Decimal("3502.30")  # more than the +$3 step would lock
    assert sl_after <= Decimal("3503.65")


@pytest.mark.asyncio
async def test_ai_position_bound_late_is_ratcheted_after_origin_recheck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """An AI position first seen as EXTERNAL (origin row not bound yet) gets the ratchet."""
    monkeypatch.setattr("app.bot.desk.ORIGIN_RECHECK_SECONDS", 0.0)
    rt = _runtime(tmp_path)
    await rt.market_data.publish_tick(_tick("3500.00"))
    await rt.autopilot.start()
    pid = await _open(rt, side="buy", sl="3498.20")
    # Simulate the race: the registry did not know the position when the desk first saw it.
    with rt.store.transaction() as conn:
        conn.execute("DELETE FROM position_origins WHERE position_id = ?", (pid,))
    rt.autopilot.desk._open_ids.clear()
    positions = await rt.demo.list_positions(rt.market_data.latest_tick)
    pos = next(p for p in positions if p.id == pid)
    pos = pos.model_copy(update={"comment": None})
    rt.autopilot.desk.observe_positions([pos])
    assert rt.autopilot.desk._open_ids[pid] == "EXTERNAL"

    rt.origins.register(pid, "AI_AUTOPILOT")  # the origin row is bound a moment later
    await rt.market_data.publish_tick(_tick("3502.20"))
    assert rt.autopilot.desk._open_ids[pid] == "AI_AUTOPILOT"
    assert await _sl(rt, pid) == Decimal("3501.40")


# ------------------------------------------------------------------------------------------------
# (b) two AI losses -> audit -> cooldown -> re-evaluation
# ------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_two_ai_losses_audit_cooldown_then_reevaluation_resumes_scan(tmp_path: Path):
    from app.accounts import AccountCredentials

    rt = _runtime(tmp_path)
    rt.active_credentials = AccountCredentials(
        source="gateway",
        account_id="12345678",
        api_key="k",
        api_secret="s",  # noqa: S106 - placeholder, never used for a request
        discovery_base_url="",
        gateway_account_id="gw-acc-1",
    )
    events = _capture_events(rt)
    await rt.market_data.publish_tick(_tick("3500.00"))
    await rt.autopilot.start(TradingAutopilotUpdateRequest(fastProfitGuard=False))
    desk = rt.autopilot.desk

    for _ in range(2):
        await rt.market_data.publish_tick(_tick("3500.00"))
        pid = await _open(rt, side="buy", sl="3498.20")
        await rt.market_data.publish_tick(_tick("3499.40"))
        await rt.close_position_guarded(pid, quote=rt.market_data.latest_tick)
        await rt.autopilot.sync_trade_journal()

    assert desk.snapshot().state == BotState.SELF_AUDIT
    assert desk.snapshot().consecutive_ai_losses == 2

    replies = iter(
        [
            {"classification": "REGIME_MISMATCH", "reasoning": "Rezim range, setup tren gagal."},
            {"healthy": True, "reasoning": "Choppiness turun ke 41, tren M15 kembali jelas."},
        ]
    )
    prompts: list[str] = []

    async def deep_ai(sys_prompt: str, _usr: str) -> tuple[str, str]:
        prompts.append(sys_prompt)
        return "mock", json.dumps(next(replies))

    rt.autopilot.set_decision_fn(deep_ai)
    now = datetime.now(UTC)
    assert await desk.run_deep_task(rt.autopilot._invoke_ai_detailed, now) == "REGIME_MISMATCH"
    snap = desk.snapshot()
    assert snap.state == BotState.COOLDOWN and snap.until is not None
    assert desk.llm_gate(now) == (False, None)
    assert desk.entry_block_reason() is not None

    # Cooldown expires: the machine moves to RE_EVALUATION and asks for the deep role.
    after = snap.until + timedelta(seconds=1)
    snap = desk.pump(after)
    assert snap.state == BotState.RE_EVALUATION
    assert desk.llm_gate(after) == (True, LlmRole.DEEP_AUDIT_AND_REEVAL)
    assert await desk.run_deep_task(rt.autopilot._invoke_ai_detailed, after) == "healthy"
    snap = desk.snapshot()
    assert snap.state == BotState.ACTIVE_SCAN
    assert desk.entry_block_reason() is None
    assert len(prompts) == 2

    flow = [e["event"] for e in events if e.get("category") == "audit_cooldown"]
    for name in (
        "audit_started",
        "cooldown_started",
        "reevaluation_started",
        "reevaluation_passed",
    ):
        assert name in flow
    for e in events:
        if e.get("category") == "audit_cooldown":
            assert e["accountId"] == "gw-acc-1"  # gateway account id, not the origin key
            assert e["severity"] in ("info", "warning", "critical")


@pytest.mark.asyncio
async def test_recent_ai_trades_are_isolated_per_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The self audit of account B never reads the losing trades of account A."""
    rt = _runtime(tmp_path)
    desk = rt.autopilot.desk
    monkeypatch.setattr(desk, "account_id", lambda: "acct-a")
    desk._recent_ai_trades.append({"positionId": "A-1", "pnlUsd": -1.0})
    desk._recent_ai_trades.append({"positionId": "A-2", "pnlUsd": -2.0})
    assert [t["positionId"] for t in desk._failed_ai_trades(2)] == ["A-1", "A-2"]

    monkeypatch.setattr(desk, "account_id", lambda: "acct-b")
    assert list(desk._recent_ai_trades) == []
    assert all(t.get("positionId") not in ("A-1", "A-2") for t in desk._failed_ai_trades(2))


# ------------------------------------------------------------------------------------------------
# (c) Big Runner
# ------------------------------------------------------------------------------------------------


def _inject_bars(rt: TradingRuntime, tick: TickSnapshot, **flags: Any) -> None:
    bucket = (int(tick.source_timestamp.timestamp()) // 900) * 900
    rt.autopilot.desk._bars["XAUUSD"] = _BarCache(bucket=bucket, atr_m15=2.0, **flags)


@pytest.mark.asyncio
async def test_big_runner_anchors_sl_behind_swing_then_closes_on_reversal(tmp_path: Path):
    rt = _runtime(tmp_path)
    events = _capture_events(rt)
    await rt.market_data.publish_tick(_tick("3500.00"))
    await rt.autopilot.start()
    pid = await _open(rt, side="buy", sl="3498.20")  # risk $2.00 -> Big Runner at 4R = $8
    start_balance = await _balance(rt)

    for bid in ("3502.20", "3505.20"):
        await rt.market_data.publish_tick(_tick(bid))
    assert await _sl(rt, pid) == Decimal("3503.65")

    # +$8.80 floating = 4.4R: Big Runner. Confirmed M15 swing low at 3507.00.
    t = _tick("3509.00")
    _inject_bars(rt, t, swing_lows=(3505.0, 3507.0), swing_highs=(3510.0,))
    await rt.market_data.publish_tick(t)
    runner_sl = await _sl(rt, pid)
    assert runner_sl > Decimal("3503.65")
    assert runner_sl <= Decimal("3506.80")  # behind the swing, minus spread
    state = rt.autopilot.desk._ratchet_state(pid)
    assert state.phase.value == "BIG_RUNNER" and state.runner_floor_money is not None
    big = [
        e
        for e in events
        if e.get("event") == "ratchet" and e.get("ratchetPhase") == "BIG_RUNNER"
    ]
    assert big and big[0]["severity"] == "warning"
    assert "Runner besar aktif" in big[0]["reason"]
    assert rt.autopilot.desk.status_pill() is not None

    # Pullback that keeps the swing intact: SL holds, position stays open.
    t = _tick("3508.40")
    _inject_bars(rt, t, swing_lows=(3505.0, 3507.0))
    await rt.market_data.publish_tick(t)
    assert await _sl(rt, pid) == runner_sl
    assert await _position(rt, pid) is not None

    # Confirmed bearish reversal on M15: the Python Ratchet closes the runner in full.
    t = _tick("3508.20")
    _inject_bars(rt, t, swing_lows=(3505.0, 3507.0), bear_reversal=True)
    await rt.market_data.publish_tick(t)
    assert await _position(rt, pid) is None
    assert await _balance(rt) > start_balance + Decimal("7")
    closed = [e for e in events if e.get("event") == "ratchet_runner_closed"]
    assert closed and closed[0]["category"] == "ratchet"


# ------------------------------------------------------------------------------------------------
# (d) Pyramiding Layer-2: Risk_L2 <= LockedProfit_L1
# ------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_l2_pyramiding_allowed_only_when_risk_fits_locked_profit(tmp_path: Path):
    rt = _runtime(tmp_path)
    await rt.market_data.publish_tick(_tick("3500.00"))
    await rt.autopilot.start()
    desk = rt.autopilot.desk
    l1 = await _open(rt, side="buy", sl="3498.20")

    # L1 not locked yet: L2 rejected.
    out = await desk.size_entry(
        side="buy", stop_loss="3499.00", add_on=True, continuation_confirmed=True
    )
    assert not out.ok and out.reason_id == "l1_not_locked"

    for bid in ("3502.20", "3503.20"):
        await rt.market_data.publish_tick(_tick(bid))
    assert await _sl(rt, l1) == Decimal("3502.30")  # locks $1.90 over true BE 3500.40

    # No continuation confirmation: rejected.
    out = await desk.size_entry(side="buy", stop_loss="3502.40", add_on=True)
    assert not out.ok and out.reason_id == "no_continuation"

    # L2 SL 1.00 away: risk per 0.01 lot = $1.00 + spread $0.20 = $1.20 <= $1.90 lock.
    out = await desk.size_entry(
        side="buy", stop_loss="3502.40", add_on=True, continuation_confirmed=True
    )
    assert out.ok and out.is_l2
    vol = Decimal(out.volume or "0")
    assert vol == Decimal("0.01")
    assert float(vol) * (1.00 + 0.20) * 100 <= 1.90

    # L2 SL 2.00 away: $2.20 at the minimum lot > $1.90 lock: rejected (Risk_L2 > Locked_L1).
    out = await desk.size_entry(
        side="buy", stop_loss="3501.40", add_on=True, continuation_confirmed=True
    )
    assert not out.ok and out.reason_id == "locked_profit_too_small"


@pytest.mark.asyncio
async def test_l2_uses_broker_sl_not_ratchet_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A loosened broker SL voids the lock even when the ratchet memory still holds it."""
    rt = _runtime(tmp_path)
    await rt.market_data.publish_tick(_tick("3500.00"))
    await rt.autopilot.start()
    desk = rt.autopilot.desk
    l1 = await _open(rt, side="buy", sl="3498.20")
    for bid in ("3502.20", "3503.20"):
        await rt.market_data.publish_tick(_tick(bid))
    assert desk._ratchet_state(l1).current_lock_money == pytest.approx(1.90)

    real_list = rt.demo.list_positions

    async def loosened(quote: Any) -> list[Any]:
        return [p.model_copy(update={"stop_loss": "3499.00"}) for p in await real_list(quote)]

    monkeypatch.setattr(rt.demo, "list_positions", loosened)
    out = await desk.size_entry(
        side="buy", stop_loss="3502.40", add_on=True, continuation_confirmed=True
    )
    assert not out.ok and out.reason_id == "l1_not_locked"


@pytest.mark.asyncio
async def test_adaptive_lot_sizing_uses_budget_as_ceiling_and_clamps_max_lot(tmp_path: Path):
    """$3 budget, spread 0.20: 0.01 lot risks SL+0.20 USD. maxLotPerTrade 0.02."""
    rt = _runtime(
        tmp_path, risk_value="3.00", max_risk_per_trade_usd="6", max_lot_per_trade="0.02"
    )
    await rt.market_data.publish_tick(_tick("3500.00"))
    await rt.autopilot.start()
    desk = rt.autopilot.desk

    async def size(sl: str) -> Any:
        return await desk.size_entry(side="buy", stop_loss=sl)

    # Flag off (default): behaviour unchanged.
    assert rt.store.get_autopilot_config().adaptive_lot_sizing is False
    assert (await size("3499.40")).volume == "0.03"  # above maxLotPerTrade, guard rejects
    assert (await size("3495.20")).volume == "0.01"  # $5 risk: under the $6 cap

    rt.store.update_autopilot_config(TradingAutopilotUpdateRequest(adaptiveLotSizing=True))
    assert rt.store.get_autopilot_config().adaptive_lot_sizing is True
    assert (await size("3499.40")).volume == "0.02"  # near SL: clamped to 0.02
    assert (await size("3498.20")).volume == "0.01"  # farther SL: 0.01
    skipped = await size("3495.20")  # $5 > $3 budget: no trade
    assert not skipped.ok and skipped.volume is None
