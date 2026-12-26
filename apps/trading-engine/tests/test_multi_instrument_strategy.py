"""Unit tests for multi-instrument strategy, quant, autopilot, journal, and public chart support."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from app.bot.autopilot import compute_fibonacci_sl_stage
from app.bot.autopilot_context import (
    _parse_prose_plan_clause,
    _valid_xau_num,
    apply_plan_lock,
    build_prompts,
    extract_cycle_plan_visuals,
)
from app.bot.journal import diagnose_trade, evaluate_trade_journal
from app.bot.quant import (
    analyze_timeframe,
    compute_session_liquidity_levels,
    compute_volume_profile,
)
from app.public_chart import _normalize_instrument, _public_commentary
from app.schemas.trading import TradingAutopilotConfig, TradingCandle
from tests.pg import db_url
from tests.sim_broker import SimRuntime


def _make_candles(
    base: float,
    step: float,
    count: int,
    *,
    digits: int,
    start_ts: int = 1_760_000_000,
    tf_sec: int = 300,
) -> list[TradingCandle]:
    candles: list[TradingCandle] = []
    for i in range(count):
        o = base + i * step
        c = o + step * 0.8
        h = max(o, c) + abs(step) * 0.5
        lo = min(o, c) - abs(step) * 0.5
        candles.append(
            TradingCandle(
                time=start_ts + i * tf_sec,
                open=f"{o:.{digits}f}",
                high=f"{h:.{digits}f}",
                low=f"{lo:.{digits}f}",
                close=f"{c:.{digits}f}",
                volume=str(100 + i * 5),
            )
        )
    return candles


def test_fibonacci_sl_stage_scales_across_instruments() -> None:
    # XAUUSD (fib_unit = 1.00)
    offset, stage, allow_below = compute_fibonacci_sl_stage(
        best_move=Decimal("3.00"),
        move_usd=Decimal("3.00"),
        cur_sl_dist=Decimal("2.00"),
        be_offset=Decimal("0.30"),
        instrument="XAUUSD",
    )
    assert stage == "SL+ Fib 3"
    assert offset == Decimal("1.00")
    assert allow_below is False

    # BTCUSD (fib_unit = 100.00) -> 500 move locks 300 (Fib 5)
    btc_offset, btc_stage, btc_below = compute_fibonacci_sl_stage(
        best_move=Decimal("520.00"),
        move_usd=Decimal("510.00"),
        cur_sl_dist=Decimal("200.00"),
        be_offset=Decimal("25.00"),
        instrument="BTCUSD",
    )
    assert btc_stage == "SL+ Fib 5"
    assert btc_offset == Decimal("300.00")
    assert btc_below is False

    # ETHUSD (fib_unit = 10.00) -> 20 move triggers BE+
    eth_offset, eth_stage, eth_below = compute_fibonacci_sl_stage(
        best_move=Decimal("22.00"),
        move_usd=Decimal("16.00"),
        cur_sl_dist=Decimal("15.00"),
        be_offset=Decimal("2.50"),
        instrument="ETHUSD",
    )
    assert eth_stage == "BE+"
    assert eth_offset == Decimal("2.50")
    assert eth_below is False

    # EURUSD (fib_unit = 0.00100, 5 digits) -> 30 pips locks 10 pips; 50 pips locks 30 pips
    eur_off3, eur_st3, _ = compute_fibonacci_sl_stage(
        best_move=Decimal("0.00310"),
        move_usd=Decimal("0.00300"),
        cur_sl_dist=Decimal("0.00150"),
        be_offset=Decimal("0.00020"),
        instrument="EURUSD",
    )
    assert eur_st3 == "SL+ Fib 3"
    assert eur_off3 == Decimal("0.00100")

    eur_off5, eur_st5, _ = compute_fibonacci_sl_stage(
        best_move=Decimal("0.00520"),
        move_usd=Decimal("0.00500"),
        cur_sl_dist=Decimal("0.00150"),
        be_offset=Decimal("0.00020"),
        instrument="EURUSD",
    )
    assert eur_st5 == "SL+ Fib 5"
    assert eur_off5 == Decimal("0.00300")

    # EURUSD SL-Half stage
    eur_half, eur_half_st, eur_allow = compute_fibonacci_sl_stage(
        best_move=Decimal("0.00120"),
        move_usd=Decimal("0.00095"),
        cur_sl_dist=Decimal("0.00200"),
        be_offset=Decimal("0.00020"),
        instrument="EURUSD",
    )
    assert eur_half_st == "SL-Half"
    assert eur_half == Decimal("-0.00100")
    assert eur_allow is True


def test_autopilot_context_price_parser_multi_instrument() -> None:
    # BTCUSD valid & out-of-range
    assert _valid_xau_num(95123.45, instrument="BTCUSD") == 95123.45
    assert _valid_xau_num("1.08500", instrument="BTCUSD") is None
    assert _valid_xau_num(999999.0, instrument="BTCUSD") is None

    # ETHUSD valid & out-of-range
    assert _valid_xau_num(3512.75, instrument="ETHUSD") == 3512.75
    assert _valid_xau_num(50.0, instrument="ETHUSD") is None

    # EURUSD valid (5 digits preserved) & out-of-range
    assert _valid_xau_num("1.08543", instrument="EURUSD") == 1.08543
    assert _valid_xau_num(3600.0, instrument="EURUSD") is None

    # Prose parser for EURUSD & BTCUSD
    eur_plan = _parse_prose_plan_clause(
        "buy",
        "harga pullback ke zona 1.08420 - 1.08480 dan memantul di atas 1.08510",
        instrument="EURUSD",
    )
    assert eur_plan is not None
    assert eur_plan["zoneLow"] == 1.0842
    assert eur_plan["zoneHigh"] == 1.0848
    assert eur_plan["trigger"] == 1.0851

    btc_plan = _parse_prose_plan_clause(
        "sell",
        "ditolak di zona $95200.00 - $95500.00 dengan trigger $95100.00",
        instrument="BTCUSD",
    )
    assert btc_plan is not None
    assert btc_plan["zoneLow"] == 95200.0
    assert btc_plan["zoneHigh"] == 95500.0
    assert btc_plan["trigger"] == 95100.0

    # JSON planVisuals extraction & plan lock for EURUSD
    raw_json = (
        '{"planVisuals": [{"side": "buy", "kind": "pullback_bounce", '
        '"zoneLow": 1.08410, "zoneHigh": 1.08460, "trigger": 1.08460, '
        '"sl": 1.08300, "tp": 1.08750, "invalidation": 1.08290, "maxChaseUsd": 0.00060}]}'
    )
    visuals = extract_cycle_plan_visuals(raw_json, "", [], instrument="EURUSD")
    assert len(visuals) == 1
    assert visuals[0]["trigger"] == 1.0846
    assert visuals[0]["maxChaseUsd"] == 0.0006

    # Plan lock keeps EURUSD levels when AI nudges beyond 0.00030 tolerance
    locked = [{**visuals[0], "lockedAtTs": 1000.0}]
    shifted = [{**visuals[0], "trigger": 1.08520, "zoneLow": 1.08470, "zoneHigh": 1.08520}]
    final, notes = apply_plan_lock(
        shifted, locked, price=1.08500, now_ts=1100.0, instrument="EURUSD"
    )
    assert final[0]["trigger"] == 1.0846
    assert any("Plan Lock BUY" in n for n in notes)


def test_quant_analyze_and_volume_profile_eurusd_and_btcusd() -> None:
    # EURUSD 5-digit precision
    eur_bars = _make_candles(1.08200, 0.00025, 45, digits=5, tf_sec=300)
    eur_ind = analyze_timeframe("M5", eur_bars, instrument="EURUSD")
    eur_dict = eur_ind.to_dict()
    assert eur_ind.point_digits == 5
    assert isinstance(eur_dict["lastClose"], str)
    assert len(eur_dict["lastClose"].split(".")[1]) == 5
    assert isinstance(eur_dict["ema20"], str)
    assert len(eur_dict["ema20"].split(".")[1]) == 5

    eur_vp = compute_volume_profile(eur_bars, instrument="EURUSD")
    assert eur_vp is not None
    assert 1.08000 <= float(eur_vp["poc"]) <= 1.10000
    assert float(eur_vp["vah"]) >= float(eur_vp["poc"]) >= float(eur_vp["val"])

    # Session liquidity preserves 5 digits on EURUSD
    eur_h1 = _make_candles(1.08200, 0.00030, 30, digits=5, start_ts=1_760_000_000, tf_sec=3600)
    now_dt = datetime.fromtimestamp(eur_h1[-1].time + 3600, tz=UTC)
    sess = compute_session_liquidity_levels(eur_h1, now_dt, instrument="EURUSD")
    assert sess
    first_level = next(v for v in sess.values() if v is not None)
    assert len(first_level.split(".")[1]) == 5

    # BTCUSD scaled levels
    btc_bars = _make_candles(94000.00, 80.00, 45, digits=2, tf_sec=300)
    btc_ind = analyze_timeframe("M5", btc_bars, instrument="BTCUSD")
    assert btc_ind.point_digits == 2
    assert btc_ind.atr_14 is not None and btc_ind.atr_14 > Decimal("50")

    btc_vp = compute_volume_profile(btc_bars, instrument="BTCUSD")
    assert btc_vp is not None
    assert 93500.0 <= float(btc_vp["poc"]) <= 98500.0


def test_build_prompts_dynamic_instrument_and_xau_compat() -> None:
    cfg = TradingAutopilotConfig()
    base_belt = {
        "maxLotPerOrder": "0.05",
        "maxOpenPositions": 2,
        "maxDailyLossUsd": "50.00",
        "dailyLossSoFarUsd": "0.00",
        "committedOpenAndPendingRiskUsd": "0.00",
        "dailyLossRemainingUsd": "50.00",
        "maxEntryDriftUsd": "0.60",
    }

    # XAUUSD preserves exact legacy labels
    xau_sys, xau_user = build_prompts({"instrument": "XAUUSD", "safetyBelt": base_belt}, cfg)
    assert "XAU/USD" in xau_sys
    assert "LIVE_XAUUSD_TELEMETRY_JSON" in xau_sys
    assert "LIVE_XAUUSD_TELEMETRY_JSON:" in xau_user

    # BTCUSD renders dynamic name, telemetry tag, and scaled Fib steps
    btc_belt = {**base_belt, "maxEntryDriftUsd": "60.00"}
    btc_sys, btc_user = build_prompts({"instrument": "BTCUSD", "safetyBelt": btc_belt}, cfg)
    assert "BTC/USD" in btc_sys
    assert "LIVE_BTCUSD_TELEMETRY_JSON" in btc_sys
    assert "LIVE_BTCUSD_TELEMETRY_JSON:" in btc_user
    assert "$300→+$100" in btc_sys
    assert "LIVE_XAUUSD_TELEMETRY_JSON" not in btc_user

    # EURUSD renders dynamic name, telemetry tag, and 5-digit thresholds
    eur_belt = {**base_belt, "maxEntryDriftUsd": "0.00060"}
    eur_sys, eur_user = build_prompts({"instrument": "EURUSD", "safetyBelt": eur_belt}, cfg)
    assert "EUR/USD" in eur_sys
    assert "LIVE_EURUSD_TELEMETRY_JSON" in eur_sys
    assert "LIVE_EURUSD_TELEMETRY_JSON:" in eur_user
    assert "0.00300→+0.00100" in eur_sys


def test_journal_and_public_chart_multi_instrument() -> None:
    # BTCUSD spread $25 is normal (warn is $35); $40 triggers wide_spread_entry
    tags_ok, _ = diagnose_trade(
        side="buy", pnl_usd=-5.0, close_kind="sl", spread_usd=25.0, instrument="BTCUSD"
    )
    assert "wide_spread_entry" not in tags_ok
    tags_wide, _ = diagnose_trade(
        side="buy", pnl_usd=-5.0, close_kind="sl", spread_usd=40.0, instrument="BTCUSD"
    )
    assert "wide_spread_entry" in tags_wide

    # EURUSD spread 0.00030 > 0.00025 triggers wide_spread_entry
    eur_tags, _ = diagnose_trade(
        side="sell", pnl_usd=-3.0, close_kind="sl", spread_usd=0.00030, instrument="EURUSD"
    )
    assert "wide_spread_entry" in eur_tags

    summary = evaluate_trade_journal(
        [{"pnlUsd": -5.0, "mistakeTags": ["sl_too_tight"]}],
        instrument="ETHUSD",
    )
    assert "ETH/USD" in summary["topMistakes"][0]["fixRecommendation"]

    # Public chart normalization & suffix stripping
    assert _normalize_instrument("BTCUSDm") == "BTCUSD"
    assert _normalize_instrument("ETHUSDc") == "ETHUSD"
    assert _normalize_instrument("EURUSDz") == "EURUSD"
    assert _normalize_instrument("XAUUSDm") == "XAUUSD"
    commentary = _public_commentary("**Kondisi Pasar:** BTCUSDm menguat di atas support.")
    assert commentary is not None
    assert commentary.market is not None
    assert "BTCUSD " in commentary.market and "BTCUSDm" not in commentary.market


def test_universal_contract_math_and_r_multiple_fibonacci_stage() -> None:
    from app.instruments import (
        pnl_usd,
        price_distance_for_usd,
        spread_cost_usd,
        value_per_price_unit,
    )

    assert value_per_price_unit("XAUUSD", Decimal("0.01")) == Decimal("1.00")
    assert value_per_price_unit("BTCUSD", Decimal("0.01")) == Decimal("0.01")
    assert value_per_price_unit("ETHUSD", Decimal("0.10")) == Decimal("0.10")
    assert value_per_price_unit("EURUSD", Decimal("0.01")) == Decimal("1000.00")

    assert pnl_usd("BTCUSD", Decimal("6.40"), Decimal("0.01")) == Decimal("0.0640")
    assert price_distance_for_usd("EURUSD", Decimal("2.00"), Decimal("0.01")) == Decimal(
        "0.00200"
    )
    assert spread_cost_usd("BTCUSD", Decimal("6.40"), Decimal("0.01")) == Decimal("0.0640")

    # R-multiple scaling on ETHUSD 0.10 lot where initial SL is $8 price ($0.80 risk < $1 unit):
    # At +1.5R (+$12 price = +$1.20 profit), Fibonacci SL+ must lock +0.5R (+$4 price)
    lock, stage, allow_below_be = compute_fibonacci_sl_stage(
        best_move=Decimal("12.00"),
        move_usd=Decimal("1.20"),
        cur_sl_dist=Decimal("8.00"),
        be_offset=Decimal("0.20"),
        instrument="ETHUSD",
        contract_size=Decimal("1"),
        volume=Decimal("0.10"),
        initial_sl_dist=Decimal("8.00"),
    )
    assert stage == "SL+ Fib +0.5R"
    assert lock == Decimal("4.00")
    assert allow_below_be is False


def test_build_prompts_hides_hybrid_pullback_when_pending_disabled() -> None:
    cfg = TradingAutopilotConfig(allowPendingOrders=False)
    belt = {
        "maxLotPerOrder": "0.01",
        "maxOpenPositions": 1,
        "maxDailyLossUsd": "7.50",
        "dailyLossSoFarUsd": "0.00",
        "committedOpenAndPendingRiskUsd": "0.00",
        "dailyLossRemainingUsd": "7.50",
        "maxRiskPerTradeUsd": "3.00",
        "maxLotPerTrade": "0.01",
        "maxSpreadUsd": "0.35",
        "maxEntryDriftUsd": "0.60",
        "allowPendingOrders": False,
    }
    sys_no, usr_no = build_prompts({"instrument": "XAUUSD", "safetyBelt": belt}, cfg)
    assert "Hybrid Timed Pullback Limit" not in sys_no
    assert '"action": "place_order"' not in sys_no
    assert "Pending Orders Disabled" in sys_no
    assert "`open_position`" in sys_no
    assert "allowPendingOrders == false" in sys_no
    assert '"allowPendingOrders":false' in usr_no


def test_autopilot_run_cycle_skips_when_market_closed(tmp_path) -> None:
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.config import Settings
    from app.domain import TickSnapshot
    from app.schemas.trading import TradingAccount

    rt = SimRuntime(
        Settings(
            env="test",
            log_level="INFO",
            http_host="127.0.0.1",
            http_port=8091,
            data_dir=tmp_path,
            database_url=db_url(tmp_path),
            instrument="EURUSD",
            exness_discovery_base_url="https://api.example.com",
            exness_api_key="",
            exness_api_secret="",
            exness_account_id="",
            egress_proxy_url="",
            hermes_base_url="http://127.0.0.1:8080",
            hermes_api_key="tok",  # noqa: S106
            hermes_model="m",
        )
    )
    sat_utc = datetime(2026, 6, 13, 12, 0, tzinfo=UTC)
    acct = TradingAccount(
        mode="real",
        accountType="standard",
        currency="USD",
        accountUnitsPerUsd="1",
        contractSize="100000",
        leverage=2000,
        balance="100.00",
        equity="100.00",
        usedMargin="0.00",
        freeMargin="100.00",
        marginLevelPct=None,
        floatingPnl="0.00",
        realizedPnlToday="0.00",
        dailyDrawdownPct="0.00",
        dailyProfitPct="0.00",
        marginCallLevelPct="60.00",
        stopOutLevelPct="0.00",
        openPositionsCount=0,
        revision=0,
        updatedAt=sat_utc,
    )
    rt.store.set_autopilot_enabled(True, reason="test")

    async def _run():
        await rt.set_instrument("EURUSD")
        rt.real = SimpleNamespace(  # type: ignore[assignment]
            mode="real",
            get_account=AsyncMock(return_value=acct),
            list_positions=AsyncMock(return_value=[]),
            list_orders=AsyncMock(return_value=[]),
        )
        await rt.market_data.publish_tick(
            TickSnapshot(
                instrument="EURUSD",
                bid=Decimal("1.08500"),
                ask=Decimal("1.08510"),
                point_digits=5,
                source_timestamp=sat_utc,
                observed_at=sat_utc,
                source="exness_ws",
            )
        )
        return await rt.autopilot.run_cycle_once(now=sat_utc)

    log_item = asyncio.run(_run())
    assert log_item is not None
    assert log_item.status == "skipped"
    assert log_item.receipts == ["MARKET_CLOSED:closed_weekend:EURUSD"]
