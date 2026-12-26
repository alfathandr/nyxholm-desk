"""Tests for Session Volume Profile (POC, VAH, VAL, and Previous-Day Naked POC pPOC)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from app.bot import autopilot_context
from app.bot.autopilot_context import build_context, build_prompts
from app.bot.quant import build_chart_structures, compute_volume_profile
from app.config import Settings
from app.domain import TickSnapshot
from app.schemas.trading import TradingCandle, TradingChartStructures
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


def _bar(
    ts: int,
    low: str,
    high: str,
    close: str,
    *,
    open_px: str | None = None,
    volume: str | None = "100",
) -> TradingCandle:
    return TradingCandle(
        time=ts,
        open=open_px or close,
        high=high,
        low=low,
        close=close,
        volume=volume,
    )


def test_volume_profile_returns_none_when_fewer_than_three_session_bars() -> None:
    day_start = int(datetime(2026, 12, 2, 0, 0, tzinfo=UTC).timestamp())
    assert compute_volume_profile([]) is None

    two_bars = [
        _bar(day_start, "3640.00", "3641.00", "3640.50"),
        _bar(day_start + 300, "3640.50", "3641.50", "3641.00"),
    ]
    assert compute_volume_profile(two_bars) is None

    # If `now` is today and today has only 2 bars, must return None rather than using yesterday
    yesterday_bars = [
        _bar(day_start - 86400 + i * 3600, "3620.00", "3622.00", "3621.00")
        for i in range(5)
    ]
    assert (
        compute_volume_profile(
            [*yesterday_bars, *two_bars],
            now=datetime(2026, 12, 2, 0, 15, tzinfo=UTC),
        )
        is None
    )

    # If `now` is a day with 0 bars (e.g. weekend), falls back to latest candle day
    fallback = compute_volume_profile(
        yesterday_bars,
        now=datetime(2026, 12, 3, 12, 0, tzinfo=UTC),
    )
    assert fallback is not None
    assert fallback["sourceDay"] == "2026-12-01"


def test_volume_profile_poc_value_area_70_expansion_and_vwap_tiebreak() -> None:
    day_start = int(datetime(2026, 12, 2, 1, 0, tzinfo=UTC).timestamp())
    # Exact single-bin candles so bin volumes are deterministic:
    # 3644.0: 10, 3644.5: 10, 3645.0 (POC): 35, 3645.5: 5, 3646.0: 25, 3646.5: 15 (total=100)
    # 70% target = 70. From 3645.0 (35):
    #   2-row above [5, 25] = 30 > 2-row below [10, 10] = 20 -> expands above to 3646.0 (cum=65)
    #   Next: 1-row above [15] = 15 < 2-row below [10, 10] = 20 -> expands below to 3644.5 (75>=70)
    bars = [
        _bar(day_start + 0 * 300, "3644.00", "3644.00", "3644.00", volume="10"),
        _bar(day_start + 1 * 300, "3644.50", "3644.50", "3644.50", volume="10"),
        _bar(day_start + 2 * 300, "3645.00", "3645.00", "3645.00", volume="35"),
        _bar(day_start + 3 * 300, "3645.50", "3645.50", "3645.50", volume="5"),
        _bar(day_start + 4 * 300, "3646.00", "3646.00", "3646.00", volume="25"),
        _bar(day_start + 5 * 300, "3646.50", "3646.50", "3646.50", volume="15"),
    ]
    vp = compute_volume_profile(bars)
    assert vp is not None
    assert vp["poc"] == 3645.0
    assert vp["val"] == 3644.5
    assert vp["vah"] == 3646.0
    assert vp["valueAreaWidthUsd"] == 1.5
    assert vp["pocVolumeSharePct"] == 35.0
    assert vp["pricePosition"] == "above_vah"
    assert vp["distanceFromPocUsd"] == 1.5
    assert vp["prevDayPoc"] is None
    assert vp["prevDayVah"] is None
    assert vp["prevDayVal"] is None
    assert vp["prevDayPocNaked"] is False
    assert vp["sourceDay"] == "2026-12-02"

    # Tie-break closest to session VWAP: two equal-volume clusters, VWAP pulled toward 3645.5
    tie_bars = [
        _bar(day_start + 0 * 300, "3640.00", "3640.00", "3640.00", volume="100"),
        _bar(day_start + 1 * 300, "3645.50", "3645.50", "3645.50", volume="100"),
        _bar(day_start + 2 * 300, "3646.00", "3646.00", "3646.00", volume="40"),
    ]
    vp_tie = compute_volume_profile(tie_bars)
    assert vp_tie is not None
    # VWAP ~ 3643.29 -> closest of {3640.0, 3645.5} to 3643.29 is 3645.5!
    assert vp_tie["poc"] == 3645.5

    # Missing/zero volume falls back to max(high - low, 0.05) across [low, high] bins
    fallback_bars = [
        _bar(day_start + 0 * 300, "3640.00", "3641.00", "3640.50", volume=None),
        _bar(day_start + 1 * 300, "3640.50", "3640.50", "3640.50", volume="0"),
        _bar(day_start + 2 * 300, "3640.00", "3641.00", "3640.50", volume="-5"),
    ]
    vp_fb = compute_volume_profile(fallback_bars)
    assert vp_fb is not None
    assert vp_fb["poc"] == 3640.5


def test_prev_day_poc_and_naked_flag_and_h1_fallback() -> None:
    prev_start = int(datetime(2026, 12, 1, 0, 0, tzinfo=UTC).timestamp())
    curr_start = int(datetime(2026, 12, 2, 0, 0, tzinfo=UTC).timestamp())

    # Yesterday H1 bars concentrate volume at 3628.0 (VA roughly 3627.5..3628.5)
    h1_prev = [
        _bar(prev_start + 0 * 3600, "3625.00", "3626.00", "3625.50", volume="20"),
        _bar(prev_start + 1 * 3600, "3627.50", "3628.50", "3628.00", volume="300"),
        _bar(prev_start + 2 * 3600, "3628.00", "3628.00", "3628.00", volume="250"),
        _bar(prev_start + 3 * 3600, "3630.00", "3631.00", "3630.50", volume="20"),
    ]

    # Today M5 bars ONLY (no yesterday in M5) trading cleanly above 3628.0 -> pPOC is naked=True
    m5_today_naked = [
        _bar(curr_start + 0 * 300, "3640.00", "3641.00", "3640.50", volume="100"),
        _bar(curr_start + 1 * 300, "3641.00", "3642.00", "3641.50", volume="150"),
        _bar(curr_start + 2 * 300, "3641.50", "3642.50", "3642.00", volume="120"),
    ]
    vp_naked = compute_volume_profile(
        m5_today_naked,
        now=datetime(2026, 12, 2, 1, 0, tzinfo=UTC),
        h1_candles=h1_prev,
    )
    assert vp_naked is not None
    assert vp_naked["prevDayPoc"] == 3628.0
    assert vp_naked["prevDayVal"] is not None and vp_naked["prevDayVah"] is not None
    assert vp_naked["prevDayVal"] <= vp_naked["prevDayPoc"] <= vp_naked["prevDayVah"]
    assert vp_naked["prevDayPocNaked"] is True

    # Today M5 dips to 3627.80 (<= 3628.0 <= 3632.0) then closes back at 3642.00 -> tested=False
    m5_today_tested = [
        _bar(curr_start + 0 * 300, "3640.00", "3641.00", "3640.50", volume="100"),
        _bar(curr_start + 1 * 300, "3627.80", "3640.50", "3639.00", volume="150"),
        _bar(curr_start + 2 * 300, "3641.50", "3642.50", "3642.00", volume="120"),
    ]
    vp_tested = compute_volume_profile(
        m5_today_tested,
        now=datetime(2026, 12, 2, 1, 0, tzinfo=UTC),
        h1_candles=h1_prev,
    )
    assert vp_tested is not None
    assert vp_tested["prevDayPoc"] == 3628.0
    assert vp_tested["prevDayPocNaked"] is False

    # Also verify early-day H1 bar before M5 window catches tested pPOC
    m5_late_start = [
        _bar(curr_start + 6 * 3600 + 0 * 300, "3640.00", "3641.00", "3640.50", volume="100"),
        _bar(curr_start + 6 * 3600 + 1 * 300, "3641.00", "3642.00", "3641.50", volume="150"),
        _bar(curr_start + 6 * 3600 + 2 * 300, "3641.50", "3642.50", "3642.00", volume="120"),
    ]
    h1_with_early_touch = [
        *h1_prev,
        _bar(curr_start + 1 * 3600, "3627.90", "3635.00", "3634.00", volume="80"),
    ]
    vp_early_tested = compute_volume_profile(
        m5_late_start,
        now=datetime(2026, 12, 2, 7, 0, tzinfo=UTC),
        h1_candles=h1_with_early_touch,
    )
    assert vp_early_tested is not None
    assert vp_early_tested["prevDayPocNaked"] is False


def test_price_position_classifications() -> None:
    day_start = int(datetime(2026, 12, 2, 2, 0, tzinfo=UTC).timestamp())
    # Distribution: 3638.5 (20), 3645.5 (50 -> POC), 3652.0 (20) -> VA spans 3638.5..3652.0
    base_bars = [
        _bar(day_start + 0 * 300, "3638.50", "3638.50", "3638.50", volume="20"),
        _bar(day_start + 1 * 300, "3645.50", "3645.50", "3645.50", volume="50"),
        _bar(day_start + 2 * 300, "3652.00", "3652.00", "3652.00", volume="20"),
    ]

    # at_poc: abs(last_close - 3645.5) <= 0.50
    vp_at = compute_volume_profile(
        [*base_bars, _bar(day_start + 3 * 300, "3645.00", "3645.50", "3645.25", volume="1")]
    )
    assert vp_at is not None
    assert vp_at["pricePosition"] == "at_poc"
    assert vp_at["distanceFromPocUsd"] == -0.25

    # inside_va: inside [3638.5, 3652.0] and > $0.50 from 3645.5
    vp_in = compute_volume_profile(
        [*base_bars, _bar(day_start + 3 * 300, "3644.00", "3644.50", "3644.25", volume="1")]
    )
    assert vp_in is not None
    assert vp_in["pricePosition"] == "inside_va"
    assert vp_in["distanceFromPocUsd"] == -1.25

    # above_vah: > 3652.0
    vp_above = compute_volume_profile(
        [*base_bars, _bar(day_start + 3 * 300, "3653.00", "3654.00", "3653.50", volume="1")]
    )
    assert vp_above is not None
    assert vp_above["pricePosition"] == "above_vah"

    # below_val: < 3638.5
    vp_below = compute_volume_profile(
        [*base_bars, _bar(day_start + 3 * 300, "3636.50", "3637.50", "3637.00", volume="1")]
    )
    assert vp_below is not None
    assert vp_below["pricePosition"] == "below_val"


def test_build_chart_structures_and_pydantic_schema_validation() -> None:
    prev_start = int(datetime(2026, 12, 1, 0, 0, tzinfo=UTC).timestamp())
    curr_start = int(datetime(2026, 12, 2, 8, 0, tzinfo=UTC).timestamp())

    h1_bars = [
        _bar(prev_start + i * 3600, "3627.50", "3628.50", "3628.00", volume="200")
        for i in range(6)
    ]
    m5_bars = [
        _bar(curr_start + i * 300, "3644.50", "3646.50", "3645.50", volume="120")
        for i in range(10)
    ]

    raw = build_chart_structures(
        m5_bars,
        "M5",
        h1_candles=h1_bars,
        now=datetime(2026, 12, 2, 9, 0, tzinfo=UTC),
    )
    assert "volumeProfile" in raw
    assert raw["volumeProfile"] is not None

    model = TradingChartStructures.model_validate(raw)
    assert model.volume_profile is not None
    assert model.volume_profile.prev_day_poc == 3628.0
    assert model.volume_profile.prev_day_poc_naked is True
    assert model.volume_profile.source_day == "2026-12-02"

    dumped = model.model_dump(by_alias=True)
    assert set(dumped["volumeProfile"]) == {
        "poc",
        "vah",
        "val",
        "prevDayPoc",
        "prevDayVah",
        "prevDayVal",
        "prevDayPocNaked",
        "pricePosition",
        "distanceFromPocUsd",
        "valueAreaWidthUsd",
        "pocVolumeSharePct",
        "sourceDay",
    }

    empty_raw = build_chart_structures([], "M5")
    empty_model = TradingChartStructures.model_validate(empty_raw)
    assert empty_model.volume_profile is None


@pytest.mark.asyncio
async def test_autopilot_context_and_prompts_include_volume_profile(tmp_path: Path) -> None:
    rt = SimRuntime(_settings(tmp_path))
    now = datetime(2026, 12, 2, 14, 0, tzinfo=UTC)
    prev_start = int(datetime(2026, 12, 1, 0, 0, tzinfo=UTC).timestamp())
    curr_start = int(datetime(2026, 12, 2, 0, 0, tzinfo=UTC).timestamp())

    # M5 covers only today (last 6h); H1 covers yesterday + today
    m5_bars = [
        _bar(curr_start + 8 * 3600 + i * 300, "3644.00", "3646.00", "3645.25", volume="100")
        for i in range(12)
    ]
    h1_bars = [
        *[
            _bar(prev_start + i * 3600, "3627.50", "3628.50", "3628.00", volume="250")
            for i in range(6)
        ],
        *[
            _bar(curr_start + i * 3600, "3643.50", "3646.50", "3645.25", volume="180")
            for i in range(14)
        ],
    ]

    async def fake_candles(_rt, tf, _count):  # type: ignore[no-untyped-def]
        if tf == "M5":
            return m5_bars
        if tf == "H1":
            return h1_bars
        return []

    orig_candles = autopilot_context._candles
    orig_now = autopilot_context.utc_now
    autopilot_context._candles = fake_candles  # type: ignore[assignment]
    autopilot_context.utc_now = lambda: now  # type: ignore[assignment]
    try:
        await rt.market_data.publish_tick(_tick("3645.15", "0.20"))
        cfg = rt.store.get_autopilot_config()
        ctx = await build_context(
            rt,
            cfg=cfg,
            tracks=rt.autopilot.position_tracks,
            phase="active",
            wind_down_reason=None,
            effective_interval_seconds=60,
        )
        vp = ctx.get("volumeProfile")
        assert isinstance(vp, dict)
        assert vp["prevDayPoc"] == 3628.0
        assert vp["prevDayPocNaked"] is True
        assert vp["sourceDay"] == "2026-12-02"

        sys_prompt, user_payload = build_prompts(ctx, cfg)
        assert "VOLUME PROFILE & POC RULES" in sys_prompt
        assert "prevDayPocNaked" in sys_prompt
        assert "< $1.50" in sys_prompt
        assert '"POC"' in sys_prompt and '"Volume Profile"' in sys_prompt

        telemetry = json.loads(user_payload.split("LIVE_XAUUSD_TELEMETRY_JSON:\n", 1)[1])
        assert telemetry["volumeProfile"]["prevDayPoc"] == 3628.0
    finally:
        autopilot_context._candles = orig_candles  # type: ignore[assignment]
        autopilot_context.utc_now = orig_now  # type: ignore[assignment]
