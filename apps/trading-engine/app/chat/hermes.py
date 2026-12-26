"""Trading AI Live Chat streamer (Hermes Profile or SSH CLI via Gateway Bridge).

Shares the exact same context builder, action parser and action executor with AI Autopilot.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections.abc import AsyncIterator
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import httpx
from pydantic import BaseModel, ConfigDict, Field

from app.ai.client import AI_DISABLED, AIInvokeError
from app.domain import TickSnapshot, compute_true_breakeven, fmt_price, parse_decimal
from app.instruments import get_instrument_profile, normalize_instrument, pending_orders_allowed
from app.schemas.trading import (
    TradingAutopilotUpdateRequest,
    TradingModifyOrderRequest,
    TradingOpenPositionRequest,
    TradingPlaceOrderRequest,
)

if TYPE_CHECKING:
    from app.runtime import TradingRuntime

logger = logging.getLogger("nyxholm.trading.chat")

_TRADE_ACTION_FENCE_RE = re.compile(
    r"```(?:nyxholm-trade-action|trading-action)\s*(\{.*?\})\s*```",
    re.DOTALL | re.IGNORECASE,
)

_HERMES_ACTION_TAG_RE = re.compile(
    r"<nyxholm-action>\s*(\{.*?\})\s*</nyxholm-action>",
    re.DOTALL | re.IGNORECASE,
)

_BE_REASON_RE = re.compile(
    r"\b(?:be\+?|break[\s-]?(?:even|heaven)|impas|balik\s*modal)\b",
    re.IGNORECASE,
)

MAX_CHAT_ACTIONS_PER_TURN = 5


class TradingChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    message: str = Field(min_length=1, max_length=4000)
    history: list[dict[str, str]] = Field(default_factory=list, max_length=20)


def _sse_delta(text: str) -> str:
    return f"data: {json.dumps({'delta': text}, ensure_ascii=False)}\n\n"


def flatten_trade_action(obj: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize a raw action dict (fenced block, <nyxholm-action>, or Autopilot JSON)."""
    if not isinstance(obj, dict):
        return None
    act = str(obj.get("action") or "").strip().lower()
    if not act:
        return None
    merged: dict[str, Any] = {}
    if isinstance(obj.get("params"), dict):
        merged.update(obj["params"])
    if isinstance(merged.get("body"), dict):
        merged.update(merged["body"])
    if isinstance(obj.get("body"), dict):
        merged.update(obj["body"])
    for k, v in obj.items():
        if k not in ("params", "body", "module"):
            merged[k] = v
    if act == "api":
        method = str(merged.get("method") or "POST").strip().upper()
        path = str(merged.get("path") or "").strip()
        if method == "POST" and path.endswith("/positions"):
            act = "open_position"
        elif method == "POST" and "/positions/" in path and path.endswith("/close"):
            act = "close_position"
            parts = path.strip("/").split("/")
            if len(parts) >= 4 and "positionId" not in merged:
                merged["positionId"] = parts[-2]
        elif method == "POST" and path.endswith("/orders"):
            act = "place_order"
        elif method in ("PATCH", "PUT") and "/orders/" in path:
            act = "modify_sltp"
            parts = path.strip("/").split("/")
            if parts and "orderId" not in merged:
                merged["orderId"] = parts[-1]
        elif method == "DELETE" and "/orders/" in path:
            act = "cancel_order"
            parts = path.strip("/").split("/")
            if parts and "orderId" not in merged:
                merged["orderId"] = parts[-1]
        elif path.endswith("/autopilot/start"):
            act = "start_autopilot"
        elif path.endswith("/autopilot/stop"):
            act = "stop_autopilot"
        elif path.endswith("/autopilot/run-now"):
            act = "run_autopilot_now"
        elif path.endswith("/autopilot/config"):
            act = "update_autopilot"
    merged["action"] = act
    return merged


def extract_chat_trade_actions(text: str) -> list[dict[str, Any]]:
    """Extract ```nyxholm-trade-action``` blocks and <nyxholm-action> tags from AI output."""
    if not text:
        return []
    actions: list[dict[str, Any]] = []

    for match in _TRADE_ACTION_FENCE_RE.finditer(text):
        if len(actions) >= MAX_CHAT_ACTIONS_PER_TURN:
            break
        try:
            obj = json.loads(match.group(1))
        except Exception as exc:
            logger.debug("Ignored invalid nyxholm-trade-action JSON: %s", exc)
            continue
        if isinstance(obj, dict) and (norm := flatten_trade_action(obj)) is not None:
            actions.append(norm)

    for match in _HERMES_ACTION_TAG_RE.finditer(text):
        if len(actions) >= MAX_CHAT_ACTIONS_PER_TURN:
            break
        try:
            obj = json.loads(match.group(1))
        except Exception as exc:
            logger.debug("Ignored invalid nyxholm-action JSON: %s", exc)
            continue
        if not isinstance(obj, dict):
            continue
        if str(obj.get("module") or "trading").strip().lower() != "trading":
            continue
        if (norm := flatten_trade_action(obj)) is not None:
            actions.append(norm)

    return actions


def _str_or_none(value: Any) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    return s if s else None


class HermesTradingChat:
    """Streams contextual XAU/USD live chat responses via Gateway AI Bridge or Hermes."""

    def __init__(
        self,
        runtime: TradingRuntime,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._rt = runtime
        self._transport = transport

    async def build_live_context(self) -> dict[str, Any]:
        from app.bot.autopilot_context import build_context

        ap_state = self._rt.autopilot.get_state(log_limit=5)
        ctx = await build_context(
            self._rt,
            cfg=ap_state.config,
            tracks=self._rt.autopilot.position_tracks,
            phase=ap_state.phase,
            wind_down_reason=ap_state.wind_down_reason,
            effective_interval_seconds=ap_state.effective_interval_seconds,
            trigger_reason="live_chat",
        )
        ctx["autopilotState"] = ap_state.model_dump(mode="json", by_alias=True)
        return ctx

    def _build_user_turn_envelope(self, ctx: dict[str, Any], user_message: str) -> str:
        profile = get_instrument_profile(ctx.get("instrument"))
        qp = profile.quote_prefix
        ap = ctx.get("autopilotState") or {}
        acct = ctx.get("account") or {}
        quote = ctx.get("quote") or {}
        belt = ctx.get("safetyBelt") or {}
        ind = ctx.get("indicators") or {}
        open_positions = ctx.get("openPositions") or []
        pending_orders = ctx.get("pendingOrders") or []
        logs = ap.get("recentLogs") or []

        pos_lines = [
            f"   * `{p.get('id')}`: {str(p.get('side', '')).upper()} {p.get('volume')} lot "
            f"@ `{qp}{p.get('openPrice')}` -> `{qp}{p.get('currentPrice')}` | "
            f"Floating: `${p.get('floatingPnlUsd')}` (Peak `${p.get('peakProfitUsd')}`) | "
            f"SL: `{qp}{p.get('stopLoss') or 'NONE'}` "
            f"({p.get('slStatus')}, BE+ `{qp}{p.get('trueBreakevenPrice')}`) | "
            f"TP: `{qp}{p.get('takeProfit') or 'NONE'}`"
            for p in open_positions
        ]
        log_lines = [
            f"   * #{lg.get('cycleNumber')} ({lg.get('status')}): "
            f"{str(lg.get('analysis') or '').replace(chr(10), ' ')[:160]}"
            for lg in logs[:4]
        ]

        return (
            "<nyxholm-trading-desk-live>\n"
            f"Instrument: {profile.display_name} ({profile.symbol}) | "
            f"Mode: {ctx.get('mode')} | Autopilot phase: {ap.get('phase')} "
            f"(enabled={ap.get('config', {}).get('enabled')}, "
            f"windDownReason={ap.get('windDownReason')}) | "
            f"MarketStatus={((ctx.get('marketHours') or {}).get('status') or 'open')} | "
            f"Session: {ctx.get('marketSession')}\n"
            f"Account ({acct.get('currency')}): Balance {acct.get('balance')} | "
            f"Equity {acct.get('equity')} | "
            f"FreeMargin {acct.get('freeMargin')} {acct.get('currency')} | "
            f"Floating {acct.get('floatingPnl')} {acct.get('currency')} | "
            f"DailyLoss ${belt.get('dailyLossSoFarUsd')}/${belt.get('maxDailyLossUsd')}\n"
            f"Quote: Bid {qp}{quote.get('bid')} / Ask {qp}{quote.get('ask')} | "
            f"Spread {qp}{quote.get('spreadPrice') or quote.get('spreadUsd')} "
            f"(cost ${quote.get('spreadCostUsd') or '0.00'} at "
            f"{quote.get('spreadCostLot') or profile.volume_min} lot) | "
            f"Stale={quote.get('isStale')}\n"
            f"Indicators M1={ind.get('M1', {}).get('trendBias')}, "
            f"M5={ind.get('M5', {}).get('trendBias')}, "
            f"M15={ind.get('M15', {}).get('trendBias')}, "
            f"H1={ind.get('H1', {}).get('trendBias')}\n"
            f"Open Positions ({len(open_positions)}):\n"
            + ("\n".join(pos_lines) if pos_lines else "   Tidak ada.")
            + f"\nPending Orders ({len(pending_orders)}): "
            + (json.dumps(pending_orders, ensure_ascii=False) if pending_orders else "Tidak ada")
            + "\nRecent Autopilot Logs:\n"
            + ("\n".join(log_lines) if log_lines else "   Belum ada siklus.")
            + "\n</nyxholm-trading-desk-live>\n\n"
            f"Pesan Pengguna:\n{user_message}"
        )

    def _build_system_prompt(self, ctx: dict[str, Any]) -> str:
        profile = get_instrument_profile(ctx.get("instrument"))
        display = profile.display_name
        ctx_tag = f"LIVE_{profile.symbol}_CONTEXT"
        min_lot = str(profile.volume_min)
        belt = ctx.get("safetyBelt") or {}
        ap_cfg = self._rt.store.get_autopilot_config()
        allow_pending = bool(
            ap_cfg.allow_pending_orders
            and pending_orders_allowed(profile.symbol, belt.get("allowPendingOrders", False))
        )
        price_unit_note = (
            f"Express {display} prices and distances in USD and account amounts "
            "in the account currency."
            if profile.quote_prefix == "$"
            else (
                f"Express {display} prices with {profile.point_digits} decimals "
                "and account amounts in the account currency."
            )
        )
        pending_line = (
            '   - `place_order`: `{"action":"place_order","orderType":"limit|stop",'
            f'"side":"buy|sell","volume":"{min_lot}","price":"...","stopLoss":"...","takeProfit":"..."}}`\n'
            if allow_pending
            else (
                "   - Pending orders (`place_order` limit/stop) are DISABLED for this instrument; "
                "use market `open_position` only.\n"
            )
        )
        return (
            f"You are Nyxholm's {display} Trading Copilot connected directly to the live "
            "Trading Engine and the single Always-On AI Autopilot.\n"
            "RULES:\n"
            "1. Answer in clear, friendly, easy-to-understand Bahasa Indonesia (unless the user "
            "writes in English) so even a beginner can follow effortlessly. When mentioning "
            "trading terms (e.g. support, resistance, SL, TP, BE+, EMA20), phrase them naturally "
            "in plain language (e.g. batas bawah/support, batas rugi/SL, target untung/TP). "
            f"{price_unit_note} "
            "Omit account type and trading mode from written replies and receipts.\n"
            "   RESPONSE FORMAT (MANDATORY for market/analysis/trading replies: separate every "
            "section with a Markdown horizontal divider `---`):\n"
            "   **Kondisi Pasar:**\n"
            "   <ringkasan singkat kondisi harga, arah tren, sesi, dan spread>\n\n"
            "   ---\n\n"
            "   **Analisa:**\n"
            "   <alasan teknikal/struktur M5/M15/H1/H4, pola candle, FVG/level kunci singkat>\n\n"
            "   ---\n\n"
            "   **Planning:**\n"
            "   - **Buy jika** <kondisi/level pemicu BUY yang jelas>\n"
            "   - **Sell jika** <kondisi/level pemicu SELL yang jelas>\n\n"
            "   ---\n\n"
            "   **STATUS:** <status posisi/pending & keputusan: WAIT / BUY / SELL / HOLD>\n"
            f"2. Use ONLY verified telemetry from {ctx_tag}. Never invent prices or run "
            "shell commands.\n"
            "3. Safety belt enforced by the engine: mandatory Stop Loss (SL may be moved to BE+ / "
            "SL+ / tightened, NEVER removed), TP may be raised or removed (`remove_tp`), "
            "maxLotPerOrder, maxOpenPositions, maxDailyLossUsd, non-stale quote, free margin. "
            "BREAK-EVEN RULE: use at least `trueBreakevenPrice` (BE+) to cover estimated fees "
            "and allow for stop slippage.\n"
            "4. DIRECT EXECUTION: when the user instructs or authorizes an action, emit fenced "
            "```nyxholm-trade-action``` JSON blocks (executed immediately via the safety belt):\n"
            f'   - `open_position`: `{{"action":"open_position","side":"buy|sell",'
            f'"volume":"{min_lot}",'
            '"stopLoss":"...","takeProfit":"...","comment":"AI Chat"}`\n'
            '   - `modify_sltp`: `{"action":"modify_sltp","positionId":"<id>",'
            '"stopLoss":"...","takeProfit":"..."}` (or `orderId`)\n'
            '   - `remove_tp`: `{"action":"remove_tp","positionId":"<id>","reason":"..."}`\n'
            '   - `close_position`: `{"action":"close_position","positionId":"<id or all>",'
            '"volume":"optional partial"}`\n'
            f"{pending_line}"
            '   - `cancel_order`: `{"action":"cancel_order","orderId":"<id>"}`\n'
            "   - `start_autopilot` / `stop_autopilot` / `update_autopilot` / `run_autopilot_now`\n"
            '   - `kill_switch`: `{"action":"kill_switch","reason":"..."}`\n'
            "   Do not emit action blocks for read-only questions.\n\n"
            f"{ctx_tag}:\n{json.dumps(ctx, ensure_ascii=False)}"
        )

    async def _run_single_trade_action(
        self,
        raw: dict[str, Any],
        *,
        decision_quote: TickSnapshot | None = None,
    ) -> str:
        act = str(raw.get("action") or "").strip().lower()
        rt = self._rt
        profile = get_instrument_profile(rt.market_data.instrument)
        cid = f"ai-{uuid.uuid4().hex[:12]}"
        reason_note = _str_or_none(raw.get("reason")) or act

        if act in ("open_position", "trading_open_position"):
            side = str(raw.get("side") or "").strip().lower()
            vol = _str_or_none(raw.get("volume") or raw.get("lot"))
            sl = _str_or_none(raw.get("stopLoss") or raw.get("stop_loss"))
            tp = _str_or_none(raw.get("takeProfit") or raw.get("take_profit"))
            comment = _str_or_none(raw.get("comment")) or "AI Agent"
            if side not in ("buy", "sell") or not vol:
                return (
                    "- ⚠️ **open_position gagal:** `side` (`buy`/`sell`) dan `volume` wajib diisi."
                )
            if not sl:
                return (
                    f"- ⚠️ **Eksekusi {side.upper()} {vol} lot diblokir Safety Belt:** "
                    "STOP_LOSS_REQUIRED (Stop Loss wajib diisi)."
                )
            req = TradingOpenPositionRequest(
                instrument=rt.market_data.instrument,
                side=side,  # type: ignore[arg-type]
                volume=vol,
                stopLoss=sl,
                takeProfit=tp,
                comment=comment[:64],
            )
            expected_entry: str | None = None
            max_drift: Decimal | None = None
            if decision_quote is not None:
                exp_px = decision_quote.ask if side == "buy" else decision_quote.bid
                expected_entry = fmt_price(exp_px, decision_quote.point_digits)
                max_drift = profile.armed_max_chase
            decision, ack = await rt.open_position_guarded(
                req,
                source="ai_agent",
                client_request_id=cid,
                expected_entry_price=expected_entry,
                max_drift_usd=max_drift,
                reason=reason_note,
            )
            if not decision.allowed or ack is None:
                has_drift = any(
                    r.startswith("ENTRY_PRICE_DRIFT_EXCEEDED") for r in decision.reasons
                )
                drift_only = (
                    has_drift
                    and all(
                        r.startswith(
                            (
                                "ENTRY_PRICE_DRIFT_EXCEEDED",
                                "ENTRY_STOP_RISK_EXCEEDS_PER_TRADE_CAP",
                                "ENTRY_STOP_RISK_EXCEEDS_BUDGET",
                                "INVALID_TAKE_PROFIT",
                                "INSUFFICIENT_RISK_REWARD_RATIO",
                            )
                        )
                        for r in decision.reasons
                    )
                    and expected_entry is not None
                    and decision_quote is not None
                )
                if drift_only:
                    ap_cfg = rt.store.get_autopilot_config()
                    inst_limits = rt.store.get_risk_limits(instrument=rt.market_data.instrument)
                    live_q = rt.market_data.latest_tick
                    if (
                        ap_cfg.allow_pending_orders
                        and pending_orders_allowed(
                            rt.market_data.instrument, inst_limits.allow_pending_orders
                        )
                        and live_q is not None
                    ):
                        exp_p = parse_decimal(expected_entry, name="expectedEntryPrice")
                        live_p = live_q.ask if side == "buy" else live_q.bid
                        adverse = (live_p - exp_p) if side == "buy" else (exp_p - live_p)
                        # Only convert to limit if price ran away modestly
                        if Decimal("0") < adverse <= profile.auto_limit_risk_cap:
                            limit_req = TradingPlaceOrderRequest(
                                instrument=rt.market_data.instrument,
                                side=side,  # type: ignore[arg-type]
                                orderType="limit",
                                volume=vol,
                                price=expected_entry,
                                stopLoss=sl,
                                takeProfit=tp,
                                comment=f"{comment[:36]} [AutoLimit]",
                            )
                            adverse_fmt = profile.format_quote_amount(adverse)
                            lim_reason = (
                                f"Auto Limit Fallback (drift +{adverse_fmt}): {reason_note}"
                            )
                            lim_dec, lim_ack = await rt.place_order_guarded(
                                limit_req,
                                source="ai_agent",
                                client_request_id=f"{cid}-lim",
                                reason=lim_reason,
                            )
                            if lim_dec.allowed and lim_ack is not None:
                                return (
                                    f"- ✅ **Auto Limit Fallback:** Harga lari `{adverse_fmt}` "
                                    f"saat AI analisa, dikonversi otomatis ke "
                                    f"**{side.upper()} LIMIT {vol} lot** di `{expected_entry}` "
                                    f"| SL: `{sl}` | TP: `{tp or '-'}` "
                                    f"| Order: `{lim_ack.order_id or lim_ack.operation_id}`"
                                )
                reasons = ", ".join(decision.reasons) or "Safety Belt"
                return f"- ⚠️ **Eksekusi {side.upper()} {vol} lot diblokir:** {reasons}"
            return (
                f"- ✅ **Eksekusi Berhasil:** **{side.upper()} {vol} lot** "
                f"{rt.market_data.instrument} | SL: `{sl}` | TP: `{tp or '-'}` "
                f"| Position: `{ack.position_id or ack.operation_id}` (`{ack.status}`)"
            )

        if act in ("close_position", "trading_close_position"):
            pos_id = _str_or_none(raw.get("positionId") or raw.get("position_id") or raw.get("id"))
            vol_str = _str_or_none(raw.get("volume") or raw.get("lot"))
            quote = rt.market_data.latest_tick
            if quote is None:
                return (
                    f"- ⚠️ **close_position gagal:** Harga live {profile.display_name} "
                    "belum tersedia."
                )
            if not pos_id:
                return "- ⚠️ **close_position gagal:** `positionId` wajib diisi."
            if pos_id.lower() == "all":
                positions = await rt.active_adapter().list_positions(quote)
                if not positions:
                    return "- ℹ️ Tidak ada posisi terbuka yang perlu ditutup."
                closed_ids: list[str] = []
                for pos in positions:
                    await rt.close_position_guarded(
                        pos.id,
                        volume=None,
                        quote=quote,
                        source="ai_agent",
                        client_request_id=f"{cid}-{pos.id[:6]}",
                        reason=reason_note,
                    )
                    closed_ids.append(pos.id)
                return (
                    f"- ✅ **Semua Posisi Ditutup ({len(closed_ids)}):** `{', '.join(closed_ids)}`"
                )
            vol_dec = parse_decimal(vol_str, name="volume") if vol_str else None
            ack = await rt.close_position_guarded(
                pos_id,
                volume=vol_dec,
                quote=quote,
                source="ai_agent",
                client_request_id=cid,
                reason=reason_note,
            )
            return (
                f"- ✅ **Posisi Ditutup:** `{pos_id}` "
                f"{f'(partial {vol_str} lot) ' if vol_str else ''}(`{ack.status}`)"
            )

        if act in ("place_order", "trading_place_order"):
            otype = str(raw.get("orderType") or raw.get("order_type") or "limit").strip().lower()
            if otype not in ("limit", "stop", "sltp"):
                return f"- ⚠️ **place_order gagal:** `orderType` tidak valid (`{otype}`)."
            side_raw = _str_or_none(raw.get("side"))
            side_val = side_raw.lower() if side_raw else None
            vol = _str_or_none(raw.get("volume") or raw.get("lot"))
            price = _str_or_none(raw.get("price"))
            sl = _str_or_none(raw.get("stopLoss") or raw.get("stop_loss"))
            tp = _str_or_none(raw.get("takeProfit") or raw.get("take_profit"))
            pid = _str_or_none(raw.get("positionId") or raw.get("position_id"))
            req = TradingPlaceOrderRequest(
                instrument=rt.market_data.instrument,
                orderType=otype,  # type: ignore[arg-type]
                side=side_val,  # type: ignore[arg-type]
                volume=vol,
                price=price,
                stopLoss=sl,
                takeProfit=tp,
                positionId=pid,
            )
            decision, ack = await rt.place_order_guarded(
                req, source="ai_agent", client_request_id=cid, reason=reason_note
            )
            if not decision.allowed or ack is None:
                reasons = ", ".join(decision.reasons) or "Safety Belt"
                return f"- ⚠️ **Order {otype.upper()} diblokir:** {reasons}"
            return (
                f"- ✅ **Order {otype.upper()} Dipasang:** "
                f"{(side_val or '').upper()} {vol or ''} @ `{price or '-'}` | "
                f"SL: `{sl or '-'}` | TP: `{tp or '-'}` | ID: `{ack.order_id or ack.operation_id}`"
            )

        if act in ("remove_tp", "trading_remove_tp"):
            pos_id = _str_or_none(raw.get("positionId") or raw.get("position_id") or raw.get("id"))
            ord_id = _str_or_none(raw.get("orderId") or raw.get("order_id"))
            if not ord_id and pos_id:
                positions = await rt.active_adapter().list_positions(rt.market_data.latest_tick)
                target_pos = next((p for p in positions if p.id == pos_id), None)
                if target_pos is None:
                    return f"- ⚠️ **remove_tp gagal:** Posisi `{pos_id}` tidak ditemukan."
                ord_id = target_pos.sltp_order_id
            if not ord_id:
                return (
                    f"- ⚠️ **remove_tp gagal:** Posisi `{pos_id or '-'}` belum memiliki order SL/TP."
                )
            # Passing takeProfit=None explicitly marks take_profit in model_fields_set -> clears TP.
            mod_req = TradingModifyOrderRequest(takeProfit=None)
            decision, ack = await rt.modify_order_guarded(
                ord_id, mod_req, source="ai_agent", client_request_id=cid, reason=reason_note
            )
            if not decision.allowed or ack is None:
                reasons = ", ".join(decision.reasons) or "Safety Belt"
                return f"- ⚠️ **Cabut TP diblokir:** {reasons}"
            if pos_id:
                rt.autopilot.record_position_sltp_change(
                    pos_id, stop_loss=None, take_profit="REMOVED", reason=reason_note
                )
            return (
                f"- ✅ **TP Dicabut:** Order `{ord_id}` "
                "(profit dibiarkan berjalan dengan SL)."
            )

        if act in ("modify_sltp", "trading_modify_sltp", "modify_order"):
            pos_id = _str_or_none(raw.get("positionId") or raw.get("position_id"))
            ord_id = _str_or_none(raw.get("orderId") or raw.get("order_id") or raw.get("id"))
            sl = _str_or_none(raw.get("stopLoss") or raw.get("stop_loss"))
            raw_tp_val = raw["takeProfit"] if "takeProfit" in raw else raw.get("take_profit")
            tp_explicit_clear = isinstance(raw_tp_val, str) and raw_tp_val.strip() == ""
            tp = _str_or_none(raw_tp_val)
            price = _str_or_none(raw.get("price"))

            quote = rt.market_data.latest_tick
            target_pos = None
            if pos_id or ord_id:
                positions = await rt.active_adapter().list_positions(quote)
                if pos_id:
                    target_pos = next((p for p in positions if p.id == pos_id), None)
                    if target_pos is None and not ord_id:
                        return f"- ⚠️ **modify_sltp gagal:** Posisi `{pos_id}` tidak ditemukan."
                    if target_pos is not None and not ord_id:
                        ord_id = target_pos.sltp_order_id
                elif ord_id:
                    target_pos = next((p for p in positions if p.sltp_order_id == ord_id), None)
                    if target_pos is not None:
                        pos_id = target_pos.id

            # Programmatic BE+ fee-buffer safety net: if AI tries to set Break-Even SL
            # literally at (or too close to) openPrice, bump it to trueBreakevenPrice
            # when live price has enough clearance so hitting BE covers platform fees.
            be_auto_note = ""
            rate = rt.account_rate() if target_pos is not None else None
            if (
                sl is not None
                and target_pos is not None
                and quote is not None
                and rate is not None
                and normalize_instrument(target_pos.instrument)
                == normalize_instrument(quote.instrument)
            ):
                try:
                    sl_dec = parse_decimal(sl, name="stopLoss")
                    open_p = parse_decimal(target_pos.open_price)
                    vol = parse_decimal(target_pos.volume)
                    comm = parse_decimal(getattr(target_pos, "commission", "0") or "0") / rate
                    swap = parse_decimal(getattr(target_pos, "swap", "0") or "0") / rate
                    true_be, fee_buf = compute_true_breakeven(
                        side=target_pos.side,
                        open_price=open_p,
                        volume=vol,
                        spread_usd=quote.spread_usd,
                        commission_usd=comm,
                        swap_usd=swap,
                        contract_size=rt.contract_size(),
                        point_digits=quote.point_digits,
                        account_type=rt.active_account_type(),
                        instrument=target_pos.instrument,
                    )
                    pos_profile = get_instrument_profile(quote.instrument)
                    min_clearance = max(
                        pos_profile.min_sl_floor,
                        quote.spread_usd + pos_profile.fib_unit * Decimal("0.08"),
                    )
                    be_allow = pos_profile.be_adverse_fill_allowance
                    reason_is_be = bool(_BE_REASON_RE.search(reason_note))
                    if target_pos.side == "buy":
                        near_entry = (open_p - be_allow) <= sl_dec < true_be
                        wants_be = near_entry or (reason_is_be and sl_dec < true_be)
                        can_bump = (quote.bid - true_be) >= min_clearance
                    else:
                        near_entry = true_be < sl_dec <= (open_p + be_allow)
                        wants_be = near_entry or (reason_is_be and sl_dec > true_be)
                        can_bump = (true_be - quote.ask) >= min_clearance

                    if wants_be and not can_bump:
                        return (
                            "- ⚠️ **modify_sltp ditunda:** Jarak harga ke SL BE+ "
                            f"`{fmt_price(true_be, quote.point_digits)}` belum cukup."
                        )
                    if wants_be:
                        orig_sl = sl
                        sl = fmt_price(true_be, quote.point_digits)
                        be_auto_note = f" [auto BE+ fee buffer: {orig_sl} → {sl}]"
                        reason_note = (
                            f"{reason_note} (BE+ buffer fee ~${fee_buf:.2f})"
                            if reason_note and reason_note != act
                            else f"Break-Even+ (buffer fee ~${fee_buf:.2f})"
                        )
                except ValueError:
                    pass

            if ord_id:
                patch_fields: dict[str, Any] = {}
                if price is not None:
                    patch_fields["price"] = price
                if sl is not None:
                    patch_fields["stopLoss"] = sl
                if tp is not None:
                    patch_fields["takeProfit"] = tp
                elif tp_explicit_clear:
                    patch_fields["takeProfit"] = None
                mod_req = TradingModifyOrderRequest.model_validate(patch_fields)
                decision, ack = await rt.modify_order_guarded(
                    ord_id, mod_req, source="ai_agent", client_request_id=cid, reason=reason_note
                )
                if not decision.allowed or ack is None:
                    reasons = ", ".join(decision.reasons) or "Safety Belt"
                    return f"- ⚠️ **Update SL/TP diblokir:** {reasons}"
                if pos_id:
                    rt.autopilot.record_position_sltp_change(
                        pos_id,
                        stop_loss=sl,
                        take_profit=("REMOVED" if tp_explicit_clear else tp),
                        reason=reason_note,
                    )
                return (
                    f"- ✅ **SL/TP Diperbarui:** Order `{ord_id}` | "
                    f"SL: `{sl or '(tetap)'}` | "
                    f"TP: `{tp or ('REMOVED' if tp_explicit_clear else '(tetap)')}`{be_auto_note}"
                )

            if pos_id:
                preserved_sl = (
                    sl
                    if sl is not None
                    else (target_pos.stop_loss if target_pos is not None else None)
                )
                preserved_tp = (
                    tp
                    if (tp is not None or tp_explicit_clear)
                    else (target_pos.take_profit if target_pos is not None else None)
                )
                sltp_req = TradingPlaceOrderRequest(
                    instrument=rt.market_data.instrument,
                    orderType="sltp",
                    positionId=pos_id,
                    stopLoss=preserved_sl,
                    takeProfit=preserved_tp,
                )
                decision, ack = await rt.place_order_guarded(
                    sltp_req, source="ai_agent", client_request_id=cid, reason=reason_note
                )
                if not decision.allowed or ack is None:
                    reasons = ", ".join(decision.reasons) or "Safety Belt"
                    return f"- ⚠️ **Pasang SL/TP diblokir:** {reasons}"
                rt.autopilot.record_position_sltp_change(
                    pos_id,
                    stop_loss=preserved_sl,
                    take_profit=("REMOVED" if tp_explicit_clear else preserved_tp),
                    reason=reason_note,
                )
                return (
                    f"- ✅ **SL/TP Dipasang:** Posisi `{pos_id}` | "
                    f"SL: `{preserved_sl or '-'}` | TP: `{preserved_tp or '-'}`{be_auto_note}"
                )
            return "- ⚠️ **modify_sltp gagal:** Sertakan `positionId` atau `orderId`."

        if act in ("cancel_order", "trading_cancel_order"):
            ord_id = _str_or_none(raw.get("orderId") or raw.get("order_id") or raw.get("id"))
            if not ord_id:
                return "- ⚠️ **cancel_order gagal:** `orderId` wajib diisi."
            decision, ack = await rt.cancel_order_guarded(
                ord_id, source="ai_agent", client_request_id=cid, reason=reason_note
            )
            if not decision.allowed or ack is None:
                reasons = ", ".join(decision.reasons) or "Safety Belt"
                return f"- ⚠️ **Batal order diblokir:** {reasons}"
            return f"- ✅ **Order Dibatalkan:** `{ord_id}`"

        if act == "kill_switch":
            reason = _str_or_none(raw.get("reason")) or "ai_agent_kill_switch"
            res = await rt.trigger_kill_switch(by="ai_agent", reason=reason)
            return (
                f"- 🛑 **Kill Switch Aktif:** {res.closed_positions} posisi ditutup, "
                f"{res.cancelled_orders} order dibatalkan."
            )

        if act in (
            "start_autopilot",
            "stop_autopilot",
            "update_autopilot",
            "run_autopilot_now",
            "trading_autopilot_control",
        ):
            sub = act
            if act == "trading_autopilot_control":
                sub = str(raw.get("command") or raw.get("mode") or "start").strip().lower()
                if sub in ("start", "stop"):
                    sub = f"{sub}_autopilot"
                elif sub in ("run", "run_now"):
                    sub = "run_autopilot_now"
                elif sub == "update":
                    sub = "update_autopilot"

            if sub == "stop_autopilot":
                ap = await rt.autopilot.stop(reason="ai_agent_stop")
                return (
                    f"- ✅ **AI Autopilot Dimatikan:** phase=`{ap.phase}`, "
                    f"enabled=`{ap.config.enabled}`"
                )

            if sub == "run_autopilot_now":
                log = await rt.autopilot.run_cycle_once(force=True)
                if log is None:
                    return "- ⚠️ **AI Autopilot siklus dilewati** (Kill Switch aktif)."
                return (
                    f"- ✅ **Siklus AI Autopilot #{log.cycle_number} Selesai:** "
                    f"status=`{log.status}`, aksi={len(log.actions)} | {log.analysis[:160]}"
                )

            patch_fields = {
                key: raw[key]
                for key in (
                    "intervalSeconds",
                    "activePositionIntervalSeconds",
                    "alignToCandleClose",
                    "fastProfitGuard",
                    "autoExecutePlans",
                    "allowOpenPosition",
                    "allowModifySltp",
                    "allowClosePosition",
                    "allowPendingOrders",
                    "strategyPrompt",
                    "scheduleEnabled",
                    "scheduleStartTime",
                    "scheduleEndTime",
                    "scheduleDays",
                    "scheduleTimezone",
                    "clearHalt",
                )
                if key in raw and raw[key] is not None
            }
            ap_req = TradingAutopilotUpdateRequest.model_validate(patch_fields)
            if sub == "start_autopilot":
                ap = await rt.autopilot.start(ap_req)
                return (
                    f"- ✅ **AI Autopilot (Always-On) Diaktifkan:** "
                    f"phase=`{ap.phase}`, interval=`{ap.config.interval_seconds}s`"
                )
            ap = await rt.autopilot.update_config(ap_req)
            return (
                f"- ✅ **Konfigurasi AI Autopilot Diperbarui:** "
                f"phase=`{ap.phase}`, interval=`{ap.config.interval_seconds}s`"
            )

        return f"- ⚠️ Aksi tidak dikenal: `{act}`"

    async def _maybe_execute_chat_actions(
        self,
        full_text: str,
        *,
        decision_quote: TickSnapshot | None = None,
    ) -> str | None:
        actions = extract_chat_trade_actions(full_text)
        if not actions:
            return None
        receipts: list[str] = []
        for raw in actions:
            try:
                line = await self._run_single_trade_action(raw, decision_quote=decision_quote)
            except Exception as exc:
                logger.warning("AI chat trade action %s failed: %s", raw.get("action"), exc)
                line = f"- ⚠️ **Gagal menjalankan `{raw.get('action')}`:** {exc}"
            receipts.append(line)

        try:
            quote = self._rt.market_data.latest_tick
            acct = await self._rt.active_adapter().get_account(quote)
            await self._rt.broadcast_ws_event(
                {
                    "type": "status",
                    "status": self._rt.get_status().model_dump(mode="json", by_alias=True),
                    "account": acct.model_dump(mode="json", by_alias=True),
                }
            )
        except Exception as exc:
            logger.debug("Post-action WS broadcast skipped: %s", exc)
        return "\n\n---\n### Hasil Eksekusi Trading Engine\n" + "\n".join(receipts)

    async def stream_reply(
        self,
        req: TradingChatRequest,
    ) -> AsyncIterator[str]:
        if not self._rt.settings.ai_enabled:
            raise AIInvokeError(AI_DISABLED, category="ai_disabled")
        decision_quote = self._rt.market_data.latest_tick
        ctx = await self.build_live_context()
        system_prompt = self._build_system_prompt(ctx)
        enriched_user_message = self._build_user_turn_envelope(ctx, req.message)

        turn_messages: list[dict[str, str]] = []
        for turn in req.history[-10:]:
            role = turn.get("role")
            content = turn.get("content")
            if role in {"user", "assistant"} and isinstance(content, str) and content.strip():
                turn_messages.append({"role": role, "content": content[:2000]})
        turn_messages.append({"role": "user", "content": enriched_user_message})

        bridge_url = self._rt.settings.gateway_ai_bridge_url
        if bridge_url:
            timeout = httpx.Timeout(connect=10.0, read=200.0, write=15.0, pool=10.0)
            bridge_kwargs: dict[str, Any] = {"timeout": timeout, "trust_env": False}
            if self._transport is not None:
                bridge_kwargs["transport"] = self._transport
            try:
                async with (
                    httpx.AsyncClient(**bridge_kwargs) as client,
                    client.stream(
                        "POST",
                        f"{bridge_url}/internal/trading/ai/chat/stream",
                        headers={"Content-Type": "application/json", "Accept": "text/event-stream"},
                        json={"systemPrompt": system_prompt, "messages": turn_messages},
                    ) as resp,
                ):
                    if resp.status_code == 200:
                        chunks: list[str] = []
                        async for raw_line in resp.aiter_lines():
                            line = raw_line.strip()
                            if not line or not line.startswith("data:"):
                                continue
                            payload = line[5:].strip()
                            if payload == "[DONE]":
                                break
                            try:
                                parsed = json.loads(payload)
                                delta = parsed.get("delta") or ""
                                if isinstance(delta, str) and delta:
                                    chunks.append(delta)
                                    yield _sse_delta(delta)
                            except (ValueError, TypeError, AttributeError, IndexError, KeyError):
                                continue
                        exec_note = await self._maybe_execute_chat_actions(
                            "".join(chunks),
                                            decision_quote=decision_quote,
                        )
                        if exec_note:
                            yield _sse_delta(exec_note)
                        yield "data: [DONE]\n\n"
                        return
                    if resp.status_code != 204:
                        err_body = (await resp.aread()).decode("utf-8", errors="ignore").strip()
                        yield _sse_delta(
                            f"⚠️ **AI Engine (CLI / Hermes) gagal merespons "
                            f"(HTTP {resp.status_code}):** "
                            f"{err_body or 'Periksa konfigurasi AI Engine di panel Trading.'}"
                        )
                        yield "data: [DONE]\n\n"
                        return
            except httpx.TimeoutException as exc:
                logger.warning("Gateway AI bridge stream timed out: %s", exc)
                yield _sse_delta(
                    "⚠️ **AI Engine (CLI / Hermes) timeout:** Permintaan melebihi batas waktu. "
                    "Periksa koneksi SSH CLI / model Hermes di panel AI Engine lalu coba lagi."
                )
                yield "data: [DONE]\n\n"
                return
            except Exception as exc:
                logger.warning("Gateway AI bridge stream failed: %s", exc)
                yield _sse_delta(
                    f"⚠️ **Gagal terhubung ke AI Engine (CLI / Hermes):** "
                    f"{exc or type(exc).__name__}. "
                    "Periksa status Gateway AI Bridge / SSH CLI di panel AI Engine."
                )
                yield "data: [DONE]\n\n"
                return

        base_url = self._rt.settings.hermes_base_url
        if not base_url:
            quote = ctx["quote"]
            acct = ctx["account"]
            ap = ctx["autopilotState"]
            price_line = (
                f"Bid {quote['bid']} / Ask {quote['ask']} "
                f"(Spread ${quote.get('spreadUsd', '0.00')})"
                if quote
                else "Quote belum tersedia"
            )
            summary = (
                f"[AI Engine belum dikonfigurasi, ringkasan live {ctx['instrument']}]\n"
                f"- Autopilot: {ap['phase']}\n"
                f"- Harga: {price_line}\n"
                f"- Balance: {acct['balance']} {acct['currency']} | "
                f"Equity: {acct['equity']} {acct['currency']} | "
                f"Posisi Aktif: {len(ctx['openPositions'])}\n"
                "Pilih Profil Hermes atau Mode CLI (SSH) di panel AI Engine."
            )
            yield _sse_delta(summary)
            yield "data: [DONE]\n\n"
            return

        messages = [{"role": "system", "content": system_prompt}, *turn_messages]
        headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
        if self._rt.settings.hermes_api_key:
            headers["Authorization"] = f"Bearer {self._rt.settings.hermes_api_key}"
        client_kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(connect=10.0, read=120.0, write=15.0, pool=10.0)
        }
        if self._transport is not None:
            client_kwargs["transport"] = self._transport
        elif self._rt.settings.egress_proxy_url:
            client_kwargs["proxy"] = self._rt.settings.egress_proxy_url

        chunks = []
        try:
            async with (
                httpx.AsyncClient(**client_kwargs) as client,
                client.stream(
                    "POST",
                    f"{base_url}/chat/completions",
                    headers=headers,
                    json={
                        "model": self._rt.settings.hermes_model,
                        "stream": True,
                        "messages": messages,
                    },
                ) as resp,
            ):
                if resp.status_code >= 400:
                    yield _sse_delta(f"Hermes Agent menolak permintaan (HTTP {resp.status_code}).")
                    yield "data: [DONE]\n\n"
                    return
                async for raw_line in resp.aiter_lines():
                    line = raw_line.strip()
                    if not line or not line.startswith("data:"):
                        continue
                    payload = line[5:].strip()
                    if payload == "[DONE]":
                        break
                    try:
                        parsed = json.loads(payload)
                        delta = (
                            parsed.get("choices", [{}])[0].get("delta", {}).get("content")
                            or parsed.get("delta")
                            or ""
                        )
                        if isinstance(delta, str) and delta:
                            chunks.append(delta)
                            yield _sse_delta(delta)
                    except (ValueError, TypeError, AttributeError, IndexError, KeyError):
                        continue
        except Exception as exc:
            logger.warning("Hermes live chat stream error: %s", exc)
            yield _sse_delta(f"Koneksi stream ke Hermes Agent terganggu: {exc}")

        exec_note = await self._maybe_execute_chat_actions(
            "".join(chunks),
            decision_quote=decision_quote,
        )
        if exec_note:
            yield _sse_delta(exec_note)
        yield "data: [DONE]\n\n"
