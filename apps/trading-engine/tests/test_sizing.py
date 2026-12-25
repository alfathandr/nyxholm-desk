"""Sizing: bucket/percent risk, SKIP cases, cent math, SL sanity, slots, L2 pyramiding, exits."""

from __future__ import annotations

import random

import pytest

from app.risk.sizing import (
    SKIP_MIN_LOT_RISK,
    SKIP_THIN_BUCKET,
    ContractSpec,
    RiskMode,
    SlotPosition,
    check_sl_sanity,
    check_slots,
    count_slots,
    floor_volume,
    plan_exits,
    plan_l2,
    recommended_sl,
    size_position,
)

XAU = ContractSpec.from_mapping(
    {
        "contractSize": 100,
        "tickSize": 0.01,
        "tickValue": 1.0,
        "minLot": 0.01,
        "maxLot": 200,
        "lotStep": 0.01,
        "currency": "USD",
    }
)
XAU_CENT = ContractSpec.from_mapping(
    {
        "contract_size": 1,
        "tick_size": 0.01,
        "tick_value": 1.0,
        "min_lot": 0.01,
        "max_lot": 200,
        "lot_step": 0.01,
        "currency": "usc",
    }
)
ETH = ContractSpec(
    contract_size=1, tick_size=0.01, tick_value=0.01, min_lot=0.10, max_lot=100, lot_step=0.01
)


def test_spec_value_per_price() -> None:
    assert XAU.value_per_price_per_lot == pytest.approx(100)
    assert XAU.money_per_price(0.01) == pytest.approx(1.0)
    assert XAU_CENT.is_cent and XAU_CENT.currency == "USC"
    assert ETH.value_per_price_per_lot == pytest.approx(1.0)
    assert floor_volume(0.29, 0.01) == pytest.approx(0.29)  # 28.999999... float artifact
    assert floor_volume(0.039, 0.01) == pytest.approx(0.03)


def test_fixed_bucket_uses_min_lot_when_under_cap() -> None:
    d = size_position(1.5, XAU, 100.0, RiskMode.FIXED_BUCKET, 1.50, 20.0, max_risk_money=3.0)
    assert d.ok and d.volume == pytest.approx(0.01)
    assert d.risk_money == pytest.approx(1.70)  # 1.5 * 100 * 0.01 + 20 * 0.01
    assert d.sl_distance == 1.5  # never shrunk


def test_skip_when_min_lot_risk_exceeds_cap() -> None:
    d = size_position(3.0, XAU, 100.0, RiskMode.FIXED_BUCKET, 1.50, 20.0, max_risk_money=3.0)
    assert not d.ok and d.reason_id == SKIP_MIN_LOT_RISK
    assert d.reason.startswith("Setup melampaui batas risiko lot minimum")
    assert d.risk_money == pytest.approx(3.20) and d.volume == 0.0


def test_skip_when_bucket_too_thin() -> None:
    d = size_position(1.5, XAU, 2.0, RiskMode.FIXED_BUCKET, 3.0, 20.0)
    assert not d.ok and d.reason_id == SKIP_THIN_BUCKET
    assert d.reason.startswith("Saldo bucket menipis")
    ok = size_position(1.5, XAU, 2.04, RiskMode.FIXED_BUCKET, 3.0, 20.0)
    assert ok.ok


def test_percent_equity_mode() -> None:
    d = size_position(2.0, XAU, 1000.0, RiskMode.PERCENT_EQUITY, 1.0, 20.0)
    assert d.ok and d.budget_money == pytest.approx(10.0)
    assert d.volume == pytest.approx(0.04) and d.risk_money == pytest.approx(8.8)
    invalid = size_position(0.0, XAU, 1000.0, RiskMode.PERCENT_EQUITY, 1.0)
    assert not invalid.ok and invalid.reason_id == "invalid_input"


def test_cent_usc_math() -> None:
    # 100 USC bucket, SL 3.0, all-in 20 USC per lot -> 320 USC per lot -> 0.31 lot
    d = size_position(3.0, XAU_CENT, 5000.0, RiskMode.FIXED_BUCKET, 100.0, 20.0)
    assert d.ok and d.volume == pytest.approx(0.31)
    assert d.risk_money == pytest.approx(99.2)
    assert "USC" in d.reason
    cap = size_position(3.0, XAU_CENT, 5000.0, RiskMode.FIXED_BUCKET, 2.0, 20.0)
    assert not cap.ok and cap.reason_id == SKIP_MIN_LOT_RISK  # 3.2 USC at 0.01 > 2 USC


def test_sl_sanity_floors_and_recommended_sl() -> None:
    assert check_sl_sanity(0.8, 0.3, 0.5).verdict == "REJECT"  # < 3x all-in (0.9)
    no_micro = check_sl_sanity(1.0, 0.3, 2.0)
    assert no_micro.verdict == "REJECT" and no_micro.reason_id == "sl_below_atr_floor"
    assert check_sl_sanity(1.0, 0.3, 2.0, micro_structure=True).verdict == "WARN"
    assert check_sl_sanity(2.5, 0.3, 2.0).verdict == "OK"
    assert recommended_sl("buy", 1995.0, 0.5, 2.0, 0.3) == pytest.approx(1993.4)
    assert recommended_sl("buy", 1995.0, 0.5, 2.0, 0.3, atr_buffer_mult=0.9) == pytest.approx(
        1993.2
    )  # buffer clamped to 0.5 ATR
    assert recommended_sl("sell", 2005.0, 0.5, 2.0, 0.333, tick_size=0.01) == pytest.approx(
        2006.64
    )  # 2006.633 rounded away from entry


def test_slots_count_risk_vs_runners_and_gate() -> None:
    risk = SlotPosition("buy", 2000.0, 1998.0, 0.01)
    at_entry_with_cost = SlotPosition("sell", 2000.0, 2000.0, 0.01, cost_price=0.2)
    runner = SlotPosition("buy", 2000.0, 2000.3, 0.01, cost_price=0.2)
    no_sl = SlotPosition("buy", 2000.0, None, 0.01)
    c = count_slots([risk, at_entry_with_cost, runner, no_sl])
    assert (c.risk_positions, c.runners, c.total) == (3, 1, 4)
    blocked = check_slots([risk])
    assert not blocked.allowed and blocked.reason_id == "max_risk_positions"
    assert check_slots([runner, runner]).allowed
    full = check_slots([runner, runner, runner])
    assert not full.allowed and full.reason_id == "max_total_positions"
    margin = check_slots([runner], free_margin=50.0, required_margin=30.0)
    assert not margin.allowed and margin.reason_id == "free_margin_low"
    assert check_slots([runner], free_margin=60.0, required_margin=30.0).allowed


def test_l2_pyramiding_worst_case_never_negative() -> None:
    plan = plan_l2(2.0, True, 1.5, XAU, 20.0)
    assert plan.allowed and plan.max_volume == pytest.approx(0.01)
    assert plan.risk_money == pytest.approx(1.70)
    assert plan.worst_case_money == pytest.approx(0.30)
    assert not plan_l2(0.0, True, 1.5, XAU).allowed
    assert plan_l2(5.0, False, 1.5, XAU).reason_id == "no_continuation"
    assert plan_l2(1.0, True, 1.5, XAU, 20.0).reason_id == "locked_profit_too_small"
    rng = random.Random(7)  # noqa: S311 - deterministic test data
    for _ in range(500):
        locked = rng.uniform(0.01, 50.0)
        dist = rng.uniform(0.2, 10.0)
        cost = rng.uniform(0.0, 30.0)
        p = plan_l2(locked, True, dist, XAU, cost)
        if p.allowed:
            assert p.worst_case_money >= -1e-9
            assert p.risk_money <= locked + 1e-9


def test_partial_vs_split_exit_plans() -> None:
    partial = plan_exits(0.05, XAU)
    assert partial.kind == "PARTIAL"
    assert partial.tp1_close_volume == pytest.approx(0.02)
    assert partial.runner_volume == pytest.approx(0.03)
    small = plan_exits(0.03, XAU)
    assert (small.tp1_close_volume, small.runner_volume) == (
        pytest.approx(0.01),
        pytest.approx(0.02),
    )
    single = plan_exits(0.01, XAU)
    assert single.kind == "SINGLE" and single.runner_volume == pytest.approx(0.01)
    split = plan_exits(0.01, XAU, opening_l2=True)
    assert split.kind == "SPLIT"
    assert [t.role for t in split.tickets] == ["TP_STRUCTURAL", "RUNNER"]
    # ETHUSD standard minLot 0.10 handled generically
    assert plan_exits(0.10, ETH).kind == "SINGLE"
    eth_split = plan_exits(0.10, ETH, opening_l2=True)
    assert [t.volume for t in eth_split.tickets] == [pytest.approx(0.10), pytest.approx(0.10)]
    eth_partial = plan_exits(0.25, ETH)
    assert eth_partial.kind == "PARTIAL"
    assert eth_partial.tp1_close_volume == pytest.approx(0.12)
    assert eth_partial.runner_volume == pytest.approx(0.13)
    eth_edge = plan_exits(0.20, ETH, partial_ratio=0.8)
    assert eth_edge.tp1_close_volume == pytest.approx(0.10)  # remainder kept >= minLot
    assert eth_edge.runner_volume == pytest.approx(0.10)
