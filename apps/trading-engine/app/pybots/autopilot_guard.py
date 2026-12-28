"""Bridge that lets the existing AI Autopilot watch the open positions of a Python bot.

One switch per bot. While it is on, positions the bot opened are reviewed by the AI Autopilot with
its own model, prompt, settings, cadence and price wake-ups; the Autopilot engine itself may be
off. The Autopilot's automatic SL+ runs next to it, without the model (see ``autopilot_trail``).
The bot's own scripts (BE, SL+, partial, time stop) keep running unchanged. Only management
of those positions gets through: nothing here can open, add or place an order, an SL never moves
away from the price, and a request with an unclear outcome is never sent again.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from app.ai.client import ROLE_FAST_SCANNER, AIInvokeError, is_quota_reply
from app.bot.autopilot_context import (
    PositionTrack,
    build_context,
    parse_ai_cycle_response,
)
from app.domain import TickSnapshot, parse_decimal, utc_now
from app.instruments import get_instrument_profile
from app.ledger.origins import ORIGIN_PYTHON_BOT, PYTHON_BOT_SOURCE
from app.pybots.autopilot_prompt import (
    BotStrategyProfile,
    build_bot_guard_prompts,
    describe_bot_strategy,
)
from app.pybots.autopilot_trail import trail_levels, trail_stop
from app.pybots.autopilot_view import GuardView
from app.pybots.config import BOT_IDS, BOT_NAMES
from app.timeutil import parse_ts

if TYPE_CHECKING:
    from app.pybots.orchestrator import PyBotsEngine

logger = logging.getLogger("nyxholm.pybots.autopilot_guard")

CHAT_LABEL = "autopilot-guard"
LOOP_SECONDS = 1.0
# One change to one position, reads included; the lock is free again after this.
DEADLINE_SECONDS = 8.0
READBACK_ATTEMPTS = 3
# A request the broker still does not show after this long was not applied.
UNKNOWN_HOLD_SECONDS = 60.0
# Pause after a stop the automatic SL+ sent or could not send.
TRAIL_PAUSE_SECONDS = 2.0
TRAIL_RETRY_SECONDS = 15.0
# The stream only pushes price changes; same patience as the Autopilot's own feed warning.
STALE_MULTIPLIER = 3
# Allow immediate AI close during the fresh-entry grace window only for extreme loss near SL.
EMERGENCY_LOSS_R = -0.85

LEVELS = ("modify_sltp", "trading_modify_sltp", "modify_order", "remove_tp", "trading_remove_tp")
CLOSES = ("close_position", "trading_close_position")
# Autopilot features that do not act on bot positions. The prompt must not promise them: with
# ``fast_profit_guard`` on it describes the money steps of the desk; bot positions use R steps.
ENGINE_ONLY = (
    "allow_open_position", "allow_pending_orders", "auto_execute_plans", "fast_profit_guard"
)
REMOVE_TP = ("", "REMOVED", "NONE", "CLEAR", "NULL")

TRADING_PLAN = {
    "mm_hunter": (
        "Mean reversion di pasar ranging: masuk setelah liquidity sweep ditolak, TP dekat. "
        "Rencana batal bila harga menembus sweep dan struktur menjadi tren melawan posisi."
    ),
    "trend_runner": (
        "Breakout setelah squeeze di M15 searah tren H1: partial lalu biarkan runner berjalan "
        "dengan trailing SL. Rencana batal bila harga kembali ke dalam range atau tren berbalik."
    ),
}


@dataclass(frozen=True)
class Change:
    """Exactly what is sent for one position."""

    stop_loss: float | None = None
    take_profit: float | None = None
    clear_tp: bool = False
    volume: float | None = None  # lots to close; None with ``close`` = everything
    close: bool = False


@dataclass
class _Pending:
    change: Change
    volume_before: float
    price: float
    digits: int
    reason: str
    at: float


def trading_plan(bot: str) -> str:
    """An imported bot is described by the first conditions of its trades (``entryReason``)."""
    return TRADING_PLAN.get(bot) or (
        "Bot aturan buatan pengguna. Alasan entry setiap posisi ada di entryReason. Rencana batal "
        "bila alasan itu tidak berlaku lagi dan struktur harga berbalik melawan posisi."
    )


@dataclass
class _Watch:
    """Review state of one bot on one instrument, named like the Autopilot runner's attributes
    because ``_check_urgent_position_wakeup`` runs on it."""

    _rt: Any = None
    position_tracks: dict[str, PositionTrack] = field(default_factory=dict)
    _last_urgent_wake_at: datetime | None = None
    _last_cycle_price: Decimal | None = None
    _pending_urgent_reason: str | None = None
    _current_activity: str | None = None
    _wake_event: Any = field(default_factory=lambda: SimpleNamespace(set=lambda: None))
    last_at: datetime | None = None
    retry_at: datetime | None = None
    feedback: list[str] = field(default_factory=list)

    async def _broadcast_state(self) -> None:
        return None


class AutopilotGuard:
    def __init__(self, eng: PyBotsEngine) -> None:
        self._eng = eng
        self._rt = eng._rt  # noqa: SLF001
        self.readback_delay = 1.0
        self._on = {
            b for b in BOT_IDS if (eng.store.get_setting(f"ai_autopilot:{b}") or {}).get("enabled")
        }
        self._error: dict[str, str] = {}
        self._watch: dict[tuple[str, str], _Watch] = {}
        self._steps: dict[tuple[str, str], asyncio.Task[None]] = {}
        self._trails: dict[tuple[str, str], asyncio.Task[None]] = {}
        self._trail_after: dict[str, float] = {}  # by position row id: monotonic time
        self._commission: dict[str, float] = {}  # by position row id: round trip, as price
        self._trail_error: dict[str, str] = {}  # by position row id
        self._waiting: dict[tuple[str, str], str] = {}  # why the AI is not reviewing right now
        self._reviewed_at: dict[str, str] = {}
        self._pending: dict[str, _Pending] = {}  # by position row id: sent, outcome unknown

    # -- the switch ------------------------------------------------------------------------------

    def enabled(self, bot: str) -> bool:
        return bot in self._on

    def set_enabled(self, bot: str, on: bool) -> bool:
        """Persist the switch; True when it changed."""
        if on == self.enabled(bot):
            return False
        self._eng.store.set_setting(f"ai_autopilot:{bot}", {"enabled": on})
        (self._on.add if on else self._on.discard)(bot)
        self._error.pop(bot, None)
        self._reviewed_at.pop(bot, None)
        for table in (self._watch, self._waiting):
            for key in [k for k in table if k[0] == bot]:
                table.pop(key)
        return True

    def status(self, bot: str) -> dict[str, Any]:
        on = self.enabled(bot)
        rows = self._rows(bot) if on else []
        open_on = {r["instrument"] for r in rows}
        waits = [t for (b, i), t in self._waiting.items() if b == bot and i in open_on]
        return {
            "enabled": on,
            "watching": len(rows),
            "lastReviewAt": self._reviewed_at.get(bot) if on else None,
            "waiting": waits[0] if waits else None,
            "autoSlPlus": on and self._trail_on(),
            "blockedBy": "kill_switch" if on and self._rt.kill_switch.is_halted() else None,
            "lastError": self._error.get(bot) if on else None,
        }

    def _active(self, bot: str) -> bool:
        return self.enabled(bot) and not self._rt.kill_switch.is_halted()

    def conflicts(self, row: dict[str, Any], kind: str, new_sl: float | None) -> bool:
        """Must a bot script wait for an AI request with an unknown outcome? Only a second partial
        close, or an SL looser than the one that may already be in force."""
        p = self._pending.get(row["id"])
        if p is None:
            return False
        if kind == "partial_close":
            return p.change.close
        sl = p.change.stop_loss
        return kind == "modify_sl" and None not in (sl, new_sl) and _tighter(row, sl, new_sl)

    # -- loop ------------------------------------------------------------------------------------

    async def run(self) -> None:
        """Every second, one step per bot and instrument. A slow model delays only its own step."""
        try:
            while self._eng._running:  # noqa: SLF001
                for bot in BOT_IDS:
                    try:
                        for inst in {r["instrument"] for r in self._rows(bot)}:
                            task = self._steps.get((bot, inst))
                            if task is None or task.done():
                                self._steps[(bot, inst)] = asyncio.create_task(
                                    self._safe_step(bot, inst)
                                )
                            # Separate from the review: a slow model must not hold up the stop.
                            task = self._trails.get((bot, inst))
                            if task is None or task.done():
                                self._trails[(bot, inst)] = asyncio.create_task(
                                    self._safe_trail(bot, inst)
                                )
                    except Exception:
                        logger.warning("autopilot guard loop %s failed", bot, exc_info=True)
                await asyncio.sleep(LOOP_SECONDS)
        finally:
            for task in (*self._steps.values(), *self._trails.values()):
                task.cancel()

    async def _safe_step(self, bot: str, inst: str) -> None:
        try:
            await self.step(bot, inst)
        except Exception as exc:
            logger.warning("autopilot guard %s/%s failed", bot, inst, exc_info=True)
            if rows := self._rows(bot, inst):
                self._fail(bot, rows[0], str(exc) or type(exc).__name__)

    async def step(self, bot: str, inst: str) -> None:
        """Settle unknown requests, then review the positions when the Autopilot would."""
        rows = self._rows(bot, inst)
        for row in rows:
            if row["id"] in self._pending:
                await self._settle(bot, row)
        rows = [r for r in rows if r["id"] not in self._pending]
        if not rows or not self._active(bot):
            return
        await self._eng.hub.quote(inst)  # refreshes instruments that do not stream
        tick = self._tick(inst)
        if tick is None:
            self._waiting[(bot, inst)] = f"menunggu harga {inst} terbaru"
            return
        live = {str(p.id): p for p in await self._positions()}
        pairs = [(r, live[r["position_id"]]) for r in rows if r["position_id"] in live]
        if not pairs:
            self._waiting[(bot, inst)] = f"posisi {inst} belum terbaca di broker"
            return
        view = GuardView(self._rt, inst, tick, [p for _, p in pairs])
        w = self._watch.setdefault((bot, inst), _Watch())
        w._rt = view
        w.position_tracks = {k: t for k, t in w.position_tracks.items() if k in live}
        cfg, runner, now = self._rt.store.get_autopilot_config(), self._rt.autopilot, utc_now()
        rate = self._rt.account_rate()
        for row, pos in pairs:
            track = w.position_tracks.setdefault(pos.id, PositionTrack())
            track.initial_sl_dist = abs(_dec(row["open_price"]) - _dec(row["initial_sl"]))
            if rate is not None:
                ref = tick.bid if pos.side == "buy" else tick.ask
                track.observe(
                    parse_decimal(pos.floating_pnl) / rate, current_price=ref, side=pos.side
                )
        await type(runner)._check_urgent_position_wakeup(  # noqa: SLF001
            w,  # type: ignore[arg-type]
            tick,
            view.positions,
            rate,
            # The tick guard behind this setting never manages bot positions, so the AI must
            # wake up near the SL, near the TP and at BE/SL+ milestones itself.
            fast_profit_guard=False,
        )
        due = w._pending_urgent_reason or runner._is_cycle_due(  # noqa: SLF001
            cfg, active_guard=True, last_cycle_at=w.last_at, now=now
        )
        health = runner._ai_health(now)  # noqa: SLF001
        cooling = health is not None and health.status == "cooldown"
        if cooling or (w.retry_at is not None and now < w.retry_at):
            self._waiting[(bot, inst)] = "model AI sedang jeda karena limit atau gangguan"
            return
        self._waiting.pop((bot, inst), None)
        if not due:
            return
        trigger, w._pending_urgent_reason, w.last_at = w._pending_urgent_reason, None, now
        try:
            await self._review(bot, pairs, tick, view, w, cfg, trigger)
        except AIInvokeError as exc:
            if exc.category in ("quota_exhausted", "rate_limited"):  # the Autopilot's own rule
                wait = exc.quota_reset(now) or now + timedelta(minutes=5)
                w.retry_at = min(
                    now + timedelta(minutes=15), max(now + timedelta(seconds=30), wait)
                )
            self._fail(bot, rows[0], str(exc) or type(exc).__name__)

    # -- automatic SL+ ---------------------------------------------------------------------------

    def _trail_on(self) -> bool:
        cfg = self._rt.store.get_autopilot_config()
        return bool(cfg.fast_profit_guard and cfg.allow_modify_sltp)

    async def _safe_trail(self, bot: str, inst: str) -> None:
        try:
            await self.trail(bot, inst)
        except Exception:
            logger.warning("autopilot SL+ %s/%s failed", bot, inst, exc_info=True)

    async def trail(self, bot: str, inst: str) -> None:
        """Move the SL of the bot's positions along the Autopilot's profit lock."""
        rows = self._rows(bot, inst)
        if not rows or not self._active(bot) or not self._trail_on():
            return
        await self._eng.hub.quote(inst)
        await self._note_commission(rows)
        for row in rows:
            tick = self._tick(inst)
            if tick is None:
                return
            if row["id"] in self._pending or time.monotonic() < self._trail_after.get(
                row["id"], 0.0
            ):
                continue
            move = self._trail_move(row, tick)
            if move is None:
                continue
            stop, peak_r, lock = move
            act = {"action": "modify_sltp", "stopLoss": f"{stop:.{tick.point_digits}f}"}
            why = f"Auto-SL+ mengunci {lock:.2f}R setelah profit {peak_r:.2f}R"
            done, text = await self._execute(bot, row, {**act, "reason": why}, None, auto=True)
            self._trail_after[row["id"]] = time.monotonic() + (
                TRAIL_PAUSE_SECONDS if done else TRAIL_RETRY_SECONDS
            )
            if done:
                self._trail_error.pop(row["id"], None)
            elif self._trail_error.get(row["id"]) != text:  # one audit row per new problem
                self._trail_error[row["id"]] = text
                self._audit(row, "ERROR", text)

    def _trail_move(
        self, row: dict[str, Any], tick: TickSnapshot
    ) -> tuple[float, float, float] | None:
        profile = get_instrument_profile(row["instrument"])
        return trail_stop(
            row,
            bid=float(tick.bid),
            ask=float(tick.ask),
            digits=tick.point_digits,
            min_stop=float(profile.sl_plus_buffer),
            commission=self._commission_price(row),
            curve=self._curve(row),
        )

    def _curve(self, row: dict[str, Any]) -> Any:
        return self._rt.autopilot.desk.curve("real", row["instrument"])

    def _commission_price(self, row: dict[str, Any]) -> float:
        """Round trip commission as a price distance: twice what the broker took at the open."""
        return self._commission.get(row["id"], 0.0)

    async def _note_commission(self, rows: list[dict[str, Any]]) -> None:
        rate = self._rt.account_rate()
        live = {str(p.id): p for p in await self._positions()}
        for row in rows:
            pos = live.get(row["position_id"])
            size = float(pos.volume) * float(row.get("contract_size") or 1.0) if pos else 0.0
            if rate and size > 0:
                paid = abs(float(getattr(pos, "commission", None) or 0.0)) / float(rate)
                self._commission[row["id"]] = 2 * paid / size

    def exit_levels(self, row: dict[str, Any], spread: float, digits: int) -> list[dict[str, Any]]:
        """Chart levels of the automatic SL+ for one bot position, empty while it is off."""
        if not self._active(row["bot_id"]) or not self._trail_on():
            return []
        return trail_levels(
            row,
            spread=spread,
            digits=digits,
            commission=self._commission_price(row),
            curve=self._curve(row),
        )

    # -- positions -------------------------------------------------------------------------------

    def _rows(self, bot: str, instrument: str | None = None) -> list[dict[str, Any]]:
        """Open broker positions of the bot on the account the engine is on now."""
        eng = self._eng
        if not self.enabled(bot) and not self._pending:
            return []
        key = eng._account_key_for(eng._broker_mode())  # noqa: SLF001
        return [
            r
            for r in eng.store.open_positions(bot_id=bot, account_key=key)
            if (instrument is None or r["instrument"] == instrument)
            and eng._mode_live_for(r["mode"])  # noqa: SLF001
        ]

    async def _positions(self) -> list[Any]:
        return await self._rt.active_adapter().list_positions(self._rt.market_data.latest_tick)

    def _tick(self, inst: str) -> TickSnapshot | None:
        """Newest quote of the instrument, None when it is missing or stale."""
        tick = self._rt.quote_for_instrument(inst)
        if tick is None or self._rt._bot_quote_problem(PYTHON_BOT_SOURCE, inst, tick):  # noqa: SLF001
            return None
        limits = self._rt.store.get_risk_limits(instrument=inst)
        return None if tick.is_stale(limits.max_quote_age_ms * STALE_MULTIPLIER) else tick

    # -- the AI review ---------------------------------------------------------------------------

    async def _review(
        self,
        bot: str,
        pairs: list[tuple[dict[str, Any], Any]],
        tick: TickSnapshot,
        view: GuardView,
        w: _Watch,
        cfg: Any,
        trigger: str | None,
    ) -> None:
        """One Autopilot cycle on these positions."""
        runner = self._rt.autopilot
        cfg = cfg.model_copy(update=dict.fromkeys(ENGINE_ONLY, False))
        await view.load_candles(self._eng.hub)
        sink: list[Any] = []
        ctx = await build_context(
            view,  # type: ignore[arg-type]
            cfg=cfg,
            tracks=w.position_tracks,
            phase="active",
            wind_down_reason=None,
            effective_interval_seconds=runner._effective_interval(cfg, True),  # noqa: SLF001
            trigger_reason=trigger,
            last_action_feedback=w.feedback,
            runtime_vars_sink=sink,
        )
        profile = describe_bot_strategy(self._eng, bot, view.instrument)
        system, payload = build_bot_guard_prompts(
            ctx,
            cfg,
            runtime_vars=sink[0],
            profile=profile,
            pairs=pairs,
            now=utc_now(),
        )
        meta = await runner._invoke_ai_detailed(  # noqa: SLF001
            system, payload, task_role=ROLE_FAST_SCANNER
        )
        raw = str(meta.get("content") or "")
        if is_quota_reply(raw):
            raise AIInvokeError(raw.strip()[:300], category="quota_exhausted")
        if not raw.strip():
            raise AIInvokeError("AI tidak memberi jawaban", category="provider_error")
        w._last_cycle_price, w.retry_at, w.feedback = tick.bid, None, []
        self._error.pop(bot, None)
        self._reviewed_at[bot] = utc_now().isoformat()
        analysis, actions, _ = parse_ai_cycle_response(raw)
        atr = runner._opt_float(  # noqa: SLF001
            ((ctx.get("indicators") or {}).get("M5") or {}).get("atr14")
        )
        for row, pos in pairs:
            said, executed = [], False
            for act in actions:
                pid = str(act.get("positionId") or act.get("position_id") or "")
                if act.get("action") not in LEVELS + CLOSES or not (
                    pid in (str(pos.id), "all") or (not pid and len(pairs) == 1)
                ):
                    continue
                done, text = await self._execute(bot, row, act, atr, profile=profile)
                executed |= done
                said.append(text)
                if done:
                    self._remember(w, row, text)
                else:
                    w.feedback.append(text)
            self._chat(
                row,
                _section(analysis, "Kondisi Pasar")[:240],
                "; ".join(said) or "Tahan, tidak ada perubahan pada posisi",
                executed,
            )

    def _remember(self, w: _Watch, row: dict[str, Any], text: str) -> None:
        now = self._eng.store.position(row["id"]) or row
        w.position_tracks[row["position_id"]].remember_change(
            stop_loss=str(now["stop_loss"]),
            take_profit=str(now["take_profit"] or "REMOVED"),
            reason=text,
        )

    # -- execution -------------------------------------------------------------------------------

    async def _execute(
        self,
        bot: str,
        row: dict[str, Any],
        act: dict[str, Any],
        atr: float | None,
        *,
        auto: bool = False,
        profile: BotStrategyProfile | None = None,
    ) -> tuple[bool, str]:
        """Check one action on fresh broker state and send it, under the lock the bot's own
        scripts use. Returns (executed, text for the chat)."""
        name = act["action"]
        what = "Tutup posisi" if name in CLOSES else "Ubah SL/TP"
        why = " ".join(str(act.get("reason") or "").split())[:240]
        async with self._eng.bridge.lock(bot, row["instrument"]):
            try:
                async with asyncio.timeout(DEADLINE_SECONDS):
                    problem = await self._execute_locked(
                        bot, row, act, atr, why or what, auto=auto, profile=profile
                    )
            except TimeoutError:
                problem = "batas waktu habis"
        if row["id"] in self._pending:
            problem = f"hasil BELUM DIKETAHUI ({problem}), tidak dikirim ulang"
            self._audit(row, "ERROR", f"{what}: {problem}")
        if problem:
            return False, f"{what} tidak dijalankan: {problem}. {why}".strip()
        return True, f"{what} dieksekusi. {why}".strip()

    async def _execute_locked(
        self,
        bot: str,
        row: dict[str, Any],
        act: dict[str, Any],
        atr: float | None,
        why: str,
        *,
        auto: bool = False,
        profile: BotStrategyProfile | None = None,
    ) -> str | None:
        """None when executed and verified, otherwise the reason it was not."""
        eng, rt, inst = self._eng, self._rt, row["instrument"]
        stored = eng.store.position(row["id"])
        if stored is None or stored["status"] != "open":
            return "posisi sudah ditutup"
        row.update(stored)
        if row["id"] in self._pending:
            return "aksi sebelumnya belum jelas hasilnya"
        try:
            pos = await eng.bridge.fresh_position(row["position_id"])
        except Exception as exc:
            return f"posisi broker tidak terbaca ({exc})"
        tick, cfg = self._tick(inst), rt.store.get_autopilot_config()
        if pos is None or tick is None:
            return "posisi sudah tidak ada di broker" if pos is None else "quote usang"
        shared = rt.origins.get_origin(str(pos.id), pos.comment) != ORIGIN_PYTHON_BOT
        if pos.side == row["side"] and not shared:
            self._adopt_volume(row, pos, tick)
        if (
            pos.side != row["side"]
            or abs(float(pos.volume) - float(row["volume"])) > 1e-9
            or shared
            or eng.bridge.owner_of(row["mode"], str(pos.id)) != bot
        ):
            return "posisi di broker berbeda dengan catatan bot"
        runner = rt.autopilot
        if not runner._is_action_permitted(act["action"], cfg, wind_down_reason=None):  # noqa: SLF001
            return "dimatikan di setelan AI Autopilot"
        checked: dict[str, Any] | None = act
        note: str | None = None
        if auto:  # computed here, not by the model; recheck it after waiting for the lock
            move = self._trail_move(row, tick)
            if move is None:
                return "SL+ sudah tidak diperlukan"
            checked = {**act, "stopLoss": f"{move[0]:.{tick.point_digits}f}"}
        else:
            checked, note, _ = runner._preprocess_autopilot_action(  # noqa: SLF001
                {**act, "positionId": str(pos.id)},
                live_positions=[pos],
                live_quote=tick,
                atr14=atr,
                clamped_locks={},
                instrument=inst,
            )
        change = _change(checked, row, pos, tick, eng.lot_rules(inst)) if checked else note or "-"
        if isinstance(change, str):
            return _plain(change)
        if change.close and not auto:
            bot_profile = profile or describe_bot_strategy(eng, bot, inst)
            premature = _premature_close_reason(
                row,
                tick,
                timeframe=bot_profile.primary_timeframe,
                grace_seconds=bot_profile.grace_seconds,
                now=utc_now(),
            )
            if premature is not None:
                return premature
        if not self._active(bot):  # switched off or halted during the reads above
            return "AI Autopilot dimatikan atau kill switch aktif"
        quote = await eng.hub.quote(inst)
        if quote is None:
            return "quote usang"
        price = quote.bid if row["side"] == "buy" else quote.ask
        # Known before it is sent, so a timeout or cancel leaves it unknown, never resendable.
        pending = _Pending(change, float(pos.volume), price, tick.point_digits, why, time.time())
        self._pending[row["id"]] = pending
        account = eng._account_key_for(eng._broker_mode())  # noqa: SLF001
        request_id, reason = f"pya-{uuid.uuid4().hex[:12]}", f"AI Autopilot: {why}"
        if change.close:
            res = await eng.bridge.reduce_position(
                bot, row, volume=change.volume, quote=quote, reason=reason, request_id=request_id
            )
        else:
            res = await eng.bridge.modify_levels(
                bot,
                row,
                stop_loss=change.stop_loss,
                take_profit=change.take_profit,
                clear_tp=change.clear_tp,
                digits=tick.point_digits,
                reason=reason,
                request_id=request_id,
            )
        if res.status == "REJECTED":
            del self._pending[row["id"]]
            self._audit(row, "ERROR", f"ditolak: {res.message}")
            return f"ditolak ({res.message})"
        for attempt in range(READBACK_ATTEMPTS):
            if attempt:
                await asyncio.sleep(self.readback_delay)
            with suppress(Exception):
                now = await eng.bridge.fresh_position(row["position_id"])
                if eng._account_key_for(eng._broker_mode()) != account:  # noqa: SLF001
                    break  # another account is read now: it says nothing about this position
                if _applied(pending, now):
                    self._book(row, pending, now)
                    return None
        return str(res.message)

    def _adopt_volume(self, row: dict[str, Any], pos: Any, tick: TickSnapshot) -> None:
        """The owner closed part of the position by hand: book it, at the current price, so the
        ledger matches the broker again."""
        gone = round(float(row["volume"]) - float(pos.volume), 8)
        if gone <= 1e-9:
            return
        price = float(tick.bid if row["side"] == "buy" else tick.ask)
        usd = self._eng.bridge.book_partial(row, gone, price)
        row.update(self._eng.store.position(row["id"]) or {})
        self._audit(
            row,
            "PARTIAL_CLOSE",
            f"ditutup sebagian di luar bot, {gone:g} lot (perkiraan ${usd:+.2f})",
            price=price,
            volume=gone,
            realizedUsd=usd,
            side=row["side"],
        )

    async def _settle(self, bot: str, row: dict[str, Any]) -> None:
        """Find out from the broker what became of an unknown request. Never sends anything."""
        async with self._eng.bridge.lock(bot, row["instrument"]):
            stored, p = self._eng.store.position(row["id"]), self._pending.get(row["id"])
            if p is None:
                return  # settled by the request itself while this waited for the lock
            if stored is None or stored["status"] != "open":
                del self._pending[row["id"]]
                return
            row.update(stored)
            try:
                async with asyncio.timeout(DEADLINE_SECONDS):
                    pos = await self._eng.bridge.fresh_position(row["position_id"])
            except Exception:
                return
            if pos is None:  # the bot books the close from the broker's own deals
                del self._pending[row["id"]]
                return
            if _applied(p, pos):
                self._book(row, p, pos)
                result = "ternyata sudah diterapkan broker"
            elif time.time() - p.at >= UNKNOWN_HOLD_SECONDS:
                del self._pending[row["id"]]
                result = "tidak diterapkan broker"
            else:
                return
        self._chat(row, "hasil pemeriksaan ulang", f"Aksi sebelumnya {result}. {p.reason}")

    def _book(self, row: dict[str, Any], p: _Pending, pos: Any) -> None:
        """Write a verified change to the bot's ledger, which its scripts work from."""
        eng, bot, c = self._eng, row["bot_id"], p.change
        self._pending.pop(row["id"], None)
        stored = eng.store.position(row["id"])
        if stored is None or stored["status"] != "open":
            return
        if not c.close:
            eng.bridge.record_levels(
                row,
                stop_loss=_num(pos.stop_loss) if c.stop_loss is not None else None,
                take_profit=_num(pos.take_profit) if c.take_profit is not None else None,
                clear_tp=c.clear_tp,
                actor=f"autopilot:{bot}",
                reason=p.reason[:200],
            )
            sl = row["stop_loss"]
            # Short of the scripts' own BE+ the stage stays open, so they can still raise it.
            if row["sl_state"] == "initial" and eng.be_stage_done(row):
                eng.store.update_position(row["id"], sl_state="be_plus")
            self._audit(
                row, "SLTP_MODIFIED", p.reason, stopLoss=sl, takeProfit=row["take_profit"]
            )
        elif c.volume is not None:
            usd = eng.bridge.book_partial(row, c.volume, p.price)
            self._audit(
                row,
                "PARTIAL_CLOSE",
                f"{p.reason} (${usd:+.2f})",
                price=p.price,
                volume=c.volume,
                realizedUsd=usd,
                side=row["side"],
            )
        else:
            reason = f"AUTOPILOT_CLOSE: {p.reason}"
            net = eng.bridge.mark_closed(row, p.price, reason)
            if net is not None:
                eng._after_close(bot, row, net, reason, already_marked=True)  # noqa: SLF001

    # -- audit and chat --------------------------------------------------------------------------

    def _audit(self, row: dict[str, Any], event: str, text: str, **more: Any) -> None:
        self._eng.store.audit(
            row["bot_id"],
            event,
            f"{row['instrument']} AI Autopilot: {text}"[:400],
            instrument=row["instrument"],
            mode=row["mode"],
            payload={
                "positionId": row["position_id"], "actor": f"autopilot:{row['bot_id']}", **more
            },
        )

    def _fail(self, bot: str, row: dict[str, Any], message: str) -> None:
        """One chat message and audit row per incident. The bot's scripts are not affected."""
        first = bot not in self._error
        self._error[bot] = _plain(message)[:300]
        if first:
            self._audit(row, "ERROR", self._error[bot])
            self._chat(
                row,
                "-",
                f"Tidak ada aksi AI ({self._error[bot][:200]}), script bot tetap berjalan",
            )

    def _chat(
        self, row: dict[str, Any], market: str, decision: str, executed: bool = False
    ) -> None:
        """One message in the AI chat. engine_type "system" keeps it out of the Autopilot prompt
        and the public feed. A display failure never affects a position."""
        rt = self._rt
        with suppress(Exception):
            tick = rt.quote_for_instrument(row["instrument"])
            price = "-" if tick is None else tick.bid if row["side"] == "buy" else tick.ask
            rt.store.record_autopilot_cycle(
                instrument=row["instrument"],
                mode=rt.active_mode,
                provider_label=CHAT_LABEL,
                engine_type="system",
                session_id=rt.store.get_active_autopilot_session_id(rt.active_mode),
                status="ok",
                price_bid=None,
                price_ask=None,
                analysis=(
                    f"Kondisi Pasar: {row['instrument']} {price}. {_plain(market)}\n"
                    f"Status Posisi: {BOT_NAMES[row['bot_id']]} {row['side'].upper()} "
                    f"{row['volume']:g} lot, entry {row['open_price']:g}, "
                    f"SL {row['stop_loss'] or '-'}, TP {row['take_profit'] or '-'}\n"
                    f"Keputusan: {_plain(decision)[:500]}"
                ),
                actions=[],
                receipts=[_plain(decision)[:500]] if executed else [],
                increment_cycle=False,
                update_cycle_meta=False,
            )


# -- pure helpers --------------------------------------------------------------------------------


def _dec(value: Any) -> Decimal:
    return Decimal(str(value))


def _num(value: Any) -> float | None:
    try:
        out = float(str(value))
    except ValueError:
        return None
    return out if math.isfinite(out) and out > 0 else None


def _tighter(row: dict[str, Any], a: Any, b: Any) -> bool:
    """Is stop ``a`` closer to the market than ``b`` for this position?"""
    return (float(a) - float(b)) * (1 if row["side"] == "buy" else -1) > 1e-9


def _change(
    act: dict[str, Any],
    row: dict[str, Any],
    pos: Any,
    tick: TickSnapshot,
    lots: tuple[float, float, float],
) -> Change | str:
    """The exact change for one permitted action, or why there is none."""
    if act["action"] in CLOSES:
        raw = act.get("volume", act.get("lot"))
        if raw is None or str(raw).strip() == "":
            return Change(close=True)
        want, have, (low, step, _) = _num(raw), float(pos.volume), lots
        if want is None:
            return f"volume {raw} tidak valid"
        if want >= have - 1e-9:
            return Change(close=True)
        part = round(math.floor(want / step + 1e-6) * step, 8)
        if part < low - 1e-9 or have - part < low - 1e-9:
            return f"volume {have:g} lot tidak bisa ditutup {want:g} lot (minimum {low:g})"
        return Change(close=True, volume=part)
    remove = act["action"].endswith("remove_tp")
    raw_sl = None if remove else act.get("stopLoss", act.get("stop_loss"))
    raw_tp = "" if remove else act.get("takeProfit", act.get("take_profit"))
    clear = raw_tp is not None and str(raw_tp).strip().upper() in REMOVE_TP
    new_sl = _num(raw_sl) if raw_sl not in (None, "") else None
    new_tp = _num(raw_tp) if raw_tp is not None and not clear else None
    if (new_sl is None and raw_sl not in (None, "")) or (
        new_tp is None and raw_tp is not None and not clear
    ):
        return f"level tidak valid (SL {raw_sl}, TP {raw_tp})"
    if new_sl is not None:
        new_sl = round(new_sl, tick.point_digits)
        known = [x for x in (_num(pos.stop_loss), row["stop_loss"]) if x]
        if not all(_tighter(row, new_sl, x) for x in known):
            if new_tp is None and not clear:
                return f"SL {new_sl:g} tidak lebih ketat dari SL aktif {pos.stop_loss}"
            new_sl = None
    if new_tp is not None:
        new_tp = round(new_tp, tick.point_digits)
    have_tp = _num(pos.take_profit)
    if new_tp == have_tp:
        new_tp = None
    clear = clear and have_tp is not None
    if new_sl is None and new_tp is None and not clear:
        return "tidak ada level yang berubah"
    return Change(stop_loss=new_sl, take_profit=new_tp, clear_tp=clear)


def _applied(p: _Pending, pos: Any) -> bool:
    """Does the broker show exactly the requested change?"""
    c = p.change
    if c.close:
        if c.volume is None or pos is None:
            return c.volume is None and pos is None
        return abs(float(pos.volume) - (p.volume_before - c.volume)) < 1e-9
    if pos is None:
        return False

    def shows(want: float | None, live: Any) -> bool:
        have = _num(live)
        return want is None or (have is not None and abs(have - want) <= 0.6 * 10**-p.digits)

    return (
        shows(c.stop_loss, pos.stop_loss)
        and shows(c.take_profit, pos.take_profit)
        and not (c.clear_tp and _num(pos.take_profit))
    )


def _plain(text: str) -> str:
    """One line without Markdown marks, so the three labelled lines stay three lines."""
    return " ".join(re.sub(r"[*`#]+|^\s*[-•]\s+", " ", text, flags=re.MULTILINE).split())


def _section(analysis: str, title: str) -> str:
    """Body of one ``**title:**`` section of the Autopilot analysis, else the whole text."""
    m = re.search(
        rf"{re.escape(title)}[*:\s]+(.+?)(?=\n\s*-{{3,}}|\n\s*\*\*|\Z)",
        analysis,
        flags=re.DOTALL | re.IGNORECASE,
    )
    return m.group(1).strip() if m else analysis


def _premature_close_reason(
    row: dict[str, Any],
    tick: TickSnapshot,
    *,
    timeframe: str,
    grace_seconds: int,
    now: datetime,
) -> str | None:
    """Block early losing AI closes before 1 bot-timeframe candle passes, unless near SL."""
    opened = parse_ts(row.get("opened_at"))
    if opened is None:
        return None
    age_seconds = max(0.0, (now - opened).total_seconds())
    if age_seconds >= grace_seconds:
        return None
    d = 1 if row["side"] == "buy" else -1
    entry = float(row["open_price"])
    risk = abs(entry - float(row["initial_sl"]))
    if risk <= 0:
        return None
    mark = float(tick.bid if d > 0 else tick.ask)
    current_r = (mark - entry) * d / risk
    if current_r > 0 or current_r <= EMERGENCY_LOSS_R:
        return None
    return (
        f"posisi baru dibuka {int(age_seconds)}d lalu "
        f"(tunggu minimal {grace_seconds}d / 1 candle {timeframe} agar rencana bot bekerja; "
        f"rugi saat ini {current_r:.2f}R masih dijaga SL awal)"
    )
