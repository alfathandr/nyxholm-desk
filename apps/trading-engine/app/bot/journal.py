"""Win/Loss Trade Outcome Journal diagnosis and deterministic Python self-evaluation engine."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from app.instruments import get_instrument_profile

POSITIVE_EXECUTION_TAGS = frozenset({"clean_execution", "profit_locked"})

MISTAKE_FIX_RECOMMENDATIONS: dict[str, str] = {
    "liquidity_stop_hunt": (
        "Avoid placing SL inside untested EQH/EQL or session liquidity pools; "
        "wait for sweep_reversal confirmation or place SL cleanly outside the pool."
    ),
    "low_volume_fakeout": (
        "Require RVOL >= 0.90 (ideally >= 1.20) on breakout or retest_breakout entries; "
        "skip thin low-volume breakouts."
    ),
    "counter_trend": (
        "Do not trade against the M5 trend unless executing a confirmed sweep_reversal "
        "at a major liquidity level."
    ),
    "wide_spread_entry": (
        "Wait for live spread to normalize within the instrument maxSpread threshold "
        "before opening market positions."
    ),
    "sl_too_tight": (
        "Widen SL beyond structural invalidation (>= 0.8x-1.2x M5 ATR14) so normal "
        "intraday volatility does not prematurely stop out valid setups."
    ),
    "gave_back_profit": (
        "Protect +0.8R/+1.0R+ floating gains earlier with SL-Half / BE+ / SL+ ratchets "
        "or partial/full profit taking near opposing structure."
    ),
}

_SL_REASON_RE = re.compile(
    r"\b(?:sl|sl_triggered|stop_loss|stoploss|stop_out|stopout)\b",
    re.IGNORECASE,
)


def _safe_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(str(val).strip())
        return num if math.isfinite(num) else None
    except (ValueError, TypeError):
        return None


def _pick(entry: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in entry and entry[key] is not None:
            return entry[key]
    return None


def classify_session(ts_iso_or_dt: str | datetime | None) -> str:
    """Classify UTC timestamp into 'asia' | 'london' | 'ny' | 'off_hours'."""
    if ts_iso_or_dt is None:
        return "off_hours"
    dt: datetime | None = None
    if isinstance(ts_iso_or_dt, datetime):
        dt = ts_iso_or_dt
    elif isinstance(ts_iso_or_dt, str):
        raw = ts_iso_or_dt.strip()
        if not raw:
            return "off_hours"
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return "off_hours"
    else:
        return "off_hours"

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    else:
        dt = dt.astimezone(UTC)

    h = dt.hour
    if 0 <= h < 8:
        return "asia"
    if 8 <= h < 13:
        return "london"
    if 13 <= h < 22:
        return "ny"
    return "off_hours"


def diagnose_trade(
    *,
    side: str = "",
    pnl_usd: float = 0.0,
    close_kind: str = "close",
    reason: str = "",
    plan_kind: str | None = None,
    strategy_tag: str | None = None,
    m5_trend: str | None = None,
    rvol: float | None = None,
    spread_usd: float | None = None,
    atr14: float | None = None,
    sl_distance_usd: float | None = None,
    duration_sec: float | int | None = None,
    max_favorable_usd: float | None = None,
    had_nearby_liquidity: bool = False,
    hit_sl: bool | None = None,
    instrument: str = "XAUUSD",
) -> tuple[list[str], str]:
    """Deterministically diagnose win/loss root causes and produce a concise lesson."""
    profile = get_instrument_profile(instrument)
    wide_spread = float(profile.wide_spread_warn)
    pnl = _safe_float(pnl_usd) or 0.0
    rvol_val = _safe_float(rvol)
    spread_val = _safe_float(spread_usd)
    atr_val = _safe_float(atr14)
    sl_dist_val = _safe_float(sl_distance_usd)
    dur_val = _safe_float(duration_sec)
    mfe_val = _safe_float(max_favorable_usd)

    side_norm = (side or "").strip().lower()
    trend_norm = (m5_trend or "").strip().lower()
    kind_norm = (plan_kind or "").strip().lower()
    close_norm = (close_kind or "close").strip().lower()
    reason_norm = (reason or "").strip().lower()
    strat_label = (strategy_tag or plan_kind or "").strip()

    is_sl_hit = (
        bool(hit_sl)
        if hit_sl is not None
        else (close_norm in ("sl", "stop_out") or bool(_SL_REASON_RE.search(reason_norm)))
    )

    if pnl > 0.05:
        if pnl >= 0.80 or close_norm in ("tp", "sl", "sl_plus", "break_even"):
            lesson = f"Profitable exit (+${pnl:.2f}) protected gains cleanly"
            if strat_label:
                lesson += f" on {strat_label}"
            return ["clean_execution", "profit_locked"], f"{lesson}."
        lesson = f"Clean winning execution (+${pnl:.2f})"
        if strat_label:
            lesson += f" via {strat_label}"
        return ["clean_execution"], f"{lesson}; maintain current confirmation discipline."

    if -0.05 <= pnl <= 0.05:
        if is_sl_hit or close_norm in ("break_even", "sl_plus"):
            return (
                ["profit_locked"] if pnl >= 0.0 else [],
                f"BE+ protected stop exited safely (${pnl:+.2f}); "
                "wait for cleaner follow-through.",
            )
        return (
            [],
            f"Breakeven exit (${pnl:+.2f}); wait for stronger momentum displacement.",
        )

    tags: list[str] = []
    lessons: list[str] = []

    if had_nearby_liquidity and is_sl_hit:
        tags.append("liquidity_stop_hunt")
        lessons.append(
            "Stop loss was swept near an untested liquidity pool; "
            "place SL cleanly beyond the pool or wait for sweep_reversal."
        )

    if kind_norm in ("breakout", "retest_breakout") and rvol_val is not None and rvol_val < 0.90:
        tags.append("low_volume_fakeout")
        lessons.append(
            f"Breakout entered on thin volume (RVOL={rvol_val:.2f} < 0.90); "
            "require RVOL >= 0.90 before entry."
        )

    if (
        (side_norm == "buy" and trend_norm == "bearish")
        or (side_norm == "sell" and trend_norm == "bullish")
    ) and kind_norm != "sweep_reversal":
        tags.append("counter_trend")
        lessons.append(
            f"Opened {side_norm.upper()} against M5 {trend_norm} trend "
            "without sweep_reversal confirmation."
        )

    if spread_val is not None and spread_val > wide_spread:
        tags.append("wide_spread_entry")
        lessons.append(
            f"Entered while spread was elevated "
            f"({profile.format_quote_amount(spread_val)} > "
            f"{profile.format_quote_amount(wide_spread)}); "
            "wait for spread normalization."
        )

    if (
        is_sl_hit
        and dur_val is not None
        and dur_val <= 90.0
        and sl_dist_val is not None
        and atr_val is not None
        and atr_val > 0.0
        and sl_dist_val < (0.8 * atr_val)
    ):
        tags.append("sl_too_tight")
        lessons.append(
            f"Stopped out in {int(round(dur_val))}s with tight SL "
            f"({profile.format_quote_amount(sl_dist_val)} < 0.8*ATR "
            f"{profile.format_quote_amount(0.8 * atr_val)}); "
            "anchor SL beyond structural invalidation."
        )

    # Trigger profit give-back feedback at >= $1.50 USD peak OR >= 1.0R peak on micro risk
    est_loss_usd = abs(pnl)
    giveback_threshold = min(1.50, max(0.50, est_loss_usd * 0.90)) if est_loss_usd > 0.10 else 1.50
    if mfe_val is not None and mfe_val >= giveback_threshold and pnl < -0.05:
        tags.append("gave_back_profit")
        lessons.append(
            f"Position reached +${mfe_val:.2f} floating profit before ending at ${pnl:+.2f}; "
            "secure SL-Half/BE+/SL+ earlier."
        )

    if not lessons:
        lessons.append(
            f"Loss of -${abs(pnl):.2f} ({close_norm}); confirm higher-timeframe "
            f"alignment on {profile.display_name} and room to opposing structure before entry."
        )

    return tags, " ".join(lessons)


def _extract_mistake_tags(entry: Mapping[str, Any]) -> list[str]:
    raw = _pick(entry, "mistakeTags", "mistake_tags")
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    raw_json = entry.get("mistake_tags_json")
    if isinstance(raw_json, str) and raw_json.strip():
        try:
            loaded = json.loads(raw_json)
            if isinstance(loaded, list):
                return [str(x).strip() for x in loaded if str(x).strip()]
        except json.JSONDecodeError:
            return []
    return []


def evaluate_trade_journal(
    entries: Sequence[Mapping[str, Any]],
    *,
    instrument: str = "XAUUSD",
) -> dict[str, Any]:
    """Aggregate closed trade journal records into stats and self-improvement rules."""
    profile = get_instrument_profile(instrument)
    recommendations = dict(MISTAKE_FIX_RECOMMENDATIONS)
    warn_str = profile.format_quote_amount(profile.wide_spread_warn)
    recommendations["wide_spread_entry"] = (
        f"Wait for live spread to normalize (<= {warn_str}) "
        "before opening market positions."
    )
    recommendations["sl_too_tight"] = (
        f"Widen SL beyond structural invalidation (>= 0.8x-1.2x M5 ATR14) so normal "
        f"{profile.display_name} volatility does not prematurely stop out valid setups."
    )
    total_trades = len(entries)
    wins = 0
    losses = 0
    breakevens = 0
    net_pnl = 0.0
    gross_profit = 0.0
    gross_loss = 0.0
    win_pnl = 0.0
    loss_pnl = 0.0

    by_strategy: dict[str, dict[str, Any]] = {}
    by_session: dict[str, dict[str, Any]] = {}
    mistake_stats: dict[str, dict[str, Any]] = {}

    for entry in entries:
        pnl = _safe_float(_pick(entry, "pnlUsd", "pnl_usd")) or 0.0
        net_pnl += pnl

        if pnl > 0.05:
            wins += 1
            win_pnl += pnl
            gross_profit += pnl
            is_win = True
            is_loss = False
        elif pnl < -0.05:
            losses += 1
            loss_pnl += abs(pnl)
            gross_loss += abs(pnl)
            is_win = False
            is_loss = True
        else:
            breakevens += 1
            if pnl >= 0.0:
                gross_profit += pnl
            else:
                gross_loss += abs(pnl)
            is_win = False
            is_loss = False

        strat_raw = (
            _pick(entry, "strategyTag", "strategy_tag")
            or _pick(entry, "planKind", "plan_kind")
            or _pick(entry, "entrySource", "entry_source")
            or "unknown"
        )
        strat_key = str(strat_raw).strip() or "unknown"
        strat_bucket = by_strategy.setdefault(
            strat_key, {"trades": 0, "wins": 0, "losses": 0, "netPnlUsd": 0.0}
        )
        strat_bucket["trades"] += 1
        if is_win:
            strat_bucket["wins"] += 1
        elif is_loss:
            strat_bucket["losses"] += 1
        strat_bucket["netPnlUsd"] = round(float(strat_bucket["netPnlUsd"]) + pnl, 2)

        sess_raw = _pick(entry, "sessionName", "session_name")
        if sess_raw is not None and str(sess_raw).strip():
            sess_key = str(sess_raw).strip()
        else:
            ts_ref = _pick(entry, "openedAt", "opened_at", "closedAt", "closed_at")
            sess_key = classify_session(ts_ref)
        sess_bucket = by_session.setdefault(
            sess_key, {"trades": 0, "wins": 0, "losses": 0, "netPnlUsd": 0.0}
        )
        sess_bucket["trades"] += 1
        if is_win:
            sess_bucket["wins"] += 1
        elif is_loss:
            sess_bucket["losses"] += 1
        sess_bucket["netPnlUsd"] = round(float(sess_bucket["netPnlUsd"]) + pnl, 2)

        for tag in _extract_mistake_tags(entry):
            if tag in POSITIVE_EXECUTION_TAGS:
                continue
            m = mistake_stats.setdefault(tag, {"count": 0, "totalLossUsd": 0.0})
            m["count"] += 1
            m["totalLossUsd"] += max(0.0, -pnl)

    win_rate_pct = round((wins / total_trades) * 100.0, 1) if total_trades > 0 else 0.0
    profit_factor = round(gross_profit / gross_loss, 2) if gross_loss > 0.0 else None
    avg_win_usd = round(win_pnl / wins, 2) if wins > 0 else 0.0
    avg_loss_usd = round(loss_pnl / losses, 2) if losses > 0 else 0.0

    top_mistakes: list[dict[str, Any]] = [
        {
            "tag": tag,
            "count": int(stat["count"]),
            "totalLossUsd": round(float(stat["totalLossUsd"]), 2),
            "fixRecommendation": recommendations.get(
                tag,
                "Review recent losing setup conditions and require stronger M5/M15 confluence.",
            ),
        }
        for tag, stat in mistake_stats.items()
    ]
    top_mistakes.sort(key=lambda item: (-item["count"], -item["totalLossUsd"], item["tag"]))
    top_mistakes = top_mistakes[:5]

    improvement_actions: list[str] = []
    for item in top_mistakes[:3]:
        improvement_actions.append(str(item["fixRecommendation"]))

    if len(improvement_actions) < 3:
        weak_sessions = sorted(
            (
                (sess, st)
                for sess, st in by_session.items()
                if st["losses"] >= 2 and st["netPnlUsd"] < 0.0
            ),
            key=lambda kv: kv[1]["netPnlUsd"],
        )
        for sess, st in weak_sessions:
            if len(improvement_actions) >= 3:
                break
            improvement_actions.append(
                f"Be extra selective during {sess} session "
                f"({st['wins']}W/{st['losses']}L, net ${st['netPnlUsd']:+.2f}); "
                "wait for clear displacement before entering."
            )

    if len(improvement_actions) < 3:
        weak_strats = sorted(
            (
                (strat, st)
                for strat, st in by_strategy.items()
                if st["losses"] >= 2 and st["netPnlUsd"] < 0.0
            ),
            key=lambda kv: kv[1]["netPnlUsd"],
        )
        for strat, st in weak_strats:
            if len(improvement_actions) >= 3:
                break
            improvement_actions.append(
                f"Tighten confirmation on {strat} setups "
                f"({st['wins']}W/{st['losses']}L, net ${st['netPnlUsd']:+.2f})."
            )

    if not improvement_actions and total_trades > 0:
        improvement_actions.append(
            "Execution is clean so far; continue respecting RVOL, liquidity pools, "
            "and early BE+/SL+ profit protection."
        )

    return {
        "totalTrades": total_trades,
        "wins": wins,
        "losses": losses,
        "breakevens": breakevens,
        "winRatePct": win_rate_pct,
        "netPnlUsd": round(net_pnl, 2),
        "grossProfitUsd": round(gross_profit, 2),
        "grossLossUsd": round(gross_loss, 2),
        "profitFactor": profit_factor,
        "avgWinUsd": avg_win_usd,
        "avgLossUsd": avg_loss_usd,
        "byStrategy": by_strategy,
        "bySession": by_session,
        "topMistakes": top_mistakes,
        "improvementActions": improvement_actions[:3],
    }
