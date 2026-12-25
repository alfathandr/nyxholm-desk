"""Autopilot desk state machine: scanning, AI sleep, self-audit, cooldowns and day halt.

Pure and deterministic: every transition takes the current snapshot, an event and ``now`` and
returns a *new* snapshot plus transition log entries. No I/O, no clock reads, no LLM calls.

Integration API (wired into the live runtime by the orchestrator):

* ``MachineSnapshot.new(account_id, now)`` / ``.to_dict()`` / ``MachineSnapshot.from_dict()``:
  persistable per-account snapshot (JSON-safe dict, ISO timestamps in UTC).
* ``transition(snapshot, event, now, cfg) -> TransitionResult(snapshot, log)``. Events are the
  dataclasses below (``PlanZoneSet``, ``PriceTick``, ``Heartbeat``, ``PositionOpened``,
  ``PositionClosed``, ``AuditResult``, ``CooldownExpired``, ``ReevalResult``, ``DailyLossHit``,
  ``WibDayRollover``, ``UserOverride``, ``UserReevaluateNow``, ``AllModelsFailed``, plus the
  bookkeeping events ``LlmCalled`` and ``ModelsRecovered``).
* ``due_events(snapshot, now, cfg)``: time-driven events the runtime loop should feed back
  (WIB rollover, cooldown expiry, heartbeat).
* ``should_call_llm(snapshot, now, cfg) -> (bool, LlmRole | None)``: router role
  ``fast_scanner_and_guard`` / ``session_gameplan_and_flip`` (WIB Asia 06:00, London 14:00,
  New York 19:00 opens) / ``deep_audit_and_reeval`` (SELF_AUDIT, RE_EVALUATION). Report every
  call made with ``LlmCalled(role)``.
* ``can_open_new_position(snapshot)`` / ``entry_block_reason(snapshot)``.
* ``status_pill(snapshot, ratchet_phase=None) -> {label_id, label, until_wib}``.
* ``TransitionLogEntry.to_desk_event()``: Indonesian active-voice text for ``desk_events``.

Rules: 2 consecutive AI_AUTOPILOT losses on the same instrument (manual trades ignored; the
streak is counted per instrument, a win on that instrument resets only its own streak) ->
SELF_AUDIT (entries blocked). MARKET_NOISE -> MINI_COOLDOWN (max 1 per WIB day, then
COOLDOWN); a 3rd consecutive loss on that instrument forces an unskippable COOLDOWN.
REGIME_MISMATCH -> COOLDOWN until the earlier of the cooldown length or the next WIB session
open (never shorter than the regime floor).
EXECUTION_ERROR -> COOLDOWN plus a playbook correction that expires after 24h or at the WIB day
end. COOLDOWN expiry -> RE_EVALUATION; healthy -> ACTIVE_SCAN, unhealthy -> extended COOLDOWN,
after ``reeval_max_failures`` -> DAY_HALTED until the next WIB day. MINI_COOLDOWN expiry returns
straight to ACTIVE_SCAN (the loss streak is kept, so the next loss is the forced 3rd).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from typing import Any, Literal

from app.timeutil import WIB, parse_ts, wib_date_str, wib_day_bounds_utc

SNAPSHOT_VERSION = 1


class BotState(StrEnum):
    OFF = "OFF"
    ACTIVE_SCAN = "ACTIVE_SCAN"
    WAITING_ZONE = "WAITING_ZONE"
    IN_POSITION = "IN_POSITION"
    SELF_AUDIT = "SELF_AUDIT"
    MINI_COOLDOWN = "MINI_COOLDOWN"
    COOLDOWN = "COOLDOWN"
    RE_EVALUATION = "RE_EVALUATION"
    DAY_HALTED = "DAY_HALTED"


class AuditClass(StrEnum):
    MARKET_NOISE = "MARKET_NOISE"
    REGIME_MISMATCH = "REGIME_MISMATCH"
    EXECUTION_ERROR = "EXECUTION_ERROR"


class LlmRole(StrEnum):
    FAST_SCANNER_AND_GUARD = "fast_scanner_and_guard"
    SESSION_GAMEPLAN_AND_FLIP = "session_gameplan_and_flip"
    DEEP_AUDIT_AND_REEVAL = "deep_audit_and_reeval"


AI_ORIGINS = frozenset({"ai_autopilot", "ai", "autopilot"})
PROTECTIVE_STATES = frozenset(
    {
        BotState.SELF_AUDIT,
        BotState.MINI_COOLDOWN,
        BotState.COOLDOWN,
        BotState.RE_EVALUATION,
        BotState.DAY_HALTED,
    }
)
ENTRY_STATES = frozenset({BotState.ACTIVE_SCAN, BotState.WAITING_ZONE, BotState.IN_POSITION})
# WIB clock session opens, aligned with app.backtest.bars.wib_session.
SESSION_OPENS_WIB: tuple[tuple[str, int], ...] = (("asia", 6), ("london", 14), ("newyork", 19))
SessionOpens = Callable[[date], tuple[tuple[str, int], ...]]


def fixed_session_opens(_day: date) -> tuple[tuple[str, int], ...]:
    return SESSION_OPENS_WIB


def is_ai_origin(origin: str | None) -> bool:
    return (origin or "").strip().lower() in AI_ORIGINS


@dataclass(frozen=True, slots=True)
class StateMachineConfig:
    heartbeat_minutes: int = 40
    zone_sleep_atr_mult: float = 1.5
    wake_spike_atr_mult: float = 2.0
    consecutive_loss_trigger: int = 2
    forced_cooldown_loss_count: int = 3
    mini_cooldown_minutes: int = 20
    mini_cooldown_max_per_day: int = 1
    cooldown_minutes: int = 180
    regime_cooldown_floor_minutes: int = 30
    reeval_extend_minutes: int = 60
    reeval_max_failures: int = 2
    playbook_expiry: Literal["rolling_24h", "wib_day"] = "rolling_24h"
    session_gameplan_window_minutes: int = 15
    model_retry_seconds: tuple[int, ...] = (60, 120, 300, 600, 900)
    # WIB session-open hours per WIB day; the live runtime passes the DST-aware
    # ``app.timeutil.wib_session_opens``. Default: fixed 06:00 / 14:00 / 19:00 WIB.
    session_opens: SessionOpens = fixed_session_opens

    def __post_init__(self) -> None:
        if not 30 <= self.heartbeat_minutes <= 45:
            raise ValueError("heartbeat_minutes must be within 30-45")
        if not 15 <= self.mini_cooldown_minutes <= 30:
            raise ValueError("mini_cooldown_minutes must be within 15-30")
        if not 120 <= self.cooldown_minutes <= 240:
            raise ValueError("cooldown_minutes must be within 120-240")
        if self.consecutive_loss_trigger < 1 or self.forced_cooldown_loss_count <= (
            self.consecutive_loss_trigger
        ):
            raise ValueError("forced_cooldown_loss_count must exceed consecutive_loss_trigger")
        if self.reeval_max_failures < 1 or not self.model_retry_seconds:
            raise ValueError("reeval_max_failures >= 1 and a retry schedule are required")


DEFAULT_CONFIG = StateMachineConfig()


# ---------------------------------------------------------------------------------------------
# Snapshot
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Zone:
    low: float
    high: float

    def distance(self, price: float) -> float:
        if price < self.low:
            return self.low - price
        if price > self.high:
            return price - self.high
        return 0.0


@dataclass(frozen=True, slots=True)
class PlaybookCorrection:
    text: str
    created_at: datetime
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class MachineSnapshot:
    account_id: str
    state: BotState
    since: datetime
    wib_day: str
    until: datetime | None = None
    # Loss streak of the instrument that closed last (the one that can trigger SELF_AUDIT).
    consecutive_ai_losses: int = 0
    # Per-instrument AI loss streaks (owner decision 16 Des 2026), sorted (instrument, count).
    losses_by_instrument: tuple[tuple[str, int], ...] = ()
    loss_streak_instrument: str | None = None
    mini_cooldowns_today: int = 0
    reeval_failures: int = 0
    cooldown_forced: bool = False
    cooldown_kind: str | None = None
    zone: Zone | None = None
    ai_sleeping: bool = False
    heartbeat_pending: bool = False
    last_llm_call_at: datetime | None = None
    last_wake_at: datetime | None = None
    open_ai_tickets: tuple[str, ...] = ()
    models_failed: bool = False
    model_retry_attempt: int = 0
    model_retry_at: datetime | None = None
    session_gameplan_key: str | None = None
    last_audit: AuditClass | None = None
    playbook_corrections: tuple[PlaybookCorrection, ...] = ()
    resume_state: BotState | None = None
    resume_until: datetime | None = None
    resume_forced: bool = False

    @classmethod
    def new(
        cls, account_id: str, now: datetime, *, state: BotState = BotState.OFF
    ) -> MachineSnapshot:
        now = _utc(now)
        return cls(account_id=str(account_id), state=state, since=now, wib_day=wib_date_str(now))

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": SNAPSHOT_VERSION,
            "accountId": self.account_id,
            "state": self.state.value,
            "since": _iso(self.since),
            "wibDay": self.wib_day,
            "until": _iso(self.until),
            "consecutiveAiLosses": self.consecutive_ai_losses,
            "lossesByInstrument": dict(self.losses_by_instrument),
            "lossStreakInstrument": self.loss_streak_instrument,
            "miniCooldownsToday": self.mini_cooldowns_today,
            "reevalFailures": self.reeval_failures,
            "cooldownForced": self.cooldown_forced,
            "cooldownKind": self.cooldown_kind,
            "zone": None if self.zone is None else {"low": self.zone.low, "high": self.zone.high},
            "aiSleeping": self.ai_sleeping,
            "heartbeatPending": self.heartbeat_pending,
            "lastLlmCallAt": _iso(self.last_llm_call_at),
            "lastWakeAt": _iso(self.last_wake_at),
            "openAiTickets": list(self.open_ai_tickets),
            "modelsFailed": self.models_failed,
            "modelRetryAttempt": self.model_retry_attempt,
            "modelRetryAt": _iso(self.model_retry_at),
            "sessionGameplanKey": self.session_gameplan_key,
            "lastAudit": None if self.last_audit is None else self.last_audit.value,
            "playbookCorrections": [
                {"text": c.text, "createdAt": _iso(c.created_at), "expiresAt": _iso(c.expires_at)}
                for c in self.playbook_corrections
            ],
            "resumeState": None if self.resume_state is None else self.resume_state.value,
            "resumeUntil": _iso(self.resume_until),
            "resumeForced": self.resume_forced,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> MachineSnapshot:
        zone = raw.get("zone")
        return cls(
            account_id=str(raw["accountId"]),
            state=BotState(raw["state"]),
            since=_req_ts(raw["since"]),
            wib_day=str(raw["wibDay"]),
            until=_opt_ts(raw.get("until")),
            consecutive_ai_losses=int(raw.get("consecutiveAiLosses", 0)),
            losses_by_instrument=_loss_map(raw.get("lossesByInstrument")),
            loss_streak_instrument=raw.get("lossStreakInstrument") or None,
            mini_cooldowns_today=int(raw.get("miniCooldownsToday", 0)),
            reeval_failures=int(raw.get("reevalFailures", 0)),
            cooldown_forced=bool(raw.get("cooldownForced", False)),
            cooldown_kind=raw.get("cooldownKind"),
            zone=None if not zone else Zone(float(zone["low"]), float(zone["high"])),
            ai_sleeping=bool(raw.get("aiSleeping", False)),
            heartbeat_pending=bool(raw.get("heartbeatPending", False)),
            last_llm_call_at=_opt_ts(raw.get("lastLlmCallAt")),
            last_wake_at=_opt_ts(raw.get("lastWakeAt")),
            open_ai_tickets=tuple(str(t) for t in raw.get("openAiTickets", ())),
            models_failed=bool(raw.get("modelsFailed", False)),
            model_retry_attempt=int(raw.get("modelRetryAttempt", 0)),
            model_retry_at=_opt_ts(raw.get("modelRetryAt")),
            session_gameplan_key=raw.get("sessionGameplanKey"),
            last_audit=AuditClass(raw["lastAudit"]) if raw.get("lastAudit") else None,
            playbook_corrections=tuple(
                PlaybookCorrection(str(c["text"]), _req_ts(c["createdAt"]), _req_ts(c["expiresAt"]))
                for c in raw.get("playbookCorrections", ())
            ),
            resume_state=BotState(raw["resumeState"]) if raw.get("resumeState") else None,
            resume_until=_opt_ts(raw.get("resumeUntil")),
            resume_forced=bool(raw.get("resumeForced", False)),
        )

    def active_playbook_corrections(self, now: datetime) -> tuple[PlaybookCorrection, ...]:
        n = _utc(now)
        return tuple(c for c in self.playbook_corrections if c.expires_at > n)


def _utc(ts: datetime) -> datetime:
    return ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts.astimezone(UTC)


def _iso(ts: datetime | None) -> str | None:
    return None if ts is None else _utc(ts).isoformat()


def _opt_ts(raw: Any) -> datetime | None:
    return parse_ts(raw) if raw else None


def _req_ts(raw: Any) -> datetime:
    ts = parse_ts(raw)
    if ts is None:
        raise ValueError(f"invalid timestamp: {raw!r}")
    return ts


def wib_clock(ts: datetime) -> str:
    return _utc(ts).astimezone(WIB).strftime("%H:%M")


def next_wib_midnight(now: datetime) -> datetime:
    return wib_day_bounds_utc(wib_date_str(now))[1]


def next_session_open(
    now: datetime, opens: SessionOpens = fixed_session_opens
) -> tuple[str, datetime]:
    local = _utc(now).astimezone(WIB)
    for day_offset in (0, 1):
        day = (local + timedelta(days=day_offset)).date()
        for name, hour in opens(day):
            at = datetime(day.year, day.month, day.day, hour, tzinfo=WIB)
            if at > local:
                return name, at.astimezone(UTC)
    raise AssertionError("unreachable: a session opens every day")


def current_session_open_key(
    now: datetime, window_minutes: int, opens: SessionOpens = fixed_session_opens
) -> str | None:
    """``YYYY-MM-DD:session`` when ``now`` is within ``window_minutes`` after a WIB open."""
    local = _utc(now).astimezone(WIB)
    for name, hour in opens(local.date()):
        at = local.replace(hour=hour, minute=0, second=0, microsecond=0)
        if at <= local < at + timedelta(minutes=window_minutes):
            return f"{local.date().isoformat()}:{name}"
    return None


# ---------------------------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PlanZoneSet:
    low: float | None
    high: float | None = None  # None clears the zone; a single level uses low == high

    kind: str = field(default="plan_zone_set", init=False)


@dataclass(frozen=True, slots=True)
class PriceTick:
    price: float
    atr_m15: float
    zone_distance: float | None = None  # computed from the zone when None
    structure_break: bool = False
    volatility_spike: bool = False
    candle_range: float | None = None  # spike when > wake_spike_atr_mult x ATR M15

    kind: str = field(default="price_tick", init=False)


@dataclass(frozen=True, slots=True)
class Heartbeat:
    kind: str = field(default="heartbeat", init=False)


@dataclass(frozen=True, slots=True)
class PositionOpened:
    ticket: str
    origin: str

    kind: str = field(default="position_opened", init=False)


@dataclass(frozen=True, slots=True)
class PositionClosed:
    ticket: str
    net_pnl: float
    origin: str
    instrument: str = ""  # canonical symbol; "" (unknown) shares one streak

    kind: str = field(default="position_closed", init=False)


@dataclass(frozen=True, slots=True)
class AuditResult:
    audit_class: AuditClass
    note: str = ""

    kind: str = field(default="audit_result", init=False)


@dataclass(frozen=True, slots=True)
class CooldownExpired:
    kind: str = field(default="cooldown_expired", init=False)


@dataclass(frozen=True, slots=True)
class ReevalResult:
    healthy: bool
    note: str = ""

    kind: str = field(default="reeval_result", init=False)


@dataclass(frozen=True, slots=True)
class DailyLossHit:
    kind: str = field(default="daily_loss_hit", init=False)


@dataclass(frozen=True, slots=True)
class WibDayRollover:
    new_day: str | None = None  # derived from ``now`` when None

    kind: str = field(default="wib_day_rollover", init=False)


@dataclass(frozen=True, slots=True)
class UserOverride:
    action: Literal["turn_on", "turn_off", "skip_cooldown", "halt_reset"]

    kind: str = field(default="user_override", init=False)


@dataclass(frozen=True, slots=True)
class UserReevaluateNow:
    kind: str = field(default="user_reevaluate_now", init=False)


@dataclass(frozen=True, slots=True)
class AllModelsFailed:
    kind: str = field(default="all_models_failed", init=False)


@dataclass(frozen=True, slots=True)
class ModelsRecovered:
    kind: str = field(default="models_recovered", init=False)


@dataclass(frozen=True, slots=True)
class LlmCalled:
    role: LlmRole

    kind: str = field(default="llm_called", init=False)


Event = (
    PlanZoneSet
    | PriceTick
    | Heartbeat
    | PositionOpened
    | PositionClosed
    | AuditResult
    | CooldownExpired
    | ReevalResult
    | DailyLossHit
    | WibDayRollover
    | UserOverride
    | UserReevaluateNow
    | AllModelsFailed
    | ModelsRecovered
    | LlmCalled
)


# ---------------------------------------------------------------------------------------------
# Transitions
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TransitionLogEntry:
    at: datetime
    account_id: str
    event: str
    from_state: BotState
    to_state: BotState
    text_id: str
    text: str

    def to_desk_event(self) -> dict[str, Any]:
        return {
            "type": "autopilot_state",
            "at": _iso(self.at),
            "accountId": self.account_id,
            "event": self.event,
            "fromState": self.from_state.value,
            "toState": self.to_state.value,
            "textId": self.text_id,
            "text": self.text,
        }


@dataclass(frozen=True, slots=True)
class TransitionResult:
    snapshot: MachineSnapshot
    log: tuple[TransitionLogEntry, ...]


class _Tx:
    """Small accumulator so handlers read as straight-line rules."""

    def __init__(self, snap: MachineSnapshot, event: str, now: datetime) -> None:
        self.snap = snap
        self.event = event
        self.now = now
        self.log: list[TransitionLogEntry] = []

    def note(self, text_id: str, text: str, prev: BotState | None = None) -> None:
        self.log.append(
            TransitionLogEntry(
                self.now,
                self.snap.account_id,
                self.event,
                prev if prev is not None else self.snap.state,
                self.snap.state,
                text_id,
                text,
            )
        )

    def go(self, state: BotState, text_id: str, text: str, **changes: Any) -> None:
        prev = self.snap.state
        defaults: dict[str, Any] = {"until": None, "ai_sleeping": False, "heartbeat_pending": False}
        if state not in (BotState.COOLDOWN, BotState.MINI_COOLDOWN):
            defaults.update(cooldown_forced=False, cooldown_kind=None)
        defaults.update(_with_loss_reset(changes))
        self.snap = replace(self.snap, state=state, since=self.now, **defaults)
        self.note(text_id, text, prev)

    def update(self, **changes: Any) -> None:
        self.snap = replace(self.snap, **_with_loss_reset(changes))


def _with_loss_reset(changes: dict[str, Any]) -> dict[str, Any]:
    """``consecutive_ai_losses=0`` (rollover, halt reset, skip, healthy re-eval) clears every
    instrument streak."""
    if changes.get("consecutive_ai_losses") == 0 and "losses_by_instrument" not in changes:
        return {**changes, "losses_by_instrument": (), "loss_streak_instrument": None}
    return changes


def _loss_map(raw: Any) -> tuple[tuple[str, int], ...]:
    if not isinstance(raw, Mapping):
        return ()
    out: list[tuple[str, int]] = []
    for k, v in raw.items():
        try:
            n = int(v)
        except (TypeError, ValueError):
            continue
        if n > 0:
            out.append((str(k), n))
    return tuple(sorted(out))


def _base_state(snap: MachineSnapshot) -> BotState:
    return BotState.IN_POSITION if snap.open_ai_tickets else BotState.ACTIVE_SCAN


def _enter_cooldown(
    tx: _Tx,
    cfg: StateMachineConfig,
    *,
    minutes: int,
    kind: str,
    forced: bool,
    text_id: str,
    text: str,
    until: datetime | None = None,
) -> None:
    end = until if until is not None else tx.now + timedelta(minutes=minutes)
    snap = tx.snap
    if snap.state == BotState.COOLDOWN and snap.until is not None and snap.until > end:
        end = snap.until  # never shorten a running cooldown
    tx.go(
        BotState.COOLDOWN,
        text_id,
        text.format(until=wib_clock(end)),
        until=end,
        cooldown_forced=forced or (snap.state == BotState.COOLDOWN and snap.cooldown_forced),
        cooldown_kind=kind,
    )


def _on_position_closed(tx: _Tx, ev: PositionClosed, cfg: StateMachineConfig) -> None:
    snap = tx.snap
    if not is_ai_origin(ev.origin):
        tx.note(
            "manual_close_ignored", f"Autopilot mengabaikan penutupan posisi manual #{ev.ticket}"
        )
        return
    tickets = tuple(t for t in snap.open_ai_tickets if t != str(ev.ticket))
    inst = str(ev.instrument or "").strip().upper()
    streaks = dict(snap.losses_by_instrument)
    losses = streaks.get(inst, 0)
    if ev.net_pnl < 0:
        losses += 1
    elif ev.net_pnl > 0:
        losses = 0
    if losses > 0:
        streaks[inst] = losses
    else:
        streaks.pop(inst, None)
    tx.update(
        open_ai_tickets=tickets,
        consecutive_ai_losses=losses,
        losses_by_instrument=tuple(sorted(streaks.items())),
        loss_streak_instrument=inst or None,
    )
    where = f" di {inst}" if inst else ""

    if snap.state in (BotState.OFF, BotState.DAY_HALTED):
        tx.note(
            "position_closed",
            f"Autopilot mencatat penutupan posisi AI #{ev.ticket} (net {ev.net_pnl:+.2f})",
        )
        return
    if ev.net_pnl < 0 and losses >= cfg.forced_cooldown_loss_count:
        _enter_cooldown(
            tx,
            cfg,
            minutes=cfg.cooldown_minutes,
            kind="FORCED_LOSS_STREAK",
            forced=True,
            text_id="forced_cooldown",
            text=f"Autopilot memaksa COOLDOWN setelah {losses} kerugian AI beruntun{where}; "
            "jeda tidak bisa dilewati sampai {until} WIB",
        )
        return
    if ev.net_pnl < 0 and losses >= cfg.consecutive_loss_trigger and snap.state in ENTRY_STATES:
        tx.go(
            BotState.SELF_AUDIT,
            "self_audit",
            f"Autopilot masuk SELF AUDIT setelah {losses} kerugian AI beruntun{where}; "
            "entry baru diblokir",
        )
        return
    if snap.state == BotState.IN_POSITION and not tickets:
        tx.go(
            BotState.ACTIVE_SCAN,
            "position_flat",
            f"Autopilot kembali memindai setelah posisi #{ev.ticket} ditutup "
            f"(net {ev.net_pnl:+.2f})",
        )
        return
    tx.note(
        "position_closed",
        f"Autopilot mencatat penutupan posisi AI #{ev.ticket} (net {ev.net_pnl:+.2f})",
    )


def _on_audit(tx: _Tx, ev: AuditResult, cfg: StateMachineConfig) -> None:
    snap = tx.snap
    if snap.state != BotState.SELF_AUDIT:
        tx.note(
            "audit_ignored",
            f"Autopilot mengabaikan hasil audit {ev.audit_class} di luar SELF AUDIT",
        )
        return
    tx.update(last_audit=ev.audit_class)
    if ev.audit_class == AuditClass.MARKET_NOISE:
        if snap.mini_cooldowns_today < cfg.mini_cooldown_max_per_day:
            end = tx.now + timedelta(minutes=cfg.mini_cooldown_minutes)
            tx.go(
                BotState.MINI_COOLDOWN,
                "mini_cooldown",
                f"Audit AI menilai kerugian sebagai noise pasar; Autopilot rehat mini sampai "
                f"{wib_clock(end)} WIB",
                until=end,
                cooldown_kind="MARKET_NOISE",
                mini_cooldowns_today=snap.mini_cooldowns_today + 1,
            )
            return
        _enter_cooldown(
            tx,
            cfg,
            minutes=cfg.cooldown_minutes,
            kind="MARKET_NOISE_CAP",
            forced=False,
            text_id="mini_cap_cooldown",
            text="Audit AI menilai noise pasar, tetapi kuota mini cooldown hari ini habis; "
            "Autopilot COOLDOWN sampai {until} WIB",
        )
        return
    if ev.audit_class == AuditClass.REGIME_MISMATCH:
        _, session_at = next_session_open(tx.now, cfg.session_opens)
        full = tx.now + timedelta(minutes=cfg.cooldown_minutes)
        floor = tx.now + timedelta(minutes=cfg.regime_cooldown_floor_minutes)
        end = max(floor, min(full, session_at))
        _enter_cooldown(
            tx,
            cfg,
            minutes=cfg.cooldown_minutes,
            kind="REGIME_MISMATCH",
            forced=False,
            until=end,
            text_id="regime_cooldown",
            text="Audit AI menemukan rezim pasar tidak cocok; Autopilot menghentikan scan "
            "sampai {until} WIB",
        )
        return
    expiry = (
        tx.now + timedelta(hours=24)
        if cfg.playbook_expiry == "rolling_24h"
        else next_wib_midnight(tx.now)
    )
    text = ev.note.strip() or "Koreksi eksekusi dari audit AI"
    tx.update(
        playbook_corrections=tx.snap.playbook_corrections
        + (PlaybookCorrection(text, tx.now, expiry),)
    )
    _enter_cooldown(
        tx,
        cfg,
        minutes=cfg.cooldown_minutes,
        kind="EXECUTION_ERROR",
        forced=False,
        text_id="execution_cooldown",
        text="Audit AI menemukan kesalahan eksekusi; Autopilot mencatat koreksi playbook dan "
        "COOLDOWN sampai {until} WIB",
    )


def _on_tick(tx: _Tx, ev: PriceTick, cfg: StateMachineConfig) -> None:
    snap = tx.snap
    if snap.state not in (BotState.ACTIVE_SCAN, BotState.WAITING_ZONE) or snap.open_ai_tickets:
        return
    if snap.zone is None:
        if snap.state == BotState.WAITING_ZONE:
            tx.go(
                BotState.ACTIVE_SCAN,
                "zone_cleared",
                "Autopilot kembali memindai: zona rencana kosong",
                last_wake_at=tx.now,
            )
        return
    dist = ev.zone_distance if ev.zone_distance is not None else snap.zone.distance(ev.price)
    atr = ev.atr_m15
    radius = cfg.zone_sleep_atr_mult * atr if atr > 0 else 0.0
    spike = ev.volatility_spike or (
        ev.candle_range is not None and atr > 0 and ev.candle_range > cfg.wake_spike_atr_mult * atr
    )
    if snap.state == BotState.ACTIVE_SCAN:
        if atr > 0 and dist > radius and not ev.structure_break and not spike:
            tx.go(
                BotState.WAITING_ZONE,
                "ai_sleep",
                f"Autopilot menidurkan AI: harga {dist:g} dari zona "
                f"(> {cfg.zone_sleep_atr_mult:g}x ATR M15)",
                ai_sleeping=True,
                last_wake_at=tx.now,
            )
        return
    reason = None
    if ev.structure_break:
        reason = ("wake_bos", "Autopilot membangunkan AI: struktur pecah (BOS)")
    elif spike:
        reason = (
            "wake_spike",
            f"Autopilot membangunkan AI: lonjakan volatilitas > "
            f"{cfg.wake_spike_atr_mult:g}x ATR M15",
        )
    elif dist <= radius:
        reason = ("wake_zone", "Autopilot membangunkan AI: harga masuk radius zona")
    if reason:
        tx.go(BotState.ACTIVE_SCAN, reason[0], reason[1], last_wake_at=tx.now)


def _rollover(tx: _Tx, ev: WibDayRollover) -> None:
    day = ev.new_day or wib_date_str(tx.now)
    if day == tx.snap.wib_day:
        return
    kept = tuple(c for c in tx.snap.playbook_corrections if c.expires_at > tx.now)
    tx.update(
        wib_day=day,
        mini_cooldowns_today=0,
        reeval_failures=0,
        consecutive_ai_losses=0,
        playbook_corrections=kept,
    )
    resume = tx.snap.resume_state
    if tx.snap.state == BotState.DAY_HALTED:
        tx.go(
            _base_state(tx.snap),
            "day_resume",
            f"Autopilot membuka hari WIB {day} dan kembali memindai",
        )
    elif tx.snap.state == BotState.OFF and resume == BotState.DAY_HALTED:
        tx.update(resume_state=None, resume_until=None)
        tx.note("day_reset", f"Autopilot mereset penghitung harian untuk hari WIB {day}")
    else:
        tx.note("day_reset", f"Autopilot mereset penghitung harian untuk hari WIB {day}")


def _on_halt_reset(tx: _Tx) -> None:
    """Owner Halt Reset: lift the loss lock (day halt, cooldowns) and clear loss counters."""
    snap = tx.snap
    counters = {
        "consecutive_ai_losses": 0,
        "reeval_failures": 0,
        "mini_cooldowns_today": 0,
    }
    if snap.state in PROTECTIVE_STATES:
        tx.go(
            _base_state(snap),
            "user_halt_reset",
            f"Pengguna mereset halt ({snap.state.value}); Autopilot kembali memindai",
            until=None,
            cooldown_forced=False,
            last_wake_at=tx.now,
            **counters,
        )
        return
    if snap.state == BotState.OFF and snap.resume_state is not None:
        tx.update(resume_state=None, resume_until=None, resume_forced=False, **counters)
        tx.note(
            "user_halt_reset_off",
            "Pengguna mereset halt yang tertunda; entry tidak terkunci lagi",
        )
        return
    tx.update(**counters)
    tx.note("user_halt_reset_noop", "Pengguna mereset penghitung rugi; tidak ada halt aktif")


def _on_override(tx: _Tx, ev: UserOverride) -> None:
    snap = tx.snap
    if ev.action == "turn_off":
        if snap.state == BotState.OFF:
            return
        keep = snap.state in PROTECTIVE_STATES
        tx.go(
            BotState.OFF,
            "user_off",
            "Pengguna mematikan Autopilot",
            resume_state=snap.state if keep else None,
            resume_until=snap.until if keep else None,
            resume_forced=snap.cooldown_forced if keep else False,
        )
        return
    if ev.action == "turn_on":
        if snap.state != BotState.OFF:
            return
        resume = snap.resume_state
        still = resume is not None and (
            resume in (BotState.DAY_HALTED, BotState.SELF_AUDIT, BotState.RE_EVALUATION)
            or (snap.resume_until is not None and snap.resume_until > tx.now)
        )
        if still and resume is not None:
            tx.go(
                resume,
                "user_on_resume",
                f"Pengguna menyalakan Autopilot; Autopilot melanjutkan {resume.value} "
                "yang tertunda",
                until=snap.resume_until
                if resume != BotState.DAY_HALTED
                else next_wib_midnight(tx.now),
                cooldown_forced=snap.resume_forced,
                cooldown_kind=snap.cooldown_kind,
                resume_state=None,
                resume_until=None,
                resume_forced=False,
            )
            return
        tx.go(
            _base_state(snap),
            "user_on",
            "Pengguna menyalakan Autopilot; AI mulai memindai",
            resume_state=None,
            resume_until=None,
            resume_forced=False,
            last_wake_at=tx.now,
        )
        return
    if ev.action == "halt_reset":
        _on_halt_reset(tx)
        return
    # skip_cooldown
    if snap.state in (BotState.MINI_COOLDOWN, BotState.COOLDOWN) and not snap.cooldown_forced:
        tx.go(
            _base_state(snap),
            "user_skip_cooldown",
            "Pengguna melewati cooldown; Autopilot kembali memindai",
            consecutive_ai_losses=0,
            last_wake_at=tx.now,
        )
        return
    tx.note(
        "user_skip_rejected",
        f"Autopilot menolak permintaan lewati cooldown di {snap.state.value}"
        + (" (cooldown paksa)" if snap.cooldown_forced else ""),
    )


def transition(
    snapshot: MachineSnapshot,
    event: Event,
    now: datetime,
    cfg: StateMachineConfig = DEFAULT_CONFIG,
) -> TransitionResult:
    """Apply one event. Pure: the input snapshot is never mutated."""
    now = _utc(now)
    tx = _Tx(snapshot, event.kind, now)
    snap = snapshot

    if isinstance(event, WibDayRollover):
        _rollover(tx, event)
    elif isinstance(event, UserOverride):
        _on_override(tx, event)
    elif isinstance(event, DailyLossHit):
        if snap.state == BotState.OFF:
            tx.update(resume_state=BotState.DAY_HALTED, resume_until=next_wib_midnight(now))
            tx.note(
                "day_halted_off", "Autopilot mencatat batas rugi harian; entry terkunci hari ini"
            )
        elif snap.state != BotState.DAY_HALTED:
            end = next_wib_midnight(now)
            tx.go(
                BotState.DAY_HALTED,
                "day_halted",
                f"Autopilot menghentikan trading hari ini: batas rugi harian tercapai; lanjut "
                f"{wib_clock(end)} WIB",
                until=end,
            )
    elif snap.state == BotState.OFF and not isinstance(
        event, PositionOpened | PositionClosed | PlanZoneSet | LlmCalled
    ):
        pass
    elif isinstance(event, PlanZoneSet):
        zone = None
        if event.low is not None:
            hi = event.high if event.high is not None else event.low
            zone = Zone(min(event.low, hi), max(event.low, hi))
        tx.update(zone=zone)
        if zone is None and snap.state == BotState.WAITING_ZONE:
            tx.go(
                BotState.ACTIVE_SCAN,
                "zone_cleared",
                "Autopilot kembali memindai: zona rencana kosong",
                last_wake_at=now,
            )
        else:
            tx.note(
                "zone_set",
                "Autopilot menyimpan zona rencana "
                + (f"{zone.low:g}-{zone.high:g}" if zone else "(kosong)"),
            )
    elif isinstance(event, PriceTick):
        _on_tick(tx, event, cfg)
    elif isinstance(event, Heartbeat):
        if snap.state == BotState.WAITING_ZONE and snap.ai_sleeping:
            tx.update(heartbeat_pending=True, last_wake_at=now)
            tx.note("heartbeat_wake", "Heartbeat membangunkan AI untuk cek berkala zona")
    elif isinstance(event, PositionOpened):
        if is_ai_origin(event.origin):
            tickets = tuple(dict.fromkeys((*snap.open_ai_tickets, str(event.ticket))))
            tx.update(open_ai_tickets=tickets)
            if snap.state in (BotState.ACTIVE_SCAN, BotState.WAITING_ZONE):
                tx.go(
                    BotState.IN_POSITION,
                    "position_opened",
                    f"Autopilot membuka posisi AI #{event.ticket}; Python Ratchet menjaga SL",
                )
            else:
                tx.note("position_opened", f"Autopilot mencatat posisi AI #{event.ticket}")
        else:
            tx.note("manual_open_ignored", f"Autopilot mengabaikan posisi manual #{event.ticket}")
    elif isinstance(event, PositionClosed):
        _on_position_closed(tx, event, cfg)
    elif isinstance(event, AuditResult):
        _on_audit(tx, event, cfg)
    elif isinstance(event, CooldownExpired):
        if snap.state in (BotState.MINI_COOLDOWN, BotState.COOLDOWN):
            if snap.until is not None and now < snap.until:
                tx.note(
                    "cooldown_running",
                    f"Autopilot menahan cooldown sampai {wib_clock(snap.until)} WIB",
                )
            elif snap.state == BotState.MINI_COOLDOWN:
                tx.go(
                    _base_state(snap),
                    "mini_cooldown_done",
                    "Autopilot mengakhiri mini cooldown dan kembali memindai",
                    last_wake_at=now,
                )
            else:
                tx.go(
                    BotState.RE_EVALUATION,
                    "reevaluation",
                    "Autopilot mengakhiri cooldown dan meminta AI audit ulang kondisi pasar",
                )
    elif isinstance(event, ReevalResult):
        if snap.state == BotState.RE_EVALUATION:
            if event.healthy:
                tx.go(
                    _base_state(snap),
                    "reeval_healthy",
                    "Audit ulang AI menyatakan pasar sehat; Autopilot kembali memindai",
                    consecutive_ai_losses=0,
                    reeval_failures=0,
                    last_wake_at=now,
                )
            else:
                fails = snap.reeval_failures + 1
                if fails >= cfg.reeval_max_failures:
                    end = next_wib_midnight(now)
                    tx.go(
                        BotState.DAY_HALTED,
                        "reeval_halt",
                        f"Audit ulang AI gagal {fails} kali; Autopilot menghentikan trading "
                        f"sampai {wib_clock(end)} WIB",
                        until=end,
                        reeval_failures=fails,
                    )
                else:
                    tx.update(reeval_failures=fails)
                    _enter_cooldown(
                        tx,
                        cfg,
                        minutes=cfg.reeval_extend_minutes,
                        kind="REEVAL_EXTEND",
                        forced=False,
                        text_id="reeval_extend",
                        text="Audit ulang AI menilai pasar belum sehat; Autopilot memperpanjang "
                        "cooldown sampai {until} WIB",
                    )
    elif isinstance(event, UserReevaluateNow):
        if snap.state in (BotState.MINI_COOLDOWN, BotState.COOLDOWN) and not snap.cooldown_forced:
            tx.go(
                BotState.RE_EVALUATION,
                "user_reevaluate",
                "Pengguna meminta audit ulang sekarang; Autopilot memanggil AI audit",
            )
        else:
            tx.note(
                "user_reevaluate_rejected",
                f"Autopilot menolak audit ulang dini di {snap.state.value}"
                + (" (cooldown paksa)" if snap.cooldown_forced else ""),
            )
    elif isinstance(event, AllModelsFailed):
        attempt = snap.model_retry_attempt
        delay = cfg.model_retry_seconds[min(attempt, len(cfg.model_retry_seconds) - 1)]
        retry = now + timedelta(seconds=delay)
        tx.update(models_failed=True, model_retry_attempt=attempt + 1, model_retry_at=retry)
        tx.note(
            "models_failed",
            f"Semua model AI gagal; Autopilot menahan entry baru dan mencoba lagi "
            f"{wib_clock(retry)} WIB",
        )
    elif isinstance(event, ModelsRecovered):
        if snap.models_failed:
            tx.update(models_failed=False, model_retry_attempt=0, model_retry_at=None)
            tx.note("models_recovered", "Model AI pulih; Autopilot membuka kembali entry")
    elif isinstance(event, LlmCalled):
        changes: dict[str, Any] = {"last_llm_call_at": now, "heartbeat_pending": False}
        if event.role == LlmRole.SESSION_GAMEPLAN_AND_FLIP:
            changes["session_gameplan_key"] = (
                current_session_open_key(
                    now, cfg.session_gameplan_window_minutes, cfg.session_opens
                )
                or snap.session_gameplan_key
            )
        tx.update(**changes)
    return TransitionResult(tx.snap, tuple(tx.log))


# ---------------------------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------------------------


def due_events(
    snapshot: MachineSnapshot, now: datetime, cfg: StateMachineConfig = DEFAULT_CONFIG
) -> list[Event]:
    """Time-driven events the runtime loop should feed into ``transition`` in order."""
    n = _utc(now)
    out: list[Event] = []
    if wib_date_str(n) != snapshot.wib_day:
        out.append(WibDayRollover(wib_date_str(n)))
    if (
        snapshot.state in (BotState.MINI_COOLDOWN, BotState.COOLDOWN)
        and snapshot.until is not None
        and n >= snapshot.until
    ):
        out.append(CooldownExpired())
    if (
        snapshot.state == BotState.WAITING_ZONE
        and snapshot.ai_sleeping
        and not (snapshot.heartbeat_pending)
    ):
        ref = max(
            (t for t in (snapshot.last_wake_at, snapshot.last_llm_call_at) if t is not None),
            default=None,
        )
        if ref is None or n - ref >= timedelta(minutes=cfg.heartbeat_minutes):
            out.append(Heartbeat())
    return out


def should_call_llm(
    snapshot: MachineSnapshot, now: datetime, cfg: StateMachineConfig = DEFAULT_CONFIG
) -> tuple[bool, LlmRole | None]:
    n = _utc(now)
    s = snapshot.state
    if s in (BotState.OFF, BotState.DAY_HALTED, BotState.MINI_COOLDOWN, BotState.COOLDOWN):
        return False, None
    if (
        snapshot.models_failed
        and snapshot.model_retry_at is not None
        and n < snapshot.model_retry_at
    ):
        return False, None
    if s in (BotState.SELF_AUDIT, BotState.RE_EVALUATION):
        called = (
            snapshot.last_llm_call_at is not None and snapshot.last_llm_call_at >= snapshot.since
        )
        if called and not snapshot.models_failed:
            return False, None
        return True, LlmRole.DEEP_AUDIT_AND_REEVAL
    key = current_session_open_key(n, cfg.session_gameplan_window_minutes, cfg.session_opens)
    if key is not None and key != snapshot.session_gameplan_key:
        return True, LlmRole.SESSION_GAMEPLAN_AND_FLIP
    if s == BotState.WAITING_ZONE and snapshot.ai_sleeping:
        if snapshot.heartbeat_pending:
            return True, LlmRole.FAST_SCANNER_AND_GUARD
        return False, None
    return True, LlmRole.FAST_SCANNER_AND_GUARD


def entry_block_reason(snapshot: MachineSnapshot) -> str | None:
    if snapshot.state not in ENTRY_STATES:
        return f"Autopilot memblokir entry baru: status {snapshot.state.value}"
    if snapshot.models_failed:
        return "Autopilot memblokir entry baru: semua model AI gagal"
    return None


def can_open_new_position(snapshot: MachineSnapshot) -> bool:
    return entry_block_reason(snapshot) is None


_PILL_BASE: dict[BotState, str] = {
    BotState.OFF: "OFF · Autopilot nonaktif",
    BotState.ACTIVE_SCAN: "ACTIVE SCAN · AI memindai",
    BotState.SELF_AUDIT: "SELF AUDIT · Entry diblokir",
    BotState.RE_EVALUATION: "RE-EVALUATION · Audit ulang AI",
}


def status_pill(
    snapshot: MachineSnapshot, ratchet_phase: int | str | None = None
) -> dict[str, str | None]:
    """UI pill: ``{label_id, label, until_wib}``. ``ratchet_phase`` is 1-3 or a phase name."""
    s = snapshot.state
    until = snapshot.until
    until_wib = f"{wib_clock(until)} WIB" if until is not None else None
    if s == BotState.WAITING_ZONE:
        label = "WAITING ZONE · AI Sleep" if snapshot.ai_sleeping else "WAITING ZONE · AI memantau"
    elif s == BotState.IN_POSITION:
        phase = _phase_number(ratchet_phase)
        label = f"IN POSITION · Ratchet Fase {phase}" if phase else "IN POSITION · Guard aktif"
    elif s == BotState.MINI_COOLDOWN:
        label = f"MINI COOLDOWN · Cek ulang {until_wib}"
    elif s == BotState.COOLDOWN:
        label = f"COOLDOWN · Cek ulang {until_wib}"
        if snapshot.cooldown_forced:
            label += " (paksa)"
    elif s == BotState.DAY_HALTED:
        label = f"DAY HALTED · Lanjut {until_wib or '00:00 WIB'}"
    else:
        label = _PILL_BASE[s]
    if snapshot.models_failed and snapshot.model_retry_at is not None:
        label += f" · Model gagal, coba lagi {wib_clock(snapshot.model_retry_at)} WIB"
    return {"label_id": s.value, "label": label, "until_wib": until_wib}


def _phase_number(phase: int | str | None) -> int | None:
    if phase is None:
        return None
    if isinstance(phase, int):
        return phase if 1 <= phase <= 3 else None
    return {"BREATHING": 1, "TICK_RATCHET": 2, "BIG_RUNNER": 3}.get(str(phase).upper())
