"""Backtest engine: zero look-ahead, virtual broker execution rules, ratchet, sizing, speed."""

from __future__ import annotations

import random
import time
from decimal import Decimal

import pytest

from app.backtest.bars import Bar, complete_frames
from app.backtest.broker import BrokerConfig, VirtualBroker
from app.backtest.cursor import BarCursor, IndicatorPipeline
from app.backtest.engine import Action, BacktestEngine, EngineConfig, StrategyContext
from app.backtest.risk import BacktestRiskGuard, RatchetConfig, RiskConfig
from app.backtest.strategies import build_strategy
from app.bot.quant import compute_atr, compute_ema

T0 = 1_767_225_600  # 2026-01-01 00:00 UTC (Thursday)


def synth_m1(n: int, *, seed: int = 7, start: float = 2000.0, t0: int = T0) -> list[Bar]:
    rng = random.Random(seed)  # noqa: S311 - deterministic synthetic prices
    out: list[Bar] = []
    px = start
    drift = 0.0
    for i in range(n):
        if i % 600 == 0:
            drift = rng.choice((-0.03, 0.0, 0.03))
        o = px
        c = o + drift + rng.gauss(0, 0.35)
        h = max(o, c) + abs(rng.gauss(0, 0.25))
        lo = min(o, c) - abs(rng.gauss(0, 0.25))
        if rng.random() < 0.01:  # occasional liquidity wick
            if rng.random() < 0.5:
                lo -= 2.5
            else:
                h += 2.5
        out.append(Bar(t0 + 60 * i, round(o, 2), round(h, 2), round(lo, 2), round(c, 2), 10.0))
        px = c
    return out


class Probe:
    """Records what a strategy can see at each decision point and trades a fixed rule."""

    name = "probe"

    def __init__(self) -> None:
        self.seen: list[tuple[int, dict]] = []
        self.inner = build_strategy("ema_pullback", {"require_h1": False})

    def on_bar(self, ctx: StrategyContext) -> list[Action]:
        snap = ctx.ind.snapshot(heavy=ctx.bar_index % 12 == 0)
        visible = {tf: ctx.cursor.count(tf) for tf in ("M1", "M5", "M15", "H1", "H4")}
        last_h1 = ctx.cursor.last("H1")
        self.seen.append((ctx.t, {"snap": snap, "visible": visible, "h1": last_h1}))
        if last_h1 is not None:
            assert last_h1.ts + 3600 <= ctx.t
        return self.inner.on_bar(ctx)


def _run(m1: list[Bar], cutoff_to: int | None = None) -> tuple[BacktestEngine, Probe]:
    frames = complete_frames({"M1": m1})
    cfg = EngineConfig(
        broker=BrokerConfig(spread_override=0.2),
        risk=RiskConfig(mode="fixed", fixed_amount=20.0, max_total_positions=1),
        from_ts=m1[0].ts + 2 * 86400,
        to_ts=cutoff_to,
    )
    engine = BacktestEngine(frames, cfg)
    probe = Probe()
    engine.run(probe)
    return engine, probe


def test_cursor_reveals_higher_timeframe_only_after_close():
    m1 = synth_m1(240)
    cur = BarCursor(complete_frames({"M1": m1}))
    cur.advance_to(T0 + 3599)
    assert cur.count("H1") == 0 and cur.count("M15") == 3 and cur.count("M5") == 11
    cur.advance_to(T0 + 3600)
    assert cur.count("H1") == 1
    assert cur.last("H1").ts == T0
    with pytest.raises(ValueError):
        cur.advance_to(T0)


def test_incremental_indicators_match_quant_on_truncated_arrays():
    m1 = synth_m1(3000)
    cur = BarCursor(complete_frames({"M1": m1}))
    ind = IndicatorPipeline(cur)
    for t in (T0 + 86400, T0 + 2 * 86400 + 300):
        cur.advance_to(t)
        ind.sync()
        vis = cur.visible("M5")
        ref_atr = compute_atr([b.candle(2) for b in vis], 14)
        ref_ema = compute_ema([Decimal(b.candle(2).close) for b in vis], 20)
        assert ind.atr("M5") == pytest.approx(float(ref_atr), rel=1e-9)
        assert ind.ema("M5", 20) == pytest.approx(float(ref_ema), rel=1e-9)


def test_future_spike_does_not_change_decisions_at_or_before_t():
    m1 = synth_m1(6 * 1440)
    cutoff = T0 + 4 * 86400  # decisions up to this instant must be identical
    spiked = [Bar(b.ts, b.o, b.h, b.lo, b.c, b.volume) for b in m1]
    for b in spiked:
        if b.ts >= cutoff:
            b.o, b.h, b.lo, b.c = b.o + 400, b.h + 900, b.lo + 400, b.c + 400
    base_engine, base_probe = _run(m1)
    spike_engine, spike_probe = _run(spiked)

    def upto(rows: list, key: str = "t") -> list:
        return [r for r in rows if (r[0] if isinstance(r, tuple) else r["barTs"]) <= cutoff]

    assert upto(base_probe.seen) == upto(spike_probe.seen)
    assert len(upto(base_probe.seen)) > 500
    assert upto(base_engine.decisions) == upto(spike_engine.decisions)
    base_closed = [t for t in base_engine.broker.closed if t["closeTs"] <= cutoff]
    spike_closed = [t for t in spike_engine.broker.closed if t["closeTs"] <= cutoff]
    assert base_closed == spike_closed
    # the spike is real: later visibility differs
    assert base_probe.seen[-1][1] != spike_probe.seen[-1][1]


def _bar(ts: int, o: float, h: float, lo: float, c: float) -> Bar:
    return Bar(ts, o, h, lo, c)


def _broker(**kw) -> VirtualBroker:
    cfg = BrokerConfig(spread_override=0.0, **kw)
    return VirtualBroker(cfg)


def test_both_levels_in_m5_bar_drills_into_m1_in_order():
    t = T0
    m5 = _bar(t, 2000, 2003, 1997, 2001)
    # TP touched in the first minute, SL only later -> TP wins
    tp_first = [
        _bar(t, 2000, 2003, 1999.5, 2002),
        _bar(t + 60, 2002, 2002, 1997, 1998),
    ]
    b = _broker()
    b.market_open(side="buy", volume=0.1, t=t, bid=2000, spread=0, sl=1998, tp=2002.5)
    rec = b.process_bar(m5, tp_first, spread=0)
    assert rec[0]["exitReason"] == "TP_HIT" and rec[0]["exitPrice"] == 2002.5

    sl_first = [
        _bar(t, 2000, 2000.5, 1997, 1999),
        _bar(t + 60, 1999, 2003, 1999, 2002),
    ]
    b = _broker()
    b.market_open(side="buy", volume=0.1, t=t, bid=2000, spread=0, sl=1998, tp=2002.5)
    rec = b.process_bar(m5, sl_first, spread=0)
    assert rec[0]["exitReason"] == "SL_HIT" and rec[0]["exitPrice"] == 1998


def test_same_m1_bar_or_no_m1_is_conservative_sl_first():
    t = T0
    m5 = _bar(t, 2000, 2003, 1997, 2001)
    same = [_bar(t, 2000, 2003, 1997, 2001)]
    for subs in (same, []):
        b = _broker()
        b.market_open(side="sell", volume=0.1, t=t, bid=2000, spread=0, sl=2002, tp=1998)
        rec = b.process_bar(m5, subs, spread=0)
        assert rec[0]["exitReason"] == "SL_HIT"
        assert rec[0]["exitPrice"] == 2002
        assert rec[0]["netPnl"] == pytest.approx(-0.1 * 2 * 100)


def test_stop_gap_fills_at_open_and_slippage_is_adverse():
    t = T0
    b = _broker(slippage_k=0.1)
    b.market_open(side="buy", volume=0.1, t=t, bid=2000, spread=0, sl=1998, tp=None, atr=1.0)
    assert b.positions[0].entry == 2000.1
    rec = b.process_bar(_bar(t + 300, 1995, 1996, 1994, 1995), [], spread=0, atr=1.0)
    assert rec[0]["exitPrice"] == pytest.approx(1994.9)


@pytest.mark.parametrize(
    ("account_type", "expected"),
    [("raw_spread", -7.0), ("zero", -11.0), ("standard", 0.0), ("pro", 0.0)],
)
def test_commission_round_trip_per_profile(account_type, expected):
    b = _broker(account_type=account_type)
    b.market_open(side="buy", volume=1.0, t=T0, bid=2000, spread=0, sl=1990, tp=None)
    rec = b.close("G1-1", t=T0 + 60, bid=2000, spread=0)
    assert rec["commission"] == pytest.approx(-expected)
    assert rec["netPnl"] == pytest.approx(expected)
    assert b.balance == pytest.approx(1000 + expected)


def test_btc_raw_commission_from_fallback_table():
    b = VirtualBroker(BrokerConfig(symbol="BTCUSD", account_type="raw_spread", spread_override=0))
    b.market_open(side="sell", volume=0.5, t=T0, bid=90000, spread=0, sl=90500, tp=None)
    rec = b.close("G1-1", t=T0 + 60, bid=90000, spread=0)
    assert rec["commission"] == pytest.approx(2.0)  # 4.0 round trip * 0.5 lot


def test_cent_account_accounts_in_usc():
    b = VirtualBroker(
        BrokerConfig(
            account_type="standard_cent",
            currency="USC",
            initial_balance=10000,
            spread_override=0,
        )
    )
    assert b.value_per_price == pytest.approx(100.0)  # 1 lot * $1 move = 100 USC
    b.market_open(side="buy", volume=0.1, t=T0, bid=2000, spread=0, sl=1990, tp=None)
    rec = b.close("G1-1", t=T0 + 60, bid=2003, spread=0)
    assert rec["netPnl"] == pytest.approx(30.0)  # 0.1 lot * $3 = $0.30 = 30 USC
    assert rec["currency"] == "USC"
    assert b.balance == pytest.approx(10030.0)
    with pytest.raises(ValueError):
        VirtualBroker(BrokerConfig(account_type="standard", currency="USC"))


def test_partial_close_and_split_tickets():
    b = _broker()
    legs = b.market_open(
        side="buy",
        volume=0.2,
        t=T0,
        bid=2000,
        spread=0,
        sl=1998,
        tp=None,
        splits=[(0.5, 2002.0), (0.5, None)],
    )
    assert [p.volume for p in legs] == [0.1, 0.1]
    rec = b.process_bar(_bar(T0, 2000, 2002.5, 1999.5, 2002), [], spread=0)
    assert rec[0]["exitReason"] == "TP_PARTIAL"
    part = b.close("G1-2", t=T0 + 600, bid=2001, spread=0, volume=0.05)
    assert part["partial"] is True and b.positions[0].volume == pytest.approx(0.05)


def test_ratchet_locks_profit_and_never_moves_backwards():
    ratchet = RatchetConfig(
        enabled=True,
        breathing_r=1.0,
        steps=[(1.0, 0.1), (1.5, 0.5), (2.0, 1.0)],
        big_runner_r=3.0,
        runner_trail_r=1.0,
    )
    b = VirtualBroker(BrokerConfig(spread_override=0.0), ratchet)
    b.market_open(side="buy", volume=0.1, t=T0, bid=2000, spread=0, sl=1999, tp=None, ratchet=True)
    first = [
        _bar(T0, 2000.0, 2000.5, 1999.6, 2000.4),
        _bar(T0 + 60, 2000.4, 2000.9, 2000.2, 2000.8),
        _bar(T0 + 120, 2000.8, 2001.2, 2000.6, 2001.1),
        _bar(T0 + 180, 2001.1, 2001.6, 2001.0, 2001.4),  # peak 1.6R
        _bar(T0 + 240, 2001.4, 2001.4, 2000.9, 2001.3),  # dips but above locked 2000.5
    ]
    b.process_bar(_bar(T0, 2000, 2001.6, 1999.6, 2001.3), first, spread=0)
    pos = b.positions[0]
    assert pos.sl == pytest.approx(2000.5)  # peak 1.6R -> lock 0.5R
    second = [
        _bar(T0 + 300, 2001.3, 2002.2, 2001.2, 2002.0),  # 2.2R -> lock 1.0R
        _bar(T0 + 360, 2002.0, 2003.5, 2001.9, 2003.3),  # 3.5R -> trail lock 2.5R
        _bar(T0 + 420, 2003.3, 2003.3, 2001.0, 2001.2),  # pullback hits 2002.5
        _bar(T0 + 480, 2001.2, 2002.9, 2001.1, 2002.8),
    ]
    recs = b.process_bar(_bar(T0 + 300, 2001.3, 2003.5, 2001.0, 2002.8), second, spread=0)
    history = [sl for _, sl in pos.sl_history]
    assert history == sorted(history)
    assert len(history) >= 4
    # peak 3.5R -> big runner trail lock 2.5R = 2002.5, hit on the pullback to 2000.6 low
    assert recs and recs[0]["exitReason"] == "SL_PLUS_HIT"
    assert recs[0]["exitPrice"] == pytest.approx(2002.5)
    assert recs[0]["netPnl"] > 0


def test_risk_guard_sizing_and_gates():
    guard = BacktestRiskGuard(
        RiskConfig(mode="percent", risk_pct=1.0, max_risk_per_trade=5.0, daily_loss_limit=10)
    )
    size = guard.size(
        equity=1000,
        sl_distance=2.0,
        value_per_price_per_lot=100,
        min_lot=0.01,
        lot_step=0.01,
        max_lot=200,
    )
    assert size.volume == pytest.approx(0.02) and size.risk_amount == pytest.approx(4.0)
    tiny = guard.size(
        equity=1000,
        sl_distance=20.0,
        value_per_price_per_lot=100,
        min_lot=0.01,
        lot_step=0.01,
        max_lot=200,
    )
    assert tiny.volume == 0 and tiny.reason == "risk_below_min_lot"
    t = T0 + 5 * 3600
    guard.record_close(t, -11.0)
    assert guard.entry_block_reason(t, open_groups=0, risk_groups=0) == "daily_loss_limit"
    assert guard.entry_block_reason(t + 86400, open_groups=0, risk_groups=0) is None
    assert guard.entry_block_reason(t + 86400, open_groups=0, risk_groups=1) == (
        "max_risk_positions"
    )


def test_fast_backtest_runs_thousands_of_bars_in_seconds():
    m1 = synth_m1(20 * 1440, seed=11)
    frames = complete_frames({"M1": m1})
    for name in ("sweep_reversal", "ema_pullback"):
        cfg = EngineConfig(
            broker=BrokerConfig(account_type="raw_spread", spread_override=0.2),
            risk=RiskConfig(mode="fixed", fixed_amount=10.0),
            ratchet=RatchetConfig(enabled=True),
            from_ts=T0 + 3 * 86400,
        )
        engine = BacktestEngine(frames, cfg)
        started = time.perf_counter()
        engine.run(build_strategy(name, {}))
        elapsed = time.perf_counter() - started
        assert engine.total_bars > 4500
        assert elapsed < 8.0, f"{name} took {elapsed:.2f}s"
        net = sum(t["netPnl"] for t in engine.broker.closed)
        assert engine.broker.balance == pytest.approx(1000 + net, abs=1e-6)
    assert engine.broker.closed, "ema_pullback should trade on synthetic data"
