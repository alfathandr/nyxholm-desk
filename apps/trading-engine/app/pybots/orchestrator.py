"""BotOrchestrator: runs MM Hunter, Hyper Scalper and Trend Runner as independent asyncio tasks.

Per cycle each bot (1) manages its own open positions (shadow SL/TP simulation, broker
reconciliation, strategy exits, BE+/trailing), then (2) if enabled and not paused, scans its
instruments for a new entry through the shared gates, sub-limits and conflict policy.

State that must survive restarts (enabled, mode, paused, cooldown, day halt, streak, config) is
in SQLite. On start the orchestrator reconciles open positions and UNKNOWN orders per bot before
the first loop iteration, and never turns on a bot that was off or paused.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from pydantic import ValidationError

from app.instruments import (
    SUPPORTED_INSTRUMENTS,
    get_instrument_profile,
    is_supported_instrument,
    normalize_instrument,
)
from app.ledger.origins import ORIGIN_PYTHON_BOT, make_comment_tag, parse_comment_tag
from app.pybots import insights, lab, recovery
from app.pybots.autopilot_guard import AutopilotGuard
from app.pybots.config import (
    ACCOUNT_PROFILES,
    BOT_IDS,
    BOT_NAMES,
    BOT_SHORT,
    STRATEGY_VERSION,
    BotConfig,
    ConfigError,
    EffectiveConfig,
    _fmt_errors,
    _route_flat,
    canonical_override_key,
    check_against_global,
    config_diff,
    config_schema,
    deep_merge,
    default_config,
    effective_config,
    in_windows,
    resolved_behaviour,
    section_model,
    structured_errors,
    validate_config,
)
from app.pybots.coordination import (
    CoordinationConfig,
    coordination_schema,
    effective_coordination,
    loosened_for_live,
    priority_rank,
)
from app.pybots.execution import ExecutionBridge, OwnershipViolation, pnl_usd
from app.pybots.exit_plan import exit_plan
from app.pybots.mandates import Mandates
from app.pybots.market import MarketDataHub, Quote
from app.pybots.regime import RegimeSnapshot, SharedRegimeEngine
from app.pybots.store import PyBotStore
from app.pybots.strategies import (
    ENTRY,
    EntrySignal,
    ManageAction,
    Skip,
    StrategyContext,
    manage_actions,
    r_multiple,
    reverse_signal,
    script_be_price,
    trend_runner_pyramid,
)
from app.risk.guard import account_units_per_usd
from app.timeutil import wib_date_str, wib_day_start, wib_now

logger = logging.getLogger("nyxholm.pybots")

# Can a non-shadow bot execute on an instrument other than the engine's active one?
# Both demo_sim and live execute automatically on every instrument toggled ON for the bot
# (still subject to broker symbol mapping, spec, and live tick stream availability).
MULTI_INSTRUMENT_EXECUTION = {"demo_sim": True, "live": True}

INTERVALS = {"hyper_scalper": 2.0, "mm_hunter": 5.0, "trend_runner": 15.0}
FAST_GUARD_SECONDS = 5.0
# Hyper Scalper with an open position: armed trailing / time-stops are checked every second.
SCALPER_FAST_GUARD_SECONDS = 1.0
# MM Hunter with an open position: its trailing stop needs a shorter step than the scan.
MM_FAST_GUARD_SECONDS = 2.0
# Oldest quote a position is still managed on (entries keep the strict filters.maxQuoteAgeMs).
MANAGE_MAX_QUOTE_AGE_MS = 15_000
# A partial close without an answer is not sent again before this long.
PARTIAL_UNKNOWN_HOLD_SECONDS = 60.0
SKIP_AUDIT_THROTTLE_SECONDS = 60.0
RECONCILE_INTERVAL_SECONDS = 30.0
DEAL_WAIT_SECONDS = 60.0


def daily_halt_applies(risk: Any, mode: str) -> bool:
    """Halt rugi harian aktif hanya bila saklar menyala DAN mode bot terdaftar."""
    return bool(risk.enableDailyLossHalt) and mode in risk.dailyHaltAppliesToExecutionModes


def risk_loosened(old: Any, new: Any) -> list[str]:
    """Human-readable list of risk settings that became weaker (see B4)."""
    out: list[str] = []
    if new.maxDailyLossUsd > old.maxDailyLossUsd:
        out.append(f"maxDailyLossUsd naik {old.maxDailyLossUsd} -> {new.maxDailyLossUsd}")
    if old.enableDailyLossHalt and not new.enableDailyLossHalt:
        out.append("enableDailyLossHalt dimatikan")
    if "live" in old.dailyHaltAppliesToExecutionModes and (
        "live" not in new.dailyHaltAppliesToExecutionModes
    ):
        out.append("dailyHaltAppliesToExecutionModes tidak lagi memuat live")
    if new.riskPerTradeUsd > old.riskPerTradeUsd:
        out.append(f"riskPerTradeUsd naik {old.riskPerTradeUsd} -> {new.riskPerTradeUsd}")
    old_lot = old.maxLot if old.maxLot is not None else float("inf")
    new_lot = new.maxLot if new.maxLot is not None else float("inf")
    if new_lot > old_lot:
        out.append(f"maxLot naik {old.maxLot} -> {new.maxLot}")
    # A fixed lot pins the size. Raising it, clearing it or enabling adaptiveLot loosens it.
    if old.fixedLot and not old.adaptiveLot:
        new_fixed = new.fixedLot if new.fixedLot and not new.adaptiveLot else float("inf")
        if min(new_fixed, new_lot) > min(old.fixedLot, old_lot):
            out.append(f"lot bisa melebihi fixedLot {old.fixedLot} (fixedLot/adaptiveLot berubah)")
    if new.maxOpenPositions > old.maxOpenPositions:
        out.append(f"maxOpenPositions naik {old.maxOpenPositions} -> {new.maxOpenPositions}")
    if new.maxPositionsPerInstrument > old.maxPositionsPerInstrument:
        out.append(
            f"maxPositionsPerInstrument naik {old.maxPositionsPerInstrument} -> "
            f"{new.maxPositionsPerInstrument}"
        )
    if old.maxRiskPctOfEquity is not None and (
        new.maxRiskPctOfEquity is None or new.maxRiskPctOfEquity > old.maxRiskPctOfEquity
    ):
        out.append(
            f"maxRiskPctOfEquity {old.maxRiskPctOfEquity} -> {new.maxRiskPctOfEquity} (longgar)"
        )
    if old.countExternalPositions and not new.countExternalPositions:
        out.append("countExternalPositions dimatikan (posisi manual tidak lagi membatasi bot)")
    widened = new.positionLimitScope != old.positionLimitScope
    if old.positionLimitScope == "all_instruments" and widened:
        out.append("positionLimitScope all_instruments -> per_instrument (jatah posisi naik)")
    return out


def _pyramid_loosened(old: Any, new: Any) -> bool:
    """Accepts a raw strategy dict (base config) or a validated strategy model (effective)."""

    def get(x: Any) -> str:
        key = "pyramidBelowMinLot"
        value = x.get(key) if isinstance(x, dict) else getattr(x, key, None)
        return str(value or "skip")

    return get(old) == "skip" and get(new) == "round_up_if_risk_ok"


def _by_reason(text: str, reason: str) -> str:
    """Audit message ``text: reason``; an empty (optional) reason leaves just ``text``."""
    return (f"{text}: {reason.strip()}" if reason and reason.strip() else text)[:300]


def _live_halt_active(risk: Any) -> bool:
    return daily_halt_applies(risk, "live")


STATUSES = ("OFF", "SCANNING", "IN_POSITION", "COOLDOWN", "PAUSED", "DAY_HALTED", "ERROR")

# Broker reads right after a bot modify may still show the old level.
STALE_READ_SECONDS = 30.0

DEFAULT_COORDINATION: dict[str, Any] = CoordinationConfig().model_dump()


class LifecycleError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat()


def _parse(iso: str | None) -> float | None:
    if not iso:
        return None
    return datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp()


class PyBotsEngine:
    def __init__(self, runtime: Any) -> None:
        self._rt = runtime
        self.store = PyBotStore(runtime.store)
        self.hub = MarketDataHub(runtime)
        self.regime = SharedRegimeEngine(self.hub)
        self.bridge = ExecutionBridge(runtime, self.store)
        self._configs: dict[str, tuple[BotConfig, int]] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._skip_seen: dict[tuple[str, str, str], float] = {}
        self._last_signal: dict[str, str] = {}
        self._min_lot_block: dict[tuple[str, str], dict[str, Any]] = {}
        self._sl_reject_audit_at: dict[str, float] = {}
        self._excursion_at: dict[str, float] = {}  # row id -> newest price already looked at
        self._partial_unknown: dict[str, float] = {}  # row id -> partial sent, outcome unknown
        self._running = False
        self._listener_installed = False
        self.mandates = Mandates(self)
        self.reconciled_at: str | None = None
        self._reconcile_lock = asyncio.Lock()
        self._gone_since: dict[str, float] = {}
        self._unknown_alerted: set[str] = set()
        # client order id -> broker positions that may be the unexplained order (last reconcile)
        self.hold_suspects: dict[str, list[dict[str, Any]]] = {}
        self.quote_counters: dict[tuple[str, str], dict[str, Any]] = {}
        self._error_notified: dict[str, float] = {}
        self.ensure_defaults()
        self.guard = AutopilotGuard(self)

    # ------------------------------------------------------------------------------------------
    # config
    # ------------------------------------------------------------------------------------------

    def ensure_defaults(self) -> None:
        for bot in BOT_IDS:
            got = self.store.get_config(bot)
            if got is None:
                cfg = default_config(bot)
                self.store.save_config(
                    bot,
                    cfg,
                    diff=[],
                    updated_by="system",
                    reason="default awal",
                    expected_revision=None,
                )
                self.store.audit(bot, "CONFIG_CHANGED", "config default revisi 1 dibuat")
            self._load(bot)
        if self.store.get_coordination() is None:
            self.store.save_coordination(dict(DEFAULT_COORDINATION), "system")

    def _load(self, bot: str) -> tuple[BotConfig, int]:
        got = self.store.get_config(bot)
        assert got is not None  # noqa: S101 - ensure_defaults ran
        raw, rev = got
        try:
            cfg = validate_config(bot, raw)
        except ConfigError as exc:
            logger.error("Stored config of %s invalid (%s); using defaults", bot, exc)
            cfg = validate_config(bot, default_config(bot))
        self._configs[bot] = (cfg, rev)
        return cfg, rev

    def config(self, bot: str) -> tuple[BotConfig, int]:
        return self._configs.get(bot) or self._load(bot)

    def _check_bot(self, bot: str) -> None:
        if bot not in BOT_IDS:
            raise LifecycleError(404, "bot_not_found", f"botId tidak dikenal: {bot}")

    def update_config(
        self,
        bot: str,
        patch: dict[str, Any],
        *,
        updated_by: str,
        reason: str,
        replace: bool = False,
        confirm_live: bool = False,
        dry_run: bool = False,
        agent: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self._check_bot(bot)
        cfg, rev = self.config(bot)
        current = cfg.model_dump()
        ignored = [k for k in patch if k in ("enabled", "executionMode", "botId")]
        patch = {k: v for k, v in patch.items() if k not in ("enabled", "executionMode", "botId")}
        if replace:
            base = default_config(bot)
            merged = deep_merge(base, patch)
        else:
            merged = deep_merge(current, patch)
        merged["enabled"] = current["enabled"]
        merged["executionMode"] = current["executionMode"]
        out = self._commit_config(
            bot,
            current,
            merged,
            rev,
            updated_by,
            reason,
            confirm_live=confirm_live,
            dry_run=dry_run,
            agent=agent,
        )
        if ignored:
            out["ignored"] = {
                "keys": ignored,
                "message": (
                    "enabled/executionMode/botId tidak bisa diubah lewat PUT config; pindah mode "
                    "hanya via POST /{botId}/start (live butuh confirmLive)"
                ),
            }
        return out

    def config_batch(
        self,
        items: list[dict[str, Any]],
        *,
        updated_by: str,
        reason: str,
        confirm_live: bool = False,
        dry_run: bool = False,
        agent: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Atomic multi-bot update: every item is validated first (dry run); only if all pass
        are they committed. One failure means nothing is written."""
        seen: set[str] = set()
        for it in items:
            bid = str(it.get("botId", ""))
            self._check_bot(bid)
            if bid in seen:
                raise LifecycleError(422, "duplicate_bot", f"botId dobel di batch: {bid}")
            seen.add(bid)
        failures: list[dict[str, Any]] = []
        previews: list[dict[str, Any]] = []
        for it in items:
            try:
                previews.append(
                    self.update_config(
                        it["botId"],
                        it.get("config") or {},
                        updated_by=updated_by,
                        reason=reason,
                        replace=bool(it.get("replace", False)),
                        confirm_live=confirm_live,
                        dry_run=True,
                        agent=agent,
                    )
                )
            except ConfigError as exc:
                for e in exc.items or [{"path": "config", "message": str(e)} for e in exc.errors]:
                    failures.append({"botId": it["botId"], **e})
            except LifecycleError as exc:
                failures.append({"botId": it["botId"], "path": "config", "message": str(exc)})
        for p in previews:
            if p.get("needsConfirmLive") and not confirm_live:
                failures.append(
                    {
                        "botId": p["botId"],
                        "path": "risk",
                        "message": "melonggarkan risiko live butuh confirmLive: true: "
                        + "; ".join(p["loosensRisk"]),
                    }
                )
        if failures:
            raise ConfigError(
                [f"{f['botId']}: {f.get('path', '')}: {f.get('message', '')}" for f in failures],
                failures,
            )
        if dry_run:
            return {"dryRun": True, "applied": False, "results": previews}
        results = [
            self.update_config(
                it["botId"],
                it.get("config") or {},
                updated_by=updated_by,
                reason=reason,
                replace=bool(it.get("replace", False)),
                confirm_live=confirm_live,
                agent=agent,
            )
            for it in items
        ]
        return {"dryRun": False, "applied": True, "results": results}

    def capabilities(self) -> dict[str, Any]:
        return {
            **insights.deployment(self),
            "bots": list(BOT_IDS),
            "executionModes": ["shadow", "demo_sim", "live"],
            "coordination": {
                "oppositeDirectionPolicy": coordination_schema()["oppositeDirectionPolicy"][
                    "options"
                ],
            },
            "account": self.account_info(),
            "hardRules": {
                "requireSL": True,
                "allowPendingOrders": False,
                "confirmLiveRequiredFor": [
                    "start live",
                    "loosening live risk (maxDailyLossUsd, riskPerTradeUsd, maxLot, "
                    "maxOpenPositions, enableDailyLossHalt, dailyHaltAppliesToExecutionModes)",
                    "resume/reset of live bots",
                ],
                "modeChangeOnlyVia": "POST /{botId}/start (never PUT config)",
            },
            "features": {
                "fieldsParam": True,
                "includeSchemaParam": True,
                "dryRun": [
                    "PUT config",
                    "PUT config/validate",
                    "PUT coordination",
                    "config/batch",
                    "PUT instrument",
                    "PUT|DELETE instrument-settings",
                ],
                "configBatch": True,
                "coordinationHistory": True,
                "coordinationRollback": True,
                "resetDailyStateAll": True,
                "htfAlignment": ["hyper_scalper"],
                "exitModes": ["atr", "fixed_price", "fixed_usd"],
                "noTpRunner": True,
                "mandates": {"defaultEnabled": False, "ownerOnlyWrites": True},
                "experiments": {"maxRunning": lab.MAX_RUNNING_EXPERIMENTS},
                "backtest": {"maxM1Bars": lab.MAX_BACKTEST_M1_BARS},
                "weekdaySessions": 'allowedSessionsWib windows accept "Mon-Fri 13:00-23:30"',
                "blackoutWindowsWib": True,
                "accountBinding": "config.accountKey",
                "instrumentDropdown": True,
                "instrumentToggle": True,
                "positionLimitScope": ["per_instrument", "all_instruments"],
                "instrumentSettings": {"nullRemovesKey": True, "replace": True, "reset": True},
                "monthlyPnl": ["monthRealizedPnlUsd", "monthTrades", "monthStartAt"],
                "reasonOptional": "selalu opsional; pelonggaran risiko live butuh confirmLive",
                "multiInstrumentExecution": self.multi_instrument_execution(),
                "liveMultiInstrument": self._live_multi_state(),
                "executableInstruments": (
                    "ringkasan/detail bot: executableInstruments + nonExecutableReasons"
                ),
            },
            "endpoints": [
                "GET /capabilities",
                "GET /health",
                "GET /{botId}/health",
                "PUT /{botId}/ai-autopilot {enabled}",
                "GET /history",
                "GET /pause-status",
                "POST /pause-all",
                "POST /resume-all {confirm:true, reason}",
                "GET /coordination",
                "PUT /coordination?dryRun=",
                "GET /coordination/history",
                "POST /coordination/rollback",
                "GET /coordination/exposure",
                "POST /reset-daily-state-all",
                "POST /config/batch?dryRun=",
                "GET /audit?botId=&eventType=&skipReason=&since=&until=&cursor=&limit=",
                "GET /audit/summary?window=24h",
                "GET /telemetry?window=&since=&until=&breakdown=true&minSample=",
                "GET /trades?botId=&mode=&since=&until=&limit=&cursor=",
                "GET /blocked-signals?botId=&skipReason=",
                "GET /quote-stats",
                "GET /instruments/specs?instrument=",
                "GET|POST /blackouts, DELETE /blackouts/{id}",
                "GET|POST /presets, POST /presets/{name}/apply, DELETE /presets/{name}",
                "GET /mandates, GET /mandates/{id}  (writes: owner only via UI)",
                "GET /{botId}?fields=&includeSchema=",
                "GET /{botId}/config/schema",
                "GET /{botId}/effective-config?instrument=&accountProfile=",
                "PUT /{botId}/config?dryRun=",
                "PUT /{botId}/config/validate",
                "GET /{botId}/config/history, POST /{botId}/config/rollback",
                "GET|POST /{botId}/experiments, POST /{botId}/experiments/{id}/stop",
                "POST /{botId}/backtest",
                "PUT /{botId}/instrument?dryRun= {instrument}",
                "PUT /{botId}/instruments/{instrument}?dryRun= {enabled}",
                "GET /{botId}/instrument-settings",
                "PUT /{botId}/instrument-settings/{instrument}?dryRun= {config, replace}",
                "DELETE /{botId}/instrument-settings/{instrument}?dryRun=",
            ],
        }

    def rollback(
        self,
        bot: str,
        revision: int,
        *,
        updated_by: str,
        reason: str,
        confirm_live: bool = False,
        agent: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self._check_bot(bot)
        snap = self.store.config_revision(bot, revision)
        if snap is None:
            raise LifecycleError(404, "revision_not_found", f"revisi {revision} tidak ada")
        cfg, rev = self.config(bot)
        current = cfg.model_dump()
        snap["enabled"] = current["enabled"]
        snap["executionMode"] = current["executionMode"]
        return self._commit_config(
            bot,
            current,
            snap,
            rev,
            updated_by,
            f"rollback ke revisi {revision}" + (f": {reason}" if reason.strip() else ""),
            confirm_live=confirm_live,
            agent=agent,
        )

    def _commit_config(
        self,
        bot: str,
        current: dict[str, Any],
        new_raw: dict[str, Any],
        rev: int,
        updated_by: str,
        reason: str,
        *,
        confirm_live: bool = False,
        dry_run: bool = False,
        agent: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Validate, guard and store one config revision."""
        reason = (reason or "").strip()
        updated_by = (updated_by or "").strip() or "user"
        new_cfg = validate_config(bot, new_raw)  # raises ConfigError (422)
        limits = self._rt.store.get_risk_limits()
        errs = check_against_global(new_cfg, limits)
        cur_cfg = validate_config(bot, current)
        # An instrument/account override is a risk setting too: a changed override block may not
        # exceed the global Hard Risk Guard either, and loosening it counts for B4 below.
        profile = self._account_profile()
        override_loosened: list[str] = []
        halt_weaker = _live_halt_active(cur_cfg.risk) and not _live_halt_active(new_cfg.risk)
        base_loosened = risk_loosened(cur_cfg.risk, new_cfg.risk)
        if _pyramid_loosened(cur_cfg.strategy, new_cfg.strategy):
            base_loosened.append("strategy.pyramidBelowMinLot -> round_up_if_risk_ok")
        # Every account profile counts, not only the one connected now: an override stored for an
        # inactive profile takes effect without another check when the account is switched.
        others = [
            p
            for p in (None, *ACCOUNT_PROFILES)
            if p != profile
            and (
                p is None
                or p in cur_cfg.accountProfileOverrides
                or p in new_cfg.accountProfileOverrides
            )
        ]
        for prof, inst in ((p, i) for p in (profile, *others) for i in SUPPORTED_INSTRUMENTS):
            old_eff = effective_config(cur_cfg, inst, prof)
            new_eff = effective_config(new_cfg, inst, prof)
            if old_eff == new_eff:
                continue
            where = "" if prof == profile else f"{prof or 'tanpa profil'}/"
            # The global limits belong to the connected account.
            if prof == profile and old_eff.risk != new_eff.risk:
                errs.extend(
                    f"instrumentOverrides.{inst}: {e}"
                    for e in check_against_global(SimpleNamespace(risk=new_eff.risk), limits)
                    if e not in errs
                )
            msgs = risk_loosened(old_eff.risk, new_eff.risk)
            if _pyramid_loosened(old_eff.strategy, new_eff.strategy):
                msgs.append("strategy.pyramidBelowMinLot -> round_up_if_risk_ok")
            for msg in msgs:
                if msg not in base_loosened and f"{inst}: {msg}" not in override_loosened:
                    override_loosened.append(f"{where}{inst}: {msg}")
        if errs:
            raise ConfigError(errs)
        # Anti silent-downgrade: pelonggaran risiko pada bot live wajib confirmLive.
        risk_msgs = base_loosened + override_loosened
        loosened = list(risk_msgs)
        if halt_weaker:
            loosened.append("halt rugi harian live dimatikan")
        live_bot = self._state(bot)["execution_mode"] == "live"
        needs_confirm = halt_weaker or (live_bot and bool(risk_msgs))
        if needs_confirm and not dry_run and not confirm_live:
            raise LifecycleError(
                409,
                "live_confirmation_required",
                "melonggarkan risiko pada mode live butuh confirmLive: true: "
                + "; ".join(loosened),
            )
        new_dump = new_cfg.model_dump()
        diff = config_diff(current, new_dump)
        agent = agent or {}
        mandate = self.mandates.gate(
            bot=bot,
            diff=diff,
            mandate_id=agent.get("mandateId"),
            via_agent=bool(agent.get("viaAgent")),
        )
        if dry_run:
            return {
                "botId": bot,
                "dryRun": True,
                "valid": True,
                "currentRevision": rev,
                "diff": diff,
                "warnings": [f"{w} (butuh confirmLive)" for w in loosened]
                if needs_confirm
                else [],
                "loosensRisk": loosened,
                "needsConfirmLive": needs_confirm,
                "mandate": mandate,
                "effectiveConfig": new_dump,
            }
        new_rev = self.store.save_config(
            bot, new_dump, diff=diff, updated_by=updated_by, reason=reason, expected_revision=rev
        )
        self._configs[bot] = (new_cfg, new_rev)  # atomic swap: next cycle uses it
        self.store.audit(
            bot,
            "CONFIG_CHANGED",
            (f"revisi {new_rev} oleh {updated_by}" + (f": {reason}" if reason else ""))[:300],
            payload={
                "revision": new_rev,
                "diff": diff,
                "updatedBy": updated_by,
                "reason": reason,
                "viaAgent": bool(agent.get("viaAgent")),
                "mandateId": agent.get("mandateId"),
            },
        )
        if mandate is not None and diff:
            self.mandates.record_change(mandate["mandateId"], bot, diff, updated_by)
        return {
            "botId": bot,
            "configRevision": new_rev,
            "diff": diff,
            "activeConfig": new_dump,
            "mandateId": agent.get("mandateId"),
        }

    # -- AI Autopilot as second layer on this bot's positions --------------------------------------

    def set_ai_autopilot(self, bot: str, enabled: bool, *, updated_by: str) -> dict[str, Any]:
        """The one switch per bot: the AI Autopilot watches every open position of this bot, next
        to the bot's own management. Off by default, kept over restarts."""
        self._check_bot(bot)
        if self.guard.set_enabled(bot, enabled):
            self.store.audit(
                bot,
                "LIFECYCLE",
                f"AI Autopilot {'menyala' if enabled else 'mati'} untuk posisi bot, "
                f"oleh {updated_by}",
            )
        return self.summary(bot)

    def coordination(self) -> dict[str, Any]:
        """Active coordination config (plain dict; stored values merged over the defaults)."""
        raw = {**DEFAULT_COORDINATION, **(self.store.get_coordination() or {})}
        try:
            return CoordinationConfig.model_validate(raw).model_dump()
        except ValidationError:  # legacy row with a value the schema no longer accepts
            return dict(DEFAULT_COORDINATION)

    def coordination_view(self) -> dict[str, Any]:
        """GET /coordination: config + revision + configSchema (valid values for Hermes)."""
        return {
            **self.coordination(),
            "revision": self.store.coordination_revision(),
            "configSchema": coordination_schema(),
        }

    def set_coordination(
        self,
        body: dict[str, Any],
        updated_by: str,
        *,
        reason: str = "",
        dry_run: bool = False,
        confirm_live: bool = False,
        agent: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        cur = self.coordination()
        merged = deep_merge(cur, body)
        # a patch of perExecutionModeOverrides replaces that mode's entry key by key (deep_merge)
        try:
            new = CoordinationConfig.model_validate(merged).model_dump()
        except ValidationError as exc:
            raise ConfigError(_fmt_errors(exc), structured_errors(exc)) from exc
        diff = config_diff(cur, new)
        agent = agent or {}
        mandate = self.mandates.gate(
            bot=None,
            diff=diff,
            mandate_id=agent.get("mandateId"),
            via_agent=bool(agent.get("viaAgent")),
            path_prefix="coordination.",
        )
        # Only guard when a bot actually trades live; shadow/demo_sim stay frictionless.
        any_live = any(self.store.get_state(b)["execution_mode"] == "live" for b in BOT_IDS)
        weakened = loosened_for_live(cur, new) if any_live else []
        if weakened and not confirm_live and not dry_run:
            raise LifecycleError(
                409,
                "live_confirmation_required",
                "melonggarkan koordinasi mode live butuh confirmLive: true ("
                + "; ".join(weakened)
                + ")",
            )
        out: dict[str, Any] = {
            **new,
            "revision": self.store.coordination_revision(),
            "diff": diff,
            "updatedBy": updated_by,
            "dryRun": dry_run,
            "warnings": [f"{w} (butuh confirmLive)" for w in weakened] if dry_run else [],
        }
        if dry_run or not diff:
            return out
        rev = self.store.save_coordination(new, updated_by, reason=reason, diff=diff)
        out["revision"] = rev
        if mandate is not None:
            self.mandates.record_change(mandate["mandateId"], None, diff, updated_by)
        for bot in BOT_IDS:
            self.store.audit(
                bot,
                "CONFIG_CHANGED",
                (f"koordinasi revisi {rev} oleh {updated_by}" + (f": {reason}" if reason else ""))[
                    :300
                ],
                payload={"coordination": new, "revision": rev, "diff": diff},
            )
        return out

    def coordination_history(self, limit: int = 50) -> list[dict[str, Any]]:
        return self.store.coordination_history(limit)

    def coordination_rollback(
        self,
        revision: int,
        *,
        updated_by: str,
        reason: str,
        confirm_live: bool = False,
        agent: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        snap = self.store.coordination_snapshot(revision)
        if snap is None:
            raise LifecycleError(
                404, "revision_not_found", f"revisi koordinasi {revision} tidak ada"
            )
        return self.set_coordination(
            snap,
            updated_by,
            reason=f"rollback ke revisi {revision}" + (f": {reason}" if reason.strip() else ""),
            confirm_live=confirm_live,
            agent=agent,
        )

    def history_all(self, limit: int = 100) -> dict[str, Any]:
        """Config + coordination revisions in one timeline (who, when, why, diff)."""
        items: list[dict[str, Any]] = []
        for bot in BOT_IDS:
            for r in self.store.config_history(bot, limit):
                items.append({"scope": bot, "botName": BOT_NAMES[bot], **r})
        for r in self.store.coordination_history(limit):
            items.append({"scope": "coordination", "botName": None, **r})
        for it in items:
            insights.with_wib(it, "createdAt")
        items.sort(key=lambda x: str(x.get("createdAt") or ""), reverse=True)
        return {
            "items": items[:limit],
            "rollback": {
                "bot": "POST /{botId}/config/rollback {revision}",
                "coordination": "POST /coordination/rollback {revision}",
            },
        }

    # ------------------------------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------------------------------

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        if not self._listener_installed:
            self._rt.market_data.add_listener(self._on_tick)
            self._listener_installed = True
        try:
            await self.reconcile()
        except Exception as exc:  # never block engine start
            logger.warning("Python bots startup reconcile failed: %s", exc)
        for bot in BOT_IDS:
            self._tasks[bot] = asyncio.create_task(self._loop(bot), name=f"pybot:{bot}")
        # Its own task: a slow model never delays a bot's cycle.
        self._tasks["_autopilot_guard"] = asyncio.create_task(
            self.guard.run(), name="pybot:autopilot-guard"
        )
        self._tasks["_reconcile"] = asyncio.create_task(
            self._reconcile_loop(), name="pybot:reconcile"
        )
        logger.info("Python bots orchestrator started")

    async def stop(self) -> None:
        self._running = False
        tasks = list(self._tasks.values())
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        self._tasks.clear()

    async def _on_tick(self, tick: Any) -> None:
        self.hub.on_tick(tick)

    def _state(self, bot: str) -> dict[str, Any]:
        return self.store.get_state(bot)

    def cycle_interval(self, bot: str) -> float:
        return INTERVALS[bot]

    def task_alive(self, bot: str) -> bool:
        t = self._tasks.get(bot)
        return t is not None and not t.done()

    def _cfg_sync_lifecycle(self, bot: str, *, enabled: bool, mode: str) -> None:
        cfg, rev = self.config(bot)
        dump = cfg.model_dump()
        dump["enabled"] = enabled
        dump["executionMode"] = mode
        self._configs[bot] = (validate_config(bot, dump), rev)
        # lifecycle flags are mirrored in the stored config without a new revision
        got = self.store.get_config(bot)
        if got is not None:
            raw, _ = got
            raw["enabled"] = enabled
            raw["executionMode"] = mode
            with self._rt.store.transaction() as conn:
                import json as _json

                conn.execute(
                    "UPDATE python_bot_configs SET config_json = ? WHERE bot_id = ?",
                    (_json.dumps(raw, sort_keys=True), bot),
                )

    def start_bot(
        self, bot: str, mode: str | None, *, confirm_live: bool, by: str
    ) -> dict[str, Any]:
        self._check_bot(bot)
        st = self._state(bot)
        target = mode or (st["execution_mode"] if st["execution_mode"] != "off" else "shadow")
        if target not in ("shadow", "demo_sim", "live"):
            raise LifecycleError(422, "invalid_mode", "executionMode harus shadow|demo_sim|live")
        if target == "live" and not confirm_live:
            raise LifecycleError(
                409, "live_confirmation_required", "mode live butuh confirmLive: true"
            )
        if self._rt.kill_switch.status().active:
            raise LifecycleError(409, "kill_switch_active", "kill switch aktif; reset dulu")
        if target == "live":
            self._force_live_daily_halt(bot, by)
        self.store.update_state(
            bot, enabled=True, execution_mode=target, paused=False, last_error=None
        )
        self._cfg_sync_lifecycle(bot, enabled=True, mode=target)
        self.store.audit(bot, "LIFECYCLE", f"start mode {target} oleh {by}", mode=target)
        return self.summary(bot)

    async def stop_bot(self, bot: str, *, close_positions: bool, by: str) -> dict[str, Any]:
        self._check_bot(bot)
        st = self._state(bot)
        self.store.update_state(bot, enabled=False)
        self._cfg_sync_lifecycle(bot, enabled=False, mode=st["execution_mode"])
        self.store.audit(bot, "LIFECYCLE", f"stop oleh {by}", mode=st["execution_mode"])
        if close_positions:
            await self.close_bot_positions(bot, reason=f"stop oleh {by}")
        return self.summary(bot)

    def pause_bot(self, bot: str, *, by: str, paused: bool = True) -> dict[str, Any]:
        self._check_bot(bot)
        self.store.update_state(bot, paused=paused)
        self.store.audit(bot, "LIFECYCLE", f"{'pause' if paused else 'resume'} oleh {by}")
        return self.summary(bot)

    def _force_live_daily_halt(self, bot: str, by: str) -> None:
        """Pindah ke live selalu mengaktifkan halt harian lagi (penguatan, tanpa konfirmasi)."""
        cfg, rev = self.config(bot)
        if _live_halt_active(cfg.risk):
            return
        current = cfg.model_dump()
        new_raw = cfg.model_dump()
        new_raw["risk"]["enableDailyLossHalt"] = True
        modes = list(new_raw["risk"]["dailyHaltAppliesToExecutionModes"])
        if "live" not in modes:
            modes.append("live")
        new_raw["risk"]["dailyHaltAppliesToExecutionModes"] = modes
        self._commit_config(
            bot,
            current,
            new_raw,
            rev,
            by,
            "otomatis: mode live mengaktifkan kembali halt rugi harian",
            confirm_live=True,
        )

    def reset_daily_state(
        self, bot: str, *, by: str, reason: str, confirm_live: bool
    ) -> dict[str, Any]:
        """Bersihkan status harian bot (halt, PnL/trade hari ini, streak, cooldown).

        Tidak menyentuh posisi terbuka, order aktif, maupun saldo: hanya metadata harian.
        """
        self._check_bot(bot)
        st = self._state(bot)
        mode = st["execution_mode"]
        if mode == "live" and not confirm_live:
            raise LifecycleError(
                409, "live_confirmation_required", "reset status harian bot live butuh confirmLive"
            )
        before = self.summary(bot)
        self.store.update_state(
            bot,
            daily_halted_day=None,
            consecutive_losses=0,
            cooldown_until=None,
            daily_reset_at=datetime.now(UTC).isoformat(),
        )
        self.store.audit(
            bot,
            "manual_daily_reset",
            _by_reason(f"reset status harian oleh {by}", reason),
            mode=mode,
            payload={
                "updatedBy": by,
                "reason": reason,
                "confirmLive": confirm_live,
                "executionMode": mode,
                "previous": {
                    "dailyHalted": before["dailyHalted"],
                    "todayRealizedPnlUsd": before["todayRealizedPnlUsd"],
                    "todayTrades": before["todayTrades"],
                    "winRateToday": before["winRateToday"],
                    "consecutiveLosses": before["consecutiveLosses"],
                    "cooldownUntil": before["cooldownUntil"],
                },
            },
        )
        return self.summary(bot)

    def _trades_last_hour(self, bot: str, st: dict[str, Any] | None = None) -> int:
        """Entries in the last hour, ignoring those before the last manual daily reset."""
        st = st or self._state(bot)
        since = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        reset = st.get("daily_reset_at")
        if reset and str(reset) > since:
            since = str(reset)
        return self.store.entries_since(bot, since)

    def reset_daily_state_all(self, *, by: str, reason: str, confirm_live: bool) -> dict[str, Any]:
        """Reset the daily state of every bot; refuses (409) before touching any bot when one
        runs live and confirmLive is missing, so the operation is all-or-nothing."""
        live = [b for b in BOT_IDS if self._state(b)["execution_mode"] == "live"]
        if live and not confirm_live:
            raise LifecycleError(
                409,
                "live_confirmation_required",
                f"reset status harian bot live ({', '.join(live)}) butuh confirmLive: true",
            )
        items = [
            self.reset_daily_state(b, by=by, reason=reason, confirm_live=confirm_live)
            for b in BOT_IDS
        ]
        return {"reset": list(BOT_IDS), "items": items}

    def cascade_demo_reset(self, *, by: str = "demo-reset") -> list[str]:
        """Dipanggil setelah /demo/reset?cascadeBotDailyState=true: hanya bot demo_sim."""
        done: list[str] = []
        for bot in BOT_IDS:
            if self._state(bot)["execution_mode"] != "demo_sim":
                continue
            try:
                self.reset_daily_state(
                    bot, by=by, reason="cascade reset demo ledger", confirm_live=False
                )
                done.append(bot)
            except Exception:  # noqa: BLE001 - jangan gagalkan reset demo
                logger.exception("cascade reset status harian gagal: %s", bot)
        return done

    def reset_cooldown(self, bot: str, *, by: str, reason: str) -> dict[str, Any]:
        self._check_bot(bot)
        self.store.update_state(bot, cooldown_until=None, consecutive_losses=0)
        self.store.audit(bot, "LIFECYCLE", _by_reason(f"reset cooldown oleh {by}", reason))
        return self.summary(bot)

    def pause_all(self, *, by: str, reason: str) -> list[str]:
        for bot in BOT_IDS:
            self.store.update_state(bot, paused=True)
            self.store.audit(bot, "LIFECYCLE", _by_reason(f"pause-all oleh {by}", reason))
        return list(BOT_IDS)

    def pause_status(self) -> dict[str, Any]:
        """Persisted pause state per bot (survives restarts: stored in runtime state)."""
        bots = []
        for b in BOT_IDS:
            st = self._state(b)
            bots.append(
                {
                    "botId": b,
                    "botName": BOT_NAMES[b],
                    "enabled": bool(st["enabled"]),
                    "paused": bool(st["paused"]),
                    "executionMode": st["execution_mode"],
                }
            )
        return {
            "allPaused": all(x["paused"] for x in bots),
            "anyPaused": any(x["paused"] for x in bots),
            "killSwitchActive": bool(self._rt.kill_switch.status().active),
            "reconciledAt": self.reconciled_at,
            "bots": bots,
            "note": (
                "Status jeda disimpan di database. Setelah restart engine melakukan rekonsiliasi "
                "posisi dan order broker (reconciledAt) sebelum loop bot berjalan."
            ),
        }

    def resume_all(
        self, *, by: str, reason: str, confirm: bool, confirm_live: bool
    ) -> dict[str, Any]:
        if not confirm:
            raise LifecycleError(409, "confirmation_required", "resume-all butuh confirm: true")
        if self._rt.kill_switch.status().active:
            raise LifecycleError(409, "kill_switch_active", "kill switch aktif; reset dulu")
        live = [b for b in BOT_IDS if self._state(b)["execution_mode"] == "live"
                and self._state(b)["paused"]]
        if live and not confirm_live:
            raise LifecycleError(
                409,
                "live_confirmation_required",
                f"resume bot live ({', '.join(live)}) butuh confirmLive: true",
            )
        resumed = []
        for b in BOT_IDS:
            if self._state(b)["paused"]:
                self.store.update_state(b, paused=False)
                self.store.audit(b, "LIFECYCLE", _by_reason(f"resume-all oleh {by}", reason))
                resumed.append(b)
        return {"resumed": resumed, **self.pause_status()}

    def on_kill_switch(self, reason: str) -> None:
        """Global kill switch: stop every Python bot (persisted)."""
        for bot in BOT_IDS:
            st = self._state(bot)
            if st["enabled"]:
                self.store.update_state(bot, enabled=False)
                self._cfg_sync_lifecycle(bot, enabled=False, mode=st["execution_mode"])
            self.store.audit(bot, "LIFECYCLE", f"kill switch: {reason}"[:300])

    async def close_bot_positions(self, bot: str, *, reason: str) -> dict[str, Any]:
        self._check_bot(bot)
        closed = 0
        errors: list[str] = []
        acct_key = self._account_key_for(self._broker_mode())
        for row in self.store.open_positions(bot_id=bot):
            if row["mode"] != "shadow" and row["account_key"] != acct_key:
                continue
            quote = await self.hub.quote(row["instrument"])
            if quote is None:
                errors.append(f"{row['position_id']}: tidak ada quote")
                continue
            if row["mode"] != "shadow" and not self._mode_live_for(row["mode"]):
                errors.append(f"{row['position_id']}: mode engine bukan {row['mode']}")
                continue
            async with self.bridge.lock(bot, row["instrument"]):
                # A partial close or the SL may have landed while this waited for the lock.
                stored = self.store.position(row["id"])
                if stored is None or stored["status"] != "open":
                    continue
                row.update(stored)
                res = await self.bridge.close(bot, row, quote=quote, reason=reason)
            if res.ok:
                closed += 1
                if res.booked:
                    self._after_close(bot, row, float(res.message), reason)
            else:
                errors.append(f"{row['position_id']}: {res.message}")
        return {"closed": closed, "errors": errors}

    # ------------------------------------------------------------------------------------------
    # main loop
    # ------------------------------------------------------------------------------------------

    async def _loop(self, bot: str) -> None:
        while self._running:
            interval = INTERVALS[bot]
            try:
                has_open = await self.cycle(bot)
                if bot == "mm_hunter" and has_open:
                    interval = MM_FAST_GUARD_SECONDS
                elif bot == "trend_runner" and has_open:
                    interval = FAST_GUARD_SECONDS
                elif bot == "hyper_scalper" and has_open:
                    interval = SCALPER_FAST_GUARD_SECONDS
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Python bot %s cycle failed", bot)
                self.store.update_state(bot, last_error=f"{type(exc).__name__}: {exc}"[:300])
                now_m = time.monotonic()
                if now_m - self._error_notified.get(bot, -1e9) >= 900:
                    self._error_notified[bot] = now_m
                    st_now = self._state(bot)
                    self._notify(
                        bot,
                        "bot_error",
                        mode=st_now["execution_mode"],
                        instrument=None,
                        reason=f"{type(exc).__name__}: {exc}",
                    )
                self.store.audit(bot, "ERROR", f"cycle error: {exc}"[:400])
            await asyncio.sleep(interval)

    def _engine_mode(self) -> str:
        return str(getattr(self._rt, "active_mode", "demo_sim"))

    def _mode_live_for(self, mode: str) -> bool:
        eng = self._engine_mode()
        return (mode == "demo_sim" and eng == "demo_sim") or (mode == "live" and eng == "real")

    def _account_profile(self) -> str | None:
        try:
            t = str(self._rt.active_account_type())
        except Exception:
            return None
        return t if t in ACCOUNT_PROFILES else None

    def _contract_size(self, instrument: str) -> float:
        prof = get_instrument_profile(instrument)
        try:
            return float(prof.effective_contract_size(self._rt.active_account_type()))
        except Exception:
            return float(prof.contract_size)

    # -- per-instrument executability ---------------------------------------------------------

    def _tradable(self) -> list[str]:
        fn = getattr(self._rt, "tradable_instruments", None)
        try:
            return list(fn()) if callable(fn) else list(SUPPORTED_INSTRUMENTS)
        except Exception:
            return list(SUPPORTED_INSTRUMENTS)

    def _live_multi_state(self) -> dict[str, Any]:
        fn = getattr(self._rt, "live_multi_instrument_state", None)
        try:
            return dict(fn()) if callable(fn) else {"enabled": False}
        except Exception:
            return {"enabled": False}

    def multi_instrument_execution(self) -> dict[str, bool]:
        return {
            "demo_sim": MULTI_INSTRUMENT_EXECUTION["demo_sim"],
            "live": True,
        }

    def lot_rules(self, inst: str) -> tuple[float, float, float]:
        """(volume_min, volume_step, volume_max) for sizing: the broker spec in live (stricter
        of broker and profile), the instrument profile in demo_sim/shadow."""
        fn = getattr(self._rt, "lot_rules", None)
        prof = get_instrument_profile(inst)
        if callable(fn):
            try:
                r = fn(inst)
                return (
                    float(r["volume_min"]),
                    float(r["volume_step"]),
                    float(r["volume_max"]),
                )
            except Exception as exc:
                logger.debug("lot rules for %s unavailable: %s", inst, exc)
        return float(prof.volume_min), float(prof.volume_step), float(prof.volume_max)

    def exec_block(self, mode: str, inst: str) -> Skip | None:
        """Why a bot in ``mode`` cannot EXECUTE on ``inst`` right now (None = it can).

        shadow: every instrument (virtual fills at the real quote). demo_sim: every instrument
        the account offers that has a quote source; the Hard Risk Guard then checks that
        instrument's own quote, spec and limits. live: every instrument toggled ON on the bot
        that the account maps, has a broker spec, and streams ticks over WebSocket. The broker
        spec is re-verified (getInstrumentCondition) at order time.
        """
        canon = normalize_instrument(inst)
        if mode in ("shadow", "off"):
            return None
        if not self._mode_live_for(mode):
            return Skip("BLOCKED_MODE_MISMATCH", f"bot {mode}, engine {self._engine_mode()}")
        if canon not in self._tradable():
            return Skip(
                "BLOCKED_INSTRUMENT_UNAVAILABLE",
                f"{canon} tidak tersedia di akun aktif",
                {"tradableInstruments": self._tradable()},
            )
        active = self.hub.active_instrument()
        if canon == active:
            return None
        if mode == "live":
            prob_fn = getattr(self._rt, "live_cross_problem", None)
            why = prob_fn(canon) if callable(prob_fn) else None
            if why:
                code = why.split(":", 1)[0]
                reason, text = {
                    "SYMBOL_NOT_MAPPED": (
                        "BLOCKED_INSTRUMENT_UNAVAILABLE",
                        f"{canon} tidak dipetakan ke simbol broker akun ini",
                    ),
                    "SYMBOL_SPEC_MISSING": (
                        "BLOCKED_SYMBOL_SPEC",
                        f"spesifikasi broker {canon} belum terbaca dari Exness",
                    ),
                    "NO_LIVE_STREAM": (
                        "BLOCKED_NO_LIVE_STREAM",
                        f"kuotasi {canon} belum mengalir di WebSocket ticks Exness",
                    ),
                    "ACCOUNT_CLOSE_ONLY": (
                        "BLOCKED_ACCOUNT_CLOSE_ONLY",
                        "akun Exness berstatus close_only (hanya boleh menutup posisi)",
                    ),
                    "ACCOUNT_TRADING_DISABLED": (
                        "BLOCKED_ACCOUNT_TRADING_DISABLED",
                        "trade_mode akun Exness = trading_disabled",
                    ),
                }.get(code, ("BLOCKED_SYMBOL_SPEC_MISMATCH", f"{canon}: {why}"))
                return Skip(reason, text, {"activeInstrument": active, "code": why})
            return None
        src_fn = getattr(self._rt, "instrument_quote_source", None)
        if callable(src_fn) and src_fn(canon) is None:
            return Skip(
                "BLOCKED_NO_DATA",
                f"tidak ada sumber kuotasi live untuk {canon} (akun Exness belum tersambung)",
            )
        return None

    def executable_view(self, bot: str, mode: str | None = None) -> dict[str, Any]:
        cfg, _ = self.config(bot)
        m = mode or self._state(bot)["execution_mode"]
        ok: list[str] = []
        why: dict[str, str] = {}
        for inst in cfg.instruments:
            canon = normalize_instrument(inst)
            blk = self.exec_block(m, canon)
            if blk is None:
                ok.append(canon)
            else:
                why[canon] = f"{blk.reason}: {blk.detail}"
        return {"executableInstruments": ok, "nonExecutableReasons": why}

    async def cycle(self, bot: str) -> bool:
        """One manage + scan pass. Returns True when the bot holds open positions."""
        st = self._state(bot)
        await self._manage(bot, st)
        try:
            lab.resolve_virtual(self)
        except Exception as exc:  # whatIf bookkeeping must never stop a bot
            logger.debug("virtual signal resolve failed: %s", exc)
        st = self._state(bot)
        cfg, _ = self.config(bot)
        self._refresh_day_halt(bot, st)
        st = self._state(bot)
        if st["enabled"] and not st["paused"] and st["execution_mode"] != "off":
            for inst in cfg.instruments:
                async with self.bridge.lock(bot, inst):
                    outcome = await self._scan(bot, inst, st, dry_run=False)
                if outcome.get("decision") == "signal":
                    st = self._state(bot)
        self.store.update_state(
            bot,
            last_cycle_at=datetime.now(UTC).isoformat(),
            last_signal_summary=self._last_signal.get(bot),
        )
        return bool(
            self.store.open_positions(
                bot_id=bot, account_key=self._account_key_for(st["execution_mode"])
            )
        )

    # -- gates ----------------------------------------------------------------------------------

    def _day_start(self, st: dict[str, Any]) -> str:
        """Awal 'hari ini' bot: WIB 00:00, atau waktu reset manual bila lebih baru."""
        start = wib_day_start()
        reset = _parse(st.get("daily_reset_at"))
        if reset is not None and reset > start.timestamp():
            return datetime.fromtimestamp(reset, UTC).isoformat()
        return start.isoformat()

    @staticmethod
    def _month_start(now: datetime | None = None) -> str:
        """UTC instant of the 1st of the current WIB month at 00:00 WIB (no manual reset)."""
        local = wib_now(now)
        return (
            local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            .astimezone(UTC)
            .isoformat()
        )

    def _is_day_halted(self, bot: str, st: dict[str, Any]) -> bool:
        if st["daily_halted_day"] != wib_date_str():
            return False
        cfg, _ = self.config(bot)
        return daily_halt_applies(cfg.risk, st["execution_mode"])

    def _today_rows(self, bot: str, mode: str) -> list[dict[str, Any]]:
        return self.store.closed_positions(
            bot_id=bot,
            mode=mode,
            since=self._day_start(self._state(bot)),
            account_key=self._account_key_for(mode),
        )

    def _floating(self, row: dict[str, Any]) -> float:
        q = self.hub._feed(row["instrument"]).last_quote  # noqa: SLF001
        if q is None:
            return 0.0
        px = q.bid if row["side"] == "buy" else q.ask
        return pnl_usd(
            row["side"],
            float(row["open_price"]),
            px,
            float(row["volume"]),
            float(row["contract_size"] or 1.0),
        )

    def _refresh_day_halt(self, bot: str, st: dict[str, Any]) -> None:
        today = wib_date_str()
        if st["daily_halted_day"] and st["daily_halted_day"] != today:
            self.store.update_state(bot, daily_halted_day=None)
            self.store.audit(bot, "LIFECYCLE", "DAY_HALTED berakhir (hari WIB baru)")
            return
        if st["daily_halted_day"] == today:
            return
        mode = st["execution_mode"]
        cfg, _ = self.config(bot)
        if not daily_halt_applies(cfg.risk, mode):
            return
        realized = sum(float(r["net_pnl_usd"] or 0) for r in self._today_rows(bot, mode))
        floating = sum(
            self._floating(r)
            for r in self.store.open_positions(
                bot_id=bot, mode=mode, account_key=self._account_key_for(mode)
            )
        )
        if realized + floating <= -cfg.risk.maxDailyLossUsd:
            self.store.update_state(bot, daily_halted_day=today)
            loss = -(realized + floating)
            self.store.audit(
                bot,
                "LIFECYCLE",
                f"DAY_HALTED: rugi hari ini ${loss:.2f} >= ${cfg.risk.maxDailyLossUsd:.2f}",
                mode=mode,
            )
            self._notify(
                bot,
                "cooldown_bot_day_halted",
                mode=mode,
                instrument=None,
                reason=f"Rugi hari ini ${loss:.2f} mencapai batas harian "
                f"${cfg.risk.maxDailyLossUsd:.2f}. {BOT_NAMES[bot]} berhenti entry sampai "
                "hari WIB berikutnya.",
                net=-loss,
                dedupe=f"pyb-dayhalt:{bot}:{today}",
            )

    def _notify(
        self,
        bot: str,
        event: str,
        *,
        mode: str,
        instrument: str | None,
        reason: str,
        recheck_at: str | None = None,
        net: float | None = None,
        position_id: str | None = None,
        dedupe: str | None = None,
    ) -> None:
        """Send a bot audit event to the WhatsApp desk pipeline (never for shadow mode)."""
        if mode == "shadow":
            return
        payload: dict[str, Any] = {
            "event": event,
            "mode": mode,
            "source": "python_bot",
            "botId": bot,
            "botName": BOT_NAMES[bot],
            "positionOrigin": "PYTHON_BOT",
            "reason": reason[:300],
        }
        if instrument:
            payload["instrument"] = instrument
        if recheck_at:
            payload["recheckAt"] = recheck_at
        if net is not None:
            payload["netPnl"] = f"{net:.2f}"
            payload["currency"] = "USD"
        if position_id:
            payload["positionId"] = position_id
        try:
            self._rt.notifier.emit(payload, dedupe_key=dedupe)
        except Exception as exc:  # a notification must never break a bot cycle
            logger.debug("pybots notify %s failed: %s", event, exc)

    def _skip(
        self, bot: str, inst: str, mode: str, skip: Skip, *, dry_run: bool, regime: Any = None
    ) -> dict[str, Any]:
        out = {
            "instrument": inst,
            "decision": "skip",
            "skipReason": skip.reason,
            "detail": skip.detail,
            "skipPayload": skip.payload,
            "signal": None,
            "regime": regime.public() if isinstance(regime, RegimeSnapshot) else None,
        }
        if dry_run:
            return out
        self.store.count_skip(bot, inst, skip.reason, mode)
        key = (bot, inst, skip.reason)
        now = time.monotonic()
        if now - self._skip_seen.get(key, -1e9) >= SKIP_AUDIT_THROTTLE_SECONDS:
            self._skip_seen[key] = now
            self.store.audit(
                bot,
                "SIGNAL_SKIPPED",
                f"{skip.reason}: {skip.detail}"[:400],
                instrument=inst,
                mode=mode,
                skip_reason=skip.reason,
                payload={
                    **({"regime": regime.compact()} if isinstance(regime, RegimeSnapshot) else {}),
                    **(skip.payload or {}),
                }
                or None,
            )
        return out

    async def _scan(
        self, bot: str, inst: str, st: dict[str, Any], *, dry_run: bool
    ) -> dict[str, Any]:
        cfg, rev = self.config(bot)
        mode = st["execution_mode"] if st["execution_mode"] != "off" else "shadow"
        inst = normalize_instrument(inst)
        try:
            eff = effective_config(cfg, inst, self._account_profile())
        except Exception as exc:
            return self._skip(
                bot, inst, mode, Skip("BLOCKED_SUBLIMIT", f"config: {exc}"), dry_run=dry_run
            )

        def skip(
            reason: str, detail: str, regime: Any = None, payload: dict[str, Any] | None = None
        ) -> dict[str, Any]:
            return self._skip(
                bot, inst, mode, Skip(reason, detail, payload), dry_run=dry_run, regime=regime
            )

        if self._rt.kill_switch.status().active:
            return skip("BLOCKED_KILL_SWITCH", "kill switch global aktif")
        if self._is_day_halted(bot, st):
            return skip("BLOCKED_DAY_HALTED", "batas rugi harian bot tercapai")
        cd = _parse(st["cooldown_until"])
        if cd is not None and cd > time.time():
            return skip("BLOCKED_COOLDOWN", f"cooldown sampai {st['cooldown_until']}")
        if mode != "shadow" and not self._mode_live_for(mode):
            return skip("BLOCKED_MODE_MISMATCH", f"bot {mode}, engine {self._engine_mode()}")
        bound = cfg.accountKey
        if bound and mode != "shadow":
            active_key = self.bridge.account_key(self._broker_mode())
            if bound != active_key:
                return skip(
                    "BLOCKED_ACCOUNT_MISMATCH",
                    f"bot terikat ke akun {bound}, akun aktif {active_key}",
                    payload={"boundAccountKey": bound, "activeAccountKey": active_key},
                )
        blk = self.exec_block(mode, inst)
        if blk is not None:
            return skip(blk.reason, blk.detail, payload=blk.payload)
        if self.pending_unknown(bot, inst, mode):
            await self.reconcile()
            if self.pending_unknown(bot, inst, mode):
                return skip(
                    "BLOCKED_PENDING_UNKNOWN", "order sebelumnya UNKNOWN, menunggu rekonsiliasi"
                )
        if self._trades_last_hour(bot, st) >= eff.risk.maxTradesPerHour:
            return skip(
                "BLOCKED_SUBLIMIT", f"maxTradesPerHour {eff.risk.maxTradesPerHour} tercapai"
            )

        regime = await self.regime.snapshot(inst, max_quote_age_ms=eff.filters.maxQuoteAgeMs)
        if not dry_run:
            self._count_quote(bot, inst, regime)
        if regime.quote is None:
            return skip(
                "BLOCKED_NO_DATA", "quote tidak tersedia (akun real belum tersambung?)", regime
            )
        if not regime.marketOpen:
            return skip("BLOCKED_SESSION", "pasar tutup", regime)
        if regime.stale:
            return skip(
                "BLOCKED_STALE_QUOTE",
                f"quote {regime.quoteAgeMs} ms > {eff.filters.maxQuoteAgeMs}",
                regime,
            )
        windows = eff.sessions()
        if windows and not in_windows(regime.wibMinute, windows, regime.wibWeekday):
            return skip("BLOCKED_SESSION", f"di luar sesi WIB {windows}", regime)
        bo_windows = eff.filters.blackoutWindowsWib
        if bo_windows and in_windows(regime.wibMinute, bo_windows, regime.wibWeekday):
            return skip(
                "BLOCKED_BLACKOUT",
                f"jendela blackout WIB {bo_windows}",
                regime,
                {"windows": bo_windows},
            )
        manual = insights.active_manual_blackout(self, bot, inst)
        if manual is not None:
            return skip(
                "BLOCKED_BLACKOUT",
                f"blackout {manual['label']} sampai {manual['endAt']}",
                regime,
                {"blackoutId": manual["id"], "label": manual["label"], "endAt": manual["endAt"]},
            )
        if (
            regime.spreadSpike is not None
            and regime.spreadSpike > eff.filters.maxSpreadSpikeMultiplier
        ):
            return skip(
                "BLOCKED_SPREAD_RATIO",
                f"spread spike {regime.spreadSpike:.2f}x > {eff.filters.maxSpreadSpikeMultiplier}x",
                regime,
            )
        if eff.filters.maxSpreadPrice and (regime.spreadPrice or 0) > eff.filters.maxSpreadPrice:
            return skip(
                "BLOCKED_SPREAD_RATIO",
                f"spread {regime.spreadPrice} > {eff.filters.maxSpreadPrice}",
                regime,
            )
        try:
            blackout = await self._rt.economic_calendar.active_blackout(datetime.now(UTC))
        except Exception:
            blackout = None
        if blackout is not None:
            return skip(
                "BLOCKED_HOSTILE_REGIME", f"news blackout {getattr(blackout, 'name', '')}", regime
            )

        mine_all = self.store.open_positions(
            bot_id=bot, mode=mode, account_key=self._account_key_for(mode)
        )
        mine = [r for r in mine_all if r["instrument"] == inst]
        signal: EntrySignal | Skip
        prof = get_instrument_profile(inst)
        ctx = StrategyContext(
            instrument=inst,
            cfg=eff,
            regime=regime,
            now_ts=time.time(),
            positions=mine,
            tick_mids=self.hub.tick_mids(inst, float(getattr(eff.strategy, "tickWindowSec", 15))),
            lot_step=float(prof.volume_step),
            min_lot=float(prof.volume_min),
        )
        if bot == "mm_hunter" and eff.strategy.directionCooldown.enabled:
            ctx.recent_closes = self.recent_closes(bot, mode, inst)
        # Broker positions nobody is known to own count against the limits too.
        extra = 0
        if mode != "shadow":
            try:
                extra = await recovery.unattributed_count(
                    self, inst, include_external=eff.risk.countExternalPositions
                )
            except Exception as exc:
                return skip("BLOCKED_NO_DATA", f"posisi broker tidak terbaca: {exc}", regime)
        held = len(mine) + extra
        limit_hit = self.position_limit_block(
            eff, inst, mine_all + [{"instrument": inst}] * extra
        )
        if limit_hit is not None:
            return skip("BLOCKED_SUBLIMIT", limit_hit, regime)
        if held >= eff.risk.maxPositionsPerInstrument or (bot == "trend_runner" and mine):
            if (
                bot == "trend_runner"
                and mine
                and held < eff.risk.maxPositionsPerInstrument
                and not getattr(eff.strategy, "reverseSignal", False)
            ):
                signal = trend_runner_pyramid(ctx)
            else:
                return skip(
                    "BLOCKED_SUBLIMIT",
                    f"maxPositionsPerInstrument {eff.risk.maxPositionsPerInstrument} tercapai",
                    regime,
                )
        else:
            signal = ENTRY[bot](ctx)
            if not dry_run:
                lab.shadow_experiments(self, bot, inst, ctx, signal)
        if isinstance(signal, Skip):
            return skip(signal.reason, signal.detail, regime, signal.payload)
        if getattr(eff.strategy, "reverseSignal", False):
            signal = reverse_signal(signal, regime.spreadPrice)

        cs = self._contract_size(inst)
        sig0 = signal

        def blocked(
            reason: str, detail: str, payload: dict[str, Any] | None = None
        ) -> dict[str, Any]:
            if not dry_run:
                lab.record_blocked(self, bot, inst, mode, sig0, reason)
            return skip(reason, detail, regime, payload)

        adjusted = self._apply_exit_modes(eff, signal, cs, inst, regime)
        if isinstance(adjusted, Skip):
            return blocked(adjusted.reason, adjusted.detail, adjusted.payload)
        signal = adjusted
        equity: float | None = None
        if eff.risk.maxRiskPctOfEquity is not None and mode != "shadow":
            equity, problem = await self._equity_usd()
            if equity is None or equity <= 0:
                return blocked("BLOCKED_EQUITY_RISK", problem or "equity 0: tidak entry")
        volume, why = self._size(eff, signal, cs, inst, equity_usd=equity)
        if volume is None:
            if why.startswith("anggaran equity"):
                return blocked("BLOCKED_EQUITY_RISK", why)
            if why.startswith("lot minimum"):
                vmin = float(get_instrument_profile(inst).volume_min)
                self._min_lot_block[(bot, inst)] = {
                    "requiredRiskUsd": round(vmin * signal.risk_distance * cs, 3),
                    "slDistance": round(signal.risk_distance, 5),
                    "at": datetime.now(UTC).isoformat(),
                }
                return blocked("BLOCKED_MIN_LOT_RISK", why)
            return blocked("BLOCKED_SUBLIMIT", why)
        spread_cost = (regime.spreadPrice or 0.0) * volume * cs
        if eff.filters.maxSpreadCostUsd and spread_cost > eff.filters.maxSpreadCostUsd:
            return blocked(
                "BLOCKED_SPREAD_RATIO",
                f"biaya spread ${spread_cost:.2f} > ${eff.filters.maxSpreadCostUsd}",
            )
        conflict = await self._conflict(bot, inst, mode, signal, volume, cs)
        if conflict is not None:
            return blocked(conflict.reason, conflict.detail, conflict.payload)

        sig_out = {
            "side": signal.side,
            "entry": signal.entry,
            "stopLoss": signal.stop_loss,
            "takeProfit": signal.take_profit,
            "volume": volume,
            "reason": signal.reason,
            "layer": signal.layer,
            "rr": signal.rr,
            "barTs": signal.bar_ts,
            "riskScale": signal.risk_scale,
            "alignment": signal.meta.get("alignment"),
        }
        if dry_run:
            return {
                "instrument": inst,
                "decision": "signal",
                "skipReason": None,
                "detail": signal.reason,
                "signal": sig_out,
                "regime": regime.public(),
            }

        quote = regime.quote
        assert quote is not None  # noqa: S101 - checked above
        res = await self.bridge.open(
            bot_id=bot,
            instrument=inst,
            signal=signal,
            volume=volume,
            mode=mode,
            quote=quote,
            contract_size=cs,
            config_revision=rev,
            regime=regime.compact(),
        )
        label = f"{'PYR2' if signal.layer > 1 else signal.side.upper()} {inst} {volume}"
        if res.ok:
            ev = (
                "PYRAMID_ADDED"
                if signal.layer > 1
                else ("SIGNAL_SHADOW" if mode == "shadow" else "SIGNAL_EXECUTED")
            )
            self.store.audit(
                bot,
                ev,
                f"{label}: {signal.reason}"[:400],
                instrument=inst,
                mode=mode,
                payload={
                    **sig_out,
                    "positionId": res.position_id,
                    "regime": regime.compact(),
                    "configRevision": rev,
                },
            )
            self._last_signal[bot] = f"{label} ({mode})"
            return {
                "instrument": inst,
                "decision": "signal",
                "skipReason": None,
                "detail": signal.reason,
                "signal": sig_out,
                "regime": regime.public(),
            }
        if res.status == "UNKNOWN":
            self.store.audit(
                bot, "ORDER_UNKNOWN", f"{label}: {res.message}", instrument=inst, mode=mode
            )
            await self.reconcile()
        return blocked(res.skip_reason or "BLOCKED_RISK_GUARD", res.message)

    @staticmethod
    def position_limit_block(
        eff: EffectiveConfig, inst: str, open_rows: list[dict[str, Any]]
    ) -> str | None:
        """maxOpenPositions gate. ``per_instrument`` (default) counts only the bot's positions in
        ``inst``, so positions elsewhere never eat this instrument's quota; ``all_instruments``
        keeps the old bot-wide count. The global Hard Risk Guard and coordination caps are
        checked separately and still apply."""
        per_inst = eff.risk.positionLimitScope == "per_instrument"
        counted = [r for r in open_rows if r["instrument"] == inst] if per_inst else open_rows
        if len(counted) >= eff.risk.maxOpenPositions:
            scope_txt = f" untuk {inst}" if per_inst else " (semua instrumen)"
            return f"maxOpenPositions {eff.risk.maxOpenPositions}{scope_txt} tercapai"
        return None

    def _count_quote(self, bot: str, inst: str, regime: Any) -> None:
        s = self.quote_counters.setdefault(
            (bot, inst),
            {"cycles": 0, "stale": 0, "ages": [], "since": datetime.now(UTC).isoformat()},
        )
        s["cycles"] += 1
        if regime.stale and regime.quote is not None:
            s["stale"] += 1
        if regime.quoteAgeMs is not None:
            s["ages"].append(int(regime.quoteAgeMs))
            if len(s["ages"]) > 1000:
                del s["ages"][:200]

    def _apply_exit_modes(
        self, eff: EffectiveConfig, sig: EntrySignal, cs: float, inst: str, regime: Any
    ) -> EntrySignal | Skip:
        """management.slMode/tpMode/noTpRunner: replace the strategy's ATR-based SL/TP distances
        with fixed price / fixed USD distances (all bots). SL always remains (requireSL)."""
        m = eff.management
        if m.slMode == "atr" and m.tpMode == "atr" and not m.noTpRunner:
            return sig
        prof = get_instrument_profile(inst)
        basis = eff.risk.fixedLot or float(prof.volume_min)
        spread = float(getattr(regime, "spreadPrice", 0.0) or 0.0)
        d = 1 if sig.side == "buy" else -1
        sl_dist = sig.risk_distance
        if m.slMode == "fixed_price" and m.slFixedPrice:
            sl_dist = m.slFixedPrice
        elif m.slMode == "fixed_usd" and m.slFixedUsd:
            sl_dist = m.slFixedUsd / (basis * cs)
        floor = float(getattr(eff.strategy, "minSlSpreadMultiplier", 1.0)) * spread
        sl_dist = max(sl_dist, floor)
        tp: float | None = sig.take_profit
        tp_dist = abs(tp - sig.entry) if tp is not None else None
        if m.tpMode == "fixed_price" and m.tpFixedPrice:
            tp_dist = m.tpFixedPrice
        elif m.tpMode == "fixed_usd" and m.tpFixedUsd:
            tp_dist = m.tpFixedUsd / (basis * cs)
        if m.noTpRunner:
            tp_dist = None
        if tp_dist is not None:
            need = eff.filters.minTpToSpreadMultiplier * spread
            if tp_dist < need:
                return Skip(
                    "BLOCKED_SPREAD_RATIO",
                    f"TP tetap {tp_dist:.5g} < {eff.filters.minTpToSpreadMultiplier}x spread",
                    {"slMode": m.slMode, "tpMode": m.tpMode, "tpDistance": tp_dist},
                )
        meta = {
            **sig.meta,
            "exitModes": {"sl": m.slMode, "tp": m.tpMode, "noTpRunner": m.noTpRunner},
        }
        return replace(
            sig,
            stop_loss=sig.entry - d * sl_dist,
            take_profit=None if tp_dist is None else sig.entry + d * tp_dist,
            meta=meta,
        )

    async def _equity_usd(self) -> tuple[float | None, str]:
        """(equity in USD, problem). 0 when there is no free margin; None when unreadable."""
        try:
            account = await self._rt.active_adapter().get_account(
                self._rt.market_data.latest_tick
            )
            rate = account_units_per_usd(account)
            if rate is None:
                return None, "kurs USD akun tidak tersedia"
            if float(account.free_margin) <= 0:
                return 0.0, "margin bebas 0: tidak entry"
            return float(account.equity) / float(rate), ""
        except Exception as exc:
            return None, f"equity tidak terbaca: {exc}"

    def recent_closes(self, bot: str, mode: str, inst: str) -> list[dict[str, Any]]:
        rows = self.store.closed_positions(
            bot_id=bot,
            mode=mode,
            account_key=self._account_key_for(mode),
            since=_iso(time.time() - 86400),
            limit=200,
        )
        return [
            {
                "side": r["side"],
                "exit": insights.exit_category(r),
                "ts": _parse(r["closed_at"]) or 0.0,
            }
            for r in rows
            if r["instrument"] == inst
        ]

    def _size(
        self,
        eff: EffectiveConfig,
        sig: EntrySignal,
        cs: float,
        inst: str,
        *,
        equity_usd: float | None = None,
    ) -> tuple[float | None, str]:
        vmin, step, vmax = self.lot_rules(inst)
        dist = sig.risk_distance
        if dist <= 0 or cs <= 0:
            return None, "jarak SL tidak valid"
        base = eff.risk.riskPerTradeUsd
        equity_capped = False
        if eff.risk.maxRiskPctOfEquity is not None and equity_usd is not None:
            cap = eff.risk.maxRiskPctOfEquity / 100.0 * max(equity_usd, 0.0)
            equity_capped = cap < base
            base = min(base, cap)
        budget = base * sig.risk_scale
        by_risk = budget / (dist * cs)
        vol = by_risk
        if eff.risk.fixedLot and not eff.risk.adaptiveLot:
            fixed_risk = eff.risk.fixedLot * dist * cs
            if fixed_risk > budget * 1.0001:
                label = "anggaran equity" if equity_capped else "riskPerTradeUsd"
                prefix = "anggaran equity: " if equity_capped else ""
                return None, (
                    f"{prefix}lot tetap {eff.risk.fixedLot} berisiko ${fixed_risk:.3f} > {label} "
                    f"${budget:.3f}"
                )
            vol = eff.risk.fixedLot
        if sig.layer > 1 and sig.base_volume:
            vol = min(by_risk, sig.base_volume * sig.size_ratio)
        caps = [vmax]
        if eff.risk.maxLot:
            caps.append(eff.risk.maxLot)
        try:
            g = float(str(self._rt.store.get_risk_limits(instrument=inst).max_lot_per_trade))
            if g > 0:
                caps.append(g)
        except (TypeError, ValueError) as exc:
            logger.debug("global maxLot unreadable for %s: %s", inst, exc)
        vol = min(vol, *caps)
        vol = round(int(vol / step + 1e-9) * step, 8)
        if vol < vmin - 1e-12:
            risk_min = vmin * dist * cs
            fits = risk_min <= budget * 1.0001
            if sig.layer > 1 and fits and min(caps) >= vmin:
                if getattr(eff.strategy, "pyramidBelowMinLot", "skip") == "round_up_if_risk_ok":
                    return vmin, ""
                return None, (
                    f"pyramid di bawah lot minimum {vmin}, dilewati "
                    "(strategy.pyramidBelowMinLot=skip)"
                )
            if equity_capped and not fits:
                return None, (
                    f"anggaran equity ${budget:.3f} < risiko lot minimum {vmin} "
                    f"(${risk_min:.3f}): tidak entry"
                )
            return None, (
                f"lot minimum {vmin} berisiko ${risk_min:.3f} > riskPerTradeUsd "
                f"${eff.risk.riskPerTradeUsd:.3f}"
            )
        return vol, ""

    async def _conflict(
        self, bot: str, inst: str, mode: str, sig: EntrySignal, volume: float, cs: float
    ) -> Skip | None:
        coord = effective_coordination(self.coordination(), mode)
        acct_key = self._account_key_for(mode)
        others: list[dict[str, Any]] = []
        for r in self.store.open_positions(instrument=inst, mode=mode, account_key=acct_key):
            others.append(
                {
                    "owner": r["bot_id"],
                    "side": r["side"],
                    "open": float(r["open_price"]),
                    "sl": float(r["stop_loss"]) if r["stop_loss"] is not None else None,
                    "units": float(r["volume"]) * float(r["contract_size"] or cs),
                    "positionId": str(r["position_id"]),
                }
            )
        # Broker positions of every instrument (the adapter lists the whole account), so
        # manual/AI positions on a non-active instrument count for direction and risk too.
        try:
            adapter = self._rt.active_adapter()
            positions = await adapter.list_positions(self._rt.market_data.latest_tick)
        except Exception:
            positions = []
        mine_pids = set(self.store.owners_map(self.bridge.account_key(self._broker_mode())))
        for p in positions:
            if normalize_instrument(p.instrument) != inst or str(p.id) in mine_pids:
                continue
            owner = self.bridge.owner_of(self._broker_mode(), str(p.id))
            others.append(
                {
                    "owner": owner,
                    "side": p.side,
                    "open": float(p.open_price),
                    "sl": float(p.stop_loss) if p.stop_loss else None,
                    "units": float(p.volume) * cs,
                    "positionId": str(p.id),
                }
            )
        policy = coord["oppositeDirectionPolicy"]
        prio = coord["botPriority"]
        for o in others:
            if o["side"] == sig.side or policy == "allow_independent":
                continue
            owner = o["owner"]
            block = False
            if owner == bot:
                block = True  # own opposite position: never self-hedge (except allow_independent)
            elif policy == "block_same_symbol":
                block = True
            elif policy == "priority_wins":
                block = priority_rank(prio, owner) < priority_rank(prio, bot)
            if block:
                who = "milik sendiri" if owner == bot else BOT_NAMES.get(owner, owner)
                return Skip(
                    "BLOCKED_CONFLICT_DIRECTION",
                    f"{who} memegang {o['side'].upper()} di {inst} (kebijakan {policy})",
                    {
                        "policy": policy,
                        "mode": mode,
                        "signalSide": sig.side,
                        "blockingBotId": owner,
                        "blockingPositionId": o["positionId"],
                        "blockingSide": o["side"],
                    },
                )
        cap_total = coord.get("maxTotalOpenPositionsAllBots")
        if cap_total is not None:
            open_all = self.store.open_positions(mode=mode, account_key=acct_key)
            if len(open_all) >= int(cap_total):
                return Skip(
                    "BLOCKED_TOTAL_POSITIONS",
                    f"total posisi semua bot {len(open_all)} >= {cap_total} ({mode})",
                    {
                        "mode": mode,
                        "openPositions": len(open_all),
                        "cap": int(cap_total),
                        "holders": [
                            {"botId": r["bot_id"], "positionId": str(r["position_id"])}
                            for r in open_all
                        ],
                    },
                )
        if coord["sameDirectionStackingPolicy"] == "max_combined_risk":
            total = sig.risk_distance * volume * cs
            contrib: list[dict[str, Any]] = []
            for o in others:
                if o["sl"] is None:
                    continue
                d = 1 if o["side"] == "buy" else -1
                risk = (o["open"] - o["sl"]) * d * o["units"]
                if risk > 0:
                    total += risk
                    contrib.append(
                        {
                            "botId": o["owner"],
                            "positionId": o["positionId"],
                            "riskUsd": round(risk, 4),
                        }
                    )
            cap = float(coord["maxCombinedInstrumentRiskUsd"])
            if total > cap:
                return Skip(
                    "BLOCKED_COMBINED_RISK",
                    f"risiko gabungan {inst} ${total:.2f} > ${cap:.2f}",
                    {
                        "mode": mode,
                        "totalRiskUsd": round(total, 4),
                        "capUsd": cap,
                        "newSignalRiskUsd": round(sig.risk_distance * volume * cs, 4),
                        "positions": contrib,
                    },
                )
        return None

    def _broker_mode(self) -> str:
        return "live" if self._engine_mode() == "real" else "demo_sim"

    def _account_key_for(self, mode: str | None = None) -> str:
        return self.bridge.account_key(mode or self._broker_mode())

    # -- management -----------------------------------------------------------------------------

    async def _manage(self, bot: str, st: dict[str, Any]) -> None:
        acct_key = self._account_key_for(self._broker_mode())
        rows = [
            r
            for r in self.store.open_positions(bot_id=bot)
            if r["mode"] == "shadow" or r["account_key"] == acct_key
        ]
        if not rows:
            return
        broker: dict[str, Any] | None = None
        if any(r["mode"] != "shadow" and self._mode_live_for(r["mode"]) for r in rows):
            try:
                adapter = self._rt.active_adapter()
                broker = {
                    str(p.id): p
                    for p in await adapter.list_positions(self._rt.market_data.latest_tick)
                }
            except Exception:
                broker = None
        cfg, _ = self.config(bot)
        for row in rows:
            inst = row["instrument"]
            if row["mode"] != "shadow" and not self._mode_live_for(row["mode"]):
                continue  # engine is on another mode; reconcile when it comes back
            async with self.bridge.lock(bot, inst):
                # The AI Autopilot layer shares this lock: it may have moved the SL or closed the
                # row while this pass was waiting, so act on the stored state, not the older copy.
                stored = self.store.position(row["id"])
                if stored is None or stored["status"] != "open":
                    continue
                row.update(stored)
                quote = await self.hub.quote(inst)
                if quote is None:
                    continue
                self._track_excursion(row, quote)
                if row["mode"] == "shadow":
                    if self._shadow_hit(bot, row, quote):
                        continue
                elif broker is not None and str(row["position_id"]) not in broker:
                    await self._broker_gone(bot, row, quote)
                    continue
                elif broker is not None:
                    self._observe_broker(bot, row, broker[str(row["position_id"])])
                    self._adopt_smaller_volume(bot, row, broker[str(row["position_id"])])
                try:
                    eff = effective_config(cfg, inst, self._account_profile())
                    regime = await self.regime.snapshot(
                        inst, max_quote_age_ms=eff.filters.maxQuoteAgeMs
                    )
                except Exception as exc:
                    logger.debug("manage regime %s/%s failed: %s", bot, inst, exc)
                    continue
                if regime.quote is None:
                    continue
                # Judge the quote read just now, not the one inside the cached regime, and with
                # more patience than an entry: the broker pushes only price changes, and a stop
                # must keep following in a quiet market.
                if quote.age_ms() > max(eff.filters.maxQuoteAgeMs, MANAGE_MAX_QUOTE_AGE_MS):
                    continue
                ctx = self._manage_context(
                    eff, regime, quote, [r for r in rows if r["instrument"] == inst]
                )
                for action in manage_actions(bot, ctx, row):
                    if self.guard.conflicts(row, action.kind, action.new_sl):
                        continue  # wait until the AI layer's unknown outcome is reconciled
                    await self._apply(bot, row, action, quote)
                    row = (
                        next(
                            (
                                r
                                for r in self.store.open_positions(
                                    bot_id=bot, account_key=row["account_key"]
                                )
                                if r["id"] == row["id"]
                            ),
                            None,
                        )
                        or {}
                    )
                    if not row:
                        break

    @staticmethod
    def _manage_context(
        eff: EffectiveConfig, regime: RegimeSnapshot, quote: Quote, positions: list[dict[str, Any]]
    ) -> StrategyContext:
        prof = get_instrument_profile(eff.instrument)
        return StrategyContext(
            instrument=eff.instrument,
            cfg=eff,
            regime=regime,
            now_ts=time.time(),
            positions=positions,
            lot_step=float(prof.volume_step),
            min_lot=float(prof.volume_min),
            min_stop_distance=float(prof.sl_plus_buffer),
            point_digits=int(quote.point_digits),
            live_bid=quote.bid,
            live_ask=quote.ask,
        )

    def exit_plan(self, row: dict[str, Any]) -> list[dict[str, Any]] | None:
        """Chart levels of one open row; ``None`` while quote or candles are not loaded yet."""
        inst = row["instrument"]
        regime = self.regime.last(inst)
        quote = self.hub._feed(inst).last_quote  # noqa: SLF001
        if regime is None or quote is None:
            return None
        try:
            cfg, _ = self.config(row["bot_id"])
            eff = effective_config(cfg, inst, self._account_profile())
            plan = exit_plan(self._manage_context(eff, regime, quote, [row]), row["bot_id"], row)
            auto = self.guard.exit_levels(row, quote.ask - quote.bid, int(quote.point_digits))
            d = 1 if row["side"] == "buy" else -1
            return sorted(plan + auto, key=lambda lv: float(lv["price"]) * d)
        except Exception as exc:  # a preview must never break the chart feed
            logger.warning("exit plan %s failed: %s", row.get("position_id"), exc)
            return None

    def be_stage_done(self, row: dict[str, Any]) -> bool:
        """Is the current stop at least as good as the BE+ stop of the bot's own rules?"""
        regime = self.regime.last(row["instrument"])
        quote = self.hub._feed(row["instrument"]).last_quote  # noqa: SLF001
        if regime is None or quote is None or row["stop_loss"] is None:
            return False
        cfg, _ = self.config(row["bot_id"])
        eff = effective_config(cfg, row["instrument"], self._account_profile())
        ctx = self._manage_context(eff, regime, quote, [row])
        target = round(script_be_price(row["bot_id"], ctx, row), ctx.point_digits)
        return (float(row["stop_loss"]) - target) * (1 if row["side"] == "buy" else -1) >= -1e-9

    async def autopilot_exit_plans(self, instrument: str) -> dict[str, list[dict[str, Any]]]:
        """Chart levels of the positions the AI Autopilot desk manages, by position id."""
        out: dict[str, list[dict[str, Any]]] = {}
        tick = self._rt.market_data.latest_tick
        if tick is None or normalize_instrument(tick.instrument) != instrument:
            return out
        try:
            adapter = self._rt.active_adapter()
            for pos in await adapter.list_positions(tick):
                if normalize_instrument(pos.instrument) != instrument:
                    continue
                plan = self._rt.autopilot.desk.exit_plan(pos, tick, mode=adapter.mode)
                if plan is not None:
                    out[str(pos.id)] = plan
        except Exception as exc:  # a preview must never break the chart feed
            logger.warning("autopilot exit plans failed: %s", exc)
        return out

    def _observe_broker(self, bot: str, row: dict[str, Any], pos: Any) -> None:
        """Read-only bookkeeping on the broker position of a live row: attribution evidence
        (B7) and SL/TP changes that did not come from the bot (B2). Never alters the row's
        ``stop_loss`` / ``take_profit``, so management decisions are unchanged."""
        try:
            attr = json.loads(row.get("attribution_json") or "{}")
            if "commentReturned" not in attr and row.get("broker_cid"):
                comment = getattr(pos, "comment", None)
                tag = parse_comment_tag(make_comment_tag(ORIGIN_PYTHON_BOT, row["broker_cid"]))
                attr.update(
                    {
                        "positionIdReturned": attr.get("positionIdReturned", False),
                        "resolvedBy": attr.get("resolvedBy", "unknown"),
                        "commentReturned": bool(comment),
                        "commentTagMatches": bool(comment) and parse_comment_tag(comment) == tag,
                        "brokerComment": str(comment)[:80] if comment else None,
                        "observedAt": datetime.now(UTC).isoformat(),
                    }
                )
                self.store.update_position(row["id"], attribution_json=json.dumps(attr))
                row["attribution_json"] = json.dumps(attr)
            tol = 10 ** -get_instrument_profile(row["instrument"]).point_digits
            for field, seen_col, row_col, live in (
                ("stopLoss", "broker_sl", "stop_loss", pos.stop_loss),
                ("takeProfit", "broker_tp", "take_profit", pos.take_profit),
            ):
                value = float(live) if live else None
                prev = row.get(seen_col)
                prev = row.get(row_col) if prev is None else prev
                if value is None and row.get(seen_col) is None:
                    continue  # never seen at the broker: absence proves nothing
                if value is not None and prev is not None and abs(value - float(prev)) <= tol:
                    if row.get(seen_col) is None:
                        self.store.update_position(row["id"], **{seen_col: value})
                        row[seen_col] = value
                    continue
                if self._stale_read(row["id"], field, value, tol):
                    continue
                self.store.update_position(row["id"], **{seen_col: value})
                row[seen_col] = value
                self.store.add_sltp_change(
                    row, field, prev, value, "external", "berbeda di broker, bukan aksi bot"
                )
                self.store.audit(
                    bot,
                    "SLTP_EXTERNAL",
                    f"{row['instrument']} {field} berubah di luar bot: {prev} -> {value}",
                    instrument=row["instrument"],
                    mode=row["mode"],
                    payload={
                        "positionId": row["position_id"],
                        "field": field,
                        "from": prev,
                        "to": value,
                        "actor": "external",
                    },
                )
        except Exception as exc:  # bookkeeping must never stop position management
            logger.warning("observe broker position %s failed: %s", row.get("position_id"), exc)

    def _adopt_smaller_volume(self, bot: str, row: dict[str, Any], pos: Any) -> None:
        """Part of the position is gone at the broker: a partial close that got no answer, or one
        made outside the bot. Book it, so the next lot size is taken from what is really open."""
        gone = round(float(row["volume"]) - float(pos.volume), 8)
        if gone <= 1e-9 or float(pos.volume) <= 0:
            return
        if self.guard.conflicts(row, "partial_close", None):
            return  # the AI layer books its own request
        own = self._partial_unknown.pop(row["id"], None) is not None
        price = float(pos.current_price)
        usd = self.bridge.book_partial(row, gone, price)
        if own:
            self.store.update_position(row["id"], partial_done=1)
        row.update(self.store.position(row["id"]) or {})
        self.store.audit(
            bot,
            "PARTIAL_CLOSE",
            f"{row['instrument']} {'partial TP' if own else 'ditutup sebagian di luar bot'} "
            f"{gone:g} lot (perkiraan ${usd:+.2f})",
            instrument=row["instrument"],
            mode=row["mode"],
            payload={
                "positionId": row["position_id"],
                "price": price,
                "volume": gone,
                "realizedUsd": usd,
                "side": row["side"],
                "actor": f"bot:{bot}" if own else "external",
            },
        )

    def _stale_read(self, row_id: str, field: str, value: float | None, tol: float) -> bool:
        """True when the broker read still shows the level the bot replaced seconds ago."""
        history = [h for h in self.store.sltp_history(row_id) if h["field"] == field]
        if (
            not history
            or not history[-1]["actor"].startswith(("bot:", "autopilot:", "guardian:"))
            or value is None
        ):
            return False
        last = history[-1]
        at = _parse(last["at"]) or 0.0
        return (
            time.time() - at < STALE_READ_SECONDS
            and last["from"] is not None
            and abs(float(last["from"]) - value) <= tol
        )

    def _track_excursion(self, row: dict[str, Any], quote: Quote) -> None:
        px = quote.bid if row["side"] == "buy" else quote.ask
        d = 1 if row["side"] == "buy" else -1
        best = row.get("best_price")
        worst = row.get("worst_price")
        # Include the ticks since the previous cycle, so a short peak still counts for trailing.
        since = max(self._excursion_at.get(row["id"], 0.0), _parse(row["opened_at"]) or 0.0)
        self._excursion_at[row["id"]] = max(since, quote.observed_at)
        high, low = self.hub.extremes(row["instrument"], row["side"], since) or (px, px)
        top, bottom = max(high, px), min(low, px)
        good, bad = (top, bottom) if d > 0 else (bottom, top)
        upd: dict[str, Any] = {}
        if best is None or (good - float(best)) * d > 0:
            upd["best_price"] = good
        if worst is None or (bad - float(worst)) * d < 0:
            upd["worst_price"] = bad
        if upd:
            self.store.update_position(row["id"], **upd)
            row.update(upd)

    def _shadow_hit(self, bot: str, row: dict[str, Any], quote: Quote) -> bool:
        side = row["side"]
        sl = row.get("stop_loss")
        tp = row.get("take_profit")
        px = quote.bid if side == "buy" else quote.ask
        hit: tuple[float, str] | None = None
        if sl is not None and ((side == "buy" and px <= sl) or (side == "sell" and px >= sl)):
            locked = (float(sl) - float(row["open_price"])) * (1 if side == "buy" else -1) > 0
            hit = (float(sl), "SL+ kena" if locked else "SL kena")
        elif tp is not None and ((side == "buy" and px >= tp) or (side == "sell" and px <= tp)):
            hit = (float(tp), "TP kena")
        if hit is None:
            return False
        net = self.bridge.mark_closed(row, hit[0], f"shadow {hit[1]}")
        if net is not None:
            self._after_close(bot, row, net, f"shadow {hit[1]}", already_marked=True)
        return True

    def _row_still_open(self, row: dict[str, Any]) -> bool:
        """Also refreshes ``row``: a partial close may have been booked meanwhile."""
        stored = self.store.position(row["id"])
        if stored is None or stored["status"] != "open":
            return False
        row.update(stored)
        return True

    async def _broker_gone(self, bot: str, row: dict[str, Any], quote: Quote) -> None:
        """Position vanished at the broker (SL/TP hit, manual close, kill switch)."""
        closes: list[Any] = []
        history: list[Any] | None = None
        if row["mode"] == "live":
            history = await recovery.history_items(self)
            closes = [
                d
                for d in history or []
                if str(d.position_id or "") == str(row["position_id"])
                and d.kind in recovery.CLOSE_KINDS
                and d.exit_price
            ]
        if not self._row_still_open(row):  # booked by another task while awaiting
            return
        if closes:
            opened = next(
                (
                    d
                    for d in history or []
                    if str(d.position_id or "") == str(row["position_id"])
                    and d.kind == "open"
                    and d.entry_price
                ),
                None,
            )
            if opened is not None:
                self.store.update_position(row["id"], entry_fill_price=float(opened.entry_price))
            self._close_from_deals(bot, row, closes)
            return
        if row["mode"] == "live":
            first = self._gone_since.setdefault(row["id"], time.monotonic())
            if time.monotonic() - first < DEAL_WAIT_SECONDS:
                return  # deals can lag the position list; counters need the real fill
        self._gone_since.pop(row["id"], None)
        px = quote.bid if row["side"] == "buy" else quote.ask
        sl, tp = row.get("stop_loss"), row.get("take_profit")
        cands = [float(x) for x in (sl, tp) if x is not None]
        est = min(cands, key=lambda c: abs(c - px)) if cands else px
        reason = "ditutup di broker (SL/TP/manual, harga perkiraan)"
        net = self.bridge.mark_closed(row, est, reason)
        if net is not None:
            self._after_close(bot, row, net, reason, already_marked=True)

    def _close_from_deals(self, bot: str, row: dict[str, Any], closes: list[Any]) -> None:
        """Book a broker-side close at the volume-weighted price of its closing deals."""
        if not self._row_still_open(row):
            return
        left = float(row["volume"])
        taken = 0.0
        value = 0.0
        newest = sorted(closes, key=lambda d: d.timestamp, reverse=True)
        for d in newest:
            vol = min(left - taken, float(d.volume))
            if vol <= 1e-9:
                break
            taken += vol
            value += vol * float(d.exit_price)
        if taken <= 0:
            return
        self._gone_since.pop(row["id"], None)
        self._record_slippage(row, newest[0].kind, value / taken, taken)
        kind = {"sl": "SL kena", "tp": "TP kena", "stop_out": "stop out"}.get(newest[0].kind)
        reason = f"ditutup di broker ({kind or 'close'})"
        net = self.bridge.mark_closed(row, value / taken, reason)
        if net is None:
            return
        self.store.update_position(row["id"], closed_at=newest[0].timestamp.isoformat())
        self._after_close(bot, row, net, reason, already_marked=True)

    def _record_slippage(
        self, row: dict[str, Any], kind: str, exit_price: float, volume: float
    ) -> None:
        """Planned SL/TP level vs the broker exit fill. Positive slippage = worse than planned."""
        if kind not in ("sl", "tp"):
            return
        seen, own = (
            ("broker_sl", "stop_loss") if kind == "sl" else ("broker_tp", "take_profit")
        )
        planned = row.get(seen) if row.get(seen) is not None else row.get(own)
        if planned is None:
            return
        d = 1 if row["side"] == "buy" else -1
        slip = (float(planned) - exit_price) * d
        usd = slip * volume * float(row["contract_size"] or 1.0)
        self.store.update_position(
            row["id"],
            exit_planned_kind=kind,
            exit_planned_price=float(planned),
            exit_slippage_price=round(slip, 6),
            exit_slippage_usd=round(usd, 4),
        )

    def _audit_refusal(self, bot: str, row: dict[str, Any], text: str, **more: Any) -> None:
        """Audit a refused change of a position, at most once a minute per position."""
        key = f"{bot}:{row['id']}"
        now = time.monotonic()
        if now - self._sl_reject_audit_at.get(key, -1e9) < 60.0:
            return
        self._sl_reject_audit_at[key] = now
        self.store.audit(
            bot,
            "ERROR",
            f"{row['instrument']} {text}"[:400],
            instrument=row["instrument"],
            mode=row["mode"],
            payload={"positionId": row["position_id"], **more},
        )

    async def _apply(
        self, bot: str, row: dict[str, Any], action: ManageAction, quote: Quote
    ) -> None:
        try:
            if action.kind == "modify_sl":
                if action.new_sl is None:
                    if action.mark_partial:
                        self.store.update_position(row["id"], partial_done=1)
                    return
                prev_sl = row.get("stop_loss")
                res = await self.bridge.modify_sl(bot, row, action.new_sl, action.reason)
                if not res.ok:
                    self._audit_refusal(
                        bot,
                        row,
                        f"modify SL ditolak: {res.message}",
                        requestedStopLoss=action.new_sl,
                        previousStopLoss=prev_sl,
                        slState=action.sl_state,
                    )
                    return
                if res.ok:
                    upd: dict[str, Any] = {}
                    if action.sl_state:
                        upd["sl_state"] = action.sl_state
                    if action.mark_partial:
                        upd["partial_done"] = 1
                    if upd:
                        self.store.update_position(row["id"], **upd)
                    self.store.audit(
                        bot,
                        "SLTP_MODIFIED",
                        f"{row['instrument']} {action.reason}",
                        instrument=row["instrument"],
                        mode=row["mode"],
                        payload={
                            "positionId": row["position_id"],
                            "previousStopLoss": prev_sl,
                            "stopLoss": action.new_sl,
                            "slState": action.sl_state,
                            "actor": f"bot:{bot}",
                        },
                    )
                return
            if action.kind == "partial_close":
                sent = self._partial_unknown.get(row["id"])
                if sent is not None and time.monotonic() - sent < PARTIAL_UNKNOWN_HOLD_SECONDS:
                    return
                self._partial_unknown.pop(row["id"], None)
                res = await self.bridge.close(
                    bot, row, quote=quote, reason=action.reason, fraction=action.close_fraction
                )
                if res.ok and res.booked:
                    if action.mark_partial:
                        self.store.update_position(row["id"], partial_done=1)
                    px = quote.bid if row["side"] == "buy" else quote.ask
                    self.store.audit(
                        bot,
                        "PARTIAL_CLOSE",
                        f"{row['instrument']} {action.reason} (${float(res.message):+.2f})",
                        instrument=row["instrument"],
                        mode=row["mode"],
                        payload={
                            "positionId": row["position_id"],
                            "price": px,
                            "realizedUsd": float(res.message),
                            "side": row["side"],
                        },
                    )
                elif not res.ok:
                    if res.status == "UNKNOWN":
                        self._partial_unknown[row["id"]] = time.monotonic()
                    self._audit_refusal(bot, row, f"partial TP ditolak: {res.message}")
                return
            if action.kind == "close":
                res = await self.bridge.close(bot, row, quote=quote, reason=action.reason)
                if res.ok and res.booked:
                    self._after_close(
                        bot, row, float(res.message), action.reason, event=action.event_type
                    )
        except OwnershipViolation:
            raise
        except Exception as exc:
            self.store.audit(
                bot,
                "ERROR",
                f"{action.kind} gagal: {exc}"[:400],
                instrument=row["instrument"],
                mode=row["mode"],
            )

    def _after_close(
        self,
        bot: str,
        row: dict[str, Any],
        net_or_last: float,
        reason: str,
        *,
        already_marked: bool = False,
        event: str = "POSITION_CLOSED",
    ) -> None:
        fresh = next(
            (r for r in self.store.closed_positions(bot_id=bot, limit=50) if r["id"] == row["id"]),
            None,
        )
        net = (
            float(fresh["net_pnl_usd"])
            if fresh and fresh["net_pnl_usd"] is not None
            else net_or_last
        )
        px = float(fresh["close_price"]) if fresh and fresh["close_price"] is not None else None
        self.store.audit(
            bot,
            event,
            f"{row['instrument']} {row['side'].upper()} ditutup: {reason} (${net:+.2f})"[:400],
            instrument=row["instrument"],
            mode=row["mode"],
            payload={
                "positionId": row["position_id"],
                "netPnlUsd": net,
                "price": px,
                "side": row["side"],
                "layer": row.get("pyramid_layer"),
            },
        )
        st = self._state(bot)
        cfg, _ = self.config(bot)
        if net < 0:
            streak = int(st["consecutive_losses"] or 0) + 1
            if streak >= cfg.risk.maxConsecutiveLosses:
                until = datetime.now(UTC) + timedelta(seconds=cfg.risk.cooldownSecondsAfterStreak)
                self.store.update_state(bot, consecutive_losses=0, cooldown_until=until.isoformat())
                msg = (
                    f"COOLDOWN {cfg.risk.cooldownSecondsAfterStreak}s setelah {streak} rugi "
                    "beruntun"
                )
                self.store.audit(bot, "LIFECYCLE", msg, mode=row["mode"])
                self._notify(
                    bot,
                    "cooldown_bot_streak",
                    mode=row["mode"],
                    instrument=row["instrument"],
                    reason=f"{streak} rugi beruntun. Entry baru {BOT_NAMES[bot]} ditahan "
                    f"{cfg.risk.cooldownSecondsAfterStreak // 60} menit.",
                    recheck_at=until.isoformat(),
                    net=net,
                    dedupe=f"pyb-cooldown:{bot}:{until.isoformat()}",
                )
            else:
                self.store.update_state(bot, consecutive_losses=streak)
        else:
            self.store.update_state(bot, consecutive_losses=0)

    # -- reconciliation -------------------------------------------------------------------------

    async def reconcile(self) -> None:
        """Explain UNKNOWN orders and book rows whose broker position is gone."""
        await recovery.reconcile(self)

    async def _reconcile_loop(self) -> None:
        while self._running:
            await asyncio.sleep(RECONCILE_INTERVAL_SECONDS)
            try:
                await self.reconcile()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Python bots periodic reconcile failed")

    def pending_unknown(self, bot: str, inst: str, mode: str) -> list[dict[str, Any]]:
        if mode == "shadow":
            return []
        key = self.bridge.account_key(mode)
        return [
            o
            for o in self.store.unknown_orders(bot)
            if o["instrument"] == inst and recovery.belongs_to(o, mode, key)
        ]

    async def release_unknown_orders(
        self,
        bot: str,
        *,
        instrument: str | None,
        by: str,
        reason: str,
        acknowledged: list[str] | None = None,
    ) -> list[str]:
        """Owner decision: stop waiting for orders the broker could not explain.

        Refused (nothing released) when the order is young enough to still fill, when positions,
        deals or the operation status cannot be read or leave it open, or when a position or
        opening deal that no bot or known origin claims could still be the order. The owner may
        name such positions in ``acknowledged`` after checking they are not the bot's.
        """
        self._check_bot(bot)
        reason = reason.strip() or "keputusan pemilik"
        recovery.drop_snapshot_cache(self)
        await self.reconcile()
        targets = [
            o
            for o in self.store.unknown_orders(bot)
            if o["status"] == "UNKNOWN" and (not instrument or o["instrument"] == instrument)
        ]
        if not targets:
            return []
        mode = self._broker_mode()
        key = self.bridge.account_key(mode)
        if any(not recovery.belongs_to(o, mode, key) for o in targets):
            raise LifecycleError(
                409,
                "reconcile_unavailable",
                "order tertahan milik mode/akun lain; aktifkan akun itu dulu agar bisa dicek",
            )
        created = [_parse(o["created_at"]) or time.time() for o in targets]
        wait = recovery.RELEASE_MIN_AGE_SECONDS - (time.time() - max(created))
        if wait > 0:
            raise LifecycleError(
                409,
                "order_too_recent",
                f"order masih bisa terisi di broker; coba lagi dalam {math.ceil(wait)} detik",
            )
        for o in targets:
            problem = await recovery.operation_problem(self, o)
            if problem:
                raise LifecycleError(
                    409, "reconcile_unavailable", f"{problem}; tahanan tidak dilepas"
                )
        deals = await recovery.deals_since(self, min(created) - recovery.MATCH_BEFORE_SECONDS)
        if deals is None:
            raise LifecycleError(
                409,
                "reconcile_unavailable",
                "riwayat deal broker tidak terbaca lengkap, tahanan tidak dilepas",
            )
        recovery.drop_snapshot_cache(self)
        try:  # last read before the decision
            positions = await recovery.broker_positions(self)
        except Exception as exc:
            raise LifecycleError(
                409,
                "reconcile_unavailable",
                f"posisi broker tidak terbaca, tahanan tidak dilepas: {exc}",
            ) from exc
        known = {str(x) for x in acknowledged or []}
        orphans = sorted(
            {
                p["positionId"]
                for o in targets
                for p in recovery.suspects(self, o, positions)
                if p["positionId"] not in known
            }
            | {pid for o in targets for pid in recovery.deal_suspects(self, o, deals, known)}
        )
        if orphans:
            raise LifecycleError(
                409,
                "orphan_position_possible",
                "posisi yatim mungkin milik order ini: "
                + ", ".join(orphans)
                + ". Tutup/cek di broker, atau kirim acknowledgePositionIds bila itu bukan "
                "posisi bot.",
            )
        released: list[str] = []
        waiting = {
            o["client_order_id"]
            for o in self.store.unknown_orders(bot)
            if o["status"] == "UNKNOWN"
        }
        for o in targets:
            if o["client_order_id"] not in waiting:
                continue  # the periodic reconcile explained it during the reads above
            self.store.resolve_order(
                o["client_order_id"], "REJECTED", message=f"dilepas {by}: {reason}"[:300]
            )
            self.hold_suspects.pop(o["client_order_id"], None)
            self.store.audit(
                bot,
                "ORDER_UNKNOWN",
                f"order {o['client_order_id']} dilepas oleh {by}: {reason}"[:400],
                instrument=o["instrument"],
                mode=o["mode"],
                payload={"reason": reason, "by": by, "acknowledgePositionIds": sorted(known)},
            )
            released.append(o["client_order_id"])
        return released

    def order_holds(self, bot: str | None = None) -> list[dict[str, Any]]:
        """Orders that hold an instrument: why, how old, and which positions look suspicious."""
        now = time.time()
        out: list[dict[str, Any]] = []
        for o in self.store.unknown_orders(bot):
            if o["status"] != "UNKNOWN":
                continue
            out.append(
                {
                    "botId": o["bot_id"],
                    "instrument": o["instrument"],
                    "side": o["side"],
                    "mode": o["mode"],
                    "volume": recovery.intent_of(o).get("volume"),
                    "clientOrderId": o["client_order_id"],
                    "createdAt": o["created_at"],
                    "ageSeconds": int(now - (_parse(o["created_at"]) or now)),
                    "reason": o.get("message") or "hasil order belum diketahui",
                    "suspectedPositions": self.hold_suspects.get(o["client_order_id"], []),
                }
            )
        return out

    # ------------------------------------------------------------------------------------------
    # read models
    # ------------------------------------------------------------------------------------------

    def _status(self, bot: str, st: dict[str, Any], open_count: int) -> str:
        if self._is_day_halted(bot, st):
            return "DAY_HALTED"
        if not st["enabled"]:
            return "OFF"
        if st["last_error"]:
            last = _parse(st["last_cycle_at"])
            if last is None or time.time() - last > 120:
                return "ERROR"
        cd = _parse(st["cooldown_until"])
        if cd is not None and cd > time.time():
            return "COOLDOWN"
        if st["paused"]:
            return "PAUSED"
        if open_count:
            return "IN_POSITION"
        return "SCANNING"

    def summary(self, bot: str) -> dict[str, Any]:
        st = self._state(bot)
        cfg, rev = self.config(bot)
        mode = st["execution_mode"]
        acct_key = self._account_key_for(mode)
        open_rows = self.store.open_positions(bot_id=bot, mode=mode, account_key=acct_key)
        today = self._today_rows(bot, mode)
        realized = sum(float(r["net_pnl_usd"] or 0) for r in today)
        wins = sum(1 for r in today if float(r["net_pnl_usd"] or 0) > 0)
        cd = _parse(st["cooldown_until"])
        start = self._day_start(st)
        trades_today = sum(
            1
            for r in self.store.closed_positions(
                bot_id=bot, mode=mode, since=start, account_key=acct_key
            )
        ) + sum(1 for r in open_rows if r["opened_at"] >= start)
        month_start = self._month_start()
        month_pnl, month_trades = self.store.closed_pnl_since(
            bot_id=bot, mode=mode, since=month_start, account_key=acct_key
        )
        return {
            "botId": bot,
            "botName": BOT_NAMES[bot],
            "botEngine": "python",
            "strategyVersion": STRATEGY_VERSION,
            "enabled": bool(st["enabled"]),
            "executionMode": mode if st["enabled"] else st["execution_mode"],
            "status": self._status(bot, st, len(open_rows)),
            "paused": bool(st["paused"]),
            "activeInstruments": list(cfg.instruments),
            "openPositionsCount": len(open_rows),
            "todayRealizedPnlUsd": round(realized, 2),
            "todayFloatingPnlUsd": round(sum(self._floating(r) for r in open_rows), 2),
            "todayTrades": trades_today,
            "winRateToday": round(wins / len(today), 4) if today else None,
            # same basis as todayRealizedPnlUsd (closed trades, current execution mode), but
            # from the 1st of the WIB month 00:00 and unaffected by a manual daily reset
            "monthRealizedPnlUsd": round(month_pnl, 2),
            "monthTrades": month_trades,
            "monthStartAt": month_start,
            "consecutiveLosses": int(st["consecutive_losses"] or 0),
            "cooldownUntil": st["cooldown_until"] if cd is not None and cd > time.time() else None,
            "dailyHalted": self._is_day_halted(bot, st),
            "configRevision": rev,
            "lastCycleAt": st["last_cycle_at"],
            "lastSignalSummary": st["last_signal_summary"],
            "lastError": st["last_error"],
            "sizingWarnings": self.sizing_warnings(bot, cfg),
            "orderHolds": self.order_holds(bot),
            "aiAutopilot": self.guard.status(bot),
            **self.executable_view(bot, mode),
        }

    def sizing_warnings(self, bot: str, cfg: BotConfig) -> list[dict[str, Any]]:
        """Per instrument: can the minimum lot fit inside riskPerTradeUsd for a typical SL?

        level "blocked": signals were refused in the last 24h because the minimum lot already
        risks more than riskPerTradeUsd, and the current budget is still below the last need.
        level "tight": the largest SL the budget allows at the minimum lot is below the current
        ATR M5, so most setups will be refused. level "ok" otherwise (also when ATR is not known
        yet).
        """
        since = int(time.time()) - 86400
        counts = self.store.skip_breakdown(bot_id=bot, mode=None, since_ts=since)
        out: list[dict[str, Any]] = []
        for inst in cfg.instruments:
            eff = effective_config(cfg, inst, self._account_profile())
            prof = get_instrument_profile(inst)
            vmin = float(prof.volume_min)
            per_unit = vmin * self._contract_size(inst)
            if per_unit <= 0:
                continue
            risk = float(eff.risk.riskPerTradeUsd)
            max_sl = risk / per_unit
            snap = self.regime.last(inst)
            atr5 = snap.atrM5 if snap is not None else None
            blocked = int(counts.get((bot, inst), {}).get("BLOCKED_MIN_LOT_RISK", 0))
            last = self._min_lot_block.get((bot, inst))
            if last is None:  # after a restart: rebuild from the persisted blocked signals
                persisted = next(
                    (
                        v
                        for v in self.store.virtual_rows(
                            kind="blocked",
                            bot_id=bot,
                            skip_reason="BLOCKED_MIN_LOT_RISK",
                            since=_iso(time.time() - 86400),
                            limit=50,
                        )
                        if v["instrument"] == inst
                    ),
                    None,
                )
                if persisted is not None:
                    dist = abs(float(persisted["entry"]) - float(persisted["sl"]))
                    last = {
                        "requiredRiskUsd": round(per_unit * dist, 3),
                        "slDistance": round(dist, 5),
                        "at": insights.utc_iso(persisted["created_at"]),
                    }
            # A refusal only still applies while the budget is below what it needed; after the
            # user raises riskPerTradeUsd the 24h count alone must not keep the warning up.
            if blocked > 0 and (last is None or last["requiredRiskUsd"] > risk + 1e-9):
                level = "blocked"
            elif atr5 is not None and max_sl < atr5:
                level = "tight"
            else:
                level = "ok"
            ref_sl = max(atr5 or 0.0, float(last["slDistance"]) if last else 0.0)
            reason = {
                "blocked": (
                    f"sinyal ditolak dalam 24 jam karena lot minimum {vmin} berisiko "
                    f"${last['requiredRiskUsd'] if last else '?'} > riskPerTradeUsd ${risk}"
                ),
                "tight": (
                    f"SL maksimum {round(max_sl, 5)} < ATR M5 {round(atr5 or 0, 5)}: sebagian "
                    "besar setup akan ditolak"
                ),
                "ok": "lot minimum muat dalam riskPerTradeUsd untuk SL setara ATR M5",
            }[level]
            # Share of the last 24h signals cut to the minimum lot or refused for lot size.
            opened = [
                r
                for r in self.store.positions_since(bot, inst, _iso(time.time() - 86400))
                if int(r["pyramid_layer"] or 1) == 1
            ]
            refused = sum(
                1
                for v in self.store.virtual_rows(
                    kind="blocked", bot_id=bot, since=_iso(time.time() - 86400), limit=5000
                )
                if v["instrument"] == inst
                and v["skip_reason"] in ("BLOCKED_MIN_LOT_RISK", "BLOCKED_EQUITY_RISK")
            )
            total = len(opened) + refused
            at_min = sum(1 for r in opened if float(r["initial_volume"]) <= vmin + 1e-9)

            def pct(n: int, of: int = total) -> float | None:
                return round(n * 100.0 / of, 1) if of else None

            out.append(
                {
                    "signals24h": total,
                    "atMinLotPct24h": pct(at_min),
                    "rejectedLotPct24h": pct(refused),
                    "instrument": inst,
                    "level": level,
                    "levelReason": reason,
                    "suggestedRiskPerTradeUsd": round(per_unit * ref_sl, 3) if ref_sl else None,
                    "suggestionBasis": (
                        "lot minimum x kontrak x max(ATR M5, SL yang terakhir ditolak)"
                        if ref_sl
                        else "ATR belum tersedia"
                    ),
                    "minLot": vmin,
                    "minLotRiskPerPriceUnitUsd": round(per_unit, 4),
                    "riskPerTradeUsd": risk,
                    "maxSlDistance": round(max_sl, 5),
                    "atrM5": round(atr5, 5) if atr5 is not None else None,
                    "blockedSignals24h": blocked,
                    "lastRequiredRiskUsd": last["requiredRiskUsd"] if last else None,
                    "lastBlockedAt": last["at"] if last else None,
                }
            )
        return out

    def account_info(self) -> dict[str, Any]:
        profile = self._account_profile()
        cent = profile == "standard_cent"
        return {
            "profile": profile,
            "key": self.bridge.account_key(self._broker_mode()),
            "engineMode": self._engine_mode(),
            "balanceUnit": "USC (cent)" if cent else "USD",
            "lotUnit": "cent lot (1 lot = 1/100 kontrak standar)" if cent else "standard lot",
            "riskUnitNote": (
                "riskPerTradeUsd/maxDailyLossUsd dihitung dalam USD. Pada Standard Cent saldo "
                "dalam sen (USC): 1 USD = 100 USC, jadi risiko $0.50 = 50 USC."
                if cent
                else "riskPerTradeUsd/maxDailyLossUsd dan saldo sama-sama dalam USD."
            ),
            "usdToAccountUnit": 100 if cent else 1,
        }

    def effective_view(
        self, bot: str, instrument: str | None, account_profile: str | None
    ) -> dict[str, Any]:
        """Effective config for an instrument and account profile, with the layers applied."""
        self._check_bot(bot)
        cfg, rev = self.config(bot)
        inst = normalize_instrument(
            instrument or (cfg.instruments[0] if cfg.instruments else self.hub.active_instrument())
        )
        profile = account_profile if account_profile is not None else self._account_profile()
        eff = effective_config(cfg, inst, profile)
        layers = []
        if profile and profile in cfg.accountProfileOverrides:
            layers.append({"layer": f"accountProfileOverrides.{profile}",
                           "values": cfg.accountProfileOverrides[profile]})
        for key, flat in cfg.instrumentOverrides.items():
            if normalize_instrument(key) == inst:
                layers.append({"layer": f"instrumentOverrides.{key}", "values": flat})
        return {
            "botId": bot,
            "instrument": inst,
            "accountProfile": profile,
            "activeAccountProfile": self._account_profile(),
            "configRevision": rev,
            "layersApplied": layers,
            "effective": {
                "risk": eff.risk.model_dump(),
                "filters": eff.filters.model_dump(),
                "strategy": eff.strategy.model_dump(),
                "management": eff.management.model_dump(),
            },
            "overridePrecedence": (
                "base < accountProfileOverrides[profile] < instrumentOverrides[instrument]"
            ),
            "resolved": resolved_behaviour(cfg, eff),
            "note": (
                "Override memakai kunci datar (nama field strategy.*, management.*, risk.*, "
                "filters.*) dan divalidasi sama seperti config utama."
            ),
        }

    # -- instrument choice and per-instrument settings ----------------------------------------

    @staticmethod
    def _canon_instrument(raw: str, path: str = "instrument") -> str:
        txt = (raw or "").strip()
        canon = normalize_instrument(txt)
        if not is_supported_instrument(txt) or canon not in SUPPORTED_INSTRUMENTS:
            raise ConfigError(
                [f"{path}: instrumen tidak didukung: {raw!r}"],
                [
                    {
                        "path": path,
                        "received": raw,
                        "allowed": list(SUPPORTED_INSTRUMENTS),
                        "message": "instrumen tidak didukung",
                    }
                ],
            )
        return canon

    @staticmethod
    def _override_block(cfg: BotConfig, inst: str) -> dict[str, Any]:
        """Merged override block of one instrument (keys stored as XAUUSD or XAUUSDm alike)."""
        out: dict[str, Any] = {}
        for key, flat in cfg.instrumentOverrides.items():
            if normalize_instrument(key) == inst:
                out.update(flat)
        return out

    def _instrument_item(self, cfg: BotConfig, inst: str, profile: str | None) -> dict[str, Any]:
        eff = effective_config(cfg, inst, profile)
        block = self._override_block(cfg, inst)
        return {
            "instrument": inst,
            "selected": inst in cfg.instruments,
            "enabled": inst in cfg.instruments,
            "overrides": block,
            "overrideCount": len(block),
            "effective": {
                "risk": eff.risk.model_dump(),
                "filters": eff.filters.model_dump(),
                "strategy": eff.strategy.model_dump(),
                "management": eff.management.model_dump(),
            },
        }

    def instrument_settings(self, bot: str) -> dict[str, Any]:
        self._check_bot(bot)
        cfg, rev = self.config(bot)
        profile = self._account_profile()
        return {
            "botId": bot,
            "configRevision": rev,
            "selectedInstruments": list(cfg.instruments),
            "supportedInstruments": list(SUPPORTED_INSTRUMENTS),
            "activeInstrument": self.hub.active_instrument(),
            "accountProfile": profile,
            "overridePrecedence": (
                "base < accountProfileOverrides[profile] < instrumentOverrides[instrument]"
            ),
            "note": (
                "Kunci override datar (contoh riskPerTradeUsd, risk.riskPerTradeUsd, "
                "minTpToSpreadMultiplier). Kunci tanpa override memakai setelan dasar bot."
            ),
            "items": {i: self._instrument_item(cfg, i, profile) for i in SUPPORTED_INSTRUMENTS},
        }

    def _validate_override_block(self, bot: str, cfg: BotConfig, block: dict[str, Any]) -> None:
        """Validate one flat override block over the bot's base config; structured 422."""
        items: list[dict[str, Any]] = []
        try:
            routed = _route_flat(bot, block)
        except ValueError as exc:  # unreachable after key canonicalisation, kept as a belt
            raise ConfigError([f"config: {exc}"]) from exc
        base = {
            "risk": cfg.risk.model_dump(),
            "filters": cfg.filters.model_dump(),
            "strategy": dict(cfg.strategy),
            "management": cfg.management.model_dump(),
        }
        for sec, vals in routed.items():
            if not vals:
                continue
            try:
                section_model(bot, sec).model_validate({**base[sec], **vals})
            except ValidationError as exc:
                for e in structured_errors(exc):
                    name = e["path"].split(".", 1)[0]
                    key = next(
                        (
                            k
                            for k in block
                            if k == name or k == f"{sec}.{name}"
                        ),
                        f"{sec}.{name}",
                    )
                    rest = e["path"][len(name) :]
                    items.append({**e, "path": f"config.{key}{rest}"})
        if items:
            raise ConfigError([f"{i['path']}: {i['message']}" for i in items], items)

    def update_instrument_settings(
        self,
        bot: str,
        instrument: str,
        patch: dict[str, Any],
        *,
        replace: bool = False,
        updated_by: str = "user",
        reason: str = "",
        confirm_live: bool = False,
        dry_run: bool = False,
        agent: dict[str, Any] | None = None,
        reset: bool = False,
    ) -> dict[str, Any]:
        """Merge (or replace / reset) ``instrumentOverrides[instrument]`` through the normal
        config commit, so validation, Hard Risk Guard, B4, mandates, audit, revision history and
        hot reload all apply. A ``null`` value removes that key's override."""
        self._check_bot(bot)
        inst = self._canon_instrument(instrument)
        cfg, rev = self.config(bot)
        canon: dict[str, Any] = {}
        errors: list[dict[str, Any]] = []
        for key, val in (patch or {}).items():
            try:
                canon[canonical_override_key(bot, str(key))] = val
            except ValueError as exc:
                errors.append({"path": f"config.{key}", "received": key, "message": str(exc)})
        if errors:
            raise ConfigError([f"{e['path']}: {e['message']}" for e in errors], errors)
        before = self._override_block(cfg, inst)
        block: dict[str, Any] = {}
        if not (replace or reset):
            for key, val in before.items():
                try:
                    block[canonical_override_key(bot, key)] = val
                except ValueError:
                    block[key] = val  # left for validate_config to report
        for key, val in canon.items():
            if val is None:
                block.pop(key, None)
            else:
                block[key] = val
        self._validate_override_block(bot, cfg, block)
        current = cfg.model_dump()
        overrides = {
            k: v
            for k, v in current["instrumentOverrides"].items()
            if normalize_instrument(k) != inst
        }
        if block:
            overrides[inst] = block
        new_raw = {**current, "instrumentOverrides": overrides}
        action = "reset" if reset else ("ganti" if replace else "ubah")
        label = f"setelan {inst} ({action})"
        out = self._commit_config(
            bot,
            current,
            new_raw,
            rev,
            updated_by,
            f"{label}: {reason}" if reason.strip() else label,
            confirm_live=confirm_live,
            dry_run=dry_run,
            agent=agent,
        )
        new_cfg = validate_config(bot, out.get("activeConfig") or out.get("effectiveConfig"))
        out.update(
            {
                "instrument": inst,
                "changed": bool(out.get("diff")),
                "previousOverrides": before,
                "overrides": self._override_block(new_cfg, inst),
                "effective": self._instrument_item(new_cfg, inst, self._account_profile())[
                    "effective"
                ],
            }
        )
        return out

    def _apply_instruments(
        self,
        bot: str,
        inst: str,
        new_list: list[str],
        label: str,
        *,
        updated_by: str,
        reason: str,
        confirm_live: bool,
        dry_run: bool,
        agent: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Commit a new ``cfg.instruments`` list for the dropdown and the per-instrument toggle.

        Open positions in an instrument that is switched off stay managed (``_manage`` walks
        every open row of the bot, whatever cfg.instruments says) until they close; only new
        entries stop. That is why switching off is allowed instead of refused with 409."""
        cfg, rev = self.config(bot)
        prev = list(cfg.instruments)
        mode = self._state(bot)["execution_mode"]
        active = self.hub.active_instrument()
        blk = self.exec_block(mode, inst)
        note = None
        if inst in new_list and blk is not None:
            note = (
                f"{inst} belum bisa dieksekusi pada mode {mode}: {blk.reason} ({blk.detail}). "
                "Sinyal di instrumen ini dilewati dengan alasan tersebut."
            )
        removed = [i for i in prev if i not in new_list]
        kept: dict[str, int] = {}
        acct_key = self._account_key_for(mode)
        for r in self.store.open_positions(bot_id=bot):
            if r["mode"] != "shadow" and r["account_key"] != acct_key:
                continue
            if r["instrument"] in removed:
                kept[r["instrument"]] = kept.get(r["instrument"], 0) + 1
        extra: dict[str, Any] = {
            "instrument": inst,
            "enabled": inst in new_list,
            "instruments": list(new_list),
            "previousInstruments": prev,
            "activeInstrument": active,
            "tradableNow": inst in new_list and blk is None,
            "note": note,
            "openPositionsKeptManaged": [
                {"instrument": k, "count": v} for k, v in sorted(kept.items())
            ],
            "openPositionsNote": (
                "Posisi terbuka di instrumen yang dimatikan tetap dikelola (SL/TP, BE, trailing, "
                "exit) sampai tertutup; bot tidak membuka entry baru di sana."
                if kept
                else None
            ),
            "scansNothing": not new_list,
        }
        if new_list == prev:
            return {
                "botId": bot,
                "changed": False,
                "configRevision": rev,
                "diff": [],
                "activeConfig": cfg.model_dump(),
                "mandateId": (agent or {}).get("mandateId"),
                **extra,
            }
        out = self.update_config(
            bot,
            {"instruments": list(new_list)},
            updated_by=updated_by,
            reason=f"{label}: {reason}" if reason.strip() else label,
            confirm_live=confirm_live,
            dry_run=dry_run,
            agent=agent,
        )
        out.update({"changed": True, **extra})
        return out

    def set_instrument(
        self,
        bot: str,
        instrument: str,
        *,
        updated_by: str = "user",
        reason: str = "",
        confirm_live: bool = False,
        dry_run: bool = False,
        agent: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Single-instrument alias: only ``instrument`` stays switched on."""
        self._check_bot(bot)
        inst = self._canon_instrument(instrument)
        return self._apply_instruments(
            bot,
            inst,
            [inst],
            f"pilih instrumen {inst}",
            updated_by=updated_by,
            reason=reason,
            confirm_live=confirm_live,
            dry_run=dry_run,
            agent=agent,
        )

    def toggle_instrument(
        self,
        bot: str,
        instrument: str,
        enabled: bool,
        *,
        updated_by: str = "user",
        reason: str = "",
        confirm_live: bool = False,
        dry_run: bool = False,
        agent: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Per-instrument on/off: the bot scans every instrument that is on, at once. All off is
        allowed (the bot scans nothing)."""
        self._check_bot(bot)
        inst = self._canon_instrument(instrument)
        cfg, _ = self.config(bot)
        cur = list(cfg.instruments)
        if enabled:
            new_list = cur if inst in cur else [*cur, inst]
        else:
            new_list = [i for i in cur if i != inst]
        return self._apply_instruments(
            bot,
            inst,
            new_list,
            f"instrumen {inst} {'ON' if enabled else 'OFF'}",
            updated_by=updated_by,
            reason=reason,
            confirm_live=confirm_live,
            dry_run=dry_run,
            agent=agent,
        )

    def overview(self) -> dict[str, Any]:
        return {
            "engineMode": self._engine_mode(),
            "accountKey": self._account_key_for(self._broker_mode()),
            "activeInstrument": self.hub.active_instrument(),
            "killSwitchActive": bool(self._rt.kill_switch.status().active),
            "coordination": self.coordination(),
            "items": [self.summary(b) for b in BOT_IDS],
        }

    def _position_view(self, r: dict[str, Any]) -> dict[str, Any]:
        q = self.hub._feed(r["instrument"]).last_quote  # noqa: SLF001
        floating = self._floating(r)
        rm = None
        if q is not None:
            fake = StrategyContextLite(q)
            rm = r_multiple(r, fake)  # type: ignore[arg-type]
        import json as _json

        opened = _parse(r["opened_at"]) or time.time()
        return {
            "id": r["id"],
            "positionId": r["position_id"],
            "botId": r["bot_id"],
            "botName": BOT_NAMES[r["bot_id"]],
            "shortName": BOT_SHORT[r["bot_id"]],
            "instrument": r["instrument"],
            "side": r["side"],
            "volume": f"{float(r['volume']):g}",
            "openPrice": str(r["open_price"]),
            "stopLoss": str(r["stop_loss"]) if r["stop_loss"] is not None else None,
            "takeProfit": str(r["take_profit"]) if r["take_profit"] is not None else None,
            "slState": r["sl_state"],
            "pyramidLayer": int(r["pyramid_layer"] or 1),
            "pyramidGroupId": r["pyramid_group_id"],
            "floatingPnlUsd": round(floating, 2),
            "rMultiple": round(rm, 2) if rm is not None else None,
            "shadow": r["mode"] == "shadow",
            "mode": r["mode"],
            "entryReason": r["entry_reason"],
            "regimeSnapshot": _json.loads(r["regime_json"]) if r["regime_json"] else None,
            "openedAt": r["opened_at"],
            "holdSeconds": int(time.time() - opened),
            "configRevision": r["config_revision"],
            "spreadAtEntry": r["spread_at_entry"],
            "clientOrderId": r["client_order_id"],
        }

    def detail(self, bot: str) -> dict[str, Any]:
        self._check_bot(bot)
        cfg, _ = self.config(bot)
        st = self._state(bot)
        regimes = {}
        for inst in cfg.instruments:
            snap = self.regime.last(inst)
            if snap is not None:
                regimes[inst] = snap.public()
        return {
            **self.summary(bot),
            "runtimeState": {
                **st,
                # consistent camelCase mirrors of the snake_case columns (kept for compatibility)
                "dailyHalted": st["daily_halted_day"] == wib_date_str(),
                "dailyHaltedDay": st["daily_halted_day"],
                "dailyResetAt": st.get("daily_reset_at"),
                "consecutiveLosses": st["consecutive_losses"],
                "cooldownUntil": st["cooldown_until"],
                "tradesLastHour": self._trades_last_hour(bot, st),
                "unknownOrders": self.store.unknown_orders(bot),
            },
            "activeConfig": cfg.model_dump(),
            "effectiveManagement": self.effective_management(bot),
            "configSchema": config_schema(bot),
            "account": self.account_info(),
            "activeRegimeByInstrument": regimes,
            "openPositions": [
                self._position_view(r)
                for r in self.store.open_positions(
                    bot_id=bot, account_key=self._account_key_for(st["execution_mode"])
                )
            ],
        }

    def effective_management(self, bot: str) -> dict[str, Any]:
        """Which BE/SL+/trailing/partial rules really apply, per instrument and open position,
        and which source wins (single answer for an agent that cannot read the code)."""
        cfg, _ = self.config(bot)
        built_in: dict[str, Any] = {
            "mm_hunter": {
                "rules": [
                    "time_decay_exit",
                    "informed_flow_be_plus_or_abort",
                    "armed_trailing_lock",
                ],
                "params": [
                    "maxHoldBarsM5",
                    "stagnantBandR",
                    "abortAdxThreshold",
                    "trailingEnabled",
                    "trailingArmTpRatio",
                    "trailingLockRatio",
                    "trailingMinStepSpreadMultiplier",
                ],
            },
            "hyper_scalper": {
                "rules": [
                    "fast_be_plus",
                    "armed_trailing_lock",
                    "soft_time_stop",
                    "hard_time_stop",
                ],
                "params": [
                    "beTriggerTpRatio",
                    "beBufferSpreadMultiplier",
                    "trailingArmTpRatio",
                    "trailingLockRatio",
                    "trailingMinStepSpreadMultiplier",
                    "softTimeStopSec",
                    "hardTimeStopSec",
                ],
            },
            "trend_runner": {
                "rules": ["partial_tp", "be_plus_after_partial", "ratchet_trailing", "pyramiding"],
                "params": [
                    "partialTpR",
                    "partialClosePct",
                    "beBufferSpreadMultiplier",
                    "trailingMode",
                    "trailingAtrMultiplier",
                ],
            },
        }[bot]
        per_inst: dict[str, Any] = {}
        for inst in cfg.instruments:
            eff = effective_config(cfg, inst, self._account_profile())
            m = eff.management
            generic = [
                r
                for r, on in (
                    ("break_even", m.beEnabled),
                    (f"trailing:{m.trailMode}", m.trailEnabled),
                    ("partial_tp", m.partialEnabled),
                )
                if on
            ]
            per_inst[inst] = {
                "useBuiltInManagement": m.useBuiltInManagement,
                "builtInActive": built_in["rules"] if m.useBuiltInManagement else [],
                "genericActive": generic,
                "exitModes": {"sl": m.slMode, "tp": m.tpMode, "noTpRunner": m.noTpRunner},
                "fixedLot": eff.risk.fixedLot,
                "adaptiveLot": eff.risk.adaptiveLot,
                "management": m.model_dump(),
            }
        return {
            "precedence": (
                "Tiap siklus: (1) aturan bawaan strategi bot (builtIn) dievaluasi lebih dulu "
                "bila useBuiltInManagement=true; (2) management.* hanya berjalan bila (1) tidak "
                "menghasilkan aksi, kecuali partial TP yang sudah waktunya. "
                "Dengan useBuiltInManagement=false hanya exit paksa bawaan "
                "(time-stop/abort) dan management.* yang aktif. Maksimal satu perubahan SL per "
                "siklus."
            ),
            "builtIn": built_in,
            "perInstrument": per_inst,
            "positions": [
                {
                    "positionId": r["position_id"],
                    "instrument": r["instrument"],
                    "slState": r["sl_state"],
                    "partialDone": bool(r["partial_done"]),
                    "activeRules": (
                        per_inst.get(r["instrument"], {}).get("builtInActive", [])
                        + per_inst.get(r["instrument"], {}).get("genericActive", [])
                    ),
                }
                for r in self.store.open_positions(
                    bot_id=bot,
                    account_key=self._account_key_for(self._state(bot)["execution_mode"]),
                )
            ],
        }

    async def run_once(self, bot: str, instrument: str | None) -> dict[str, Any]:
        self._check_bot(bot)
        cfg, _ = self.config(bot)
        insts = [normalize_instrument(instrument)] if instrument else list(cfg.instruments)
        st = self._state(bot)
        results = []
        for inst in insts:
            results.append(await self._scan(bot, inst, st, dry_run=True))
        return {"botId": bot, "results": results}

    def chart_activity(self, instrument: str, limit: int = 200) -> dict[str, Any]:
        inst = normalize_instrument(instrument)
        rows = self.store.recent_positions(inst, limit=limit)
        markers: list[dict[str, Any]] = []
        import json as _json

        for r in rows:
            short = BOT_SHORT[r["bot_id"]]
            shadow = r["mode"] == "shadow"
            regime = _json.loads(r["regime_json"]) if r["regime_json"] else None
            layer = int(r["pyramid_layer"] or 1)
            base = {
                "botId": r["bot_id"],
                "botName": BOT_NAMES[r["bot_id"]],
                "side": r["side"],
                "shadow": shadow,
                "positionId": r["position_id"],
                "entryReason": r["entry_reason"],
                "spreadAtEntry": r["spread_at_entry"],
                "regimeSnapshot": regime,
                "configRevision": r["config_revision"],
            }
            prefix = "[SHADOW] " if shadow else ""
            markers.append(
                {
                    **base,
                    "id": f"{r['id']}:entry",
                    "kind": "pyramid" if layer > 1 else "entry",
                    "price": str(r["open_price"]),
                    "time": r["opened_at"],
                    "label": f"{prefix}{'PYR2' if layer > 1 else r['side'].upper()} · {short}",
                }
            )
            if r["status"] == "closed" and r["closed_at"]:
                markers.append(
                    {
                        **base,
                        "id": f"{r['id']}:exit",
                        "kind": "exit",
                        "price": str(r["close_price"]),
                        "time": r["closed_at"],
                        "label": f"{prefix}EXIT · {short}",
                        "netPnlUsd": r["net_pnl_usd"],
                        "closeReason": r["close_reason"],
                    }
                )
        for a in self.store.audit_rows(instrument=inst, event_type="PARTIAL_CLOSE", limit=limit):
            p = a.get("payload") or {}
            if p.get("price") is None:
                continue
            markers.append(
                {
                    "id": f"audit:{a['id']}",
                    "botId": a["botId"],
                    "botName": BOT_NAMES[a["botId"]],
                    "kind": "partial",
                    "side": p.get("side") or "buy",
                    "price": str(p["price"]),
                    "time": a["createdAt"],
                    "label": f"{'[SHADOW] ' if a['mode'] == 'shadow' else ''}"
                    f"TP½ · {BOT_SHORT[a['botId']]}",
                    "shadow": a["mode"] == "shadow",
                    "positionId": p.get("positionId"),
                }
            )
        markers.sort(key=lambda m: m["time"])
        acct_key = self._account_key_for(self._broker_mode())
        positions = [
            {**self._position_view(r), "exitPlan": self.exit_plan(r)}
            for r in self.store.open_positions(instrument=inst)
            if r["mode"] == "shadow" or r["account_key"] == acct_key
        ]
        return {"instrument": inst, "markers": markers[-limit:], "positions": positions}

    def telemetry(
        self,
        bot: str | None,
        mode: str | None,
        window: str,
        *,
        since: str | None = None,
        until: str | None = None,
        breakdown: bool = False,
        min_sample: int = insights.MIN_SAMPLE_DEFAULT,
    ) -> dict[str, Any]:
        secs = {"24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400}.get(window)
        custom = bool(since or until)
        if secs is None and not custom:
            raise LifecycleError(422, "invalid_window", "window harus 24h|7d|30d")
        if mode is not None and mode not in ("shadow", "demo_sim", "live"):
            raise LifecycleError(422, "invalid_mode", "mode harus shadow|demo_sim|live")
        since_iso = insights.require_ts(since, "since")
        until_iso = insights.require_ts(until, "until")
        if since_iso:
            since_ts = datetime.fromisoformat(since_iso).timestamp()
        else:
            since_ts = time.time() - (secs or 86400)
            since_iso = _iso(since_ts)
        until_ts = datetime.fromisoformat(until_iso).timestamp() if until_iso else None
        bots = [bot] if bot else list(BOT_IDS)
        items: list[dict[str, Any]] = []
        for b in bots:
            self._check_bot(b)
            rows = self.store.closed_positions(
                bot_id=b,
                mode=mode,
                since=since_iso,
                account_key=self._account_key_for(mode),
                limit=20000,
            )
            if until_iso:
                rows = [r for r in rows if str(r["closed_at"]) < until_iso]
            skips = self.store.skip_breakdown(bot_id=b, mode=mode, since_ts=int(since_ts))
            insts = sorted({r["instrument"] for r in rows} | {k[1] for k in skips})
            total_skips: dict[str, int] = {}
            for (_b, _i), d in skips.items():
                for k, v in d.items():
                    total_skips[k] = total_skips.get(k, 0) + v
            head = _metrics(b, None, rows, total_skips)
            head["sampleSize"] = insights.bucket_stats(
                [float(r["net_pnl_usd"] or 0) for r in rows], min_sample
            )
            if breakdown:
                head["breakdowns"] = insights.breakdowns(rows, total_skips, min_sample)
            items.append(head)
            for inst in insts:
                items.append(
                    _metrics(
                        b,
                        inst,
                        [r for r in rows if r["instrument"] == inst],
                        skips.get((b, inst), {}),
                    )
                )
        return {
            "window": "custom" if custom else window,
            "mode": mode,
            "since": insights.utc_iso(since_iso),
            "until": insights.utc_iso(until_iso),
            "untilApplied": until_ts is not None,
            "minSample": min_sample,
            "items": items,
        }


class StrategyContextLite:
    """Minimal bid/ask carrier for r_multiple in read models."""

    def __init__(self, q: Quote) -> None:
        self.bid = q.bid
        self.ask = q.ask


def _slippage_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Broker SL/TP exits only; positive values are worse than the planned level."""
    hits = [r for r in rows if r.get("exit_slippage_price") is not None]
    out: dict[str, Any] = {"n": len(hits), "totalUsd": None, "byLevel": {}}
    if not hits:
        return out
    out["totalUsd"] = round(sum(float(r["exit_slippage_usd"] or 0) for r in hits), 4)
    for level in ("sl", "tp"):
        xs = [r for r in hits if r["exit_planned_kind"] == level]
        if xs:
            out["byLevel"][level] = {
                "n": len(xs),
                "avgPrice": round(sum(float(r["exit_slippage_price"]) for r in xs) / len(xs), 6),
                "totalUsd": round(sum(float(r["exit_slippage_usd"] or 0) for r in xs), 4),
            }
    return out


def _metrics(
    bot: str, inst: str | None, rows: list[dict[str, Any]], skips: dict[str, int]
) -> dict[str, Any]:
    nets = [float(r["net_pnl_usd"] or 0) for r in rows]
    fees = sum(float(r["fees_usd"] or 0) for r in rows)
    wins = [n for n in nets if n > 0]
    losses = [n for n in nets if n < 0]
    net = sum(nets)
    gross = net + fees
    holds = []
    maes = []
    mfes = []
    for r in rows:
        o, c = _parse(r["opened_at"]), _parse(r["closed_at"])
        if o and c:
            holds.append(c - o)
        risk = abs(float(r["open_price"]) - float(r["initial_sl"]))
        if risk > 0:
            d = 1 if r["side"] == "buy" else -1
            if r["worst_price"] is not None:
                maes.append((float(r["worst_price"]) - float(r["open_price"])) * d / risk)
            if r["best_price"] is not None:
                mfes.append((float(r["best_price"]) - float(r["open_price"])) * d / risk)
    peak = 0.0
    cum = 0.0
    mdd = 0.0
    for n in reversed(nets):  # rows are newest first
        cum += n
        peak = max(peak, cum)
        mdd = max(mdd, peak - cum)

    def avg(xs: list[float]) -> float | None:
        return round(sum(xs) / len(xs), 4) if xs else None

    return {
        "botId": bot,
        "botName": BOT_NAMES[bot],
        "instrument": inst,
        "totalTrades": len(rows),
        "winRate": round(len(wins) / len(rows), 4) if rows else None,
        "profitFactor": round(sum(wins) / abs(sum(losses)), 4)
        if losses
        else (None if not wins else None),
        "expectancyUsd": avg(nets),
        "netPnlUsd": round(net, 2),
        "grossPnlUsd": round(gross, 2),
        "totalSpreadAndFeeUsd": round(fees, 2),
        "frictionRatioPct": round(fees / abs(gross) * 100, 2) if abs(gross) > 1e-9 else None,
        "avgHoldSeconds": avg(holds),
        "avgMaeR": avg(maes),
        "avgMfeR": avg(mfes),
        "maxDrawdownUsd": round(mdd, 2),
        "exitSlippage": _slippage_summary(rows),
        "skipReasonBreakdown": dict(sorted(skips.items(), key=lambda kv: -kv[1])),
    }
