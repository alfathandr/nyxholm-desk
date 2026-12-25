"""Backtest report metrics: PnL, winrate, profit factor, expectancy (R), drawdown, breakdowns.

Trade rows are per close slice (partials included). Win/loss statistics aggregate slices by
``groupId`` so one split position counts as one trade.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from app.backtest.bars import SESSION_NAMES


def aggregate_positions(trades: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[str, dict[str, Any]] = {}
    for t in trades:
        g = groups.get(t["groupId"])
        if g is None:
            g = groups[t["groupId"]] = {
                "groupId": t["groupId"],
                "side": t["side"],
                "session": t.get("session"),
                "openTs": t["openTs"],
                "closeTs": t["closeTs"],
                "netPnl": 0.0,
                "riskAmount": 0.0,
                "exitReasons": [],
            }
        g["netPnl"] += float(t["netPnl"])
        g["riskAmount"] += float(t.get("riskAmount") or 0.0)
        g["closeTs"] = max(g["closeTs"], t["closeTs"])
        g["exitReasons"].append(t["exitReason"])
    out = list(groups.values())
    for g in out:
        g["rMultiple"] = g["netPnl"] / g["riskAmount"] if g["riskAmount"] > 0 else None
    return out


def max_drawdown(
    curve: Sequence[tuple[int, float]] | Sequence[Sequence[float]],
) -> dict[str, float]:
    peak = None
    dd_nom = 0.0
    dd_pct = 0.0
    for point in curve:
        eq = float(point[1])
        if peak is None or eq > peak:
            peak = eq
        dd = peak - eq
        if dd > dd_nom:
            dd_nom = dd
        if peak > 0 and dd / peak * 100.0 > dd_pct:
            dd_pct = dd / peak * 100.0
    return {"maxDrawdown": round(dd_nom, 6), "maxDrawdownPct": round(dd_pct, 4)}


def _stats(positions: Sequence[dict[str, Any]]) -> dict[str, Any]:
    n = len(positions)
    wins = [p["netPnl"] for p in positions if p["netPnl"] > 0]
    losses = [p["netPnl"] for p in positions if p["netPnl"] < 0]
    gross_win = sum(wins)
    gross_loss = -sum(losses)
    rs = [p["rMultiple"] for p in positions if p["rMultiple"] is not None]
    return {
        "trades": n,
        "wins": len(wins),
        "losses": len(losses),
        "netPnl": round(sum(p["netPnl"] for p in positions), 6),
        "winrate": round(len(wins) / n * 100.0, 4) if n else 0.0,
        "profitFactor": (
            round(gross_win / gross_loss, 4)
            if gross_loss > 0
            else (None if gross_win == 0 else "inf")
        ),
        "expectancyR": round(sum(rs) / len(rs), 4) if rs else None,
        "avgWin": round(gross_win / len(wins), 6) if wins else 0.0,
        "avgLoss": round(-gross_loss / len(losses), 6) if losses else 0.0,
    }


def compute_report(
    trades: Sequence[dict[str, Any]],
    equity_curve: Sequence[Any],
    *,
    initial_balance: float,
) -> dict[str, Any]:
    positions = aggregate_positions(trades)
    summary = _stats(positions)
    summary.update(max_drawdown([(0, initial_balance), *equity_curve]))
    summary["initialBalance"] = initial_balance
    summary["finalBalance"] = round(initial_balance + sum(float(t["netPnl"]) for t in trades), 6)
    summary["returnPct"] = round(
        (summary["finalBalance"] - initial_balance) / initial_balance * 100.0, 4
    )
    summary["commission"] = round(sum(float(t.get("commission") or 0) for t in trades), 6)
    summary["swap"] = round(sum(float(t.get("swap") or 0) for t in trades), 6)
    reasons: dict[str, int] = {}
    for t in trades:
        reasons[t["exitReason"]] = reasons.get(t["exitReason"], 0) + 1
    summary["exitReasons"] = reasons
    summary["bySession"] = {
        s: _stats([p for p in positions if p["session"] == s]) for s in SESSION_NAMES
    }
    summary["byDirection"] = {
        side: _stats([p for p in positions if p["side"] == side]) for side in ("buy", "sell")
    }
    return summary


COMPARE_KEYS = (
    "trades",
    "netPnl",
    "winrate",
    "profitFactor",
    "expectancyR",
    "maxDrawdown",
    "maxDrawdownPct",
    "returnPct",
    "commission",
)


def compare_summaries(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    rows: dict[str, Any] = {}
    for key in COMPARE_KEYS:
        va, vb = a.get(key), b.get(key)
        delta = (
            round(float(vb) - float(va), 6)
            if isinstance(va, int | float) and isinstance(vb, int | float)
            else None
        )
        rows[key] = {"a": va, "b": vb, "delta": delta}
    better = 0
    for key, sign in (("netPnl", 1), ("expectancyR", 1), ("maxDrawdownPct", -1)):
        d = rows[key]["delta"]
        if d:
            better += sign * (1 if d > 0 else -1)
    return {"metrics": rows, "winner": "b" if better > 0 else ("a" if better < 0 else "tie")}
