"""Live desk wiring: Python Ratchet, sizing/slots, autopilot state machine and router roles.

``AutopilotDesk`` binds the pure modules (``app.risk.ratchet``, ``app.risk.sizing``,
``app.bot.state_machine``) to the live runtime:

* Ratchet: ``apply_ratchet`` runs ``ratchet.on_tick`` per position on every tick (no LLM). The
  per-position ``PositionGuardState`` is persisted in ``desk_ratchet_state`` keyed by account and
  position. SL changes go through the guarded server-side modify path, rate limited per position
  on real accounts, and emit ``ratchet`` desk events. MANUAL/EXTERNAL positions are skipped unless
  the owner allowed the ratchet for that position (origin registry).
* Coupled TP release: ``tp_release_floor`` returns the SL floor an AI TP removal/extension needs;
  the modify path raises the SL to it in the same request.
* Sizing: ``size_entry`` sizes AI entries with ``sizing.size_position`` (SKIP emits
  ``bucket_low``), checks SL sanity, plans pyramiding L2 and partial/split exits.
* State machine: one ``MachineSnapshot`` per account in ``desk_machine_snapshot``; ticks, plan
  zones, position opens/closes, heartbeats, WIB rollover, overrides and model failures are fed
  through ``feed``; every state change emits an ``audit_cooldown`` desk event. ``llm_gate``
  replaces the fixed cadence and ``entry_block_reason`` gates AI entries.
* Self audit / re-evaluation: ``run_deep_task`` runs the 0-token diagnostic backtest and one
  ``deep_audit_and_reeval`` AI call, then feeds ``AuditResult`` / ``ReevalResult``.
  ``EXECUTION_ERROR`` corrections go to the injectable ``playbook_rule_sink``.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from app.ai.client import (
    ROLE_DEEP_AUDIT,
    AIInvokeError,
    AIInvokeMeta,
    describe_role_timeout,
    role_client_timeout,
    role_router_timeout,
)
from app.bot.quant import compute_atr, detect_candle_patterns
from app.bot.state_machine import (
    AllModelsFailed,
    AuditClass,
    AuditResult,
    BotState,
    DailyLossHit,
    Event,
    LlmCalled,
    LlmRole,
    MachineSnapshot,
    ModelsRecovered,
    PlanZoneSet,
    PositionClosed,
    PositionOpened,
    PriceTick,
    ReevalResult,
    StateMachineConfig,
    TransitionLogEntry,
    UserOverride,
    UserReevaluateNow,
    due_events,
    entry_block_reason,
    should_call_llm,
    status_pill,
    transition,
)
from app.domain import TickSnapshot, fmt_price, parse_decimal, utc_now
from app.instruments import get_instrument_profile, normalize_instrument
from app.risk.desk_settings import ratchet_curve, risk_mode
from app.risk.ratchet import (
    PositionGuardState,
    RatchetCurve,
    RatchetPhase,
    RatchetPosition,
    TickInput,
    money_to_price,
    on_tick,
    preview_levels,
    rt_commission_price,
    true_be_price,
    validate_tp_release,
)
from app.risk.sizing import (
    ContractSpec,
    ExitPlan,
    RiskMode,
    check_sl_sanity,
    fmt_money,
    plan_exits,
    plan_l2,
    risk_budget,
    size_position,
)
from app.schemas.trading import (
    TradingAutopilotDeskDecision,
    TradingAutopilotDeskTelemetry,
    TradingModifyOrderRequest,
    TradingPlaceOrderRequest,
)
from app.timeutil import wib_session_opens

if TYPE_CHECKING:
    from app.runtime import TradingRuntime

logger = logging.getLogger("nyxholm.trading.desk")

RATCHET_REAL_COOLDOWN_SECONDS = 1.5
RATCHET_PEAK_PERSIST_SECONDS = 2.0
# A non-AI origin is looked up again after this many seconds: an AI position can appear on the
# broker before its origin row is bound (pending fill, parked client order id).
ORIGIN_RECHECK_SECONDS = 2.0
RATCHET_ERROR_LOG_SECONDS = 60.0
PARTIAL_RETRY_SECONDS = 30.0
FEED_STALE_ALERT_SECONDS = 60.0
AUDIT_MIN_HOURS = 6
AUDIT_MAX_HOURS = 24
REEVAL_HOURS = 6
DECISION_LOG_SIZE = 40
ORIGIN_MANUAL = "MANUAL"
ORIGIN_AI = "AI_AUTOPILOT"
# Notes (no state change) that still deserve a desk event.
_NOTE_EVENTS = {"user_skip_rejected", "user_reevaluate_rejected", "models_recovered"}

DESK_SCHEMA = """
CREATE TABLE IF NOT EXISTS desk_ratchet_state (
    account_id TEXT NOT NULL,
    position_id TEXT NOT NULL,
    state_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (account_id, position_id)
);
CREATE TABLE IF NOT EXISTS desk_machine_snapshot (
    account_id TEXT PRIMARY KEY,
    snapshot_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

AUDIT_SYSTEM_PROMPT = (
    "Kamu auditor desk trading Nyxholm. Dua trade AI Autopilot terakhir rugi beruntun. "
    "Baca kedua trade dan diagnostik backtest (0 token) lalu klasifikasikan penyebabnya: "
    "MARKET_NOISE (setup valid, pasar sedang acak/whipsaw), REGIME_MISMATCH (taktik tidak cocok "
    "dengan rezim pasar saat ini), atau EXECUTION_ERROR (kesalahan eksekusi/aturan: SL terlalu "
    "sempit, entry mengejar harga, melawan bias HTF, spread tinggi). Balas SATU objek JSON saja: "
    '{"classification": "MARKET_NOISE|REGIME_MISMATCH|EXECUTION_ERROR", "reasoning": string, '
    '"playbookCorrection": string|null}. playbookCorrection wajib untuk EXECUTION_ERROR: satu '
    "aturan singkat dalam Bahasa Indonesia yang mencegah kesalahan yang sama."
)
REEVAL_SYSTEM_PROMPT = (
    "Kamu auditor desk trading Nyxholm. Cooldown Autopilot sudah habis. Baca diagnostik replay "
    "sesi terakhir (0 token) dan trade AI terbaru, lalu putuskan apakah kondisi pasar sudah sehat "
    "untuk kembali memindai entry. Balas SATU objek JSON saja: "
    '{"healthy": true|false, "reasoning": string}.'
)

PlaybookRuleSink = Callable[[str, Mapping[str, Any]], Any]
DeepInvoke = Callable[..., Awaitable[AIInvokeMeta]]


def _default_playbook_sink(text: str, context: Mapping[str, Any]) -> None:
    logger.warning(
        "Hasil self audit belum tersimpan (modul riset belum terhubung): %s | %s",
        text,
        dict(context),
    )


def _f(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return val if val == val and abs(val) != float("inf") else None


def _dec(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = Decimal(str(raw).strip())
    except (ArithmeticError, ValueError):
        return None
    return val if val.is_finite() else None


def parse_json_object(text: str) -> dict[str, Any] | None:
    """First JSON object in an LLM reply (fenced or bare)."""
    if not text:
        return None
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    candidates = [fenced.group(1)] if fenced else []
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start : end + 1])
    for cand in candidates:
        try:
            data = json.loads(cand)
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    return None


@dataclass(frozen=True, slots=True)
class SizingOutcome:
    volume: str | None
    reason_id: str
    reason: str
    exit_plan: ExitPlan | None = None
    warnings: tuple[str, ...] = ()
    is_l2: bool = False

    @property
    def ok(self) -> bool:
        return self.volume is not None


@dataclass(frozen=True, slots=True)
class TpReleaseOutcome:
    stop_loss: str | None  # SL to send (auto-raised when the release needed a higher floor)
    allowed: bool
    note: str | None


@dataclass(slots=True)
class _BarCache:
    bucket: int = -1
    atr_m15: float = 0.0
    swing_lows: tuple[float, ...] = ()
    swing_highs: tuple[float, ...] = ()
    bull_reversal: bool = False
    bear_reversal: bool = False
    bos_up: bool = False
    bos_down: bool = False
    range_high: float | None = None
    range_low: float | None = None


class AutopilotDesk:
    """Runtime glue around the pure ratchet / sizing / state-machine modules."""

    def __init__(
        self,
        runtime: TradingRuntime,
        *,
        playbook_rule_sink: PlaybookRuleSink | None = None,
        sm_config: StateMachineConfig | None = None,
    ) -> None:
        self._rt = runtime
        self.playbook_rule_sink: PlaybookRuleSink = playbook_rule_sink or _default_playbook_sink
        self.sm_config = sm_config or StateMachineConfig(session_opens=wib_session_opens)
        self._snapshots: dict[str, MachineSnapshot] = {}
        self._ratchet: dict[tuple[str, str], PositionGuardState] = {}
        self._ratchet_persisted: dict[tuple[str, str], tuple[PositionGuardState, float]] = {}
        self._last_ratchet_at: dict[str, float] = {}
        self._open_ids: dict[str, str] = {}  # position id -> origin
        self._origin_checked_at: dict[str, float] = {}
        self._bars: dict[str, _BarCache] = {}
        # Closed AI trades per account: the self audit of account B never reads account A.
        self._recent_ai_trades_by_account: dict[str, deque[dict[str, Any]]] = {}
        self._decisions: deque[TradingAutopilotDeskDecision] = deque(maxlen=DECISION_LOG_SIZE)
        self._ratchet_phase_by_pos: dict[str, RatchetPhase] = {}
        self._partial_plans: dict[str, dict[str, Any]] = {}
        # Last positions seen by a ratchet pass, for the peak tracker when the tick lock is busy.
        self._ratchet_positions: dict[str, Any] = {}
        self._ratchet_error_logged_at: dict[str, float] = {}
        self._feed_stale_alerted = False
        self.regime_eligibility_score: float | None = None
        self._deep_lock = asyncio.Lock()
        self._schema_ready = False

    # ------------------------------------------------------------------------------------------
    # Identity & persistence
    # ------------------------------------------------------------------------------------------

    def account_id(self) -> str:
        fn = getattr(self._rt, "_origin_account_key", None)
        if callable(fn):
            try:
                return str(fn())
            except Exception as exc:  # pragma: no cover - defensive
                logger.debug("Origin account key unavailable: %s", exc)
        if self._rt.active_mode == "real":
            return self._rt.store.active_account_key or "real"
        return "demo"

    def gateway_account_id(self) -> str | None:
        """Gateway Exness account id of the active credentials (desk event ``accountId``)."""
        creds = getattr(self._rt, "active_credentials", None)
        gw = str(getattr(creds, "gateway_account_id", "") or "").strip()
        return gw or None

    @property
    def _recent_ai_trades(self) -> deque[dict[str, Any]]:
        return self._recent_ai_trades_by_account.setdefault(
            self.account_id(), deque(maxlen=10)
        )

    def _ensure_schema(self) -> None:
        if self._schema_ready:
            return
        with self._rt.store.transaction() as conn:
            conn.executescript(DESK_SCHEMA)
        self._schema_ready = True

    def _load_snapshot(self, account: str, now: datetime) -> MachineSnapshot:
        self._ensure_schema()
        with self._rt.store.connect() as conn:
            row = conn.execute(
                "SELECT snapshot_json FROM desk_machine_snapshot WHERE account_id = ?", (account,)
            ).fetchone()
        if row is not None:
            try:
                return MachineSnapshot.from_dict(json.loads(str(row["snapshot_json"])))
            except (ValueError, KeyError, TypeError) as exc:
                logger.warning("Desk snapshot for %s unreadable, starting fresh: %s", account, exc)
        return MachineSnapshot.new(account, now)

    def _save_snapshot(self, snap: MachineSnapshot) -> None:
        self._ensure_schema()
        with self._rt.store.transaction() as conn:
            conn.execute(
                """
                INSERT INTO desk_machine_snapshot (account_id, snapshot_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(account_id) DO UPDATE SET
                    snapshot_json = excluded.snapshot_json, updated_at = excluded.updated_at
                """,
                (snap.account_id, json.dumps(snap.to_dict()), utc_now().isoformat()),
            )

    def snapshot(self, now: datetime | None = None) -> MachineSnapshot:
        account = self.account_id()
        snap = self._snapshots.get(account)
        if snap is None:
            snap = self._load_snapshot(account, now or utc_now())
            self._snapshots[account] = snap
        return snap

    def _ratchet_state(self, position_id: str, account: str | None = None) -> PositionGuardState:
        key = (account or self.account_id(), str(position_id))
        st = self._ratchet.get(key)
        if st is not None:
            return st
        self._ensure_schema()
        with self._rt.store.connect() as conn:
            row = conn.execute(
                "SELECT state_json FROM desk_ratchet_state "
                "WHERE account_id = ? AND position_id = ?",
                key,
            ).fetchone()
        if row is not None:
            try:
                st = PositionGuardState.from_dict(json.loads(str(row["state_json"])))
            except (ValueError, KeyError, TypeError):
                st = None
        st = st or PositionGuardState.new(str(position_id))
        self._ratchet[key] = st
        self._ratchet_persisted[key] = (st, time.monotonic())
        return st

    def _store_ratchet_state(
        self, st: PositionGuardState, *, force: bool = False, account: str | None = None
    ) -> None:
        # ``account`` is captured before any await: an account switch during a broker call
        # must not file this state under the new account.
        key = (account or self.account_id(), st.ticket)
        self._ratchet[key] = st
        prev = self._ratchet_persisted.get(key)
        now_mono = time.monotonic()
        if not force and prev is not None:
            old, at = prev
            structural = (
                old.current_sl != st.current_sl
                or old.phase != st.phase
                or old.updates != st.updates
                or old.runner_floor_money != st.runner_floor_money
            )
            if old == st or (not structural and now_mono - at < RATCHET_PEAK_PERSIST_SECONDS):
                return
        self._ensure_schema()
        with self._rt.store.transaction() as conn:
            conn.execute(
                """
                INSERT INTO desk_ratchet_state (account_id, position_id, state_json, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(account_id, position_id) DO UPDATE SET
                    state_json = excluded.state_json, updated_at = excluded.updated_at
                """,
                (key[0], key[1], json.dumps(st.to_dict()), utc_now().isoformat()),
            )
        self._ratchet_persisted[key] = (st, now_mono)

    def _with_live_peak(self, st: PositionGuardState, account: str) -> PositionGuardState:
        """``st`` with the newest in-memory peak (track_peak runs during broker awaits)."""
        live = self._ratchet.get((account, st.ticket))
        if live is None or live.peak_floating_money <= st.peak_floating_money:
            return st
        return replace(st, peak_floating_money=live.peak_floating_money)

    def ratchet_state_view(self, position_id: str) -> dict[str, Any]:
        return self._ratchet_state(position_id).to_dict()

    def _forget_ratchet(self, position_id: str) -> None:
        key = (self.account_id(), str(position_id))
        self._ratchet.pop(key, None)
        self._ratchet_persisted.pop(key, None)
        self._last_ratchet_at.pop(str(position_id), None)
        self._ratchet_phase_by_pos.pop(str(position_id), None)
        self._partial_plans.pop(str(position_id), None)
        self._ratchet_positions.pop(str(position_id), None)
        self._ensure_schema()
        with self._rt.store.transaction() as conn:
            conn.execute(
                "DELETE FROM desk_ratchet_state WHERE account_id = ? AND position_id = ?", key
            )

    def reset_runtime_caches(self) -> None:
        """Drop in-memory caches (account or instrument switch); persisted rows stay."""
        self._snapshots.clear()
        self._ratchet.clear()
        self._ratchet_persisted.clear()
        self._last_ratchet_at.clear()
        self._open_ids.clear()
        self._origin_checked_at.clear()
        self._bars.clear()
        self._ratchet_phase_by_pos.clear()
        # Position-keyed plans and peaks of the previous account must not act on the new one.
        self._partial_plans.clear()
        self._ratchet_positions.clear()
        self._ratchet_error_logged_at.clear()
        self._feed_stale_alerted = False
        self.regime_eligibility_score = None

    # ------------------------------------------------------------------------------------------
    # Origin registry accessors (MANUAL / AI_AUTOPILOT / EXTERNAL_MCP / EXTERNAL)
    # ------------------------------------------------------------------------------------------

    def position_origin(self, position_id: str, comment: str | None = None) -> str:
        reg = getattr(self._rt, "origins", None)
        if reg is not None:
            try:
                return str(reg.get_origin(position_id, comment))
            except Exception as exc:
                logger.debug("Origin registry lookup failed for %s: %s", position_id, exc)
        ctx = getattr(self._rt.autopilot, "_trade_context_by_pos_id", {}).get(position_id) or {}
        src = str(ctx.get("entrySource") or "").strip().lower()
        if src in ("autopilot", "armed_plan", "ai_agent", "bot"):
            return ORIGIN_AI
        if src == "mcp":
            return "EXTERNAL_MCP"
        return ORIGIN_MANUAL

    def manual_ratchet_allowed(self, position_id: str) -> bool:
        reg = getattr(self._rt, "origins", None)
        fn = getattr(reg, "is_manual_ratchet_allowed", None)
        if not callable(fn):
            return False
        try:
            return bool(fn(position_id))
        except Exception:
            return False

    # ------------------------------------------------------------------------------------------
    # Notifications & decisions
    # ------------------------------------------------------------------------------------------

    def _currency(self, mode: str) -> str:
        if mode == "real":
            fn = getattr(self._rt, "_real_currency", None)
            cur = str(fn() if callable(fn) else "USD").upper()
            return cur or "USD"
        # Demo account: the profile carries the real ISO currency (EUR, JPY, IDR, USC, ...).
        try:
            cur = str(self._rt.demo.get_profile().currency or "").strip().upper()
        except Exception:
            cur = ""
        if cur:
            return cur
        rate = self._rt.account_rate_for_mode(mode)
        return "USC" if rate is not None and rate >= Decimal("100") else "USD"

    def emit(self, event: str, *, severity: str, category: str, **fields: Any) -> None:
        # accountId is the gateway account id (registry id), never the internal origin key:
        # the gateway routes WhatsApp recipients per gateway account.
        payload: dict[str, Any] = {
            "event": event,
            "severity": severity,
            "category": category,
            "accountId": self.gateway_account_id(),
            "mode": self._rt.active_mode,
            "instrument": self._rt.market_data.instrument,
        }
        payload.update({k: v for k, v in fields.items() if v is not None})
        payload = {k: v for k, v in payload.items() if v is not None}
        try:
            self._rt.notifier.emit(payload)
        except Exception as exc:  # notifications never break trading
            logger.warning("Desk event %s not emitted: %s", event, exc)

    def record_decision(
        self,
        kind: str,
        reason: str,
        *,
        role: str | None = None,
        model: str | None = None,
        effort: str | None = None,
    ) -> None:
        self._decisions.append(
            TradingAutopilotDeskDecision(
                at=utc_now(),
                kind=kind,
                reason=reason[:500],
                role=role,
                model=model,
                effort=effort,
            )
        )

    @staticmethod
    def _desk_event_for(entry: TransitionLogEntry, snap: MachineSnapshot) -> tuple[str, str]:
        to, frm = entry.to_state, entry.from_state
        if to == BotState.SELF_AUDIT:
            return "audit_started", "warning"
        if to == BotState.MINI_COOLDOWN:
            return "cooldown_mini_started", "warning"
        if to == BotState.COOLDOWN:
            if frm == BotState.COOLDOWN or frm == BotState.RE_EVALUATION:
                return "cooldown_extended", "warning"
            return "cooldown_started", "critical" if snap.cooldown_forced else "warning"
        if to == BotState.RE_EVALUATION:
            return "reevaluation_started", "info"
        if to == BotState.DAY_HALTED:
            return "cooldown_day_halted", "critical"
        if frm == BotState.RE_EVALUATION:
            return "reevaluation_passed", "info"
        if frm in (BotState.COOLDOWN, BotState.MINI_COOLDOWN):
            return "cooldown_ended", "info"
        if entry.text_id == "models_recovered":
            return "audit_models_recovered", "info"
        if entry.text_id in ("user_skip_rejected", "user_reevaluate_rejected"):
            return "audit_override_rejected", "info"
        return "audit_state_changed", "info"

    def _emit_transition(self, entry: TransitionLogEntry, snap: MachineSnapshot) -> None:
        if entry.from_state == entry.to_state and entry.text_id not in _NOTE_EVENTS:
            return
        name, severity = self._desk_event_for(entry, snap)
        desk = entry.to_desk_event()
        self.emit(
            name,
            severity=severity,
            category="audit_cooldown",
            reason=entry.text,
            recheckAt=snap.until.isoformat() if snap.until is not None else None,
            fromState=desk["fromState"],
            toState=desk["toState"],
            textId=desk["textId"],
            deskEvent=desk,
            timestamp=desk["at"],
        )

    # ------------------------------------------------------------------------------------------
    # State machine
    # ------------------------------------------------------------------------------------------

    def feed(self, event: Event, now: datetime | None = None) -> MachineSnapshot:
        ts = now or utc_now()
        snap = self.snapshot(ts)
        res = transition(snap, event, ts, self.sm_config)
        new = res.snapshot
        if new != snap:
            self._snapshots[new.account_id] = new
            self._save_snapshot(new)
        for entry in res.log:
            if entry.from_state != entry.to_state or entry.text_id in _NOTE_EVENTS:
                self.record_decision("STATE", entry.text)
            self._emit_transition(entry, new)
        return new

    def sync_enabled(self, enabled: bool, now: datetime | None = None) -> MachineSnapshot:
        snap = self.snapshot(now)
        if enabled and snap.state == BotState.OFF:
            return self.feed(UserOverride("turn_on"), now)
        if not enabled and snap.state != BotState.OFF:
            return self.feed(UserOverride("turn_off"), now)
        return snap

    def pump(self, now: datetime | None = None) -> MachineSnapshot:
        ts = now or utc_now()
        for ev in due_events(self.snapshot(ts), ts, self.sm_config):
            self.feed(ev, ts)
        return self.snapshot(ts)

    def llm_gate(self, now: datetime | None = None) -> tuple[bool, LlmRole | None]:
        ts = now or utc_now()
        return should_call_llm(self.snapshot(ts), ts, self.sm_config)

    def entry_block_reason(self) -> str | None:
        snap = self.snapshot()
        if snap.state == BotState.OFF:
            # The machine only drives entries while the Autopilot is ON; forced/manual cycles
            # and the chat agent still respect the day halt recorded while OFF.
            if snap.resume_state == BotState.DAY_HALTED:
                return "Autopilot memblokir entry baru: batas rugi harian tercapai hari ini"
            return None
        return entry_block_reason(snap)

    def note_llm_call(self, role: LlmRole | str, meta: Mapping[str, Any] | None) -> None:
        role_enum = LlmRole(str(role))
        self.feed(LlmCalled(role_enum))
        if self.snapshot().models_failed:
            self.feed(ModelsRecovered())
        if meta is not None:
            self.record_decision(
                "LLM",
                f"AI dipanggil untuk {role_enum.value}",
                role=str(meta.get("role") or role_enum.value),
                model=str(meta.get("routerModel") or meta.get("modelName") or "") or None,
                effort=str(meta.get("effort") or "") or None,
            )
            self.note_router_fallback(meta)

    def note_llm_failure(self, role: LlmRole | str, exc: BaseException) -> None:
        """Hold state on ``all_models_failed``; keep the ratchet running."""
        if isinstance(exc, AIInvokeError) and exc.hold_state:
            snap = self.feed(AllModelsFailed())
            retry = snap.model_retry_at
            self.record_decision("HOLD", f"Semua model AI gagal ({role}); entry baru ditahan")
            self.emit(
                "llm_all_failed",
                severity="critical",
                category="system_health",
                reason=(
                    f"Semua model AI untuk {role} gagal. Autopilot menahan entry baru; "
                    "Python Ratchet tetap menjaga posisi terbuka."
                ),
                recheckAt=retry.isoformat() if retry is not None else None,
                model=exc.model,
            )

    def note_llm_timeout(
        self,
        role: LlmRole | str,
        exc: BaseException,
        *,
        armed_plans: int | None = None,
        cancelled_plans: int = 0,
        timeout_streak: int = 0,
    ) -> None:
        """``llm_timeout`` desk event: the cycle is skipped, the ratchet keeps running."""
        role_txt = str(getattr(role, "value", role))
        timeout_s = role_client_timeout(role_txt)
        router = role_router_timeout(role_txt)
        limit_txt = describe_role_timeout(role_txt)
        model = getattr(exc, "model", None)
        self.record_decision("HOLD", f"Model AI untuk {role_txt} timeout setelah {limit_txt}")
        # Owner rule: an armed plan survives one AI timeout only under full revalidation at the
        # live price; a failed check or a repeated timeout cancels the entry.
        if armed_plans is None:
            armed_plans = len(
                getattr(getattr(self._rt, "autopilot", None), "_armed_plans", None) or []
            )
        if cancelled_plans:
            armed_txt = (
                f" Timeout berulang ({timeout_streak} kali berturut-turut): {cancelled_plans} "
                "armed plan dibatalkan dan tidak akan dieksekusi."
            )
        elif armed_plans:
            armed_txt = (
                f" {armed_plans} armed plan dari siklus AI sebelumnya hanya dieksekusi jika "
                "semua cek dihitung ulang pada harga saat itu dan lolos; jika satu cek gagal "
                "atau timeout terulang, entry dibatalkan."
            )
        else:
            armed_txt = ""
        self.emit(
            "llm_timeout",
            severity="warning",
            category="system_health",
            reason=(
                f"Model AI {model or 'aktif'} untuk peran {role_txt} tidak menjawab dalam "
                f"{limit_txt}. Autopilot melewati siklus AI ini; Python Ratchet tetap "
                f"menjaga posisi terbuka.{armed_txt}"
            ),
            model=model,
            timeoutSeconds=f"{timeout_s:.0f}",
            routerTimeoutSeconds=f"{router[0]:.0f}" if router else None,
            armedPlans=armed_plans or None,
            cancelledArmedPlans=cancelled_plans or None,
            timeoutStreak=timeout_streak or None,
        )

    def note_router_fallback(self, meta: Mapping[str, Any]) -> None:
        """Record a gateway router fallback in the decision log.

        The gateway router hook already writes ``router_fallback`` to desk_events (with
        WhatsApp), so the engine does not emit a second copy.
        """
        if not meta.get("fallbackUsed"):
            return
        model = str(meta.get("routerModel") or meta.get("modelName") or "-")
        role = str(meta.get("role") or "-")
        self.record_decision(
            "LLM", f"Router AI memakai model cadangan {model} untuk peran {role}", model=model
        )

    def check_feed_stale(
        self,
        quote: TickSnapshot | None,
        *,
        open_positions: int,
        now: datetime | None = None,
    ) -> bool:
        """Emit ``feed_stale`` once per stall when the last quote is older than 60 seconds."""
        ts = now or utc_now()
        if quote is None:
            return False
        age = (ts - quote.observed_at).total_seconds()
        if age <= FEED_STALE_ALERT_SECONDS:
            if self._feed_stale_alerted:
                self._feed_stale_alerted = False
                self.record_decision("STATE", "Feed harga kembali normal")
            return False
        if self._feed_stale_alerted:
            return True
        self._feed_stale_alerted = True
        name = get_instrument_profile(quote.instrument).display_name
        self.record_decision("HOLD", f"Feed harga {name} terhenti {age:.0f} detik")
        self.emit(
            "feed_stale",
            severity="critical" if open_positions > 0 else "warning",
            category="system_health",
            reason=(
                f"Feed harga {name} terhenti {age:.0f} detik dengan {open_positions} posisi "
                "terbuka. Python Ratchet tidak bisa menggeser SL sampai quote baru masuk."
                if open_positions > 0
                else f"Feed harga {name} terhenti {age:.0f} detik. Autopilot menunggu quote baru."
            ),
            instrument=quote.instrument,
            ageSeconds=f"{age:.0f}",
        )
        return True

    def set_plan_zone(self, low: float | None, high: float | None = None) -> None:
        snap = self.snapshot()
        cur = snap.zone
        if low is None and cur is None:
            return
        if cur is not None and low is not None:
            hi = high if high is not None else low
            if abs(cur.low - min(low, hi)) < 1e-9 and abs(cur.high - max(low, hi)) < 1e-9:
                return
        self.feed(PlanZoneSet(low, high))

    def set_plan_zone_from_visuals(self, plan_visuals: Sequence[Mapping[str, Any]]) -> None:
        """Primary plan zone (or trigger level) of the cycle; no plan clears the zone."""
        ordered = sorted(
            plan_visuals, key=lambda x: 0 if str(x.get("priority") or "") == "primary" else 1
        )
        for pv in ordered:
            lo, hi = _f(pv.get("zoneLow")), _f(pv.get("zoneHigh"))
            trig = _f(pv.get("trigger"))
            if lo is not None and hi is not None:
                self.set_plan_zone(lo, hi)
                return
            if trig is not None:
                self.set_plan_zone(trig, trig)
                return
        self.set_plan_zone(None)

    def daily_loss_hit(self) -> None:
        if self.snapshot().state != BotState.DAY_HALTED:
            self.feed(DailyLossHit())

    def user_override(self, action: str) -> MachineSnapshot:
        if action == "reevaluate_now":
            return self.feed(UserReevaluateNow())
        if action not in ("turn_on", "turn_off", "skip_cooldown", "halt_reset"):
            raise ValueError(f"unknown override action: {action}")
        return self.feed(UserOverride(action))  # type: ignore[arg-type]

    def status_pill(self) -> dict[str, str | None]:
        snap = self.snapshot()
        phase = None
        for ticket in snap.open_ai_tickets:
            ph = self._ratchet_phase_by_pos.get(ticket)
            if ph is not None and (phase is None or ph.number > phase.number):
                phase = ph
        return status_pill(snap, phase.value if phase is not None else None)

    def telemetry(self) -> TradingAutopilotDeskTelemetry:
        snap = self.snapshot()
        ok, role = self.llm_gate()
        return TradingAutopilotDeskTelemetry(
            state=snap.state.value,
            since=snap.since,
            until=snap.until,
            consecutiveAiLosses=snap.consecutive_ai_losses,
            modelsFailed=snap.models_failed,
            entryBlockReason=self.entry_block_reason(),
            nextLlmRole=role.value if ok and role is not None else None,
            zoneLow=snap.zone.low if snap.zone else None,
            zoneHigh=snap.zone.high if snap.zone else None,
            regimeEligibilityScore=self.regime_eligibility_score,
            recentDecisions=list(self._decisions)[-20:],
        )

    # ------------------------------------------------------------------------------------------
    # Positions open / close
    # ------------------------------------------------------------------------------------------

    def _resolve_origin(self, pid: str, comment: str | None) -> tuple[str, bool]:
        """Cached origin; non-AI origins are looked up again every ORIGIN_RECHECK_SECONDS.

        Returns ``(origin, became_ai)``. Without the re-check an AI position observed before
        its origin row was bound stayed EXTERNAL forever: no ratchet, no loss streak.
        """
        cached = self._open_ids.get(pid)
        now_mono = time.monotonic()
        if cached == ORIGIN_AI:
            return cached, False
        if cached is not None and now_mono - self._origin_checked_at.get(pid, 0.0) < (
            ORIGIN_RECHECK_SECONDS
        ):
            return cached, False
        origin = self.position_origin(pid, comment)
        self._origin_checked_at[pid] = now_mono
        self._open_ids[pid] = origin
        return origin, cached is not None and origin == ORIGIN_AI

    def observe_positions(self, positions: Sequence[Any]) -> None:
        current = {str(p.id): p for p in positions}
        for pid, pos in current.items():
            known = pid in self._open_ids
            origin, became_ai = self._resolve_origin(pid, getattr(pos, "comment", None))
            if known and not became_ai:
                continue
            snap = self.snapshot()
            if pid not in snap.open_ai_tickets:
                self.feed(PositionOpened(pid, origin))
        for pid in [p for p in self._open_ids if p not in current]:
            self._open_ids.pop(pid, None)
            self._origin_checked_at.pop(pid, None)

    def is_open(self, position_id: str) -> bool:
        return str(position_id) in self._open_ids

    def on_position_closed(
        self,
        position_id: str,
        net_pnl: float,
        trade: Mapping[str, Any],
        *,
        still_open: bool | None = None,
    ) -> None:
        """Feed a fully closed position (journal net PnL) into the loss streak and audit memory."""
        pid = str(position_id or "")
        open_now = self.is_open(pid) if still_open is None else still_open
        if not pid or open_now:
            return  # partial close: the position is still open
        self._open_ids.pop(pid, None)
        origin = self.position_origin(pid)
        if origin == ORIGIN_AI:
            self._recent_ai_trades.append(dict(trade))
        raw_inst = str(trade.get("instrument") or "") if isinstance(trade, Mapping) else ""
        inst = normalize_instrument(raw_inst) if raw_inst else ""
        self.feed(PositionClosed(pid, float(net_pnl), origin, inst))
        try:
            self._forget_ratchet(pid)
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("Ratchet state cleanup skipped for %s: %s", pid, exc)

    # ------------------------------------------------------------------------------------------
    # Market structure cache (ATR M15, swings, BOS, reversal) - recomputed once per M15 bar
    # ------------------------------------------------------------------------------------------

    def _bar_cache(self, tick: TickSnapshot) -> _BarCache:
        inst = normalize_instrument(tick.instrument)
        cache = self._bars.setdefault(inst, _BarCache())
        now_ts = int(tick.source_timestamp.timestamp())
        bucket = (now_ts // 900) * 900
        if cache.bucket == bucket:
            return cache
        cache.bucket = bucket
        try:
            items = list(self._rt.market_data.get_candles("M15", count=120).items)
        except Exception:
            items = []
        closed = [b for b in items if b.time + 900 <= now_ts]
        atr = compute_atr(closed, 14) if len(closed) >= 15 else None
        cache.atr_m15 = float(atr) if atr is not None else 0.0
        highs = [float(b.high) for b in closed]
        lows = [float(b.low) for b in closed]
        swing_lows: list[float] = []
        swing_highs: list[float] = []
        for i in range(2, len(closed) - 2):
            if lows[i] < min(lows[i - 2 : i]) and lows[i] < min(lows[i + 1 : i + 3]):
                swing_lows.append(lows[i])
            if highs[i] > max(highs[i - 2 : i]) and highs[i] > max(highs[i + 1 : i + 3]):
                swing_highs.append(highs[i])
        cache.swing_lows = tuple(swing_lows[-6:])
        cache.swing_highs = tuple(swing_highs[-6:])
        cache.bull_reversal = cache.bear_reversal = False
        cache.bos_up = cache.bos_down = False
        if len(closed) >= 3:
            try:
                pats = set(
                    detect_candle_patterns(
                        closed[-30:], timeframe="M15", atr14=atr, instrument=inst
                    )
                )
            except Exception:
                pats = set()
            cache.bear_reversal = bool(pats & {"bearish_engulfing", "bearish_displacement"})
            cache.bull_reversal = bool(pats & {"bullish_engulfing", "bullish_displacement"})
            window = closed[-21:-1]
            if window:
                last_close = float(closed[-1].close)
                cache.range_high = max(float(b.high) for b in window)
                cache.range_low = min(float(b.low) for b in window)
                cache.bos_up = last_close > cache.range_high
                cache.bos_down = last_close < cache.range_low
        return cache

    def _current_m15_range(self, tick: TickSnapshot) -> float | None:
        try:
            items = self._rt.market_data.get_candles("M15", count=1).items
        except Exception:
            return None
        if not items:
            return None
        bar = items[-1]
        return float(bar.high) - float(bar.low)

    def feed_price_tick(self, tick: TickSnapshot, now: datetime | None = None) -> None:
        snap = self.snapshot()
        if snap.state not in (BotState.ACTIVE_SCAN, BotState.WAITING_ZONE):
            return
        if snap.state == BotState.ACTIVE_SCAN and snap.zone is None:
            return
        cache = self._bar_cache(tick)
        mid = float((tick.bid + tick.ask) / 2)
        self.feed(
            PriceTick(
                price=mid,
                atr_m15=cache.atr_m15,
                structure_break=cache.bos_up or cache.bos_down,
                candle_range=self._current_m15_range(tick),
            ),
            now or tick.source_timestamp,
        )

    # ------------------------------------------------------------------------------------------
    # Contract spec
    # ------------------------------------------------------------------------------------------

    def contract_spec(self, mode: str, instrument: str, point_digits: int) -> ContractSpec | None:
        rate = self._rt.account_rate_for_mode(mode)
        if rate is None:
            return None
        cs = self._rt.contract_size_for_mode(mode)
        profile = get_instrument_profile(instrument)
        tick_size = Decimal(1).scaleb(-point_digits)
        vol_min, vol_max, vol_step = profile.volume_min, profile.volume_max, profile.volume_step
        if mode == "real" and getattr(self._rt, "real", None) is not None:
            spec = self._rt.real.rest.instrument_spec
            vol_min, vol_max, vol_step = spec.volume_min, spec.volume_max, spec.volume_step
        return ContractSpec(
            contract_size=float(cs * rate),
            tick_size=float(tick_size),
            tick_value=float(tick_size * cs * rate),
            min_lot=float(vol_min),
            max_lot=float(vol_max),
            lot_step=float(vol_step),
            currency=self._currency(mode),
        )

    def curve(self, mode: str, instrument: str) -> RatchetCurve:
        limits = self._rt.store.get_risk_limits(instrument=instrument)
        try:
            rate = self._rt.account_rate_for_mode(mode)
        except Exception:
            rate = None
        return ratchet_curve(
            limits, self._currency(mode), units_per_usd=float(rate) if rate else None
        )

    # ------------------------------------------------------------------------------------------
    # Python Ratchet (live)
    # ------------------------------------------------------------------------------------------

    def _ratchet_position(
        self, pos: Any, origin: str, mode: str, spec: ContractSpec, rate: Decimal
    ) -> RatchetPosition:
        entry = float(pos.open_price)
        sl = _f(pos.stop_loss)
        ctx = getattr(self._rt.autopilot, "_trade_context_by_pos_id", {}).get(pos.id) or {}
        initial_sl = _f(ctx.get("initialStopLoss")) or _f(ctx.get("stopLoss"))
        if initial_sl is None:
            track = self._rt.autopilot.position_tracks.get(pos.id)
            dist = getattr(track, "initial_sl_dist", None)
            if dist is not None and dist > 0:
                initial_sl = entry - float(dist) if pos.side == "buy" else entry + float(dist)
            elif sl is not None and (entry - sl) * (1 if pos.side == "buy" else -1) > 0:
                initial_sl = sl
        vol = float(pos.volume)
        open_comm = abs(_f(getattr(pos, "commission", 0)) or 0.0)
        close_usd = self._rt.close_commission_usd_for_mode(mode, Decimal(str(pos.volume)))
        close_comm = float(close_usd * rate) if close_usd is not None else open_comm
        return RatchetPosition(
            ticket=str(pos.id),
            side=pos.side,
            entry=entry,
            volume=vol,
            sl=sl,
            tp=_f(pos.take_profit),
            initial_sl=initial_sl,
            origin=origin,
            commission_rt_money=open_comm + close_comm,
            swap_money=_f(getattr(pos, "swap", 0)) or 0.0,
        )

    async def apply_ratchet(
        self, tick: TickSnapshot, positions: Sequence[Any], *, mode: str
    ) -> list[str]:
        """One ratchet pass for every position of the ticked instrument (no LLM).

        The account is captured before the first broker call: if an account switch lands while
        an SL modify is awaited, the rest of the pass stops and nothing is filed under the new
        account.
        """
        executed: list[str] = []
        account = self.account_id()
        gw_account = self.gateway_account_id()
        rate = self._rt.account_rate_for_mode(mode)
        if rate is None:
            return executed
        tick_canon = normalize_instrument(tick.instrument)
        spec = self.contract_spec(mode, tick_canon, tick.point_digits)
        if spec is None:
            return executed
        curve = self.curve(mode, tick_canon)
        profile = get_instrument_profile(tick_canon)
        min_stop = float(max(profile.sl_plus_buffer, tick.spread_price))
        cache: _BarCache | None = None
        now_mono = time.monotonic()
        for pos in positions:
            if normalize_instrument(pos.instrument) != tick_canon:
                continue
            if self.account_id() != account:
                logger.info("Python Ratchet pass stopped: active account changed mid-pass")
                break
            try:
                # observe_positions (same tick, earlier) re-checks stale non-AI origins.
                origin = self._open_ids.get(str(pos.id)) or self.position_origin(
                    pos.id, getattr(pos, "comment", None)
                )
                allowed_manual = (
                    self.manual_ratchet_allowed(pos.id)
                    if origin in (ORIGIN_MANUAL, "EXTERNAL")
                    else False
                )
                if origin in (ORIGIN_MANUAL, "EXTERNAL") and not allowed_manual:
                    continue
                if origin == "PYTHON_BOT":
                    continue  # managed by its own Python bot (app.pybots), never by this ratchet
                self._ratchet_positions[str(pos.id)] = pos
                rpos = self._ratchet_position(pos, origin, mode, spec, rate)
                if origin == "EXTERNAL":
                    rpos = replace(rpos, origin="MANUAL")
                state = self._ratchet_state(pos.id, account)
                # The broker SL is the truth (a manual edit may have loosened it).
                state = replace(state, current_sl=rpos.sl)
                d = 1 if pos.side == "buy" else -1
                mark = float(tick.bid if d > 0 else tick.ask)
                floating_now = (mark - rpos.entry) * d * spec.money_per_price(rpos.volume)
                peak_now = max(state.peak_floating_money, floating_now, 0.0)
                # Load swings/reversal on the tick that first reaches Big Runner too.
                if state.phase == RatchetPhase.BIG_RUNNER or curve.is_big_runner(
                    peak_now, rpos.risk_money(spec)
                ):
                    cache = cache or self._bar_cache(tick)
                swings: tuple[float, ...] = ()
                reversal = False
                if cache is not None:
                    swings = cache.swing_lows if d > 0 else cache.swing_highs
                    reversal = cache.bear_reversal if d > 0 else cache.bull_reversal
                decision = on_tick(
                    state,
                    rpos,
                    TickInput(
                        bid=float(tick.bid),
                        ask=float(tick.ask),
                        swing_levels=tuple(swings),
                        reversal_confirmed=reversal,
                    ),
                    curve=curve,
                    spec=spec,
                    min_stop_distance_price=min_stop,
                    manual_ratchet_allowed=allowed_manual,
                )
                prev_phase = self._ratchet_phase_by_pos.get(str(pos.id))
                self._ratchet_phase_by_pos[str(pos.id)] = decision.phase
                big_entry = (
                    decision.phase == RatchetPhase.BIG_RUNNER
                    and prev_phase != RatchetPhase.BIG_RUNNER
                )
                if decision.close_position:
                    closed = await self._ratchet_close(pos, tick, decision.reason, gw_account)
                    if closed:
                        executed.append(f"{pos.id}:runner_close")
                    self._store_ratchet_state(
                        self._with_live_peak(decision.state, account), account=account
                    )
                    continue
                if decision.new_sl is None:
                    self._store_ratchet_state(decision.state, account=account)
                    if big_entry:
                        self._emit_big_runner(pos, decision.reason, spec, gw_account)
                    continue
                if mode == "real":
                    last = self._last_ratchet_at.get(str(pos.id), 0.0)
                    if now_mono - last < RATCHET_REAL_COOLDOWN_SECONDS:
                        self._store_ratchet_state(
                            _keep_applied(state, decision.state), account=account
                        )
                        continue
                new_sl_str = fmt_price(Decimal(str(decision.new_sl)), tick.point_digits)
                applied = await self._apply_sl(pos, new_sl_str, decision.reason)
                # track_peak may have raised the peak while the modify was awaited.
                if not applied:
                    self._store_ratchet_state(
                        self._with_live_peak(_keep_applied(state, decision.state), account),
                        account=account,
                    )
                    continue
                self._last_ratchet_at[str(pos.id)] = now_mono
                self._store_ratchet_state(
                    self._with_live_peak(decision.state, account), force=True, account=account
                )
                lock_txt = (
                    fmt_money(decision.lock_money, spec.currency)
                    if decision.lock_money is not None
                    else ""
                )
                self.emit(
                    "ratchet",
                    severity="warning" if big_entry else "info",
                    category="ratchet",
                    reason=(
                        decision.reason
                        + (". Runner besar aktif, SL mengikuti swing M15/H1" if big_entry else "")
                    ),
                    accountId=gw_account,
                    instrument=pos.instrument,
                    side=pos.side,
                    volume=str(pos.volume),
                    positionId=str(pos.id),
                    entryPrice=str(pos.open_price),
                    oldStopLoss=pos.stop_loss or "",
                    stopLoss=new_sl_str,
                    takeProfit=pos.take_profit or "",
                    lockedPnl=f"{decision.lock_money:.2f}"
                    if decision.lock_money is not None
                    else None,
                    currency=spec.currency,
                    changeKind="sl_plus",
                    source="autopilot",
                    ratchetPhase=decision.phase.value,
                    reasonId=decision.reason_id,
                )
                self.record_decision(
                    "RATCHET", decision.reason + (f" ({lock_txt})" if lock_txt else "")
                )
                executed.append(f"{pos.id}:{decision.reason_id}->{new_sl_str}")
            except Exception as exc:
                self._log_ratchet_error(str(getattr(pos, "id", "?")), exc)
        return executed

    def exit_plan(self, pos: Any, tick: TickSnapshot, *, mode: str) -> list[dict[str, Any]] | None:
        """Chart levels of one position under the Autopilot's automatic exits: TP1 partial and
        the Python Ratchet steps, with the owner's current settings. Read-only.

        ``None`` = this position is not managed here (another instrument, a bot's position, no
        account rate); an empty list = managed, but no automatic rule is active.
        """
        pid = str(pos.id)
        inst = normalize_instrument(pos.instrument)
        origin = self._open_ids.get(pid) or self.position_origin(
            pid, getattr(pos, "comment", None)
        )
        if inst != normalize_instrument(tick.instrument) or origin == "PYTHON_BOT":
            return None
        spec = self.contract_spec(mode, inst, tick.point_digits)
        rate = self._rt.account_rate_for_mode(mode)
        if spec is None or rate is None:
            return None
        cfg = self._rt.store.get_autopilot_config()
        if not cfg.enabled or self._rt.kill_switch.is_halted():
            return []
        out: list[dict[str, Any]] = []
        d = 1 if pos.side == "buy" else -1
        entry = float(pos.open_price)

        def add(kind: str, price: float, **fields: Any) -> None:
            out.append(
                {
                    "kind": kind,
                    "price": round(price, tick.point_digits),
                    "newStopLoss": None,
                    "closeVolume": None,
                    "done": False,
                    "estimated": False,
                    **fields,
                }
            )

        plan = self._partial_plans.get(pid)
        if plan and (cfg.allow_close_position or plan.get("done")):
            tp1 = float(plan["tp1"])
            tp = _f(pos.take_profit)
            opened, now = _dec(plan.get("openVolume")), _dec(pos.volume)
            done = opened is not None and now is not None and now < opened
            if done or tp is None or (tp - tp1) * d > 0:
                add("partial", tp1, closeVolume=float(plan["closeVolume"]), done=done)
        manual = origin in (ORIGIN_MANUAL, "EXTERNAL")
        allowed = manual and self.manual_ratchet_allowed(pid)
        if cfg.fast_profit_guard and cfg.allow_modify_sltp and (allowed or not manual):
            rpos = self._ratchet_position(pos, origin, mode, spec, rate)
            if origin == "EXTERNAL":
                rpos = replace(rpos, origin="MANUAL")
            for lv in preview_levels(
                self._ratchet_state(pid),
                rpos,
                curve=self.curve(mode, inst),
                spec=spec,
                spread=float(tick.spread_price),
                min_stop_distance_price=float(
                    max(get_instrument_profile(inst).sl_plus_buffer, tick.spread_price)
                ),
                manual_ratchet_allowed=allowed,
            ):
                add(
                    lv.kind,
                    lv.price,
                    newStopLoss=round(lv.new_sl, tick.point_digits),
                    done=lv.done,
                    estimated=lv.kind == "runner",
                )
        return sorted(out, key=lambda lv: (float(lv["price"]) - entry) * d)

    def _log_ratchet_error(self, position_id: str, exc: BaseException) -> None:
        """A failing ratchet pass is visible in the log (once a minute per position)."""
        now_mono = time.monotonic()
        last = self._ratchet_error_logged_at.get(position_id)
        if last is not None and now_mono - last < RATCHET_ERROR_LOG_SECONDS:
            logger.debug("Python Ratchet skipped on %s: %s", position_id, exc)
            return
        self._ratchet_error_logged_at[position_id] = now_mono
        logger.warning("Python Ratchet gagal memproses posisi #%s: %s", position_id, exc)

    def track_peak(self, tick: TickSnapshot, *, mode: str) -> int:
        """Record the floating peak of known positions without touching the broker.

        The autopilot drops ticks while a ratchet pass awaits a broker modify. A spike in that
        window used to vanish, so the next pass locked less than the real peak. This runs on
        those dropped ticks (sync, no I/O) and raises only the in-memory peak; the next pass
        moves the SL from it. Returns the number of peaks raised.
        """
        rate = self._rt.account_rate_for_mode(mode)
        if rate is None or not self._ratchet_positions:
            return 0
        tick_canon = normalize_instrument(tick.instrument)
        spec = self.contract_spec(mode, tick_canon, tick.point_digits)
        if spec is None:
            return 0
        account = self.account_id()
        raised = 0
        for pid, pos in list(self._ratchet_positions.items()):
            if normalize_instrument(pos.instrument) != tick_canon:
                continue
            st = self._ratchet.get((account, pid))
            if st is None:
                continue
            d = 1 if pos.side == "buy" else -1
            mark = float(tick.bid if d > 0 else tick.ask)
            floating = (mark - float(pos.open_price)) * d * spec.money_per_price(
                float(pos.volume)
            )
            if floating > st.peak_floating_money:
                self._ratchet[(account, pid)] = replace(st, peak_floating_money=floating)
                raised += 1
        return raised

    def _emit_big_runner(
        self, pos: Any, reason: str, spec: ContractSpec, gw_account: str | None = None
    ) -> None:
        self.emit(
            "ratchet_big_runner",
            severity="warning",
            category="ratchet",
            reason=f"Python Ratchet masuk fase Big Runner pada #{pos.id}: {reason}",
            accountId=gw_account,
            instrument=pos.instrument,
            positionId=str(pos.id),
            side=pos.side,
            volume=str(pos.volume),
            currency=spec.currency,
            source="autopilot",
        )

    async def _apply_sl(self, pos: Any, new_sl: str, reason: str) -> bool:
        cid = f"rt-{uuid.uuid4().hex[:10]}"
        reason_txt = f"Python Ratchet: {reason}"[:200]
        if pos.sltp_order_id:
            decision, ack = await self._rt.modify_order_guarded(
                pos.sltp_order_id,
                TradingModifyOrderRequest(stopLoss=new_sl),
                source="autopilot",
                client_request_id=cid,
                reason=reason_txt,
            )
        else:
            decision, ack = await self._rt.place_order_guarded(
                TradingPlaceOrderRequest(
                    instrument=pos.instrument,
                    orderType="sltp",
                    positionId=pos.id,
                    stopLoss=new_sl,
                    takeProfit=pos.take_profit,
                ),
                source="autopilot",
                client_request_id=cid,
                reason=reason_txt,
            )
        if not decision.allowed or ack is None or ack.status in ("rejected", "failed"):
            return False
        self._rt.autopilot.record_position_sltp_change(
            pos.id, stop_loss=new_sl, take_profit=pos.take_profit, reason=reason_txt
        )
        return True

    async def _ratchet_close(
        self, pos: Any, tick: TickSnapshot, reason: str, gw_account: str | None = None
    ) -> bool:
        try:
            ack = await self._rt.close_position_guarded(
                pos.id,
                quote=tick,
                source="autopilot",
                client_request_id=f"rt-close-{uuid.uuid4().hex[:8]}",
                reason=f"Python Ratchet: {reason}"[:200],
            )
        except Exception as exc:
            logger.warning("Python Ratchet runner close failed on %s: %s", pos.id, exc)
            return False
        ok = ack.status not in ("rejected", "failed")
        if ok:
            self.emit(
                "ratchet_runner_closed",
                severity="warning",
                category="ratchet",
                reason=reason,
                accountId=gw_account,
                instrument=pos.instrument,
                positionId=str(pos.id),
                side=pos.side,
                volume=str(pos.volume),
                source="autopilot",
            )
            self.record_decision("RATCHET", reason)
        return ok

    # ------------------------------------------------------------------------------------------
    # Coupled TP release
    # ------------------------------------------------------------------------------------------

    def tp_release_floor(
        self,
        pos: Any,
        new_tp: str | None,
        proposed_sl: str | None,
        quote: TickSnapshot | None,
        *,
        mode: str,
    ) -> TpReleaseOutcome:
        """SL the AI must use when it removes/extends ``pos``'s TP.

        Allowed releases (or no release) keep the proposed SL. Otherwise the SL is auto-raised to
        the lock floor for the current peak in the same request; when that floor is beyond the
        live price the release is rejected.
        """
        if quote is None:
            return TpReleaseOutcome(proposed_sl, True, None)
        origin = self.position_origin(pos.id, getattr(pos, "comment", None))
        allowed_manual = self.manual_ratchet_allowed(pos.id)
        rate = self._rt.account_rate_for_mode(mode)
        spec = self.contract_spec(mode, normalize_instrument(pos.instrument), quote.point_digits)
        if rate is None or spec is None:
            return TpReleaseOutcome(proposed_sl, True, None)
        rpos = self._ratchet_position(pos, origin, mode, spec, rate)
        if origin == "EXTERNAL":
            rpos = replace(rpos, origin="MANUAL")
        state = self._ratchet_state(pos.id)
        d = 1 if pos.side == "buy" else -1
        mark = float(quote.bid if d > 0 else quote.ask)
        floating = (mark - rpos.entry) * d * spec.money_per_price(rpos.volume)
        peak = max(state.peak_floating_money, floating)
        verdict = validate_tp_release(
            rpos,
            _f(new_tp),
            _f(proposed_sl),
            peak,
            curve=self.curve(mode, normalize_instrument(pos.instrument)),
            spec=spec,
            live_spread=float(quote.ask - quote.bid),
            manual_ratchet_allowed=allowed_manual,
        )
        if verdict.allowed or verdict.required_sl is None:
            return TpReleaseOutcome(proposed_sl, True, None)
        required = verdict.required_sl
        if (mark - required) * d <= 0:
            # The floor is beyond the live price: the release cannot be protected right now.
            note = f"{verdict.reason}; harga live belum memberi ruang untuk SL tersebut"
            self.record_decision("RATCHET", note)
            return TpReleaseOutcome(proposed_sl, False, note)
        new_sl = fmt_price(Decimal(str(required)), quote.point_digits)
        note = (
            f"{verdict.reason}. Python Ratchet menaikkan SL ke {new_sl} dalam permintaan yang sama"
        )
        logger.info("Coupled TP release on %s: %s", pos.id, note)
        self.record_decision("RATCHET", note)
        return TpReleaseOutcome(new_sl, True, note)

    # ------------------------------------------------------------------------------------------
    # Sizing / slots / pyramiding / exits
    # ------------------------------------------------------------------------------------------

    async def size_entry(
        self,
        *,
        side: str,
        stop_loss: str | float,
        entry_price: str | float | None = None,
        add_on: bool = False,
        continuation_confirmed: bool = False,
        micro_structure: bool = False,
        atr_m5: float | None = None,
    ) -> SizingOutcome:
        """Volume for an AI/armed-plan entry from the risk mode; SKIP emits ``bucket_low``."""
        rt = self._rt
        adapter = rt.active_adapter()
        quote = rt.market_data.latest_tick
        if quote is None:
            return SizingOutcome(None, "no_quote", "Sizing menunggu quote realtime")
        inst = normalize_instrument(rt.market_data.instrument)
        spec = self.contract_spec(adapter.mode, inst, quote.point_digits)
        if spec is None:
            return SizingOutcome(None, "no_rate", "Sizing menunggu kurs akun")
        limits = rt.store.get_risk_limits(instrument=inst)
        account = await adapter.get_account(quote)
        equity = float(parse_decimal(account.equity))
        entry = _f(entry_price) or float(quote.ask if side == "buy" else quote.bid)
        sl = _f(stop_loss)
        if sl is None:
            return SizingOutcome(None, "sl_missing", "Sizing menolak setup tanpa SL")
        sl_dist = abs(entry - sl)
        spread = float(quote.spread_price)
        rate = rt.account_rate_for_mode(adapter.mode) or Decimal(1)
        close_usd = rt.close_commission_usd_for_mode(adapter.mode, Decimal("1"))
        rt_comm_per_lot = float(close_usd * rate * 2) if close_usd is not None else 0.0
        cost_per_lot = spread * spec.value_per_price_per_lot + rt_comm_per_lot
        cost_price = (
            cost_per_lot / spec.value_per_price_per_lot if spec.value_per_price_per_lot else 0
        )
        warnings: list[str] = []
        # SL sanity is advisory on the live desk: the hard SL rules belong to the guard.
        sanity = check_sl_sanity(sl_dist, cost_price, atr_m5, micro_structure=micro_structure)
        if sanity.verdict != "OK":
            warnings.append(sanity.reason)
            self.record_decision("WAIT", sanity.reason)
        risk_value = float(parse_decimal(limits.risk_value))
        mode_ = risk_mode(limits)
        if mode_ == RiskMode.FIXED_BUCKET:
            risk_value *= float(rate)  # riskValue is in USD; cent accounts size in cents
        # Bucket range: riskValue is the target, maxRiskPerTradeUsd the hard cap. Without an
        # explicit cap the minimum lot may take up to 2x the target (e.g. $1.50 / $3.00).
        if limits.max_risk_per_trade_usd:
            cap_money = float(parse_decimal(limits.max_risk_per_trade_usd) * rate)
        else:
            cap_money = 2.0 * risk_budget(equity, mode_, risk_value)
        if rt.store.get_autopilot_config().adaptive_lot_sizing:
            # The budget is the hard ceiling (no minimum-lot allowance above it) and the lot is
            # clamped to maxLotPerTrade. Both only tighten: the guard still checks every order.
            cap_money = min(cap_money, risk_budget(equity, mode_, risk_value))
            owner_max = float(parse_decimal(limits.max_lot_per_trade))
            if spec.min_lot <= owner_max < spec.max_lot:
                spec = replace(spec, max_lot=owner_max)
        if limits.max_risk_pct_of_equity:
            # Stricter only; a non-positive equity yields a zero cap and the entry is skipped.
            pct = float(parse_decimal(limits.max_risk_pct_of_equity))
            cap_money = min(cap_money, max(float(equity), 0.0) * pct / 100.0)
        sized = size_position(
            sl_dist, spec, equity, mode_, risk_value, cost_per_lot, max_risk_money=cap_money
        )
        if not sized.ok:
            self.record_decision("SKIP", sized.reason)
            self.emit(
                "bucket_low",
                severity="warning",
                category="system_health",
                reason=sized.reason,
                minLot=f"{spec.min_lot:g}",
                # riskAmount is the sizing target (bucket); the skip compares the risk at the
                # minimum lot (riskAtMinLot) with the hard cap (maxRiskAmount).
                riskAmount=f"{sized.budget_money:.2f}",
                maxRiskAmount=f"{sized.max_risk_money:.2f}",
                riskAtMinLot=f"{sized.risk_money:.2f}" if sized.risk_money > 0 else None,
                currency=spec.currency,
                reasonId=sized.reason_id,
            )
            return SizingOutcome(None, sized.reason_id, sized.reason, warnings=tuple(warnings))
        volume = sized.volume
        is_l2 = False
        if add_on:
            positions = await adapter.list_positions(quote)
            l1 = [
                p
                for p in positions
                if p.side == side and normalize_instrument(p.instrument) == inst
            ]
            # LockedProfit_L1 comes from the SL that sits at the broker right now (net of
            # spread, round-trip commission and swap), not from the ratchet memory: a loosened
            # or failed SL modify must not let L2 risk more than L1 really locks.
            locked = self.locked_profit_money(l1, spec, rate, spread, mode=adapter.mode)
            if not l1:
                locked = 0.0
            plan = plan_l2(locked, continuation_confirmed, sl_dist, spec, cost_per_lot)
            if not plan.allowed:
                self.record_decision("SKIP", plan.reason)
                return SizingOutcome(None, plan.reason_id, plan.reason, warnings=tuple(warnings))
            volume = min(volume, plan.max_volume)
            is_l2 = True
        exit_plan = plan_exits(volume, spec, opening_l2=is_l2)
        vol_str = _fmt_volume(volume, spec.lot_step)
        reason = sized.reason if not is_l2 else f"{sized.reason}; L2 piramida {vol_str} lot"
        self.record_decision("OPEN", reason)
        return SizingOutcome(vol_str, sized.reason_id, reason, exit_plan, tuple(warnings), is_l2)

    def locked_profit_money(
        self,
        positions: Sequence[Any],
        spec: ContractSpec,
        rate: Decimal,
        live_spread: float,
        *,
        mode: str,
    ) -> float:
        """Money the broker SLs of ``positions`` lock above true break-even (summed).

        A position without SL, or with an SL below true BE, contributes its negative lock (its
        remaining risk), so the sum is the combined worst case of the layer.
        """
        total = 0.0
        for p in positions:
            sl = _f(p.stop_loss)
            if sl is None:
                return float("-inf")
            d = 1 if p.side == "buy" else -1
            vol = float(p.volume)
            open_comm = abs(_f(getattr(p, "commission", 0)) or 0.0)
            close_usd = self._rt.close_commission_usd_for_mode(mode, Decimal(str(p.volume)))
            close_comm = float(close_usd * rate) if close_usd is not None else open_comm
            swap = abs(_f(getattr(p, "swap", 0)) or 0.0)
            be = true_be_price(
                float(p.open_price),
                p.side,
                live_spread,
                rt_commission_price(open_comm + close_comm, vol, spec),
                money_to_price(swap, vol, spec),
                0.0,
            )
            total += (sl - be) * d * spec.money_per_price(vol)
        return total

    def register_partial_plan(
        self,
        position_id: str,
        *,
        tp1: float,
        close_volume: str,
        side: str,
        open_volume: str | None = None,
    ) -> None:
        # One client_request_id per plan: a retry reuses it, so the broker/gateway can tell a
        # resend from a second TP1 close.
        self._partial_plans[str(position_id)] = {
            "tp1": tp1,
            "closeVolume": close_volume,
            "side": side,
            "done": False,
            "cid": f"tp1-{uuid.uuid4().hex[:8]}",
            "openVolume": open_volume,
            "unknown": False,
        }

    async def apply_partial_exits(self, tick: TickSnapshot, positions: Sequence[Any]) -> list[str]:
        """Close the TP1 slice of a PARTIAL exit plan once price reaches TP1 (no LLM)."""
        out: list[str] = []
        tick_canon = normalize_instrument(tick.instrument)
        now_mono = time.monotonic()
        for pos in positions:
            # Only the ticked instrument: an XAUUSD bid must never trigger a BTCUSD TP1.
            if normalize_instrument(pos.instrument) != tick_canon:
                continue
            plan = self._partial_plans.get(str(pos.id))
            if not plan or plan.get("done"):
                continue
            open_vol = _dec(plan.get("openVolume"))
            cur_vol = _dec(getattr(pos, "volume", None))
            if open_vol is not None and cur_vol is not None and cur_vol < open_vol:
                # The position already shrank below the plan's opening volume: the TP1 slice
                # went through (possibly on a call whose ack was lost). Never close it twice.
                plan["done"] = True
                plan["unknown"] = False
                self.record_decision(
                    "OPEN",
                    f"Exit Planner: volume #{pos.id} sudah berkurang ({cur_vol} dari "
                    f"{open_vol} lot), TP1 parsial dianggap selesai",
                )
                continue
            if plan.get("unknown"):
                # Outcome of the last close is unknown: no automatic resend (the broker may
                # already have executed it). Only the volume check above may settle it.
                continue
            if now_mono < float(plan.get("retryAt") or 0.0):
                continue
            d = 1 if pos.side == "buy" else -1
            mark = float(tick.bid if d > 0 else tick.ask)
            if (mark - float(plan["tp1"])) * d < 0:
                continue
            if open_vol is None and cur_vol is not None:
                plan["openVolume"] = str(cur_vol)
            cid = str(plan.get("cid") or "") or f"tp1-{uuid.uuid4().hex[:8]}"
            plan["cid"] = cid
            plan["done"] = True
            try:
                ack = await self._rt.close_position_guarded(
                    pos.id,
                    volume=Decimal(str(plan["closeVolume"])),
                    quote=tick,
                    source="autopilot",
                    client_request_id=cid,
                    reason=f"Exit Planner TP1 parsial {plan['closeVolume']} lot",
                )
            except Exception as exc:
                logger.warning("Partial TP1 close outcome unknown on %s: %s", pos.id, exc)
                plan["done"] = False
                plan["unknown"] = True
                self.record_decision(
                    "WAIT",
                    f"Exit Planner: hasil penutupan {plan['closeVolume']} lot #{pos.id} di TP1 "
                    "tidak diketahui; tidak dikirim ulang otomatis, menunggu volume posisi "
                    "terverifikasi",
                )
                continue
            if ack.status in ("rejected", "failed"):
                # Definitive refusal: retry later with the same request id (no order spam).
                plan["done"] = False
                plan["retryAt"] = now_mono + PARTIAL_RETRY_SECONDS
                self.record_decision(
                    "WAIT",
                    f"Exit Planner gagal menutup {plan['closeVolume']} lot #{pos.id} di TP1; "
                    f"coba lagi dalam {PARTIAL_RETRY_SECONDS:.0f} detik",
                )
                continue
            self.record_decision(
                "OPEN", f"Exit Planner menutup {plan['closeVolume']} lot #{pos.id} di TP1"
            )
            out.append(f"{pos.id}:tp1_partial")
        return out

    # ------------------------------------------------------------------------------------------
    # Self audit / re-evaluation (deep_audit_and_reeval)
    # ------------------------------------------------------------------------------------------

    def _failed_ai_trades(self, limit: int = 2) -> list[dict[str, Any]]:
        # The loss streak is counted per instrument: audit the instrument whose streak tripped.
        streak_inst = self.snapshot().loss_streak_instrument
        trades = [
            t
            for t in self._recent_ai_trades
            if (_f(t.get("pnlUsd")) or 0.0) < 0
            and (
                not streak_inst
                or normalize_instrument(str(t.get("instrument") or streak_inst)) == streak_inst
            )
        ]
        if len(trades) >= limit:
            return trades[-limit:]
        rows: list[Any] = []
        fn = getattr(self._rt, "ai_journal_entries", None)
        try:
            rows = (
                list(fn(limit=20))
                if callable(fn)
                else self._rt.store.list_trade_journal(mode=self._rt.active_mode, limit=20)
            )
        except Exception:
            rows = []
        out: list[dict[str, Any]] = []
        for r in rows:
            row = dict(r) if isinstance(r, Mapping) else getattr(r, "__dict__", {})
            pnl = _f(row.get("pnlUsd", row.get("pnl_usd")))
            if pnl is not None and pnl < 0:
                out.append(_camel_trade(row))
            if len(out) >= limit:
                break
        return list(reversed(out))

    def _diagnostic(self, hours: int, failed: list[dict[str, Any]]) -> dict[str, Any]:
        symbol = self._rt.market_data.instrument
        trades = [
            {
                "side": t.get("side"),
                "entry": _f(t.get("entryPrice")),
                "sl": _f(t.get("stopLoss")),
                "tp": _f(t.get("takeProfit")),
                "openedAt": t.get("openedAt"),
                "closedAt": t.get("closedAt"),
                "exitPrice": _f(t.get("exitPrice")),
                "pnl": _f(t.get("pnlUsd")),
            }
            for t in failed
            if _f(t.get("entryPrice")) is not None
        ]
        service = getattr(getattr(self._rt, "backtest", None), "service", None)
        diag_fn = getattr(service, "diagnostic_backtest", None)
        if callable(diag_fn):
            try:
                result = diag_fn(symbol, hours, trades)
                if isinstance(result, dict):
                    return result
            except Exception as exc:
                logger.info("Backtest diagnostic unavailable, using live candles: %s", exc)
        return self._live_diagnostic(hours, trades)

    def _live_diagnostic(self, hours: int, trades: list[dict[str, Any]]) -> dict[str, Any]:
        from app.backtest.bars import Bar, resample
        from app.backtest.diagnostic import run_diagnostic

        md = self._rt.market_data
        profile = get_instrument_profile(md.instrument)

        def bars(tf: str, count: int) -> list[Bar]:
            try:
                items = md.get_candles(tf, count=count).items  # type: ignore[arg-type]
            except Exception:
                return []
            return [
                Bar(b.time, float(b.open), float(b.high), float(b.low), float(b.close))
                for b in items
            ]

        m5 = bars("M5", hours * 12)
        m15 = bars("M15", 200)
        h1 = resample(m15, 3600) if m15 else []
        try:
            return run_diagnostic(
                symbol=normalize_instrument(md.instrument),
                hours=hours,
                m5=m5,
                m15=m15,
                h1=h1,
                failed_trades=[t for t in trades if t.get("entry") is not None],
                default_spread=float(profile.default_max_spread),
                digits=profile.point_digits,
            )
        except Exception as exc:
            logger.info("Live diagnostic failed: %s", exc)
            return {"symbol": md.instrument, "hours": hours, "error": str(exc)}

    @staticmethod
    def _audit_hours(failed: list[dict[str, Any]], now: datetime) -> int:
        oldest: datetime | None = None
        for t in failed:
            raw = t.get("openedAt") or t.get("closedAt")
            try:
                ts = datetime.fromisoformat(str(raw).replace("Z", "+00:00")) if raw else None
            except ValueError:
                ts = None
            if ts is not None:
                ts = ts if ts.tzinfo else ts.replace(tzinfo=UTC)
                oldest = ts if oldest is None or ts < oldest else oldest
        if oldest is None:
            return 12
        hrs = int((now - oldest).total_seconds() // 3600) + 1
        return max(AUDIT_MIN_HOURS, min(AUDIT_MAX_HOURS, hrs))

    def _update_regime_score(self, diag: Mapping[str, Any]) -> None:
        market = diag.get("market") if isinstance(diag.get("market"), Mapping) else diag
        ci = _f(market.get("choppinessIndex", market.get("choppiness")))
        whip = _f(market.get("whipsawIndex", market.get("whipsaw")))
        if ci is None and whip is None:
            return
        score = 1.0
        if ci is not None:
            score -= max(0.0, min(1.0, (ci - 38.2) / (61.8 - 38.2))) * 0.6
        if whip is not None:
            score -= max(0.0, min(1.0, whip)) * 0.4
        self.regime_eligibility_score = round(max(0.0, min(1.0, score)), 3)

    async def run_deep_task(self, invoke: DeepInvoke, now: datetime | None = None) -> str | None:
        """SELF_AUDIT or RE_EVALUATION: diagnostic (0 tokens) + one deep AI call."""
        if self._deep_lock.locked():
            return None
        async with self._deep_lock:
            ts = now or utc_now()
            snap = self.snapshot(ts)
            if snap.state == BotState.SELF_AUDIT:
                return await self._self_audit(invoke, ts)
            if snap.state == BotState.RE_EVALUATION:
                return await self._reevaluate(invoke, ts)
            return None

    async def _self_audit(self, invoke: DeepInvoke, now: datetime) -> str:
        failed = self._failed_ai_trades(2)
        hours = self._audit_hours(failed, now)
        diag = self._diagnostic(hours, failed)
        self._update_regime_score(diag)
        payload = json.dumps(
            {
                "task": "self_audit",
                "instrument": self.snapshot().loss_streak_instrument
                or self._rt.market_data.instrument,
                "failedTrades": failed,
                "diagnostic": diag,
                "consecutiveAiLosses": self.snapshot().consecutive_ai_losses,
            },
            default=str,
        )
        try:
            meta = await invoke(AUDIT_SYSTEM_PROMPT, payload, task_role=ROLE_DEEP_AUDIT)
        except Exception as exc:
            self._deep_failure(exc)
            return "audit_failed"
        self.note_llm_call(LlmRole.DEEP_AUDIT_AND_REEVAL, meta)
        data = parse_json_object(str(meta.get("content") or "")) or {}
        raw_cls = str(data.get("classification") or "").strip().upper()
        reasoning = str(data.get("reasoning") or "").strip()
        try:
            audit_cls = AuditClass(raw_cls)
        except ValueError:
            audit_cls = AuditClass.REGIME_MISMATCH
            reasoning = (
                f"Jawaban audit AI tidak terbaca ({raw_cls or 'kosong'}); Autopilot memilih "
                "COOLDOWN rezim sebagai jalur aman. " + reasoning
            ).strip()
        correction = str(data.get("playbookCorrection") or "").strip()
        note = correction if audit_cls == AuditClass.EXECUTION_ERROR and correction else reasoning
        self.record_decision(
            "AUDIT",
            f"Audit AI: {audit_cls.value} - {reasoning or '-'}",
            role=str(meta.get("role") or ROLE_DEEP_AUDIT),
            model=str(meta.get("routerModel") or meta.get("modelName") or "") or None,
            effort=str(meta.get("effort") or "") or None,
        )
        self.feed(AuditResult(audit_cls, note), now)
        # Every audit result is persisted (classification, reason, time); only EXECUTION_ERROR
        # carries a temporary playbook correction, with the expiry the state machine applied.
        after = self.snapshot(now)
        expires_at: datetime | None = None
        text = reasoning or f"Audit AI: {audit_cls.value}"
        if audit_cls == AuditClass.EXECUTION_ERROR:
            text = correction or reasoning or "Koreksi eksekusi dari audit AI"
            if after.playbook_corrections:
                expires_at = after.playbook_corrections[-1].expires_at
        await self._store_playbook(
            text,
            failed,
            diag,
            classification=audit_cls.value,
            reasoning=reasoning,
            correction=text if audit_cls == AuditClass.EXECUTION_ERROR else None,
            expires_at=expires_at,
            cooldown_until=after.until,
            consecutive_losses=after.consecutive_ai_losses,
        )
        return audit_cls.value

    async def _store_playbook(
        self,
        text: str,
        failed: list[dict[str, Any]],
        diag: Mapping[str, Any],
        *,
        classification: str = "EXECUTION_ERROR",
        reasoning: str = "",
        correction: str | None = None,
        expires_at: datetime | None = None,
        cooldown_until: datetime | None = None,
        consecutive_losses: int | None = None,
    ) -> None:
        context = {
            "accountId": self.account_id(),
            "instrument": self._rt.market_data.instrument,
            "source": "self_audit",
            "classification": classification,
            "reasoning": reasoning,
            "playbookCorrection": correction,
            "failedTradeIds": [t.get("positionId") for t in failed],
            "failedInstruments": sorted(
                {str(t.get("instrument")) for t in failed if t.get("instrument")}
            ),
            "consecutiveAiLosses": consecutive_losses,
            "cooldownUntil": cooldown_until.isoformat() if cooldown_until else None,
            "expiresAt": expires_at.isoformat() if expires_at else None,
            "expiresInHours": 24,
            "diagnosticFlags": diag.get("flagCounts") if isinstance(diag, Mapping) else None,
        }
        try:
            res = self.playbook_rule_sink(text, context)
            if inspect.isawaitable(res):
                await res
        except Exception as exc:
            logger.warning("Playbook correction sink failed: %s", exc)

    async def _reevaluate(self, invoke: DeepInvoke, now: datetime) -> str:
        recent = [dict(t) for t in list(self._recent_ai_trades)[-3:]]
        diag = self._diagnostic(REEVAL_HOURS, [t for t in recent if (_f(t.get("pnlUsd")) or 0) < 0])
        self._update_regime_score(diag)
        payload = json.dumps(
            {
                "task": "re_evaluation",
                "instrument": self._rt.market_data.instrument,
                "recentAiTrades": recent,
                "diagnostic": diag,
                "lastAudit": self.snapshot().last_audit,
                "regimeEligibilityScore": self.regime_eligibility_score,
            },
            default=str,
        )
        try:
            meta = await invoke(REEVAL_SYSTEM_PROMPT, payload, task_role=ROLE_DEEP_AUDIT)
        except Exception as exc:
            self._deep_failure(exc)
            return "reeval_failed"
        self.note_llm_call(LlmRole.DEEP_AUDIT_AND_REEVAL, meta)
        data = parse_json_object(str(meta.get("content") or "")) or {}
        healthy_raw = data.get("healthy")
        healthy = healthy_raw is True or str(healthy_raw).strip().lower() in ("true", "yes", "1")
        reasoning = str(data.get("reasoning") or "").strip()
        self.record_decision(
            "REEVAL",
            f"Audit ulang AI: {'sehat' if healthy else 'belum sehat'} - {reasoning or '-'}",
            role=str(meta.get("role") or ROLE_DEEP_AUDIT),
            model=str(meta.get("routerModel") or meta.get("modelName") or "") or None,
            effort=str(meta.get("effort") or "") or None,
        )
        self.feed(ReevalResult(healthy, reasoning), now)
        return "healthy" if healthy else "unhealthy"

    def _deep_failure(self, exc: BaseException) -> None:
        """Back off with the model-retry schedule; a generic failure is retried the same way."""
        if isinstance(exc, AIInvokeError) and exc.hold_state:
            self.note_llm_failure(LlmRole.DEEP_AUDIT_AND_REEVAL, exc)
            return
        if isinstance(exc, AIInvokeError) and exc.category == "timeout":
            self.note_llm_timeout(LlmRole.DEEP_AUDIT_AND_REEVAL, exc)
        self.feed(AllModelsFailed())
        self.record_decision("HOLD", f"Panggilan audit AI gagal: {exc}")


def _keep_applied(prev: PositionGuardState, nxt: PositionGuardState) -> PositionGuardState:
    """Keep the new peak but not an SL that was not applied at the broker."""
    return replace(
        prev,
        peak_floating_money=max(prev.peak_floating_money, nxt.peak_floating_money),
        runner_floor_money=nxt.runner_floor_money
        if nxt.phase == RatchetPhase.BIG_RUNNER
        else prev.runner_floor_money,
        phase=nxt.phase,
    )


def _fmt_volume(volume: float, step: float) -> str:
    text = f"{step:.10f}".rstrip("0")
    decimals = len(text.split(".")[1]) if "." in text else 0
    return f"{volume:.{max(2, decimals)}f}"


def _camel_trade(row: Mapping[str, Any]) -> dict[str, Any]:
    def g(*keys: str) -> Any:
        for k in keys:
            if k in row and row[k] is not None:
                return row[k]
        return None

    return {
        "positionId": g("positionId", "position_id"),
        "side": g("side"),
        "volume": g("volume"),
        "entryPrice": g("entryPrice", "entry_price"),
        "exitPrice": g("exitPrice", "exit_price"),
        "stopLoss": g("stopLoss", "stop_loss"),
        "takeProfit": g("takeProfit", "take_profit"),
        "pnlUsd": g("pnlUsd", "pnl_usd"),
        "closeKind": g("closeKind", "close_kind"),
        "exitReason": g("exitReason", "exit_reason"),
        "strategyTag": g("strategyTag", "strategy_tag"),
        "planKind": g("planKind", "plan_kind"),
        "mistakeTags": g("mistakeTags", "mistake_tags"),
        "openedAt": g("openedAt", "opened_at"),
        "closedAt": g("closedAt", "closed_at"),
    }


__all__ = [
    "AUDIT_SYSTEM_PROMPT",
    "REEVAL_SYSTEM_PROMPT",
    "AutopilotDesk",
    "PlaybookRuleSink",
    "SizingOutcome",
    "parse_json_object",
]
