"""Armed Executor minimum-SL gate: pure gate cases, API contract and executor wiring (isolated)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.config import Settings
from app.domain import TickSnapshot, utc_now
from app.risk.sl_gate import SlGateConfig, evaluate_sl_gate, resolve_sl_gate_config
from app.runtime import TradingRuntime
from app.schemas.trading import (
    TradingAutopilotUpdateRequest,
    TradingCandle,
    TradingCandlesResponse,
    TradingRiskLimits,
)
from tests.pg import db_url
from tests.sim_broker import SimRuntime, sim_app

D = Decimal


# --------------------------------------------------------------------------- pure gate


def test_trade7_like_sell_is_skipped_too_tight() -> None:
    # Trade #7: bid 3660.467 / ask 3660.667, SL 3661.15 -> room 0.483, ATR M15 6.57.
    res = evaluate_sl_gate(
        side="sell",
        sl=D("3661.150"),
        tp=D("3655.250"),
        bid=D("3660.467"),
        ask=D("3660.667"),
        atr=D("6.57"),
        cfg=SlGateConfig(min_sl_spread_multiplier=4.0, min_sl_atr_multiplier=0.5,
                         min_sl_atr_timeframe="M15"),
    )
    assert not res.ok and res.code == "SKIP_SL_TOO_TIGHT"
    assert res.effective_sl_room == D("0.483")
    assert res.nominal_sl_dist == D("0.683")
    assert res.min_sl_floor == D("3.285")
    assert "0.483" in res.message and "3.285" in res.message
    # Spread-only multiplier is enough as well (4 x 0.20 = 0.80 > 0.483).
    only_spread = evaluate_sl_gate(
        side="sell", sl=D("3661.150"), tp=None, bid=D("3660.467"), ask=D("3660.667"),
        atr=None, cfg=SlGateConfig(min_sl_spread_multiplier=4.0),
    )
    assert only_spread.code == "SKIP_SL_TOO_TIGHT"


def test_buy_too_tight_is_skipped() -> None:
    res = evaluate_sl_gate(
        side="buy", sl=D("3599.50"), tp=D("3610"), bid=D("3600.00"), ask=D("3600.20"),
        atr=D("2.0"), cfg=SlGateConfig(min_sl_atr_multiplier=1.0),
    )
    # room = bid - sl = 0.50 < 1.0 x ATR
    assert res.code == "SKIP_SL_TOO_TIGHT" and res.effective_sl_room == D("0.50")


def test_sl_already_breached_cancels_even_when_gate_disabled() -> None:
    res = evaluate_sl_gate(
        side="sell", sl=D("100.10"), tp=None, bid=D("100.00"), ask=D("100.10"),
        atr=None, cfg=SlGateConfig(),
    )
    assert res.code == "SKIP_SL_BREACHED"


def test_atr_unavailable_fails_safe_only_when_atr_multiplier_active() -> None:
    kw = dict(side="buy", sl=D("90"), tp=D("120"), bid=D("100"), ask=D("100.2"), atr=None)
    assert evaluate_sl_gate(cfg=SlGateConfig(min_sl_atr_multiplier=0.5), **kw).code == (
        "SKIP_SL_ATR_UNAVAILABLE"
    )
    assert evaluate_sl_gate(cfg=SlGateConfig(min_sl_spread_multiplier=4), **kw).ok


def test_live_rr_too_low_after_price_shift() -> None:
    # Planned at 1:2, quote drifted toward TP: reward 1.0 vs nominal 2.2 -> rr 0.45.
    res = evaluate_sl_gate(
        side="buy", sl=D("97.80"), tp=D("101.00"), bid=D("99.80"), ask=D("100.00"),
        atr=None, cfg=SlGateConfig(min_live_rr=1.0),
    )
    assert res.code == "SKIP_LIVE_RR_TOO_LOW" and res.live_rr is not None
    assert res.live_rr < D("1.0")
    # no TP -> rr check is skipped
    assert evaluate_sl_gate(
        side="buy", sl=D("97.80"), tp=None, bid=D("99.80"), ask=D("100.00"),
        atr=None, cfg=SlGateConfig(min_live_rr=1.0),
    ).ok


def test_normal_case_passes_and_default_config_is_disabled() -> None:
    cfg = SlGateConfig(min_sl_spread_multiplier=4, min_sl_atr_multiplier=0.5, min_live_rr=1.0)
    res = evaluate_sl_gate(
        side="sell", sl=D("3665.00"), tp=D("3650.00"), bid=D("3660.467"), ask=D("3660.667"),
        atr=D("6.57"), cfg=cfg,
    )
    assert res.ok and res.live_rr is not None and res.live_rr > D("1")
    assert not SlGateConfig().needs_atr


# --------------------------------------------------------------------------- API contract


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        env="test", log_level="warning", http_host="127.0.0.1", http_port=8090,
        data_dir=tmp_path, database_url=db_url(tmp_path),
        instrument="XAUUSD", exness_discovery_base_url="",
        exness_api_key="", exness_api_secret="", exness_account_id="", egress_proxy_url="",
        hermes_base_url="", hermes_api_key="", hermes_model="",
    )


def _tick(bid: str, spread: str = "0.20") -> TickSnapshot:
    now = datetime.now(UTC)
    b = D(bid)
    return TickSnapshot(
        instrument="XAUUSD", bid=b, ask=b + D(spread), point_digits=2,
        source_timestamp=now, observed_at=now, source="exness_ws",
    )


def test_store_defaults_partial_merge_and_instrument_override(tmp_path: Path) -> None:
    rt = SimRuntime(_settings(tmp_path))
    base = rt.store.get_risk_limits()
    assert base.min_sl_spread_multiplier == 0 and base.min_sl_atr_multiplier == 0
    assert base.min_live_rr == 0 and base.block_armed_on_llm_timeout is False
    assert base.min_sl_atr_timeframe == "M5"
    assert base.instruments["XAUUSD"].min_sl_atr_multiplier is None

    before = base.model_dump(by_alias=True)
    rt.store.update_risk_limits(
        TradingRiskLimits.model_validate(
            {"minSlSpreadMultiplier": 4.0, "minSlAtrMultiplier": 0.5,
             "minSlAtrTimeframe": "M15", "minLiveRr": 1.0, "blockArmedOnLlmTimeout": True}
        )
    )
    after = rt.store.get_risk_limits()
    assert (after.min_sl_spread_multiplier, after.min_sl_atr_multiplier,
            after.min_sl_atr_timeframe, after.min_live_rr,
            after.block_armed_on_llm_timeout) == (4.0, 0.5, "M15", 1.0, True)
    # Existing ratchet / desk fields untouched by a partial PUT.
    for key in ("breathingR", "bigRunnerR", "bigRunnerMoney", "ratchetProfile",
                "ratchetSteps", "riskMode", "riskValue", "allowPendingOrders",
                "maxDailyLossUsd"):
        assert after.model_dump(by_alias=True)[key] == before[key], key

    # Ratchet-only PUT keeps the gate fields (partial merge, no reset).
    rt.store.update_risk_limits(TradingRiskLimits.model_validate({"breathingR": 0.7}))
    again = rt.store.get_risk_limits()
    assert again.breathing_r == 0.7 and again.min_sl_atr_multiplier == 0.5

    # Per-instrument override, inherit via null.
    rt.store.update_risk_limits(
        TradingRiskLimits.model_validate(
            {"instruments": {"XAUUSD": {"instrument": "XAUUSD", "maxLotPerTrade": "0.01",
                                        "minSlAtrMultiplier": 1.0}}}
        )
    )
    lim = rt.store.get_risk_limits()
    assert lim.instruments["XAUUSD"].min_sl_atr_multiplier == 1.0
    assert lim.instruments["BTCUSD"].min_sl_atr_multiplier is None
    assert resolve_sl_gate_config(lim, "XAUUSD").min_sl_atr_multiplier == 1.0
    assert resolve_sl_gate_config(lim, "BTCUSD").min_sl_atr_multiplier == 0.5
    rt.store.update_risk_limits(
        TradingRiskLimits.model_validate(
            {"instruments": {"XAUUSD": {"instrument": "XAUUSD", "maxLotPerTrade": "0.01",
                                        "minSlAtrMultiplier": None}}}
        )
    )
    assert rt.store.get_risk_limits().instruments["XAUUSD"].min_sl_atr_multiplier is None


def test_schema_rejects_invalid_values() -> None:
    for bad in (
        {"minSlSpreadMultiplier": -1},
        {"minSlAtrMultiplier": -0.1},
        {"minLiveRr": -2},
        {"minSlAtrTimeframe": "H1"},
        {"blockArmedOnLlmTimeout": "maybe"},
    ):
        with pytest.raises(ValidationError):
            TradingRiskLimits.model_validate(bad)
    with pytest.raises(ValidationError):
        TradingRiskLimits.model_validate(
            {"instruments": {"XAUUSD": {"instrument": "XAUUSD", "maxLotPerTrade": "0.01",
                                        "minLiveRr": -1}}}
        )


def test_http_get_put_contract_returns_422_on_invalid(tmp_path: Path) -> None:
    
    with TestClient(sim_app(_settings(tmp_path), auto_connect_exness=False)) as client:
        body = client.get("/v1/trading/risk-limits").json()
        for key, default in (("minSlSpreadMultiplier", 0), ("minSlAtrMultiplier", 0),
                             ("minSlAtrTimeframe", "M5"), ("minLiveRr", 0),
                             ("blockArmedOnLlmTimeout", False)):
            assert body[key] == default
        assert "minLiveRr" in body["instruments"]["XAUUSD"]
        for bad in ({"minLiveRr": -1}, {"minSlAtrMultiplier": -0.5},
                    {"minSlAtrTimeframe": "H1"}):
            assert client.put("/v1/trading/risk-limits", json={**body, **bad}).status_code == 422
        put = {**body, "minSlAtrMultiplier": 0.5, "minSlAtrTimeframe": "M15", "minLiveRr": 1.0}
        ok = client.put("/v1/trading/risk-limits", json=put)
        assert ok.status_code == 200
        got = ok.json()
        assert (got["minSlAtrMultiplier"], got["minSlAtrTimeframe"], got["minLiveRr"]) == (
            0.5, "M15", 1.0)
        for key in ("breathingR", "bigRunnerR", "bigRunnerMoney", "ratchetProfile",
                    "ratchetSteps", "maxDailyLossUsd", "maxOpenPositions"):
            assert got[key] == body[key], key
        assert client.get("/v1/trading/risk-limits").json()["minLiveRr"] == 1.0


# --------------------------------------------------------------------------- executor wiring


def _bars(bar_ts: int) -> list[TradingCandle]:
    return [
        TradingCandle(time=bar_ts - (15 - i) * 300, open="3600.00", high="3602.00",
                      low="3600.00", close="3601.00", volume="100")
        for i in range(15)
    ] + [TradingCandle(time=bar_ts, open="3600.20", high="3602.10", low="3599.90",
                       close="3601.90", volume="150")]


async def _armed_rt(tmp_path: Path, extra: dict[str, object]) -> tuple[TradingRuntime, int]:
    rt = SimRuntime(_settings(tmp_path))
    rt.store.update_risk_limits(
        TradingRiskLimits.model_validate(
            {"maxLotPerTrade": "0.01", "maxOpenPositions": 1, "maxDailyLossUsd": "10.00",
             "riskValue": "2.00", **extra}
        )
    )
    await rt.market_data.publish_tick(_tick("3601.80"))
    await rt.autopilot.start(TradingAutopilotUpdateRequest(autoExecutePlans=True))
    bar_ts = ((int(utc_now().timestamp()) // 300) - 2) * 300
    bars = _bars(bar_ts)
    rt.market_data.get_candles = lambda tf, count=30: TradingCandlesResponse(  # type: ignore[method-assign]
        instrument="XAUUSD", timeframe=tf, source="exness_ws", items=bars
    )
    return rt, bar_ts


def _put(rt: TradingRuntime, **fields: object) -> None:
    """Partial PUT: PUT merges every field, so only the sent fields change."""
    rt.store.update_risk_limits(TradingRiskLimits.model_validate(fields))


def _arm(rt: TradingRuntime, bar_ts: int, n: int) -> None:
    rt.autopilot._arm_plans_from_cycle(
        plan_visuals=[{"side": "buy", "kind": "breakout", "trigger": 3601.50, "sl": 3599.80,
                       "tp": 3606.00, "confirmTf": "M5"}],
        cfg=rt.store.get_autopilot_config(), wind_down_reason=None,
        open_positions_count=0, cycle_number=n, now_ts=float(bar_ts),
    )


@pytest.mark.asyncio
async def test_executor_skips_too_tight_and_low_rr_but_runs_normal(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    # room = bid 3601.80 - SL 3599.80 = 2.00; spread 0.20 -> floor 15 x 0.20 = 3.00
    rt, bar_ts = await _armed_rt(tmp_path, {"minSlSpreadMultiplier": 15.0})
    _arm(rt, bar_ts, 90)
    tick = _tick("3601.80")
    await rt.market_data.publish_tick(tick)
    assert await rt.active_adapter().list_positions(tick) == []
    assert rt.autopilot._armed_plans == []
    assert "SKIP_SL_TOO_TIGHT" in caplog.text

    # live_rr = 4.00 / 2.20 = 1.82 < 1.9
    _put(rt, minSlSpreadMultiplier=0.0, minLiveRr=1.9)
    _arm(rt, bar_ts, 91)
    await rt.market_data.publish_tick(tick)
    assert await rt.active_adapter().list_positions(tick) == []
    assert "SKIP_LIVE_RR_TOO_LOW" in caplog.text

    # Normal case: gates satisfied -> executes.
    _put(rt, minSlSpreadMultiplier=4.0, minSlAtrMultiplier=0.5, minLiveRr=1.0)
    _arm(rt, bar_ts, 92)
    await rt.market_data.publish_tick(tick)
    assert len(await rt.active_adapter().list_positions(tick)) == 1


@pytest.mark.asyncio
async def test_block_armed_on_llm_timeout_flag(tmp_path: Path) -> None:
    rt, bar_ts = await _armed_rt(tmp_path, {})
    _arm(rt, bar_ts, 93)
    assert rt.autopilot._note_ai_timeout_for_armed_plans() == (1, 0)  # default: keep, revalidate
    rt.autopilot._ai_timeout_streak = 0
    _put(rt, blockArmedOnLlmTimeout=True)
    assert rt.autopilot._note_ai_timeout_for_armed_plans() == (0, 1)
    assert rt.autopilot._armed_plans == []


def test_put_is_full_merge_including_legacy_global_fields(tmp_path: Path) -> None:
    rt = SimRuntime(_settings(tmp_path))
    _put(rt, maxDailyLossUsd="7.50", maxOpenPositions=3, maxQuoteAgeMs=4000,
         maxRiskPerTradeUsd="2.50", breathingR=0.8)
    _put(rt, minLiveRr=1.0)  # unrelated partial PUT must not reset anything
    lim = rt.store.get_risk_limits()
    assert (lim.max_daily_loss_usd, lim.max_open_positions, lim.max_quote_age_ms,
            lim.max_risk_per_trade_usd, lim.breathing_r, lim.min_live_rr) == (
        "7.50", 3, 4000, "2.50", 0.8, 1.0)
    _put(rt, maxRiskPerTradeUsd=None)  # explicit null still clears
    assert rt.store.get_risk_limits().max_risk_per_trade_usd is None
    assert rt.store.get_risk_limits().max_daily_loss_usd == "7.50"
