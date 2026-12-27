"""What the user does by hand beyond a single order: close many positions at once, close one
against its opposite, let the Stop Loss follow the price, and set up the Exness account."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from time import monotonic
from typing import TYPE_CHECKING, Any, Literal

from app import db
from app.domain import TickSnapshot, fmt_price, parse_decimal, utc_now
from app.exness.errors import ExnessError
from app.instruments import normalize_instrument
from app.ledger.origins import ORIGIN_AI, ORIGIN_PYTHON_BOT
from app.schemas.trading import (
    TradingModifyOrderRequest,
    TradingOperationAck,
    TradingPlaceOrderRequest,
    TradingPosition,
    TradingScaleOut,
)

if TYPE_CHECKING:
    from app.exness.client import ExnessRealAdapter
    from app.runtime import TradingRuntime

logger = logging.getLogger("nyxholm.trading.manual")

CloseWhich = Literal["all", "profit", "loss"]
CLOSE_PARALLEL = 4
TRAIL_LOOP_SECONDS = 1.0
TRAIL_MOVE_SECONDS = 2.0  # at most one move per position in this time
TRAIL_RETRY_SECONDS = 15.0  # after the broker or the guard refused one
TRAIL_FORGET_SECONDS = 60.0  # the position has been gone this long
INFO_CACHE_SECONDS = 60.0
ZERO = Decimal(0)

SCHEMA = """
CREATE TABLE IF NOT EXISTS trailing_stops (
    account_key TEXT NOT NULL,
    position_id TEXT NOT NULL,
    distance TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (account_key, position_id)
);
CREATE TABLE IF NOT EXISTS scale_outs (
    account_key TEXT NOT NULL,
    position_id TEXT NOT NULL,
    target_price TEXT NOT NULL,
    close_volume TEXT NOT NULL,
    move_sl_to_be INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    PRIMARY KEY (account_key, position_id)
);
"""


@dataclasses.dataclass(frozen=True)
class ScaleOutRule:
    target_price: Decimal
    close_volume: Decimal
    move_sl_to_be: bool = False


def child_key(key: str, position_id: str) -> str:
    """The broker's idempotency key of one position of a request: the same again on a retry."""
    return str(uuid.uuid5(uuid.NAMESPACE_OID, f"{key}:{position_id}"))


def trailed_stop(pos: TradingPosition, quote: TickSnapshot, distance: Decimal) -> str | None:
    """The better Stop Loss, None while there is none. It starts once the position is ``distance``
    in profit and never moves back."""
    price = quote.bid if pos.side == "buy" else quote.ask
    entry = parse_decimal(pos.open_price)
    gain = price - entry if pos.side == "buy" else entry - price
    if gain < distance:
        return None
    stop = fmt_price(
        price - distance if pos.side == "buy" else price + distance, quote.point_digits
    )
    if pos.stop_loss:
        now, was = parse_decimal(stop), parse_decimal(pos.stop_loss)
        if (now <= was) if pos.side == "buy" else (now >= was):
            return None
    return stop


def scale_out_due(pos: TradingPosition, quote: TickSnapshot, target_price: Decimal) -> bool:
    """True once the executable exit price has reached the partial take-profit target."""
    price = quote.bid if pos.side == "buy" else quote.ask
    return price >= target_price if pos.side == "buy" else price <= target_price


class ManualDesk:
    def __init__(self, rt: TradingRuntime) -> None:
        self._rt = rt
        with rt.store.transaction() as conn:
            conn.executescript(SCHEMA)
        self._trails: dict[str, dict[str, Decimal]] = {}  # account key -> position -> distance
        self._next_move: dict[str, float] = {}
        self._gone_since: dict[str, float] = {}
        self._scale_outs: dict[str, dict[str, ScaleOutRule]] = {}
        self._scale_next: dict[str, float] = {}
        self._scale_gone_since: dict[str, float] = {}
        self._max_quote_age_ms: int = 15_000
        self._task: asyncio.Task[None] | None = None
        self._info: dict[str, tuple[float, dict[str, Any]]] = {}

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="trailing-stops")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    def _real(self) -> ExnessRealAdapter:
        if self._rt.real is None:
            from app.no_account import NoAccountError

            raise NoAccountError
        return self._rt.real

    # -- close many, close by -------------------------------------------------------------------

    async def close_many(self, which: CloseWhich, key: str) -> dict[str, Any]:
        """Close every open position, or only those in profit or in loss. Pending orders and bots
        go on: that is the kill switch's work."""
        rt = self._rt
        positions = await rt.active_adapter().list_positions(rt.market_data.latest_tick)
        chosen, unpriced = [], []
        for pos in positions:
            if which == "all":
                chosen.append(pos)
            elif pos.floating_pnl is None:
                unpriced.append(pos.id)
            else:
                pnl = parse_decimal(pos.floating_pnl)
                if pnl > ZERO if which == "profit" else pnl < ZERO:
                    chosen.append(pos)
        gate = asyncio.Semaphore(CLOSE_PARALLEL)

        async def close(pos: TradingPosition) -> str | None:
            async with gate:
                pos_quote = rt.quote_for_instrument(pos.instrument) or rt.market_data.latest_tick
                try:
                    ack = await rt.close_position_guarded(
                        pos.id,
                        quote=pos_quote,
                        client_request_id=child_key(key, pos.id),
                        reason=f"close_{which}",
                    )
                except Exception as exc:  # the others are still to be closed
                    logger.warning("Close of %s failed: %s", pos.id, exc)
                    return str(exc) or type(exc).__name__
            if ack.status in ("rejected", "failed"):
                return ack.message or ack.status
            return None

        results = await asyncio.gather(*(close(p) for p in chosen))
        return {
            "which": which,
            "closed": [p.id for p, why in zip(chosen, results, strict=True) if why is None],
            "failed": [
                {"positionId": p.id, "reason": why}
                for p, why in zip(chosen, results, strict=True)
                if why is not None
            ],
            "unpriced": unpriced,
        }

    async def close_by(self, position_id: str, other_id: str, key: str) -> TradingOperationAck:
        """Close a position with an opposite one of the same instrument: one spread is paid, and
        what the larger one has more stays open."""
        rt = self._rt
        real = self._real()
        positions = {p.id: p for p in await real.list_positions(rt.market_data.latest_tick)}
        a, b = positions.get(position_id), positions.get(other_id)
        if a is None or b is None:
            raise KeyError(position_id if a is None else other_id)
        if normalize_instrument(a.instrument) != normalize_instrument(b.instrument):
            raise ValueError("Close By hanya untuk dua posisi pada instrumen yang sama.")
        if a.side == b.side:
            raise ValueError("Close By hanya untuk dua posisi yang berlawanan arah.")
        return await rt.close_by_guarded(a, b, client_request_id=key)

    # -- trailing stop --------------------------------------------------------------------------

    def _trails_here(self) -> dict[str, Decimal]:
        key = self._rt._origin_account_key()
        if key not in self._trails:
            with self._rt.store.connect() as conn:
                rows = conn.execute(
                    "SELECT position_id, distance FROM trailing_stops WHERE account_key = ?",
                    (key,),
                ).fetchall()
            self._trails[key] = {
                str(r["position_id"]): parse_decimal(str(r["distance"])) for r in rows
            }
        return self._trails[key]

    def trailing_distance(self, position_id: str) -> str | None:
        try:
            distance = self._trails_here().get(position_id)
        except db.Error:
            return None
        return str(distance) if distance is not None else None

    async def set_trailing(self, position_id: str, distance: str) -> dict[str, Any]:
        rt = self._rt
        positions = await rt.active_adapter().list_positions(rt.market_data.latest_tick)
        pos = next((p for p in positions if p.id == position_id), None)
        if pos is None:
            raise KeyError(position_id)
        if rt.origins.get_origin(pos.id, pos.comment) in (ORIGIN_AI, ORIGIN_PYTHON_BOT):
            raise ValueError("Posisi milik bot: Stop Loss-nya diatur oleh bot itu.")
        value = parse_decimal(distance, name="distance")
        quote = rt.quote_for_instrument(pos.instrument)
        if value <= ZERO or value >= parse_decimal(pos.open_price):
            raise ValueError("Jarak trailing stop tidak valid.")
        if quote is not None and value <= quote.spread_price:
            raise ValueError(
                f"Jarak trailing stop harus lebih besar dari spread ({quote.spread_price})."
            )
        key = rt._origin_account_key()
        trails = self._trails_here()
        with rt.store.transaction() as conn:
            conn.execute(
                "INSERT INTO trailing_stops (account_key, position_id, distance, created_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT (account_key, position_id) "
                "DO UPDATE SET distance = excluded.distance",
                (key, position_id, str(value), utc_now().isoformat()),
            )
        trails[position_id] = value
        self._next_move.pop(position_id, None)
        return {"positionId": position_id, "trailingDistance": str(value)}

    def clear_trailing(self, position_id: str) -> dict[str, Any]:
        trails = self._trails_here()
        with self._rt.store.transaction() as conn:
            conn.execute(
                "DELETE FROM trailing_stops WHERE account_key = ? AND position_id = ?",
                (self._rt._origin_account_key(), position_id),
            )
        trails.pop(position_id, None)
        self._next_move.pop(position_id, None)
        self._gone_since.pop(position_id, None)
        return {"positionId": position_id, "trailingDistance": None}

    # -- scale-out (partial TP1) ----------------------------------------------------------------

    def _scale_outs_here(self) -> dict[str, ScaleOutRule]:
        key = self._rt._origin_account_key()
        if key not in self._scale_outs:
            with self._rt.store.connect() as conn:
                rows = conn.execute(
                    "SELECT position_id, target_price, close_volume, move_sl_to_be "
                    "FROM scale_outs WHERE account_key = ?",
                    (key,),
                ).fetchall()
            self._scale_outs[key] = {
                str(r["position_id"]): ScaleOutRule(
                    target_price=parse_decimal(str(r["target_price"])),
                    close_volume=parse_decimal(str(r["close_volume"])),
                    move_sl_to_be=bool(r["move_sl_to_be"]),
                )
                for r in rows
            }
        return self._scale_outs[key]

    def scale_out_of(self, position_id: str) -> TradingScaleOut | None:
        try:
            rule = self._scale_outs_here().get(position_id)
        except db.Error:
            return None
        if rule is None:
            return None
        return TradingScaleOut(
            targetPrice=str(rule.target_price),
            closeVolume=str(rule.close_volume),
            moveSlToBe=rule.move_sl_to_be,
        )

    async def set_scale_out(
        self,
        position_id: str,
        target_price: str,
        close_volume: str,
        *,
        move_sl_to_be: bool = False,
    ) -> dict[str, Any]:
        rt = self._rt
        positions = await rt.active_adapter().list_positions(rt.market_data.latest_tick)
        pos = next((p for p in positions if p.id == position_id), None)
        if pos is None:
            raise KeyError(position_id)
        if rt.origins.get_origin(pos.id, pos.comment) in (ORIGIN_AI, ORIGIN_PYTHON_BOT):
            raise ValueError("Posisi milik bot: target parsialnya diatur oleh bot itu.")
        target = parse_decimal(target_price, name="targetPrice")
        vol = parse_decimal(close_volume, name="closeVolume")
        entry = parse_decimal(pos.open_price)
        if target <= ZERO:
            raise ValueError("Harga TP1 tidak valid.")
        if pos.side == "buy" and target <= entry:
            raise ValueError("Harga TP1 harus di atas harga entry untuk posisi Buy.")
        if pos.side == "sell" and target >= entry:
            raise ValueError("Harga TP1 harus di bawah harga entry untuk posisi Sell.")
        quote = rt.quote_for_instrument(pos.instrument)
        if quote is not None:
            if pos.side == "buy" and target <= quote.bid:
                raise ValueError("Harga TP1 harus di atas harga pasar saat ini.")
            if pos.side == "sell" and target >= quote.ask:
                raise ValueError("Harga TP1 harus di bawah harga pasar saat ini.")
        open_vol = parse_decimal(pos.volume)
        if vol >= open_vol:
            raise ValueError("Volume TP1 harus lebih kecil dari total lot posisi.")
        rt._validate_partial_close(pos, vol)
        key = rt._origin_account_key()
        rules = self._scale_outs_here()
        with rt.store.transaction() as conn:
            conn.execute(
                "INSERT INTO scale_outs "
                "(account_key, position_id, target_price, close_volume, move_sl_to_be, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (account_key, position_id) "
                "DO UPDATE SET target_price = excluded.target_price, "
                "close_volume = excluded.close_volume, move_sl_to_be = excluded.move_sl_to_be",
                (
                    key,
                    position_id,
                    str(target),
                    str(vol),
                    1 if move_sl_to_be else 0,
                    utc_now().isoformat(),
                ),
            )
        rules[position_id] = ScaleOutRule(
            target_price=target, close_volume=vol, move_sl_to_be=bool(move_sl_to_be)
        )
        self._scale_next.pop(position_id, None)
        self._scale_gone_since.pop(position_id, None)
        return {
            "positionId": position_id,
            "scaleOut": {
                "targetPrice": str(target),
                "closeVolume": str(vol),
                "moveSlToBe": bool(move_sl_to_be),
            },
        }

    def clear_scale_out(self, position_id: str) -> dict[str, Any]:
        rules = self._scale_outs_here()
        with self._rt.store.transaction() as conn:
            conn.execute(
                "DELETE FROM scale_outs WHERE account_key = ? AND position_id = ?",
                (self._rt._origin_account_key(), position_id),
            )
        rules.pop(position_id, None)
        self._scale_next.pop(position_id, None)
        self._scale_gone_since.pop(position_id, None)
        return {"positionId": position_id, "scaleOut": None}

    def _forget_scale_out(self, position_id: str) -> None:
        """Drop a fired or stale scale-out rule from memory immediately, then DB best-effort."""
        key = self._rt._origin_account_key()
        if key in self._scale_outs:
            self._scale_outs[key].pop(position_id, None)
        self._scale_next.pop(position_id, None)
        self._scale_gone_since.pop(position_id, None)
        try:
            with self._rt.store.transaction() as conn:
                conn.execute(
                    "DELETE FROM scale_outs WHERE account_key = ? AND position_id = ?",
                    (key, position_id),
                )
        except db.Error as exc:
            logger.warning(
                "Scale-out DB cleanup deferred for %s while DB is down: %s", position_id, exc
            )

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(TRAIL_LOOP_SECONDS)
            try:
                await self.step()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # the next round tries again
                logger.warning("Trailing stop round failed: %s", exc)

    def _effective_max_quote_age_ms(self) -> int:
        try:
            self._max_quote_age_ms = self._rt.store.get_risk_limits().max_quote_age_ms
        except db.Error as exc:
            logger.warning("Trailing stop using cached max_quote_age_ms while DB is down: %s", exc)
        return self._max_quote_age_ms

    async def step(self) -> None:
        """Move the Stop Loss of trailed positions and execute due partial TP1 scale-outs."""
        rt = self._rt
        if rt.real is None or not rt._real_positions_seeded:
            return
        key = rt._origin_account_key()
        trails = self._trails.get(key)
        if trails is None:
            try:
                trails = self._trails_here()
            except db.Error as exc:
                logger.warning("Trailing stop store unreadable while DB is down: %s", exc)
                trails = {}
        scale_outs = self._scale_outs.get(key)
        if scale_outs is None:
            try:
                scale_outs = self._scale_outs_here()
            except db.Error as exc:
                logger.warning("Scale-out store unreadable while DB is down: %s", exc)
                scale_outs = {}
        if not trails and not scale_outs:
            return
        max_age_ms = self._effective_max_quote_age_ms()
        for pid, distance in list(trails.items()):
            pos = rt._known_real_positions.get(pid)
            now = monotonic()
            if pos is None:
                if now - self._gone_since.setdefault(pid, now) > TRAIL_FORGET_SECONDS:
                    try:
                        self.clear_trailing(pid)
                    except db.Error as exc:
                        logger.warning("Trailing stop cleanup deferred while DB is down: %s", exc)
                continue
            self._gone_since.pop(pid, None)
            quote = rt.quote_for_instrument(pos.instrument)
            if quote is None or now < self._next_move.get(pid, 0.0):
                continue
            if quote.is_stale(max_age_ms):
                continue
            stop = trailed_stop(pos, quote, distance)
            if stop is None:
                continue
            self._next_move[pid] = now + TRAIL_MOVE_SECONDS
            if not await self._move(pos, stop, quote):
                self._next_move[pid] = monotonic() + TRAIL_RETRY_SECONDS

        for pid, rule in list(scale_outs.items()):
            pos = rt._known_real_positions.get(pid)
            now = monotonic()
            if pos is None:
                if now - self._scale_gone_since.setdefault(pid, now) > TRAIL_FORGET_SECONDS:
                    self._forget_scale_out(pid)
                continue
            self._scale_gone_since.pop(pid, None)
            quote = rt.quote_for_instrument(pos.instrument)
            if quote is None or now < self._scale_next.get(pid, 0.0):
                continue
            if quote.is_stale(max_age_ms):
                continue
            if not scale_out_due(pos, quote, rule.target_price):
                continue
            if rule.close_volume >= parse_decimal(pos.volume):
                logger.warning(
                    "Scale-out skipped and cleared for %s: volume %s >= open %s",
                    pid,
                    rule.close_volume,
                    pos.volume,
                )
                self._forget_scale_out(pid)
                continue
            self._scale_next[pid] = now + TRAIL_RETRY_SECONDS
            if await self._run_scale_out(pos, rule, quote):
                self._forget_scale_out(pid)
                if rule.move_sl_to_be:
                    entry = parse_decimal(pos.open_price)
                    needs_be = pos.stop_loss is None or (
                        (parse_decimal(pos.stop_loss) < entry)
                        if pos.side == "buy"
                        else (parse_decimal(pos.stop_loss) > entry)
                    )
                    if needs_be:
                        await self._move(pos, pos.open_price, quote, reason="scale_out_be")

    async def _run_scale_out(
        self, pos: TradingPosition, rule: ScaleOutRule, quote: TickSnapshot
    ) -> bool:
        rt = self._rt
        cid = child_key("scaleout", f"{pos.id}:{rule.target_price}:{rule.close_volume}")
        try:
            ack = await rt.close_position_guarded(
                pos.id,
                volume=rule.close_volume,
                quote=quote,
                client_request_id=cid,
                reason="scale_out_tp1",
            )
        except db.Error as exc:
            logger.warning(
                "Scale-out bypassing DB audit for %s while DB is down: %s", pos.id, exc
            )
            try:
                ack = await rt.active_adapter().close_position(
                    pos.id, rule.close_volume, quote, cid
                )
            except (KeyError, ValueError, ExnessError) as broker_exc:
                logger.warning("Scale-out fallback for %s failed: %s", pos.id, broker_exc)
                return False
            return ack.status not in ("rejected", "failed")
        except (KeyError, ValueError, ExnessError) as exc:
            logger.warning("Scale-out of %s failed: %s", pos.id, exc)
            return False
        if ack.status in ("rejected", "failed"):
            logger.warning("Scale-out of %s rejected: %s", pos.id, ack.message or ack.status)
            return False
        return True

    async def _move(
        self,
        pos: TradingPosition,
        stop: str,
        quote: TickSnapshot,
        *,
        reason: str = "trailing_stop",
    ) -> bool:
        rt = self._rt
        held = None
        try:
            orders = await rt.active_adapter().list_orders()
            held = next(
                (o for o in orders if o.order_type == "sltp" and o.position_id == pos.id), None
            )
            if held is not None:
                decision, ack = await rt.modify_order_guarded(
                    held.id, TradingModifyOrderRequest(stopLoss=stop), reason=reason
                )
            else:
                decision, ack = await rt.place_order_guarded(
                    TradingPlaceOrderRequest(orderType="sltp", positionId=pos.id, stopLoss=stop),
                    reason=reason,
                )
        except db.Error as exc:
            # Position protection must continue even if PostgreSQL is temporarily down.
            logger.warning(
                "Trailing stop bypassing DB audit for %s while DB is down: %s", pos.id, exc
            )
            try:
                adapter = rt.active_adapter()
                cid = str(uuid.uuid4())
                if held is not None:
                    ack = await adapter.modify_order(
                        held.id, TradingModifyOrderRequest(stopLoss=stop), cid
                    )
                else:
                    ack = await adapter.place_order(
                        TradingPlaceOrderRequest(
                            orderType="sltp", positionId=pos.id, stopLoss=stop
                        ),
                        quote,
                        cid,
                    )
            except (KeyError, ValueError, ExnessError) as broker_exc:
                logger.warning("Trailing stop fallback for %s failed: %s", pos.id, broker_exc)
                return False
            return ack.status not in ("rejected", "failed")
        except (KeyError, ValueError, ExnessError) as exc:
            logger.warning("Trailing stop of %s not moved: %s", pos.id, exc)
            return False
        if ack is None or ack.status in ("rejected", "failed"):
            why = "; ".join(decision.reasons) or (ack.message if ack is not None else "")
            logger.warning("Trailing stop of %s not moved: %s", pos.id, why)
            return False
        return True

    # -- the account at Exness ------------------------------------------------------------------

    async def _cached(self, name: str, read: Any) -> dict[str, Any]:
        key = f"{self._rt._origin_account_key()}:{name}"
        held = self._info.get(key)
        if held is None or monotonic() - held[0] > INFO_CACHE_SECONDS:
            held = self._info[key] = (monotonic(), await read())
        return held[1]

    async def instrument_info(self, instrument: str) -> dict[str, Any]:
        """The broker's conditions of one instrument, as it sends them."""
        rest = self._real().rest
        canon = normalize_instrument(instrument)

        async def read() -> dict[str, Any]:
            spec = self._rt.broker_spec(canon)
            symbol = spec.instrument if spec else await rest.resolve_instrument(canon)
            _, raw = await rest.fetch_instrument_conditions(symbol)
            return raw

        raw = await self._cached(f"instrument:{canon}", read)
        keys = {
            "description": "description", "category": "category",
            "baseCurrency": "base_currency", "quoteCurrency": "quote_currency",
            "marginCurrency": "margin_currency", "pointDigits": "point_digits",
            "execMode": "exec_mode", "tradeMode": "trade_mode", "marginPercent": "margin_percent",
            "contractSize": "contract_size", "volumeMin": "volume_min", "volumeMax": "volume_max",
            "volumeStep": "volume_step", "swapLong": "swap_long", "swapShort": "swap_short",
            "swapMultipliers": "swap_multipliers", "orderTypes": "order_types",
            "sessions": "trade_sessions", "commission": "commission_settings",
        }  # fmt: skip
        return {
            "instrument": canon,
            "symbol": raw.get("instrument"),
            **{name: raw.get(field) for name, field in keys.items()},
            "higherMarginNow": self._rt.is_hmr_active(canon),
            "higherMarginPeriods": self._rt.hmr_periods(canon),
        }

    async def account_info(self) -> dict[str, Any]:
        """Account settings and API limits, as the broker sends them."""
        rest = self._real().rest
        raw = await self._cached("account", rest.get_account_details)
        nested = raw.get("settings")
        settings = nested if isinstance(nested, dict) else raw
        limits = await self._cached("limits", rest.fetch_limits)
        rest_limits = (limits.get("limits") or {}).get("rest") or {}
        stop_out = settings.get("stopout_level")
        if stop_out is None:
            stop_out = settings.get("stop_out_level")
        if stop_out is None:
            stop_out = raw.get("stop_out_level") or raw.get("stopout_level")
        margin_call = settings.get("margin_call_level")
        if margin_call is None:
            margin_call = raw.get("margin_call_level")
        return {
            "isDemo": raw.get("is_demo"),
            "accountType": raw.get("account_type"),
            "accountName": raw.get("account_name"),
            "createdAt": raw.get("create_date"),
            "currency": settings.get("currency") or raw.get("currency"),
            "leverage": settings.get("leverage") or raw.get("leverage"),
            "marginCallLevel": margin_call,
            "stopOutLevel": stop_out,
            "tradeMode": settings.get("trade_mode") or raw.get("trade_mode"),
            "accountStatus": settings.get("account_status") or raw.get("account_status"),
            "executionMode": settings.get("execution_mode") or raw.get("execution_mode"),
            "requestLimits": [
                {
                    "operation": m.get("api_operation_id"),
                    "limit": (m.get("rate_limit") or {}).get("limit"),
                    "windowSeconds": (m.get("rate_limit") or {}).get("window_seconds"),
                }
                for m in rest_limits.get("methods") or []
                if isinstance(m, dict)
            ],
        }

    async def set_leverage(self, leverage: int, key: str) -> dict[str, Any]:
        real = self._real()
        await real.rest.set_leverage(leverage, idempotency_key=key)
        return await self._settings_changed({"leverage": leverage})

    async def set_execution_type(self, kind: str, key: str) -> dict[str, Any]:
        real = self._real()
        await real.rest.set_execution_type(kind, idempotency_key=key)
        self._info = {k: v for k, v in self._info.items() if ":instrument:" not in k}
        out = await self._settings_changed({"executionType": kind})
        exec_mode = "instant" if str(kind).strip().upper() == "INSTANT" else "market"
        for canon, cached_spec in list(self._rt._symbol_specs.items()):
            self._rt._symbol_specs[canon] = dataclasses.replace(cached_spec, exec_mode=exec_mode)
        try:  # prices are sent or left out according to this
            active_spec = await real.rest.get_instrument_conditions(
                real.rest.instrument_spec.instrument
            )
            self._rt._symbol_specs[normalize_instrument(active_spec.instrument)] = active_spec
        except ExnessError as exc:
            logger.warning("Instrument conditions unread after the change: %s", exc)
        return out

    async def _settings_changed(self, change: dict[str, Any]) -> dict[str, Any]:
        real = self._real()
        self._rt.store.append_audit("trading.account.settings", change)
        self._info.pop(f"{self._rt._origin_account_key()}:account", None)
        real.invalidate_cache()
        return await self.account_info()

    async def deposit(self, amount: str, key: str) -> dict[str, Any]:
        """Fund a demo account. Exness credits it a little later."""
        real = self._real()
        if parse_decimal(amount, name="amount") <= ZERO:
            raise ValueError("Jumlah deposit harus lebih dari nol.")
        if (await self.account_info())["isDemo"] is not True:
            raise ValueError("Deposit dari aplikasi hanya untuk akun demo.")
        await real.rest.deposit_trial(amount, idempotency_key=key)
        self._rt.store.append_audit("trading.account.demo_deposit", {"amount": amount})
        real.invalidate_cache()
        return {"amount": amount, "status": "accepted", "at": datetime.now(UTC).isoformat()}
