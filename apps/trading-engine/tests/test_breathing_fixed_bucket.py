"""FIXED_BUCKET breathing 0.5R: a $3.00 bucket locks BE+/SL+ from a +$2.00..$3.00 peak."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from app.ledger.store import TradingStore
from app.risk.desk_settings import ratchet_curve
from app.risk.ratchet import (
    PositionGuardState,
    RatchetPhase,
    RatchetPosition,
    TickInput,
    on_tick,
)
from app.risk.sizing import ContractSpec
from app.schemas.trading import TradingRiskLimits

XAU = ContractSpec(
    contract_size=100, tick_size=0.01, tick_value=1.0, min_lot=0.01, max_lot=200, lot_step=0.01
)
BUCKET = 3.00


def _limits(**kw: object) -> TradingRiskLimits:
    base: dict[str, object] = {
        "requireStopLoss": True,
        "maxLotPerTrade": "0.01",
        "maxOpenPositions": 1,
        "maxDailyLossUsd": "7.50",
        "maxQuoteAgeMs": 5000,
        "maxRiskPerTradeUsd": "3.00",
        "riskMode": "FIXED_BUCKET",
        "riskValue": "3.00",
        # These tests cover the money (USD) curve; the default profile is R since 16 Des 2026.
        "ratchetProfile": "USD",
    }
    base.update(kw)
    return TradingRiskLimits.model_validate(base)


def _buy() -> RatchetPosition:
    # 0.01 lot XAUUSD: $1 per 1.0 move, SL $3.00 below entry = the whole bucket.
    return RatchetPosition(
        ticket="T316",
        side="buy",
        entry=2000.0,
        volume=0.01,
        sl=1997.0,
        tp=2010.0,
        initial_sl=1997.0,
    )


def test_fixed_bucket_default_breathing_is_half_r() -> None:
    lim = _limits()
    assert lim.risk_mode == "FIXED_BUCKET"
    assert lim.breathing_r == pytest.approx(0.5)
    assert lim.model_dump(by_alias=True)["breathingR"] == pytest.approx(0.5)


@pytest.mark.parametrize(
    ("peak", "lock"),
    [(1.49, None), (1.50, 0.50), (2.00, 1.00), (2.50, 1.00), (2.99, 1.00), (3.00, 1.90)],
)
def test_fixed_bucket_curve_locks_from_two_dollar_peak(peak: float, lock: float | None) -> None:
    curve = ratchet_curve(_limits(), "USD")
    got = curve.lock_money_for_peak(peak, BUCKET)
    assert got == (None if lock is None else pytest.approx(lock))


def test_legacy_one_r_breathing_left_bucket_unprotected() -> None:
    curve = ratchet_curve(_limits(breathingR=1.0), "USD")
    # the 03:16 case: +$2.00..$2.99 peak, still "breathing", SL stayed at -$3.00
    assert curve.lock_money_for_peak(2.00, BUCKET) is None
    assert curve.lock_money_for_peak(2.99, BUCKET) is None


@pytest.mark.parametrize("peak_bid", [2002.0, 2002.5, 2003.0])
def test_peak_two_to_three_dollars_moves_sl_to_be_plus_and_holds(peak_bid: float) -> None:
    curve = ratchet_curve(_limits(), "USD")
    pos = _buy()
    st = PositionGuardState.new(pos.ticket)
    d = on_tick(st, pos, TickInput(bid=2000.8, ask=2000.8), curve=curve, spec=XAU)
    assert d.new_sl is None and d.phase == RatchetPhase.BREATHING

    d = on_tick(d.state, pos, TickInput(bid=peak_bid, ask=peak_bid), curve=curve, spec=XAU)
    assert d.phase == RatchetPhase.TICK_RATCHET
    assert d.new_sl is not None and d.new_sl > pos.entry  # BE+ / SL+
    locked = d.state.current_lock_money
    assert locked is not None and locked >= 1.00 - 1e-9

    # price gives back toward entry: SL never moves back below the locked level
    pos2 = replace(pos, sl=d.new_sl)
    back = on_tick(d.state, pos2, TickInput(bid=2000.6, ask=2000.6), curve=curve, spec=XAU)
    assert back.new_sl is None or back.new_sl >= d.new_sl
    assert back.state.current_lock_money == pytest.approx(locked)


def _desk_json(db: Path) -> dict[str, object]:
    with sqlite3.connect(db) as conn:
        raw = conn.execute("SELECT desk_json FROM risk_limits WHERE id = 1").fetchone()[0]
    return json.loads(raw)


def _set_desk_and_forget_migration(db: Path, desk: dict[str, object]) -> None:
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE risk_limits SET desk_json = ? WHERE id = 1", (json.dumps(desk),))
        conn.execute(
            "DELETE FROM schema_migrations WHERE name = 'fixed_bucket_breathing_r_half_v1'"
        )


def test_migration_moves_legacy_fixed_bucket_breathing_once(tmp_path: Path) -> None:
    db = tmp_path / "trading.db"
    store = TradingStore(db)
    store.update_risk_limits(_limits())  # persist desk_json
    desk = _desk_json(db)
    desk["breathingR"] = 1.0
    _set_desk_and_forget_migration(db, desk)

    store = TradingStore(db)
    assert store.get_risk_limits().breathing_r == pytest.approx(0.5)

    # still editable afterwards, and the one-off does not run again
    store.update_risk_limits(_limits(breathingR=1.0))
    store = TradingStore(db)
    assert store.get_risk_limits().breathing_r == pytest.approx(1.0)


@pytest.mark.parametrize(
    "desk_patch",
    [{"breathingR": 0.8}, {"breathingR": 1.0, "riskMode": "PERCENT_EQUITY", "riskValue": "1.00"}],
)
def test_migration_keeps_explicit_or_percent_equity_values(
    tmp_path: Path, desk_patch: dict[str, object]
) -> None:
    db = tmp_path / "trading.db"
    store = TradingStore(db)
    store.update_risk_limits(_limits())
    desk = {**_desk_json(db), **desk_patch}
    _set_desk_and_forget_migration(db, desk)
    store = TradingStore(db)
    assert store.get_risk_limits().breathing_r == pytest.approx(float(desk_patch["breathingR"]))
