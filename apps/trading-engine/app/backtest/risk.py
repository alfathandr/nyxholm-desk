"""Backtest-only Hard Risk Guard, ratchet curve and WIB session filter.

Everything here is isolated state: it never reads the live daily loss, live cooldowns or the
live risk guard. One ``BacktestRiskGuard`` exists per run.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal

from app.backtest.bars import SESSION_NAMES, wib_day, wib_session
from app.risk.ratchet import curve_lock
from app.risk.sizing import floor_volume

RiskMode = Literal["fixed", "percent"]


@dataclass(slots=True)
class RatchetConfig:
    """SL ratchet curve in R units (core math shared with ``app.risk.ratchet.curve_lock``).

    * breathing: no SL change while the peak excursion is below ``breathing_r``.
    * tick steps: once ``peak >= step_peak`` the SL locks ``lock`` R (highest reached wins).
    * big runner: above ``big_runner_r`` the lock trails at ``peak - runner_trail_r``.
    The SL only ever moves in the trade's favour.
    """

    enabled: bool = False
    breathing_r: float = 1.0
    steps: list[tuple[float, float]] = field(
        default_factory=lambda: [(1.0, 0.1), (1.5, 0.5), (2.0, 1.0), (2.5, 1.5)]
    )
    big_runner_r: float = 3.0
    runner_trail_r: float = 1.0

    def lock_for(self, peak_r: float) -> float | None:
        if not self.enabled:
            return None
        return curve_lock(
            peak_r,
            self.steps,
            breathing=self.breathing_r,
            extend_beyond_last=False,
            big_runner_at=self.big_runner_r,
            runner_trail=self.runner_trail_r,
        )


@dataclass(slots=True)
class RiskConfig:
    mode: RiskMode = "percent"
    fixed_amount: float = 10.0  # account currency per trade when mode == "fixed"
    risk_pct: float = 1.0  # % of equity when mode == "percent"
    max_risk_per_trade: float | None = None  # hard cap in account currency
    max_risk_positions: int = 1  # positions whose SL is still behind entry
    max_total_positions: int = 3
    daily_loss_limit: float | None = None  # account currency, WIB trading day
    sessions: Sequence[str] = SESSION_NAMES  # allowed WIB sessions for new entries


@dataclass(slots=True)
class SizingResult:
    volume: float
    risk_amount: float
    reason: str | None = None


class BacktestRiskGuard:
    def __init__(self, cfg: RiskConfig) -> None:
        self.cfg = cfg
        self.realized_by_day: dict[int, float] = {}
        self.blocked: dict[str, int] = {}

    def record_close(self, close_ts: int, net: float) -> None:
        day = wib_day(close_ts)
        self.realized_by_day[day] = self.realized_by_day.get(day, 0.0) + net

    def _block(self, reason: str) -> str:
        self.blocked[reason] = self.blocked.get(reason, 0) + 1
        return reason

    def entry_block_reason(
        self, t: int, *, open_groups: int, risk_groups: int, floating_today: float = 0.0
    ) -> str | None:
        if wib_session(t) not in self.cfg.sessions:
            return self._block("session_filter")
        if open_groups >= self.cfg.max_total_positions:
            return self._block("max_total_positions")
        if risk_groups >= self.cfg.max_risk_positions:
            return self._block("max_risk_positions")
        if self.cfg.daily_loss_limit is not None:
            today = self.realized_by_day.get(wib_day(t), 0.0) + min(0.0, floating_today)
            if today <= -abs(self.cfg.daily_loss_limit):
                return self._block("daily_loss_limit")
        return None

    def size(
        self,
        *,
        equity: float,
        sl_distance: float,
        value_per_price_per_lot: float,
        min_lot: float,
        lot_step: float,
        max_lot: float,
    ) -> SizingResult:
        if sl_distance <= 0 or value_per_price_per_lot <= 0:
            return SizingResult(0.0, 0.0, self._block("invalid_sl_distance"))
        budget = (
            self.cfg.fixed_amount
            if self.cfg.mode == "fixed"
            else max(0.0, equity) * self.cfg.risk_pct / 100.0
        )
        if self.cfg.max_risk_per_trade is not None:
            budget = min(budget, self.cfg.max_risk_per_trade)
        per_lot = sl_distance * value_per_price_per_lot
        raw = budget / per_lot
        vol = floor_volume(raw, lot_step, max_lot)
        if vol < min_lot - 1e-12:
            # Never round up to min lot: that would exceed the risk budget.
            return SizingResult(0.0, min_lot * per_lot, self._block("risk_below_min_lot"))
        return SizingResult(vol, vol * per_lot)
