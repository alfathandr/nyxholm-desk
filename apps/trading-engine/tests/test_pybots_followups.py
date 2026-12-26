"""Opt-in follow-ups (B1, B3, B4, B5): every flag is off by default. No broker is contacted."""

from __future__ import annotations

import time
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.pybots import indicators as ind
from app.pybots import orchestrator as orch
from app.pybots import recovery
from app.pybots.config import DEFAULTS, default_config, effective_config, validate_config
from app.pybots.orchestrator import risk_loosened
from app.pybots.strategies import (
    EntrySignal,
    Skip,
    management_manage,
    mm_hunter_entry,
)
from app.risk.guard import equity_pct_reason
from app.schemas.trading import TradingOpenPositionRequest
from tests.sim_broker import sim_app
from tests.test_execution_and_momentum_hardening import _settings, _tick
from tests.test_pybots import _ctx, _flat_bars, _mm_bars, _regime, _rt, _signal
from tests.test_pybots_e import TFS, _open, _setup, _sig


def _eff(eng: Any, bot: str, **sections: Any) -> Any:
    raw = eng.config(bot)[0].model_dump(mode="json")
    for name, patch in sections.items():
        raw[name].update(patch)
    return effective_config(validate_config(bot, raw), "XAUUSD", None)


def test_new_flags_default_off() -> None:
    for bot in DEFAULTS:
        cfg = validate_config(bot, default_config(bot))
        assert cfg.risk.maxRiskPctOfEquity is None and cfg.risk.countExternalPositions is True
        assert cfg.management.beWhenPartialSkipped is False
    mm = validate_config("mm_hunter", default_config("mm_hunter")).strategy
    for key in ("directionCooldown", "requireHtfNonOpposing", "confirmationCandle"):
        assert mm[key]["enabled"] is False
    tr = validate_config("trend_runner", default_config("trend_runner")).strategy
    assert tr["pyramidBelowMinLot"] == "skip"


def test_equity_pct_budget_skips_instead_of_forcing_min_lot(tmp_path: Path) -> None:
    eng = _rt(tmp_path).pybots
    eff = _eff(eng, "mm_hunter", risk={"riskPerTradeUsd": 5.0, "maxDailyLossUsd": 10.0,
                                       "maxRiskPctOfEquity": 10.0})
    sig = _signal(3650.0)  # SL distance 2.0 -> 0.01 lot risks $2 (contract 100)
    assert eng._size(eff, sig, 100.0, "XAUUSD", equity_usd=100.0)[0] == 0.01  # noqa: SLF001
    for equity in (4.33, 0.0):
        vol, why = eng._size(eff, sig, 100.0, "XAUUSD", equity_usd=equity)  # noqa: SLF001
        assert vol is None and why.startswith("anggaran equity"), why


@pytest.mark.asyncio
async def test_equity_zero_blocks_demo_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = await _setup(tmp_path)
    eng = rt.pybots

    def fake(ctx: Any) -> EntrySignal:
        return _sig("buy", float(ctx.regime.ask), 2.0, int(time.time()) // 60 * 60)

    monkeypatch.setitem(orch.ENTRY, "mm_hunter", fake)

    async def broke() -> tuple[float, str]:
        return 0.0, "margin bebas 0: tidak entry"

    monkeypatch.setattr(eng, "_equity_usd", broke)
    eng.update_config(
        "mm_hunter",
        {"risk": {"maxRiskPctOfEquity": 10.0}},
        updated_by="t",
        reason="t",
    )
    out = await eng._scan("mm_hunter", "XAUUSD", eng._state("mm_hunter"), dry_run=False)  # noqa: SLF001
    assert out["skipReason"] == "BLOCKED_EQUITY_RISK", out
    assert not await rt.demo.list_positions(rt.market_data.latest_tick)


def test_loosening_rules(tmp_path: Path) -> None:
    eng = _rt(tmp_path).pybots
    off = _eff(eng, "mm_hunter").risk
    capped = _eff(eng, "mm_hunter", risk={"maxRiskPctOfEquity": 5.0}).risk
    looser = _eff(eng, "mm_hunter", risk={"maxRiskPctOfEquity": 8.0}).risk
    ignore = _eff(eng, "mm_hunter", risk={"countExternalPositions": False}).risk
    assert not risk_loosened(off, capped)
    assert risk_loosened(capped, off) and risk_loosened(capped, looser)
    assert risk_loosened(off, ignore)


@pytest.mark.parametrize(
    ("bot", "patch"),
    [
        ("trend_runner", {"strategy": {"pyramidBelowMinLot": "round_up_if_risk_ok"}}),
        ("mm_hunter", {"risk": {"countExternalPositions": False}}),
    ],
)
def test_loosening_on_a_live_bot_needs_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bot: str, patch: dict[str, Any]
) -> None:
    eng = _rt(tmp_path).pybots
    real = eng._state  # noqa: SLF001
    monkeypatch.setattr(eng, "_state", lambda b: {**real(b), "execution_mode": "live"})
    with pytest.raises(orch.LifecycleError) as err:
        eng.update_config(bot, patch, updated_by="t", reason="t")
    assert err.value.status == 409


def test_global_guard_pct_option(tmp_path: Path) -> None:
    app = sim_app(_settings(tmp_path), auto_connect_exness=False)
    with TestClient(app) as client:
        url = "/v1/trading/risk-limits"
        assert client.get(url).json().get("maxRiskPctOfEquity") is None
        r = client.put(url, json={"maxRiskPctOfEquity": "5"})
        assert r.status_code == 200 and r.json()["maxRiskPctOfEquity"] == "5", r.text
        assert client.put(url, json={}).json()["maxRiskPctOfEquity"] == "5"
        assert client.put(url, json={"maxRiskPctOfEquity": "101"}).status_code == 422
        r = client.put(url, json={"maxRiskPctOfEquity": ""})  # the gateway drops nulls
        assert r.json()["maxRiskPctOfEquity"] is None

    account = type("A", (), {"equity": "100.00"})()
    one = Decimal(1)
    assert equity_pct_reason(account, one, Decimal("5"), "5") is None
    assert "EXCEEDS_EQUITY_PCT" in equity_pct_reason(account, one, Decimal("5.5"), "5")
    account.equity = "0.00"
    assert equity_pct_reason(account, one, Decimal("0.1"), "5") == "EQUITY_UNAVAILABLE_FOR_RISK_PCT"


@pytest.mark.asyncio
async def test_global_guard_pct_rejects_a_real_demo_order(tmp_path: Path) -> None:
    rt = await _setup(tmp_path)
    limits = rt.store.get_risk_limits()
    rt.store.update_risk_limits(limits.model_copy(update={"max_risk_pct_of_equity": "0.00001"}))
    decision, ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="XAUUSD", side="buy", volume="0.01", stopLoss="3645.000"
        ),
        source="manual",
    )
    assert not decision.allowed and ack is None
    assert any("EQUITY" in r for r in decision.reasons), decision.reasons


def test_adaptive_lot_two_when_sl_near_one_when_far(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    limits = rt.store.get_risk_limits()
    rt.store.update_risk_limits(limits.model_copy(update={"max_lot_per_trade": "0.02"}))
    eng = rt.pybots
    eff = _eff(eng, "trend_runner", risk={"riskPerTradeUsd": 4.0, "maxDailyLossUsd": 10.0,
                                          "adaptiveLot": True, "maxLot": 0.02})
    near = EntrySignal("buy", 3650.0, 3648.0, 3660.0, "t", 1)
    far = EntrySignal("buy", 3650.0, 3647.0, 3660.0, "t", 1)
    assert eng._size(eff, near, 100.0, "XAUUSD") == (0.02, "")  # noqa: SLF001
    assert eng._size(eff, far, 100.0, "XAUUSD") == (0.01, "")  # noqa: SLF001
    assert far.stop_loss == 3647.0  # the SL is never tightened


def test_pyramid_below_min_lot(tmp_path: Path) -> None:
    eng = _rt(tmp_path).pybots
    layer2 = EntrySignal(
        "buy", 3650.0, 3648.0, 3660.0, "t", 1, layer=2, size_ratio=0.5, base_volume=0.01
    )
    risk = {"riskPerTradeUsd": 3.0, "maxDailyLossUsd": 10.0}
    skip = _eff(eng, "trend_runner", risk=risk)
    vol, why = eng._size(skip, layer2, 100.0, "XAUUSD")  # noqa: SLF001
    assert vol is None and why.startswith("pyramid")
    up = _eff(eng, "trend_runner", risk=risk,
              strategy={"pyramidBelowMinLot": "round_up_if_risk_ok"})
    assert eng._size(up, layer2, 100.0, "XAUUSD") == (0.01, "")  # noqa: SLF001
    over = replace(layer2, stop_loss=3640.0)  # 0.01 would risk $10 > $3
    vol, why = eng._size(up, over, 100.0, "XAUUSD")  # noqa: SLF001
    assert vol is None and why.startswith("lot minimum")


def test_break_even_still_runs_at_min_lot_when_partial_is_skipped() -> None:
    pos = {"side": "buy", "open_price": 100.0, "initial_sl": 98.0, "stop_loss": 98.0,
           "take_profit": 106.0, "volume": 0.01, "partial_done": 0, "sl_state": "initial"}
    rg = _regime(bid=103.0, ask=103.1, spreadPrice=0.1)
    for flag, moves in ((False, False), (True, True)):
        mgmt = {"partialEnabled": True, "partialAtR": 1.0, "beWhenPartialSkipped": flag}
        ctx = _ctx("mm_hunter", rg, overrides={"management": mgmt})
        [act] = management_manage(ctx, pos)
        assert act.mark_partial and (act.new_sl is not None) is moves


@pytest.mark.asyncio
async def test_count_external_positions_flag(tmp_path: Path) -> None:
    rt = await _setup(tmp_path)
    eng = rt.pybots
    await rt.demo.open_position(
        TradingOpenPositionRequest(
            instrument="XAUUSD", side="buy", volume="0.01", stopLoss="3645.000"
        ),
        _tick("3650.000"),
        "outside-1",
    )
    assert await recovery.unattributed_count(eng, "XAUUSD") == 1
    assert await recovery.unattributed_count(eng, "XAUUSD", include_external=False) == 0
    assert (await _open(rt, "BTCUSD", "buy", 40.0)).ok
    with rt.store.connect() as conn:  # a bot position the ledger lost still counts
        conn.execute("DELETE FROM python_bot_positions")
        conn.commit()
    assert await recovery.unattributed_count(eng, "BTCUSD", include_external=False) == 1


# -- mm_hunter filters ------------------------------------------------------------------------


def _mm_ctx(strategy: dict[str, Any], *, m5: list[Any] | None = None, **regime: Any) -> Any:
    m5 = m5 or _mm_bars(sweep=0.5, close_back=True)
    bars = {"M5": m5, **regime.pop("bars", {})}
    rg = _regime(adxM15=18.0, vrM5=0.85, atrM5=ind.atr(m5), vwap=97.0, vwapZM5=2.0, bars=bars,
                 bid=m5[-1].c, ask=m5[-1].c + 0.05, spreadPrice=0.05, **regime)
    tune = {"minSweepAtr": 0.05, "minRr": 0.5, **strategy}
    return _ctx("mm_hunter", rg, overrides={"strategy": tune})


def test_direction_cooldown_is_temporary_and_one_sided() -> None:
    on = {"directionCooldown": {"enabled": True, "releaseOnStructureChange": False}}
    ctx = _mm_ctx(on)
    loss = {"side": "sell", "exit": "sl", "ts": ctx.now_ts - 600}
    ctx.recent_closes = [loss, dict(loss)]
    out = mm_hunter_entry(ctx)
    assert isinstance(out, Skip) and out.reason == "BLOCKED_DIRECTION_COOLDOWN", out
    for closes in (
        [loss],  # one loss is not a streak
        [{**loss, "exit": "tp"}, loss, loss],  # a same-side win resets
        [{**loss, "ts": ctx.now_ts - 13 * 300}] * 2,  # expired: never permanent
        [{**loss, "side": "buy"}] * 2,  # the opposite direction stays free
    ):
        ctx.recent_closes = closes
        assert isinstance(mm_hunter_entry(ctx), EntrySignal), closes
    off = _mm_ctx({})
    off.recent_closes = [loss, loss]
    assert isinstance(mm_hunter_entry(off), EntrySignal)


def test_direction_cooldown_releases_on_structure_break() -> None:
    m5 = _mm_bars(sweep=0.5, close_back=True)
    since = m5[-4].t
    # a close far below everything before the stop = structure changed in the sell's favour
    m5[-3] = replace(m5[-3], l=90.0, c=90.0)
    ctx = _mm_ctx({"directionCooldown": {"enabled": True}}, m5=m5)
    ctx.now_ts = m5[-1].t + 300
    ctx.recent_closes = [{"side": "sell", "exit": "sl", "ts": since}] * 2
    assert isinstance(mm_hunter_entry(ctx), EntrySignal)


@pytest.mark.parametrize("timeframe", ["M15", "H1"])
def test_htf_non_opposing(timeframe: str) -> None:
    up = [ind.Bar(i * 900, 90 + i, 91 + i, 89.5 + i, 90.8 + i, 100) for i in range(60)]
    on = {"requireHtfNonOpposing": {"enabled": True, "timeframe": timeframe}}
    out = mm_hunter_entry(_mm_ctx(on, bars={timeframe: up}))
    assert isinstance(out, Skip) and out.reason == "BLOCKED_HTF_OPPOSING", out
    down = [ind.Bar(i * 900, 200 - i, 200.5 - i, 198 - i, 199 - i, 100) for i in range(60)]
    assert isinstance(mm_hunter_entry(_mm_ctx(on, bars={timeframe: down})), EntrySignal)
    missing = mm_hunter_entry(_mm_ctx(on))
    assert isinstance(missing, Skip) and missing.reason == "BLOCKED_NO_DATA"


def test_confirmation_candle() -> None:
    m5 = _mm_bars(sweep=0.5, close_back=True)
    sweep = m5[-1]
    on = {"confirmationCandle": {"enabled": True}}
    body_low = min(sweep.o, sweep.c)
    confirm = ind.Bar(sweep.t + 300, sweep.c, sweep.c, body_low - 0.6, body_low - 0.5, 100)
    sig = mm_hunter_entry(_mm_ctx(on, m5=[*m5, confirm]))
    assert isinstance(sig, EntrySignal) and sig.bar_ts == confirm.t, sig
    assert sig.stop_loss > sweep.h
    weak = replace(confirm, c=sweep.c + 0.1)
    out = mm_hunter_entry(_mm_ctx(on, m5=[*m5, weak]))
    assert isinstance(out, Skip), out


@pytest.mark.asyncio
async def test_filters_run_in_backtest_via_config_override(tmp_path: Path) -> None:
    from app.pybots import lab

    rt = await _setup(tmp_path)
    for tf, sec in TFS:
        rt.pybots.hub.seed_candles("XAUUSD", tf, _flat_bars(200, 3650.0, sec, wiggle=2.0))
    out = await lab.backtest(
        rt.pybots,
        "mm_hunter",
        instrument="XAUUSD",
        from_ts=None,
        to_ts=None,
        assumed_spread=None,
        max_hold_minutes=240,
        patch={"strategy": {"directionCooldown": {"enabled": True}}},
    )
    assert out
