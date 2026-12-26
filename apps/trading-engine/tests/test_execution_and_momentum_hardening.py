"""Tests for execution drift protection, pending order validation, committed risk budget,
AI SL tighten-only guard, tick-level best-price tracking, momentum telemetry, and spread precision.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from app.bot.autopilot_context import build_context
from app.bot.quant import analyze_timeframe
from app.config import Settings
from app.domain import TickSnapshot, utc_now
from app.schemas.trading import (
    TradingAutopilotUpdateRequest,
    TradingCandle,
    TradingModifyOrderRequest,
    TradingOpenPositionRequest,
    TradingPlaceOrderRequest,
    TradingQuote,
)
from tests.pg import db_url
from tests.sim_broker import SimRuntime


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
        hermes_model="hermes-agent",
    )


def _tick(bid: str, ask: str | None = None, *, digits: int = 3) -> TickSnapshot:
    b = Decimal(bid)
    a = Decimal(ask) if ask is not None else b + Decimal("0.200")
    now = utc_now()
    return TickSnapshot(
        instrument="XAUUSD",
        bid=b,
        ask=a,
        point_digits=digits,
        source_timestamp=now,
        observed_at=now,
        source="exness_ws",
    )


@pytest.mark.asyncio
async def test_market_entry_blocked_when_live_quote_drifts_after_ai_decision(
    tmp_path: Path,
) -> None:
    """Reproduces the -$5.76 audit case: quote jumps +$2.17 while AI is thinking."""
    rt = SimRuntime(_settings(tmp_path))
    rt.store.update_risk_limits(
        rt.store.get_risk_limits().model_copy(
            update={
                "max_open_positions": 1,
                "max_daily_loss_usd": "10.00",
                "max_risk_per_trade_usd": "3.50",
                "max_entry_drift_usd": "0.60",
            }
        )
    )
    await rt.market_data.publish_tick(_tick("3636.068", "3636.268"))
    await rt.autopilot.start()

    async def fake_ai(_sys: str, _user: str) -> tuple[str, str]:
        # Simulate 30s latency where XAU/USD jumps +$2.17 before execution
        await rt.market_data.publish_tick(_tick("3638.240", "3638.440"))
        return "mock", json.dumps(
            {
                "analysis": (
                    "- **Kondisi Pasar:** M5 bullish.\n"
                    "- **Status Posisi:** Flat.\n"
                    "- **Keputusan:** BUY."
                ),
                "strategy": "trend_pullback",
                "actions": [
                    {
                        "action": "open_position",
                        "side": "buy",
                        "volume": "0.01",
                        "stopLoss": "3632.800",
                        "takeProfit": "3641.700",
                        "reason": "M5 continuation",
                    }
                ],
            }
        )

    rt.autopilot.set_decision_fn(fake_ai)
    log = await rt.autopilot.run_cycle_once()
    assert log is not None
    # Python sizing prices the drifted entry first: the $5.64 structural stop cannot fit the
    # $3.50 per-trade cap even at the minimum lot, so the setup is skipped before any order.
    assert any("dilewati (SKIP)" in r and "lot minimum" in r for r in log.receipts)
    assert await rt.active_adapter().list_positions(rt.market_data.latest_tick) == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("generic_pending_rules")
async def test_pending_order_direction_validation_blocks_instant_falling_knife_fill(
    tmp_path: Path,
) -> None:
    """Reproduces the -$3.05 audit case: buy limit above live ask is rejected."""
    rt = SimRuntime(_settings(tmp_path))
    rt.store.update_risk_limits(
        rt.store.get_risk_limits().model_copy(
            update={
                "max_open_positions": 1,
                "max_daily_loss_usd": "10.00",
                "allow_pending_orders": True,
            }
        )
    )
    await rt.market_data.publish_tick(_tick("3637.553", "3637.753"))

    # Buy limit at 3638.50 when ask is already 3637.753 -> MUST be blocked
    d_bad, ack_bad = await rt.place_order_guarded(
        TradingPlaceOrderRequest(
            instrument="XAUUSD",
            orderType="limit",
            side="buy",
            volume="0.01",
            price="3638.500",
            stopLoss="3635.200",
            takeProfit="3644.000",
        ),
        source="ai_agent",
    )
    assert not d_bad.allowed and ack_bad is None
    assert any("INVALID_PENDING_PRICE" in r for r in d_bad.reasons)

    # Buy limit strictly below ask (3636.500 < 3637.753) -> allowed
    d_ok, ack_ok = await rt.place_order_guarded(
        TradingPlaceOrderRequest(
            instrument="XAUUSD",
            orderType="limit",
            side="buy",
            volume="0.01",
            price="3636.500",
            stopLoss="3633.500",
            takeProfit="3642.500",
        ),
        source="ai_agent",
    )
    assert d_ok.allowed and ack_ok is not None


@pytest.mark.asyncio
@pytest.mark.usefixtures("generic_pending_rules")
async def test_committed_risk_budget_and_pending_modify_enforcement(tmp_path: Path) -> None:
    """Committed risk from open/pending orders reduces remaining daily budget."""
    rt = SimRuntime(_settings(tmp_path))
    rt.store.update_risk_limits(
        rt.store.get_risk_limits().model_copy(
            update={
                "max_open_positions": 2,
                "max_risk_positions": 2,
                "max_total_lots": "0.02",
                "max_daily_loss_usd": "5.00",
                "max_spread_usd": "0.35",
                "allow_pending_orders": True,
            }
        )
    )
    # Wide spread ($0.50 > $0.35) blocked
    await rt.market_data.publish_tick(_tick("3630.000", "3630.500"))
    d_sp, _ = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="XAUUSD",
            side="buy",
            volume="0.01",
            stopLoss="3627.500",
        ),
        source="ai_agent",
    )
    assert not d_sp.allowed
    assert any("SPREAD_TOO_WIDE" in r for r in d_sp.reasons)

    # Normal spread ($0.20 <= $0.35): open position with $3.00 SL risk
    await rt.market_data.publish_tick(_tick("3630.000", "3630.200"))
    d1, ack1 = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="XAUUSD",
            side="buy",
            volume="0.01",
            stopLoss="3627.200",
        ),
        source="ai_agent",
    )
    assert d1.allowed and ack1 is not None

    # Second pending order with $2.50 risk exceeds remaining $2.00 budget ($5.00 - $3.00)
    d2, ack2 = await rt.place_order_guarded(
        TradingPlaceOrderRequest(
            instrument="XAUUSD",
            orderType="limit",
            side="buy",
            volume="0.01",
            price="3629.000",
            stopLoss="3626.500",
        ),
        source="ai_agent",
    )
    assert not d2.allowed and ack2 is None
    assert any("ENTRY_STOP_RISK_EXCEEDS_BUDGET" in r for r in d2.reasons)

    # Pending order with $1.50 risk fits in remaining $2.00 budget
    d3, ack3 = await rt.place_order_guarded(
        TradingPlaceOrderRequest(
            instrument="XAUUSD",
            orderType="limit",
            side="buy",
            volume="0.01",
            price="3629.000",
            stopLoss="3627.500",
        ),
        source="ai_agent",
    )
    assert d3.allowed and ack3 is not None and ack3.order_id is not None

    # Modifying that pending order to widen SL to $3.00 risk is blocked
    d_mod, ack_mod = await rt.modify_order_guarded(
        ack3.order_id,
        TradingModifyOrderRequest(stopLoss="3626.000"),
        source="ai_agent",
    )
    assert not d_mod.allowed and ack_mod is None
    assert any("ENTRY_STOP_RISK_EXCEEDS_BUDGET" in r for r in d_mod.reasons)


@pytest.mark.asyncio
async def test_ai_sl_tighten_only_guard_and_clear_error_message(tmp_path: Path) -> None:
    """AI may tighten SL but never widen it; invalid SL vs live price reports current_price."""
    rt = SimRuntime(_settings(tmp_path))
    rt.store.update_risk_limits(
        rt.store.get_risk_limits().model_copy(update={"max_daily_loss_usd": "10.00"})
    )
    await rt.market_data.publish_tick(_tick("3640.000", "3640.200"))
    d, ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="XAUUSD",
            side="sell",
            volume="0.01",
            stopLoss="3643.000",
            takeProfit="3633.000",
        ),
        source="ai_agent",
    )
    assert d.allowed and ack is not None and ack.order_id is not None

    # AI tries to widen SL from 3643.000 -> 3644.000 -> blocked
    d_widen, _ = await rt.modify_order_guarded(
        ack.order_id,
        TradingModifyOrderRequest(stopLoss="3644.000"),
        source="ai_agent",
    )
    assert not d_widen.allowed
    assert any("SL_WIDENING_BLOCKED" in r for r in d_widen.reasons)

    # Price drops to 3638.000 / 3638.200; AI sets SL below ask (3638.000) -> clear current_price msg
    await rt.market_data.publish_tick(_tick("3638.000", "3638.200"))
    d_invalid, _ = await rt.modify_order_guarded(
        ack.order_id,
        TradingModifyOrderRequest(stopLoss="3638.000"),
        source="ai_agent",
    )
    assert not d_invalid.allowed
    assert any("sell_sl_must_be_above_current_price" in r for r in d_invalid.reasons)

    # AI tightens SL into profit (3639.000 < 3643.000 and > ask 3638.200) -> allowed
    d_tighten, ack_tighten = await rt.modify_order_guarded(
        ack.order_id,
        TradingModifyOrderRequest(stopLoss="3639.000"),
        source="ai_agent",
    )
    assert d_tighten.allowed and ack_tighten is not None


@pytest.mark.asyncio
async def test_tick_level_best_price_tracking_and_momentum_context(tmp_path: Path) -> None:
    """on_tick records bestObservedPrice between AI cycles; quant exposes momentum & structure."""
    rt = SimRuntime(_settings(tmp_path))
    rt.store.update_risk_limits(
        rt.store.get_risk_limits().model_copy(update={"max_daily_loss_usd": "10.00"})
    )
    await rt.market_data.publish_tick(_tick("3650.000", "3650.200"))
    # Ratchet off: the +$3.30 peak would lock SL above the 3652.000 pullback and close the trade.
    await rt.autopilot.start(TradingAutopilotUpdateRequest(fastProfitGuard=False))

    d, ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="XAUUSD",
            side="buy",
            volume="0.01",
            stopLoss="3647.200",
            takeProfit="3657.200",
        ),
        source="ai_agent",
    )
    assert d.allowed and ack is not None and ack.position_id is not None

    # Price spikes to 3653.500 (+$3.30) then pulls back to 3652.000 (+$1.80) before cycle runs
    await rt.market_data.publish_tick(_tick("3653.500", "3653.700"))
    await rt.market_data.publish_tick(_tick("3652.000", "3652.200"))

    track = rt.autopilot.position_tracks[ack.position_id]
    assert track.best_price == Decimal("3653.500")
    assert track.max_profit_usd == Decimal("3.30")

    ctx = await build_context(
        rt,
        cfg=rt.store.get_autopilot_config(),
        tracks=rt.autopilot.position_tracks,
        phase="active",
        wind_down_reason=None,
        effective_interval_seconds=20,
    )
    pos_ctx = ctx["openPositions"][0]
    assert pos_ctx["bestObservedPrice"] == "3653.500"
    assert pos_ctx["pullbackFromBestPriceUsd"] == 1.5
    assert "roomToStructure" in ctx
    assert "dailyPivot" in ctx
    assert "H4" in ctx["recentCandles"]
    assert "committedOpenAndPendingRiskUsd" in ctx["safetyBelt"]


def test_quant_momentum_telemetry_and_three_digit_quote_spread() -> None:
    base_ts = int((datetime.now(UTC) - timedelta(hours=3)).timestamp())
    candles = []
    px = Decimal("3600.00")
    for i in range(30):
        o = px
        c = px + Decimal("0.80")
        h = c + Decimal("0.20")
        lo = o - Decimal("0.10")
        candles.append(
            TradingCandle(
                time=base_ts + i * 300,
                open=f"{o:.2f}",
                high=f"{h:.2f}",
                low=f"{lo:.2f}",
                close=f"{c:.2f}",
            )
        )
        px = c

    ind = analyze_timeframe("M5", candles).to_dict()
    assert ind["ema20Slope"] is not None and str(ind["ema20Slope"]).startswith("+")
    assert ind["distanceFromEma20Usd"] is not None
    assert ind["swingHigh"] is not None and ind["swingLow"] is not None
    assert ind["momentumStreak"] == 10
    assert Decimal(str(ind["lastBodyRatio"])) > Decimal("0.70")

    # 3-digit XAU/USD quote: 200 points = $0.200 (not $2.00)
    now = utc_now()
    q = TradingQuote(
        instrument="XAUUSD",
        bid="3636.068",
        ask="3636.268",
        spreadPoints="200.00",
        sourceTimestamp=now,
        observedAt=now,
        ageMs=10,
        isStale=False,
    )
    assert q.spread_usd == "0.200"


@pytest.mark.asyncio
async def test_real_account_tracks_realized_pnl_today_and_enforces_daily_loss_cap(
    tmp_path: Path,
) -> None:
    """Real Exness accounts must track realized daily loss from day_start_equity."""
    from types import SimpleNamespace

    from app.domain import InstrumentSpec
    from app.exness.client import ExnessRealAdapter
    from app.risk.guard import HardRiskGuard, RiskEvaluationInput

    rt = SimRuntime(_settings(tmp_path))
    rt.store.update_risk_limits(
        rt.store.get_risk_limits().model_copy(
            update={"max_daily_loss_usd": "3.00", "max_open_positions": 1}
        )
    )
    snapshots = [
        {
            "account_state": {"balance": "13.75", "equity": "13.75", "used_margin": "0.00"},
            "positions": [],
            "orders": [],
        },
        {
            "account_state": {"balance": "10.75", "equity": "10.75", "used_margin": "0.00"},
            "positions": [],
            "orders": [],
        },
    ]
    idx = {"n": 0}

    async def fake_snapshot() -> dict[str, object]:
        cur = snapshots[min(idx["n"], len(snapshots) - 1)]
        idx["n"] += 1
        return cur

    async def fake_deals_history(**_kwargs: object) -> dict[str, object]:
        deals = [{"type": "close", "profit": "-3.00"}] if idx["n"] >= 2 else []
        return {"deals": deals}

    fake_rest = SimpleNamespace(
        account_id="test-account",
        get_deals_history=fake_deals_history,
        instrument_spec=InstrumentSpec(point_digits=3),
        _account_settings={
            "leverage": "1:2000",
            "currency": "USD",
            "margin_call_level": "60",
            "stopout_level": "0",
        },
        get_trading_state_snapshot=fake_snapshot,
    )
    adapter = ExnessRealAdapter(fake_rest, store=rt.store, snapshot_ttl_seconds=0.0)  # type: ignore[arg-type]
    tick = _tick("3640.000", "3640.200")

    acct_start = await adapter.get_account(tick)
    assert acct_start.realized_pnl_today == "0.00"

    # After losing $3.00 realized today (balance drops from $13.75 -> $10.75)
    adapter.invalidate_cache()
    acct_after_loss = await adapter.get_account(tick)
    assert acct_after_loss.realized_pnl_today == "-3.00"

    guard = HardRiskGuard(rt.store, rt.kill_switch)
    decision = guard.evaluate(
        RiskEvaluationInput(
            instrument="XAUUSD",
            side="buy",
            volume="0.01",
            stop_loss="3638.500",
            source="ai_agent",
        ),
        account=acct_after_loss,
        quote=tick,
    )
    assert not decision.allowed
    assert any("DAILY_LOSS_LIMIT_REACHED" in r for r in decision.reasons)


@pytest.mark.parametrize(
    ("deals", "expected"),
    [
        ([("sl", "-2.00"), ("stop_out", "-1.00")], "-3.00"),  # stop exits count as losses
        ([("close", "-3.00"), ("tp", "5.00")], "-3.00"),  # a TP profit never offsets
        ([("close", "1.00"), ("sl", "0.50")], "1.00"),  # nor does a locked-profit stop
    ],
)
@pytest.mark.asyncio
async def test_real_daily_pnl_counts_stop_exit_losses(
    deals: list[tuple[str, str]], expected: str
) -> None:
    from types import SimpleNamespace

    from app.exness.client import ExnessRealAdapter

    async def history(**_kwargs: object) -> dict[str, object]:
        return {"deals": [{"type": kind, "profit": profit} for kind, profit in deals]}

    fake_rest = SimpleNamespace(account_id="test-account", get_deals_history=history)
    adapter = ExnessRealAdapter(fake_rest, store=None)  # type: ignore[arg-type]
    total = await adapter._realized_pnl_today("USD")  # noqa: SLF001
    assert total == Decimal(expected)


def test_fvg_and_consequent_encroachment_detection_and_invalidation() -> None:
    from app.bot.quant import detect_active_fvgs

    # Bullish FVG: c0.high = 3641.00, c2.low = 3643.00 -> size $2.00, CE = 3642.00
    bull_candles = [
        TradingCandle(time=1000, open="3640.00", high="3641.00", low="3639.50", close="3640.80"),
        TradingCandle(time=1300, open="3640.80", high="3643.50", low="3640.70", close="3643.40"),
        TradingCandle(time=1600, open="3643.40", high="3644.50", low="3643.00", close="3644.20"),
    ]
    bull, bear = detect_active_fvgs("M5", bull_candles)
    assert bull is not None and bear is None
    assert bull.low == Decimal("3641.00")
    assert bull.high == Decimal("3643.00")
    assert bull.ce == Decimal("3642.00")
    assert bull.size_usd == Decimal("2.00")

    # Subsequent candle closes below gap low (3640.50 < 3641.00) -> FVG invalidated
    invalidated_candles = [
        *bull_candles,
        TradingCandle(time=1900, open="3644.00", high="3644.10", low="3640.20", close="3640.50"),
    ]
    bull_after, _ = detect_active_fvgs("M5", invalidated_candles)
    assert bull_after is None

    # Bearish FVG: c0.low = 3650.00, c2.high = 3648.00 -> size $2.00, CE = 3649.00
    bear_candles = [
        TradingCandle(time=1000, open="3651.00", high="3651.50", low="3650.00", close="3650.20"),
        TradingCandle(time=1300, open="3650.20", high="3650.30", low="3647.50", close="3647.60"),
        TradingCandle(time=1600, open="3647.60", high="3648.00", low="3646.80", close="3647.00"),
    ]
    bull2, bear2 = detect_active_fvgs("M5", bear_candles)
    assert bull2 is None and bear2 is not None
    assert bear2.low == Decimal("3648.00")
    assert bear2.high == Decimal("3650.00")
    assert bear2.ce == Decimal("3649.00")


def test_high_signal_candle_patterns_sweep_displacement_inside_bar() -> None:
    from app.bot.quant import detect_candle_structure

    # 1. Bullish liquidity sweep: prior swing low at 3640.00, last bar sweeps 3638.50
    # and closes back above 3640.00 with lower wick >= 40% of range.
    sweep_candles = [
        TradingCandle(
            time=1000 + i * 300,
            open="3641.00",
            high="3642.00",
            low="3640.00",
            close="3641.20",
        )
        for i in range(6)
    ] + [
        TradingCandle(time=3000, open="3640.80", high="3641.60", low="3638.50", close="3641.40"),
    ]
    assert (
        detect_candle_structure(sweep_candles, atr14=Decimal("2.00"))
        == "bullish_liquidity_sweep"
    )

    # 2. Bearish liquidity sweep: prior swing high at 3650.00, last bar sweeps 3651.80
    # and closes back below 3650.00 with upper wick >= 40% of range.
    bear_sweep = [
        TradingCandle(
            time=1000 + i * 300,
            open="3649.00",
            high="3650.00",
            low="3648.00",
            close="3648.80",
        )
        for i in range(6)
    ] + [
        TradingCandle(time=3000, open="3649.20", high="3651.80", low="3648.50", close="3648.90"),
    ]
    assert (
        detect_candle_structure(bear_sweep, atr14=Decimal("2.00"))
        == "bearish_liquidity_sweep"
    )

    # 3. Bullish displacement: body >= 75% of range and range >= 1.2x ATR14 (1.2 * 2.00 = 2.40).
    disp_bull = [
        TradingCandle(time=1000, open="3640.00", high="3641.00", low="3639.50", close="3640.50"),
        TradingCandle(time=1300, open="3640.50", high="3643.80", low="3640.40", close="3643.60"),
    ]
    assert detect_candle_structure(disp_bull, atr14=Decimal("2.00")) == "bullish_displacement"

    # 4. Bearish displacement:
    disp_bear = [
        TradingCandle(time=1000, open="3645.00", high="3645.50", low="3644.00", close="3644.50"),
        TradingCandle(time=1300, open="3644.50", high="3644.60", low="3641.00", close="3641.20"),
    ]
    assert detect_candle_structure(disp_bear, atr14=Decimal("2.00")) == "bearish_displacement"

    # 5. Inside bar: high <= prev.high and low >= prev.low
    inside = [
        TradingCandle(time=1000, open="3640.00", high="3644.00", low="3639.00", close="3643.00"),
        TradingCandle(time=1300, open="3642.00", high="3643.20", low="3641.00", close="3641.80"),
    ]
    assert detect_candle_structure(inside, atr14=Decimal("3.00")) == "inside_bar"


@pytest.mark.asyncio
async def test_exness_real_adapter_caches_candles_within_ttl() -> None:
    from types import SimpleNamespace

    from app.domain import InstrumentSpec
    from app.exness.client import ExnessRealAdapter

    calls = {"n": 0}

    async def fake_get_candles(*args: object, **kwargs: object) -> list[dict[str, object]]:
        calls["n"] += 1
        return [
            {
                "time": "2026-04-01T10:00:00Z",
                "open": "3640.000",
                "high": "3642.000",
                "low": "3639.000",
                "close": "3641.500",
                "volume": 100,
            }
        ]

    fake_rest = SimpleNamespace(
        instrument_spec=InstrumentSpec(point_digits=3),
        rate_limiter=SimpleNamespace(get_operation_constant=lambda *a, **k: 1000),
        get_candles=fake_get_candles,
    )
    adapter = ExnessRealAdapter(fake_rest)  # type: ignore[arg-type]

    r1 = await adapter.get_candles("H4", count=120)
    r2 = await adapter.get_candles("H4", count=120)
    assert len(r1.items) == 1
    assert r2.items == r1.items
    assert calls["n"] == 1


def test_public_commentary_parses_four_section_divided_format() -> None:
    from app.public_chart import _public_commentary

    raw = (
        "**Kondisi Pasar:**\n"
        "Harga emas bergerak naik tipis di $3642.50 dengan spread $0.18.\n\n"
        "---\n\n"
        "**Analisa:**\n"
        "M15 menunjukkan bullish liquidity sweep di area support $3639.00.\n\n"
        "---\n\n"
        "**Planning:**\n"
        "- **Buy jika** harga pullback ke FVG $3640.50 dan muncul candle naik.\n"
        "- **Sell jika** harga jebol di bawah $3638.00.\n\n"
        "---\n\n"
        "**STATUS:** Belum ada posisi terbuka, menunggu konfirmasi (WAIT)."
    )
    parsed = _public_commentary(raw)
    assert parsed is not None
    assert parsed.market is not None and "bullish liquidity sweep" in parsed.market
    assert parsed.decision is not None and "Buy jika" in parsed.decision
    assert parsed.positions is not None and "WAIT" in parsed.positions


@pytest.mark.asyncio
async def test_hard_news_blackout_blocks_ai_entries_only(tmp_path: Path) -> None:
    from app.schemas.trading import TradingCalendarEvent

    rt = SimRuntime(_settings(tmp_path))
    await rt.market_data.publish_tick(_tick("3650.000", "3650.200"))

    # Inject a CPI release 5 minutes from now (inside 15m before / 10m after window)
    cpi_ts = int((utc_now() + timedelta(minutes=5)).timestamp())
    rt.economic_calendar._events["BLS"] = [
        TradingCalendarEvent(source="BLS", name="CPI", time=cpi_ts)
    ]

    d_open, ack_open = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="XAUUSD",
            side="buy",
            volume="0.01",
            stopLoss="3647.000",
            takeProfit="3655.000",
        ),
        source="ai_agent",
    )
    assert not d_open.allowed and ack_open is None
    assert any("HIGH_IMPACT_NEWS_BLACKOUT" in r and "CPI" in r for r in d_open.reasons)

    d_lim, ack_lim = await rt.place_order_guarded(
        TradingPlaceOrderRequest(
            instrument="XAUUSD",
            orderType="limit",
            side="buy",
            volume="0.01",
            price="3648.000",
            stopLoss="3645.000",
            takeProfit="3655.000",
        ),
        source="ai_agent",
    )
    assert not d_lim.allowed and ack_lim is None
    assert any("HIGH_IMPACT_NEWS_BLACKOUT" in r for r in d_lim.reasons)

    # Manual user override is still allowed
    d_manual, ack_manual = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="XAUUSD",
            side="buy",
            volume="0.01",
            stopLoss="3647.000",
            takeProfit="3655.000",
        ),
        source="manual",
    )
    assert d_manual.allowed and ack_manual is not None


def test_session_liquidity_levels_and_h4_resampling() -> None:
    from app.bot.autopilot_context import _resample_candles
    from app.bot.quant import compute_session_liquidity_levels

    now = datetime(2026, 4, 2, 12, 30, tzinfo=UTC)
    prev_day_start = int(datetime(2026, 4, 1, 0, 0, tzinfo=UTC).timestamp())
    today_start = int(datetime(2026, 4, 2, 0, 0, tzinfo=UTC).timestamp())

    h1_bars = [
        # Previous day (2026-04-01) H1 bars: low 3610.00, high 3640.00
        TradingCandle(
            time=prev_day_start + h * 3600,
            open="3620.00",
            high="3640.00" if h == 14 else "3630.00",
            low="3610.00" if h == 3 else "3618.00",
            close="3625.00",
        )
        for h in range(24)
    ] + [
        # Today Asia (00..07 UTC): low 3622.00, high 3635.00
        TradingCandle(
            time=today_start + h * 3600,
            open="3625.00",
            high="3635.00" if h == 5 else "3631.00",
            low="3622.00" if h == 2 else "3624.00",
            close="3629.00",
        )
        for h in range(8)
    ] + [
        # Today London (08..11 UTC): low 3628.00, high 3648.00
        TradingCandle(
            time=today_start + h * 3600,
            open="3630.00",
            high="3648.00" if h == 10 else "3642.00",
            low="3628.00" if h == 8 else "3631.00",
            close="3644.00",
        )
        for h in range(8, 12)
    ]

    levels = compute_session_liquidity_levels(h1_bars, now)
    assert levels["prevDayHigh"] == "3640.00"
    assert levels["prevDayLow"] == "3610.00"
    assert levels["asiaHigh"] == "3635.00"
    assert levels["asiaLow"] == "3622.00"
    assert levels["londonHigh"] == "3648.00"
    assert levels["londonLow"] == "3628.00"

    # Resample closed H1 bars -> H4 bars (36 H1 bars => 9 closed H4 bars)
    h4_bars = _resample_candles(h1_bars, 14400, now.timestamp())
    assert len(h4_bars) == 9
    assert h4_bars[-1].high == "3648"


def test_london_prev_day_fallback_and_three_decimal_zone_eps() -> None:
    from app.bot.quant import compute_session_liquidity_levels, detect_liquidity_zones

    # 05:00 UTC: today's London (08:00-14:00) has NOT happened yet -> must fall back to prev_day
    now = datetime(2026, 4, 2, 5, 0, tzinfo=UTC)
    prev_day_start = int(datetime(2026, 4, 1, 0, 0, tzinfo=UTC).timestamp())
    today_start = int(datetime(2026, 4, 2, 0, 0, tzinfo=UTC).timestamp())

    h1_bars = [
        TradingCandle(
            time=prev_day_start + h * 3600,
            open="3620.000",
            high="3645.025" if h == 10 else "3630.000",
            low="3615.123" if h == 9 else "3618.000",
            close="3625.000",
        )
        for h in range(24)
    ] + [
        TradingCandle(
            time=today_start + h * 3600,
            open="3625.000",
            high="3635.000",
            low="3622.000",
            close="3629.000",
        )
        for h in range(5)
    ]
    sess = compute_session_liquidity_levels(h1_bars, now)
    assert sess["londonHigh"] == "3645.025"
    assert sess["londonLow"] == "3615.123"

    # Even if an external caller passed a 2-decimal rounded session level ("3645.02"),
    # a 3-decimal bar closing at 3645.025 must NOT prematurely mark london_high as broken.
    m5_bars = [
        TradingCandle(
            time=today_start + i * 300,
            open="3644.500",
            high="3645.025",
            low="3644.200",
            close="3645.025" if i == 4 else "3644.800",
        )
        for i in range(6)
    ]
    zones = detect_liquidity_zones(
        m5_bars,
        atr14=Decimal("1.40"),
        session_liquidity={"londonHigh": "3645.02", "londonLow": "3615.12"},
    )
    lon_high = [z for z in zones if z["kind"] == "london_high"]
    assert len(lon_high) == 1
    assert lon_high[0]["status"] == "untested"


@pytest.mark.asyncio
async def test_room_to_structure_near_breakout_wib_prompts_and_manual_journal_filter(
    tmp_path: Path,
) -> None:
    from app.bot import autopilot_context
    from app.bot.autopilot_context import build_prompts

    rt = SimRuntime(_settings(tmp_path))
    rt.store.update_risk_limits(
        rt.store.get_risk_limits().model_copy(
            update={"allow_pending_orders": True}
        )
    )
    now = datetime(2026, 4, 2, 14, 0, tzinfo=UTC)

    # Seed M5 in bullish trend consolidating at 3619.95 just below 20-bar high 3620.02
    # while M15 has fractal/swing high at 3626.00 ($6.00 above ask) and H1 has 3632.00.
    m5_bars: list[TradingCandle] = []
    px = Decimal("3605.00")
    for i in range(55):
        o = px
        c = px + Decimal("0.28")
        h = c + Decimal("0.10")
        lo = o - Decimal("0.10")
        if i == 42:
            h = Decimal("3620.02")
        m5_bars.append(
            TradingCandle(
                time=int(now.timestamp()) - (56 - i) * 300,
                open=f"{o:.2f}",
                high=f"{h:.2f}",
                low=f"{lo:.2f}",
                close="3619.95" if i == 54 else f"{c:.2f}",
            )
        )
        px = min(c, Decimal("3619.60"))

    m15_bars = [
        TradingCandle(
            time=int(now.timestamp()) - (30 - i) * 900,
            open="3610.00",
            high="3626.00" if i == 10 else "3619.50",
            low="3608.00",
            close="3619.00",
        )
        for i in range(28)
    ]

    async def fake_candles(_rt, tf, _count):  # type: ignore[no-untyped-def]
        if tf == "M5":
            return m5_bars
        if tf == "M15":
            return m15_bars
        return []

    orig_candles = autopilot_context._candles
    orig_now = autopilot_context.utc_now
    autopilot_context._candles = fake_candles  # type: ignore[assignment]
    autopilot_context.utc_now = lambda: now  # type: ignore[assignment]
    try:
        # Record 1 manual loss, 1 external loss, and 1 AI win into trade_journal
        rt.store.record_trade_journal_entry(
            {
                "id": "real:manual-1",
                "mode": "real",
                "side": "buy",
                "pnlUsd": -2.50,
                "outcome": "loss",
                "entrySource": "manual",
                "mistakeTags": ["counter_trend"],
            }
        )
        rt.store.record_trade_journal_entry(
            {
                "id": "real:external-1",
                "mode": "real",
                "side": "sell",
                "pnlUsd": -1.80,
                "outcome": "loss",
                "entrySource": "external",
                "mistakeTags": ["wide_spread_entry"],
            }
        )
        rt.store.record_trade_journal_entry(
            {
                "id": "real:ai-1",
                "mode": "real",
                "side": "buy",
                "pnlUsd": 1.60,
                "outcome": "win",
                "entrySource": "autopilot",
                "strategyTag": "FVG",
                "mistakeTags": ["clean_execution"],
            }
        )

        await rt.market_data.publish_tick(_tick("3619.80", "3620.00", digits=2))
        cfg = rt.store.get_autopilot_config()
        ctx = await build_context(
            rt,
            cfg=cfg,
            tracks={},
            phase="active",
            wind_down_reason=None,
            effective_interval_seconds=60,
        )
        assert ctx["timestampWib"] == "2026-04-02T21:00:00+07:00"
        room = ctx["roomToStructure"]
        assert room.get("m5NearBreakoutUp") is True
        assert room.get("m5RoomUpUsd", 0) >= 5.0

        # Manual & external entries excluded from tradeJournalFeedback
        fb = ctx["tradeJournalFeedback"]
        assert fb["totalTrades"] == 1
        assert fb["wins"] == 1
        assert fb["losses"] == 0

        # Verify prompt contains updated guidance
        sys_prompt, _ = build_prompts(ctx, cfg)
        assert "Anti-Plan-Lock" in sys_prompt
        assert "EARLY CUT-LOSS RULE" in sys_prompt
        assert "Controlled momentum continuation" in sys_prompt
        assert "PRIVACY RULE (STRICT)" in sys_prompt
        # XAUUSD is gold: owner's allowPendingOrders=True never re-enables limit instructions.
        assert "Hybrid Timed Pullback Limit" not in sys_prompt
        assert "_reap_stale_pending_orders" not in sys_prompt
        assert "Pending Orders Disabled" in sys_prompt
        assert '"action": "place_order"' not in sys_prompt
        assert "Live Broker Spec & Hard Risk Guard Variables" in sys_prompt
        assert "detectedGame" in sys_prompt and "invalidationLevel" in sys_prompt
        assert "cancel_order" in sys_prompt
        assert "CONTINUOUS ANALYSIS, OPTIONAL DYNAMIC TP & REVERSAL FLIP" in sys_prompt
        assert "1 : 1.618" in sys_prompt
        assert "1 : 2.618" in sys_prompt
        assert "1 : 4.236+" in sys_prompt
        assert "SL-Half" in sys_prompt
        assert "34→+$21" in sys_prompt
    finally:
        autopilot_context._candles = orig_candles  # type: ignore[assignment]
        autopilot_context.utc_now = orig_now  # type: ignore[assignment]


@pytest.mark.asyncio
async def test_has_nearby_liquidity_sl_proximity_and_bind_position_context_refresh(
    tmp_path: Path,
) -> None:
    rt = SimRuntime(_settings(tmp_path))
    ap = rt.autopilot

    # 1. _has_nearby_liquidity: pool between entry (3602) and SL (3598.50) -> SAFE (False)
    eql_zone = [
        {
            "kind": "eql",
            "side": "ssl",
            "price": 3600.0,
            "zoneLow": 3599.9,
            "zoneHigh": 3600.1,
            "status": "untested",
        }
    ]
    assert not ap._has_nearby_liquidity(
        eql_zone, entry_price=3602.0, stop_loss=3598.5, atr14=1.4, side="buy"
    )
    # SL parked within tol (~0.84) of EQL -> True
    assert ap._has_nearby_liquidity(
        eql_zone, entry_price=3602.0, stop_loss=3599.5, atr14=1.4, side="buy"
    )
    # Wrong-side zone (bsl above/below for buy) -> False
    bsl_zone = [
        {
            "kind": "eqh",
            "side": "bsl",
            "price": 3599.8,
            "zoneLow": 3599.7,
            "zoneHigh": 3599.9,
            "status": "untested",
        }
    ]
    assert not ap._has_nearby_liquidity(
        bsl_zone, entry_price=3602.0, stop_loss=3599.5, atr14=1.4, side="buy"
    )

    # 2. bind_position_context refreshes fill-time metadata instead of keeping placement snapshot
    ap._last_market_meta = {
        "m5Trend": "ranging",
        "rvol": 0.70,
        "spreadUsd": 0.18,
        "atr14": 1.30,
    }
    await rt.market_data.publish_tick(_tick("3610.000", "3610.180"))
    ap.capture_pending_order_context(
        order_id="ord-1",
        side="buy",
        price="3609.000",
        stop_loss="3607.500",
        entry_source="autopilot",
        strategy_tag="FVG",
    )
    assert ap._pending_order_context["ord-1"]["m5Trend"] == "ranging"

    # At fill time, market has shifted to bullish with higher RVOL, ATR14, and spread
    ap._last_market_meta = {
        "m5Trend": "bullish",
        "rvol": 1.45,
        "spreadUsd": 0.28,
        "atr14": 2.15,
    }
    await rt.market_data.publish_tick(_tick("3609.000", "3609.280"))
    ap.bind_position_context(
        position_id="pos-filled-1",
        order_id="ord-1",
        entry_price="3609.000",
        stop_loss="3607.500",
        side="buy",
    )
    bound = ap._trade_context_by_pos_id["pos-filled-1"]
    assert bound["m5Trend"] == "bullish"
    assert bound["rvol"] == 1.45
    assert bound["spreadUsd"] == 0.28
    assert bound["atr14"] == 2.15
