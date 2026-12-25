"""Python Ratchet: curve values, true BE, one-way SL+, coupled TP release, big runner, manual."""

from __future__ import annotations

import random

import pytest

from app.backtest.risk import RatchetConfig
from app.risk.ratchet import (
    PositionGuardState,
    RatchetCurve,
    RatchetPhase,
    RatchetPosition,
    TickInput,
    curve_lock,
    on_tick,
    round_protective,
    rt_commission_price,
    true_be_price,
    validate_tp_release,
)
from app.risk.sizing import ContractSpec

XAU = ContractSpec(
    contract_size=100, tick_size=0.01, tick_value=1.0, min_lot=0.01, max_lot=200, lot_step=0.01
)
XAU_CENT = ContractSpec(
    contract_size=1,
    tick_size=0.01,
    tick_value=1.0,
    min_lot=0.01,
    max_lot=200,
    lot_step=0.01,
    currency="USC",
)
USD = RatchetCurve.usd_sandbox()


def _buy(**kw: object) -> RatchetPosition:
    base: dict[str, object] = {
        "ticket": "T1",
        "side": "buy",
        "entry": 2000.0,
        "volume": 0.01,  # $1 per 1.0 price move
        "sl": 1998.5,
        "tp": 2006.0,
        "initial_sl": 1998.5,  # 1R = $1.50
    }
    base.update(kw)
    return RatchetPosition(**base)  # type: ignore[arg-type]


def _tick(bid: float, spread: float = 0.0, **kw: object) -> TickInput:
    return TickInput(bid=bid, ask=round(bid + spread, 2), **kw)  # type: ignore[arg-type]


def test_default_usd_curve_values_are_exact() -> None:
    lock = USD.lock_money_for_peak
    assert lock(1.49, None) is None
    assert lock(1.50, None) == pytest.approx(0.50)
    assert lock(1.99, None) == pytest.approx(0.50)
    assert lock(2.00, None) == pytest.approx(1.00)
    assert lock(3.00, None) == pytest.approx(1.90)
    assert lock(5.00, None) == pytest.approx(3.25)
    assert lock(8.00, None) == pytest.approx(8.00 * 0.65)  # extended at the last 65% ratio
    # breathing gate: 1R = $3 keeps the first two steps silent
    assert lock(2.50, 3.0) is None
    assert lock(3.00, 3.0) == pytest.approx(1.90)
    assert USD.big_runner_money == 10.0 and USD.big_runner_r == 4.0


def test_cent_curve_scales_to_usc() -> None:
    cent = RatchetCurve.for_currency("USC")
    assert cent.currency == "USC" and cent.big_runner_money == 1000.0
    assert cent.lock_money_for_peak(150, None) == pytest.approx(50)
    assert cent.lock_money_for_peak(500, None) == pytest.approx(325)
    assert cent.is_big_runner(1000, None) and not cent.is_big_runner(999, None)


def test_backtest_ratchet_config_shares_curve_core() -> None:
    cfg = RatchetConfig(enabled=True)
    for peak in (0.5, 1.0, 1.6, 2.2, 3.5, 7.0):
        expected = curve_lock(
            peak,
            cfg.steps,
            breathing=cfg.breathing_r,
            extend_beyond_last=False,
            big_runner_at=cfg.big_runner_r,
            runner_trail=cfg.runner_trail_r,
        )
        assert cfg.lock_for(peak) == expected
    assert cfg.lock_for(3.5) == pytest.approx(2.5)
    assert RatchetConfig(enabled=False).lock_for(5.0) is None


def test_true_be_includes_round_trip_commission_for_raw_and_zero() -> None:
    # raw_spread / zero: $7 per lot round trip -> 0.01 lot pays $0.07 -> 0.07 price on XAU
    comm_px = rt_commission_price(0.07, 0.01, XAU)
    assert comm_px == pytest.approx(0.07)
    assert true_be_price(2000.0, "buy", 0.20, comm_px, 0.0, 0.0) == pytest.approx(2000.27)
    assert true_be_price(2000.0, "sell", 0.20, comm_px, -0.03, 0.02) == pytest.approx(1999.68)
    pos = _buy(commission_rt_money=0.07, swap_money=-0.05)
    d = on_tick(PositionGuardState.new("T1"), pos, _tick(2002.0, 0.10), curve=USD, spec=XAU)
    assert d.meta["trueBe"] == pytest.approx(2000.0 + 0.10 + 0.07 + 0.05)
    # lock $1.00 on top of true BE, rounded up to the tick (protective for a buy)
    assert d.new_sl == pytest.approx(round_protective(2000.22 + 1.00, "buy", 0.01))


def test_breathing_then_tick_ratchet_reason_text() -> None:
    st = PositionGuardState.new("T1")
    pos = _buy()
    d = on_tick(st, pos, _tick(2001.2), curve=USD, spec=XAU)
    assert d.new_sl is None and d.phase == RatchetPhase.BREATHING and d.reason_id == "breathing"
    d = on_tick(d.state, pos, _tick(2001.6), curve=USD, spec=XAU)
    assert d.phase == RatchetPhase.TICK_RATCHET
    assert d.new_sl == pytest.approx(2000.50)
    assert d.reason == (
        "Python Ratchet menaikkan SL+ ke 2000.50 (kunci +$0.50) setelah puncak floating +$1.60"
    )
    assert d.state.current_lock_money == pytest.approx(0.5)
    assert PositionGuardState.from_dict(d.state.to_dict()) == d.state


def test_min_stop_distance_and_protective_rounding() -> None:
    pos = _buy(sl=1998.5)
    d = on_tick(
        PositionGuardState.new("T1"),
        pos,
        _tick(2003.0),
        curve=USD,
        spec=XAU,
        min_stop_distance_price=1.5,
    )
    # lock for peak $3.00 is $1.90 -> 2001.90, but SL must stay 1.5 below bid 2003.00
    assert d.new_sl == pytest.approx(2001.50)
    assert round_protective(2000.123, "buy", 0.01) == pytest.approx(2000.13)
    assert round_protective(2000.127, "sell", 0.01) == pytest.approx(2000.12)


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_ratchet_never_moves_backwards_on_random_walks(side: str) -> None:
    d_sign = 1 if side == "buy" else -1
    for seed in range(60):
        rng = random.Random(seed)  # noqa: S311 - deterministic test walk
        pos = _buy(
            side=side,
            sl=2000.0 - d_sign * 1.5,
            initial_sl=2000.0 - d_sign * 1.5,
            commission_rt_money=rng.choice([0.0, 0.07]),
        )
        st = PositionGuardState.new("T1")
        price = 2000.0
        last_sl = pos.sl
        for _ in range(400):
            price = round(price + rng.gauss(0.0, 0.35), 2)
            spread = round(rng.uniform(0.0, 0.3), 2)
            swings = tuple(round(price - d_sign * rng.uniform(0.5, 4.0), 2) for _ in range(2))
            tick = TickInput(bid=price, ask=round(price + spread, 2), swing_levels=swings)
            dec = on_tick(st, pos, tick, curve=USD, spec=XAU, min_stop_distance_price=0.05)
            st = dec.state
            if dec.new_sl is None:
                continue
            mark = tick.bid if side == "buy" else tick.ask
            assert (dec.new_sl - last_sl) * d_sign > 0, "SL moved backwards"
            assert (mark - dec.new_sl) * d_sign >= 0.05 - 1e-9, "SL inside min stop distance"
            last_sl = dec.new_sl
            pos = _buy(
                side=side,
                sl=dec.new_sl,
                initial_sl=pos.initial_sl,
                commission_rt_money=pos.commission_rt_money,
            )
        assert st.peak_floating_money >= 0.0


def test_coupled_tp_release_requires_lock_floor() -> None:
    pos = _buy(sl=2000.0, tp=2006.0)
    # peak $3.00 -> lock $1.90 above true BE 2000.00 -> 2001.90
    v = validate_tp_release(pos, None, 2000.5, 3.0, curve=USD, spec=XAU)
    assert not v.allowed and v.required_sl == pytest.approx(2001.90)
    assert v.reason_id == "tp_release_needs_sl"
    assert "SL harus minimal 2001.90" in v.reason
    extend = validate_tp_release(pos, 2010.0, 2000.5, 3.0, curve=USD, spec=XAU)
    assert not extend.allowed and extend.required_sl == pytest.approx(2001.90)
    ok = validate_tp_release(pos, None, 2001.90, 3.0, curve=USD, spec=XAU)
    assert ok.allowed and ok.required_sl == pytest.approx(2001.90)
    tighten = validate_tp_release(pos, 2004.0, None, 3.0, curve=USD, spec=XAU)
    assert tighten.allowed and tighten.required_sl is None
    # still breathing: floor is the true BE (spread + commission included)
    be = validate_tp_release(
        _buy(sl=1999.0, commission_rt_money=0.07),
        None,
        1999.0,
        0.4,
        curve=USD,
        spec=XAU,
        live_spread=0.2,
    )
    assert not be.allowed and be.required_sl == pytest.approx(2000.27)


def test_big_runner_anchors_to_swing_and_keeps_floor() -> None:
    pos = _buy(sl=2000.5, tp=None)
    st = PositionGuardState(ticket="T1", current_lock_money=0.5, current_sl=2000.5)
    d = on_tick(st, pos, _tick(2010.0, swing_levels=(2004.0,)), curve=USD, spec=XAU)
    assert d.phase == RatchetPhase.BIG_RUNNER
    assert d.state.runner_floor_money == pytest.approx(6.5)  # lock at $10 peak (65%)
    assert d.new_sl == pytest.approx(2006.50)  # swing 2004 is below the floor
    pos = _buy(sl=d.new_sl, tp=None)
    d = on_tick(
        d.state, pos, _tick(2012.0, 0.1, swing_levels=(2004.0, 2008.2)), curve=USD, spec=XAU
    )
    assert d.reason_id == "runner_swing_anchor"
    assert d.new_sl == pytest.approx(2008.10)  # behind swing 2008.2 by the live spread
    assert "menambatkan SL runner" in d.reason
    pos = _buy(sl=d.new_sl, tp=None)
    # no micro trailing in phase 3: a higher peak without a new swing keeps the SL
    d = on_tick(d.state, pos, _tick(2014.0), curve=USD, spec=XAU)
    assert d.new_sl is None and d.phase == RatchetPhase.BIG_RUNNER
    # pullback below the floor-anchored level: the floor never drops
    d = on_tick(d.state, pos, _tick(2007.0, swing_levels=(2008.2,)), curve=USD, spec=XAU)
    assert d.new_sl is None and d.state.runner_floor_money == pytest.approx(6.5)
    assert d.phase == RatchetPhase.BIG_RUNNER  # sticky once reached
    d = on_tick(d.state, pos, _tick(2009.0, reversal_confirmed=True), curve=USD, spec=XAU)
    assert d.close_position and d.reason_id == "runner_reversal_close"


def test_big_runner_by_r_multiple_and_r_mode_curve() -> None:
    curve = RatchetCurve.r_multiple()
    pos = _buy(sl=1998.0, initial_sl=1998.0)  # 1R = $2
    d = on_tick(PositionGuardState.new("T1"), pos, _tick(2003.1), curve=curve, spec=XAU)
    # peak 1.55R -> lock 0.5R = $1.00
    assert d.phase == RatchetPhase.TICK_RATCHET and d.new_sl == pytest.approx(2001.0)
    d = on_tick(d.state, _buy(sl=2001.0, initial_sl=1998.0), _tick(2008.0), curve=curve, spec=XAU)
    assert d.phase == RatchetPhase.BIG_RUNNER  # 4R reached
    no_r = on_tick(
        PositionGuardState.new("T1"), _buy(initial_sl=None), _tick(2003), curve=curve, spec=XAU
    )
    assert no_r.new_sl is None and no_r.reason_id == "r_mode_without_initial_sl"


def test_cent_account_money_lock() -> None:
    cent = RatchetCurve.usc_cent()
    pos = _buy(volume=1.0, sl=1998.5, initial_sl=None)  # 1 USC per 0.01 tick -> 100 USC / 1.0
    d = on_tick(PositionGuardState.new("T1"), pos, _tick(2001.6), curve=cent, spec=XAU_CENT)
    assert d.new_sl == pytest.approx(2000.50)
    assert "kunci +50.00 USC" in d.reason


def test_manual_positions_are_no_op_unless_allowed() -> None:
    pos = _buy(origin="MANUAL")
    st = PositionGuardState.new("T1")
    d = on_tick(st, pos, _tick(2003.0), curve=USD, spec=XAU)
    assert d.new_sl is None and d.reason_id == "manual_skip" and d.state == st
    assert validate_tp_release(pos, None, None, 5.0, curve=USD, spec=XAU).allowed
    allowed = on_tick(st, pos, _tick(2003.0), curve=USD, spec=XAU, manual_ratchet_allowed=True)
    assert allowed.new_sl == pytest.approx(2001.90)


def test_sell_side_reason_and_direction() -> None:
    pos = _buy(side="sell", sl=2001.5, initial_sl=2001.5, tp=1994.0)
    d = on_tick(PositionGuardState.new("T1"), pos, _tick(1998.0), curve=USD, spec=XAU)
    assert d.new_sl == pytest.approx(1999.0)  # peak $2.00 -> lock $1.00 below entry
    assert d.reason.startswith("Python Ratchet menurunkan SL+ ke 1999.00 (kunci +$1.00)")
