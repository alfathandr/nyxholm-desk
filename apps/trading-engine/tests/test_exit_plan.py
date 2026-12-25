"""Chart levels must be where the bots and the ratchet really act. Demo simulator only."""

from __future__ import annotations

import random
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from app.pybots import autopilot_guard  # noqa: F401 - import order of the engine package
from app.pybots.exit_plan import exit_plan
from app.pybots.strategies import manage_actions
from app.risk.ratchet import (
    PositionGuardState,
    RatchetCurve,
    RatchetPosition,
    TickInput,
    on_tick,
    preview_levels,
)
from app.risk.sizing import ContractSpec
from tests.test_autopilot_desk_live import _runtime
from tests.test_autopilot_desk_live import _tick as desk_tick
from tests.test_autopilot_guard import _setup
from tests.test_execution_and_momentum_hardening import _tick
from tests.test_pybots import _ctx, _flat_bars, _regime
from tests.test_review_fixes_desk import _open_two_lots, _positions

SPREAD = 0.1
# Only the management.* rules, without MM Hunter's own trailing stop.
NO_TRAIL = {"trailingEnabled": False}


def _pos(**kw: Any) -> dict[str, Any]:
    pos: dict[str, Any] = {
        "side": "buy",
        "open_price": 100.0,
        "initial_sl": 99.0,
        "stop_loss": 99.0,
        "take_profit": 104.0,
        "volume": 0.02,
        "initial_volume": 0.02,
        "contract_size": 100.0,
        "realized_partial_usd": 0.0,
        "opened_at": datetime.now(UTC).isoformat(),
        "sl_state": "initial",
        "partial_done": 0,
        "best_price": None,
    }
    pos.update(kw)
    return pos


def _context(bot: str, over: dict[str, Any], mark: float, side: str = "buy") -> Any:
    bid, ask = (mark, mark + SPREAD) if side == "buy" else (mark - SPREAD, mark)
    rg = _regime(bid=bid, ask=ask, spreadPrice=SPREAD, atrM15=1.0, adxM15=15.0)
    rg.bars["M15"] = _flat_bars(80, 100.0, 900, wiggle=0.1)
    ctx = _ctx(bot, rg, overrides=over)
    ctx.live_bid, ctx.live_ask, ctx.point_digits = bid, ask, 3
    ctx.lot_step = ctx.min_lot = 0.01
    return ctx


def _by_kind(plan: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {lv["kind"]: lv for lv in plan}


def test_no_active_rule_means_no_level() -> None:
    ctx = _context("mm_hunter", {"strategy": NO_TRAIL}, 100.0)
    assert exit_plan(ctx, "mm_hunter", _pos()) == []


def test_mm_hunter_trails_by_default() -> None:
    [level] = exit_plan(_context("mm_hunter", {}, 100.0), "mm_hunter", _pos())
    assert level["kind"] == "trail"
    assert level["price"] == pytest.approx(102.6, abs=0.002)  # 0.65 of the way to the TP
    assert level["newStopLoss"] == pytest.approx(101.43, abs=0.002)  # 55% of that profit


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_generic_rules_follow_the_settings(side: str) -> None:
    d = 1 if side == "buy" else -1
    pos = _pos(side=side, initial_sl=100 - d, stop_loss=100 - d, take_profit=100 + 4 * d)
    mg = {
        "beEnabled": True,
        "beTriggerValue": 0.8,
        "partialEnabled": True,
        "partialAtR": 1.5,
        "partialPct": 50.0,
        "trailEnabled": True,
        "trailArmValue": 2.0,
        "trailLockRatio": 0.5,
    }
    plan = exit_plan(_context("mm_hunter", {"management": mg}, 100.0, side), "mm_hunter", pos)
    assert [lv["kind"] for lv in plan] == ["be", "partial", "trail"]
    be, part, trail = plan
    assert be["price"] == pytest.approx(100 + 0.8 * d, abs=0.002)
    assert be["newStopLoss"] == pytest.approx(100 + 0.15 * d, abs=0.002)
    assert part["price"] == pytest.approx(100 + 1.5 * d, abs=0.002)
    assert part["closeVolume"] == pytest.approx(0.01)
    assert trail["price"] == pytest.approx(100 + 2 * d, abs=0.002)
    assert trail["newStopLoss"] == pytest.approx(100 + d, abs=0.003)
    assert not any(lv["done"] or lv["estimated"] for lv in plan)
    # another setting, another place
    mg["beTriggerValue"] = 1.2
    plan = exit_plan(_context("mm_hunter", {"management": mg}, 100.0, side), "mm_hunter", pos)
    assert _by_kind(plan)["be"]["price"] == pytest.approx(100 + 1.2 * d, abs=0.002)


def test_hyper_scalper_builtin_be_and_trailing() -> None:
    pos = _pos(take_profit=102.0)
    levels = _by_kind(exit_plan(_context("hyper_scalper", {}, 100.0), "hyper_scalper", pos))
    assert levels["be"]["price"] == pytest.approx(101.2, abs=0.002)  # beTriggerTpRatio 0.6
    assert levels["trail"]["price"] == pytest.approx(101.3, abs=0.002)  # trailingArmTpRatio 0.65
    assert levels["trail"]["newStopLoss"] == pytest.approx(100.715, abs=0.002)
    off = _context("hyper_scalper", {"management": {"useBuiltInManagement": False}}, 100.0)
    assert exit_plan(off, "hyper_scalper", pos) == []


def test_trend_runner_partial_be_and_estimated_trailing() -> None:
    pos = _pos(volume=0.05, initial_volume=0.05, take_profit=106.0)
    plan = exit_plan(_context("trend_runner", {}, 100.0), "trend_runner", pos)
    levels = _by_kind(plan)
    assert levels["partial"]["price"] == pytest.approx(101.2, abs=0.002)  # partialTpR 1.2
    assert levels["partial"]["closeVolume"] == pytest.approx(0.02)  # 40% of 0.05
    assert levels["be"]["newStopLoss"] == pytest.approx(100.2, abs=0.002)
    assert levels["trail"]["estimated"] is True
    # chandelier: highest high - 2.2 ATR has to pass the BE stop
    assert levels["trail"]["price"] == pytest.approx(100.2 + 2.2, abs=0.1)


def test_lot_that_cannot_be_split_is_reported_as_skipped() -> None:
    pos = _pos(volume=0.01, initial_volume=0.01, take_profit=106.0)
    plan = exit_plan(_context("trend_runner", {}, 100.0), "trend_runner", pos)
    kinds = [lv["kind"] for lv in plan]
    assert "partial" not in kinds and "partial_skipped" in kinds and "be" in kinds


def test_levels_behind_the_tp_are_not_shown() -> None:
    mg = {"beEnabled": True, "beTriggerValue": 5.0}
    ctx = _context("mm_hunter", {"management": mg, "strategy": NO_TRAIL}, 100.0)
    assert exit_plan(ctx, "mm_hunter", _pos()) == []
    # without a TP the same rule is reachable
    plan = exit_plan(ctx, "mm_hunter", _pos(take_profit=None))
    assert plan[0]["price"] == pytest.approx(105.0, abs=0.002)


def test_reached_levels_are_kept_as_done() -> None:
    mg = {"beEnabled": True, "partialEnabled": True, "partialAtR": 1.5, "beTriggerValue": 0.8}
    pos = _pos(
        volume=0.01,
        partial_done=1,
        realized_partial_usd=1.6,
        sl_state="be_plus",
        stop_loss=100.15,
        best_price=101.7,
    )
    ctx = _context("mm_hunter", {"management": mg, "strategy": NO_TRAIL}, 101.0)
    plan = exit_plan(ctx, "mm_hunter", pos)
    levels = _by_kind(plan)
    assert len(plan) == 2 and all(lv["done"] for lv in plan)
    assert levels["partial"]["price"] == pytest.approx(101.6)  # the real average fill
    assert levels["partial"]["closeVolume"] == pytest.approx(0.01)
    assert levels["be"]["price"] == pytest.approx(100.8, abs=0.002)


def test_random_settings_match_a_tick_by_tick_run() -> None:
    """The first BE, partial and trailing the live rules produce tick by tick = the preview."""
    rnd = random.Random(7)  # noqa: S311
    checked = 0
    for _ in range(60):
        bot = rnd.choice(["mm_hunter", "hyper_scalper", "trend_runner"])
        side = rnd.choice(["buy", "sell"])
        d = 1 if side == "buy" else -1
        mg = {
            "beEnabled": rnd.random() < 0.6,
            "beTriggerUnit": rnd.choice(["r", "tp_ratio", "atr", "usd", "price"]),
            "beTriggerValue": round(rnd.uniform(0.2, 2.5), 2),
            "partialEnabled": rnd.random() < 0.6,
            "partialAtR": round(rnd.uniform(0.4, 3.0), 2),
            "partialMoveToBe": rnd.random() < 0.5,
            "trailEnabled": rnd.random() < 0.6,
            "trailMode": rnd.choice(["peak_lock", "atr_chandelier", "fixed_distance_r"]),
            "trailArmValue": round(rnd.uniform(0.5, 3.0), 2),
            "useBuiltInManagement": rnd.random() < 0.6,
        }
        vol = rnd.choice([0.01, 0.02, 0.05])
        pos = _pos(
            side=side,
            initial_sl=100 - d,
            stop_loss=100 - d,
            take_profit=100 + 4 * d,
            volume=vol,
            initial_volume=vol,
        )
        over = {"management": mg}
        base = _context(bot, over, 100.0, side)
        plan = exit_plan(base, bot, pos)
        seen: dict[str, float] = {}
        row, tick = dict(pos), 0.01
        for i in range(int(4 / tick)):
            mark = 100 + d * i * tick
            ctx = replace(
                base,
                regime=replace(base.regime, bars=dict(base.regime.bars)),
                live_bid=mark if d > 0 else mark - SPREAD,
                live_ask=mark + SPREAD if d > 0 else mark,
            )
            if bot == "trend_runner":
                bar = ctx.regime.bars["M15"][-1]
                closed = type(bar)(bar.t + 900, mark, mark, mark, mark)
                ctx.regime.bars["M15"] = [*ctx.regime.bars["M15"], closed]
            row["best_price"] = mark
            for a in manage_actions(bot, ctx, row):
                if a.kind == "partial_close":
                    seen.setdefault("partial", mark)
                    row["volume"] = round(row["volume"] * (1 - (a.close_fraction or 0)), 2)
                if a.new_sl is not None:
                    seen.setdefault("trail" if a.sl_state == "trailing" else "be", mark)
                    row["stop_loss"], row["sl_state"] = a.new_sl, a.sl_state
                if a.mark_partial:
                    row["partial_done"] = 1
        got = {lv["kind"]: lv["price"] for lv in reversed(plan) if lv["kind"] != "partial_skipped"}
        assert set(got) == set(seen), (bot, side, mg, got, seen)
        for kind, price in seen.items():
            assert got[kind] == pytest.approx(price, abs=0.02), (bot, side, kind, mg)
            checked += 1
    assert checked > 60


@pytest.mark.asyncio
async def test_live_loop_moves_the_stop_at_the_drawn_level(tmp_path: Path) -> None:
    rt, row, _ = await _setup(tmp_path, on=False, volume=0.02)
    eng = rt.pybots
    eng.update_config(
        "mm_hunter",
        {"management": {"beEnabled": True, "beTriggerValue": 1.4}, "strategy": NO_TRAIL},
        updated_by="t",
        reason="t",
    )
    st = eng.store.state("mm_hunter") if hasattr(eng.store, "state") else {}
    await eng._manage("mm_hunter", st)  # noqa: SLF001
    act = eng.chart_activity("XAUUSD")
    [view] = act["positions"]
    [level] = view["exitPlan"]
    assert level["kind"] == "be" and level["done"] is False
    for delta, moved in ((-0.01, False), (0.01, True)):
        await rt.market_data.publish_tick(_tick(f"{level['price'] + delta:.3f}"))
        await eng._manage("mm_hunter", st)  # noqa: SLF001
        stored = eng.store.position(row["id"]) or {}
        assert (stored["sl_state"] == "be_plus") is moved
    assert stored["stop_loss"] == pytest.approx(level["newStopLoss"], abs=0.002)
    [view] = eng.chart_activity("XAUUSD")["positions"]
    assert [lv["done"] for lv in view["exitPlan"]] == [True]


SPEC = ContractSpec(
    contract_size=100.0,
    tick_size=0.001,
    tick_value=0.1,
    min_lot=0.01,
    max_lot=100.0,
    lot_step=0.01,
    currency="USD",
)


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_ratchet_preview_matches_on_tick(side: str) -> None:
    d = 1 if side == "buy" else -1
    pos = RatchetPosition("1", side, 100.0, 0.02, 100.0 - d, None, 100.0 - d)  # type: ignore[arg-type]
    curve = RatchetCurve.r_multiple()
    levels = preview_levels(PositionGuardState.new("1"), pos, curve=curve, spec=SPEC, spread=0.05)
    assert [lv.kind for lv in levels] == ["be", "sl_plus", "sl_plus", "sl_plus", "runner"]
    assert [round((lv.price - 100) * d, 4) for lv in levels] == [1.0, 1.5, 2.0, 2.5, 4.0]
    for lv in levels:
        for off, acts in ((-0.002, False), (0.0, True)):
            mark = lv.price + d * off
            got = on_tick(
                PositionGuardState.new("1"),
                pos,
                TickInput(bid=mark if d > 0 else mark - 0.05, ask=mark + 0.05 if d > 0 else mark),
                curve=curve,
                spec=SPEC,
            ).new_sl
            assert (got == pytest.approx(lv.new_sl)) is acts


def test_ratchet_preview_stops_at_tp_and_skips_manual() -> None:
    curve = RatchetCurve.r_multiple()
    pos = RatchetPosition("1", "buy", 100.0, 0.02, 99.0, 101.8, 99.0)
    st = PositionGuardState("1", peak_floating_money=2.2)
    levels = preview_levels(st, pos, curve=curve, spec=SPEC, spread=0.05)
    assert [(lv.kind, lv.done) for lv in levels] == [("be", True), ("sl_plus", False)]
    manual = RatchetPosition("1", "buy", 100.0, 0.02, 99.0, None, 99.0, origin="MANUAL")
    assert preview_levels(st, manual, curve=curve, spec=SPEC, spread=0.05) == []


@pytest.mark.asyncio
async def test_autopilot_plan_follows_owner_switches(tmp_path: Path) -> None:
    rt = _runtime(tmp_path)
    await rt.market_data.publish_tick(desk_tick("3500.00"))
    pid = await _open_two_lots(rt)
    desk = rt.autopilot.desk
    desk.register_partial_plan(pid, tp1=3501.0, close_volume="0.01", side="buy", open_volume="0.02")
    [pos] = await _positions(rt)
    tick = rt.market_data.latest_tick
    assert tick is not None

    def configure(**kw: Any) -> None:
        cfg = rt.store.get_autopilot_config().model_copy(update=kw)
        rt.store.get_autopilot_config = lambda: cfg  # type: ignore[method-assign]

    configure(enabled=True)
    plans = await rt.pybots.autopilot_exit_plans("XAUUSD")
    kinds = [lv["kind"] for lv in plans[pid]]
    assert kinds.count("partial") == 1 and "sl_plus" in kinds and kinds[-1] == "runner"
    assert next(lv for lv in plans[pid] if lv["kind"] == "partial")["closeVolume"] == 0.01
    configure(fast_profit_guard=False)
    assert [lv["kind"] for lv in desk.exit_plan(pos, tick, mode="demo_sim") or []] == ["partial"]
    configure(allow_close_position=False)
    assert desk.exit_plan(pos, tick, mode="demo_sim") == []
    configure(enabled=False, fast_profit_guard=True, allow_close_position=True)
    assert desk.exit_plan(pos, tick, mode="demo_sim") == []
    # TP1 filled: volume fell below the opening volume
    configure(enabled=True)
    half = pos.model_copy(update={"volume": str(Decimal("0.01"))})
    plan = desk.exit_plan(half, tick, mode="demo_sim") or []
    assert next(lv for lv in plan if lv["kind"] == "partial")["done"] is True
