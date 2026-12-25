"""Tests for $10 @ 1:2000 XAU/USD pro optimizations: Fast Profit Guard, SL+ budget, HMR, & quant."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from app.bot.autopilot_context import build_context, build_prompts
from app.bot.quant import analyze_timeframe
from app.config import Settings
from app.domain import TickSnapshot
from app.runtime import TradingRuntime
from app.schemas.trading import (
    TradingAutopilotUpdateRequest,
    TradingCandle,
    TradingDemoProfileUpdate,
    TradingModifyOrderRequest,
    TradingOpenPositionRequest,
)


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        env="test",
        log_level="warning",
        http_host="127.0.0.1",
        http_port=8090,
        data_dir=tmp_path,
        instrument="XAUUSD",
        exness_discovery_base_url="",
        exness_api_key="",
        exness_api_secret="",
        exness_account_id="",
        egress_proxy_url="",
        hermes_base_url="",
        hermes_api_key="",
        hermes_model="",
    )


def _tick(bid: str, spread: str = "0.20") -> TickSnapshot:
    now = datetime.now(UTC)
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


@pytest.mark.asyncio
async def test_fast_profit_guard_ratchets_be_plus_and_sl_plus_on_ticks(tmp_path: Path) -> None:
    rt = TradingRuntime(_settings(tmp_path))
    rt.store.update_risk_limits(  # money (USD) curve under test; default is R
        rt.store.get_risk_limits().model_copy(update={"ratchet_profile": "USD"})
    )
    rt.demo.update_profile(
        TradingDemoProfileUpdate(
            initialBalance="10.00",
            accountType="standard",
            leverage=2000,
            swapFree=True,
        )
    )
    await rt.market_data.publish_tick(_tick("3500.00"))
    await rt.autopilot.start(TradingAutopilotUpdateRequest(fastProfitGuard=True))

    d, ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="XAUUSD",
            side="buy",
            volume="0.01",
            stopLoss="3498.20",
            takeProfit="3512.00",
        ),
        source="ai_agent",
    )
    assert d.allowed and ack is not None

    # Python Ratchet (USD curve). Entry @ Ask = 3500.20, initial SL = 3498.20 -> risk $2.00,
    # FIXED_BUCKET breathing 0.5R = $1.00. True BE = entry + spread = 3500.40.
    # 1. +$0.80 / +$1.00: BREATHING -> SL untouched (no premature choke)
    for bid in ("3501.00", "3501.20"):
        await rt.market_data.publish_tick(_tick(bid))
        pos_hold = (await rt.demo.list_positions(rt.market_data.latest_tick))[0]
        assert Decimal(pos_hold.stop_loss or "0") == Decimal("3498.20")
    assert rt.autopilot.desk._ratchet_state(ack.position_id).phase.value == "BREATHING"

    # 1b. +$1.50 peak -> past the 0.5R gate, step ($1.50 -> lock $0.50): 3500.90 (BE+)
    await rt.market_data.publish_tick(_tick("3501.70"))
    pos_first = (await rt.demo.list_positions(rt.market_data.latest_tick))[0]
    assert Decimal(pos_first.stop_loss or "0") == Decimal("3500.90")

    # 2. Bid = 3502.20 (+$2.00 = 1R) -> TICK_RATCHET, step ($2 -> lock $1.00): 3501.40
    await rt.market_data.publish_tick(_tick("3502.20"))
    pos_be = (await rt.demo.list_positions(rt.market_data.latest_tick))[0]
    assert Decimal(pos_be.stop_loss or "0") == Decimal("3501.40")

    # 3. Bid = 3503.20 (+$3.00 peak) -> step ($3 -> lock $1.90): 3502.30
    await rt.market_data.publish_tick(_tick("3503.20"))
    pos_s3 = (await rt.demo.list_positions(rt.market_data.latest_tick))[0]
    assert Decimal(pos_s3.stop_loss or "0") == Decimal("3502.30")

    # 4. Bid = 3505.20 (+$5.00 peak) -> step ($5 -> lock $3.25): 3503.65
    await rt.market_data.publish_tick(_tick("3505.20"))
    pos_s5 = (await rt.demo.list_positions(rt.market_data.latest_tick))[0]
    assert Decimal(pos_s5.stop_loss or "0") == Decimal("3503.65")

    # 5. Bid = 3508.20 (+$8.00 = 4R) -> BIG_RUNNER keeps ratcheting (3505.60)
    await rt.market_data.publish_tick(_tick("3508.20"))
    pos_big = (await rt.demo.list_positions(rt.market_data.latest_tick))[0]
    assert Decimal(pos_big.stop_loss or "0") == Decimal("3505.60")
    assert rt.autopilot.desk._ratchet_state(ack.position_id).phase.value == "BIG_RUNNER"

    # 6. Pullback never loosens the SL (monotonic)
    await rt.market_data.publish_tick(_tick("3506.50"))
    pos_pb = (await rt.demo.list_positions(rt.market_data.latest_tick))[0]
    assert Decimal(pos_pb.stop_loss or "0") == Decimal("3505.60")


@pytest.mark.asyncio
@pytest.mark.usefixtures("generic_pending_rules")
async def test_sl_plus_locked_profit_does_not_exhaust_daily_risk_budget(tmp_path: Path) -> None:
    rt = TradingRuntime(_settings(tmp_path))
    rt.store.update_risk_limits(
        rt.store.get_risk_limits().model_copy(
            update={
                "max_open_positions": 2,
                "max_total_lots": "0.02",
                "max_daily_loss_usd": "2.00",
            }
        )
    )
    await rt.market_data.publish_tick(_tick("3500.00"))
    d1, ack1 = await rt.open_position_guarded(
        TradingOpenPositionRequest(side="buy", volume="0.01", stopLoss="3498.50"),
        source="ai_agent",
    )
    assert d1.allowed and ack1 is not None and ack1.order_id is not None

    # Price rallies to 3503.20 (+$3.00 floating) and SL+ is locked at 3501.20 (+$1.00 locked!)
    await rt.market_data.publish_tick(_tick("3503.20"))
    await rt.modify_order_guarded(
        ack1.order_id,
        TradingModifyOrderRequest(stopLoss="3501.20"),
        source="ai_agent",
    )

    # Second trade with $1.50 risk MUST be allowed because position #1 has $0 downside to balance!
    d2, ack2 = await rt.open_position_guarded(
        TradingOpenPositionRequest(side="buy", volume="0.01", stopLoss="3501.90"),
        source="ai_agent",
    )
    assert d2.allowed and ack2 is not None


@pytest.mark.asyncio
async def test_partial_close_sub_minimum_lot_rejected_and_prompt_deduplicated(
    tmp_path: Path,
) -> None:
    rt = TradingRuntime(_settings(tmp_path))
    await rt.market_data.publish_tick(_tick("3500.00"))
    _, ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(side="buy", volume="0.01", stopLoss="3498.50"),
        source="manual",
    )
    assert ack is not None and ack.position_id is not None

    with pytest.raises(ValueError, match="Partial close volume"):
        await rt.demo.close_position(
            ack.position_id,
            volume=Decimal("0.004"),
            quote=_tick("3501.00"),
            client_request_id="bad-partial",
        )

    cfg = rt.store.get_autopilot_config()
    ctx = await build_context(
        rt,
        cfg=cfg,
        tracks=rt.autopilot.position_tracks,
        phase="active",
        wind_down_reason=None,
        effective_interval_seconds=15,
    )
    sys_prompt, user_payload = build_prompts(ctx, cfg)
    assert "You are Nyxholm's always-on autonomous XAU/USD" in sys_prompt
    assert "You are Nyxholm's always-on autonomous XAU/USD" not in user_payload
    assert user_payload.count("LIVE_XAUUSD_TELEMETRY_JSON:") == 1


def test_quant_vwap_bollinger_macd_and_unmitigated_swing_levels() -> None:
    base_ts = int((datetime.now(UTC) - timedelta(hours=4)).timestamp())
    bars: list[TradingCandle] = []
    px = Decimal("3600.00")
    for i in range(45):
        step = Decimal("0.90") if i != 20 else Decimal("-1.50")
        o = px
        c = px + step
        h = max(o, c) + (Decimal("3.00") if i == 15 else Decimal("0.25"))
        lo = min(o, c) - Decimal("0.25")
        bars.append(
            TradingCandle(
                time=base_ts + i * 300,
                open=f"{o:.2f}",
                high=f"{h:.2f}",
                low=f"{lo:.2f}",
                close=f"{c:.2f}",
            )
        )
        px = c

    ind = analyze_timeframe("M5", bars).to_dict()
    assert ind["vwap"] is not None
    assert ind["bbUpper"] is not None and ind["bbLower"] is not None
    assert ind["macdHist"] is not None and ind["macdState"] is not None
    assert ind["nextSupport"] is not None


def test_tweezer_bottom_and_top_detection_with_m1_noise_filter() -> None:
    base_ts = int((datetime.now(UTC) - timedelta(hours=1)).timestamp())
    # Bullish Tweezer Bottom on M5: bearish bar followed by bullish bar matching low within $0.15
    tweezer_bottom = [
        TradingCandle(
            time=base_ts, open="3602.00", high="3602.20", low="3599.50", close="3599.90"
        ),
        TradingCandle(
            time=base_ts + 300, open="3599.90", high="3601.50", low="3599.60", close="3601.20"
        ),
    ]
    assert analyze_timeframe("M5", tweezer_bottom).candle_structure == "bullish_tweezer_bottom"
    # Ignored on M1 to avoid noise
    assert analyze_timeframe("M1", tweezer_bottom).candle_structure != "bullish_tweezer_bottom"

    # Bearish Tweezer Top on M5: bullish bar followed by bearish bar matching high within $0.15
    tweezer_top = [
        TradingCandle(
            time=base_ts, open="3600.00", high="3602.50", low="3599.80", close="3602.10"
        ),
        TradingCandle(
            time=base_ts + 300, open="3602.10", high="3602.40", low="3600.60", close="3600.90"
        ),
    ]
    assert analyze_timeframe("M5", tweezer_top).candle_structure == "bearish_tweezer_top"
    assert analyze_timeframe("M1", tweezer_top).candle_structure != "bearish_tweezer_top"


@pytest.mark.asyncio
async def test_directional_drift_allows_discount_and_converts_adverse_drift_to_limit(
    tmp_path: Path,
) -> None:
    from app.schemas.trading import TradingRiskLimits

    rt = TradingRuntime(_settings(tmp_path))
    rt.store.update_risk_limits(
        TradingRiskLimits(
            maxLotPerTrade="0.01",
            maxOpenPositions=1,
            maxDailyLossUsd="3.00",
            maxRiskPerTradeUsd="2.00",
            maxSpreadUsd="0.30",
            maxEntryDriftUsd="0.50",
            allowPendingOrders=True,
        )
    )
    decision_quote = _tick("3600.00", "0.20")
    # 1. Favorable discount: BUY at ask 3600.20, live ask dropped $0.70 to 3599.50 -> ALLOWED
    await rt.market_data.publish_tick(_tick("3599.30", "0.20"))
    receipt_discount = await rt.chat._run_single_trade_action(
        {
            "action": "open_position",
            "side": "buy",
            "volume": "0.01",
            "stopLoss": "3598.00",
            "takeProfit": "3602.40",
        },
        decision_quote=decision_quote,
    )
    assert "Eksekusi Berhasil" in receipt_discount
    pos_list = await rt.active_adapter().list_positions(rt.market_data.latest_tick)
    assert len(pos_list) == 1
    await rt.close_position_guarded(pos_list[0].id, quote=rt.market_data.latest_tick)

    # 2. Adverse runaway drift ($0.90 > $0.50): gold is market-only, so the engine rejects the
    # chase cleanly and never converts it into a BUY LIMIT.
    await rt.market_data.publish_tick(_tick("3600.90", "0.20"))
    receipt_fallback = await rt.chat._run_single_trade_action(
        {
            "action": "open_position",
            "side": "buy",
            "volume": "0.01",
            "stopLoss": "3598.80",
            "takeProfit": "3605.00",
        },
        decision_quote=decision_quote,
    )
    assert "ENTRY_PRICE_DRIFT_EXCEEDED" in receipt_fallback
    assert "Auto Limit Fallback" not in receipt_fallback
    orders = await rt.active_adapter().list_orders()
    assert not [o for o in orders if o.order_type == "limit" and o.state == "placed"]


def test_extract_planning_section_prevents_plan_amnesia() -> None:
    from app.bot.autopilot_context import _extract_planning_section

    long_analysis = (
        "**Kondisi Pasar:**\n"
        + ("Emas memantul dari $3597.04 lalu tertahan di resistance penting sesi New York. " * 4)
        + "\n---\n**Analisa:**\nM5 mulai turun di bawah EMA20.\n---\n"
        "**Planning:**\n"
        "- Buy jika M5 ditutup di atas $3613.69\n"
        "- Sell jika M5 ditutup di bawah $3605.15 lalu gagal kembali ke atasnya.\n---\n"
        "**STATUS:** Tunggu konfirmasi."
    )
    extracted = _extract_planning_section(long_analysis)
    assert extracted is not None
    assert "$3613.69" in extracted
    assert "$3605.15" in extracted
    assert "STATUS" not in extracted


@pytest.mark.asyncio
async def test_candle_cache_preserves_higher_timeframes_on_transient_failure(
    tmp_path: Path,
) -> None:
    from app.bot.autopilot_context import _CANDLE_CACHE, _candles

    _CANDLE_CACHE.clear()
    rt = TradingRuntime(_settings(tmp_path))
    base_ts = int((datetime.now(UTC) - timedelta(hours=12)).timestamp())
    seeded = [
        TradingCandle(
            time=base_ts + i * 14400, open="3600.00", high="3610.00", low="3595.00", close="3605.00"
        )
        for i in range(3)
    ]

    class _FlakyAdapter:
        mode = "demo_sim"
        fail = False

        async def get_candles(self, tf: str, count: int = 50):  # type: ignore[no-untyped-def]
            if self.fail:
                raise RuntimeError("transient broker timeout")
            return type("Res", (), {"items": seeded})()

    adapter = _FlakyAdapter()
    rt.active_adapter = lambda: adapter  # type: ignore[method-assign]

    first = await _candles(rt, "H4", 20)
    assert len(first) == 3

    adapter.fail = True
    second = await _candles(rt, "H4", 20)
    assert len(second) == 3
    assert second[-1].close == "3605.00"


@pytest.mark.asyncio
async def test_exness_rate_limiter_acquire_waits_smoothly_for_short_window() -> None:
    from app.exness.rate_limit import ExnessRateLimiter

    rl = ExnessRateLimiter()
    rl.configure_from_response(
        {
            "rest": {
                "methods": [
                    {
                        "api_operation_id": "getDealsHistory",
                        "rate_limit": {"limit": 2, "window_seconds": 0.08},
                    }
                ]
            }
        }
    )
    # Burst of 3 requests into a 2/0.08s window should pace cleanly without raising 429
    await rl.acquire("getDealsHistory")
    await rl.acquire("getDealsHistory")
    await rl.acquire("getDealsHistory")


@pytest.mark.asyncio
async def test_exness_real_adapter_list_history_caches_and_deduplicates() -> None:
    import asyncio

    from app.domain import InstrumentSpec
    from app.exness.client import ExnessRealAdapter

    class _StubRest:
        instrument_spec = InstrumentSpec()
        calls = 0

        async def get_deals_history(self, **kwargs):  # type: ignore[no-untyped-def]
            self.calls += 1
            await asyncio.sleep(0.02)
            return {
                "deals": [
                    {
                        "deal_id": "d1",
                        "type": "close",
                        "instrument": "XAUUSD",
                        "direction": "buy",
                        "volume": "0.01",
                        "price": "3600.00",
                        "profit": "1.50",
                        "event_time": datetime.now(UTC).isoformat(),
                    }
                ]
            }

    stub = _StubRest()
    adapter = ExnessRealAdapter(stub)  # type: ignore[arg-type]
    r1, r2, r3 = await asyncio.gather(
        adapter.list_history(limit=50),
        adapter.list_history(limit=50),
        adapter.list_history(limit=50),
    )
    assert stub.calls == 1
    assert len(r1.items) == 1 and len(r2.items) == 1 and len(r3.items) == 1

    adapter.invalidate_cache()
    await adapter.list_history(limit=50)
    assert stub.calls == 2


def test_swept_fractal_support_invalidated_and_uses_true_swing_low() -> None:
    """Record 14 bug: $3597.04 swept by wick to $3595.62 must not stay nextSupport."""
    base_ts = int((datetime.now(UTC) - timedelta(hours=2)).timestamp())
    raw = [
        (0, "3605.00", "3605.50", "3601.00", "3601.50"),
        (300, "3601.50", "3602.00", "3599.00", "3599.50"),
        (600, "3599.50", "3600.20", "3597.04", "3598.80"),  # Old fractal low at 3597.04
        (900, "3598.80", "3602.00", "3598.20", "3601.50"),
        (1200, "3601.50", "3604.00", "3600.50", "3603.00"),
        (1500, "3603.00", "3603.20", "3595.62", "3597.50"),  # Wick sweeps 3597.04 -> 3595.62
        (1800, "3597.50", "3599.20", "3597.80", "3598.94"),  # Pullback bar
    ]
    bars = [
        TradingCandle(time=base_ts + dt, open=o, high=h, low=lo, close=c)
        for dt, o, h, lo, c in raw
    ]
    ind = analyze_timeframe("M5", bars).to_dict()
    assert ind["nextSupport"] == "3595.62"


def test_extract_and_persist_cycle_plan_visuals(tmp_path: Path) -> None:
    from app.bot.autopilot_context import extract_cycle_plan_visuals

    prose = (
        "**Kondisi Pasar:** Emas turun.\n---\n"
        "**Analisa:** M5 bearish.\n---\n"
        "**Planning:**\n"
        "- **Buy jika** M5 ditutup di atas $3608.78 dan level itu bertahan saat diuji ulang.\n"
        "- **Sell jika** harga ditolak di zona $3603.47–$3605.81 dan penutupan M5 turun.\n---\n"
        "**STATUS:** Tunggu konfirmasi."
    )
    fallback_visuals = extract_cycle_plan_visuals("{}", prose, [])
    assert len(fallback_visuals) == 2
    assert fallback_visuals[0]["side"] == "buy"
    assert fallback_visuals[0]["kind"] == "retest_breakout"
    assert fallback_visuals[0]["trigger"] == 3608.78
    assert fallback_visuals[1]["side"] == "sell"
    assert fallback_visuals[1]["kind"] == "pullback_bounce"
    assert fallback_visuals[1]["zoneLow"] == 3603.47
    assert fallback_visuals[1]["zoneHigh"] == 3605.81

    rt = TradingRuntime(_settings(tmp_path))
    saved = rt.store.record_autopilot_cycle(
        mode="demo_sim",
        provider_label="test",
        status="ok",
        price_bid="3602.00",
        price_ask="3602.20",
        analysis=prose,
        actions=[],
        receipts=[],
        plan_visuals=fallback_visuals,
    )
    assert len(saved.plan_visuals) == 2
    reloaded = rt.store.list_autopilot_logs(limit=1)[0]
    assert reloaded.plan_visuals[1]["zoneLow"] == 3603.47


def test_stale_plan_memory_auto_expires_beyond_distance_threshold() -> None:
    from app.bot.autopilot_context import _build_memory_entry
    from app.schemas.trading import TradingAutopilotLogItem

    log = TradingAutopilotLogItem(
        id="ap-stale",
        cycleNumber=910,
        mode="real",
        providerLabel="Hermes",
        status="ok",
        analysis=(
            "**Kondisi Pasar:** Turun.\n---\n**Analisa:** M5 turun.\n---\n"
            "**Planning:**\n"
            "- **Buy jika** M5 tutup di atas $3608.80.\n"
            "- **Sell jika** M5 menguji $3608.43–$3608.80.\n---\n"
            "**STATUS:** Tunggu."
        ),
        actions=[],
        receipts=[],
        planVisuals=[
            {"side": "sell", "kind": "pullback_bounce", "zoneLow": 3608.43, "zoneHigh": 3608.80}
        ],
        createdAt=datetime.now(UTC),
    )

    # Price drifted down to $3595.50 ($12.93 away) -> must expire stale plan
    expired = _build_memory_entry(log, live_mid=3595.50)
    assert expired.get("planExpired") is True
    assert expired["planVisuals"] == []
    assert "EXPIRED" in str(expired["planning"])
    assert "$3608.43" not in str(expired["planning"])

    # Price still near $3606.50 ($1.93 away) -> must preserve plan
    fresh = _build_memory_entry(log, live_mid=3606.50)
    assert fresh.get("planExpired") is None
    assert len(fresh["planVisuals"]) == 1
    assert "$3608.43" in str(fresh["planning"])


@pytest.mark.asyncio
async def test_armed_plan_executor_respects_toggle_max_chase_invalidation_and_executes(
    tmp_path: Path,
) -> None:
    from app.schemas.trading import TradingAutopilotUpdateRequest, TradingCandlesResponse

    rt = TradingRuntime(_settings(tmp_path))
    now = datetime.now(UTC)
    bar_bucket = (int(now.timestamp()) // 300) * 300
    closed_bar_time = bar_bucket - 300

    # Seed M5 closed bearish rejection candle off sell zone 3601.00-3603.00
    rt.market_data.get_candles = lambda tf, count=6: TradingCandlesResponse(  # type: ignore[method-assign]
        instrument="XAUUSD",
        timeframe="M5",
        source="exness_ws",
        items=[
            TradingCandle(
                time=closed_bar_time,
                open="3602.40",
                high="3602.80",
                low="3600.20",
                close="3600.60",
            )
        ],
    )

    await rt.market_data.publish_tick(_tick("3600.50", "0.20"))
    await rt.autopilot.start(TradingAutopilotUpdateRequest(autoExecutePlans=False))
    # 1. With autoExecutePlans=False, arming produces empty armed_plans
    rt.autopilot._arm_plans_from_cycle(
        plan_visuals=[
            {
                "side": "sell",
                "kind": "pullback_bounce",
                "zoneLow": 3601.00,
                "zoneHigh": 3603.00,
                "sl": 3602.10,
                "tp": 3597.80,
                "invalidation": 3604.00,
                "confirmTf": "M5",
            }
        ],
        cfg=rt.store.get_autopilot_config(),
        wind_down_reason=None,
        open_positions_count=0,
        cycle_number=10,
        now_ts=float(closed_bar_time),
    )
    assert rt.autopilot._armed_plans == []

    # 2. Enable autoExecutePlans=True & test maxChase guard (price plunged $2.50 below 3601 -> skip)
    await rt.autopilot.update_config(TradingAutopilotUpdateRequest(autoExecutePlans=True))
    cfg = rt.store.get_autopilot_config()
    assert cfg.auto_execute_plans is True
    rt.autopilot._arm_plans_from_cycle(
        plan_visuals=[
            {
                "side": "sell",
                "kind": "pullback_bounce",
                "zoneLow": 3601.00,
                "zoneHigh": 3603.00,
                "sl": 3602.10,
                "tp": 3597.80,
                "maxChaseUsd": 1.20,
                "confirmTf": "M5",
            }
        ],
        cfg=cfg,
        wind_down_reason=None,
        open_positions_count=0,
        cycle_number=11,
        now_ts=float(closed_bar_time),
    )
    chase_tick = _tick("3598.50", "0.20")
    await rt.market_data.publish_tick(chase_tick)
    actions_chase = await rt.autopilot.on_tick(chase_tick)
    assert actions_chase == []
    assert rt.autopilot._armed_plans == []  # Expired instead of chasing

    # 3. Valid closed M5 pullback rejection within maxChase ($0.50 <= $1.20) -> EXECUTES SELL
    rt.autopilot._arm_plans_from_cycle(
        plan_visuals=[
            {
                "side": "sell",
                "kind": "pullback_bounce",
                "zoneLow": 3601.00,
                "zoneHigh": 3603.00,
                "sl": 3602.00,
                "tp": 3597.80,
                "maxChaseUsd": 1.20,
                "confirmTf": "M5",
            }
        ],
        cfg=cfg,
        wind_down_reason=None,
        open_positions_count=0,
        cycle_number=12,
        now_ts=float(closed_bar_time),
    )
    valid_tick = _tick("3600.50", "0.20")
    await rt.market_data.publish_tick(valid_tick)
    actions_ok = await rt.autopilot.on_tick(valid_tick)
    positions = await rt.active_adapter().list_positions(valid_tick)
    assert len(positions) == 1
    assert positions[0].side == "sell"
    assert rt.autopilot._armed_plans == []
    assert actions_ok == [] or actions_ok[0].startswith("armed:sell:")


@pytest.mark.asyncio
async def test_armed_plan_retest_breakout_requires_two_stages(tmp_path: Path) -> None:
    """retest_breakout must NOT fire on the first breakout candle; it waits for retest & hold."""
    from app.domain import utc_now
    from app.schemas.trading import TradingAutopilotUpdateRequest, TradingCandlesResponse

    rt = TradingRuntime(_settings(tmp_path))
    await rt.market_data.publish_tick(_tick("3610.60", "0.20"))
    await rt.autopilot.start(TradingAutopilotUpdateRequest(autoExecutePlans=True))
    cfg = rt.store.get_autopilot_config()

    now_ts = int(utc_now().timestamp())
    bar1_ts = ((now_ts // 300) - 2) * 300
    bar2_ts = bar1_ts + 300

    # Stage 1: only breakout candle closed above 3610.00 -> must NOT open yet
    rt.market_data.get_candles = lambda tf, count=8: TradingCandlesResponse(  # type: ignore[method-assign]
        instrument="XAUUSD",
        timeframe=tf,
        source="exness_ws",
        items=[
            TradingCandle(
                time=bar1_ts,
                open="3609.20",
                high="3611.20",
                low="3609.00",
                close="3610.80",
            )
        ],
    )
    rt.autopilot._arm_plans_from_cycle(
        plan_visuals=[
            {
                "side": "buy",
                "priority": "primary",
                "kind": "retest_breakout",
                "trigger": 3610.00,
                "sl": 3609.60,
                "tp": 3613.20,
                "confirmTf": "M5",
            }
        ],
        cfg=cfg,
        wind_down_reason=None,
        open_positions_count=0,
        cycle_number=20,
        now_ts=float(bar1_ts),
    )
    t1 = _tick("3610.60", "0.20")
    await rt.market_data.publish_tick(t1)
    assert len(await rt.active_adapter().list_positions(t1)) == 0
    assert len(rt.autopilot._armed_plans) == 1
    assert rt.autopilot._armed_plans[0]["breakoutSeenAtBar"] == bar1_ts

    # Stage 2: later candle retests 3610.00 and closes bullish above it -> EXECUTES
    rt.market_data.get_candles = lambda tf, count=8: TradingCandlesResponse(  # type: ignore[method-assign]
        instrument="XAUUSD",
        timeframe=tf,
        source="exness_ws",
        items=[
            TradingCandle(
                time=bar1_ts,
                open="3609.20",
                high="3611.20",
                low="3609.00",
                close="3610.80",
            ),
            TradingCandle(
                time=bar2_ts,
                open="3610.40",
                high="3611.00",
                low="3610.05",
                close="3610.90",
            ),
        ],
    )
    t2 = _tick("3610.35", "0.20")
    await rt.market_data.publish_tick(t2)
    positions = await rt.active_adapter().list_positions(t2)
    assert len(positions) == 1
    assert positions[0].side == "buy"


def test_reset_analysis_clears_memory_and_armed_plans(tmp_path: Path) -> None:
    """reset_analysis hides old session logs from AI memory/UI and clears armed plans."""
    rt = TradingRuntime(_settings(tmp_path))
    rt.store.record_autopilot_cycle(
        mode="demo_sim",
        provider_label="Hermes",
        status="ok",
        price_bid="3605.00",
        price_ask="3605.20",
        analysis="**Planning:**\n- **Sell jika** ditolak di $3608.00",
        actions=[],
        receipts=[],
        plan_visuals=[
            {
                "side": "sell",
                "priority": "primary",
                "kind": "pullback_bounce",
                "trigger": 3608.00,
            }
        ],
    )
    rt.autopilot._armed_plans = [{"side": "sell", "trigger": 3608.00}]
    assert len(rt.store.list_autopilot_logs(limit=5)) == 1

    fresh_state = rt.autopilot.reset_analysis()
    assert rt.autopilot._armed_plans == []
    assert rt.store.list_autopilot_logs(limit=5, for_analysis=True) == []
    assert len(fresh_state.recent_logs) == 1
    assert all(log.plan_visuals == [] for log in fresh_state.recent_logs)

    rt.store.reset_view("demo_sim", "chat")
    assert rt.autopilot.get_state().recent_logs == []


def test_multitag_tweezer_not_masked_by_engulfing_and_pattern_markers() -> None:
    from app.bot.quant import detect_candle_patterns, detect_recent_pattern_markers

    base_ts = int((datetime.now(UTC) - timedelta(hours=1)).timestamp())
    # Bar 2 both engulfs bar 1 AND matches bar 1 low -> both patterns MUST be emitted
    bars = [
        TradingCandle(
            time=base_ts, open="3601.00", high="3601.20", low="3599.50", close="3599.80"
        ),
        TradingCandle(
            time=base_ts + 300, open="3599.75", high="3601.60", low="3599.55", close="3601.40"
        ),
    ]
    patterns = detect_candle_patterns(bars, timeframe="M5", atr14=Decimal("1.50"))
    assert "bullish_engulfing" in patterns
    assert "bullish_tweezer_bottom" in patterns

    ind = analyze_timeframe("M5", bars)
    assert ind.candle_structure == "bullish_engulfing"
    assert "bullish_tweezer_bottom" in ind.candle_patterns
    assert "bullish_tweezer_bottom" in ind.to_dict()["candlePatterns"]

    markers = detect_recent_pattern_markers(bars, timeframe="M5", atr14=Decimal("1.50"))
    assert len(markers) == 1
    assert markers[0]["kind"] == "tweezer_bottom"
    assert markers[0]["side"] == "buy"


def test_liquidity_zones_eqh_eql_lifecycle_and_ny_session() -> None:
    from app.bot.quant import compute_session_liquidity_levels, detect_liquidity_zones

    now = datetime(2026, 4, 2, 18, 0, tzinfo=UTC)
    today_start = int(datetime(2026, 4, 2, 0, 0, tzinfo=UTC).timestamp())
    h1_bars = [
        TradingCandle(
            time=today_start + h * 3600,
            open="3620.00",
            high="3645.00" if h == 15 else "3632.00",
            low="3612.00" if h == 14 else "3618.00",
            close="3625.00",
        )
        for h in range(18)
    ]
    sess = compute_session_liquidity_levels(h1_bars, now)
    assert sess["nyHigh"] == "3645.00"
    assert sess["nyLow"] == "3612.00"

    # Build two 5-bar fractal swing highs at ~3630.00 (EQH)
    base_ts = 1000
    eqh_raw = [
        ("3625.00", "3626.00", "3624.50", "3625.50"),  # 0
        ("3625.50", "3628.00", "3625.00", "3627.50"),  # 1
        ("3627.50", "3630.00", "3627.00", "3628.00"),  # 2: Swing High #1 = 3630.00
        ("3628.00", "3628.50", "3626.00", "3626.50"),  # 3
        ("3626.50", "3627.00", "3625.00", "3625.50"),  # 4
        ("3625.50", "3627.50", "3625.20", "3627.00"),  # 5
        ("3627.00", "3629.00", "3626.80", "3628.50"),  # 6
        ("3628.50", "3630.10", "3628.00", "3628.80"),  # 7: Swing High #2 = 3630.10 (EQH)
        ("3628.80", "3629.00", "3626.50", "3627.00"),  # 8
        ("3627.00", "3628.00", "3626.00", "3627.50"),  # 9
    ]
    bars = [
        TradingCandle(time=base_ts + i * 300, open=o, high=h, low=lo, close=c)
        for i, (o, h, lo, c) in enumerate(eqh_raw)
    ]

    zones_untested = detect_liquidity_zones(bars, atr14=Decimal("1.40"), session_liquidity=sess)
    eqh_z = [z for z in zones_untested if z["kind"] == "eqh"]
    assert len(eqh_z) == 1
    assert eqh_z[0]["side"] == "bsl"
    assert eqh_z[0]["status"] == "untested"
    assert eqh_z[0]["zoneLow"] == 3630.0
    assert eqh_z[0]["zoneHigh"] == 3630.1
    ny_high_z = [z for z in zones_untested if z["kind"] == "ny_high"]
    assert len(ny_high_z) == 1
    assert ny_high_z[0]["zoneLow"] == 3644.85
    assert ny_high_z[0]["zoneHigh"] == 3645.15

    # Wick sweeps above 3630.10 to 3631.00 and closes back inside -> swept_rejected
    swept_bars = [
        *bars,
        TradingCandle(
            time=base_ts + 10 * 300,
            open="3627.50",
            high="3631.00",
            low="3627.20",
            close="3628.20",
        ),
    ]
    zones_swept = detect_liquidity_zones(swept_bars, atr14=Decimal("1.40"))
    eqh_swept = [z for z in zones_swept if z["kind"] == "eqh"]
    assert len(eqh_swept) == 1
    assert eqh_swept[0]["status"] == "swept_rejected"

    # Body closes above 3630.10 -> broken -> auto-pruned from active zones
    broken_bars = [
        *swept_bars,
        TradingCandle(
            time=base_ts + 11 * 300,
            open="3628.20",
            high="3632.00",
            low="3628.00",
            close="3631.50",
        ),
    ]
    zones_broken = detect_liquidity_zones(broken_bars, atr14=Decimal("1.40"))
    assert [z for z in zones_broken if z["kind"] == "eqh"] == []


@pytest.mark.asyncio
async def test_tick_volume_rvol_vwap_and_sniper_low_volume_breakout_rejection(
    tmp_path: Path,
) -> None:
    from app.bot.quant import compute_session_vwap, compute_volume_metrics
    from app.schemas.trading import TradingCandlesResponse

    base_ts = int((datetime.now(UTC) - timedelta(hours=3)).timestamp())
    today_ts = int(datetime.now(UTC).replace(hour=1, minute=0, second=0, microsecond=0).timestamp())
    # VWAP weights actual tick volume heavily on high-volume bar
    vwap_bars = [
        TradingCandle(
            time=today_ts,
            open="3600.00",
            high="3602.00",
            low="3599.00",
            close="3600.00",
            volume="10",
        ),
        TradingCandle(
            time=today_ts + 300,
            open="3610.00",
            high="3611.00",
            low="3609.00",
            close="3610.00",
            volume="1000",
        ),
    ]
    vwap = compute_session_vwap("M5", vwap_bars)
    assert vwap is not None and vwap > Decimal("3609.00")

    # RVOL detection: 20 prior bars with vol=100, last bar with vol=50 -> low (0.50)
    prior = [
        TradingCandle(
            time=base_ts + i * 300,
            open="3600.00",
            high="3601.00",
            low="3599.50",
            close="3600.20",
            volume="100",
        )
        for i in range(20)
    ]
    low_vol_bar = TradingCandle(
        time=base_ts + 20 * 300,
        open="3600.20",
        high="3602.60",
        low="3600.10",
        close="3602.40",
        volume="50",
    )
    rvol, v_state = compute_volume_metrics([*prior, low_vol_bar])
    assert rvol == Decimal("0.5")
    assert v_state == "low"

    # Sniper rejects low-RVOL breakout (rvol=0.50 < 0.90), then executes on high-RVOL breakout
    rt = TradingRuntime(_settings(tmp_path))
    await rt.market_data.publish_tick(_tick("3602.45", "0.20"))
    await rt.autopilot.start(TradingAutopilotUpdateRequest(autoExecutePlans=True))
    cfg = rt.store.get_autopilot_config()

    now_ts = int(datetime.now(UTC).timestamp())
    bar_start = ((now_ts // 300) - 21) * 300
    history_20 = [
        TradingCandle(
            time=bar_start + i * 300,
            open="3600.00",
            high="3601.00",
            low="3599.50",
            close="3600.20",
            volume="100",
        )
        for i in range(20)
    ]
    breakout_ts = bar_start + 20 * 300
    low_breakout = TradingCandle(
        time=breakout_ts,
        open="3600.80",
        high="3602.60",
        low="3600.70",
        close="3602.40",
        volume="50",
    )

    rt.market_data.get_candles = lambda tf, count=25: TradingCandlesResponse(  # type: ignore[method-assign]
        instrument="XAUUSD",
        timeframe=tf,
        source="exness_ws",
        items=[*history_20, low_breakout],
    )
    rt.autopilot._arm_plans_from_cycle(
        plan_visuals=[
            {
                "side": "buy",
                "kind": "breakout",
                "trigger": 3601.80,
                "sl": 3600.80,
                "tp": 3605.00,
                "confirmTf": "M5",
            }
        ],
        cfg=cfg,
        wind_down_reason=None,
        open_positions_count=0,
        cycle_number=31,
        now_ts=float(breakout_ts),
    )
    t_low = _tick("3602.15", "0.20")
    await rt.market_data.publish_tick(t_low)
    assert await rt.active_adapter().list_positions(t_low) == []

    # Same bar with strong volume (vol=160 -> rvol=1.60 >= 0.90) triggers execution
    high_breakout = TradingCandle(
        time=breakout_ts,
        open="3600.80",
        high="3602.60",
        low="3600.70",
        close="3602.40",
        volume="160",
    )
    rt.market_data.get_candles = lambda tf, count=25: TradingCandlesResponse(  # type: ignore[method-assign]
        instrument="XAUUSD",
        timeframe=tf,
        source="exness_ws",
        items=[*history_20, high_breakout],
    )
    await rt.market_data.publish_tick(t_low)
    assert len(await rt.active_adapter().list_positions(t_low)) == 1


def test_honest_empty_or_single_side_plan_visuals_and_memory_invalidation() -> None:
    from app.bot.autopilot_context import _build_memory_entry, extract_cycle_plan_visuals
    from app.schemas.trading import TradingAutopilotLogItem

    # Explicit "planVisuals": [] must NOT be overridden by prose fallback
    raw_empty = (
        '{"analysis": "**Planning:**\\n- Buy jika tembus $3610.00.", '
        '"planVisuals": [], "actions": []}'
    )
    assert extract_cycle_plan_visuals(raw_empty, "**Planning:**\n- Buy jika $3610.00", []) == []

    # Single-side plan preserves strategyTag (capped at 32 chars), confirmTf=M15, invalidation
    raw_single = (
        '{"analysis": "Bullish.", "planVisuals": [{"side": "buy", "priority": "primary", '
        '"kind": "pullback_bounce", "strategyTag": "FVG + Liquidity Sweep Confluence Tag", '
        '"confirmTf": "M15", "zoneLow": 3600.0, "zoneHigh": 3602.0, "invalidation": 3599.0}]}'
    )
    single = extract_cycle_plan_visuals(raw_single, "Bullish.", [])
    assert len(single) == 1
    assert single[0]["side"] == "buy"
    assert single[0]["confirmTf"] == "M15"
    assert len(str(single[0]["strategyTag"])) <= 32
    assert single[0]["invalidation"] == 3599.0

    # Memory entry immediately marks plan expired when live_mid breaches invalidation (< $4.50)
    log = TradingAutopilotLogItem(
        id="ap-inval",
        cycleNumber=42,
        mode="demo_sim",
        providerLabel="mock",
        status="ok",
        analysis="**Planning:**\n- Buy pullback $3601.00",
        actions=[],
        receipts=[],
        planVisuals=single,
        createdAt=datetime.now(UTC),
    )
    # Within $4.50 of 3600.00 (only $2.50 away), yet below invalidation 3599.00 -> EXPIRED
    mem_expired = _build_memory_entry(log, live_mid=3598.50)
    assert mem_expired.get("planExpired") is True
    assert mem_expired["planVisuals"] == []


@pytest.mark.asyncio
async def test_retest_breakout_preserves_stage1_across_ai_cycle_rearming(tmp_path: Path) -> None:
    from app.domain import utc_now
    from app.schemas.trading import TradingCandlesResponse

    rt = TradingRuntime(_settings(tmp_path))
    await rt.market_data.publish_tick(_tick("3610.60", "0.20"))
    await rt.autopilot.start(TradingAutopilotUpdateRequest(autoExecutePlans=True))
    cfg = rt.store.get_autopilot_config()

    now_ts = int(utc_now().timestamp())
    bar1_ts = ((now_ts // 300) - 2) * 300
    bar2_ts = bar1_ts + 300

    rt.market_data.get_candles = lambda tf, count=25: TradingCandlesResponse(  # type: ignore[method-assign]
        instrument="XAUUSD",
        timeframe=tf,
        source="exness_ws",
        items=[
            TradingCandle(
                time=bar1_ts, open="3609.20", high="3611.20", low="3609.00", close="3610.80"
            )
        ],
    )
    rt.autopilot._arm_plans_from_cycle(
        plan_visuals=[
            {"side": "buy", "kind": "retest_breakout", "trigger": 3610.00, "confirmTf": "M5"}
        ],
        cfg=cfg,
        wind_down_reason=None,
        open_positions_count=0,
        cycle_number=50,
        now_ts=float(bar1_ts),
    )
    t1 = _tick("3610.60", "0.20")
    await rt.market_data.publish_tick(t1)
    assert rt.autopilot._armed_plans[0]["breakoutSeenAtBar"] == bar1_ts

    # Next AI cycle re-arms same retest_breakout with trigger nudged by $0.20 (<= $0.50)
    rt.autopilot._arm_plans_from_cycle(
        plan_visuals=[
            {"side": "buy", "kind": "retest_breakout", "trigger": 3610.20, "confirmTf": "M5"}
        ],
        cfg=cfg,
        wind_down_reason=None,
        open_positions_count=0,
        cycle_number=51,
        now_ts=float(bar2_ts),
    )
    assert rt.autopilot._armed_plans[0]["breakoutSeenAtBar"] == bar1_ts


@pytest.mark.asyncio
async def test_public_chart_drops_invalidated_plans_and_candles_exposes_structures(
    tmp_path: Path,
) -> None:
    from fastapi.testclient import TestClient

    from app.bot.quant import detect_active_fvgs
    from app.main import create_app
    from app.public_chart import _extract_public_plan_visuals

    # FVG 50% mitigation status check
    fvg_bars = [
        TradingCandle(time=1000, open="3640.00", high="3641.00", low="3639.50", close="3640.80"),
        TradingCandle(time=1300, open="3640.80", high="3643.50", low="3640.70", close="3643.40"),
        TradingCandle(time=1600, open="3643.40", high="3644.50", low="3643.00", close="3644.20"),
    ]
    bull_fresh, _ = detect_active_fvgs("M5", fvg_bars)
    assert bull_fresh is not None and bull_fresh.status == "fresh"

    mitigated_bars = [
        *fvg_bars,
        TradingCandle(time=1900, open="3644.00", high="3644.20", low="3641.80", close="3643.50"),
    ]
    bull_mit, _ = detect_active_fvgs("M5", mitigated_bars)
    assert bull_mit is not None and bull_mit.status == "mitigated_50"

    app = create_app(_settings(tmp_path), auto_connect_exness=False)
    rt = app.state.runtime
    rt.store.record_autopilot_cycle(
        mode="demo_sim",
        provider_label="mock",
        status="ok",
        price_bid="3602.00",
        price_ask="3602.20",
        analysis="**Kondisi Pasar:** Bullish.\n---\n**Planning:**\n- Buy pullback",
        actions=[],
        receipts=[],
        plan_visuals=[
            {
                "side": "buy",
                "priority": "primary",
                "kind": "pullback_bounce",
                "strategyTag": "FVG",
                "zoneLow": 3600.50,
                "zoneHigh": 3601.80,
                "invalidation": 3599.50,
            }
        ],
    )

    # At live_mid=3601.50 (valid), plan is shown
    snap_valid = rt.chart_activity.snapshot("demo_sim", "XAUUSD", [], live_mid=3601.50)
    assert len(snap_valid.plan_visuals) == 1
    assert snap_valid.plan_visuals[0].strategy_tag == "FVG"
    assert snap_valid.plan_visuals[0].invalidation == 3599.50

    # At live_mid=3599.00 (< invalidation 3599.50), dead plan is dropped
    snap_inval = rt.chart_activity.snapshot("demo_sim", "XAUUSD", [], live_mid=3599.00)
    assert snap_inval.plan_visuals == []
    assert snap_inval.latest_plan_cycle is None

    # Direct _extract_public_plan_visuals distance check (> $4.50)
    pv_far, cyc_far = _extract_public_plan_visuals(
        [
            {
                "outcome": "watching",
                "cycle_number": 9,
                "plan_visuals_json": (
                    '[{"side":"buy","zoneLow":3600.0,"zoneHigh":3602.0}]'
                ),
                "analysis": "",
            }
        ],
        live_mid=3608.00,
    )
    assert pv_far == [] and cyc_far is None

    # GET /v1/trading/candles returns structures (including liquidityZones with zoneLow/zoneHigh)
    from app.schemas.trading import TradingCandlesResponse

    base_ts = 1_700_000_000
    eqh_bars = [
        TradingCandle(time=base_ts + i * 300, open=o, high=h, low=lo, close=c)
        for i, (o, h, lo, c) in enumerate(
            [
                ("3625.00", "3626.00", "3624.50", "3625.50"),
                ("3625.50", "3628.00", "3625.00", "3627.50"),
                ("3627.50", "3630.00", "3627.00", "3628.00"),
                ("3628.00", "3628.50", "3626.00", "3626.50"),
                ("3626.50", "3627.00", "3625.00", "3625.50"),
                ("3625.50", "3627.50", "3625.20", "3627.00"),
                ("3627.00", "3629.00", "3626.80", "3628.50"),
                ("3628.50", "3630.10", "3628.00", "3628.80"),
                ("3628.80", "3629.00", "3626.50", "3627.00"),
                ("3627.00", "3628.00", "3626.00", "3627.50"),
            ]
        )
    ]
    await rt.market_data.publish_tick(_tick("3643.50", "0.20"))
    rt.market_data.get_candles = lambda tf, count=50: TradingCandlesResponse(  # type: ignore[method-assign]
        instrument="XAUUSD",
        timeframe=tf,
        source="exness_ws",
        items=eqh_bars if tf == "M5" else [],
    )
    with TestClient(app) as client:
        resp = client.get("/v1/trading/candles?timeframe=M5&count=50")
        assert resp.status_code == 200
        body = resp.json()
        assert "structures" in body and body["structures"] is not None
        assert set(body["structures"]) == {
            "fvgs",
            "liquidityZones",
            "patternMarkers",
            "volumeProfile",
        }
        eqh_items = [z for z in body["structures"]["liquidityZones"] if z["kind"] == "eqh"]
        assert len(eqh_items) == 1
        assert eqh_items[0]["zoneLow"] == 3630.0
        assert eqh_items[0]["zoneHigh"] == 3630.1


@pytest.mark.asyncio
async def test_room_to_structure_never_negative_and_sniper_quality_gates(tmp_path: Path) -> None:
    from app.bot import autopilot_context
    from app.schemas.trading import TradingCandlesResponse

    rt = TradingRuntime(_settings(tmp_path))
    now = datetime(2026, 4, 2, 14, 0, tzinfo=UTC)
    base_ts = int(now.timestamp()) - 30 * 300
    # Fractal high at 3602.00; last close 3601.50; live ask jumps ABOVE 3602.00 -> 3602.50!
    raw_bars = [
        TradingCandle(
            time=base_ts + i * 300,
            open="3600.00",
            high="3602.00" if i == 10 else "3601.20",
            low="3599.20",
            close="3600.50" if i < 29 else "3601.50",
        )
        for i in range(30)
    ]

    async def fake_candles(_rt, tf, _count):  # type: ignore[no-untyped-def]
        if tf == "M5":
            return raw_bars
        return []

    rt_monkey_orig = autopilot_context._candles
    rt_now_orig = autopilot_context.utc_now
    autopilot_context._candles = fake_candles  # type: ignore[assignment]
    autopilot_context.utc_now = lambda: now  # type: ignore[assignment]
    try:
        await rt.market_data.publish_tick(_tick("3602.30", "0.20"))  # ask = 3602.50 > 3602.00
        ctx = await build_context(
            rt,
            cfg=rt.store.get_autopilot_config(),
            tracks={},
            phase="active",
            wind_down_reason=None,
            effective_interval_seconds=60,
        )
        room = ctx["roomToStructure"]
        assert "m5RoomUpUsd" not in room
        assert room.get("m5InPriceDiscoveryUp") is True
        assert room.get("m5RoomDownUsd", 0) > 0
    finally:
        autopilot_context._candles = rt_monkey_orig  # type: ignore[assignment]
        autopilot_context.utc_now = rt_now_orig  # type: ignore[assignment]

    # Sniper gates: breakout rejection-wick block, closed-bar invalidation, retest depth bound
    await rt.autopilot.start(TradingAutopilotUpdateRequest(autoExecutePlans=True))
    cfg = rt.store.get_autopilot_config()
    b1 = ((int(datetime.now(UTC).timestamp()) // 300) - 3) * 300
    b2 = b1 + 300

    # 1. Buy breakout with huge upper wick (upper_wick > 0.35 * range) is rejected
    wick_breakout = TradingCandle(
        time=b1, open="3609.00", high="3613.50", low="3608.80", close="3610.50", volume="150"
    )
    rt.market_data.get_candles = lambda tf, count=25: TradingCandlesResponse(  # type: ignore[method-assign]
        instrument="XAUUSD", timeframe=tf, source="exness_ws", items=[wick_breakout]
    )
    rt.autopilot._arm_plans_from_cycle(
        plan_visuals=[{"side": "buy", "kind": "breakout", "trigger": 3610.00, "confirmTf": "M5"}],
        cfg=cfg,
        wind_down_reason=None,
        open_positions_count=0,
        cycle_number=60,
        now_ts=float(b1),
    )
    t = _tick("3610.50", "0.20")
    await rt.market_data.publish_tick(t)
    assert await rt.active_adapter().list_positions(t) == []

    # 2. Closed-bar invalidation drops plan even if live tick recovered above invalidation
    inval_bar = TradingCandle(
        time=b1, open="3600.20", high="3600.40", low="3598.20", close="3598.40"
    )
    rt.market_data.get_candles = lambda tf, count=25: TradingCandlesResponse(  # type: ignore[method-assign]
        instrument="XAUUSD", timeframe=tf, source="exness_ws", items=[inval_bar]
    )
    rt.autopilot._arm_plans_from_cycle(
        plan_visuals=[
            {
                "side": "buy",
                "kind": "pullback_bounce",
                "zoneLow": 3599.50,
                "zoneHigh": 3600.50,
                "invalidation": 3598.80,
                "confirmTf": "M5",
            }
        ],
        cfg=cfg,
        wind_down_reason=None,
        open_positions_count=0,
        cycle_number=61,
        now_ts=float(b1),
    )
    t_rec = _tick("3599.80", "0.20")
    await rt.market_data.publish_tick(t_rec)
    assert rt.autopilot._armed_plans == []

    # 3. retest_breakout rejects if retest bar closed > $1.50 past level
    rt.market_data.get_candles = lambda tf, count=25: TradingCandlesResponse(  # type: ignore[method-assign]
        instrument="XAUUSD",
        timeframe=tf,
        source="exness_ws",
        items=[
            TradingCandle(time=b1, open="3609.00", high="3611.00", low="3608.90", close="3610.50"),
            TradingCandle(time=b2, open="3610.20", high="3612.20", low="3610.05", close="3611.90"),
        ],
    )
    rt.autopilot._arm_plans_from_cycle(
        plan_visuals=[
            {
                "side": "buy",
                "kind": "retest_breakout",
                "trigger": 3610.00,
                "maxChaseUsd": 3.00,
                "confirmTf": "M5",
            }
        ],
        cfg=cfg,
        wind_down_reason=None,
        open_positions_count=0,
        cycle_number=62,
        now_ts=float(b1),
    )
    t_deep = _tick("3611.80", "0.20")
    await rt.market_data.publish_tick(t_deep)
    assert await rt.active_adapter().list_positions(t_deep) == []


@pytest.mark.asyncio
async def test_autopilot_stop_auto_resets_only_when_off_and_not_while_winding_down(
    tmp_path: Path,
) -> None:
    import json

    rt = TradingRuntime(_settings(tmp_path))
    await rt.market_data.publish_tick(_tick("3600.00", "0.20"))
    await rt.autopilot.start()

    # 1. Seed a previous cycle log, armed plan, and transient state; stop() with 0 positions
    rt.store.record_autopilot_cycle(
        mode="demo_sim",
        provider_label="Hermes",
        status="ok",
        price_bid="3600.00",
        price_ask="3600.20",
        analysis="**Kondisi Pasar:** Range.\n---\n**Planning:**\n- Buy $3598.00",
        actions=[],
        receipts=[],
        plan_visuals=[{"side": "buy", "kind": "pullback_bounce", "trigger": 3598.0}],
    )
    rt.autopilot._armed_plans = [{"side": "buy", "trigger": 3598.0}]
    rt.autopilot._last_action_feedback = ["rejected"]
    rt.autopilot._last_cycle_price = Decimal("3600.00")

    st_off = await rt.autopilot.stop(reason="user_off")
    assert st_off.phase == "off"
    assert st_off.config.enabled is False
    assert rt.autopilot._armed_plans == []
    assert rt.autopilot._last_action_feedback == []
    assert rt.autopilot._last_cycle_price is None
    assert rt.store.list_autopilot_logs(limit=10) == []
    assert rt.chart_activity.snapshot("demo_sim", "XAUUSD", []).decisions == []

    # 2. Start again, open a position, record analysis, then call stop() -> winding_down
    await rt.autopilot.start()
    d, ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(side="buy", volume="0.01", stopLoss="3599.00"),
        source="ai_agent",
    )
    assert d.allowed and ack is not None and ack.position_id is not None
    rt.store.record_autopilot_cycle(
        mode="demo_sim",
        provider_label="Hermes",
        status="ok",
        price_bid="3600.00",
        price_ask="3600.20",
        analysis="**Kondisi Pasar:** Mengawal posisi.",
        actions=[],
        receipts=[],
    )
    st_wd = await rt.autopilot.stop(reason="user_off")
    assert st_wd.phase == "winding_down"
    assert st_wd.config.enabled is True
    # Must NOT reset while winding_down still has open positions!
    assert len(rt.store.list_autopilot_logs(limit=10)) == 1

    # 3. Wind-down closes final position -> transitions to off AND auto-resets analysis
    async def close_fn(_s: str, u: str) -> tuple[str, str]:
        ctx = json.loads(u.split("LIVE_XAUUSD_TELEMETRY_JSON:\n", 1)[1])
        pid = ctx["openPositions"][0]["id"]
        return "mock", json.dumps(
            {
                "analysis": "Tutup posisi wind-down.",
                "actions": [{"action": "close_position", "positionId": pid}],
            }
        )

    rt.autopilot.set_decision_fn(close_fn)
    await rt.autopilot.run_cycle_once()
    final_st = rt.autopilot.get_state()
    assert final_st.phase == "off"
    assert final_st.config.enabled is False
    assert rt.autopilot._armed_plans == []
    assert rt.store.list_autopilot_logs(limit=10) == []
    assert len(final_st.recent_logs) >= 1
    assert all(log.plan_visuals == [] for log in final_st.recent_logs)


@pytest.mark.asyncio
async def test_public_chart_activity_exposes_autopilot_status_across_phases(
    tmp_path: Path,
) -> None:
    from fastapi.testclient import TestClient

    from app.main import create_app

    app = create_app(_settings(tmp_path), auto_connect_exness=False)
    rt = app.state.runtime
    await rt.market_data.publish_tick(_tick("3600.00", "0.20"))

    with TestClient(app) as client:
        # Phase: off
        r_off = client.get("/v1/trading/public-chart/activity")
        assert r_off.status_code == 200
        body_off = r_off.json()
        assert body_off["autopilotActive"] is False
        assert body_off["autopilotPhase"] == "off"

        # Phase: active
        await rt.autopilot.start()
        r_act = client.get("/v1/trading/public-chart/activity")
        assert r_act.status_code == 200
        body_act = r_act.json()
        assert body_act["autopilotActive"] is True
        assert body_act["autopilotPhase"] == "active"

        # Phase: winding_down
        d, ack = await rt.open_position_guarded(
            TradingOpenPositionRequest(side="buy", volume="0.01", stopLoss="3598.50"),
            source="ai_agent",
        )
        assert d.allowed and ack is not None
        await rt.autopilot.stop(reason="user_off")
        r_wd = client.get("/v1/trading/public-chart/activity")
        assert r_wd.status_code == 200
        body_wd = r_wd.json()
        assert body_wd["autopilotActive"] is True
        assert body_wd["autopilotPhase"] == "winding_down"


@pytest.mark.asyncio
async def test_trade_journal_diagnosis_evaluation_context_injection_and_rest_api(
    tmp_path: Path,
) -> None:
    from fastapi.testclient import TestClient

    from app.bot.journal import classify_session, diagnose_trade, evaluate_trade_journal
    from app.main import create_app

    # 1. Session classification across UTC windows
    assert classify_session("2026-12-02T03:00:00+00:00") == "asia"
    assert classify_session("2026-12-02T09:30:00+00:00") == "london"
    assert classify_session("2026-12-02T15:45:00+00:00") == "ny"
    assert classify_session("2026-12-02T22:30:00+00:00") == "off_hours"

    # 2. Deterministic diagnosis for all losing mistake tags + win tags
    tags_hunt, _ = diagnose_trade(
        side="buy",
        pnl_usd=-1.20,
        close_kind="sl",
        had_nearby_liquidity=True,
    )
    assert "liquidity_stop_hunt" in tags_hunt

    tags_fakeout, _ = diagnose_trade(
        side="buy",
        pnl_usd=-1.10,
        close_kind="sl",
        plan_kind="breakout",
        rvol=0.62,
    )
    assert "low_volume_fakeout" in tags_fakeout

    tags_ct, _ = diagnose_trade(
        side="buy",
        pnl_usd=-1.00,
        close_kind="sl",
        m5_trend="bearish",
        plan_kind="pullback_bounce",
    )
    assert "counter_trend" in tags_ct

    tags_sweep_rev, _ = diagnose_trade(
        side="buy",
        pnl_usd=-0.80,
        close_kind="sl",
        m5_trend="bearish",
        plan_kind="sweep_reversal",
    )
    assert "counter_trend" not in tags_sweep_rev

    tags_spread, _ = diagnose_trade(
        side="sell",
        pnl_usd=-0.90,
        spread_usd=0.45,
    )
    assert "wide_spread_entry" in tags_spread

    tags_tight, _ = diagnose_trade(
        side="buy",
        pnl_usd=-0.85,
        close_kind="sl",
        duration_sec=45,
        sl_distance_usd=0.60,
        atr14=1.50,
    )
    assert "sl_too_tight" in tags_tight
    # Manual/non-SL close must NOT trigger sl_too_tight
    tags_manual_tight, _ = diagnose_trade(
        side="buy",
        pnl_usd=-0.85,
        close_kind="close",
        duration_sec=45,
        sl_distance_usd=0.60,
        atr14=1.50,
    )
    assert "sl_too_tight" not in tags_manual_tight

    tags_gb, _ = diagnose_trade(
        side="buy",
        pnl_usd=-0.40,
        max_favorable_usd=1.60,
    )
    assert "gave_back_profit" in tags_gb

    # BE+ protected stop and breakeven exit must NOT be tagged gave_back_profit
    tags_be_plus, _ = diagnose_trade(
        side="buy",
        pnl_usd=0.05,
        close_kind="sl",
        max_favorable_usd=1.80,
    )
    assert "gave_back_profit" not in tags_be_plus
    tags_be_clean, _ = diagnose_trade(
        side="buy",
        pnl_usd=0.0,
        close_kind="sl",
        m5_trend="bearish",
        spread_usd=0.50,
        max_favorable_usd=2.00,
    )
    assert tags_be_clean == ["profit_locked"]

    tags_win, _ = diagnose_trade(
        side="buy",
        pnl_usd=1.60,
        close_kind="tp",
        strategy_tag="FVG",
    )
    assert "clean_execution" in tags_win
    assert "profit_locked" in tags_win

    # 3. Store idempotency + automated tick close tracking (maxFavorableUsd -> gave_back_profit)
    app = create_app(_settings(tmp_path), auto_connect_exness=False)
    rt = app.state.runtime
    rt.store.update_risk_limits(
        rt.store.get_risk_limits().model_copy(update={"max_daily_loss_usd": "10.00"})
    )
    await rt.market_data.publish_tick(_tick("3600.00", "0.20"))
    await rt.autopilot.start()

    # Open BUY @ Ask=3600.20 with SL=3599.00, tag with breakout + low rvol + nearby liquidity
    d1, ack1 = await rt.open_position_guarded(
        TradingOpenPositionRequest(side="buy", volume="0.01", stopLoss="3599.00"),
        source="autopilot",
    )
    assert d1.allowed and ack1 is not None and ack1.position_id is not None
    rt.autopilot.capture_open_trade_context(
        position_id=ack1.position_id,
        side="buy",
        entry_price="3600.20",
        stop_loss="3599.00",
        spread_usd=0.20,
        entry_source="autopilot",
        strategy_tag="Breakout High",
        plan_kind="breakout",
        m5_trend="bearish",
        rvol=0.65,
        atr14=1.50,
        had_nearby_liquidity=True,
        overwrite_existing=True,
    )
    # Price rallies +$1.60 (Bid=3601.80 -> MFE >= $1.50), then dumps through SL=3599.00
    await rt.market_data.publish_tick(_tick("3601.80", "0.20"))
    await rt.market_data.publish_tick(_tick("3598.90", "0.20"))

    entries_after_loss = rt.store.list_trade_journal("demo_sim", limit=30)
    assert len(entries_after_loss) == 1
    loss_rec = entries_after_loss[0]
    assert loss_rec["outcome"] == "loss"
    assert set(loss_rec["mistakeTags"]) >= {
        "liquidity_stop_hunt",
        "low_volume_fakeout",
        "counter_trend",
        "gave_back_profit",
    }

    # Verify idempotent INSERT OR IGNORE
    assert rt.store.record_trade_journal_entry(loss_rec) is False

    # Open a winning trade and close it cleanly
    await rt.market_data.publish_tick(_tick("3600.00", "0.20"))
    d2, ack2 = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            side="buy", volume="0.01", stopLoss="3598.50", takeProfit="3603.00"
        ),
        source="autopilot",
    )
    assert d2.allowed and ack2 is not None and ack2.position_id is not None
    rt.autopilot.capture_open_trade_context(
        position_id=ack2.position_id,
        side="buy",
        entry_price="3600.20",
        stop_loss="3598.50",
        take_profit="3603.00",
        spread_usd=0.20,
        entry_source="autopilot",
        strategy_tag="FVG Pullback",
        plan_kind="pullback_bounce",
        m5_trend="bullish",
        rvol=1.40,
        atr14=1.50,
        had_nearby_liquidity=False,
        overwrite_existing=True,
    )
    await rt.market_data.publish_tick(_tick("3603.10", "0.20"))

    all_entries = rt.store.list_trade_journal("demo_sim", limit=30)
    assert len(all_entries) == 2
    win_rec = next(e for e in all_entries if e["outcome"] == "win")
    assert "clean_execution" in win_rec["mistakeTags"]

    # 4. Evaluate summary + inject into build_context + build_prompts
    summary = evaluate_trade_journal(all_entries)
    assert summary["totalTrades"] == 2
    assert summary["wins"] == 1
    assert summary["losses"] == 1
    assert summary["breakevens"] == 0
    assert summary["winRatePct"] == 50.0
    assert summary["grossProfitUsd"] > 0
    assert summary["grossLossUsd"] > 0
    assert summary["profitFactor"] is not None
    assert "FVG Pullback" in summary["byStrategy"]
    assert "Breakout High" in summary["byStrategy"]
    assert len(summary["topMistakes"]) >= 4
    assert 1 <= len(summary["improvementActions"]) <= 3

    cfg = rt.store.get_autopilot_config()
    ctx = await build_context(
        rt,
        cfg=cfg,
        tracks=rt.autopilot.position_tracks,
        phase="active",
        wind_down_reason=None,
        effective_interval_seconds=60,
    )
    assert "tradeJournalFeedback" in ctx
    assert ctx["tradeJournalFeedback"]["totalTrades"] == 2
    sys_prompt, user_payload = build_prompts(ctx, cfg)
    assert "tradeJournalFeedback" in sys_prompt
    assert "tradeJournalFeedback" in user_payload

    # 5. GET /v1/trading/autopilot/journal REST endpoint
    with TestClient(app) as client:
        res = client.get("/v1/trading/autopilot/journal?limit=30")
        assert res.status_code == 200
        payload = res.json()
        assert payload["mode"] == "demo_sim"
        assert payload["summary"]["totalTrades"] == 2
        assert len(payload["entries"]) == 2


@pytest.mark.asyncio
async def test_live_chat_persists_open_close_orders_no_pruning_and_chat_only_clear(
    tmp_path: Path,
) -> None:
    import json

    from fastapi.testclient import TestClient

    from app.main import create_app

    app = create_app(_settings(tmp_path), auto_connect_exness=False)
    rt = app.state.runtime
    rt.store.update_risk_limits(
        rt.store.get_risk_limits().model_copy(update={"max_daily_loss_usd": "10.00"})
    )
    await rt.market_data.publish_tick(_tick("3600.00", "0.20"))
    await rt.autopilot.start(
        TradingAutopilotUpdateRequest(
            enabled=True, allowOpenPosition=True, allowClosePosition=True
        )
    )

    async def open_buy_fn(_s: str, _u: str) -> tuple[str, str]:
        return "Hermes:gpt-4o", json.dumps(
            {
                "analysis": "**Kondisi Pasar:** Bullish setup.",
                "actions": [
                    {
                        "action": "open_position",
                        "side": "buy",
                        "volume": "0.01",
                        "stopLoss": "3599.00",
                        "takeProfit": "3604.00",
                    }
                ],
                "planVisuals": [
                    {
                        "side": "buy",
                        "priority": "primary",
                        "kind": "pullback_bounce",
                        "trigger": 3600.0,
                    }
                ],
            }
        )

    rt.autopilot.set_decision_fn(open_buy_fn)
    cycle_open = await rt.autopilot.run_cycle_once()
    assert cycle_open is not None

    positions = await rt.active_adapter().list_positions(rt.market_data.latest_tick)
    assert len(positions) == 1
    pid1 = positions[0].id

    # Manual close outside an AI cycle records a concise system close event in autopilot_logs
    ack = await rt.close_position_guarded(
        pid1, source="manual", quote=rt.market_data.latest_tick, reason="take_manual"
    )
    assert ack.status == "confirmed"

    # Manual open closed via SL tick also records a concise system close event
    d2, ack2 = await rt.open_position_guarded(
        TradingOpenPositionRequest(side="buy", volume="0.01", stopLoss="3599.00"),
        source="manual",
    )
    assert d2.allowed and ack2 is not None
    await rt.market_data.publish_tick(_tick("3598.80", "0.20"))

    st_before_reset = rt.autopilot.get_state(log_limit=50)
    assert len(st_before_reset.recent_logs) == 3
    close_logs = [log for log in st_before_reset.recent_logs if log.provider_label == "system"]
    assert len(close_logs) == 2
    assert all(log.engine_type == "system" for log in close_logs)
    assert all(log.actions[0]["action"] == "close_position" for log in close_logs)
    assert all(log.receipts[0].startswith("CLOSED BUY @") for log in close_logs)

    # Resetting analysis or stopping Autopilot strips chart plans & AI memory, keeping Live Chat
    st_after_stop = await rt.autopilot.stop(reason="user_off")
    assert st_after_stop.phase == "off"
    assert rt.store.list_autopilot_logs(limit=20, for_analysis=True) == []
    assert rt.chart_activity.snapshot("demo_sim", "XAUUSD", []).decisions == []
    assert len(st_after_stop.recent_logs) == 3
    assert all(log.plan_visuals == [] for log in st_after_stop.recent_logs)

    # Recording >60 cycles never prunes SQLite audit rows; state defaults/caps up to 50/100
    for idx in range(65):
        rt.store.record_autopilot_cycle(
            mode="demo_sim",
            provider_label="Hermes:gpt-4o",
            engine_type="hermes",
            model_name="gpt-4o",
            status="ok",
            price_bid="3600.00",
            price_ask="3600.20",
            analysis=f"Cycle {idx}",
            actions=[],
            receipts=[],
        )
    all_audit_cycles = rt.store.query_audit_cycles(mode="demo_sim", limit=200)
    assert len(all_audit_cycles) >= 68

    with TestClient(app) as client:
        st_res = client.get("/v1/trading/autopilot/state?logLimit=50")
        assert st_res.status_code == 200
        assert len(st_res.json()["recentLogs"]) == 50

    # Clear Chat hides Live Chat bubbles without deleting permanent audit history
    rt.store.reset_view("demo_sim", "chat")
    assert rt.autopilot.get_state(log_limit=50).recent_logs == []
    assert len(rt.store.query_audit_cycles(mode="demo_sim", limit=200)) >= 68


@pytest.mark.asyncio
async def test_audit_sessions_engine_comparison_export_and_chat_error_surfacing(
    tmp_path: Path,
) -> None:
    import csv
    import io
    import json
    from dataclasses import replace

    import httpx
    from fastapi.testclient import TestClient

    from app.ai.client import invoke_ai_detailed
    from app.chat.hermes import TradingChatRequest
    from app.main import create_app

    # 1. Verify invoke_ai_detailed extracts structured CLI/Hermes metadata from bridge response
    mock_advise_transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            json={
                "content": '{"analysis": "Hold", "actions": []}',
                "providerLabel": "CLI:codex-cli",
                "mode": "cli",
                "engineType": "cli",
                "modelName": "codex-cli",
                "latencyMs": 145,
                "usage": {"prompt_tokens": 80, "completion_tokens": 20},
            },
        )
    )
    bridge_settings = replace(_settings(tmp_path), gateway_ai_bridge_url="http://bridge.local")
    invoked = await invoke_ai_detailed(
        bridge_settings, "sys", "usr", transport=mock_advise_transport
    )
    assert invoked["engineType"] == "cli"
    assert invoked["modelName"] == "codex-cli"
    assert invoked["latencyMs"] == 145
    assert invoked["usage"] == {"input": 80, "output": 20, "total": 100}
    assert invoked["providerLabel"] == "CLI:codex-cli"

    # 2. Run two distinct AI Autopilot sessions (Hermes winner vs CLI loser) and verify audit API
    app = create_app(_settings(tmp_path), auto_connect_exness=False)
    rt = app.state.runtime
    rt.store.update_risk_limits(
        rt.store.get_risk_limits().model_copy(update={"max_daily_loss_usd": "10.00"})
    )
    await rt.market_data.publish_tick(_tick("3600.00", "0.20"))

    # Session 1: Hermes gpt-4o -> BUY wins via TP
    await rt.autopilot.start(
        TradingAutopilotUpdateRequest(
            enabled=True, allowOpenPosition=True, allowClosePosition=True
        )
    )

    async def hermes_session_fn(_s: str, _u: str) -> tuple[str, str]:
        return "Hermes:gpt-4o", json.dumps(
            {
                "analysis": "Hermes BUY breakout",
                "actions": [
                    {
                        "action": "open_position",
                        "side": "buy",
                        "volume": "0.01",
                        "stopLoss": "3599.00",
                        "takeProfit": "3602.40",
                    }
                ],
            }
        )

    rt.autopilot.set_decision_fn(hermes_session_fn)
    await rt.autopilot.run_cycle_once()
    await rt.market_data.publish_tick(_tick("3602.50", "0.20"))
    await rt.autopilot.stop(reason="user_off")

    # Session 2: CLI claude-sonnet -> SELL loses via SL
    await rt.autopilot.start(
        TradingAutopilotUpdateRequest(
            enabled=True, allowOpenPosition=True, allowClosePosition=True
        )
    )

    async def cli_session_fn(_s: str, _u: str) -> tuple[str, str]:
        return "CLI:claude (claude-sonnet) @ 120ms", json.dumps(
            {
                "analysis": "CLI SELL fade",
                "actions": [
                    {
                        "action": "open_position",
                        "side": "sell",
                        "volume": "0.01",
                        "stopLoss": "3603.40",
                        "takeProfit": "3599.00",
                    }
                ],
            }
        )

    rt.autopilot.set_decision_fn(cli_session_fn)
    await rt.autopilot.run_cycle_once()
    await rt.market_data.publish_tick(_tick("3603.50", "0.20"))
    await rt.autopilot.stop(reason="user_off")

    sessions_db = rt.store.list_autopilot_sessions(mode="demo_sim", limit=20)
    assert len(sessions_db) == 2
    assert all(s["status"] == "ended" and s["endReason"] == "user_off" for s in sessions_db)

    hermes_session = next(s for s in sessions_db if s["engineType"] == "hermes")
    assert hermes_session["tokenUsage"]["calls"] >= 1
    rt.store.record_autopilot_token_usage(
        hermes_session["id"], invoked["usage"], engine_type="hermes", model_name="gpt-4o",
    )
    rt.store.record_autopilot_token_usage(
        hermes_session["id"], {"total": 25}, engine_type="hermes", model_name="second-model",
    )

    with TestClient(app) as client:
        audit_res = client.get("/v1/trading/autopilot/audit?limit=100")
        assert audit_res.status_code == 200
        audit = audit_res.json()
        usage = next(s["tokenUsage"] for s in audit["sessions"] if s["id"] == hermes_session["id"])
        assert usage == {
            "calls": hermes_session["tokenUsage"]["calls"] + 2,
            "reportedCalls": 2,
            "inputTokens": 80,
            "outputTokens": 20,
            "totalTokens": 125,
        }
        cli_usage = next(s["tokenUsage"] for s in audit["sessions"] if s["engineType"] == "cli")
        assert cli_usage["totalTokens"] is None and cli_usage["reportedCalls"] == 0
        usage_by_model = {m["modelName"]: m["tokenUsage"] for m in audit["byModel"]}
        assert usage_by_model["gpt-4o"]["totalTokens"] == 100
        assert usage_by_model["second-model"]["totalTokens"] == 25
        assert "second-model" in audit["filters"]["availableModels"]
        filtered = client.get("/v1/trading/autopilot/audit?modelName=second-model").json()
        assert filtered["byModel"][0]["tokenUsage"]["totalTokens"] == 25
        assert audit["overall"]["sessionsCount"] == 2
        assert audit["overall"]["totalTrades"] == 2
        assert audit["overall"]["wins"] == 1
        assert audit["overall"]["losses"] == 1
        assert "gpt-4o" in audit["filters"]["availableModels"]
        assert "claude-sonnet" in audit["filters"]["availableModels"]
        assert set(audit["filters"]["availableEngines"]) >= {"hermes", "cli"}

        engines_map = {item["engineType"]: item for item in audit["byEngine"]}
        assert "hermes" in engines_map and "cli" in engines_map
        assert engines_map["hermes"]["wins"] == 1
        assert engines_map["hermes"]["netPnlUsd"] > 0
        assert engines_map["cli"]["losses"] == 1
        assert engines_map["cli"]["netPnlUsd"] < 0

        # byModel leaderboard sorted by netPnlUsd desc -> gpt-4o first
        assert audit["byModel"][0]["modelName"] == "gpt-4o"
        assert audit["byModel"][-1]["modelName"] == "claude-sonnet"

        assert len(audit["sessions"]) == 2
        assert all(s["tradesCount"] == 1 for s in audit["sessions"])
        assert all(s["durationSec"] is not None for s in audit["sessions"])

        # Filtered audit query
        hermes_only = client.get("/v1/trading/autopilot/audit?engineType=hermes&modelName=gpt-4o")
        assert hermes_only.status_code == 200
        h_json = hermes_only.json()
        assert h_json["overall"]["totalTrades"] == 1
        assert h_json["overall"]["wins"] == 1
        assert h_json["overall"]["netPnlUsd"] > 0

        # Export CSV (trades & cycles) + JSON
        exp_trades = client.get("/v1/trading/autopilot/audit/export?format=csv&scope=trades")
        assert exp_trades.status_code == 200
        assert "attachment;" in exp_trades.headers.get("content-disposition", "")
        trade_rows = list(csv.DictReader(io.StringIO(exp_trades.text)))
        assert len(trade_rows) == 2

        exp_cycles = client.get("/v1/trading/autopilot/audit/export?format=csv&scope=cycles")
        assert exp_cycles.status_code == 200
        cycle_rows = list(csv.DictReader(io.StringIO(exp_cycles.text)))
        assert len(cycle_rows) >= 2

        exp_json = client.get("/v1/trading/autopilot/audit/export?format=json&scope=trades")
        assert exp_json.status_code == 200
        assert exp_json.json()["overall"]["totalTrades"] == 2

    # 3. Chat bridge failure (HTTP 502 or timeout) MUST emit explicit error without fake fallback
    rt.settings = replace(rt.settings, gateway_ai_bridge_url="http://bridge.local")
    rt.chat._transport = httpx.MockTransport(
        lambda request: httpx.Response(502, text="CLI exited with code 2")
    )
    err_chunks = [
        chunk
        async for chunk in rt.chat.stream_reply(TradingChatRequest(message="analisa xauusd"))
    ]
    joined_err = "".join(err_chunks)
    assert "HTTP 502" in joined_err
    assert "CLI exited with code 2" in joined_err
    assert "belum dikonfigurasi" not in joined_err

    def _raise_timeout(_req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("stream read timed out")

    rt.chat._transport = httpx.MockTransport(_raise_timeout)
    to_chunks = [
        chunk
        async for chunk in rt.chat.stream_reply(TradingChatRequest(message="analisa xauusd"))
    ]
    joined_to = "".join(to_chunks)
    assert "timeout" in joined_to.lower()
    assert "belum dikonfigurasi" not in joined_to


@pytest.mark.asyncio
async def test_fast_profit_guard_atr_scaling_and_sell_side(tmp_path: Path) -> None:
    rt = TradingRuntime(_settings(tmp_path))
    rt.store.update_risk_limits(  # money (USD) curve under test; default is R
        rt.store.get_risk_limits().model_copy(update={"ratchet_profile": "USD"})
    )
    rt.demo.update_profile(
        TradingDemoProfileUpdate(
            initialBalance="10.00",
            accountType="standard",
            leverage=2000,
            swapFree=True,
        )
    )
    await rt.market_data.publish_tick(_tick("3500.00", "0.20"))
    await rt.autopilot.start(TradingAutopilotUpdateRequest(fastProfitGuard=True))

    d, ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="XAUUSD",
            side="sell",
            volume="0.01",
            stopLoss="3502.00",
            takeProfit="3480.00",
        ),
        source="ai_agent",
    )
    assert d.allowed and ack is not None
    # SELL opened at Bid=3500.00, SL=3502.00 -> risk $2.00; true BE = 3499.80.
    # Ask = 3499.00 (+$1.00 < 1R) -> BREATHING, SL untouched
    await rt.market_data.publish_tick(_tick("3498.80", "0.20"))  # ask = 3499.00
    pos_half = (await rt.demo.list_positions(rt.market_data.latest_tick))[0]
    assert pos_half.stop_loss == "3502.00"

    # Ask = 3498.00 (+$2.00 = 1R) -> lock $1.00 below true BE (3498.80)
    await rt.market_data.publish_tick(_tick("3497.80", "0.20"))  # ask = 3498.00
    pos_be = (await rt.demo.list_positions(rt.market_data.latest_tick))[0]
    assert pos_be.stop_loss == "3498.80"

    # Ask = 3494.50 (+$5.50 peak) -> curve extends past the last $5 step (lock $3.58: 3496.22)
    await rt.market_data.publish_tick(_tick("3494.30", "0.20"))  # ask = 3494.50
    pos_s5 = (await rt.demo.list_positions(rt.market_data.latest_tick))[0]
    assert pos_s5.stop_loss == "3496.22"

    # Ask = 3486.80 (+$13.20 peak) -> BIG_RUNNER (3491.22); the bounce does not loosen it
    await rt.market_data.publish_tick(_tick("3486.60", "0.20"))  # ask = 3486.80
    pos_big = (await rt.demo.list_positions(rt.market_data.latest_tick))[0]
    assert pos_big.stop_loss == "3491.22"
    await rt.market_data.publish_tick(_tick("3489.00", "0.20"))
    pos_bounce = (await rt.demo.list_positions(rt.market_data.latest_tick))[0]
    assert pos_bounce.stop_loss == "3491.22"


@pytest.mark.asyncio
async def test_armed_plan_tick_storm_inval_buffer_chase_060_and_adapter_candles(
    tmp_path: Path,
) -> None:
    from app.schemas.trading import TradingCandlesResponse, TradingRiskLimits

    rt = TradingRuntime(_settings(tmp_path))
    rt.store.update_risk_limits(
        TradingRiskLimits(
            maxLotPerTrade="0.01",
            maxOpenPositions=1,
            maxDailyLossUsd="3.00",
            maxSpreadUsd="0.25",
            # Sizing counts the live spread as cost: $1.70 SL + $0.40 spread must fit the cap
            # so the wide-spread tick reaches the HardRiskGuard below.
            maxRiskPerTradeUsd="2.50",
        )
    )
    await rt.market_data.publish_tick(_tick("3600.50", "0.20"))
    await rt.autopilot.start(TradingAutopilotUpdateRequest(autoExecutePlans=True))
    cfg = rt.store.get_autopilot_config()

    now_ts = int(datetime.now(UTC).timestamp())
    bar_ts = ((now_ts // 300) - 2) * 300
    good_bar = TradingCandle(
        time=bar_ts, open="3600.00", high="3601.20", low="3599.80", close="3600.90", volume="150"
    )

    candle_calls = {"n": 0}

    async def fake_adapter_candles(tf, count=30, start=None, end=None):  # type: ignore[no-untyped-def]
        candle_calls["n"] += 1
        assert count == 30
        return TradingCandlesResponse(
            instrument="XAUUSD", timeframe=tf, source="exness_rest", items=[good_bar]
        )

    rt.demo.get_candles = fake_adapter_candles  # type: ignore[method-assign]

    # 1. Default maxChaseUsd=0.60 expires a $0.70 chase when omitted
    rt.autopilot._arm_plans_from_cycle(
        plan_visuals=[
            {
                "side": "buy",
                "kind": "pullback_bounce",
                "zoneLow": 3599.50,
                "zoneHigh": 3600.30,
                "sl": 3598.80,
                "tp": 3603.00,
                "invalidation": 3599.00,
                "confirmTf": "M5",
            }
        ],
        cfg=cfg,
        wind_down_reason=None,
        open_positions_count=0,
        cycle_number=70,
        now_ts=float(bar_ts),
    )
    await rt.market_data.publish_tick(_tick("3600.80", "0.20"))  # ask=3601.00 -> chase 0.70 > 0.60
    assert candle_calls["n"] >= 1
    assert rt.autopilot._armed_plans == []

    # 2. Live invalidation $0.30 buffer: bid=3598.80 (only $0.20 below 3599.00) must NOT kill plan
    rt.autopilot._arm_plans_from_cycle(
        plan_visuals=[
            {
                "side": "buy",
                "kind": "pullback_bounce",
                "zoneLow": 3599.50,
                "zoneHigh": 3600.30,
                "sl": 3598.80,
                "tp": 3603.00,
                "invalidation": 3599.00,
                "confirmTf": "M5",
            }
        ],
        cfg=cfg,
        wind_down_reason=None,
        open_positions_count=0,
        cycle_number=71,
        now_ts=float(bar_ts),
    )
    # Wait on a tick before any bar closes; here bar_ts already exists, so use bar_ts + 300 bucket
    rt.autopilot._armed_plans[0]["createdBarBucket"] = bar_ts + 300
    await rt.market_data.publish_tick(_tick("3598.80", "0.20"))
    assert len(rt.autopilot._armed_plans) == 1
    # Breach beyond $0.30 buffer (bid=3598.65 <= 3598.70) kills the plan
    await rt.market_data.publish_tick(_tick("3598.65", "0.20"))
    assert rt.autopilot._armed_plans == []

    # 3. Tick-Storm fix: guard rejection sets lastEvaluatedBarTime and avoids retries on same bar
    open_attempts: list[dict[str, object]] = []
    orig_open = rt.open_position_guarded

    async def spy_open(*args, **kwargs):  # type: ignore[no-untyped-def]
        open_attempts.append(kwargs)
        return await orig_open(*args, **kwargs)

    rt.open_position_guarded = spy_open  # type: ignore[method-assign]
    rt.autopilot._arm_plans_from_cycle(
        plan_visuals=[
            {
                "side": "buy",
                "kind": "pullback_bounce",
                "zoneLow": 3599.50,
                "zoneHigh": 3600.30,
                "sl": 3598.80,
                "tp": 3603.50,
                "confirmTf": "M5",
            }
        ],
        cfg=cfg,
        wind_down_reason=None,
        open_positions_count=0,
        cycle_number=72,
        now_ts=float(bar_ts),
    )
    # Wide spread ($0.40 > $0.25) causes HardRiskGuard rejection on tick 1
    await rt.market_data.publish_tick(_tick("3600.10", "0.40"))
    await rt.market_data.publish_tick(_tick("3600.12", "0.40"))
    await rt.market_data.publish_tick(_tick("3600.15", "0.20"))
    assert len(open_attempts) == 1
    assert open_attempts[0].get("expected_entry_price") == "3600.50"
    assert rt.autopilot._armed_plans[0]["lastEvaluatedBarTime"] == bar_ts


def test_journal_breakeven_scratches_all_wins_and_audit_accounting_identity() -> None:
    from app.bot.audit import _compute_group_metrics
    from app.bot.journal import evaluate_trade_journal

    entries = [
        {"pnlUsd": 1.20, "outcome": "win", "strategyTag": "FVG", "sessionName": "ny"},
        {"pnlUsd": 0.03, "outcome": "breakeven", "strategyTag": "FVG", "sessionName": "ny"},
        {"pnlUsd": -0.04, "outcome": "breakeven", "strategyTag": "FVG", "sessionName": "ny"},
        {"pnlUsd": -0.80, "outcome": "loss", "strategyTag": "FVG", "sessionName": "ny"},
    ]
    j_sum = evaluate_trade_journal(entries)
    assert j_sum["wins"] == 1
    assert j_sum["losses"] == 1
    assert j_sum["breakevens"] == 2
    assert j_sum["netPnlUsd"] == 0.39
    assert j_sum["grossProfitUsd"] == 1.23
    assert j_sum["grossLossUsd"] == 0.84
    assert round(j_sum["grossProfitUsd"] - j_sum["grossLossUsd"], 2) == j_sum["netPnlUsd"]
    assert j_sum["avgWinUsd"] == 1.20
    assert j_sum["avgLossUsd"] == 0.80

    # wins > 0 and losses == 0 handled gracefully
    all_wins = evaluate_trade_journal(
        [{"pnlUsd": 1.50, "outcome": "win", "strategyTag": "FVG", "sessionName": "london"}]
    )
    assert all_wins["wins"] == 1 and all_wins["losses"] == 0
    assert all_wins["profitFactor"] is None
    assert all_wins["avgLossUsd"] == 0.0

    # Audit metrics: breakeven identity + expectancyUsd + chronological maxDrawdownUsd
    # Passed newest-first (as returned by SQLite query_audit_trades)
    audit_trades = [
        {"pnlUsd": 0.50, "outcome": "win", "closedAt": "2026-12-02T12:04:00+00:00"},
        {"pnlUsd": -1.00, "outcome": "loss", "closedAt": "2026-12-02T12:03:00+00:00"},
        {"pnlUsd": -0.80, "outcome": "loss", "closedAt": "2026-12-02T12:02:00+00:00"},
        {"pnlUsd": -0.03, "outcome": "breakeven", "closedAt": "2026-12-02T12:01:00+00:00"},
        {"pnlUsd": 2.00, "outcome": "win", "closedAt": "2026-12-02T12:00:00+00:00"},
    ]
    # Chronological equity: +2.00 -> +1.97 -> +1.17 -> +0.17 -> +0.67 (max DD = 2.00 - 0.17 = 1.83)
    gm = _compute_group_metrics(session_ids={"s1"}, cycles=[], trades=audit_trades)
    assert gm["grossProfitUsd"] == 2.50
    assert gm["grossLossUsd"] == 1.83
    assert gm["netPnlUsd"] == 0.67
    assert round(gm["grossProfitUsd"] - gm["grossLossUsd"], 2) == gm["netPnlUsd"]
    assert gm["expectancyUsd"] == 0.13
    assert gm["maxDrawdownUsd"] == 1.83


def test_public_chart_scrubs_new_private_terms_and_normalizes_xau_suffixes(
    tmp_path: Path,
) -> None:
    from app.main import create_app
    from app.public_chart import _public_commentary
    from app.schemas.trading import TradingPosition

    for leak in (
        "ekuitas tersisa $12.50",
        "modal awal $10",
        "komisi $0.07 per transaksi",
        "SL terkunci +$0.85 di atas entry",
        "mengamankan $1.20 sebelum resistance",
        "risiko $1.50 per posisi",
        "batas $2.00 harian tercapai",
    ):
        raw_leak = (
            f"**Kondisi Pasar:** Emas stabil.\n---\n**STATUS:** {leak}."
        )
        parsed = _public_commentary(raw_leak)
        assert parsed is not None
        assert parsed.market == "Emas stabil."
        assert parsed.positions is None

    # Legitimate Bahasa Indonesia support/resistance ("batas bawah $3638.00") must remain visible
    ok_raw = (
        "**Kondisi Pasar:** XAUUSDm menguji batas bawah $3638.00 dengan spread $0.18.\n---\n"
        "**Analisa:** XAUUSDc bertahan di atas EMA20 dan XAUUSDz mengarah naik.\n---\n"
        "**Planning:**\n- **Buy jika** M5 close di atas $3642.00.\n---\n"
        "**STATUS:** Menunggu konfirmasi."
    )
    ok_parsed = _public_commentary(ok_raw)
    assert ok_parsed is not None
    assert ok_parsed.market is not None
    assert "XAUUSDm" not in ok_parsed.market and "XAUUSDc" not in ok_parsed.market
    assert "XAUUSDz" not in ok_parsed.market and "XAUUSD" in ok_parsed.market
    assert "batas bawah $3638.00" in ok_parsed.market

    rt = create_app(_settings(tmp_path), auto_connect_exness=False).state.runtime
    rt.chart_activity.record(
        "real",
        "pos-xau-m",
        "XAUUSDm",
        "buy",
        "open",
        "open:pos-xau-m",
        price="3640.00",
        stop_loss="3638.50",
    )
    snap = rt.chart_activity.snapshot(
        "real",
        "XAUUSD",
        [
            TradingPosition(
                id="pos-xau-m",
                mode="real",
                instrument="XAUUSDm",
                side="buy",
                volume="0.01",
                openPrice="3640.00",
                currentPrice="3641.00",
                stopLoss="3638.50",
                floatingPnl="1.00",
                commission="0.00",
                swap="0.00",
                usedMargin="1.00",
                openedAt=datetime.now(UTC),
            )
        ],
    )
    assert len(snap.positions) == 1
    assert len(snap.actions) == 1

def test_compute_fibonacci_sl_stage_progression_and_edge_cases() -> None:
    from app.bot.autopilot import compute_fibonacci_sl_stage

    be = Decimal("0.15")

    # Below Stage 0
    assert compute_fibonacci_sl_stage(
        best_move=Decimal("0.95"),
        move_usd=Decimal("0.95"),
        cur_sl_dist=Decimal("2.00"),
        be_offset=be,
    ) == (None, "", False)
    # SL already <= $1.10 -> no SL-Half
    assert compute_fibonacci_sl_stage(
        best_move=Decimal("1.50"),
        move_usd=Decimal("1.20"),
        cur_sl_dist=Decimal("1.10"),
        be_offset=be,
    ) == (None, "", False)
    # SL-Half ($2.00 -> -$1.00) at +$1.00
    assert compute_fibonacci_sl_stage(
        best_move=Decimal("1.00"),
        move_usd=Decimal("0.95"),
        cur_sl_dist=Decimal("2.00"),
        be_offset=be,
    ) == (Decimal("-1.00"), "SL-Half", True)
    # SL-Half ($4.00 -> -$2.00) requires half_trigger = min(1.60, max(1.00, 2.00)) = 1.60
    assert compute_fibonacci_sl_stage(
        best_move=Decimal("1.50"),
        move_usd=Decimal("1.50"),
        cur_sl_dist=Decimal("4.00"),
        be_offset=be,
    ) == (None, "", False)
    assert compute_fibonacci_sl_stage(
        best_move=Decimal("1.60"),
        move_usd=Decimal("1.60"),
        cur_sl_dist=Decimal("4.00"),
        be_offset=be,
    ) == (Decimal("-2.00"), "SL-Half", True)
    # SL-Half move_usd < 0.90 blocked
    assert compute_fibonacci_sl_stage(
        best_move=Decimal("1.20"),
        move_usd=Decimal("0.85"),
        cur_sl_dist=Decimal("2.00"),
        be_offset=be,
    ) == (None, "", False)

    # Stage 1 BE+: requires best_move >= 2.00 and move_usd >= 1.40
    assert compute_fibonacci_sl_stage(
        best_move=Decimal("2.00"),
        move_usd=Decimal("1.40"),
        cur_sl_dist=Decimal("1.00"),
        be_offset=be,
    ) == (Decimal("0.15"), "BE+", False)
    # Peak +$2.10 pulled back to +$1.10 with SL at -$2.00 -> falls back to SL-Half
    assert compute_fibonacci_sl_stage(
        best_move=Decimal("2.10"),
        move_usd=Decimal("1.10"),
        cur_sl_dist=Decimal("2.00"),
        be_offset=be,
    ) == (Decimal("-1.00"), "SL-Half", True)

    # Dynamic Fibonacci SL+ ladder: 3->+1, 5->+3, 8->+5, 13->+8, 21->+13, 34->+21, 55->+34
    expected_ladder = [
        ("3.00", "1.00", "SL+ Fib 3"),
        ("4.99", "1.00", "SL+ Fib 3"),
        ("5.00", "3.00", "SL+ Fib 5"),
        ("8.00", "5.00", "SL+ Fib 8"),
        ("13.00", "8.00", "SL+ Fib 13"),
        ("21.00", "13.00", "SL+ Fib 21"),
        ("34.00", "21.00", "SL+ Fib 34"),
        ("55.00", "34.00", "SL+ Fib 55"),
    ]
    for peak_s, lock_s, label in expected_ladder:
        assert compute_fibonacci_sl_stage(
            best_move=Decimal(peak_s),
            move_usd=Decimal(peak_s),
            cur_sl_dist=None,
            be_offset=be,
        ) == (Decimal(lock_s), label, False)

    # Fib 3 respects larger be_offset (> $1.00)
    assert compute_fibonacci_sl_stage(
        best_move=Decimal("3.20"),
        move_usd=Decimal("3.00"),
        cur_sl_dist=None,
        be_offset=Decimal("1.25"),
    ) == (Decimal("1.25"), "SL+ Fib 3", False)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("bid", "age_seconds", "reason"),
    [
        ("3599.80", 901, "ttl_expired"),
        ("3597.90", 0, "sl_breached"),
    ],
)
@pytest.mark.usefixtures("generic_pending_rules")
async def test_demo_reaps_pending_limit_before_triggering_fill(
    tmp_path: Path, bid: str, age_seconds: int, reason: str
) -> None:
    from dataclasses import replace

    from app.schemas.trading import TradingPlaceOrderRequest

    rt = TradingRuntime(_settings(tmp_path))
    rt.store.update_risk_limits(
        rt.store.get_risk_limits().model_copy(
            update={"allow_pending_orders": True}
        )
    )
    await rt.market_data.publish_tick(_tick("3601.00"))
    rt.store.set_autopilot_enabled(True, reason="test")
    decision, ack = await rt.place_order_guarded(
        TradingPlaceOrderRequest(
            orderType="limit",
            side="buy",
            volume="0.01",
            price="3600.00",
            stopLoss="3598.00",
            takeProfit="3604.00",
        ),
        source="autopilot",
    )
    assert decision.allowed and ack and ack.order_id

    tick = _tick(bid)
    await rt.market_data.publish_tick(
        replace(tick, source_timestamp=tick.source_timestamp + timedelta(seconds=age_seconds))
    )

    assert await rt.demo.list_orders() == []
    assert await rt.demo.list_positions(tick) == []
    assert (await rt.demo.list_history()).items == []
    assert any(
        record.event_type == "demo.order.cancelled"
        and record.payload == {"orderId": ack.order_id, "reason": reason}
        for record in rt.store.list_audit_records()
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("generic_pending_rules")
async def test_pending_order_reaper_ttl_target_run_sl_breach_blackout_and_real_throttle(
    tmp_path: Path,
) -> None:
    from app.bot.autopilot import PENDING_ORDER_TTL_SECONDS
    from app.domain import utc_now
    from app.schemas.trading import (
        TradingCalendarEvent,
        TradingOrder,
        TradingPlaceOrderRequest,
        TradingRiskLimits,
    )

    rt = TradingRuntime(_settings(tmp_path))
    rt.store.update_risk_limits(
        TradingRiskLimits(
            maxLotPerTrade="0.01",
            maxOpenPositions=4,
            maxDailyLossUsd="20.00",
            allowPendingOrders=True,
        )
    )
    await rt.market_data.publish_tick(_tick("3601.00", "0.20"))
    await rt.autopilot.start()

    # 1. Target-run >= 50%: BUY LIMIT @ 3600.00, SL 3598.00, TP 3604.00 (50% = bid >= 3602.00)
    d1, ack1 = await rt.place_order_guarded(
        TradingPlaceOrderRequest(
            orderType="limit",
            side="buy",
            volume="0.01",
            price="3600.00",
            stopLoss="3598.00",
            takeProfit="3604.00",
        ),
        source="autopilot",
    )
    assert d1.allowed and ack1 is not None and ack1.order_id is not None

    # At bid=3601.90 (47.5% run < 50%), order stays active
    await rt.market_data.publish_tick(_tick("3601.90", "0.20"))
    assert len(await rt.demo.list_orders()) == 1

    # At bid=3602.00 (50.0% run >= 50%), reaper auto-cancels it
    await rt.market_data.publish_tick(_tick("3602.00", "0.20"))
    assert await rt.demo.list_orders() == []

    # 2. Target-run >= 50% on SELL LIMIT (tick.ask): SELL @ 3605.00, TP 3601.00 (ask <= 3603.00)
    await rt.market_data.publish_tick(_tick("3603.80", "0.20"))
    d2, ack2 = await rt.place_order_guarded(
        TradingPlaceOrderRequest(
            orderType="limit",
            side="sell",
            volume="0.01",
            price="3605.00",
            stopLoss="3607.00",
            takeProfit="3601.00",
        ),
        source="autopilot",
    )
    assert d2.allowed and ack2 is not None
    await rt.market_data.publish_tick(_tick("3602.80", "0.20"))  # ask = 3603.00 -> 50% run
    assert await rt.demo.list_orders() == []

    # 3. TTL >= 15 minutes auto-cancels
    await rt.market_data.publish_tick(_tick("3601.00", "0.20"))
    d3, ack3 = await rt.place_order_guarded(
        TradingPlaceOrderRequest(
            orderType="limit",
            side="buy",
            volume="0.01",
            price="3600.00",
            stopLoss="3598.00",
            takeProfit="3604.00",
        ),
        source="autopilot",
    )
    assert d3.allowed and ack3 is not None and ack3.order_id is not None
    future_ts = utc_now() + timedelta(seconds=PENDING_ORDER_TTL_SECONDS + 5)
    future_tick = TickSnapshot(
        instrument="XAUUSD",
        bid=Decimal("3601.00"),
        ask=Decimal("3601.20"),
        point_digits=2,
        source_timestamp=future_ts,
        observed_at=utc_now(),
        source="exness_ws",
    )
    reaped_ttl = await rt.autopilot.on_tick(future_tick)
    assert any("ttl_expired" in r for r in reaped_ttl)
    assert await rt.demo.list_orders() == []

    # 4. SL Breached cancels LIMIT, while BUY STOP with SL between live & trigger is preserved
    await rt.market_data.publish_tick(_tick("3605.00", "0.20"))
    d_stop, ack_stop = await rt.place_order_guarded(
        TradingPlaceOrderRequest(
            orderType="stop",
            side="buy",
            volume="0.01",
            price="3608.00",
            stopLoss="3606.00",  # Between live bid (3605.00) and stop trigger (3608.00)
            takeProfit="3612.00",
        ),
        source="autopilot",
    )
    assert d_stop.allowed and ack_stop is not None
    await rt.market_data.publish_tick(_tick("3605.10", "0.20"))
    assert len(await rt.demo.list_orders()) == 1  # Valid BUY STOP preserved
    await rt.cancel_order_guarded(ack_stop.order_id or "", source="manual")

    # BUY LIMIT @ 3604.00, SL 3602.00 -> price gaps directly to bid=3601.90 without fill
    d_sl, ack_sl = await rt.place_order_guarded(
        TradingPlaceOrderRequest(
            orderType="limit",
            side="buy",
            volume="0.01",
            price="3604.00",
            stopLoss="3602.00",
            takeProfit="3608.00",
        ),
        source="autopilot",
    )
    assert d_sl.allowed and ack_sl is not None and ack_sl.order_id is not None
    reaped_sl = await rt.autopilot._reap_stale_pending_orders(
        _tick("3601.90", "0.20"), rt.store.get_autopilot_config()
    )
    assert any("sl_breached" in r for r in reaped_sl)
    assert await rt.demo.list_orders() == []

    # 5. News Blackout auto-cancels pending limit order
    await rt.market_data.publish_tick(_tick("3601.00", "0.20"))
    d_news, ack_news = await rt.place_order_guarded(
        TradingPlaceOrderRequest(
            orderType="limit",
            side="buy",
            volume="0.01",
            price="3600.00",
            stopLoss="3598.00",
            takeProfit="3604.00",
        ),
        source="autopilot",
    )
    assert d_news.allowed and ack_news is not None
    rt.economic_calendar._events["BLS"] = [
        TradingCalendarEvent(
            source="BLS",
            name="CPI",
            time=int((utc_now() + timedelta(minutes=5)).timestamp()),
        )
    ]
    reaped_news = await rt.autopilot.on_tick(_tick("3601.00", "0.20"))
    assert any("news_blackout:CPI" in r for r in reaped_news)
    assert await rt.demo.list_orders() == []
    rt.economic_calendar._events.clear()

    # 6. Real-mode 2.0s throttle via _last_pending_reap_at prevents REST spamming
    list_calls = {"n": 0}

    class _FakeRealAdapter:
        mode = "real"

        async def list_orders(self) -> list[TradingOrder]:
            list_calls["n"] += 1
            return []

    rt.active_adapter = lambda: _FakeRealAdapter()  # type: ignore[method-assign,return-value]
    rt.autopilot._last_pending_reap_at = 0.0
    cfg = rt.store.get_autopilot_config()
    await rt.autopilot._reap_stale_pending_orders(_tick("3601.00", "0.20"), cfg)
    await rt.autopilot._reap_stale_pending_orders(_tick("3601.00", "0.20"), cfg)
    assert list_calls["n"] == 1


@pytest.mark.asyncio
async def test_armed_plan_gold_never_limits_and_fibonacci_rr_floor(tmp_path: Path) -> None:
    from app.domain import utc_now
    from app.schemas.trading import TradingCandlesResponse, TradingRiskLimits

    rt = TradingRuntime(_settings(tmp_path))
    rt.store.update_risk_limits(
        TradingRiskLimits(
            maxLotPerTrade="0.01",
            maxOpenPositions=1,
            maxDailyLossUsd="10.00",
            allowPendingOrders=True,
            # $2.00 bucket (min-lot cap $4.00) carries the $3.10 sweep stop in case 4.
            riskValue="2.00",
        )
    )
    await rt.market_data.publish_tick(_tick("3601.80", "0.20"))
    await rt.autopilot.start(
        TradingAutopilotUpdateRequest(autoExecutePlans=True, allowPendingOrders=True)
    )
    cfg = rt.store.get_autopilot_config()

    now_ts = int(utc_now().timestamp())
    bar_ts = ((now_ts // 300) - 2) * 300
    # Seed 16 closed bars so ATR14 ~ 2.00 (0.35 * 2.00 = 0.70 retrace)
    bars = [
        TradingCandle(
            time=bar_ts - (15 - i) * 300,
            open="3600.00",
            high="3602.00",
            low="3600.00",
            close="3601.00",
            volume="100",
        )
        for i in range(15)
    ] + [
        TradingCandle(
            time=bar_ts,
            open="3600.20",
            high="3602.10",
            low="3599.90",
            close="3601.90",
            volume="150",
        )
    ]
    rt.market_data.get_candles = lambda tf, count=30: TradingCandlesResponse(  # type: ignore[method-assign]
        instrument="XAUUSD", timeframe=tf, source="exness_ws", items=bars
    )

    # 1. Small-SL pullback_bounce with R:R < 1.618 (risk=1.50, reward=2.20 -> 1.47 < 1.618) EXPIRES
    rt.autopilot._arm_plans_from_cycle(
        plan_visuals=[
            {
                "side": "buy",
                "kind": "pullback_bounce",
                "zoneLow": 3599.80,
                "zoneHigh": 3601.80,
                "sl": 3600.50,  # live_entry 3602.00 -> risk = 1.50 <= 1.80
                "tp": 3604.20,  # reward = 2.20 < 1.50 * 1.618 = 2.427
                "confirmTf": "M5",
            }
        ],
        cfg=cfg,
        wind_down_reason=None,
        open_positions_count=0,
        cycle_number=80,
        now_ts=float(bar_ts),
    )
    t_small = _tick("3601.80", "0.20")
    await rt.market_data.publish_tick(t_small)
    assert await rt.active_adapter().list_positions(t_small) == []
    assert await rt.active_adapter().list_orders() == []
    assert rt.autopilot._armed_plans == []

    # 2. Large-SL pullback_bounce (live_risk=2.50, market R:R 1.40). Gold is market-only, so the
    # executor must NOT rescue it with a retrace limit (even with allowPendingOrders on): the
    # plan expires and nothing is placed.
    rt.autopilot._arm_plans_from_cycle(
        plan_visuals=[
            {
                "side": "buy",
                "kind": "pullback_bounce",
                "zoneLow": 3599.80,
                "zoneHigh": 3601.80,
                "sl": 3599.50,
                "tp": 3605.50,
                "confirmTf": "M5",
            }
        ],
        cfg=cfg,
        wind_down_reason=None,
        open_positions_count=0,
        cycle_number=81,
        now_ts=float(bar_ts),
    )
    t_wide = _tick("3601.80", "0.20")
    await rt.market_data.publish_tick(t_wide)
    assert await rt.active_adapter().list_positions(t_wide) == []
    assert await rt.active_adapter().list_orders() == []
    assert rt.autopilot._armed_plans == []

    # 3. Breakout with live_risk > 1.80 and >= 1.618 R:R MUST execute market (NOT limit)
    rt.autopilot._arm_plans_from_cycle(
        plan_visuals=[
            {
                "side": "buy",
                "kind": "breakout",
                "trigger": 3601.50,
                "sl": 3599.80,  # risk = 2.20 > 1.80
                "tp": 3606.00,  # reward = 4.00 >= 2.20 * 1.618 = 3.56
                "confirmTf": "M5",
            }
        ],
        cfg=cfg,
        wind_down_reason=None,
        open_positions_count=0,
        cycle_number=82,
        now_ts=float(bar_ts),
    )
    await rt.market_data.publish_tick(t_wide)
    positions_bo = await rt.active_adapter().list_positions(t_wide)
    assert len(positions_bo) == 1
    await rt.close_position_guarded(positions_bo[0].id, quote=t_wide)

    # 4. SELL sweep_reversal with atr14=None: gold executes at market, never a retrace limit
    sweep_bar = TradingCandle(
        time=bar_ts,
        open="3602.10",
        high="3603.40",
        low="3600.20",
        close="3600.40",
        volume="140",
    )
    rt.market_data.get_candles = lambda tf, count=30: TradingCandlesResponse(  # type: ignore[method-assign]
        instrument="XAUUSD", timeframe=tf, source="exness_ws", items=[sweep_bar]
    )
    rt.autopilot._arm_plans_from_cycle(
        plan_visuals=[
            {
                "side": "sell",
                "kind": "sweep_reversal",
                "trigger": 3602.00,
                "sl": 3603.60,  # bid=3600.50 -> live_risk = 3.10 > 1.80
                "tp": 3595.40,  # reward = 5.10 >= 3.10 * 1.618 = 5.02
                "maxChaseUsd": 2.00,
                "confirmTf": "M5",
            }
        ],
        cfg=cfg,
        wind_down_reason=None,
        open_positions_count=0,
        cycle_number=83,
        now_ts=float(bar_ts),
    )
    t_sell = _tick("3600.50", "0.20")
    await rt.market_data.publish_tick(t_sell)
    sell_limits = [
        o
        for o in await rt.active_adapter().list_orders()
        if o.order_type == "limit" and o.state == "placed"
    ]
    # Gold: market-on-confirmation instead of a retrace limit (R:R 1.645 >= 1.618 at market).
    assert sell_limits == []
    sells = await rt.active_adapter().list_positions(t_sell)
    assert len(sells) == 1 and sells[0].side == "sell"
    await rt.close_position_guarded(sells[0].id, quote=t_sell)

    # 5. Fallback defaults (SL/TP omitted -> default_sl_dist=1.50, default_tp_dist=2.45 -> 1.63 R:R)
    rt.market_data.get_candles = lambda tf, count=30: TradingCandlesResponse(  # type: ignore[method-assign]
        instrument="XAUUSD", timeframe=tf, source="exness_ws", items=bars
    )
    rt.autopilot._arm_plans_from_cycle(
        plan_visuals=[
            {
                "side": "buy",
                "kind": "pullback_bounce",
                "zoneLow": 3599.80,
                "zoneHigh": 3601.80,
                "confirmTf": "M5",
            }
        ],
        cfg=cfg,
        wind_down_reason=None,
        open_positions_count=0,
        cycle_number=84,
        now_ts=float(bar_ts),
    )
    # Cases 3 and 4 closed two AI trades at a loss: the desk is in SELF AUDIT and the armed
    # plan waits instead of firing.
    from app.bot.state_machine import AuditClass, AuditResult, BotState

    assert rt.autopilot.desk.snapshot().state == BotState.SELF_AUDIT
    await rt.market_data.publish_tick(t_wide)
    assert await rt.active_adapter().list_positions(t_wide) == []
    assert len(rt.autopilot._armed_plans) == 1
    # Audit says market noise -> mini cooldown; the user skips it and the plan executes.
    rt.autopilot.desk.feed(AuditResult(AuditClass.MARKET_NOISE))
    rt.autopilot.desk.user_override("skip_cooldown")
    assert rt.autopilot.desk.entry_block_reason() is None
    await rt.market_data.publish_tick(t_wide)
    positions_def = await rt.active_adapter().list_positions(t_wide)
    assert len(positions_def) == 1
    assert positions_def[0].stop_loss == "3600.50"
    assert positions_def[0].take_profit == "3604.45"


@pytest.mark.asyncio
async def test_quota_health_persists_and_protects_positions_during_backoff(tmp_path, monkeypatch):
    from dataclasses import replace

    import httpx

    from app.ai.client import invoke_ai_detailed
    from app.bot.audit import build_audit_report

    settings = replace(_settings(tmp_path), gateway_ai_bridge_url="http://bridge.local")
    rt = TradingRuntime(settings)
    await rt.market_data.publish_tick(_tick("3500.00"))
    await rt.autopilot.start()
    started = datetime.now(UTC)
    attempts = 0

    def bridge(_request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(
                502,
                text=(
                    "RESOURCE_EXHAUSTED (code 429): Individual quota reached. "
                    "Resets in 102h0m22s."
                ),
                headers={"X-Trading-AI-Engine": "cli", "X-Trading-AI-Model": "antigravity"},
            )
        return httpx.Response(200, json={
            "content": '{"analysis":"Wait", "actions":[]}',
            "engineType": "cli",
            "modelName": "antigravity",
        })

    async def invoke(system_prompt, user_payload):
        return await invoke_ai_detailed(
            settings, system_prompt, user_payload, transport=httpx.MockTransport(bridge),
        )

    monkeypatch.setattr(rt.autopilot, "_invoke_ai_detailed", invoke)
    fail = await rt.autopilot.run_cycle_once(now=started)
    assert fail is not None
    assert fail.engine_type == "cli"
    assert fail.model_name == "antigravity"
    assert fail.error_category == "quota_exhausted"
    assert fail.quota_reset_at == started + timedelta(hours=102, seconds=22)
    assert fail.retry_at == started + timedelta(minutes=15)
    assert rt.autopilot.get_state().ai_health.status == "cooldown"
    blocked = await rt.autopilot.run_cycle_once(
        force=True, now=started + timedelta(minutes=1),
    )
    assert blocked is None

    decision, ack = await rt.open_position_guarded(TradingOpenPositionRequest(
        instrument="XAUUSD", side="buy", volume="0.01", stopLoss="3499.50",
    ))
    assert decision.allowed and ack is not None
    await rt.market_data.publish_tick(_tick("3499.49"))
    assert not await rt.demo.list_positions(rt.market_data.latest_tick)
    assert attempts == 1

    restarted = TradingRuntime(settings)
    await restarted.market_data.publish_tick(_tick("3500.00"))
    monkeypatch.setattr(restarted.autopilot, "_invoke_ai_detailed", invoke)
    assert restarted.autopilot.get_state().ai_health.status == "cooldown"
    assert await restarted.autopilot.run_cycle_once(now=started + timedelta(minutes=14)) is None
    recovered = await restarted.autopilot.run_cycle_once(now=started + timedelta(minutes=15))
    assert recovered is not None and recovered.status == "ok"
    assert restarted.autopilot.get_state().ai_health.status == "ok"
    assert attempts == 2

    report = build_audit_report(restarted.store, engine_type="cli", model_name="antigravity")
    assert report["byModel"][0]["errorCount"] == 1
    assert report["byModel"][0]["errorRatePct"] == 50.0
    assert report["cycles"][-1]["errorCategory"] == "quota_exhausted"
