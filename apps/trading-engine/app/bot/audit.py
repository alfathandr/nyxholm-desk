"""AI Autopilot & Trading Journal audit analytics and CSV/JSON export builder."""

from __future__ import annotations

import csv
import io
import json
import math
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from app.bot.journal import POSITIVE_EXECUTION_TAGS
from app.ledger import lifecycle
from app.ledger.origins import ORIGIN_AI, ORIGIN_EXTERNAL, ai_autopilot_only

if TYPE_CHECKING:
    from app.ledger.store import TradingStore


def _safe_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(str(val).strip())
        return num if math.isfinite(num) else None
    except (ValueError, TypeError):
        return None


def _parse_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _infer_engine(
    engine_type: str | None,
    provider_label: str | None,
    entry_source: str | None = None,
) -> str:
    et = (engine_type or "").strip().lower()
    if et:
        return et
    pl = (provider_label or "").strip().lower()
    if pl.startswith("hermes"):
        return "hermes"
    if pl.startswith("cli"):
        return "cli"
    if pl == "system":
        return "system"
    if pl == "python armed executor":
        return "armed_plan"
    if pl == "error":
        return "error"
    src = (entry_source or "").strip().lower()
    if src in ("manual", "external", "broker", "armed_plan"):
        return src
    return "unknown"


def _infer_model(
    model_name: str | None,
    engine: str,
    provider_label: str | None = None,
) -> str:
    mn = (model_name or "").strip()
    if mn:
        return mn
    pl = (provider_label or "").strip()
    if pl.lower().startswith("hermes:") and "(" in pl and pl.endswith(")"):
        inner = pl.rsplit("(", 1)[-1].rstrip(")").strip()
        if inner:
            return inner
    if pl.lower().startswith("cli:"):
        before_at = pl[4:].split("@", 1)[0].strip()
        if "(" in before_at and before_at.endswith(")"):
            inner = before_at.rsplit("(", 1)[-1].rstrip(")").strip()
            if inner:
                return inner
        if before_at:
            return before_at
    if engine in ("manual", "external", "broker", "armed_plan", "system", "unknown"):
        return engine
    return f"{engine}:default"


def _compute_group_metrics(
    *,
    session_ids: set[str],
    cycles: Sequence[Mapping[str, Any]],
    trades: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    cycles_count = len(cycles)
    error_count = sum(1 for c in cycles if str(c.get("status") or "") == "error")
    error_rate_pct = round((error_count / cycles_count) * 100.0, 1) if cycles_count > 0 else 0.0
    latencies = [
        int(c["latencyMs"])
        for c in cycles
        if c.get("latencyMs") is not None and not isinstance(c.get("latencyMs"), bool)
    ]
    avg_latency_ms = round(sum(latencies) / len(latencies), 1) if latencies else None

    total_trades = len(trades)
    wins = 0
    losses = 0
    breakevens = 0
    net_pnl = 0.0
    gross_profit = 0.0
    gross_loss = 0.0
    win_pnl = 0.0
    loss_pnl = 0.0
    mistake_counts: dict[str, dict[str, float]] = {}

    for t in trades:
        pnl = _safe_float(t.get("pnlUsd")) or 0.0
        net_pnl += pnl
        if pnl >= 0.0:
            gross_profit += pnl
        else:
            gross_loss += abs(pnl)
        outcome = str(t.get("outcome") or "").lower()
        if outcome not in ("win", "loss", "breakeven"):
            outcome = "win" if pnl > 0.05 else ("loss" if pnl < -0.05 else "breakeven")
        if outcome == "win":
            wins += 1
            win_pnl += max(0.0, pnl)
        elif outcome == "loss":
            losses += 1
            loss_pnl += max(0.0, -pnl)
        else:
            breakevens += 1

        tags = t.get("mistakeTags") or []
        if isinstance(tags, list):
            for raw_tag in tags:
                tag = str(raw_tag).strip()
                if not tag or tag in POSITIVE_EXECUTION_TAGS:
                    continue
                stat = mistake_counts.setdefault(tag, {"count": 0.0, "loss": 0.0})
                stat["count"] += 1.0
                stat["loss"] += max(0.0, -pnl)

    win_rate_pct = round((wins / total_trades) * 100.0, 1) if total_trades > 0 else 0.0
    profit_factor = round(gross_profit / gross_loss, 2) if gross_loss > 0.0 else None
    avg_win_usd = round(win_pnl / wins, 2) if wins > 0 else 0.0
    avg_loss_usd = round(loss_pnl / losses, 2) if losses > 0 else 0.0
    expectancy_usd = round(net_pnl / total_trades, 2) if total_trades > 0 else 0.0

    epoch_min = datetime.min.replace(tzinfo=UTC)
    first_dt = _parse_dt(trades[0].get("closedAt")) if trades else None
    last_dt = _parse_dt(trades[-1].get("closedAt")) if trades else None
    desc_tie = bool(first_dt and last_dt and first_dt > last_dt)
    ordered_trades = sorted(
        enumerate(trades),
        key=lambda item: (
            _parse_dt(item[1].get("closedAt")) or _parse_dt(item[1].get("openedAt")) or epoch_min,
            _parse_dt(item[1].get("openedAt")) or epoch_min,
            -item[0] if desc_tie else item[0],
        ),
    )
    cum_pnl = 0.0
    peak_pnl = 0.0
    max_drawdown = 0.0
    for _, t in ordered_trades:
        cum_pnl += _safe_float(t.get("pnlUsd")) or 0.0
        if cum_pnl > peak_pnl:
            peak_pnl = cum_pnl
        dd = peak_pnl - cum_pnl
        if dd > max_drawdown:
            max_drawdown = dd

    top_mistake: str | None = None
    if mistake_counts:
        top_mistake = min(
            mistake_counts.items(),
            key=lambda kv: (-kv[1]["count"], -kv[1]["loss"], kv[0]),
        )[0]

    return {
        "sessions": len(session_ids),
        "cycles": cycles_count,
        "errorCount": error_count,
        "errorRatePct": error_rate_pct,
        "avgLatencyMs": avg_latency_ms,
        "trades": total_trades,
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
        "expectancyUsd": expectancy_usd,
        "maxDrawdownUsd": round(max_drawdown, 2),
        "topMistake": top_mistake,
    }


def _filter_trades_by_origin(
    trades: list[dict[str, Any]], origins: Mapping[str, str], flt: str
) -> list[dict[str, Any]]:
    """Tag each trade with its origin and keep the ones matching ``flt``."""
    ai_ids = {id(t) for t in ai_autopilot_only(trades, origins)}
    out: list[dict[str, Any]] = []
    for t in trades:
        pid = t.get("positionId")
        if id(t) in ai_ids:
            org = ORIGIN_AI
        else:
            org = origins.get(str(pid), ORIGIN_EXTERNAL) if pid else ORIGIN_EXTERNAL
        t["origin"] = org
        if flt == "all" or (org == ORIGIN_AI) == (flt == "ai"):
            out.append(t)
    return out


def build_audit_report(
    store: TradingStore,
    *,
    mode: str | None = None,
    session_id: str | None = None,
    engine_type: str | None = None,
    model_name: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    limit: int = 300,
    origin: str = "all",
    origins: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Build full AI audit report (sessions, byEngine, byModel leaderboard, trades, cycles).

    ``origin`` (``all`` | ``ai`` | ``manual``) filters the trades and every trade metric; each
    trade row carries its ``origin`` (registry, else ``entrySource``). Cycles and sessions are
    AI-only by nature and stay unfiltered.
    """
    safe_limit = max(1, min(int(limit), 2000))
    sessions_raw = store.list_autopilot_sessions(
        mode=mode,
        session_id=session_id,
        engine_type=engine_type,
        model_name=model_name,
        date_from=date_from,
        date_to=date_to,
        limit=max(safe_limit, 200),
    )
    cycles_raw = store.query_audit_cycles(
        mode=mode,
        session_id=session_id,
        engine_type=engine_type,
        model_name=model_name,
        date_from=date_from,
        date_to=date_to,
        limit=safe_limit,
    )
    trades_raw = store.query_audit_trades(
        mode=mode,
        session_id=session_id,
        engine_type=engine_type,
        model_name=model_name,
        date_from=date_from,
        date_to=date_to,
        limit=safe_limit,
    )
    available_models, available_engines = store.list_audit_filter_options(mode=mode)
    trades_raw = _filter_trades_by_origin(trades_raw, origins or {}, origin)

    ai_cycles = (
        list(cycles_raw)
        if engine_type == "system"
        else [
            c
            for c in cycles_raw
            if _infer_engine(c.get("engineType"), c.get("providerLabel")) != "system"
        ]
    )

    overall_metrics = _compute_group_metrics(
        session_ids={s["id"] for s in sessions_raw},
        cycles=ai_cycles,
        trades=trades_raw,
    )
    overall = {
        "sessionsCount": len(sessions_raw),
        "cyclesCount": overall_metrics["cycles"],
        "errorCount": overall_metrics["errorCount"],
        "errorRatePct": overall_metrics["errorRatePct"],
        "avgLatencyMs": overall_metrics["avgLatencyMs"],
        "totalTrades": overall_metrics["trades"],
        "wins": overall_metrics["wins"],
        "losses": overall_metrics["losses"],
        "breakevens": overall_metrics["breakevens"],
        "winRatePct": overall_metrics["winRatePct"],
        "netPnlUsd": overall_metrics["netPnlUsd"],
        "grossProfitUsd": overall_metrics["grossProfitUsd"],
        "grossLossUsd": overall_metrics["grossLossUsd"],
        "profitFactor": overall_metrics["profitFactor"],
        "avgWinUsd": overall_metrics["avgWinUsd"],
        "avgLossUsd": overall_metrics["avgLossUsd"],
        "expectancyUsd": overall_metrics["expectancyUsd"],
        "maxDrawdownUsd": overall_metrics["maxDrawdownUsd"],
    }

    # Group by engineType and (modelName, engineType)
    eng_buckets: dict[str, dict[str, Any]] = {}
    mod_buckets: dict[tuple[str, str], dict[str, Any]] = {}

    def _eng_bucket(eng: str) -> dict[str, Any]:
        return eng_buckets.setdefault(
            eng, {"sessions": set(), "cycles": [], "trades": []}
        )

    def _mod_bucket(model: str, eng: str) -> dict[str, Any]:
        return mod_buckets.setdefault(
            (model, eng), {"sessions": set(), "cycles": [], "trades": []}
        )

    for s in sessions_raw:
        eng = _infer_engine(s.get("engineType"), s.get("providerLabel"))
        if eng == "unknown" and not s.get("modelName"):
            continue
        _eng_bucket(eng)["sessions"].add(s["id"])
        model = _infer_model(s.get("modelName"), eng, s.get("providerLabel"))
        _mod_bucket(model, eng)["sessions"].add(s["id"])

    for c in ai_cycles:
        eng = _infer_engine(c.get("engineType"), c.get("providerLabel"))
        eb = _eng_bucket(eng)
        eb["cycles"].append(c)
        if c.get("sessionId"):
            eb["sessions"].add(str(c["sessionId"]))
        model = _infer_model(c.get("modelName"), eng, c.get("providerLabel"))
        mb = _mod_bucket(model, eng)
        mb["cycles"].append(c)
        if c.get("sessionId"):
            mb["sessions"].add(str(c["sessionId"]))

    for t in trades_raw:
        eng = _infer_engine(
            t.get("engineType"), t.get("providerLabel"), entry_source=t.get("entrySource")
        )
        eb = _eng_bucket(eng)
        eb["trades"].append(t)
        if t.get("sessionId"):
            eb["sessions"].add(str(t["sessionId"]))
        model = _infer_model(t.get("modelName"), eng, t.get("providerLabel"))
        mb = _mod_bucket(model, eng)
        mb["trades"].append(t)
        if t.get("sessionId"):
            mb["sessions"].add(str(t["sessionId"]))

    by_engine: list[dict[str, Any]] = []
    for eng, bucket in eng_buckets.items():
        stats = _compute_group_metrics(
            session_ids=bucket["sessions"],
            cycles=bucket["cycles"],
            trades=bucket["trades"],
        )
        by_engine.append(
            {
                "engineType": eng,
                "sessions": stats["sessions"],
                "cycles": stats["cycles"],
                "errorCount": stats["errorCount"],
                "errorRatePct": stats["errorRatePct"],
                "avgLatencyMs": stats["avgLatencyMs"],
                "trades": stats["trades"],
                "wins": stats["wins"],
                "losses": stats["losses"],
                "breakevens": stats["breakevens"],
                "winRatePct": stats["winRatePct"],
                "netPnlUsd": stats["netPnlUsd"],
                "grossProfitUsd": stats["grossProfitUsd"],
                "grossLossUsd": stats["grossLossUsd"],
                "profitFactor": stats["profitFactor"],
                "avgWinUsd": stats["avgWinUsd"],
                "avgLossUsd": stats["avgLossUsd"],
                "expectancyUsd": stats["expectancyUsd"],
                "maxDrawdownUsd": stats["maxDrawdownUsd"],
                "topMistake": stats["topMistake"],
            }
        )
    by_engine.sort(key=lambda item: (-item["netPnlUsd"], -item["trades"], item["engineType"]))

    model_usage = {}
    for usage in store.list_autopilot_model_token_usage(
        mode=mode, session_id=session_id, date_from=date_from, date_to=date_to,
    ):
        eng, model = usage.pop("engineType"), usage.pop("modelName")
        if (engine_type and eng != engine_type) or (model_name and model != model_name):
            continue
        model_usage[model, eng] = usage
        _mod_bucket(model, eng)

    by_model: list[dict[str, Any]] = []
    for (model, eng), bucket in mod_buckets.items():
        stats = _compute_group_metrics(
            session_ids=bucket["sessions"],
            cycles=bucket["cycles"],
            trades=bucket["trades"],
        )
        by_model.append(
            {
                "modelName": model,
                "engineType": eng,
                "tokenUsage": model_usage.get((model, eng)),
                "sessions": stats["sessions"],
                "cycles": stats["cycles"],
                "errorCount": stats["errorCount"],
                "errorRatePct": stats["errorRatePct"],
                "avgLatencyMs": stats["avgLatencyMs"],
                "trades": stats["trades"],
                "wins": stats["wins"],
                "losses": stats["losses"],
                "breakevens": stats["breakevens"],
                "winRatePct": stats["winRatePct"],
                "netPnlUsd": stats["netPnlUsd"],
                "grossProfitUsd": stats["grossProfitUsd"],
                "grossLossUsd": stats["grossLossUsd"],
                "profitFactor": stats["profitFactor"],
                "avgWinUsd": stats["avgWinUsd"],
                "avgLossUsd": stats["avgLossUsd"],
                "expectancyUsd": stats["expectancyUsd"],
                "maxDrawdownUsd": stats["maxDrawdownUsd"],
                "topMistake": stats["topMistake"],
            }
        )
    by_model.sort(
        key=lambda item: (
            -item["netPnlUsd"],
            -item["winRatePct"],
            -item["trades"],
            item["modelName"],
        )
    )

    now_dt = datetime.now(UTC)
    enriched_sessions: list[dict[str, Any]] = []
    for s in sessions_raw:
        sid = str(s["id"])
        s_cycles = [c for c in ai_cycles if c.get("sessionId") == sid]
        s_trades = [t for t in trades_raw if t.get("sessionId") == sid]
        start_dt = _parse_dt(s.get("startedAt"))
        end_dt = _parse_dt(s.get("endedAt")) or (now_dt if s.get("status") == "active" else None)
        duration_sec: float | None = None
        if start_dt is not None and end_dt is not None:
            duration_sec = round(max(0.0, (end_dt - start_dt).total_seconds()), 1)
        s_latencies = [
            int(c["latencyMs"])
            for c in s_cycles
            if c.get("latencyMs") is not None and not isinstance(c.get("latencyMs"), bool)
        ]
        s_wins = sum(1 for t in s_trades if str(t.get("outcome") or "") == "win")
        s_losses = sum(1 for t in s_trades if str(t.get("outcome") or "") == "loss")
        s_net = round(sum((_safe_float(t.get("pnlUsd")) or 0.0) for t in s_trades), 2)
        enriched_sessions.append(
            {
                **s,
                "durationSec": duration_sec,
                "cyclesCount": len(s_cycles),
                "actionsCount": sum(len(c.get("actions") or []) for c in s_cycles),
                "errorCount": sum(1 for c in s_cycles if str(c.get("status") or "") == "error"),
                "avgLatencyMs": (
                    round(sum(s_latencies) / len(s_latencies), 1) if s_latencies else None
                ),
                "tradesCount": len(s_trades),
                "wins": s_wins,
                "losses": s_losses,
                "netPnlUsd": s_net,
            }
        )

    return {
        "filters": {
            "mode": mode,
            "sessionId": session_id,
            "engineType": engine_type,
            "modelName": model_name,
            "from": date_from,
            "to": date_to,
            "limit": safe_limit,
            "origin": origin,
            "availableModels": available_models,
            "availableEngines": available_engines,
        },
        "overall": overall,
        "byEngine": by_engine,
        "byModel": by_model,
        "sessions": enriched_sessions,
        "trades": trades_raw,
        "cycles": cycles_raw,
        "tradeLifecycle": lifecycle.query(
            store,
            mode=mode,
            session_id=session_id,
            engine_type=engine_type,
            model_name=model_name,
            date_from=date_from,
            date_to=date_to,
            limit=safe_limit,
        ),
    }


def format_audit_csv(report: dict[str, Any], scope: str = "trades") -> str:
    """Serialize either trades or cycles from an audit report into clean RFC 4180 CSV."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")

    if scope == "cycles":
        writer.writerow(
            [
                "id",
                "cycleNumber",
                "sessionId",
                "mode",
                "engineType",
                "modelName",
                "providerLabel",
                "status",
                "latencyMs",
                "errorCategory",
                "quotaResetAt",
                "retryAt",
                "priceBid",
                "priceAsk",
                "actionsCount",
                "actionsJson",
                "receipts",
                "analysis",
                "createdAt",
            ]
        )
        for c in report.get("cycles") or []:
            actions = c.get("actions") or []
            receipts = c.get("receipts") or []
            writer.writerow(
                [
                    c.get("id") or "",
                    c.get("cycleNumber") if c.get("cycleNumber") is not None else "",
                    c.get("sessionId") or "",
                    c.get("mode") or "",
                    c.get("engineType") or "",
                    c.get("modelName") or "",
                    c.get("providerLabel") or "",
                    c.get("status") or "",
                    c.get("latencyMs") if c.get("latencyMs") is not None else "",
                    c.get("errorCategory") or "",
                    c.get("quotaResetAt") or "",
                    c.get("retryAt") or "",
                    c.get("priceBid") or "",
                    c.get("priceAsk") or "",
                    len(actions),
                    json.dumps(actions, ensure_ascii=False),
                    " | ".join(str(r) for r in receipts),
                    c.get("analysis") or "",
                    c.get("createdAt") or "",
                ]
            )
        return buf.getvalue()

    writer.writerow(
        [
            "id",
            "mode",
            "sessionId",
            "engineType",
            "modelName",
            "providerLabel",
            "cycleLogId",
            "positionId",
            "dealId",
            "instrument",
            "side",
            "volume",
            "entryPrice",
            "exitPrice",
            "stopLoss",
            "takeProfit",
            "pnlUsd",
            "outcome",
            "closeKind",
            "entrySource",
            "strategyTag",
            "planKind",
            "sessionName",
            "m5Trend",
            "rvol",
            "spreadUsd",
            "atr14",
            "maxFavorableUsd",
            "durationSec",
            "mistakeTags",
            "lesson",
            "openedAt",
            "closedAt",
        ]
    )
    for t in report.get("trades") or []:
        tags = t.get("mistakeTags") or []
        writer.writerow(
            [
                t.get("id") or "",
                t.get("mode") or "",
                t.get("sessionId") or "",
                t.get("engineType") or "",
                t.get("modelName") or "",
                t.get("providerLabel") or "",
                t.get("cycleLogId") or "",
                t.get("positionId") or "",
                t.get("dealId") or "",
                t.get("instrument") or "",
                t.get("side") or "",
                t.get("volume") or "",
                t.get("entryPrice") or "",
                t.get("exitPrice") or "",
                t.get("stopLoss") or "",
                t.get("takeProfit") or "",
                t.get("pnlUsd") if t.get("pnlUsd") is not None else "",
                t.get("outcome") or "",
                t.get("closeKind") or "",
                t.get("entrySource") or "",
                t.get("strategyTag") or "",
                t.get("planKind") or "",
                t.get("sessionName") or "",
                t.get("m5Trend") or "",
                t.get("rvol") if t.get("rvol") is not None else "",
                t.get("spreadUsd") if t.get("spreadUsd") is not None else "",
                t.get("atr14") if t.get("atr14") is not None else "",
                t.get("maxFavorableUsd") if t.get("maxFavorableUsd") is not None else "",
                t.get("durationSec") if t.get("durationSec") is not None else "",
                "; ".join(str(tag) for tag in tags),
                t.get("lesson") or "",
                t.get("openedAt") or "",
                t.get("closedAt") or "",
            ]
        )
    return buf.getvalue()
