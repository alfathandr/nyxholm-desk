"""What a test result is worth: trading costs, two periods, and the same bot's live trades.

Everything here reads. Nothing is guessed: a cost nobody measured is reported as missing.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from statistics import fmean, median, stdev
from typing import TYPE_CHECKING, Any

from app.pybots.insights import MIN_SAMPLE_DEFAULT, wilson
from app.strategies.runtime_vars import fallback_roundtrip_commission_usd, resolve_profile_key
from app.timeutil import parse_ts

if TYPE_CHECKING:
    from app.pybots.orchestrator import PyBotsEngine

MIN_SLIPPAGE_SAMPLE = 5  # stops that filled at the broker, before their slippage is used
SLIPPAGE_ROWS = 200
FIRST_SHARE = 0.7  # the older part of the range, the one settings are usually tuned on
ROLLOVER_HOUR_UTC = 21  # the earlier of the two hours a broker day ends at (summer time)


@dataclass(frozen=True)
class Costs:
    """Costs on top of the spread, which the entry price already carries."""

    commission_per_lot: float = 0.0  # USD, open and close together
    commission_source: str | None = None  # "live" | "fallback"
    stop_slippage: float = 0.0  # price distance, always against the trade
    slippage_sample: int = 0

    def commission(self, volume: float) -> float:
        return self.commission_per_lot * volume

    def view(self) -> dict[str, Any]:
        measured = self.slippage_sample >= MIN_SLIPPAGE_SAMPLE
        return {
            "commissionPerLotUsd": round(self.commission_per_lot, 4),
            "commissionSource": self.commission_source,
            "stopSlippage": round(self.stop_slippage, 6) if measured else None,
            "slippageSample": self.slippage_sample,
            "slippageMinSample": MIN_SLIPPAGE_SAMPLE,
        }


def measure_costs(eng: PyBotsEngine, inst: str) -> Costs:
    """Commission from the broker's conditions, slippage from this account's own stopped trades."""
    rt = eng._rt  # noqa: SLF001
    spec = rt.broker_spec(inst)
    live = getattr(spec, "commission_roundtrip", None)
    rate = float(rt.account_rate() or 1)
    if live is not None:  # Money: in the currency of the account
        per_lot, source = float(live) / rate, "live"
    else:
        symbol = spec.instrument if spec is not None else inst
        key = resolve_profile_key(eng._account_profile(), symbol, "USD")  # noqa: SLF001
        per_lot, source = float(fallback_roundtrip_commission_usd(key, symbol)), "fallback"
    with eng.store._store.connect() as conn:  # noqa: SLF001
        rows = conn.execute(
            "SELECT exit_slippage_price FROM python_bot_positions WHERE status = 'closed' "
            "AND account_key = ? AND instrument = ? AND exit_planned_kind = 'sl' "
            "AND exit_slippage_price IS NOT NULL ORDER BY closed_at DESC LIMIT ?",
            (eng.bridge.account_key("live"), inst, SLIPPAGE_ROWS),
        ).fetchall()
    slips = [float(r["exit_slippage_price"]) for r in rows]
    slip = max(0.0, median(slips)) if len(slips) >= MIN_SLIPPAGE_SAMPLE else 0.0
    return Costs(per_lot, source, slip, len(slips))


def cost_in_price(costs: Costs, cs: float) -> Callable[[bool], float]:
    """Costs of one trade as a price distance; ``stopped`` adds the slippage of a stop."""
    fees = costs.commission_per_lot / cs if cs > 0 else 0.0
    return lambda stopped: fees + (costs.stop_slippage if stopped else 0.0)


def crosses_rollover(opened_at: str, closed_at: str) -> bool:
    """Held past the end of a broker day, when a swap may have been charged."""
    start, end = parse_ts(opened_at), parse_ts(closed_at)
    if start is None or end is None:
        return False
    cut = start.replace(hour=ROLLOVER_HOUR_UTC, minute=0, second=0, microsecond=0)
    if cut <= start:
        cut += timedelta(days=1)
    return end >= cut


def stats(rs: Sequence[float], min_sample: int = MIN_SAMPLE_DEFAULT) -> dict[str, Any]:
    """One line of a report, in R: 1R is what the Stop Loss would have cost."""
    n = len(rs)
    wins, losses = [r for r in rs if r > 0], [r for r in rs if r < 0]
    return {
        "trades": n,
        "wins": len(wins),
        "losses": len(losses),
        "winRate": round(len(wins) / n, 4) if n else None,
        "winRateCI95": wilson(len(wins), n),
        "expectancyR": round(fmean(rs), 4) if n else None,
        "netR": round(sum(rs), 3),
        "profitFactor": round(sum(wins) / abs(sum(losses)), 4) if wins and losses else None,
        "sufficientSample": n >= min_sample,
        "minSample": min_sample,
    }


def periods(trades: Sequence[dict[str, Any]], since: datetime, until: datetime) -> dict[str, Any]:
    """The same rules on the older and on the newer part. A setting that only fits the past it was
    tuned on earns in the first and not in the second."""
    cut = since + (until - since) * FIRST_SHARE
    first, second = [], []
    for t in trades:
        opened = parse_ts(t["openedAt"])
        (first if opened is not None and opened < cut else second).append(float(t["rMultiple"]))
    a, b = stats(first), stats(second)
    return {"splitAt": cut.isoformat(), "first": a, "second": b, "verdict": _two_parts(a, b)}


def _two_parts(a: dict[str, Any], b: dict[str, Any]) -> str:
    if not (a["sufficientSample"] and b["sufficientSample"]):
        return "few_trades"
    good_a, good_b = a["expectancyR"] > 0, b["expectancyR"] > 0
    if good_a and good_b:
        return "both_positive"
    if good_a:
        return "only_first"
    return "only_second" if good_b else "both_negative"


def live_results(
    eng: PyBotsEngine, bot: str, inst: str, since: str, revision: int | None
) -> tuple[list[float], int]:
    """R of the bot's own closed trades on this account, after costs, and how many of them ran on
    another revision of the settings than the tested one."""
    with eng.store._store.connect() as conn:  # noqa: SLF001
        rows = conn.execute(
            "SELECT open_price, initial_sl, initial_volume, contract_size, net_pnl_usd, "
            "config_revision "
            "FROM python_bot_positions WHERE status = 'closed' AND account_key = ? "
            "AND bot_id = ? AND instrument = ? AND opened_at >= ? AND net_pnl_usd IS NOT NULL",
            (eng.bridge.account_key("live"), bot, inst, since),
        ).fetchall()
    out, other = [], 0
    for r in rows:
        if r["open_price"] is None or r["initial_sl"] is None:
            continue
        risk = abs(float(r["open_price"]) - float(r["initial_sl"])) * float(r["initial_volume"])
        risk *= float(r["contract_size"] or 1.0)
        if risk > 0:
            out.append(float(r["net_pnl_usd"]) / risk)
            other += r["config_revision"] != revision
    return out, other


def compare_live(tested: Sequence[float], live: Sequence[float]) -> dict[str, Any]:
    """Whether the live average is further from the tested one than chance explains (two standard
    errors of the difference)."""
    a, b = stats(tested), stats(live)
    verdict = "few_trades"
    if a["sufficientSample"] and b["sufficientSample"]:
        error = math.sqrt(stdev(tested) ** 2 / len(tested) + stdev(live) ** 2 / len(live))
        gap = fmean(live) - fmean(tested)
        verdict = "in_line" if abs(gap) <= 2 * error else "below" if gap < 0 else "above"
    return {"tested": a, "live": b, "verdict": verdict}
