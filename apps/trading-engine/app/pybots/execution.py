"""ExecutionBridge + OwnershipGuard: the only path from a Python bot to an order.

* Every real/demo order goes through ``TradingRuntime.open_position_guarded`` /
  ``close_position_guarded`` / ``modify_order_guarded`` / ``place_order_guarded`` with
  ``source="python_bot"`` (Hard Risk Guard, kill switch, XAUUSD market-only all apply).
* ``shadow`` positions are virtual rows filled at the real quote; no order leaves the engine.
* Ownership: a bot may only modify/close rows whose ``bot_id`` is its own (403 otherwise).
* Idempotency: ``clientOrderId = {botId}:{instrument}:{barTs}:{side}:{seq}`` is unique in
  ``python_bot_orders``; the broker request id is a UUID derived from it, so a retried submit
  of the same signal is the same broker request. A timeout marks the order UNKNOWN.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from app.domain import fmt_price, utc_now
from app.instruments import get_instrument_profile, normalize_instrument
from app.ledger.origins import PYTHON_BOT_SOURCE
from app.pybots.config import BOT_NAMES, BOT_SHORT, STRATEGY_VERSION
from app.pybots.store import PyBotStore
from app.pybots.strategies import EntrySignal
from app.schemas.trading import (
    TradingModifyOrderRequest,
    TradingOpenPositionRequest,
    TradingPlaceOrderRequest,
)

if TYPE_CHECKING:
    from app.pybots.market import Quote

logger = logging.getLogger("nyxholm.pybots.exec")

SUBMIT_TIMEOUT_SECONDS = 20.0

# The Python bot behind the runtime call in progress. Runtime notifications emitted inside the
# call (position_opened, sltp_modified, position_closed) read it, because the bot's own position
# row is only written after the call returns.
CURRENT_BOT: ContextVar[str | None] = ContextVar("pybots_current_bot", default=None)


# Who decided the call when that is not the bot itself: the AI Autopilot watching its positions.
CURRENT_ACTOR: ContextVar[str | None] = ContextVar("pybots_current_actor", default=None)
AI_ACTOR = "ai_autopilot"


async def _as_bot[T](bot_id: str, aw: Awaitable[T], *, actor: str | None = None) -> T:
    """Await ``aw`` with CURRENT_BOT set to ``bot_id`` (the task context is restored after)."""
    token, actor_token = CURRENT_BOT.set(bot_id), CURRENT_ACTOR.set(actor)
    try:
        return await aw
    finally:
        CURRENT_ACTOR.reset(actor_token)
        CURRENT_BOT.reset(token)


_NS = uuid.UUID("6f1c3c2e-9a51-4c1b-a0f4-6e7b9d1b2a10")


class OwnershipViolation(Exception):  # noqa: N818 - API maps it to 403 OWNERSHIP_VIOLATION
    status = 403
    code = "OWNERSHIP_VIOLATION"


@dataclass
class ExecResult:
    ok: bool
    status: str  # CONFIRMED | REJECTED | UNKNOWN | DUPLICATE
    message: str = ""
    row_id: str | None = None
    position_id: str | None = None
    skip_reason: str | None = None
    # False: the broker action went through but another task had booked the close already.
    booked: bool = True


def client_order_id(bot_id: str, instrument: str, bar_ts: int, side: str, seq: int) -> str:
    return f"{bot_id}:{instrument}:{int(bar_ts)}:{side}:{seq}"


def broker_request_id(coid: str) -> str:
    return str(uuid.uuid5(_NS, coid))


def pnl_usd(side: str, open_price: float, exit_price: float, volume: float, cs: float) -> float:
    d = 1 if side == "buy" else -1
    return (exit_price - open_price) * d * volume * cs


class ExecutionBridge:
    def __init__(self, runtime: Any, store: PyBotStore) -> None:
        self._rt = runtime
        self._store = store
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}

    def lock(self, bot_id: str, instrument: str) -> asyncio.Lock:
        return self._locks.setdefault((bot_id, instrument), asyncio.Lock())

    # -- ownership ------------------------------------------------------------------------------

    def account_key(self, mode: str) -> str:
        if mode == "shadow":
            return "shadow"
        fn = getattr(self._rt, "_origin_account_key", None)
        return str(fn()) if callable(fn) else "default"

    def owner_of(self, mode: str, position_id: str) -> str:
        """botId owning a broker/shadow position; positions no bot row holds map to ai_autopilot,
        python_bot (a bot's order that is not booked yet) or manual."""
        owner = self._store.owner_of(self.account_key(mode), position_id)
        if owner:
            return owner
        origins = getattr(self._rt, "origins", None)
        if origins is not None:
            try:
                origin = origins.get_origin(position_id)
                if origin == "AI_AUTOPILOT":
                    return "ai_autopilot"
                if origin == "PYTHON_BOT":
                    return "python_bot"
            except Exception as exc:  # pragma: no cover - defensive
                logger.debug("origin lookup for %s failed: %s", position_id, exc)
        return "manual"

    def assert_owner(self, bot_id: str, mode: str, position_id: str, *, action: str) -> None:
        owner = self.owner_of(mode, position_id)
        if owner != bot_id:
            self._store.audit(
                bot_id,
                "OWNERSHIP_VIOLATION",
                f"{action} ditolak: posisi {position_id} milik {owner}",
                mode=mode,
                payload={"positionId": position_id, "owner": owner, "action": action},
            )
            if mode != "shadow":
                try:
                    self._rt.notifier.emit(
                        {
                            "event": "audit_bot_ownership",
                            "mode": mode,
                            "source": "python_bot",
                            "botId": bot_id,
                            "botName": BOT_NAMES[bot_id],
                            "positionId": position_id,
                            "reason": f"{BOT_NAMES[bot_id]} mencoba {action} pada posisi milik "
                            f"{BOT_NAMES.get(owner, owner)}. Aksi ditolak.",
                        },
                        dedupe_key=f"pyb-own:{bot_id}:{position_id}:{action}",
                    )
                except Exception as exc:  # never mask the violation itself
                    logger.debug("ownership notify failed: %s", exc)
            raise OwnershipViolation(
                f"{bot_id} tidak boleh {action} posisi {position_id} milik {owner}"
            )

    # -- entry ----------------------------------------------------------------------------------

    async def open(
        self,
        *,
        bot_id: str,
        instrument: str,
        signal: EntrySignal,
        volume: float,
        mode: str,
        quote: Quote,
        contract_size: float,
        config_revision: int,
        regime: dict[str, Any],
    ) -> ExecResult:
        coid = client_order_id(bot_id, instrument, signal.bar_ts, signal.side, signal.layer)
        bcid = broker_request_id(coid)
        profile = get_instrument_profile(instrument)
        digits = quote.point_digits or profile.point_digits
        sl_s = fmt_price(Decimal(str(signal.stop_loss)), digits)
        tp_s = (
            fmt_price(Decimal(str(signal.take_profit)), digits)
            if signal.take_profit is not None
            else None
        )
        vol_s = f"{volume:.2f}" if profile.volume_step >= Decimal("0.01") else str(volume)
        base_row = {
            "bot_id": bot_id,
            "mode": mode,
            "account_key": self.account_key(mode),
            "instrument": instrument,
            "side": signal.side,
            "volume": float(vol_s),
            "initial_volume": float(vol_s),
            "stop_loss": float(sl_s),
            "take_profit": float(tp_s) if tp_s is not None else None,
            "initial_sl": float(sl_s),
            "initial_tp": float(tp_s) if tp_s is not None else None,
            "client_order_id": coid,
            "broker_cid": bcid,
            "entry_reason": signal.reason[:500],
            "regime_json": _json(regime),
            "config_revision": config_revision,
            "strategy_version": STRATEGY_VERSION,
            "pyramid_group_id": signal.pyramid_group_id,
            "pyramid_layer": signal.layer,
            "parent_position_id": signal.parent_position_id,
            "spread_at_entry": quote.spread,
            "contract_size": contract_size,
            "bar_ts": signal.bar_ts,
            "fees_usd": quote.spread * float(vol_s) * contract_size,
        }
        if not self._store.record_order(
            coid,
            bot_id=bot_id,
            instrument=instrument,
            side=signal.side,
            mode=mode,
            broker_cid=bcid,
            intent=base_row,
        ):
            return ExecResult(
                False,
                "DUPLICATE",
                f"clientOrderId {coid} sudah dipakai",
                skip_reason="BLOCKED_DUPLICATE_ORDER",
            )
        if mode == "shadow":
            entry = quote.ask if signal.side == "buy" else quote.bid
            pid = f"shadow-{uuid.uuid4().hex[:12]}"
            row_id = self._store.insert_position(
                {
                    **base_row,
                    "position_id": pid,
                    "open_price": entry,
                    "best_price": entry,
                    "worst_price": entry,
                }
            )
            if signal.layer == 1 and not signal.pyramid_group_id:
                self._store.update_position(row_id, pyramid_group_id=row_id)
            self._store.resolve_order(coid, "CONFIRMED", position_id=pid)
            return ExecResult(True, "CONFIRMED", "shadow fill", row_id=row_id, position_id=pid)

        req = TradingOpenPositionRequest(
            instrument=instrument,
            side=signal.side,
            volume=vol_s,
            stopLoss=sl_s,
            takeProfit=tp_s,
            comment=f"{BOT_SHORT[bot_id]} L{signal.layer}"[:40],
        )
        try:
            decision, ack = await asyncio.wait_for(
                _as_bot(
                    bot_id,
                    self._rt.open_position_guarded(
                        req,
                        source=PYTHON_BOT_SOURCE,
                        client_request_id=bcid,
                        expected_entry_price=fmt_price(Decimal(str(signal.entry)), digits),
                        reason=f"{BOT_NAMES[bot_id]}: {signal.reason}"[:200],
                    ),
                ),
                timeout=SUBMIT_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            self._store.resolve_order(coid, "UNKNOWN", message="submit timeout")
            return ExecResult(
                False,
                "UNKNOWN",
                "submit timeout; menunggu rekonsiliasi",
                skip_reason="BLOCKED_PENDING_UNKNOWN",
            )
        except ValueError as exc:
            self._store.resolve_order(coid, "REJECTED", message=str(exc))
            return ExecResult(False, "REJECTED", str(exc), skip_reason="BLOCKED_RISK_GUARD")
        except Exception as exc:
            self._store.resolve_order(coid, "UNKNOWN", message=str(exc)[:300])
            return ExecResult(
                False, "UNKNOWN", f"submit error: {exc}", skip_reason="BLOCKED_PENDING_UNKNOWN"
            )
        if not decision.allowed or ack is None:
            msg = ", ".join(decision.reasons) or "rejected"
            self._store.resolve_order(coid, "REJECTED", message=msg)
            return ExecResult(False, "REJECTED", msg, skip_reason="BLOCKED_RISK_GUARD")
        if ack.status in ("rejected", "failed"):
            self._store.resolve_order(coid, "REJECTED", message=ack.message)
            return ExecResult(
                False, "REJECTED", ack.message or ack.status, skip_reason="BLOCKED_RISK_GUARD"
            )
        if not ack.position_id:
            self._store.resolve_order(coid, "UNKNOWN", message=f"ack {ack.status} tanpa positionId")
            if ack.operation_id and ack.operation_id != bcid:
                self._store.set_order_operation(coid, ack.operation_id)
            return ExecResult(
                False,
                "UNKNOWN",
                "ack tanpa positionId; rekonsiliasi",
                skip_reason="BLOCKED_PENDING_UNKNOWN",
            )
        entry = quote.ask if signal.side == "buy" else quote.bid
        row_id = self._store.insert_position(
            {
                **base_row,
                "attribution_json": _json(
                    {
                        "resolvedBy": "ack_position_id",
                        "positionIdReturned": True,
                        "recordedAt": utc_now().isoformat(),
                    }
                ),
                "position_id": str(ack.position_id),
                "open_price": entry,
                "best_price": entry,
                "worst_price": entry,
            }
        )
        if signal.layer == 1 and not signal.pyramid_group_id:
            self._store.update_position(row_id, pyramid_group_id=row_id)
        self._store.resolve_order(coid, "CONFIRMED", position_id=str(ack.position_id))
        return ExecResult(
            True, "CONFIRMED", ack.status, row_id=row_id, position_id=str(ack.position_id)
        )

    # -- management -----------------------------------------------------------------------------

    async def _broker_position(self, position_id: str) -> Any:
        adapter = self._rt.active_adapter()
        positions = await adapter.list_positions(self._rt.market_data.latest_tick)
        return next((p for p in positions if str(p.id) == str(position_id)), None)

    async def modify_sl(
        self, bot_id: str, row: dict[str, Any], new_sl: float, reason: str
    ) -> ExecResult:
        mode = row["mode"]
        self.assert_owner(bot_id, mode, row["position_id"], action="modify_sltp")
        digits = get_instrument_profile(row["instrument"]).point_digits
        sl_s = fmt_price(Decimal(str(new_sl)), digits)
        if mode == "shadow":
            stored = self._store.position(row["id"]) or row
            if (refused := self._looser_sl(row, float(sl_s), stored.get("stop_loss"))) is not None:
                return refused
            self._record_sl(bot_id, row, float(sl_s), reason)
            return ExecResult(True, "CONFIRMED", "shadow SL", row_id=row["id"])
        pos = await self.fresh_position(row["position_id"])
        if pos is None:
            return ExecResult(False, "REJECTED", "posisi broker tidak ditemukan")
        if (refused := self._looser_sl(row, float(sl_s), pos.stop_loss)) is not None:
            return refused
        cid = f"pyb-{uuid.uuid4().hex[:12]}"
        text = f"{BOT_NAMES[bot_id]}: {reason}"[:200]
        if pos.sltp_order_id:
            decision, ack = await _as_bot(
                bot_id,
                self._rt.modify_order_guarded(
                    pos.sltp_order_id,
                    TradingModifyOrderRequest(stopLoss=sl_s),
                    source=PYTHON_BOT_SOURCE,
                    client_request_id=cid,
                    reason=text,
                ),
            )
        else:
            decision, ack = await _as_bot(
                bot_id,
                self._rt.place_order_guarded(
                    TradingPlaceOrderRequest(
                        instrument=pos.instrument,
                        orderType="sltp",
                        positionId=pos.id,
                        stopLoss=sl_s,
                        takeProfit=pos.take_profit,
                    ),
                    source=PYTHON_BOT_SOURCE,
                    client_request_id=cid,
                    reason=text,
                ),
            )
        if not decision.allowed or ack is None or ack.status in ("rejected", "failed"):
            msg = ", ".join(decision.reasons) or (ack.message if ack else "rejected") or "rejected"
            return ExecResult(False, "REJECTED", msg)
        self._record_sl(bot_id, row, float(sl_s), reason)
        return ExecResult(True, "CONFIRMED", ack.status, row_id=row["id"])

    def _looser_sl(self, row: dict[str, Any], new_sl: float, live: Any) -> ExecResult | None:
        """Refuse a stop farther from the market than the one in force. The ledger was behind,
        so it takes over the live stop and management plans from there."""
        if not live:
            return None
        current = float(live)
        if (new_sl - current) * (1 if row["side"] == "buy" else -1) >= -1e-9:
            return None
        self._store.update_position(row["id"], stop_loss=current)
        row["stop_loss"] = current
        return ExecResult(
            False, "REJECTED", f"SL {new_sl} lebih longgar dari SL aktif di broker {current}"
        )

    # -- AI Autopilot layer: narrow effects on an existing position --------------------------------

    async def fresh_position(self, position_id: str) -> Any:
        """Broker position from a new read, not from the adapter's snapshot cache."""
        invalidate = getattr(self._rt.active_adapter(), "invalidate_cache", None)
        if callable(invalidate):
            invalidate()
        return await self._broker_position(position_id)

    async def modify_levels(
        self,
        bot_id: str,
        row: dict[str, Any],
        *,
        stop_loss: float | None,
        take_profit: float | None,
        digits: int,
        reason: str,
        request_id: str,
        clear_tp: bool = False,
    ) -> ExecResult:
        """Send new SL and/or TP for an owned position (None = keep, ``clear_tp`` = remove the
        TP), written with the ``digits`` the caller planned with. Books nothing. A timeout or
        transport error is UNKNOWN: the broker may have applied it."""
        mode = row["mode"]
        self.assert_owner(bot_id, mode, row["position_id"], action="modify_sltp")
        if mode == "shadow":
            return ExecResult(True, "CONFIRMED", "shadow")
        try:
            pos = await self._broker_position(row["position_id"])
        except Exception as exc:  # nothing was sent yet
            return ExecResult(False, "REJECTED", f"posisi broker tidak terbaca: {exc}"[:200])
        if pos is None:
            return ExecResult(False, "REJECTED", "posisi broker tidak ditemukan")

        def text(value: float | None) -> str | None:
            return fmt_price(Decimal(str(value)), digits) if value is not None else None

        sl_s, tp_s = text(stop_loss), text(take_profit)
        if pos.sltp_order_id:
            # Only the changed field is sent, so the other level is left as it is.
            changed = {
                k: v for k, v in (("stopLoss", sl_s), ("takeProfit", tp_s)) if v is not None
            }
            if clear_tp:
                changed["takeProfit"] = None  # set explicitly: the runtime removes the TP
            call = self._rt.modify_order_guarded(
                pos.sltp_order_id,
                TradingModifyOrderRequest(**changed),
                source=PYTHON_BOT_SOURCE,
                client_request_id=request_id,
                reason=reason[:200],
            )
        else:
            call = self._rt.place_order_guarded(
                TradingPlaceOrderRequest(
                    instrument=pos.instrument,
                    orderType="sltp",
                    positionId=pos.id,
                    stopLoss=sl_s or pos.stop_loss,
                    takeProfit=None if clear_tp else tp_s or pos.take_profit,
                ),
                source=PYTHON_BOT_SOURCE,
                client_request_id=request_id,
                reason=reason[:200],
            )
        try:
            decision, ack = await asyncio.wait_for(
                _as_bot(bot_id, call, actor=AI_ACTOR), timeout=SUBMIT_TIMEOUT_SECONDS
            )
        except TimeoutError:
            return ExecResult(False, "UNKNOWN", "modify SL/TP timeout")
        except Exception as exc:
            return ExecResult(False, "UNKNOWN", f"{type(exc).__name__}: {exc}"[:200])
        if not decision.allowed or ack is None or ack.status in ("rejected", "failed"):
            msg = ", ".join(decision.reasons) or (ack.message if ack else "") or "rejected"
            return ExecResult(False, "REJECTED", msg)
        return ExecResult(True, "CONFIRMED", ack.status)

    async def reduce_position(
        self,
        bot_id: str,
        row: dict[str, Any],
        *,
        volume: float | None,
        quote: Quote,
        reason: str,
        request_id: str,
    ) -> ExecResult:
        """Send a reduce-only close by position id (None = all of it). Books nothing."""
        mode = row["mode"]
        self.assert_owner(bot_id, mode, row["position_id"], action="close_position")
        if volume is not None and not 0 < volume < float(row["volume"]):
            return ExecResult(False, "REJECTED", "volume partial harus di bawah volume posisi")
        if mode == "shadow":
            return ExecResult(True, "CONFIRMED", "shadow")
        try:
            _, refused = await self._send_close(
                bot_id, row, volume, quote, reason, request_id, actor=AI_ACTOR
            )
        except Exception as exc:
            return ExecResult(False, "UNKNOWN", f"{type(exc).__name__}: {exc}"[:200])
        return refused or ExecResult(True, "CONFIRMED", "sent")

    def record_levels(
        self,
        row: dict[str, Any],
        *,
        stop_loss: float | None,
        take_profit: float | None,
        actor: str,
        reason: str,
        clear_tp: bool = False,
    ) -> None:
        """Book verified SL/TP values with their history (None = unchanged)."""
        for field, own, seen, new in (
            ("stopLoss", "stop_loss", "broker_sl", stop_loss),
            ("takeProfit", "take_profit", "broker_tp", take_profit),
        ):
            if new is None and not (clear_tp and own == "take_profit"):
                continue
            old = row.get(seen)
            old = row.get(own) if old is None else old
            fields: dict[str, Any] = {own: new}
            if row["mode"] != "shadow":
                fields[seen] = new
            self._store.update_position(row["id"], **fields)
            row.update(fields)
            self._store.add_sltp_change(row, field, old, new, actor, reason)

    def book_partial(self, row: dict[str, Any], volume: float, price: float) -> float:
        """Book a verified partial close that the bot's scripts did not make; returns the
        realized USD. ``partial_done`` stays as it is: it is the scripts' own stage, and their
        partial TP and BE+ still apply to the remaining volume."""
        realized = pnl_usd(
            row["side"], float(row["open_price"]), price, volume, float(row["contract_size"] or 1.0)
        )
        self._store.update_position(
            row["id"],
            volume=round(float(row["volume"]) - volume, 8),
            realized_partial_usd=float(row.get("realized_partial_usd") or 0.0) + realized,
        )
        return realized

    def _record_sl(self, bot_id: str, row: dict[str, Any], new_sl: float, reason: str) -> None:
        """Store a confirmed SL move with its history (from, to, actor)."""
        old = row.get("broker_sl")
        old = row.get("stop_loss") if old is None else old
        fields: dict[str, Any] = {"stop_loss": new_sl}
        if row["mode"] != "shadow":
            fields["broker_sl"] = new_sl
        self._store.update_position(row["id"], **fields)
        row.update(fields)
        if old is None or abs(float(old) - new_sl) > 1e-9:
            self._store.add_sltp_change(row, "stopLoss", old, new_sl, f"bot:{bot_id}", reason)

    async def close(
        self,
        bot_id: str,
        row: dict[str, Any],
        *,
        quote: Quote,
        reason: str,
        fraction: float | None = None,
        exit_price: float | None = None,
    ) -> ExecResult:
        """Close (or partially close) one owned row. Returns realized USD in ``message``."""
        mode = row["mode"]
        self.assert_owner(bot_id, mode, row["position_id"], action="close_position")
        vol = float(row["volume"])
        close_vol = vol if fraction is None else round(vol * fraction, 8)
        profile = get_instrument_profile(row["instrument"])
        step = float(profile.volume_step)
        close_vol = round(int(close_vol / step + 1e-9) * step, 8) if fraction is not None else vol
        partial = fraction is not None and close_vol < vol - 1e-9
        if close_vol <= 0:
            return ExecResult(False, "REJECTED", "volume partial terlalu kecil")
        px = exit_price
        if px is None:
            px = quote.bid if row["side"] == "buy" else quote.ask
        if mode != "shadow":
            live_px, refused = await self._send_close(
                bot_id, row, close_vol if partial else None, quote, reason,
                f"pyb-close-{uuid.uuid4().hex[:10]}",
            )
            if refused is not None:
                return refused
            if exit_price is None and live_px is not None:
                px = live_px
        realized = pnl_usd(
            row["side"], float(row["open_price"]), px, close_vol, float(row["contract_size"] or 1.0)
        )
        if partial:
            if (self._store.position(row["id"]) or {}).get("status") != "open":
                return ExecResult(
                    True, "CONFIRMED", f"{realized:.2f}", row_id=row["id"], booked=False
                )
            self._store.update_position(
                row["id"],
                volume=round(vol - close_vol, 8),
                realized_partial_usd=float(row.get("realized_partial_usd") or 0.0) + realized,
                partial_done=1,
            )
        elif self.mark_closed(row, px, reason, realized) is None:
            return ExecResult(True, "CONFIRMED", f"{realized:.2f}", row_id=row["id"], booked=False)
        return ExecResult(True, "CONFIRMED", f"{realized:.2f}", row_id=row["id"])

    async def _send_close(
        self,
        bot_id: str,
        row: dict[str, Any],
        volume: float | None,
        quote: Quote,
        reason: str,
        request_id: str,
        *,
        actor: str | None = None,
    ) -> tuple[float | None, ExecResult | None]:
        """Submit a close to the broker. Returns (live exit price, None) or (None, refusal)."""

        def refuse(message: str, status: str = "REJECTED") -> tuple[None, ExecResult]:
            return None, ExecResult(False, status, message)

        inst = normalize_instrument(row["instrument"])
        tick = quote.tick
        if tick is None:
            lookup = getattr(self._rt, "quote_for_instrument", None)
            tick = lookup(inst) if callable(lookup) else self._rt.market_data.latest_tick
        if tick is None:
            return refuse("tidak ada quote live untuk close")
        if normalize_instrument(tick.instrument) != inst:
            return refuse(f"quote {tick.instrument} bukan milik posisi {inst}")
        # A non-active instrument closes only at a fresh quote of its own (fail closed).
        problem_fn = getattr(self._rt, "_bot_quote_problem", None)
        problem = problem_fn(PYTHON_BOT_SOURCE, inst, tick) if callable(problem_fn) else None
        if problem:
            return refuse(problem)
        try:
            ack = await asyncio.wait_for(
                _as_bot(
                    bot_id,
                    self._rt.close_position_guarded(
                        row["position_id"],
                        volume=Decimal(f"{volume:.2f}") if volume is not None else None,
                        quote=tick,
                        source=PYTHON_BOT_SOURCE,
                        client_request_id=request_id,
                        reason=(reason if actor else f"{BOT_NAMES[bot_id]}: {reason}")[:200],
                    ),
                    actor=actor,
                ),
                timeout=SUBMIT_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            return refuse("close timeout; rekonsiliasi berikutnya", "UNKNOWN")
        if ack.status in ("rejected", "failed"):
            return refuse(ack.message or ack.status)
        return (float(tick.bid) if row["side"] == "buy" else float(tick.ask)), None

    def mark_closed(
        self, row: dict[str, Any], price: float, reason: str, realized: float | None = None
    ) -> float | None:
        """Book a full close exactly once; None when the row was closed before (keep that)."""
        if realized is None:
            realized = pnl_usd(
                row["side"],
                float(row["open_price"]),
                price,
                float(row["volume"]),
                float(row["contract_size"] or 1.0),
            )
        net = realized + float(row.get("realized_partial_usd") or 0.0)
        won = self._store.close_position_row(
            row["id"],
            closed_at=utc_now().isoformat(),
            close_price=price,
            close_reason=reason[:200],
            net_pnl_usd=net,
        )
        return net if won else None


def _json(d: dict[str, Any]) -> str:
    import json

    return json.dumps(d, default=str)
