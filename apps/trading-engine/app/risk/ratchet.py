"""Python Ratchet: one-way SL+ profit lock shared by the live guard and the backtester.

Pure and deterministic: no I/O, no clock, no broker calls. The caller feeds ticks and applies
the returned SL; this module never touches the order book.

Integration API (wired into the live runtime by the orchestrator):

* ``RatchetCurve.for_currency("USD" | "USC")`` / ``RatchetCurve.r_multiple()``: per-profile curve.
  Phase 1 breathing (peak < ``breathing_r`` x initial risk: no BE move on micro profit),
  Phase 2 tick ratchet (``steps`` of (peak, lock); beyond the last step the lock grows at the
  last lock ratio), Phase 3 Big Runner (floating >= ``big_runner_money`` or >= ``big_runner_r``
  R): micro trailing stops, the SL anchors behind confirmed M15/H1 swing levels and never drops
  below the money already locked; full close only on a confirmed reversal signal.
* ``RatchetPosition``: static view of the ticket (side, entry, volume, initial SL, current
  SL/TP, origin, round-trip commission and swap in money).
* ``PositionGuardState``: per-ticket memory (peak floating, current lock, phase, runner floor).
  ``to_dict``/``from_dict`` persist it. Start with ``PositionGuardState.new(ticket)``.
* ``on_tick(state, pos, tick, curve=..., spec=..., ...) -> RatchetDecision``: returns the new
  SL (or ``None``), ``close_position``, the phase, a reason id and Indonesian reason text, and
  the next ``state`` (the input state is never mutated). The SL only moves to lock more
  profit, respects the broker min stop distance and is rounded to the tick in the protective
  direction (buy: up, sell: down, so the money lock is never under-delivered).
* ``validate_tp_release(...)``: coupled TP-release rule; removing/extending TP is rejected
  unless the SL is at least the lock floor for the current peak (``required_sl``).
* ``true_be_price(...)`` and the money/price helpers; ``curve_lock(...)`` is the shared curve
  core that ``app.backtest.risk.RatchetConfig`` delegates to.
* MANUAL positions are a no-op unless ``manual_ratchet_allowed`` is set.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Any, Literal

from app.risk.sizing import ContractSpec, fmt_money, side_dir

Side = Literal["buy", "sell"]
_EPS = 1e-9

DEFAULT_USD_STEPS: tuple[tuple[float, float], ...] = (
    (1.50, 0.50),
    (2.00, 1.00),
    (3.00, 1.90),
    (5.00, 3.25),
)
DEFAULT_R_STEPS: tuple[tuple[float, float], ...] = (
    (1.0, 0.1),
    (1.5, 0.5),
    (2.0, 1.0),
    (2.5, 1.5),
)
CENT_SCALE = 100.0


class RatchetPhase(StrEnum):
    BREATHING = "BREATHING"
    TICK_RATCHET = "TICK_RATCHET"
    BIG_RUNNER = "BIG_RUNNER"

    @property
    def number(self) -> int:
        return {"BREATHING": 1, "TICK_RATCHET": 2, "BIG_RUNNER": 3}[self.value]


def is_manual_origin(origin: str | None) -> bool:
    o = (origin or "").strip().lower()
    return o in {"manual", "user", "web", "owner"} or o.startswith("manual")


# ---------------------------------------------------------------------------------------------
# Price / money helpers
# ---------------------------------------------------------------------------------------------


def money_to_price(money: float, volume: float, spec: ContractSpec) -> float:
    denom = spec.money_per_price(volume)
    if denom <= 0:
        raise ValueError("volume and contract spec must give a positive money-per-price")
    return money / denom


def price_to_money(distance: float, volume: float, spec: ContractSpec) -> float:
    return distance * spec.money_per_price(volume)


def rt_commission_price(rt_commission_money: float, volume: float, spec: ContractSpec) -> float:
    """Round-trip commission for the whole position, expressed as a price distance."""
    return money_to_price(abs(rt_commission_money), volume, spec)


def _decimals(step: float) -> int:
    text = f"{step:.10f}".rstrip("0")
    return len(text.split(".")[1]) if "." in text else 0


def round_to_tick(price: float, tick: float, direction: Literal["up", "down"]) -> float:
    if tick <= 0:
        return price
    units = price / tick
    units = math.ceil(units - _EPS) if direction == "up" else math.floor(units + _EPS)
    return round(units * tick, _decimals(tick))


def round_protective(price: float, side: str, tick: float) -> float:
    """Round an SL+ toward more locked profit (buy up, sell down)."""
    return round_to_tick(price, tick, "up" if side_dir(side) > 0 else "down")


def true_be_price(
    entry: float,
    side: str,
    live_spread: float,
    round_trip_commission_price: float,
    swap_price: float,
    min_buffer: float,
) -> float:
    """entry +/- (spread + RT commission + |swap| + buffer); a fill here nets >= 0."""
    pad = abs(live_spread) + abs(round_trip_commission_price) + abs(swap_price) + abs(min_buffer)
    return entry + side_dir(side) * pad


# ---------------------------------------------------------------------------------------------
# Curve
# ---------------------------------------------------------------------------------------------


def curve_lock(
    peak: float,
    steps: Sequence[tuple[float, float]],
    *,
    breathing: float = 0.0,
    extend_beyond_last: bool = True,
    big_runner_at: float | None = None,
    runner_trail: float | None = None,
) -> float | None:
    """Locked amount for ``peak`` (same unit as ``steps``: money or R). ``None`` = no lock.

    Highest lock of the reached steps wins. Beyond the last step the lock grows linearly at
    the last lock/peak ratio when ``extend_beyond_last``. When ``big_runner_at`` and
    ``runner_trail`` are both set, the lock also trails at ``peak - runner_trail`` above it.
    """
    if peak < breathing - _EPS:
        return None
    lock: float | None = None
    for step_peak, step_lock in steps:
        if peak >= step_peak - _EPS and (lock is None or step_lock > lock):
            lock = step_lock
    if extend_beyond_last and steps:
        last_peak, last_lock = max(steps, key=lambda s: s[0])
        if last_peak > 0 and peak > last_peak:
            ext = peak * (last_lock / last_peak)
            lock = ext if lock is None else max(lock, ext)
    if big_runner_at is not None and runner_trail is not None and peak >= big_runner_at - _EPS:
        trail = peak - runner_trail
        lock = trail if lock is None else max(lock, trail)
    return lock


@dataclass(frozen=True, slots=True)
class RatchetCurve:
    mode: Literal["money", "r"] = "money"
    breathing_r: float = 1.0
    steps: tuple[tuple[float, float], ...] = DEFAULT_USD_STEPS
    extend_beyond_last: bool = True
    big_runner_money: float | None = 10.0
    big_runner_r: float | None = 4.0
    runner_trail: float | None = None  # optional coarse trail in curve units; None = swing only
    swing_buffer_price: float = 0.0  # extra distance behind the swing (spread is always added)
    min_buffer_price: float = 0.0  # true-BE safety buffer
    currency: str = "USD"

    def __post_init__(self) -> None:
        if self.mode not in ("money", "r"):
            raise ValueError("mode must be 'money' or 'r'")
        for peak, lock in self.steps:
            if not 0 <= lock < peak:
                raise ValueError("each ratchet step needs 0 <= lock < peak")

    @classmethod
    def usd_sandbox(cls) -> RatchetCurve:
        return cls()

    @classmethod
    def usc_cent(cls) -> RatchetCurve:
        return cls(
            steps=tuple((p * CENT_SCALE, lk * CENT_SCALE) for p, lk in DEFAULT_USD_STEPS),
            big_runner_money=10.0 * CENT_SCALE,
            currency="USC",
        )

    @classmethod
    def r_multiple(
        cls,
        steps: Sequence[tuple[float, float]] = DEFAULT_R_STEPS,
        *,
        big_runner_r: float = 4.0,
        currency: str = "USD",
    ) -> RatchetCurve:
        return cls(
            mode="r",
            steps=tuple(steps),
            big_runner_money=None,
            big_runner_r=big_runner_r,
            currency=currency,
        )

    @classmethod
    def for_currency(cls, currency: str) -> RatchetCurve:
        return cls.usc_cent() if currency.upper() in ("USC", "USX") else cls.usd_sandbox()

    def money_steps(self, risk_money: float | None) -> tuple[tuple[float, float], ...] | None:
        if self.mode == "money":
            return self.steps
        if risk_money is None or risk_money <= 0:
            return None
        return tuple((p * risk_money, lk * risk_money) for p, lk in self.steps)

    def breathing_money(self, risk_money: float | None) -> float:
        return self.breathing_r * risk_money if risk_money and risk_money > 0 else 0.0

    def is_big_runner(self, floating_money: float, risk_money: float | None) -> bool:
        if self.big_runner_money is not None and floating_money >= self.big_runner_money - _EPS:
            return True
        if self.big_runner_r is not None and risk_money and risk_money > 0:
            return floating_money >= self.big_runner_r * risk_money - _EPS
        return False

    def lock_money_for_peak(self, peak_money: float, risk_money: float | None) -> float | None:
        steps = self.money_steps(risk_money)
        if steps is None:
            return None
        trail = None
        if self.runner_trail is not None:
            trail = (
                self.runner_trail * (risk_money or 0.0) if self.mode == "r" else self.runner_trail
            )
        runner_at = self.big_runner_money
        if self.mode == "r" and self.big_runner_r is not None and risk_money:
            runner_at = self.big_runner_r * risk_money
        return curve_lock(
            peak_money,
            steps,
            breathing=self.breathing_money(risk_money),
            extend_beyond_last=self.extend_beyond_last,
            big_runner_at=runner_at,
            runner_trail=trail,
        )


# ---------------------------------------------------------------------------------------------
# Position, state, decision
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RatchetPosition:
    ticket: str
    side: Side
    entry: float
    volume: float
    sl: float | None
    tp: float | None = None
    initial_sl: float | None = None
    origin: str = "AI_AUTOPILOT"
    commission_rt_money: float = 0.0  # whole position, positive cost
    swap_money: float = 0.0  # accumulated, signed (negative = cost)

    def risk_money(self, spec: ContractSpec) -> float | None:
        if self.initial_sl is None:
            return None
        dist = abs(self.entry - self.initial_sl)
        return price_to_money(dist, self.volume, spec) if dist > 0 else None


@dataclass(frozen=True, slots=True)
class TickInput:
    bid: float
    ask: float
    floating_money: float | None = None  # broker profit; computed from price when None
    swing_levels: tuple[float, ...] = ()  # confirmed M15/H1 swing lows (buy) / highs (sell)
    reversal_confirmed: bool = False


@dataclass(frozen=True, slots=True)
class PositionGuardState:
    ticket: str
    peak_floating_money: float = 0.0
    current_lock_money: float | None = None
    current_sl: float | None = None
    phase: RatchetPhase = RatchetPhase.BREATHING
    runner_floor_money: float | None = None
    updates: int = 0

    @classmethod
    def new(cls, ticket: str) -> PositionGuardState:
        return cls(ticket=str(ticket))

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket": self.ticket,
            "peakFloatingMoney": self.peak_floating_money,
            "currentLockMoney": self.current_lock_money,
            "currentSl": self.current_sl,
            "phase": self.phase.value,
            "runnerFloorMoney": self.runner_floor_money,
            "updates": self.updates,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> PositionGuardState:
        return cls(
            ticket=str(raw["ticket"]),
            peak_floating_money=float(raw.get("peakFloatingMoney", 0.0)),
            current_lock_money=_opt_float(raw.get("currentLockMoney")),
            current_sl=_opt_float(raw.get("currentSl")),
            phase=RatchetPhase(raw.get("phase", RatchetPhase.BREATHING.value)),
            runner_floor_money=_opt_float(raw.get("runnerFloorMoney")),
            updates=int(raw.get("updates", 0)),
        )


def _opt_float(v: Any) -> float | None:
    return None if v is None else float(v)


@dataclass(frozen=True, slots=True)
class RatchetDecision:
    new_sl: float | None
    phase: RatchetPhase
    reason_id: str
    reason: str
    state: PositionGuardState
    close_position: bool = False
    lock_money: float | None = None
    meta: dict[str, float] = field(default_factory=dict)


def _more_protective(a: float | None, b: float | None, d: int) -> float | None:
    if a is None:
        return b
    if b is None:
        return a
    return a if (a - b) * d >= 0 else b


def _fmt_px(price: float, spec: ContractSpec) -> str:
    return f"{price:.{_decimals(spec.tick_size) if spec.tick_size > 0 else 5}f}"


def on_tick(
    state: PositionGuardState,
    pos: RatchetPosition,
    tick: TickInput,
    *,
    curve: RatchetCurve,
    spec: ContractSpec,
    min_stop_distance_price: float = 0.0,
    manual_ratchet_allowed: bool = False,
) -> RatchetDecision:
    """Evaluate one tick. Pure: returns the next state inside the decision."""
    cur = curve.currency
    if is_manual_origin(pos.origin) and not manual_ratchet_allowed:
        return RatchetDecision(
            None,
            state.phase,
            "manual_skip",
            f"Python Ratchet melewati posisi manual #{pos.ticket} (ratchet manual nonaktif)",
            state,
        )

    d = side_dir(pos.side)
    mark = tick.bid if d > 0 else tick.ask
    spread = max(0.0, tick.ask - tick.bid)
    mpp = spec.money_per_price(pos.volume)
    floating = (
        tick.floating_money if tick.floating_money is not None else (mark - pos.entry) * d * mpp
    )
    peak = max(state.peak_floating_money, floating)
    risk_money = pos.risk_money(spec)
    be = true_be_price(
        pos.entry,
        pos.side,
        spread,
        rt_commission_price(pos.commission_rt_money, pos.volume, spec),
        money_to_price(abs(pos.swap_money), pos.volume, spec),
        curve.min_buffer_price,
    )
    effective_sl = _more_protective(pos.sl, state.current_sl, d)
    sl_lock = (effective_sl - be) * d * mpp if effective_sl is not None else None
    held_lock = state.current_lock_money
    if sl_lock is not None and sl_lock >= 0:
        held_lock = sl_lock if held_lock is None else max(held_lock, sl_lock)
    st = replace(
        state, peak_floating_money=peak, current_sl=effective_sl, current_lock_money=held_lock
    )

    def hold(reason_id: str, reason: str, phase: RatchetPhase) -> RatchetDecision:
        return RatchetDecision(None, phase, reason_id, reason, replace(st, phase=phase))

    if curve.money_steps(risk_money) is None:
        return hold(
            "r_mode_without_initial_sl",
            f"Python Ratchet menahan SL #{pos.ticket}: mode R butuh SL awal",
            st.phase,
        )

    big = st.phase == RatchetPhase.BIG_RUNNER or curve.is_big_runner(peak, risk_money)
    swing_used: float | None = None
    if big:
        phase = RatchetPhase.BIG_RUNNER
        floor = st.runner_floor_money
        if floor is None:
            floor = max(held_lock or 0.0, curve.lock_money_for_peak(peak, risk_money) or 0.0)
        st = replace(st, runner_floor_money=floor, phase=phase)
        if tick.reversal_confirmed:
            return RatchetDecision(
                None,
                phase,
                "runner_reversal_close",
                f"Python Ratchet menutup penuh runner #{pos.ticket} setelah pembalikan "
                f"terkonfirmasi (puncak floating +{fmt_money(peak, cur)})",
                st,
                close_position=True,
                lock_money=held_lock,
            )
        lock_target = floor
        if curve.runner_trail is not None:
            lock_target = max(floor, curve.lock_money_for_peak(peak, risk_money) or floor)
        candidate = be + d * money_to_price(lock_target, pos.volume, spec)
        anchors = [s for s in tick.swing_levels if (mark - s) * d > 0]
        if anchors:
            swing_used = max(anchors) if d > 0 else min(anchors)
            anchor_sl = swing_used - d * (curve.swing_buffer_price + spread)
            candidate = _more_protective(candidate, anchor_sl, d) or candidate
    else:
        lock = curve.lock_money_for_peak(peak, risk_money)
        if lock is None:
            thr = curve.breathing_money(risk_money)
            return hold(
                "breathing",
                f"Python Ratchet menahan SL #{pos.ticket}: puncak floating "
                f"+{fmt_money(peak, cur)} masih di fase napas (< {fmt_money(thr, cur)})",
                RatchetPhase.BREATHING,
            )
        phase = RatchetPhase.TICK_RATCHET
        candidate = be + d * money_to_price(lock, pos.volume, spec)

    tick_size = spec.tick_size
    candidate = round_protective(candidate, pos.side, tick_size)
    limit = mark - d * max(min_stop_distance_price, tick_size if tick_size > 0 else 0.0)
    limit = round_to_tick(limit, tick_size, "down" if d > 0 else "up")
    if (candidate - limit) * d > _EPS:
        candidate = limit
    if (mark - candidate) * d <= _EPS or (
        effective_sl is not None and (candidate - effective_sl) * d <= _EPS
    ):
        return hold(
            "hold",
            f"Python Ratchet mempertahankan SL #{pos.ticket} di "
            f"{_fmt_px(effective_sl, spec) if effective_sl is not None else '-'} "
            f"(puncak floating +{fmt_money(peak, cur)})",
            phase,
        )

    locked = (candidate - be) * d * mpp
    new_lock = locked if st.current_lock_money is None else max(st.current_lock_money, locked)
    st = replace(
        st, current_sl=candidate, current_lock_money=new_lock, phase=phase, updates=st.updates + 1
    )
    verb = "menaikkan" if d > 0 else "menurunkan"
    if phase == RatchetPhase.BIG_RUNNER and swing_used is not None:
        reason_id = "runner_swing_anchor"
        reason = (
            f"Python Ratchet menambatkan SL runner #{pos.ticket} ke {_fmt_px(candidate, spec)} "
            f"di balik swing {_fmt_px(swing_used, spec)} (lantai kunci "
            f"+{fmt_money(st.runner_floor_money or 0.0, cur)})"
        )
    else:
        reason_id = "runner_floor" if phase == RatchetPhase.BIG_RUNNER else "tick_ratchet"
        sign = "+" if locked >= 0 else ""
        reason = (
            f"Python Ratchet {verb} SL+ ke {_fmt_px(candidate, spec)} "
            f"(kunci {sign}{fmt_money(locked, cur)}) setelah puncak floating "
            f"+{fmt_money(peak, cur)}"
        )
    return RatchetDecision(
        candidate,
        phase,
        reason_id,
        reason,
        st,
        lock_money=locked,
        meta={"trueBe": be, "peak": peak, "floating": floating},
    )


# ---------------------------------------------------------------------------------------------
# Chart preview
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RatchetLevel:
    kind: Literal["be", "sl_plus", "runner"]
    price: float  # market price at which the ratchet acts
    new_sl: float
    done: bool


# A step that locks at most this share of its own trigger profit only covers break-even.
BE_LOCK_SHARE = 0.1


def preview_levels(
    state: PositionGuardState,
    pos: RatchetPosition,
    *,
    curve: RatchetCurve,
    spec: ContractSpec,
    spread: float,
    min_stop_distance_price: float = 0.0,
    manual_ratchet_allowed: bool = False,
) -> list[RatchetLevel]:
    """Where the ratchet will move the SL, one entry per curve step, evaluated by ``on_tick``.

    Swing anchors of the Big Runner phase are not known in advance: its level is the guaranteed
    floor. Empty when the curve cannot be applied (manual position, R mode without initial SL).
    """
    risk = pos.risk_money(spec)
    steps = curve.money_steps(risk)
    mpp = spec.money_per_price(pos.volume)
    if steps is None or mpp <= 0:
        return []
    d = side_dir(pos.side)
    breathing = curve.breathing_money(risk)
    peaks = {max(peak, breathing) for peak, _ in steps}
    runner_at = [
        v
        for v in (
            curve.big_runner_money,
            curve.big_runner_r * risk if curve.big_runner_r is not None and risk else None,
        )
        if v is not None
    ]
    runner = max(min(runner_at), breathing) if runner_at else None
    if runner is not None:
        peaks.add(runner)
    out: list[RatchetLevel] = []
    last_sl: float | None = None
    clean = replace(pos, sl=None)
    for peak in sorted(peaks):
        # A hair above the threshold: money -> price -> money must not round below it.
        price = pos.entry + d * peak * (1 + 1e-9) / mpp
        if pos.tp is not None and (pos.tp - price) * d <= 0:
            break  # the TP closes the position first
        decision = on_tick(
            PositionGuardState.new(pos.ticket),
            clean,
            TickInput(
                bid=price if d > 0 else price - spread, ask=price + spread if d > 0 else price
            ),
            curve=curve,
            spec=spec,
            min_stop_distance_price=min_stop_distance_price,
            manual_ratchet_allowed=manual_ratchet_allowed,
        )
        new_sl = decision.new_sl
        is_runner = runner is not None and peak >= runner - _EPS
        if new_sl is None or (
            not is_runner and last_sl is not None and (new_sl - last_sl) * d <= _EPS
        ):
            continue
        last_sl = new_sl
        locked = decision.lock_money or 0.0
        out.append(
            RatchetLevel(
                kind="runner"
                if is_runner
                else ("be" if locked <= peak * BE_LOCK_SHARE + mpp * spec.tick_size else "sl_plus"),
                price=price,
                new_sl=new_sl,
                done=state.peak_floating_money >= peak - _EPS
                or (pos.sl is not None and (pos.sl - new_sl) * d >= -_EPS),
            )
        )
        if is_runner:
            break
    return out


# ---------------------------------------------------------------------------------------------
# Coupled TP release
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TpReleaseVerdict:
    allowed: bool
    required_sl: float | None
    reason_id: str
    reason: str


def validate_tp_release(
    pos: RatchetPosition,
    new_tp: float | None,
    proposed_sl: float | None,
    peak_floating_money: float,
    *,
    curve: RatchetCurve,
    spec: ContractSpec,
    live_spread: float = 0.0,
    manual_ratchet_allowed: bool = False,
) -> TpReleaseVerdict:
    """Removing (``new_tp=None``) or extending the TP needs SL >= lock floor for the peak.

    The floor is the curve lock for ``peak_floating_money`` (true BE while still breathing).
    Tightening or setting a TP is always allowed.
    """
    if is_manual_origin(pos.origin) and not manual_ratchet_allowed:
        return TpReleaseVerdict(
            True,
            None,
            "manual_skip",
            f"Python Ratchet melewati validasi TP posisi manual #{pos.ticket}",
        )
    d = side_dir(pos.side)
    if pos.tp is None:
        releasing = False
    elif new_tp is None:
        releasing = True
    else:
        releasing = (new_tp - pos.tp) * d > _EPS
    if not releasing:
        return TpReleaseVerdict(True, None, "tp_not_released", "TP tidak dilepas atau diperjauh")

    lock = curve.lock_money_for_peak(peak_floating_money, pos.risk_money(spec)) or 0.0
    be = true_be_price(
        pos.entry,
        pos.side,
        live_spread,
        rt_commission_price(pos.commission_rt_money, pos.volume, spec),
        money_to_price(abs(pos.swap_money), pos.volume, spec),
        curve.min_buffer_price,
    )
    required = round_protective(
        be + d * money_to_price(lock, pos.volume, spec), pos.side, spec.tick_size
    )
    sl = proposed_sl if proposed_sl is not None else pos.sl
    cur = curve.currency
    if sl is None or (sl - required) * d < -_EPS:
        return TpReleaseVerdict(
            False,
            required,
            "tp_release_needs_sl",
            f"Python Ratchet menolak pelepasan TP #{pos.ticket}: SL harus minimal "
            f"{_fmt_px(required, spec)} (kunci +{fmt_money(lock, cur)}) untuk puncak floating "
            f"+{fmt_money(peak_floating_money, cur)}",
        )
    return TpReleaseVerdict(
        True,
        required,
        "tp_release_ok",
        f"Python Ratchet mengizinkan pelepasan TP #{pos.ticket}: SL sudah mengunci minimal "
        f"+{fmt_money(lock, cur)}",
    )
