"""Context builder, prompts and response parsing for the single AI Autopilot.

Design: the AI receives live facts (multi-timeframe candles, indicators, account, open positions
with floating P/L history) plus the owner's safety belt, and decides everything else itself:
strategy, entries, SL / TP, break-even, SL+ trailing, TP raise / removal, partial or full close.
No hard-coded BE / trailing / TP numbers are injected into the prompt.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal

from app.bot.journal import evaluate_trade_journal
from app.bot.quant import (
    analyze_timeframe,
    compute_session_liquidity_levels,
    compute_trend_bias,
    compute_volume_profile,
    detect_liquidity_zones,
)
from app.chat.hermes import extract_chat_trade_actions, flatten_trade_action
from app.domain import (
    XAU_CONTRACT_SIZE,
    ZERO,
    compute_true_breakeven,
    fmt_price,
    parse_decimal,
    utc_now,
)
from app.economic_calendar import find_active_blackout
from app.indicator_settings import get_indicator_settings
from app.instruments import (
    evaluate_market_hours,
    get_instrument_profile,
    normalize_instrument,
)
from app.market_data.gateway import TIMEFRAME_SECONDS
from app.orderbook import summary_for_ai
from app.public_chart import PublicCycleDetails, PublicDecisionReason
from app.risk.guard import (
    account_units_per_usd,
    compute_daily_loss_usd,
    compute_remaining_daily_risk_budget_usd,
)
from app.risk.limits_version import limit_off
from app.schemas.trading import (
    Timeframe,
    TradingAutopilotConfig,
    TradingCandle,
    TradingRiskLimits,
)
from app.strategies.assembly import SECTION_LIVE, render_live_section
from app.strategies.legacy_prompt import clean_owner_note
from app.strategies.runtime_vars import RuntimeVars, build_runtime_vars
from app.timeutil import wib_hour_label

if TYPE_CHECKING:
    from app.runtime import TradingRuntime

WIB_TZ = timezone(timedelta(hours=7))
MAX_AUTOPILOT_ACTIONS_PER_CYCLE = 6
CONTEXT_TIMEFRAMES: tuple[tuple[Timeframe, int, int], ...] = (
    # (timeframe, candles fetched for indicators, recent candles shown to the AI)
    ("M1", 220, 10),
    ("M5", 220, 12),
    ("M15", 220, 10),
    ("H1", 220, 6),
    ("H4", 220, 4),
)
_SL_HISTORY_LIMIT = 6


@dataclass(slots=True)
class PositionTrack:
    """In-memory per-position memory (peak profit, best price, drawdown, SL-TP history)."""

    max_profit_usd: Decimal = ZERO
    max_adverse_usd: Decimal = ZERO
    best_price: Decimal | None = None
    last_milestone_usd: Decimal = ZERO
    initial_sl_dist: Decimal | None = None
    sl_history: list[dict[str, Any]] = field(default_factory=list)

    def observe(
        self,
        floating_pnl_usd: Decimal,
        *,
        current_price: Decimal | None = None,
        side: str | None = None,
    ) -> None:
        if floating_pnl_usd > self.max_profit_usd:
            self.max_profit_usd = floating_pnl_usd
        if -floating_pnl_usd > self.max_adverse_usd:
            self.max_adverse_usd = -floating_pnl_usd
        if current_price is not None and side in ("buy", "sell"):
            if self.best_price is None:
                self.best_price = current_price
            elif side == "buy" and current_price > self.best_price:
                self.best_price = current_price
            elif side == "sell" and current_price < self.best_price:
                self.best_price = current_price

    def remember_change(
        self, *, stop_loss: str | None, take_profit: str | None, reason: str
    ) -> None:
        self.sl_history.append(
            {
                "at": utc_now().isoformat(timespec="seconds"),
                "stopLoss": stop_loss,
                "takeProfit": take_profit,
                "reason": (reason or "")[:120],
            }
        )
        del self.sl_history[:-_SL_HISTORY_LIMIT]


def market_session_label(now: datetime) -> str:
    """Rough liquidity session (UTC hours) labelled with WIB clock hours for the owner."""
    h = now.astimezone(UTC).hour if now.tzinfo is not None else now.hour
    if 13 <= h < 17:
        return f"London/New York overlap (highest volatility, {wib_hour_label(13, 17)})"
    if 8 <= h < 13:
        return f"London ({wib_hour_label(8, 13)})"
    if 17 <= h < 22:
        return f"New York ({wib_hour_label(17, 22)})"
    return f"Asia (typically quieter, {wib_hour_label(22, 8)})"


_CANDLE_CACHE: dict[tuple[str, str, str, str], tuple[float, list[TradingCandle]]] = {}
_CANDLE_CACHE_TTL_SECONDS: dict[str, float] = {
    "M1": 180.0,
    "M5": 600.0,
    "M15": 1800.0,
    "H1": 7200.0,
    "H4": 21600.0,
}


def _merge_candles(
    base: Sequence[TradingCandle], overlay: Sequence[TradingCandle], limit: int
) -> list[TradingCandle]:
    by_time: dict[int, TradingCandle] = {c.time: c for c in base}
    for c in overlay:
        by_time[c.time] = c
    merged = [by_time[t] for t in sorted(by_time)]
    return merged[-limit:]


async def _candles(rt: TradingRuntime, tf: str, count: int) -> list[Any]:
    adapter = rt.active_adapter()
    # Scoped by account so switching Exness accounts never inherits another account's candles.
    acct_fn = getattr(rt, "_origin_account_key", None)
    acct_key = str(acct_fn()) if callable(acct_fn) else adapter.mode
    cache_key = (acct_key, adapter.mode, rt.market_data.instrument, tf)
    now_ts = utc_now().timestamp()
    try:
        res = await adapter.get_candles(tf, count=count)  # type: ignore[arg-type]
        if res.items and len(res.items) >= 2:
            items = list(res.items)
            _CANDLE_CACHE[cache_key] = (now_ts, items[-max(count, 240) :])
            return items
    except Exception as exc:
        logging.getLogger(__name__).warning(
            "Historical candles fetch failed for %s (using cache/tick fallback): %s", tf, exc
        )

    # Fallback: merge last-known-good historical candles (if fresh) with live tick-stream bars.
    tick_bars: list[TradingCandle] = []
    try:
        tick_bars = list(rt.market_data.get_candles(tf, count=count).items)  # type: ignore[arg-type]
    except Exception:
        tick_bars = []

    cached = _CANDLE_CACHE.get(cache_key)
    ttl = _CANDLE_CACHE_TTL_SECONDS.get(tf, 1800.0)
    if cached is not None and (now_ts - cached[0]) <= ttl and cached[1]:
        return _merge_candles(cached[1], tick_bars, count)
    return tick_bars


async def _safe_history(adapter: Any, *, limit: int = 50) -> Any:
    """Fetch deal history without letting transient rate-limit errors abort the AI cycle."""
    from app.schemas.trading import TradingHistoryResponse

    try:
        return await adapter.list_history(limit=limit)
    except Exception as exc:
        logging.getLogger(__name__).warning(
            "Deal history fetch skipped for autopilot cycle: %s", exc
        )
        return TradingHistoryResponse(mode=adapter.mode, items=[], nextCursor=None)


def _resample_candles(
    source_bars: Sequence[TradingCandle],
    target_tf_seconds: int,
    now_ts: float,
) -> list[TradingCandle]:
    """Synthesize closed higher-timeframe candles from lower-timeframe closed bars."""
    if not source_bars:
        return []
    buckets: dict[int, list[TradingCandle]] = {}
    for bar in source_bars:
        bucket_ts = (bar.time // target_tf_seconds) * target_tf_seconds
        if bucket_ts + target_tf_seconds <= now_ts:
            buckets.setdefault(bucket_ts, []).append(bar)
    out: list[TradingCandle] = []
    for ts in sorted(buckets):
        grp = sorted(buckets[ts], key=lambda c: c.time)
        highs = [Decimal(c.high) for c in grp]
        lows = [Decimal(c.low) for c in grp]
        high_val = f"{max(highs):.5f}".rstrip("0").rstrip(".")
        low_val = f"{min(lows):.5f}".rstrip("0").rstrip(".")
        out.append(
            TradingCandle(
                time=ts,
                open=grp[0].open,
                high=high_val if "." in grp[0].open else grp[0].high,
                low=low_val if "." in grp[0].open else grp[0].low,
                close=grp[-1].close,
            )
        )
    return out


def _enrich_position(
    p: Any,
    *,
    now: datetime,
    equity: Decimal,
    track: PositionTrack,
    account_rate: Decimal | None = Decimal(1),
    contract_size: Decimal = XAU_CONTRACT_SIZE,
    instrument: str | None = None,
    spread_usd: Decimal = ZERO,
    point_digits: int = 2,
    account_type: str = "standard",
    close_commission_usd: Decimal | None = None,
) -> dict[str, Any]:
    profile = get_instrument_profile(instrument or getattr(p, "instrument", "XAUUSD"))
    entry = parse_decimal(p.open_price)
    cur = parse_decimal(p.current_price)
    vol = parse_decimal(p.volume)
    matches_instrument = instrument is None or (
        normalize_instrument(p.instrument) == normalize_instrument(instrument)
    )
    usd_per_price = vol * contract_size if matches_instrument else None
    account_pnl = parse_decimal(p.floating_pnl) if p.floating_pnl is not None else None
    pnl = account_pnl / account_rate if account_pnl is not None and account_rate else None
    if pnl is not None:
        track.observe(pnl, current_price=cur, side=p.side)
    comm = parse_decimal(getattr(p, "commission", "0") or "0")
    swap = parse_decimal(getattr(p, "swap", "0") or "0")

    fee_rate = account_rate or Decimal(1)
    comm = comm / fee_rate if account_rate else ZERO
    swap = swap / fee_rate if account_rate else ZERO
    true_be_price, fee_buffer_usd = compute_true_breakeven(
        side=p.side,
        open_price=entry,
        volume=vol,
        spread_usd=spread_usd,
        commission_usd=comm,
        swap_usd=swap,
        point_digits=point_digits,
        account_type=account_type,
        contract_size=contract_size,
        close_commission_usd=close_commission_usd,
        instrument=profile.symbol,
    )
    be_rel = (true_be_price - entry) if p.side == "buy" else (entry - true_be_price)
    # Tolerance above true BE that still counts as "breakeven": the instrument SL+ buffer, widened
    # to the live spread when the spread is larger (no per-symbol literal).
    be_band = max(profile.sl_plus_buffer, abs(spread_usd))
    sl_status = "none"
    locked_usd: float | None = None
    locked_net_usd: float | None = None
    dist_sl_price: float | None = None
    dist_sl_usd: float | None = None
    risk_at_sl_usd: float | None = None
    if p.stop_loss:
        sl = parse_decimal(p.stop_loss)
        dist_sl_price = round(float(abs(cur - sl)), profile.point_digits)
        if usd_per_price is not None:
            rel = (sl - entry) if p.side == "buy" else (entry - sl)
            gross_at_sl = rel * usd_per_price
            locked_usd = round(float(gross_at_sl), 2)
            locked_net_usd = round(float(gross_at_sl - fee_buffer_usd), 2)
            if rel < ZERO:
                sl_status = "at_risk"
            elif rel < be_rel:
                sl_status = "breakeven_unbuffered"
            elif rel <= be_rel + be_band:
                sl_status = "breakeven"
            else:
                sl_status = "profit_locked"
            dist_sl_usd = round(float(abs(cur - sl) * usd_per_price), 2)
            if rel < 0:
                risk_at_sl_usd = round(float(-rel * usd_per_price), 2)
    dist_tp_price: float | None = None
    dist_tp_usd: float | None = None
    if p.take_profit:
        tp_dec = parse_decimal(p.take_profit)
        dist_tp_price = round(float(abs(tp_dec - cur)), profile.point_digits)
        if usd_per_price is not None:
            dist_tp_usd = round(float(abs(tp_dec - cur) * usd_per_price), 2)

    best_price_str = (
        fmt_price(track.best_price, point_digits) if track.best_price is not None else None
    )
    pullback_from_best_usd: float | None = None
    if track.best_price is not None:
        raw_pullback = (
            (track.best_price - cur) if p.side == "buy" else (cur - track.best_price)
        )
        pullback_from_best_usd = round(float(max(ZERO, raw_pullback)), point_digits)

    return {
        "id": p.id,
        "side": p.side,
        "volume": p.volume,
        "openPrice": p.open_price,
        "currentPrice": p.current_price,
        "bestObservedPrice": best_price_str,
        "pullbackFromBestPriceUsd": pullback_from_best_usd,
        "stopLoss": p.stop_loss,
        "takeProfit": p.take_profit,
        "trueBreakevenPrice": fmt_price(true_be_price, point_digits),
        "breakevenFeeBufferUsd": round(float(fee_buffer_usd), 2),
        "instrument": p.instrument,
        "floatingPnl": p.floating_pnl,
        "floatingPnlUsd": str(pnl) if pnl is not None else None,
        "floatingPnlPctOfEquity": (
            round(float(account_pnl / equity * Decimal("100")), 2)
            if account_pnl is not None and equity > ZERO
            else None
        ),
        "slStatus": sl_status,
        "lockedProfitAtSlUsd": locked_usd,
        "lockedNetProfitAtSlUsd": locked_net_usd,
        "riskAtSlUsd": risk_at_sl_usd,
        "distanceToSlPrice": dist_sl_price,
        "distanceToTpPrice": dist_tp_price,
        "pnlDeltaToSlAccountUsd": dist_sl_usd,
        "pnlDeltaToTpAccountUsd": dist_tp_usd,
        "peakProfitUsd": round(float(track.max_profit_usd), 2),
        "worstDrawdownUsd": round(float(track.max_adverse_usd), 2),
        "givenBackFromPeakUsd": (
            round(float(max(ZERO, track.max_profit_usd - pnl)), 2) if pnl is not None else None
        ),
        "ageMinutes": round(max(0.0, (now - p.opened_at).total_seconds() / 60.0), 1),
        "recentSlTpChanges": list(track.sl_history),
        "comment": p.comment,
    }


async def build_context(
    rt: TradingRuntime,
    *,
    cfg: TradingAutopilotConfig,
    tracks: dict[str, PositionTrack],
    phase: str,
    wind_down_reason: str | None,
    effective_interval_seconds: int,
    trigger_reason: str | None = None,
    last_action_feedback: list[str] | None = None,
    runtime_vars_sink: list[RuntimeVars] | None = None,
) -> dict[str, Any]:
    adapter = rt.active_adapter()
    quote = rt.market_data.latest_tick
    limits = rt.store.get_risk_limits()
    now = utc_now()
    active_instrument = rt.market_data.instrument
    profile = get_instrument_profile(active_instrument)
    room_digits = profile.point_digits
    ind_cfg = get_indicator_settings()

    (
        account,
        positions,
        orders,
        history,
        daily_pivot,
        schedule,
        *raw_candles_by_tf,
    ) = await asyncio.gather(
        adapter.get_account(quote),
        adapter.list_positions(quote),
        adapter.list_orders(),
        _safe_history(adapter, limit=50),
        rt.daily_pivot(),
        rt.economic_calendar.snapshot(now),
        *[_candles(rt, tf, fetch_n + 1) for tf, fetch_n, _ in CONTEXT_TIMEFRAMES],
    )

    all_closed = [h for h in history.items if h.kind in ("close", "sl", "tp", "stop_out")]
    closed_deals = all_closed[:4]
    recent_logs = [
        lg
        for lg in rt.store.list_autopilot_logs(
            limit=10, respect_analysis_reset=True, mode=adapter.mode
        )
        if lg.engine_type != "system"
    ]

    indicators: dict[str, Any] = {}
    recent: dict[str, Any] = {}
    closed_by_tf: dict[str, list[TradingCandle]] = {}
    fallback_parent = {"M15": "M5", "H1": "M15", "H4": "H1"}
    sweep_trends: dict[str, Any] = {"H1": None, "M15": None}
    for (tf, _fetch_n, _show_n), bars in zip(CONTEXT_TIMEFRAMES, raw_candles_by_tf, strict=True):
        if tf in sweep_trends:
            pre_closed = [c for c in bars if c.time + TIMEFRAME_SECONDS[tf] <= now.timestamp()]
            if len(pre_closed) >= 8:
                sweep_trends[tf] = compute_trend_bias(pre_closed, ind_cfg.ema_periods)
    for (tf, fetch_n, show_n), bars in zip(CONTEXT_TIMEFRAMES, raw_candles_by_tf, strict=True):
        items = [c for c in bars if c.time + TIMEFRAME_SECONDS[tf] <= now.timestamp()][-fetch_n:]
        parent_tf = fallback_parent.get(tf)
        if len(items) < 2 and parent_tf and closed_by_tf.get(parent_tf):
            resampled = _resample_candles(
                closed_by_tf[parent_tf], TIMEFRAME_SECONDS[tf], now.timestamp()
            )
            if len(resampled) > len(items):
                items = resampled[-fetch_n:]
        closed_by_tf[tf] = items
        if items:
            indicators[tf] = analyze_timeframe(
                tf,
                items,
                instrument=active_instrument,
                settings=ind_cfg,
                h1_trend=sweep_trends["H1"],
                m15_trend=sweep_trends["M15"],
            ).to_dict()  # type: ignore[arg-type]
        recent[tf] = [
            {"t": c.time, "o": c.open, "h": c.high, "l": c.low, "c": c.close}
            for c in items[-show_n:]
        ]

    session_liquidity = compute_session_liquidity_levels(
        closed_by_tf.get("H1", []), now, instrument=active_instrument
    )
    liq_bars = (
        closed_by_tf.get("M5") or closed_by_tf.get("M15") or closed_by_tf.get("H1") or []
    )
    liq_atr_raw = (indicators.get("M5") or indicators.get("M15") or {}).get("atr14")
    liq_atr = parse_decimal(liq_atr_raw) if liq_atr_raw is not None else None
    liquidity_zones = (
        detect_liquidity_zones(
            liq_bars,
            atr14=liq_atr,
            session_liquidity=session_liquidity,
            instrument=active_instrument,
        )
        if ind_cfg.liquidity_zones_enabled
        else []
    )
    vp_bars = (
        closed_by_tf.get("M5") or closed_by_tf.get("M15") or closed_by_tf.get("H1") or []
    )
    volume_profile = (
        compute_volume_profile(
            vp_bars,
            now=now,
            h1_candles=closed_by_tf.get("H1"),
            instrument=active_instrument,
            value_area_pct=Decimal(ind_cfg.value_area_pct) / Decimal(100),
        )
        if vp_bars and ind_cfg.volume_profile_enabled
        else None
    )
    room_to_structure: dict[str, Any] = {}
    if quote is not None:
        m5_res_dec: Decimal | None = None
        m5_sup_dec: Decimal | None = None
        for tf_key in ("M5", "M15", "H1", "H4"):
            ind = indicators.get(tf_key) or {}
            next_res = ind.get("nextResistance")
            next_sup = ind.get("nextSupport")
            sh = ind.get("swingHigh")
            sl_val = ind.get("swingLow")
            prefix = tf_key.lower()

            res_target: str | None = None
            if next_res is not None and parse_decimal(next_res) > quote.ask:
                res_target = next_res
            elif sh is not None and parse_decimal(sh) > quote.ask:
                res_target = sh
            if res_target is not None:
                res_dec = parse_decimal(res_target)
                if tf_key == "M5":
                    m5_res_dec = res_dec
                room_to_structure[f"{prefix}RoomUpUsd"] = round(
                    float(res_dec - quote.ask), room_digits
                )
            elif sh is not None or next_res is not None:
                room_to_structure[f"{prefix}InPriceDiscoveryUp"] = True

            sup_target: str | None = None
            if next_sup is not None and parse_decimal(next_sup) < quote.bid:
                sup_target = next_sup
            elif sl_val is not None and parse_decimal(sl_val) < quote.bid:
                sup_target = sl_val
            if sup_target is not None:
                sup_dec = parse_decimal(sup_target)
                if tf_key == "M5":
                    m5_sup_dec = sup_dec
                room_to_structure[f"{prefix}RoomDownUsd"] = round(
                    float(quote.bid - sup_dec), room_digits
                )
            elif sl_val is not None or next_sup is not None:
                room_to_structure[f"{prefix}InPriceDiscoveryDown"] = True

        m5_ind = indicators.get("M5") or {}
        m5_trend = m5_ind.get("trendBias")
        m5_macd = m5_ind.get("macdState")
        m5_bullish = m5_trend == "bullish" or m5_macd == "bullish_expanding"
        m5_bearish = m5_trend == "bearish" or m5_macd == "bearish_expanding"
        near_wall = profile.min_sl_distance

        if m5_bullish and m5_res_dec is not None and (m5_res_dec - quote.ask) <= near_wall:
            htf_up_targets: list[Decimal] = []
            htf_up_discovery = False
            for htf_key in ("M15", "H1"):
                h_ind = indicators.get(htf_key)
                if not h_ind:
                    continue
                h_nr = h_ind.get("nextResistance")
                h_sh = h_ind.get("swingHigh")
                h_target: Decimal | None = None
                if h_nr is not None and parse_decimal(h_nr) > quote.ask:
                    h_target = parse_decimal(h_nr)
                elif h_sh is not None and parse_decimal(h_sh) > quote.ask:
                    h_target = parse_decimal(h_sh)
                if h_target is not None:
                    if h_target > m5_res_dec:
                        htf_up_targets.append(h_target)
                elif h_sh is not None or h_nr is not None:
                    htf_up_discovery = True

            if htf_up_targets or htf_up_discovery:
                room_to_structure["m5NearBreakoutUp"] = True
                room_to_structure["m5LocalCeilingRoomUpUsd"] = room_to_structure.get("m5RoomUpUsd")
                beyond_wall = [t for t in htf_up_targets if (t - quote.ask) > near_wall]
                if beyond_wall:
                    chosen_up = min(beyond_wall)
                    room_to_structure["m5RoomUpUsd"] = round(
                        float(chosen_up - quote.ask), room_digits
                    )
                elif htf_up_discovery:
                    room_to_structure.pop("m5RoomUpUsd", None)
                    room_to_structure["m5InPriceDiscoveryUp"] = True
                else:
                    chosen_up = max(htf_up_targets)
                    room_to_structure["m5RoomUpUsd"] = round(
                        float(chosen_up - quote.ask), room_digits
                    )

        if m5_bearish and m5_sup_dec is not None and (quote.bid - m5_sup_dec) <= near_wall:
            htf_down_targets: list[Decimal] = []
            htf_down_discovery = False
            for htf_key in ("M15", "H1"):
                h_ind = indicators.get(htf_key)
                if not h_ind:
                    continue
                h_ns = h_ind.get("nextSupport")
                h_sl = h_ind.get("swingLow")
                h_target = None
                if h_ns is not None and parse_decimal(h_ns) < quote.bid:
                    h_target = parse_decimal(h_ns)
                elif h_sl is not None and parse_decimal(h_sl) < quote.bid:
                    h_target = parse_decimal(h_sl)
                if h_target is not None:
                    if h_target < m5_sup_dec:
                        htf_down_targets.append(h_target)
                elif h_sl is not None or h_ns is not None:
                    htf_down_discovery = True

            if htf_down_targets or htf_down_discovery:
                room_to_structure["m5NearBreakoutDown"] = True
                room_to_structure["m5LocalFloorRoomDownUsd"] = room_to_structure.get(
                    "m5RoomDownUsd"
                )
                beyond_wall_down = [t for t in htf_down_targets if (quote.bid - t) > near_wall]
                if beyond_wall_down:
                    chosen_down = max(beyond_wall_down)
                    room_to_structure["m5RoomDownUsd"] = round(
                        float(quote.bid - chosen_down), room_digits
                    )
                elif htf_down_discovery:
                    room_to_structure.pop("m5RoomDownUsd", None)
                    room_to_structure["m5InPriceDiscoveryDown"] = True
                else:
                    chosen_down = min(htf_down_targets)
                    room_to_structure["m5RoomDownUsd"] = round(
                        float(quote.bid - chosen_down), room_digits
                    )

    last_closed_trade: dict[str, Any] | None = None
    if closed_deals:
        lc = closed_deals[0]
        last_closed_trade = {
            # Direction of the trade (opening side), not the broker close-deal side.
            "side": lc.direction or lc.side,
            "exitReason": lc.exit_reason,
            "kind": lc.kind,
            "entryPrice": lc.entry_price,
            "exitPrice": lc.exit_price,
            "netPnlUsd": lc.net_pnl,
            "reason": lc.reason,
            "minutesSinceClose": round(max(0.0, (now - lc.timestamp).total_seconds() / 60.0), 1),
        }

    by_session: dict[str, dict[str, Any]] = {}
    by_side: dict[str, dict[str, Any]] = {}
    for deal in all_closed:
        pnl_val = float(parse_decimal(deal.net_pnl))
        sess_key = market_session_label(deal.timestamp)
        # Winrate by direction groups on the OPENING side; Exness close deals carry the
        # opposite side, so `deal.side` would swap BUY and SELL stats.
        side_key = (deal.direction or "unknown").upper()
        for bucket_map, bkey in ((by_session, sess_key), (by_side, side_key)):
            st = bucket_map.setdefault(bkey, {"trades": 0, "wins": 0, "netPnlUsd": 0.0})
            st["trades"] += 1
            if pnl_val > 0.0001:
                st["wins"] += 1
            st["netPnlUsd"] = round(st["netPnlUsd"] + pnl_val, 2)
    for bucket_map in (by_session, by_side):
        for st in bucket_map.values():
            trades_n = st["trades"]
            st["winratePct"] = round((st["wins"] / trades_n) * 100.0, 1) if trades_n else 0.0
    performance_breakdown = {"bySession": by_session, "bySide": by_side}

    blackout_ev = find_active_blackout(schedule.events, now)
    calendar_events = []
    for event in schedule.events:
        seconds = event.time - int(now.timestamp())
        if -3600 <= seconds <= 86400:
            calendar_events.append(
                {
                    "name": event.name,
                    "source": event.source,
                    "atUtc": datetime.fromtimestamp(event.time, tz=UTC).isoformat(),
                    "minutesToRelease": round(seconds / 60, 1),
                }
            )

    equity = parse_decimal(account.equity)
    rate = account_units_per_usd(account)
    contract_size = parse_decimal(account.contract_size)
    spread_usd = quote.spread_usd if quote is not None else ZERO
    point_digits = quote.point_digits if quote is not None else profile.point_digits
    live_ids = {p.id for p in positions}
    for stale in [pid for pid in tracks if pid not in live_ids]:
        tracks.pop(stale, None)
    enriched = [
        _enrich_position(
            p,
            now=now,
            equity=equity,
            track=tracks.setdefault(p.id, PositionTrack()),
            account_rate=rate,
            contract_size=contract_size,
            instrument=active_instrument,
            spread_usd=spread_usd,
            point_digits=point_digits,
            account_type=account.account_type,
        )
        for p in positions
    ]

    max_loss = parse_decimal(limits.max_daily_loss_usd)
    day_loss = compute_daily_loss_usd(account)
    entry_risk_available = rate is not None and (
        max_loss <= ZERO or account.realized_pnl_today is not None
    )
    committed_risk, eff_remaining = compute_remaining_daily_risk_budget_usd(
        account,
        max_loss,
        open_positions=positions,
        pending_orders=orders,
        contract_size=contract_size,
        active_instrument=active_instrument,
    )
    visible_pending = [
        o.model_dump(mode="json", by_alias=True)
        for o in orders
        if o.order_type in ("limit", "stop") and o.state in ("placed", "pending_new")
    ]
    raw_journal_entries = rt.store.list_trade_journal(adapter.mode, limit=50)
    journal_entries = [
        e
        for e in raw_journal_entries
        if str(e.get("entrySource") or e.get("entry_source") or "").strip().lower()
        not in ("manual", "external")
    ][:30]
    journal_feedback = evaluate_trade_journal(journal_entries, instrument=active_instrument)
    mh = evaluate_market_hours(active_instrument, now=now)
    try:
        ref_lot = parse_decimal(limits.max_lot_per_trade)
    except ValueError:
        ref_lot = profile.volume_min
    val_per_unit = profile.value_per_price_unit(ref_lot, contract_size=contract_size)

    try:
        guard_spec = rt._guard_spec(account.contract_size)  # noqa: SLF001
        broker_symbol = guard_spec.instrument if adapter.mode == "real" else active_instrument
        spec_step: Decimal | None = guard_spec.volume_step
        spec_min: Decimal | None = guard_spec.volume_min
    except Exception:
        broker_symbol, spec_step, spec_min = active_instrument, None, None
    runtime_vars = build_runtime_vars(
        instrument=active_instrument,
        limits=limits,
        broker_symbol=broker_symbol,
        account_type=account.account_type,
        currency=account.currency,
        account_units_per_usd=rate,
        contract_size=contract_size,
        volume_min=spec_min,
        volume_step=spec_step,
        point_digits=point_digits,
        live_spread=quote.spread_price if quote is not None else None,
        allow_pending_config=cfg.allow_pending_orders,
    )
    if runtime_vars_sink is not None:
        runtime_vars_sink.append(runtime_vars)
    max_sp_price = runtime_vars.price(runtime_vars.max_spread_price)
    max_dr_price = runtime_vars.price(runtime_vars.max_entry_drift_price)
    max_chase_price = runtime_vars.price(runtime_vars.max_chase_price)
    min_room_price = runtime_vars.price(runtime_vars.min_room_to_target)

    ctx: dict[str, Any] = {
        "timestamp": now.isoformat(),
        "timestampWib": now.astimezone(WIB_TZ).isoformat(),
        "instrument": active_instrument,
        "mode": adapter.mode,
        "marketSession": market_session_label(now),
        "marketHours": {
            "instrument": mh.instrument,
            "isOpen": mh.is_open,
            "is24x7": mh.is_24x7,
            "status": mh.status,
            "reason": mh.reason,
            "nextTransitionUtc": mh.next_transition_utc.isoformat()
            if mh.next_transition_utc
            else None,
        },
        "instrumentProfile": {
            "symbol": profile.symbol,
            "displayName": profile.display_name,
            "category": profile.category,
            "digits": profile.point_digits,
            "pipSize": str(profile.pip_size),
            "contractSize": str(contract_size),
            "volumeMin": str(profile.volume_min),
            "valuePerPriceUnitAtMaxLot": f"{val_per_unit:.4f}",
            "is24x7": profile.is_24x7,
            "defaultMaxLeverage": profile.default_max_leverage,
        },
        "economicCalendar": {
            "status": schedule.status,
            "newsBlackout": {
                "active": blackout_ev is not None,
                "event": blackout_ev.name if blackout_ev is not None else None,
                "window": "15m before / 10m after",
            },
            "events": calendar_events,
        },
        "phase": phase,  # active | winding_down
        "windDownReason": wind_down_reason,  # user_off | daily_loss_limit | null
        "triggerReason": trigger_reason or ("active_position_watch" if enriched else "scheduled"),
        "effectiveIntervalSeconds": effective_interval_seconds,
        "quote": (
            quote.to_schema(
                max_age_ms=limits.max_quote_age_ms,
                contract_size=contract_size,
                ref_lot=ref_lot,
            ).model_dump(mode="json", by_alias=True)
            if quote
            else None
        ),
        "account": {
            "accountType": account.account_type,
            "currency": account.currency,
            "contractSize": account.contract_size,
            "leverage": account.leverage,
            "balance": account.balance,
            "equity": account.equity,
            "freeMargin": account.free_margin,
            "floatingPnl": account.floating_pnl,
            "realizedPnlToday": account.realized_pnl_today,
            "openPositionsCount": account.open_positions_count,
        },
        "safetyBelt": {
            "activeInstrument": profile.symbol,
            "maxLotPerOrder": (
                f"{profile.volume_max:.2f}"
                if limit_off(limits, "lotPerTrade")
                else limits.max_lot_per_trade
            ),
            "disabledLimits": sorted(limits.disabled_limits),
            "maxOpenPositions": limits.max_open_positions,
            "maxDailyLossUsd": limits.max_daily_loss_usd,
            "dailyLossSoFarUsd": (
                f"{day_loss:.2f}" if rate and account.realized_pnl_today is not None else None
            ),
            "committedOpenAndPendingRiskUsd": f"{committed_risk:.2f}",
            "dailyLossRemainingUsd": f"{eff_remaining:.2f}" if entry_risk_available else None,
            "entryRiskAvailable": entry_risk_available,
            "maxSpreadUsd": max_sp_price,
            "maxSpreadPrice": max_sp_price,
            "maxSpreadCostUsd": limits.max_spread_cost_usd
            or f"{profile.default_max_spread_cost_usd:.2f}",
            "maxRiskPerTradeUsd": limits.max_risk_per_trade_usd,
            "maxEntryDriftUsd": max_dr_price,
            "maxEntryDriftPrice": max_dr_price,
            "maxChasePrice": max_chase_price,
            "minRoomToTargetPrice": min_room_price,
            "typicalSlPriceMin": profile.format_price(profile.typical_sl_price_min),
            "typicalSlPriceMax": profile.format_price(profile.typical_sl_price_max),
            "allowPendingOrders": runtime_vars.allow_pending_orders,
            "maxTotalLots": runtime_vars.template_values()["maxTotalLots"],
            "riskLimitsVersion": runtime_vars.risk_limits_version,
            "exnessHmrActive": (
                bool(rt.is_hmr_active(rt.active_instrument))
                if callable(getattr(rt, "is_hmr_active", None))
                else bool(getattr(rt, "hmr_active", False) and adapter.mode == "real")
            ),
            "fastProfitGuardEnabled": cfg.fast_profit_guard,
            "autoExecutePlansEnabled": cfg.auto_execute_plans,
            "stopLossMandatory": True,
            "stopLossCanBeMovedButNeverRemoved": True,
            "stopLossTightenOnly": True,
            "takeProfitMayBeRaisedOrRemoved": True,
        },
        "indicators": indicators,
        "roomToStructure": room_to_structure,
        "sessionLiquidity": session_liquidity,
        "liquidityZones": liquidity_zones,
        "volumeProfile": volume_profile,
        "dailyPivot": (
            daily_pivot.model_dump(mode="json", by_alias=True)
            if daily_pivot and ind_cfg.daily_pivot_enabled
            else None
        ),
        "indicatorSettings": ind_cfg.model_dump(by_alias=True),
        "recentCandles": recent,
        "openPositions": enriched,
        "pendingOrders": visible_pending,
        "lastClosedTrade": last_closed_trade,
        "performanceBreakdown": performance_breakdown,
        "recentClosedDeals": [h.model_dump(mode="json", by_alias=True) for h in closed_deals],
        "lastActionFeedback": last_action_feedback or [],
        "recentAutopilotMemory": [
            _build_memory_entry(
                log,
                live_mid=(
                    float((quote.bid + quote.ask) / Decimal("2")) if quote is not None else None
                ),
                instrument=active_instrument,
            )
            for log in recent_logs[:2]
        ],
        "permissions": {
            "allowOpenPosition": cfg.allow_open_position and entry_risk_available,
            "allowModifySltp": cfg.allow_modify_sltp,
            "allowClosePosition": cfg.allow_close_position,
            "allowPendingOrders": runtime_vars.allow_pending_orders and entry_risk_available,
        },
        "runtimeVars": runtime_vars.to_dict(),
        "ownerStrategyPreference": clean_owner_note(cfg.strategy_prompt) or None,
    }
    if journal_feedback["totalTrades"] > 0:
        ctx["tradeJournalFeedback"] = journal_feedback
    if normalize_instrument(active_instrument) in ("BTCUSD", "ETHUSD"):
        try:
            ob = await asyncio.wait_for(rt.get_orderbook(depth=25), timeout=4.0)
            if ob.supported and ob.bids and ob.asks:
                ctx["orderBook"] = summary_for_ai(ob)
        except Exception as exc:
            logging.getLogger(__name__).debug(
                "Crypto order book fetch skipped for autopilot context: %s", exc
            )
    return ctx


def _plan_prices_from_memory(
    planning_text: str | None,
    plan_visuals: Sequence[dict[str, Any]] | None,
    *,
    instrument: str = "XAUUSD",
) -> list[float]:
    profile = get_instrument_profile(instrument)
    prices: list[float] = []
    for item in plan_visuals or []:
        if not isinstance(item, dict):
            continue
        for key in ("zoneLow", "zoneHigh", "trigger"):
            val = _valid_xau_num(item.get(key), instrument=instrument)
            if val is not None:
                prices.append(val)
    if not prices and planning_text:
        for raw_num in re.findall(r"\$?\s*(\d{1,6}\.\d{1,5})", planning_text):
            f = float(raw_num)
            if profile.price_min <= f <= profile.price_max:
                prices.append(f)
    return prices


def _is_memory_plan_invalidated(
    item: dict[str, Any],
    live_mid: float | None,
    *,
    instrument: str = "XAUUSD",
) -> bool:
    if live_mid is None:
        return False
    profile = get_instrument_profile(instrument)
    stale_dist = float(profile.armed_stale_distance)
    side = str(item.get("side") or "").strip().lower()
    inval = _valid_xau_num(item.get("invalidation"), instrument=instrument)
    if inval is not None:
        if side == "buy" and live_mid < inval:
            return True
        if side == "sell" and live_mid > inval:
            return True
    prices = [
        p
        for key in ("zoneLow", "zoneHigh", "trigger")
        if (p := _valid_xau_num(item.get(key), instrument=instrument)) is not None
    ]
    return bool(prices) and min(abs(p - live_mid) for p in prices) > stale_dist


def _build_memory_entry(
    log: Any,
    *,
    live_mid: float | None,
    instrument: str = "XAUUSD",
) -> dict[str, Any]:
    profile = get_instrument_profile(instrument)
    stale_dist = float(profile.armed_stale_distance)
    stale_lbl = profile.format_quote_amount(profile.armed_stale_distance)
    planning = _extract_planning_section(log.analysis)
    visuals = [v for v in (getattr(log, "plan_visuals", None) or [])[:3] if isinstance(v, dict)]
    if visuals:
        active_visuals = [
            v
            for v in visuals
            if not _is_memory_plan_invalidated(v, live_mid, instrument=instrument)
        ]
        if not active_visuals:
            return {
                "cycle": log.cycle_number,
                "at": log.created_at.isoformat(),
                "planExpired": True,
                "planning": (
                    f"EXPIRED (all prior plans invalidated or > {stale_lbl} "
                    "from live price; recalculate fresh structure around current M5.ema20 / "
                    "vwap / activeFvgs / liquidityZones)"
                ),
                "planVisuals": [],
                "receipts": log.receipts[:3],
            }
        visuals = active_visuals
    else:
        prices = _plan_prices_from_memory(planning, visuals, instrument=instrument)
        stale = (
            live_mid is not None
            and bool(prices)
            and min(abs(p - live_mid) for p in prices) > stale_dist
        )
        if stale:
            return {
                "cycle": log.cycle_number,
                "at": log.created_at.isoformat(),
                "planExpired": True,
                "planning": (
                    f"EXPIRED (all prior levels > {stale_lbl} from live price; "
                    "recalculate fresh M5 pullback zone around current M5.ema20 / M5.vwap / FVG ce)"
                ),
                "planVisuals": [],
                "receipts": log.receipts[:3],
            }
    return {
        "cycle": log.cycle_number,
        "at": log.created_at.isoformat(),
        "analysis": log.analysis[:180],
        "planning": planning,
        "planVisuals": visuals,
        "receipts": log.receipts[:3],
    }


def _extract_planning_section(analysis: str | None) -> str | None:
    """Extract the full Planning section from prior autopilot logs to prevent plan amnesia."""
    text = (analysis or "").strip()
    if not text:
        return None
    lower = text.lower()
    idx = lower.find("planning:")
    if idx < 0:
        idx = lower.find("**planning:**")
    if idx < 0:
        return None
    tail = text[idx:]
    end = tail.lower().find("status:")
    if end > 0:
        tail = tail[:end]
    cleaned = " ".join(tail.replace("---", " ").split())
    return cleaned[:320] if cleaned else None


_PHASE_DIRECTIVES = {
    "active": (
        "PHASE = ACTIVE. Scan for high-winrate opportunities AND manage every open position. "
        "Open new trades whenever your multi-timeframe read shows a clean, high-probability edge."
    ),
    "user_off": (
        "PHASE = WINDING DOWN (owner switched Autopilot OFF). NO new entries and no new pending "
        "orders. Keep managing the open positions with the same intelligence (protect profit, "
        "move SL, close when structure turns) and work towards bringing them to a conclusion. "
        "The engine switches itself off automatically once all positions are finished."
    ),
    "daily_loss_limit": (
        "PHASE = DAILY LOSS LIMIT REACHED. NO new entries. Re-analyse EVERY open position now: "
        "keep it open ONLY if you judge the probability of price reversing back in its favour "
        "to be high (justify with M1/M5/M15 structure, momentum and levels; keep SL in place). "
        "If the reversal potential is not convincing, `close_position` it now. Re-evaluate on "
        "every cycle until all positions are finished; the engine then stops by itself."
    ),
}


def _candle_direction(
    candles: Sequence[dict[str, Any]],
) -> Literal["bullish", "bearish", "flat"] | None:
    if not candles:
        return None
    opening = parse_decimal(candles[-1]["o"])
    closing = parse_decimal(candles[-1]["c"])
    return "bullish" if closing > opening else "bearish" if closing < opening else "flat"


def public_cycle_details(
    ctx: dict[str, Any], reason: PublicDecisionReason | None
) -> PublicCycleDetails:
    """Project verified market data and aggregate position status for the public feed."""
    quote = ctx["quote"] or {}
    indicators = ctx["indicators"]
    m5 = indicators.get("M5", {})
    relative_ema: Literal["above", "below", "at"] | None = None
    if m5.get("lastClose") is not None and m5.get("ema20") is not None:
        price = parse_decimal(m5["lastClose"])
        ema = parse_decimal(m5["ema20"])
        relative_ema = "above" if price > ema else "below" if price < ema else "at"
    return PublicCycleDetails(
        quote_time=(
            int(datetime.fromisoformat(quote["sourceTimestamp"]).timestamp()) if quote else None
        ),
        quote_stale=quote.get("isStale"),
        spread=float(quote["spreadUsd"]) if quote else None,
        m5_trend=m5.get("trendBias"),
        m5_ema20=relative_ema,
        m5_rsi=float(m5["rsi14"]) if m5.get("rsi14") is not None else None,
        m1_candle=_candle_direction(ctx["recentCandles"].get("M1", [])),
        m5_candle=_candle_direction(ctx["recentCandles"].get("M5", [])),
        m15_bars=indicators.get("M15", {}).get("barsCount", 0),
        open_positions=len(ctx["openPositions"]),
        pending_orders=len(ctx["pendingOrders"]),
        reason=reason,
    )


def runtime_vars_from_belt(ctx: dict[str, Any], cfg: TradingAutopilotConfig) -> RuntimeVars:
    """Rebuild Layer 3 variables from a context's safety belt (used when no live vars given)."""
    belt = ctx.get("safetyBelt") or {}
    perms = ctx.get("permissions") or {}
    canon = normalize_instrument(str(ctx.get("instrument") or "XAUUSD"))
    profile = get_instrument_profile(canon)
    inst_prof = ctx.get("instrumentProfile") or {}
    account = ctx.get("account") or {}

    def _s(*keys: str) -> str | None:
        for key in keys:
            val = belt.get(key)
            if val is not None and str(val).strip():
                return str(val)
        return None

    allow_raw = belt.get("allowPendingOrders", perms.get("allowPendingOrders", True))
    limits = TradingRiskLimits(
        maxLotPerTrade=_s("maxLotPerOrder", "maxLotPerTrade") or f"{profile.default_max_lot:.2f}",
        maxOpenPositions=int(belt.get("maxOpenPositions") or 2),
        maxDailyLossUsd=_s("maxDailyLossUsd") or "0",
        maxRiskPerTradeUsd=_s("maxRiskPerTradeUsd"),
        activeInstrument=canon,
        maxSpreadPrice=_s("maxSpreadPrice", "maxSpreadUsd"),
        maxSpreadCostUsd=_s("maxSpreadCostUsd"),
        maxEntryDriftPrice=_s("maxEntryDriftPrice", "maxEntryDriftUsd"),
        maxChasePrice=_s("maxChasePrice"),
        minRoomToTargetPrice=_s("minRoomToTargetPrice"),
        allowPendingOrders=bool(allow_raw),
    )
    quote = ctx.get("quote") or {}
    spread: Decimal | None = None
    try:
        if quote.get("bid") is not None and quote.get("ask") is not None:
            spread = parse_decimal(str(quote["ask"])) - parse_decimal(str(quote["bid"]))
    except (ValueError, AttributeError):
        spread = None
    cs_raw = inst_prof.get("contractSize") or account.get("contractSize")
    vmin_raw = inst_prof.get("volumeMin")
    return build_runtime_vars(
        instrument=canon,
        limits=limits,
        broker_symbol=canon,
        account_type=account.get("accountType"),
        currency=account.get("currency"),
        contract_size=parse_decimal(str(cs_raw)) if cs_raw else None,
        volume_min=parse_decimal(str(vmin_raw)) if vmin_raw else None,
        live_spread=spread,
        allow_pending_config=cfg.allow_pending_orders,
    )


_DECISION_META_KEYS: tuple[str, ...] = ("detectedGame", "chosenTactic", "invalidationLevel")


def build_prompts(
    ctx: dict[str, Any],
    cfg: TradingAutopilotConfig,
    *,
    runtime_vars: RuntimeVars | None = None,
    strategy_prompt: str | None = None,
) -> tuple[str, str]:
    """Build the system prompt (strategy layers + tactical rules) and the telemetry payload.

    ``strategy_prompt`` is the assembled 4-layer strategy text; without it only Layer 3
    (live broker spec and guard variables) is rendered.
    """
    reason = ctx.get("windDownReason")
    directive = _PHASE_DIRECTIVES.get(
        str(reason) if reason else "active", _PHASE_DIRECTIVES["active"]
    )
    belt = ctx["safetyBelt"]
    rv = runtime_vars or runtime_vars_from_belt(ctx, cfg)
    effective_allow_pending = bool(
        cfg.allow_pending_orders and rv.allow_pending_orders and not rv.is_gold
    )
    day_loss = belt["dailyLossSoFarUsd"]
    day_loss_note = f"so far ${day_loss}" if day_loss is not None else "current loss unavailable"
    pref = ctx.get("ownerStrategyPreference")
    pref_block = (
        "\nOWNER NOTE (optional extra context, lowest priority: it never overrides the "
        "STRATEGY LAYERS, the Hard Risk Guard, `allowPendingOrders` or the live instrument "
        f"spec): {pref}\n"
        if pref
        else ""
    )
    public_reasons = "|".join(PublicDecisionReason)

    active_instrument = str(ctx.get("instrument") or "XAUUSD")
    profile = get_instrument_profile(active_instrument)
    inst_prof = ctx.get("instrumentProfile") or {}
    min_lot = str(inst_prof.get("volumeMin") or profile.volume_min)
    cs_str = str(inst_prof.get("contractSize") or profile.contract_size)
    display = profile.display_name
    telemetry_tag = f"LIVE_{profile.symbol}_TELEMETRY_JSON"
    fmt = profile.format_quote_amount
    fib = profile.fib_unit

    def _fmt_fib(val: Decimal) -> str:
        if profile.quote_prefix == "$" and val == val.to_integral_value():
            return f"${int(val)}"
        return fmt(val)

    fib_1 = _fmt_fib(fib)
    fib_2 = _fmt_fib(fib * Decimal("2"))
    fib_ladder = (
        f"{_fmt_fib(fib * Decimal('3'))}→+{_fmt_fib(fib)}, "
        f"{_fmt_fib(fib * Decimal('5'))}→+{_fmt_fib(fib * Decimal('3'))}, "
        f"{_fmt_fib(fib * Decimal('8'))}→+{_fmt_fib(fib * Decimal('5'))}, "
        f"{_fmt_fib(fib * Decimal('13'))}→+{_fmt_fib(fib * Decimal('8'))}, "
        f"{_fmt_fib(fib * Decimal('21'))}→+{_fmt_fib(fib * Decimal('13'))}, "
        f"{_fmt_fib(fib * Decimal('34'))}→+{_fmt_fib(fib * Decimal('21'))}"
    )
    nudge_lo = fmt(fib * Decimal("0.5"))
    nudge_hi = fmt(fib * Decimal("2"))
    roll_dist = fmt(fib * Decimal("4"))
    min_room = rv.quote_amount(rv.min_room_to_target)
    risk_cap = rv.quote_amount(rv.limit_risk_cap)
    disc_lo = rv.quote_amount(rv.limit_retrace_min)
    disc_hi = rv.quote_amount(rv.limit_retrace_max)
    poc_chop = fmt(profile.min_sl_distance)
    stale_dist = fmt(profile.armed_stale_distance)
    cancel_dist = fmt(fib * Decimal("5"))
    drift_str = rv.quote_amount(rv.max_entry_drift_price)
    max_sp_str = rv.quote_amount(rv.max_spread_price)
    raw_sp_cost = (
        belt.get("maxSpreadCostUsd") or f"{profile.default_max_spread_cost_usd:.2f}"
    )
    max_sp_cost_str = str(raw_sp_cost)
    max_chase_val = rv.max_chase_price
    max_chase_str = rv.quote_amount(max_chase_val)
    sl_min_str = fmt(belt.get("typicalSlPriceMin") or profile.typical_sl_price_min)
    sl_max_str = fmt(belt.get("typicalSlPriceMax") or profile.typical_sl_price_max)
    mh_ctx = ctx.get("marketHours") or {}
    mh_status = str(mh_ctx.get("status") or "open")
    unit_note = (
        "Use `$` (USD) for every price distance; never points."
        if profile.quote_prefix == "$"
        else (
            f"Use exact {display} price units ({profile.point_digits} decimals) "
            "for price distances."
        )
    )

    orderbook_block = (
        "\nORDER BOOK CONFLUENCE (`orderBook`): provides live external exchange Level-2 depth "
        "(`imbalancePct`, `topBidWalls`, `topAskWalls`, `whaleWalls`, `exnessBasis`) as "
        "liquidity confluence: apply the `exnessBasis` offset when comparing exchange wall prices "
        "against Exness CFD levels (`whaleWalls` are deep aggregated jumbo walls already shifted "
        "to Exness price; strong bounce/rejection confluence when aligned with VPVR/POC/FVG, "
        "still watch for spoofing).\n"
        if ctx.get("orderBook")
        else ""
    )

    layers = (strategy_prompt or "").strip() or (
        f"=== [{SECTION_LIVE}] ===\n{render_live_section(rv)}"
    )
    contract_block = (
        "STRATEGY LAYERS (General + Account Profile + Live Broker Spec & Hard Risk Guard + "
        "Session Playbook). If two layers conflict, the stricter rule wins; the Hard Risk Guard "
        "always wins:\n"
        f"{layers}\n\n"
        f"CONTRACT MATH ({rv.symbol}, account `{rv.account_type}`): "
        f"`contractSize={cs_str}`, `digits={rv.digits}`, `minLot={min_lot}`, "
        f"`is24x7={profile.is_24x7}`, "
        f"`marketHours={mh_status}`. "
        "`PnL_USD = |exit - entry| * contractSize * volume`; "
        "`SpreadCostUSD = (ask - bid) * contractSize * volume`; "
        "`PriceDistanceForUSD = targetUSD / (contractSize * volume)`. "
        f"Guards: `spreadPrice <= {max_sp_str}` AND `spreadCostUsd <= ${max_sp_cost_str}`, "
        f"`entryDrift <= {drift_str}`, `maxChasePrice = {max_chase_str}`, "
        f"`minRoomToTarget >= {min_room}`, typical SL distance `{sl_min_str} to {sl_max_str}`.\n\n"
    )

    if effective_allow_pending:
        trigger_exec_line = (
            "1) Execute Met Triggers: if a single-stage trigger from your prior cycle is NOW met "
            "and structure holds, EXECUTE IT (`open_position` or `place_order` `limit`). Do NOT "
            f"nudge a still-valid nearby trigger by {nudge_lo}-{nudge_hi} out of hesitation.\n"
        )
        pullback_rule_line = (
            "   - Trend Pullback (Primary): when M5/M15 trend is clear, EITHER place a `limit` "
            "order directly at current M5 `ema20`/`vwap`/FVG `ce` (where room to `nextSupport`/"
            f"`nextResistance` is >= {min_room}), OR enter `market` as soon as M1/M5 prints "
            "rejection (`pin_bar`, `engulfing`, `tweezer`, or resumption close) off that "
            "pullback zone, WITHOUT waiting for `swingLow`/`swingHigh` to break first.\n"
        )
        pending_option_block = (
            "5) Hybrid Timed Pullback Limit & Dual Cancel: for large M5 confirmation bars "
            f"(`SL distance > {risk_cap}`), prefer `place_order` `limit` at "
            f"`clamp(0.35×ATR, {disc_lo}, {disc_hi})` "
            "discount (or CE FVG / POC) rather than chasing: BOTH Python "
            "(`_reap_stale_pending_orders`: 15m TTL, >= 50% target run toward TP, SL breach, "
            "or news blackout) AND you (`cancel_order`) can cancel unfilled pending orders; "
            "proactively call `cancel_order` whenever structure shifts before the 15m TTL "
            "expires. Use `market` (`open_position`) when price is already in the "
            "discount zone.\n\n"
        )
        trap_retest_text = (
            f"place a `limit` retest order at EMA20/VWAP/FVG `ce` instead, or `cancel_order` "
            f"stale pending orders if structure shifts or price moves > {cancel_dist} away. "
        )
        drift_conversion_note = (
            f"Market entries allow favorable price discounts; if price runs away adversely beyond "
            f"{drift_str} (up to {risk_cap}), the engine auto-converts the market entry into a "
            "`limit` order at your decision price."
        )
        place_order_schema_line = (
            f'    {{"action": "place_order", "orderType": "limit|stop", "side": "buy|sell", '
            f'"volume": "{min_lot}", "price": "<price>", "stopLoss": "<price>", '
            '"takeProfit": "<price>"},\n'
        )
    else:
        trigger_exec_line = (
            "1) Execute Met Triggers (MARKET ORDER ONLY): pending/limit orders are DISABLED "
            f"(`allowPendingOrders == false` on {profile.symbol}). If a single-stage trigger from "
            "your prior cycle is NOW met and live confirmation holds, execute `open_position` "
            f"(market) only; NEVER emit `place_order`. Do NOT nudge a still-valid nearby trigger "
            f"by {nudge_lo}-{nudge_hi} out of hesitation.\n"
        )
        pullback_rule_line = (
            "   - Trend Pullback (Primary, Market Confirmation): when M5/M15 trend is clear and "
            f"room to `nextSupport`/`nextResistance` is >= {min_room}, enter `open_position` "
            "(market) as soon as price touches M5 `ema20`/`vwap`/FVG `ce` AND M1/M5 prints "
            "rejection (`pin_bar`, `engulfing`, `tweezer`, or resumption close), WITHOUT waiting "
            "for `swingLow`/`swingHigh` to break first.\n"
        )
        pending_option_block = (
            "5) Pending Orders Disabled (Market Execution Discipline): `allowPendingOrders` is "
            f"false for {profile.symbol}; NEVER call `place_order` (`limit`/`stop`). Wait for "
            "price to enter the zone with clean spread and execute `open_position` (market) only; "
            "use `cancel_order` only if a legacy pending order already exists.\n\n"
        )
        trap_retest_text = (
            "wait for pullback confirmation into EMA20/VWAP/FVG `ce` before entering "
            "`open_position` (cancel any existing pending orders via `cancel_order` if "
            f"structure shifts > {cancel_dist}). "
        )
        drift_conversion_note = (
            "Market entries allow favorable price discounts; adverse drift beyond "
            f"{drift_str} is rejected cleanly because pending auto-limit orders are disabled."
        )
        place_order_schema_line = ""

    pending_cancel_note = (
        " (and `cancel_order` any resting counter-trend pending limit)"
        if effective_allow_pending
        else ""
    )
    system_prompt = (
        f"You are Nyxholm's always-on autonomous {display} pro trader running live.\n"
        "AUTHORIZATION: the account owner enabled the Autopilot toggle and fully authorizes you "
        "to trade this account. Returning objects in the JSON `actions` array IS the execution "
        "channel: the engine executes them immediately. Never ask for approval and never say you "
        "cannot place orders. Never run shell commands or read files; use only the telemetry. "
        f"TRUST VERIFIED TELEMETRY: `{telemetry_tag}` IS the authoritative, live "
        "Trading Engine state when `quote.isStale` is false; NEVER hesitate, refuse valid "
        "setups, or add disclaimers claiming broker state or live price is unverified.\n\n"
        f"{directive}\n\n"
        f"{contract_block}"
        "TRADING OBJECTIVE (HIGH-WINRATE CONSISTENCY + MOMENTUM RUNNERS): trade like a disciplined "
        f"institutional {display} scalper-intraday trader. Prioritize high-probability confluence "
        "entries over overtrading. Secure risk & profits early via `SL-Half → BE+ → Fibonacci SL+` "
        "so winning trades almost never turn into losses, while letting strong expanding "
        "momentum winners run (`remove_tp` or raised TP + trailed `SL+`) to capture big moves.\n\n"
        "HIGH-IMPACT USD NEWS BLACKOUT: the engine enforces a hard blackout 15 minutes before "
        "through 10 minutes after listed high-impact USD releases "
        "(`economicCalendar.newsBlackout`). "
        "When `newsBlackout.active` is true, do NOT open new positions"
        f"{' or place new pending orders' if effective_allow_pending else ''} "
        "(only manage/protect open positions) and explain the blackout in Kondisi Pasar/STATUS. "
        "IMPORTANT: `economicCalendar.status == 'partial'` only means a secondary feed timed out. "
        "It is NOT a blackout; when `newsBlackout.active` is false, NEVER refuse or delay a "
        "valid entry just because calendar status is `partial`. "
        f"Also if `safetyBelt.exnessHmrActive` is true (Exness 1:{profile.hmr_max_leverage} HMR "
        "window) and `freeMargin` cannot cover the reduced-leverage margin, "
        "wait until HMR ends.\n\n"
        "PLAN CONTINUITY, DYNAMIC ROLL-FORWARD & NO CATCH-22 (CRITICAL): read "
        "`recentAutopilotMemory[0].planning` on every cycle.\n"
        f"{trigger_exec_line}"
        "2) Mandatory Structure Roll-Forward (No Zombie Plans): NEVER stay locked onto an old "
        "pullback zone from 15-45 minutes ago after price makes a new M5 Break of Structure / "
        f"new `swingLow`/`swingHigh` or moves > {roll_dist} away while `M5.ema20` / `vwap` / "
        "active FVG `ce` shifts with the trend! When structure advances, immediately roll your "
        "planned entry zone forward to the CURRENT M5 `ema20`, `vwap`, active FVG `ce`, or newly "
        "broken support/resistance.\n"
        "3) FORBID Catch-22 Double-Gated Plans: NEVER write compound triggers like 'Sell if "
        "bounce rejects Zone A AND THEN M5 closes below Swing Low B' (by the time Swing Low B "
        "breaks, SL is too wide and `m5RoomDownUsd` is exhausted!). Keep triggers single-stage:\n"
        f"{pullback_rule_line}"
        "   - Compression Breakout: only from tight squeeze/consolidation when higher-timeframe "
        "room (`m15RoomDownUsd`/`m15RoomUpUsd` or `InPriceDiscovery`) still leaves "
        f">= {min_room}.\n"
        "4) Anti-Plan-Lock Rule (CRITICAL): immediately cancel/invalidate any counter-trend "
        f"pullback plan{pending_cancel_note} as soon as M5 "
        "prints an opposing `breakout` or `displacement` (especially against `H1` trend). NEVER "
        "cling to an invalidated counter-trend fade plan.\n"
        f"{pending_option_block}"
        "CONNECTED MULTI-TIMEFRAME TELEMETRY: use closed candles in `recentCandles` and "
        "`indicators` (`M1`, `M5`, `M15`, `H1`, `H4`) for structure; `quote` is live Bid/Ask. "
        "Every timeframe includes `ema20`/`50`/`200`, `ema20Slope`, `distanceFromEma20Usd`, "
        "`vwap` & `distanceFromVwapUsd` (intraday institutional fair value), Bollinger Bands "
        "(`bbUpper`, `bbLower`, `bbWidthUsd`, `bbPercentB` for squeeze breakouts vs exhaustion), "
        "MACD (`macdHist`, `macdState`: `bullish_expanding`|`bullish_fading`|`bearish_expanding`|"
        "`bearish_fading`), `rsi14`, `atr14`, `rvol` & `volumeState` (`climax_spike`|`high`|"
        "`normal`|`low` tick volume), `candleStructure` & `candlePatterns` (all unmasked tags on "
        "the bar, including `bullish_tweezer_bottom`/`bearish_tweezer_top`; liquidity sweeps are "
        "only tagged when a wick takes out an unmitigated swing and closes back inside, and a "
        "`counter_trend_*_sweep` tag is a muted counter-trend flag (H1/M15 opposes it), NEVER an "
        "entry trigger), `activeFvgs` (`fresh` "
        "vs `mitigated_50`), `swingHigh`/`swingLow` (20-bar) AND `nextResistance`/`nextSupport` "
        "(unmitigated fractal levels), plus `roomToStructure` (note: `m5NearBreakoutUp`/`Down` "
        "means M5 is consolidating just below/above a local 20-bar wall while M15/H1 leaves clean "
        "room, so `m5RoomUpUsd`/`DownUsd` falls back to HTF room), `sessionLiquidity` "
        "(`asiaHigh`/`asiaLow`, `londonHigh`/`londonLow`, `nyHigh`/`nyLow`, `prevDayHigh`/"
        "`prevDayLow`), `liquidityZones` (active `eqh`/`eql` + session pools with "
        "`untested`/`swept_rejected` status), `volumeProfile` (`poc`, `vah`, `val`, `prevDayPoc`, "
        "`prevDayVah`, `prevDayVal`, `prevDayPocNaked`, `pricePosition`, `distanceFromPocUsd`), "
        "and `dailyPivot`.\n"
        "- A+ Setups: (1) M5 trend pullback to EMA20 / Session VWAP / active FVG `ce` with M1 "
        "rejection/engulfing or M5 `bullish_tweezer_bottom`/`bearish_tweezer_top` double-rejection "
        "confirmation (tight SL just beyond the tweezer low/high); (2) Liquidity sweep "
        "(`bullish_liquidity_sweep`/`bearish_liquidity_sweep`) or M5/M15 Tweezer Bottom/Top at "
        "Asia/London/NY High/Low, PDH/PDL, EQH/EQL, H1/H4 swing, BB outer band, or `dailyPivot` "
        "confirmed by closed M5 shift (NEVER trade mid-range tweezers as standalone entries: "
        "equal highs/lows in mid-range are liquidity traps); (3) Controlled momentum continuation "
        "(`breakout` or `retest_breakout` when `macdState` is `*_expanding` and `H1`/`M15` align, "
        "allowed even when `bbPercentB > 95` for BUY or `< 5` for SELL if `rvol >= 0.90` and "
        f"HTF room >= {min_room}; note `InPriceDiscoveryUp`/`Down` in `roomToStructure` means "
        "clean breakout above prior swings, NOT zero room!).\n"
        "- LIQUIDITY ZONE ANTI-STOP-HUNT RULES: check `liquidityZones` before placing entry or SL! "
        "If an `untested` liquidity zone (`bsl`/`ssl`/`eqh`/`eql`/session H/L) sits right near "
        "your intended entry or SL, DO NOT park a naive stop inside the pool where stop-hunts "
        "sweep it: either wait for `sweep_reversal` (wick sweeps beyond the pool and closes back "
        "inside) OR place SL cleanly outside the liquidity pool, and target the opposite liquidity "
        "pool for TP.\n"
        "- TICK VOLUME (`rvol` / `volumeState`) RULES: for `breakout` setups, prefer `rvol >= 1.2` "
        "and avoid/warn against low-volume fakeouts (`rvol < 0.85` / `volumeState == 'low'`); for "
        "`sweep_reversal` at key liquidity pools, `high`/`climax_spike` volume strengthens "
        "reversal conviction; for healthy `pullback_bounce` entries into FVG/EMA20/VWAP, lower "
        "volume pullbacks followed by expanding resumption volume are ideal.\n"
        "- VOLUME PROFILE & POC RULES: read `volumeProfile` (`poc` = Point of Control "
        "high-volume node magnet/fair value, `vah`/`val` = 70% Value Area High/Low, `prevDayPoc` "
        "= prior-day Naked POC when `prevDayPocNaked == true`, `pricePosition` = "
        "`at_poc`|`above_vah`|`below_val`|`inside_va`). Avoid initiating low-R:R entries straight "
        f"*into* `poc` when `abs(distanceFromPocUsd) < {poc_chop}` (high-volume stall/chop "
        "magnet). "
        "A+ setups: (1) rejection at `vah`/`val` back toward `poc` (mean-reversion inside "
        "balance); (2) trend pullback bounce off `poc`/`vah`/`val` aligned with M5/H1 trend; "
        "(3) targeting untested `prevDayPoc` (`prevDayPocNaked == true`) as a high-probability "
        "TP magnet or trading a `sweep_reversal` off `prevDayPoc`.\n"
        "- Tweezer Profit Warning: if holding BUY and M5/M15 prints `bearish_tweezer_top` at "
        "resistance/Pivot/`bbUpper` (or holding SELL and `bullish_tweezer_bottom` at support), "
        "tighten `SL+` aggressively or close profit early.\n"
        "- Avoid low-winrate traps: do NOT chase extended candles (`bbPercentB > 95` for BUY or "
        "`< 5` for SELL) when `macdState` is `*_fading` or `H1`/`M15` conflict, or into an "
        "aligned `nextResistance`/`nextSupport` wall when `m5RoomUpUsd`/`m5RoomDownUsd` is "
        f"smaller than your target (unless `m5NearBreakoutUp`/`Down` shows open HTF room); "
        f"{trap_retest_text}After an SL loss (`lastClosedTrade.kind == 'sl'`), require fresh "
        "closed M5 confirmation before re-entering the same side.\n"
        "- Place SL beyond real invalidation (swing/FVG/VWAP/liquidity pool) within "
        "`safetyBelt.dailyLossRemainingUsd` and `maxRiskPerTradeUsd`.\n"
        "- TRADE JOURNAL SELF-EVALUATION (`tradeJournalFeedback`): whenever "
        "`tradeJournalFeedback` is present in the telemetry, inspect "
        "`tradeJournalFeedback.topMistakes`, `byStrategy`, `bySession`, and "
        "`tradeJournalFeedback.improvementActions`, and actively adjust entry filters, "
        "SL placement, volume confirmation, and profit protection so you do NOT repeat "
        "past losing patterns.\n"
        "- PLAN LOCK / ANTI-DRIFT (`activePlanLock`): plans listed in `activePlanLock` are "
        f"still valid (not expired, invalidation not hit, price within {stale_dist} of entry). "
        "Re-emit them in `planVisuals` with the SAME `zoneLow`/`zoneHigh`/`trigger`/`sl`/`tp`/"
        "`invalidation`. Do NOT nudge levels each cycle just because a new M1 candle "
        "printed; give price time to reach the M5 setup. Only replace a locked side when the "
        "M5/M15 structure clearly changed (BOS/CHoCH against it, liquidity swept and broken); "
        "then set `\"replaceLock\": true` on that plan and explain why in `Planning`. "
        "Without `replaceLock`, the engine keeps the original locked levels.\n\n"
        "SAFETY BELT (hard limits enforced by the engine): "
        f"lot <= {belt['maxLotPerOrder']} per order (min lot {min_lot}), at most "
        f"{belt['maxOpenPositions']} open positions/pending entries combined, daily loss cap "
        f"${belt['maxDailyLossUsd']} ({day_loss_note}, committed risk "
        f"${belt['committedOpenAndPendingRiskUsd']}, remaining ${belt['dailyLossRemainingUsd']}), "
        f"spread <= {max_sp_str} (`<= ${max_sp_cost_str}` USD at {min_lot} lot). "
        + (
            f"The owner switched these limits off, so the engine does not enforce them and their "
            f"numbers are only a reference: {', '.join(belt['disabledLimits'])}. "
            if belt.get("disabledLimits")
            else ""
        )
        + "When entryRiskAvailable is false, manage positions and existing orders only. "
        "every position MUST have a Stop Loss. A SL may ONLY be tightened (never widened or "
        "removed). Fibonacci R:R is engine-enforced: mandatory minimum `1 : 1.618` when SL and TP "
        "are set (ideal `1 : 2.618`, runner `1 : 4.236+`). Always compute market-entry R:R from "
        "the live execution side (`quote.ask` for BUY, `quote.bid` for SELL) and aim for at least "
        "`1 : 1.80` buffer above `1 : 1.618` so spread/micro-ticks never cause rejection. "
        f"{drift_conversion_note} Use `lastActionFeedback` to learn "
        "why an earlier action was rejected and correct it.\n\n"
        "ACTIVE POSITION MANAGEMENT & RUNNER LOGIC:\n"
        f"- MINIMUM LOT RULE (CRITICAL): Exness minimum volume for {profile.symbol} is "
        f"`{min_lot}` lot (step `{profile.volume_step}`). Whenever an open position has "
        f"`volume == \"{min_lot}\"`, NEVER emit partial `close_position` with "
        f"`volume < {min_lot}` (it will be rejected). On `{min_lot}` lot, lock profit via "
        "`modify_sltp` (`BE+` -> `SL+` ratchets), `remove_tp`, or full `close_position`.\n"
        "- When `safetyBelt.fastProfitGuardEnabled` is true, the tick engine automatically "
        "executes `SL-Half → BE+ → Fibonacci SL+` in <5ms: `SL-Half` cuts risk 50% "
        f"at `+{fib_1}`, `BE+` locks fee-buffered breakeven at `+{fib_2}`, then the Fibonacci "
        f"ladder locks `{fib_ladder}` (and automatically scales by R-multiples `+0.5R → SL-Half`, "
        "`+1.0R → BE+`, `+1.5R → lock +0.5R`, `+2.5R → lock +1.5R` when initial SL distance is "
        "smaller than the default step); complement it by "
        "tightening `SL+` behind fresh M1/M5 swing structure, raising/removing TP (`remove_tp`) "
        "when `macdState` is `*_expanding` and momentum holds so winners run big (`1 : 2.618` / "
        "`1 : 4.236+`), or closing (`close_position`) when M1/M5 structure reverses or momentum "
        "clearly stalls at resistance/support.\n"
        "- CONTINUOUS ANALYSIS, OPTIONAL DYNAMIC TP & REVERSAL FLIP (CRITICAL): even when a "
        "position is open (and at `maxOpenPositions`), NEVER do a blind passive hold; keep "
        "analyzing live market structure and upcoming levels every cycle. Removing/re-attaching "
        "TP is OPTIONAL based on your read: you may keep TP to bank profit first and re-enter "
        "after fresh confirmation, OR when momentum is very strong (`*_expanding` + clear room) "
        "use `remove_tp` so the Fibonacci `SL+` ladder acts as the primary profit trigger; as "
        "price nears a major opposing barrier / liquidity pool / `vah` / `val` / naked "
        "`prevDayPoc` where reversal is likely, you may re-attach/adjust TP (`modify_sltp` with "
        "`takeProfit` right before the barrier). Once TP fills (or you `close_position` at peak "
        "rejection) with confirmed reversal structure, plan or flip to the opposite side.\n"
        "- EARLY CUT-LOSS RULE: when holding a losing position whose structure clearly broke "
        "against it (e.g., M5 prints an opposing `breakout`/`displacement` + M1 confirms an "
        "opposing `engulfing`/`displacement` against `H1` trend), call `close_position` early "
        "instead of passively holding to full SL. Guardrails: NEVER cut loss on M1 noise alone "
        "without an M5 structure break; NEVER confuse `distanceToSlPrice` (price delta) with "
        "`pnlDeltaToSlAccountUsd` (account USD delta); NEVER tighten trailing SL closer than "
        "`0.60 * M5.atr14` from live price (anti-choke).\n"
        "- Remember: SL must stay strictly below live `bid` (BUY) or above live `ask` (SELL).\n\n"
        "BREAK-EVEN (BE+) FEE-BUFFER RULE (CRITICAL): NEVER place a break-even Stop Loss "
        "literally at raw `openPrice`. Every open position includes `trueBreakevenPrice` and "
        "`breakevenFeeBufferUsd`. When moving SL to break-even, ALWAYS set `stopLoss` to AT "
        "LEAST `trueBreakevenPrice` (higher than entry for BUY, lower than entry for SELL) once "
        "live price has clearance. For `SL+` (profit locked), place SL clearly beyond "
        "`trueBreakevenPrice` so `lockedNetProfitAtSlUsd > 0`.\n\n"
        "LANGUAGE: write analysis in plain, beginner-friendly Bahasa Indonesia using short, "
        "clear sentences (avoid heavy jargon; explain direction simply like naik/turun/datar "
        "and batas bawah/atas). Lead with what price did, then explain why it matters and "
        f"which exact level would change the decision. {unit_note} "
        "Structure `analysis` into EXACTLY these four sections separated by "
        "Markdown horizontal rules (`---`): **Kondisi Pasar**, **Analisa**, **Planning** "
        "(list ONLY honest setup(s) backed by structure: single-sided, tiered, contingency, or "
        "'Belum ada setup bersih; tunggu konfirmasi struktur' if choppy; NEVER force weak "
        "two-sided plans), and **STATUS** (position/pending status + action decision). "
        "PRIVACY RULE (STRICT): NEVER include lot size (volume), floating/realized P/L USD, "
        "account balance/equity, risk cap USD (daily/per-trade limit), identities, account "
        "details, trading mode, IDs, or private instructions anywhere in `analysis`. Mention only "
        "price levels, market structure, direction, and SL/TP price levels. Omit account type and "
        "trading mode from action reasons as well.\n\n"
        "PUBLIC SUMMARY: set publicReason to one code that explains the market or decision. "
        f"Allowed codes: {public_reasons}. Use null if none fits.\n"
        "OUTPUT: reply ONLY with one compact JSON object (no prose outside JSON):\n"
        "{\n"
        '  "analysis": "**Kondisi Pasar:**\\n...\\n\\n---\\n\\n**Analisa:**\\n...'
        '\\n\\n---\\n\\n**Planning:**\\n- ...'
        '\\n\\n---\\n\\n**STATUS:** ..." (<= 750 chars),\n'
        '  "strategy": "scalping|breakout|trend_pullback|reversal|wait|manage_only",\n'
        '  "detectedGame": "stop-hunt reversal|trend continuation|range fade|'
        'breakout-retest|news spike fade|none",\n'
        '  "chosenTactic": "<one line, e.g. market entry after sweep + M5 reclaim>",\n'
        '  "invalidationLevel": <price that kills the thesis, not the SL; null when waiting>,\n'
        '  "evidence": ["<chart fact>", "<chart fact>"],\n'
        '  "publicReason": null,\n'
        '  "planVisuals": [\n'
        '    {"side": "buy|sell", "priority": "primary|alternative", '
        '"kind": "pullback_bounce|breakout|retest_breakout|sweep_reversal", '
        '"strategyTag": "FVG|Liquidity Sweep|Tweezer|Breakout|Retest|'
        'Failed Breakout|POC|Volume Profile", '
        f'"confirmTf": "M1|M5|M15", "maxChaseUsd": {float(max_chase_val)}, '
        '"zoneLow": <price>, "zoneHigh": <price>, "trigger": <price>, '
        '"sl": <price>, "tp": <price>, "invalidation": <price>, "label": "Sell Pullback FVG"}\n'
        '  ],\n'
        '  "actions": [\n'
        f'    {{"action": "open_position", "side": "buy|sell", "volume": "{min_lot}", '
        '"stopLoss": "<price>", "takeProfit": "<price>", "reason": "..."},\n'
        f'{place_order_schema_line}'
        '    {"action": "modify_sltp", "positionId": "<id>", "stopLoss": "<price>", '
        '"takeProfit": "<price>", "reason": "BE+ / SL+ / raise TP ..."},\n'
        '    {"action": "remove_tp", "positionId": "<id>", "reason": "let profit run"},\n'
        f'    {{"action": "close_position", "positionId": "<id>", '
        f'"volume": "<optional >={min_lot}>", "reason": "..."}},\n'
        '    {"action": "cancel_order", "orderId": "<id>"}\n'
        "  ]\n"
        "}\n"
        "DECISION JSON (MANDATORY): every reply MUST include `detectedGame`, `chosenTactic`, "
        "`invalidationLevel` and `evidence` (>= 2 verifiable chart facts). Without them do NOT "
        "emit `open_position` or `place_order`.\n"
        "FLEXIBLE HONEST `planVisuals` RULES:\n"
        "- Emit `0` plans (`\"planVisuals\": []`) when the market is choppy/indecisive or has no "
        "clean edge; NEVER invent weak plans just to fill the chart.\n"
        "- Emit `1` plan (only BUY or only SELL, `priority: \"primary\"`) when only one direction "
        "has clear structural edge.\n"
        "- Emit `2-3` plans (1 `primary` + 1-2 `alternative`) ONLY when genuinely justified: "
        "either same-side tiered setups (e.g., Pullback FVG Buy + Breakout Buy), OR genuine "
        "contingency / failed-breakout scenarios (e.g., Breakout Buy + if fakeout closes back "
        "inside -> `sweep_reversal` Sell, or Reclaim Buy).\n"
        "- Include exact numeric prices (`zoneLow`/`zoneHigh` if a zone, `trigger`, optional "
        "`sl`/`tp`, `invalidation`), `confirmTf` (`\"M1\"|\"M5\"|\"M15\"`), `maxChaseUsd`, and "
        "short `strategyTag` (<= 32 chars, e.g. `\"FVG\"`, `\"Liquidity Sweep\"`, `\"Tweezer\"`, "
        "`\"Breakout\"`, `\"Retest\"`, `\"Failed Breakout\"`, `\"POC\"`, `\"Volume Profile\"`). "
        "Keep `primary` consistent while its `invalidation` holds; if invalidated, drop/replace "
        "or promote best `alternative`. An empty `actions` array means hold / wait."
        f"{orderbook_block}"
        f"{pref_block}"
    )
    user_payload = (
        f"Evaluate the live {display} telemetry below and reply with one JSON decision object.\n\n"
        f"{telemetry_tag}:\n{json.dumps(ctx, ensure_ascii=False, separators=(',', ':'))}"
    )
    return system_prompt, user_payload


_NO_OPEN_POSITION_RE = re.compile(
    r"\b(?:(?:tidak ada|belum ada|0)\s+posisi|tanpa\s+posisi)"
    r"(?:\s+terbuka)?"
    r"(?!\s*(?:terbuka\b)?\s*(?:(?:/|\s+atau\s+)\s*(?:pending|order)\b)?\s*(?:baru|tambahan)\b)",
    re.IGNORECASE,
)


def reconcile_analysis_with_live_positions(
    analysis: str,
    open_positions: list[dict[str, Any]],
    *,
    instrument: str = "XAUUSD",
) -> str:
    """Prepend a verified position line if the model hallucinated 'no open positions'."""
    if not open_positions:
        return analysis
    parts: list[str] = []
    for p in open_positions:
        profile = get_instrument_profile(p.get("instrument") or instrument)
        qp = profile.quote_prefix
        pnl = float(p.get("floatingPnlUsd") or 0.0)
        sl_st = p.get("slStatus") or "none"
        sl_tag = (
            "SL+ terkunci profit"
            if sl_st == "profit_locked"
            else "BE+ (buffer fee)"
            if sl_st == "breakeven"
            else "BE raw (belum buffer fee)"
            if sl_st == "breakeven_unbuffered"
            else f"SL {qp}{p.get('stopLoss') or '-'}"
        )
        parts.append(
            f"{str(p.get('side') or '').upper()} {p.get('volume')} lot @ {qp}{p.get('openPrice')} "
            f"(floating {'+' if pnl >= 0 else '-'}${abs(pnl):.2f}, {sl_tag}, "
            f"TP {qp}{p.get('takeProfit') or '-'})"
        )
    verified = f"Mengawal {len(open_positions)} posisi aktif: " + "; ".join(parts) + "."
    if _NO_OPEN_POSITION_RE.search(analysis):
        replaced = re.sub(
            r"((?:-\s*)?\*\*(?:Status Posisi[^*]*|STATUS)\*\*:?\s*)([^\n]+)",
            lambda m: f"{m.group(1)}{verified}",
            analysis,
            flags=re.IGNORECASE,
        )
        return (
            replaced
            if replaced != analysis
            else f"**STATUS:** {verified}\n\n---\n\n{analysis}"
        )
    return analysis


def _valid_xau_num(val: Any, instrument: str = "XAUUSD") -> float | None:
    if val is None or isinstance(val, bool):
        return None
    profile = get_instrument_profile(instrument)
    try:
        s = str(val).replace("$", "").replace(",", "").strip()
        if not s:
            return None
        f = float(s)
        if profile.price_min <= f <= profile.price_max:
            return round(f, max(3, profile.point_digits))
    except (ValueError, TypeError):
        return None
    return None


_valid_price_num = _valid_xau_num


def _parse_prose_plan_clause(
    side: str,
    clause: str,
    *,
    instrument: str = "XAUUSD",
) -> dict[str, object] | None:
    profile = get_instrument_profile(instrument)
    round_digits = max(3, profile.point_digits)
    eps = 10.0 ** (-round_digits)
    lower = clause.lower()
    range_m = re.search(
        r"\$?\s*(\d{1,6}(?:\.\d{1,5})?)\s*[–—\-]\s*\$?\s*(\d{1,6}(?:\.\d{1,5})?)",
        clause,
    )
    all_prices = [
        float(m)
        for m in re.findall(r"\$?\s*(\d{1,6}\.\d{1,5})", clause)
        if profile.price_min <= float(m) <= profile.price_max
    ]
    zone_low: float | None = None
    zone_high: float | None = None
    if range_m:
        a, b = float(range_m.group(1)), float(range_m.group(2))
        if (
            profile.price_min <= a <= profile.price_max
            and profile.price_min <= b <= profile.price_max
            and abs(b - a) <= profile.max_zone_width
        ):
            zone_low, zone_high = round(min(a, b), round_digits), round(max(a, b), round_digits)

    is_bounce = any(
        w in lower
        for w in ("ditolak", "pantul", "pullback", "memantul", "reject", "tweezer", "pin bar")
    )
    is_retest = any(w in lower for w in ("diuji ulang", "uji ulang", "retest", "bertahan"))
    kind = (
        "pullback_bounce"
        if (zone_low is not None or is_bounce)
        else "retest_breakout"
        if is_retest
        else "breakout"
    )

    trigger: float | None = None
    non_zone = [
        p
        for p in all_prices
        if zone_low is None
        or (abs(p - zone_low) > eps and abs(p - (zone_high or zone_low)) > eps)
    ]
    if non_zone:
        trigger = round(non_zone[0], round_digits)
    elif zone_low is not None and zone_high is not None:
        trigger = zone_low if side == "sell" else zone_high
    elif all_prices:
        trigger = round(all_prices[0], round_digits)

    if zone_low is None and trigger is None:
        return None

    label_kind = (
        "Pantulan"
        if kind == "pullback_bounce"
        else "Uji Ulang"
        if kind == "retest_breakout"
        else "Breakout"
    )
    out: dict[str, object] = {
        "side": side,
        "kind": kind,
        "label": f"{side.upper()} {label_kind}",
    }
    if zone_low is not None and zone_high is not None:
        out["zoneLow"] = zone_low
        out["zoneHigh"] = zone_high
    if trigger is not None:
        out["trigger"] = trigger
    return out


def extract_cycle_plan_visuals(
    raw: str,
    analysis: str,
    actions: list[dict[str, Any]],
    *,
    instrument: str = "XAUUSD",
) -> list[dict[str, object]]:
    """Extract normalized chart blueprint visuals from JSON `planVisuals` or `Planning` prose."""
    profile = get_instrument_profile(instrument)
    chase_min = float(profile.min_sl_floor)
    chase_max = float(profile.armed_max_chase * Decimal("5"))
    text = (raw or "").strip()
    decoder = json.JSONDecoder()
    raw_visuals: list[Any] = []
    has_explicit_plan_visuals = False
    idx = 0
    while idx < len(text):
        brace = text.find("{", idx)
        if brace == -1:
            break
        try:
            obj, end = decoder.raw_decode(text, brace)
            if isinstance(obj, dict) and isinstance(obj.get("planVisuals"), list):
                has_explicit_plan_visuals = True
                raw_visuals = obj["planVisuals"]
            idx = max(end, brace + 1)
        except json.JSONDecodeError:
            idx = brace + 1

    normalized: list[dict[str, object]] = []
    for item in raw_visuals[:4]:
        if not isinstance(item, dict):
            continue
        side = str(item.get("side") or "").strip().lower()
        if side not in ("buy", "sell"):
            continue
        raw_priority = str(item.get("priority") or "").strip().lower()
        priority = (
            raw_priority
            if raw_priority in ("primary", "alternative")
            else ("primary" if not normalized else "alternative")
        )
        raw_kind = str(item.get("kind") or "").strip().lower()
        kind = (
            raw_kind
            if raw_kind in ("pullback_bounce", "breakout", "retest_breakout", "sweep_reversal")
            else "pullback_bounce"
        )
        zl = _valid_xau_num(item.get("zoneLow"), instrument=instrument)
        zh = _valid_xau_num(item.get("zoneHigh"), instrument=instrument)
        trig = _valid_xau_num(
            item.get("trigger") or item.get("triggerPrice") or item.get("price"),
            instrument=instrument,
        )
        sl = _valid_xau_num(item.get("sl") or item.get("stopLoss"), instrument=instrument)
        tp = _valid_xau_num(item.get("tp") or item.get("takeProfit"), instrument=instrument)
        inval = _valid_xau_num(
            item.get("invalidation") or item.get("invalidationPrice"),
            instrument=instrument,
        )
        raw_chase = item.get("maxChaseUsd")
        max_chase: float | None = None
        if raw_chase is not None and not isinstance(raw_chase, bool):
            try:
                c_val = float(str(raw_chase).replace("$", "").strip())
                if chase_min <= c_val <= chase_max:
                    max_chase = round(c_val, profile.point_digits)
            except (ValueError, TypeError):
                max_chase = None
        raw_tf = str(item.get("confirmTf") or "").strip().upper()
        confirm_tf = raw_tf if raw_tf in ("M1", "M5", "M15") else "M5"
        raw_tag = str(item.get("strategyTag") or item.get("strategy_tag") or "").strip()
        strategy_tag = " ".join(ch for ch in raw_tag.split() if ch.isprintable())[:32].strip()
        if zl is not None and zh is not None and zl > zh:
            zl, zh = zh, zl
        if zl is None and zh is None and trig is None:
            continue
        entry: dict[str, object] = {
            "side": side,
            "priority": priority,
            "kind": kind,
            "label": str(item.get("label") or f"{side.upper()} Plan")[:40],
            "confirmTf": confirm_tf,
        }
        if strategy_tag:
            entry["strategyTag"] = strategy_tag
        if zl is not None and zh is not None:
            entry["zoneLow"] = zl
            entry["zoneHigh"] = zh
        if trig is not None:
            entry["trigger"] = trig
        if sl is not None:
            entry["sl"] = sl
        if tp is not None:
            entry["tp"] = tp
        if inval is not None:
            entry["invalidation"] = inval
        if max_chase is not None:
            entry["maxChaseUsd"] = max_chase
        if item.get("replaceLock") is True:
            entry["replaceLock"] = True
        normalized.append(entry)

    if normalized:
        normalized.sort(key=lambda x: 0 if x.get("priority") == "primary" else 1)
        return normalized[:3]

    if has_explicit_plan_visuals:
        return []

    # Fallback: parse Buy jika / Sell jika clauses from Planning section
    plan_txt = _extract_planning_section(analysis) or analysis
    fallback: list[dict[str, object]] = []
    buy_m = re.search(
        r"\*{0,2}buy\s+jika\*{0,2}\s*:?\s*(.+?)(?=(?:\*{0,2}sell\s+jika\*{0,2}|status:|$))",
        plan_txt,
        flags=re.IGNORECASE | re.DOTALL,
    )
    sell_m = re.search(
        r"\*{0,2}sell\s+jika\*{0,2}\s*:?\s*(.+?)(?=(?:\*{0,2}buy\s+jika\*{0,2}|status:|$))",
        plan_txt,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if buy_m and (
        parsed_buy := _parse_prose_plan_clause("buy", buy_m.group(1), instrument=instrument)
    ):
        fallback.append(parsed_buy)
    if sell_m and (
        parsed_sell := _parse_prose_plan_clause("sell", sell_m.group(1), instrument=instrument)
    ):
        fallback.append(parsed_sell)

    # Enrich with SL/TP from any emitted entry action on the same side
    for act in actions:
        side = str(act.get("side") or "").strip().lower()
        if side not in ("buy", "sell"):
            continue
        sl = _valid_xau_num(act.get("stopLoss") or act.get("stop_loss"), instrument=instrument)
        tp = _valid_xau_num(act.get("takeProfit") or act.get("take_profit"), instrument=instrument)
        px = _valid_xau_num(act.get("price"), instrument=instrument)
        matched = next((v for v in fallback if v.get("side") == side), None)
        if matched is not None:
            if sl is not None and "sl" not in matched:
                matched["sl"] = sl
            if tp is not None and "tp" not in matched:
                matched["tp"] = tp
        elif px is not None or sl is not None or tp is not None:
            item_act: dict[str, object] = {
                "side": side,
                "kind": "pullback_bounce" if px is not None else "breakout",
                "label": f"{side.upper()} Action",
            }
            if px is not None:
                item_act["trigger"] = px
            if sl is not None:
                item_act["sl"] = sl
            if tp is not None:
                item_act["tp"] = tp
            fallback.append(item_act)

    return fallback[:3]


def parse_ai_cycle_response(
    raw: str,
) -> tuple[str, list[dict[str, Any]], PublicDecisionReason | None]:
    """Return private analysis and actions plus the optional allowlisted public reason."""
    text = (raw or "").strip()
    if not text:
        return "Tidak ada respon dari AI engine.", [], None

    decoder = json.JSONDecoder()
    candidates: list[dict[str, Any]] = []
    idx = 0
    while idx < len(text):
        brace = text.find("{", idx)
        if brace == -1:
            break
        try:
            obj, end = decoder.raw_decode(text, brace)
            if isinstance(obj, dict) and ("actions" in obj or "analysis" in obj or "action" in obj):
                candidates.append(obj)
            idx = max(end, brace + 1)
        except json.JSONDecodeError:
            idx = brace + 1

    def _normalize(items: Any) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for item in items or []:
            if isinstance(item, dict) and (norm := flatten_trade_action(item)) is not None:
                out.append(norm)
        return out

    if candidates:
        decisions = [d for d in candidates if "analysis" in d or "actions" in d or "summary" in d]
        cand = decisions[-1] if decisions else candidates[-1]
        analysis = str(cand.get("analysis") or cand.get("summary") or "").strip()
        if not analysis:
            prose = re.sub(
                r"<nyxholm-action>.*?</nyxholm-action>", "", text, flags=re.DOTALL
            ).strip()
            analysis = prose if prose else "Evaluasi pasar selesai."
        actions: list[dict[str, Any]] = []
        if isinstance(cand.get("actions"), list):
            actions = _normalize(cand["actions"])
        elif isinstance(cand.get("action"), str):
            actions = _normalize([d for d in candidates if isinstance(d.get("action"), str)])
        if not actions:
            actions = _normalize(extract_chat_trade_actions(text))
        raw_reason = cand.get("publicReason")
        public_reason = next(
            (reason for reason in PublicDecisionReason if reason == raw_reason), None
        )
        return analysis, actions[:MAX_AUTOPILOT_ACTIONS_PER_CYCLE], public_reason

    return (
        text,
        _normalize(extract_chat_trade_actions(text))[:MAX_AUTOPILOT_ACTIONS_PER_CYCLE],
        None,
    )


def extract_cycle_strategy(raw: str) -> str | None:
    """Extract optional `strategy` label from raw AI JSON response."""
    text = (raw or "").strip()
    if not text:
        return None
    decoder = json.JSONDecoder()
    idx = 0
    strategy: str | None = None
    while idx < len(text):
        brace = text.find("{", idx)
        if brace == -1:
            break
        try:
            obj, end = decoder.raw_decode(text, brace)
            if isinstance(obj, dict) and isinstance(obj.get("strategy"), str):
                val = obj["strategy"].strip()
                if val:
                    strategy = val[:32]
            idx = max(end, brace + 1)
        except json.JSONDecodeError:
            idx = brace + 1
    return strategy



def extract_cycle_decision_meta(raw: str) -> dict[str, Any]:
    """Read ``detectedGame`` / ``chosenTactic`` / ``invalidationLevel`` / ``evidence``.

    Missing fields never crash the cycle: they are listed in ``missing`` and logged.
    """
    text = (raw or "").strip()
    decoder = json.JSONDecoder()
    found: dict[str, Any] = {}
    idx = 0
    while idx < len(text):
        brace = text.find("{", idx)
        if brace == -1:
            break
        try:
            obj, end = decoder.raw_decode(text, brace)
            if isinstance(obj, dict) and any(k in obj for k in _DECISION_META_KEYS):
                found = obj
            idx = max(end, brace + 1)
        except json.JSONDecodeError:
            idx = brace + 1

    def _str(key: str, limit: int) -> str | None:
        val = found.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()[:limit]
        return None

    inval: float | None = None
    raw_inval = found.get("invalidationLevel")
    if isinstance(raw_inval, (int, float)) and not isinstance(raw_inval, bool):
        inval = float(raw_inval)
    elif isinstance(raw_inval, str):
        try:
            inval = float(raw_inval.strip())
        except ValueError:
            inval = None
    evidence_raw = found.get("evidence")
    evidence = (
        [str(e).strip()[:160] for e in evidence_raw if str(e).strip()][:6]
        if isinstance(evidence_raw, list)
        else []
    )
    meta: dict[str, Any] = {
        "detectedGame": _str("detectedGame", 80),
        "chosenTactic": _str("chosenTactic", 200),
        "invalidationLevel": inval,
        "evidence": evidence,
    }
    meta["missing"] = [k for k in _DECISION_META_KEYS if meta.get(k) is None]
    if meta["missing"]:
        logging.getLogger(__name__).warning(
            "AI decision JSON is missing %s; continuing without them", ", ".join(meta["missing"])
        )
    return meta


# -- Plan Lock / Anti-Drift ---------------------------------------------------

PLAN_LOCK_TTL_SECONDS = 20 * 60
_PLAN_LOCK_LEVEL_KEYS = (
    "kind",
    "zoneLow",
    "zoneHigh",
    "trigger",
    "sl",
    "tp",
    "invalidation",
    "maxChaseUsd",
    "confirmTf",
)


def plan_reference_level(
    plan: dict[str, Any], *, instrument: str = "XAUUSD"
) -> float | None:
    """Return the entry reference of a plan (trigger, else zone midpoint)."""
    profile = get_instrument_profile(instrument)
    round_digits = max(3, profile.point_digits)
    trig = _valid_xau_num(plan.get("trigger"), instrument=instrument)
    if trig is not None:
        return trig
    zl = _valid_xau_num(plan.get("zoneLow"), instrument=instrument)
    zh = _valid_xau_num(plan.get("zoneHigh"), instrument=instrument)
    if zl is not None and zh is not None:
        return round((zl + zh) / 2, round_digits)
    return zl if zl is not None else zh


def plan_lock_release_reason(
    plan: dict[str, Any],
    *,
    price: float,
    now_ts: float,
    instrument: str = "XAUUSD",
) -> str | None:
    """Return why a locked plan is released (expired/invalidated/drifted), else None."""
    profile = get_instrument_profile(instrument)
    drift_limit = float(profile.armed_stale_distance)
    locked_at = plan.get("lockedAtTs")
    if isinstance(locked_at, (int, float)) and now_ts - float(locked_at) > PLAN_LOCK_TTL_SECONDS:
        return "expired"
    side = str(plan.get("side") or "").lower()
    inval = _valid_xau_num(plan.get("invalidation"), instrument=instrument)
    if inval is not None:
        if side == "buy" and price <= inval:
            return "invalidated"
        if side == "sell" and price >= inval:
            return "invalidated"
    ref = plan_reference_level(plan, instrument=instrument)
    if ref is not None and abs(price - ref) > drift_limit:
        return "drifted"
    return None


def active_plan_lock_context(
    locked_plans: Sequence[dict[str, Any]],
    *,
    price: float | None,
    now_ts: float,
    instrument: str = "XAUUSD",
) -> list[dict[str, Any]]:
    """Project still-valid locked plans for the AI prompt (`activePlanLock`)."""
    if price is None:
        return []
    profile = get_instrument_profile(instrument)
    out: list[dict[str, Any]] = []
    for plan in locked_plans:
        if (
            plan_lock_release_reason(plan, price=price, now_ts=now_ts, instrument=instrument)
            is not None
        ):
            continue
        item: dict[str, Any] = {
            k: plan[k] for k in ("side", "priority", "label", *_PLAN_LOCK_LEVEL_KEYS) if k in plan
        }
        locked_at = plan.get("lockedAtTs")
        if isinstance(locked_at, (int, float)):
            item["lockedForSeconds"] = int(max(0.0, now_ts - float(locked_at)))
        ref = plan_reference_level(plan, instrument=instrument)
        if ref is not None:
            item["distanceFromPriceUsd"] = round(abs(price - ref), profile.point_digits)
        out.append(item)
    return out


def apply_plan_lock(
    new_plans: list[dict[str, object]],
    locked_plans: Sequence[dict[str, Any]],
    *,
    price: float | None,
    now_ts: float,
    instrument: str = "XAUUSD",
) -> tuple[list[dict[str, object]], list[str]]:
    """Stop the AI from nudging an active plan's levels every cycle ("goalpost drift").

    A previously published plan stays locked while it is still valid: not expired
    (20 min), invalidation not hit, and price within instrument stale distance of its entry.
    If the AI re-emits the same side with shifted levels, the original levels are kept.
    Plans whose lock is released, new sides, or an explicit no-plan answer pass through.
    """
    profile = get_instrument_profile(instrument)
    lock_tol = float(profile.plan_lock_tolerance)
    d = profile.point_digits
    drift_lbl = profile.format_quote_amount(profile.armed_stale_distance)

    notes: list[str] = []
    if price is None:
        return [
            {**{k: v for k, v in p.items() if k != "replaceLock"}, "lockedAtTs": now_ts}
            for p in new_plans
        ], notes

    valid_locks: dict[str, dict[str, Any]] = {}
    for plan in locked_plans:
        side = str(plan.get("side") or "").lower()
        if side not in ("buy", "sell") or side in valid_locks:
            continue
        reason = plan_lock_release_reason(plan, price=price, now_ts=now_ts, instrument=instrument)
        if reason is None:
            valid_locks[side] = dict(plan)
            continue
        ref = plan_reference_level(plan, instrument=instrument)
        ref_txt = f" @ {ref:.{d}f}" if ref is not None else ""
        reason_txt = {
            "expired": "kedaluwarsa 20 menit",
            "invalidated": "level invalidasi tersentuh",
            "drifted": f"harga menjauh > {drift_lbl}",
        }[reason]
        notes.append(f"🔓 Plan Lock {side.upper()}{ref_txt} dilepas ({reason_txt}).")

    final: list[dict[str, object]] = []
    used_sides: set[str] = set()
    for plan in new_plans:
        side = str(plan.get("side") or "").lower()
        lock = valid_locks.get(side)
        if lock is None or side in used_sides:
            clean = {k: v for k, v in plan.items() if k != "replaceLock"}
            final.append(dict(clean, lockedAtTs=now_ts))
            continue
        used_sides.add(side)
        old_ref = plan_reference_level(lock, instrument=instrument)
        new_ref = plan_reference_level(plan, instrument=instrument)
        if plan.get("replaceLock") is True:
            clean = {k: v for k, v in plan.items() if k != "replaceLock"}
            final.append(dict(clean, lockedAtTs=now_ts))
            notes.append(
                f"🔁 Plan Lock {side.upper()} diganti AI (struktur berubah, `replaceLock`)."
            )
            continue
        locked_at = lock.get("lockedAtTs")
        locked_ts = float(locked_at) if isinstance(locked_at, (int, float)) else now_ts
        if old_ref is None or new_ref is None or abs(new_ref - old_ref) <= lock_tol:
            final.append(dict(plan, lockedAtTs=locked_ts, locked=True))  # same plan, keep timer
            continue
        merged: dict[str, object] = dict(plan)
        for key in _PLAN_LOCK_LEVEL_KEYS:
            merged.pop(key, None)
            if key in lock:
                merged[key] = lock[key]
        merged["lockedAtTs"] = locked_ts
        merged["locked"] = True
        final.append(merged)
        notes.append(
            f"🔒 Plan Lock {side.upper()}: AI menggeser level {old_ref:.{d}f} → {new_ref:.{d}f}; "
            f"level awal {old_ref:.{d}f} dipertahankan (belum invalid, jarak harga "
            f"{abs(price - old_ref):.{d}f} ≤ {drift_lbl})."
        )
    return final, notes
