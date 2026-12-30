from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.bot.quant import (
    analyze_timeframe,
    build_chart_structures,
    classify_sweep,
    compute_adx,
    compute_session_vwap,
    compute_trend_bias,
    detect_candle_patterns,
    detect_recent_pattern_markers,
)
from app.indicator_settings import (
    IndicatorSettings,
    bind_indicator_settings_store,
    get_indicator_settings,
)
from app.schemas.trading import TradingCandle
from tests.pg import engine_settings
from tests.sim_broker import sim_app

STEP = 900  # M15


def _bar(i: int, o: float, h: float, lo: float, c: float) -> TradingCandle:
    return TradingCandle(
        time=1_760_000_000 + i * STEP,
        open=f"{o:.2f}",
        high=f"{h:.2f}",
        low=f"{lo:.2f}",
        close=f"{c:.2f}",
    )


def _uptrend(n: int = 70) -> list[TradingCandle]:
    """Strong uptrend with shallow pullbacks (higher highs and higher lows)."""
    out: list[TradingCandle] = []
    prev = 3500.0
    for i in range(n):
        step = 2.0 if i % 6 not in (3, 4) else -1.0
        close = prev + step
        out.append(_bar(i, prev, max(prev, close) + 0.5, min(prev, close) - 0.5, close))
        prev = close
    return out


def _uptrend_with_top_wick() -> list[TradingCandle]:
    bars = _uptrend()
    top = max(Decimal(b.high) for b in bars[-20:])
    last_close = Decimal(bars[-1].close)
    n = len(bars)
    bars.append(
        _bar(
            n,
            float(last_close),
            float(top) + 4.0,
            float(last_close) - 0.4,
            float(last_close) - 0.2,
        )
    )
    return bars


def _range_then_sweep() -> list[TradingCandle]:
    """Sideways 3500..3510 range with clear swing highs, then a wick above and close back inside."""
    bars: list[TradingCandle] = []
    pattern = [3504, 3507, 3510, 3507, 3504, 3501, 3500, 3503, 3506, 3509]
    prev = 3504.0
    for i in range(40):
        close = float(pattern[i % len(pattern)])
        bars.append(_bar(i, prev, max(prev, close) + 0.6, min(prev, close) - 0.6, close))
        prev = close
    n = len(bars)
    bars.append(_bar(n, prev, 3513.5, prev - 0.2, prev - 0.1))
    return bars


def test_strong_uptrend_has_bullish_bias() -> None:
    assert compute_trend_bias(_uptrend()) == "bullish"
    assert compute_trend_bias(list(reversed(_uptrend()))[:8]) in {"ranging", "bearish"}


def test_uptrend_top_wick_is_counter_trend_and_never_trend_aligned() -> None:
    bars = _uptrend_with_top_wick()
    sweep = classify_sweep(bars, h1_trend="bullish", m15_trend="bullish")
    assert sweep is not None
    assert sweep["side"] == "bearish"
    assert sweep["trendContext"] == "counter_trend"
    assert float(sweep["wickAtr"]) >= 0.5  # type: ignore[arg-type]

    aligned = detect_candle_patterns(
        bars, "M15", h1_trend="bullish", m15_trend="bullish", sweep_filter="trend_aligned"
    )
    assert "bearish_liquidity_sweep" not in aligned
    assert "counter_trend_bearish_liquidity_sweep" not in aligned

    muted = detect_candle_patterns(
        bars, "M15", h1_trend="bullish", m15_trend="bullish", sweep_filter="muted_counter_trend"
    )
    assert "bearish_liquidity_sweep" not in muted
    assert "counter_trend_bearish_liquidity_sweep" in muted

    everything = detect_candle_patterns(
        bars, "M15", h1_trend="bullish", m15_trend="bullish", sweep_filter="all"
    )
    assert "bearish_liquidity_sweep" in everything


def test_markers_respect_sweep_filter_in_uptrend() -> None:
    bars = _uptrend_with_top_wick()

    def sweeps(mode: str) -> list[dict[str, object]]:
        marks = detect_recent_pattern_markers(
            bars,
            "M15",
            lookback=60,
            h1_trend="bullish",
            m15_trend="bullish",
            sweep_filter=mode,  # type: ignore[arg-type]
        )
        return [m for m in marks if str(m["kind"]).endswith("_sweep")]

    assert [m for m in sweeps("trend_aligned") if m["side"] == "sell"] == []
    muted = [m for m in sweeps("muted_counter_trend") if m["side"] == "sell"]
    assert muted and all(m["muted"] is True for m in muted)
    assert all(m["trendContext"] == "counter_trend" for m in muted)
    allm = [m for m in sweeps("all") if m["side"] == "sell"]
    assert allm and all(m["muted"] is False for m in allm)


def test_true_liquidity_sweep_after_range_is_detected_and_aligned() -> None:
    bars = _range_then_sweep()
    sweep = classify_sweep(bars, h1_trend="ranging", m15_trend="ranging")
    assert sweep is not None
    assert sweep["side"] == "bearish"
    assert sweep["trendContext"] == "trend_aligned"
    assert Decimal(str(sweep["level"])) == Decimal("3510.60")

    tags = detect_candle_patterns(bars, "M15", h1_trend="ranging", m15_trend="ranging")
    assert "bearish_liquidity_sweep" in tags
    marks = detect_recent_pattern_markers(
        bars, "M15", lookback=5, h1_trend="ranging", m15_trend="ranging"
    )
    assert any(m["kind"] == "bearish_sweep" and m["muted"] is False for m in marks)


def test_new_high_without_rejection_wick_is_not_a_sweep() -> None:
    bars = _uptrend()
    prev_high = max(Decimal(b.high) for b in bars[-20:])
    n = len(bars)
    bars.append(
        _bar(
            n,
            float(prev_high) - 1,
            float(prev_high) + 2.5,
            float(prev_high) - 1.2,
            float(prev_high) + 2.3,
        )
    )
    assert classify_sweep(bars, h1_trend="ranging", m15_trend="ranging") is None


def test_bullish_sweep_in_uptrend_is_aligned() -> None:
    bars = _uptrend()
    low_win = min(Decimal(b.low) for b in bars[-20:-1])
    n = len(bars)
    c = Decimal(bars[-1].close)
    bars.append(_bar(n, float(c), float(c) + 0.3, float(low_win) - 3.0, float(c) + 0.1))
    sweep = classify_sweep(bars, h1_trend="bullish", m15_trend="bearish")
    assert sweep is not None and sweep["side"] == "bullish"
    assert sweep["trendContext"] == "trend_aligned"


def test_chart_structures_use_settings_toggles() -> None:
    bars = _uptrend_with_top_wick()
    cfg = IndicatorSettings(
        liquidityZonesEnabled=False, volumeProfileEnabled=False, sweepFilter="all"
    )
    out = build_chart_structures(bars, "M15", h1_candles=bars, settings=cfg)
    assert out["liquidityZones"] == []
    assert out["volumeProfile"] is None
    assert any(m["kind"] == "bearish_sweep" for m in out["patternMarkers"])  # type: ignore[union-attr]
    default = build_chart_structures(bars, "M15", h1_candles=bars)
    assert not any(
        m["kind"] == "bearish_sweep"
        for m in default["patternMarkers"]  # type: ignore[union-attr]
    )


def test_chart_structures_include_market_context() -> None:
    from app.schemas.trading import TradingChartStructures

    bars = _uptrend(120)
    out = build_chart_structures(bars, "M15", h1_candles=bars)
    mc = out["marketContext"]
    assert isinstance(mc, dict)
    assert mc["h1Trend"] in ("bullish", "bearish", "ranging")
    assert mc["m15Trend"] in ("bullish", "bearish", "ranging")
    assert mc["ownTrend"] in ("bullish", "bearish", "ranging")
    assert mc["adx"] is not None and 0.0 <= float(mc["adx"]) <= 100.0
    assert mc["session"] in ("ASIA", "LONDON", "LONDON_NY_OVERLAP", "NEW_YORK", "OFF_HOURS")
    assert mc["regime"] in ("trending_bull", "trending_bear", "ranging")
    validated = TradingChartStructures.model_validate(out)
    assert validated.market_context is not None
    assert validated.market_context.own_trend == mc["ownTrend"]


def test_analyze_timeframe_honours_periods_and_adx() -> None:
    bars = _uptrend(120)
    cfg = IndicatorSettings(emaPeriods=[10, 30, 90], rsiPeriod=7, atrPeriod=10, adxPeriod=10)
    ind = analyze_timeframe("M15", bars, settings=cfg)
    base = analyze_timeframe("M15", bars, settings=IndicatorSettings())
    assert ind.ema_20 != base.ema_20
    d = ind.to_dict()
    assert d["periods"]["ema"] == [10, 30, 90]  # type: ignore[index]
    assert ind.adx is not None and Decimal("0") <= ind.adx <= Decimal("100")
    assert compute_adx(bars[:10], 14) is None
    off = analyze_timeframe("M15", bars, settings=IndicatorSettings(vwapEnabled=False))
    assert off.vwap is None


def test_vwap_session_anchor_shifts_session() -> None:
    day = 86400
    base = (1_760_000_000 // day) * day
    # Bars at 10:00 UTC (17:00 WIB) and 18:00 UTC (01:00 WIB next day).
    early = TradingCandle(time=base + 10 * 3600, open="100", high="101", low="99", close="100")
    late = TradingCandle(time=base + 18 * 3600, open="200", high="201", low="199", close="200")
    utc_anchor = compute_session_vwap("M15", [early, late], anchor_utc_seconds=0)
    wib_anchor = compute_session_vwap(
        "M15", [early, late], anchor_utc_seconds=IndicatorSettings().vwap_anchor_utc_seconds
    )
    assert utc_anchor is not None and wib_anchor is not None
    assert utc_anchor != wib_anchor
    assert wib_anchor == Decimal("200")  # 18:00 UTC starts a new WIB day
    assert IndicatorSettings().vwap_anchor_utc_seconds == 17 * 3600


def test_settings_defaults_and_validation() -> None:
    d = IndicatorSettings()
    assert d.ema_periods == [20, 50, 200]
    assert (d.atr_period, d.rsi_period, d.adx_period) == (14, 14, 14)
    assert d.vwap_anchor == "00:00" and d.value_area_pct == 70
    assert d.sweep_filter == "trend_aligned" and d.tweezer_enabled is True
    for bad in (
        {"emaPeriods": [20, 20, 200]},
        {"emaPeriods": [20, 50]},
        {"emaPeriods": [1, 50, 200]},
        {"atrPeriod": 1},
        {"vwapAnchor": "24:00"},
        {"vwapAnchor": "7pm"},
        {"valueAreaPct": 99},
        {"sweepFilter": "everything"},
        {"unknownKey": 1},
    ):
        with pytest.raises(ValidationError):
            IndicatorSettings.model_validate(bad)


def test_indicator_settings_api_roundtrip_and_accessor(tmp_path: Path) -> None:
    cfg = engine_settings(tmp_path)
    client = TestClient(sim_app(cfg))
    try:
        first = client.get("/v1/trading/indicator-settings")
        assert first.status_code == 200
        body = first.json()
        assert body["revision"] == 0
        assert body["settings"]["sweepFilter"] == "trend_aligned"
        assert body["settings"]["emaPeriods"] == [20, 50, 200]

        payload = dict(
            body["settings"],
            sweepFilter="muted_counter_trend",
            rsiPeriod=9,
            vwapAnchor="07:30",
            emaPeriods=[9, 21, 100],
        )
        put = client.put("/v1/trading/indicator-settings", json=payload)
        assert put.status_code == 200, put.text
        assert put.json()["revision"] == 1

        again = client.get("/v1/trading/indicator-settings").json()
        assert again["revision"] == 1
        assert again["settings"]["sweepFilter"] == "muted_counter_trend"
        assert again["settings"]["emaPeriods"] == [9, 21, 100]

        live = get_indicator_settings()
        assert live.sweep_filter == "muted_counter_trend" and live.rsi_period == 9

        conflict = client.put("/v1/trading/indicator-settings?expectedRevision=0", json=payload)
        assert conflict.status_code == 409
        ok = client.put("/v1/trading/indicator-settings?expectedRevision=1", json=payload)
        assert ok.status_code == 200 and ok.json()["revision"] == 2

        bad = client.put("/v1/trading/indicator-settings", json=dict(payload, atrPeriod=0))
        assert bad.status_code == 422
        unknown = client.put("/v1/trading/indicator-settings", json=dict(payload, nope=True))
        assert unknown.status_code == 422
        assert client.get("/v1/trading/indicator-settings").json()["revision"] == 2
    finally:
        bind_indicator_settings_store(None)
    assert get_indicator_settings().sweep_filter == "trend_aligned"
