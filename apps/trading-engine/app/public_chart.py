"""Public chart projection of confirmed AI trading activity."""

from __future__ import annotations

import json
import logging
import math
import re
import secrets
import unicodedata
from collections.abc import Mapping, Sequence
from contextvars import ContextVar
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic.alias_generators import to_camel

from app import db
from app.domain import utc_now
from app.instruments import (
    broker_symbol_variants,
    get_instrument_profile,
    is_supported_instrument,
    normalize_instrument,
)
from app.schemas.trading import TradingSide

if TYPE_CHECKING:
    from app.ledger.store import TradingStore
    from app.schemas.trading import TradingPosition

logger = logging.getLogger(__name__)
active_cycle_log_id: ContextVar[str | None] = ContextVar("active_cycle_log_id", default=None)
AI_SOURCES = {"ai_agent", "autopilot"}

ChartActionKind = Literal["open", "close", "sl", "tp", "break_even", "sl_plus", "remove_tp"]
OrderActionKind = Literal["order_placed", "order_modified", "order_cancelled"]
ORDER_ACTIONS = {"order_placed", "order_modified", "order_cancelled"}


class PublicChartMarker(BaseModel):
    time: int
    kind: ChartActionKind
    side: TradingSide


class PublicChartPosition(BaseModel):
    side: TradingSide
    entry_price: float = Field(serialization_alias="entryPrice")
    stop_loss: float | None = Field(serialization_alias="stopLoss")
    take_profit: float | None = Field(serialization_alias="takeProfit")
    stop_kind: Literal["sl", "break_even", "sl_plus"] = Field(serialization_alias="stopKind")


class PublicDecisionReason(StrEnum):
    CONFIRMATION = "confirmation"
    SHORT_TERM_REBOUND = "short_term_rebound"
    MIXED_SIGNALS = "mixed_signals"
    WEAK_SETUP = "weak_setup"
    STALE_QUOTE = "stale_quote"
    LIMITED_DATA = "limited_data"
    TREND_ALIGNMENT = "trend_alignment"
    BREAKOUT = "breakout"
    PULLBACK = "pullback"
    PROTECT_PROFIT = "protect_profit"
    MOMENTUM_FADED = "momentum_faded"
    HOLD_POSITION = "hold_position"


class PublicCycleDetails(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, allow_inf_nan=False)

    quote_time: int | None
    quote_stale: bool | None
    spread: float | None
    m5_trend: Literal["bullish", "bearish", "ranging"] | None
    m5_ema20: Literal["above", "below", "at"] | None
    m5_rsi: float | None
    m1_candle: Literal["bullish", "bearish", "flat"] | None
    m5_candle: Literal["bullish", "bearish", "flat"] | None
    m15_bars: int | None
    open_positions: int
    pending_orders: int
    reason: PublicDecisionReason | None


class PublicAutopilotCommentary(BaseModel):
    market: str | None = None
    positions: str | None = None
    decision: str | None = None


class PublicChartDecision(BaseModel):
    time: int
    cycle: int
    bid: float | None
    outcome: Literal["watching", "reviewed", "skipped", "unavailable"]
    details: PublicCycleDetails | None
    commentary: PublicAutopilotCommentary | None = None


class PublicChartAction(BaseModel):
    event_id: str = Field(serialization_alias="eventId")
    time: int
    kind: ChartActionKind | OrderActionKind
    side: TradingSide
    previous_price: float | None = Field(serialization_alias="previousPrice")
    price: float | None
    stop_loss: float | None = Field(serialization_alias="stopLoss")
    take_profit: float | None = Field(serialization_alias="takeProfit")


class PublicChartPlanVisual(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    side: TradingSide
    priority: Literal["primary", "alternative"] = "primary"
    kind: Literal["pullback_bounce", "breakout", "retest_breakout", "sweep_reversal"] = (
        "pullback_bounce"
    )
    zone_low: float | None = Field(default=None, serialization_alias="zoneLow")
    zone_high: float | None = Field(default=None, serialization_alias="zoneHigh")
    trigger: float | None = None
    sl: float | None = None
    tp: float | None = None
    invalidation: float | None = None
    strategy_tag: str | None = Field(default=None, serialization_alias="strategyTag")
    label: str | None = None


class PublicChartActivity(BaseModel):
    autopilot_active: bool = Field(default=False, serialization_alias="autopilotActive")
    autopilot_phase: Literal["off", "active", "winding_down"] = Field(
        default="off", serialization_alias="autopilotPhase"
    )
    positions: list[PublicChartPosition]
    markers: list[PublicChartMarker]
    decisions: list[PublicChartDecision]
    actions: list[PublicChartAction]
    chat_actions: dict[int, list[PublicChartAction]] = Field(
        default_factory=dict, serialization_alias="chatActions"
    )
    plan_visuals: list[PublicChartPlanVisual] = Field(
        default_factory=list, serialization_alias="planVisuals"
    )
    latest_plan_cycle: int | None = Field(default=None, serialization_alias="latestPlanCycle")


def _price(raw: str | None) -> float | None:
    try:
        price = float(raw) if raw else 0.0
        return price if math.isfinite(price) and price > 0 else None
    except ValueError:
        return None


def _cycle_details(raw: str | None) -> PublicCycleDetails | None:
    if raw:
        try:
            return PublicCycleDetails.model_validate_json(raw)
        except ValidationError:
            logger.warning("Could not read public chart cycle details")
    return None


_COMMENTARY_HEADING = re.compile(
    r"[ \t]*(?:[-*+][ \t]+|\d{1,2}[.)][ \t]+)?(?:\*\*)?"
    r"(?P<heading>Kondisi Pasar|Analisa|Planning|Status Posisi(?:[ \t]*/[ \t]*Peluang| Aktif)?"
    r"|Status|Keputusan)"
    r"(?:\*\*)?[ \t]*:?(?:\*\*)?[ \t]*(?P<body>.*)",
    re.IGNORECASE,
)
_COMMENTARY_KEYS = {
    "kondisi pasar": "market",
    "analisa": "market",
    "status posisi": "positions",
    "status": "positions",
    "planning": "decision",
    "keputusan": "decision",
}
_XAU_SUFFIX_RE = re.compile(
    r"\b(XAUUSD|BTCUSD|ETHUSD|EURUSD|XAGUSD|GBPUSD|USDJPY)[._-]?[mczr]\b",
    re.IGNORECASE,
)


def _normalize_instrument(instrument: str) -> str:
    cleaned = (instrument or "").strip()
    if is_supported_instrument(cleaned):
        return normalize_instrument(cleaned)
    return cleaned


_PRIVATE_COMMENTARY = re.compile(
    r"""
    \b(?:akun|account|demo(?:[\s_-]+sim(?:ulator)?)?|saldo|balance|equity|ekuitas|modal|komisi|
        leverage|margin[\s_-]+(?:bebas|level)|free[\s_-]+margin|floating|pnl|realized|
        pemilik|owner|pribadi|private|email|username|password|passkey|token|
        whatsapp|telegram|raw[\s_-]+spread|pref(?:erensi)?[\s_-]+(?:user|owner)|
        batas[\s_-]+(?:rugi[\s_-]+harian|risiko|maksimal)|daily[\s_-]+loss[\s_-]+cap|lot|lots)\b
    | \b(?:position|order|operation|broker|client|ticket|account)[\s_-]*id\b
    | \b(?:pos|ord|order|op|deal|sim|exness)[-_][a-z0-9][a-z0-9_-]*\b
    | \b(?:real|live|simulator)[\s_-]+(?:account|trading[\s_-]+mode)\b
    | \b(?:profit|loss|rugi|untung|ekuitas|modal|komisi|terkunci|mengamankan|risiko|batas)
        [ \t]*[:=]?[ \t]*[+-]?\$
    | \bmode[ \t]*[:=] | \((?:real|live)\)
    | @[\w.%-]+ | https?:// | \bwww\. | \]\( | </?[a-z!]
    | \d{7,} | \b[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}\b
    | (?:\+\d{1,3}|\b08\d{2})[ .()-]+\d{2,4}[ .()-]+\d{3,}
    """,
    re.IGNORECASE | re.VERBOSE,
)


def _public_commentary(raw: str | None) -> PublicAutopilotCommentary | None:
    """Project only the public display sections of the AI analysis into plain text."""
    if not raw or any(fence in raw.lower() for fence in ("```", "~~~", "<nyxholm-action")):
        return None
    buckets: dict[str, list[str]] = {}
    seen_headings: set[str] = set()
    duplicate_keys: set[str] = set()
    active_key: str | None = None

    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped in ("---", "***", "___"):
            active_key = None
            continue
        match = _COMMENTARY_HEADING.fullmatch(line)
        if match is not None:
            heading = match["heading"].lower()
            canonical = "status posisi" if heading.startswith("status posisi") else heading
            key = _COMMENTARY_KEYS[canonical]
            if canonical in seen_headings:
                duplicate_keys.add(key)
                buckets.pop(key, None)
                active_key = None
                continue
            seen_headings.add(canonical)
            if key in duplicate_keys:
                active_key = None
                continue
            active_key = key
            body = match["body"].replace("**", "").replace("`", "").strip()
            if body:
                buckets.setdefault(key, []).append(body)
        elif active_key is not None and active_key not in duplicate_keys:
            cleaned = stripped.lstrip("-*• ").replace("**", "").replace("`", "").strip()
            if cleaned:
                buckets.setdefault(active_key, []).append(cleaned)

    sections: dict[str, str] = {}
    for key, parts in buckets.items():
        if key in duplicate_keys:
            continue
        body = _XAU_SUFFIX_RE.sub(lambda m: m.group(1).upper(), " ".join(parts).strip())
        normalized = unicodedata.normalize("NFKC", body)
        if (
            not 0 < len(body) <= 600
            or any(unicodedata.category(char) in ("Cc", "Cf") for char in normalized)
            or _PRIVATE_COMMENTARY.search(normalized)
        ):
            continue
        sections[key] = body
    return PublicAutopilotCommentary(**sections) if sections else None


_PUBLIC_STALE_PLAN_DISTANCE_USD = 4.50


def _extract_public_plan_visuals(
    cycles: Sequence[Mapping[str, Any] | db.Row],
    *,
    live_mid: float | None = None,
    instrument: str = "XAUUSD",
) -> tuple[list[PublicChartPlanVisual], int | None]:
    """Extract active plan visuals from the latest watching/reviewed cycle, dropping dead plans."""
    stale_dist = float(get_instrument_profile(instrument).armed_stale_distance)
    for row in cycles:
        if row["outcome"] not in ("watching", "reviewed"):
            continue
        raw_pv_items: list[dict[str, object]] = []
        try:
            loaded = json.loads(row["plan_visuals_json"] or "[]")
            if isinstance(loaded, list):
                raw_pv_items = [x for x in loaded if isinstance(x, dict)]
        except Exception:
            raw_pv_items = []
        if not raw_pv_items and row["analysis"]:
            from app.bot.autopilot_context import extract_cycle_plan_visuals

            raw_pv_items = extract_cycle_plan_visuals(
                "", str(row["analysis"]), [], instrument=instrument
            )

        plan_visuals: list[PublicChartPlanVisual] = []
        for idx_pv, pv in enumerate(raw_pv_items[:3]):
            side = str(pv.get("side") or "").lower()
            if side not in ("buy", "sell"):
                continue
            zl = _price(str(pv["zoneLow"])) if pv.get("zoneLow") is not None else None
            zh = _price(str(pv["zoneHigh"])) if pv.get("zoneHigh") is not None else None
            trig = _price(str(pv["trigger"])) if pv.get("trigger") is not None else None
            inval = _price(str(pv["invalidation"])) if pv.get("invalidation") is not None else None
            prices = [p for p in (zl, zh, trig) if p is not None]
            if not prices:
                continue
            if live_mid is not None:
                if min(abs(p - live_mid) for p in prices) > stale_dist:
                    continue
                if inval is not None and (
                    (side == "buy" and live_mid < inval) or (side == "sell" and live_mid > inval)
                ):
                    continue

            prio_raw = str(pv.get("priority") or "").lower()
            prio_val = (
                prio_raw
                if prio_raw in ("primary", "alternative")
                else ("primary" if idx_pv == 0 else "alternative")
            )
            kind_raw = str(pv.get("kind") or "pullback_bounce")
            kind_val = (
                kind_raw
                if kind_raw in ("pullback_bounce", "breakout", "retest_breakout", "sweep_reversal")
                else "pullback_bounce"
            )
            raw_tag = str(pv.get("strategyTag") or pv.get("strategy_tag") or "").strip()
            strategy_tag = " ".join(ch for ch in raw_tag.split() if ch.isprintable())[:32].strip()
            plan_visuals.append(
                PublicChartPlanVisual(
                    side=side,  # type: ignore[arg-type]
                    priority=prio_val,  # type: ignore[arg-type]
                    kind=kind_val,  # type: ignore[arg-type]
                    zone_low=zl,
                    zone_high=zh,
                    trigger=trig,
                    sl=_price(str(pv["sl"])) if pv.get("sl") is not None else None,
                    tp=_price(str(pv["tp"])) if pv.get("tp") is not None else None,
                    invalidation=inval,
                    strategy_tag=strategy_tag or None,
                    label=str(pv.get("label") or "")[:36] or None,
                )
            )
        if plan_visuals:
            return plan_visuals, int(row["cycle_number"])
        return [], None
    return [], None


class ChartActivity:
    def __init__(self, store: TradingStore) -> None:
        self.store = store

    def record(
        self,
        mode: str,
        position_id: str,
        instrument: str,
        side: str,
        kind: ChartActionKind | OrderActionKind,
        key: str,
        *,
        ai_only: bool = False,
        stop_loss: str | None = None,
        request_id: str | None = None,
        previous_price: str | None = None,
        price: str | None = None,
        take_profit: str | None = None,
        originating_order: str | None = None,
    ) -> None:
        if (not position_id and request_id is None) or side not in ("buy", "sell"):
            return
        try:
            with self.store.transaction() as conn:
                if request_id is not None:
                    conn.execute(
                        "DELETE FROM chart_activity WHERE request_id IS NOT NULL AND time < ?",
                        (int(utc_now().timestamp()) - 86400,),
                    )
                if request_id is not None and position_id:
                    pending = conn.execute(
                        "SELECT status FROM pending_actions WHERE client_request_id = ?",
                        (request_id,),
                    ).fetchone()
                    if pending is not None and pending["status"] in ("rejected", "failed"):
                        return
                    if pending is not None and pending["status"] == "confirmed":
                        request_id = None
                if (
                    ai_only
                    and not conn.execute(
                        "SELECT 1 FROM chart_activity WHERE mode = ? AND position_id = ? "
                        "AND kind IN ('open', 'sl', 'tp', 'break_even', 'sl_plus', 'remove_tp') "
                        "AND request_id IS NULL LIMIT 1",
                        (mode, position_id),
                    ).fetchone()
                ):
                    return
                if originating_order and not conn.execute(
                    "SELECT 1 FROM chart_activity WHERE mode = ? AND position_id = ? "
                    "AND kind = 'order_placed' AND request_id IS NULL LIMIT 1",
                    (mode, originating_order),
                ).fetchone():
                    return
                recorded_at = utc_now()
                conn.execute(
                    "INSERT INTO chart_activity "
                    "(mode, event_key, position_id, instrument, side, kind, time, stop_loss, "
                    "request_id, previous_price, price, take_profit, public_id, "
                    "cycle_log_id, recorded_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(mode, event_key) DO UPDATE SET "
                    "price = COALESCE(chart_activity.price, excluded.price)",
                    (
                        mode,
                        key,
                        position_id,
                        _normalize_instrument(instrument),
                        side,
                        kind,
                        int(recorded_at.timestamp()),
                        _price(stop_loss),
                        request_id,
                        _price(previous_price),
                        _price(price),
                        _price(take_profit),
                        secrets.token_hex(16),
                        active_cycle_log_id.get(),
                        recorded_at.isoformat(),
                    ),
                )
        except db.Error:
            # Public telemetry must never change the outcome of an executed trade.
            logger.warning("Could not record chart activity", exc_info=True)

    def settle(
        self, request_id: str, status: str, position_id: str = "", *,
        fill_price: str | None = None, order_id: str = "",
    ) -> None:
        """Promote only correlated broker confirmations tied to an identifiable position."""
        if status == "accepted" and not position_id:
            return
        try:
            with self.store.transaction() as conn:
                if status == "confirmed":
                    confirmed_at = utc_now()
                    fill = _price(fill_price)
                    if order_id:
                        conn.execute(
                            "UPDATE chart_activity SET position_id = ? WHERE mode = 'real' "
                            "AND kind = 'order_placed' AND event_key = ?",
                            (order_id, f"order_placed:{request_id}"),
                        )
                    conn.execute(
                        "UPDATE chart_activity "
                        "SET position_id = COALESCE(NULLIF(position_id, ''), ?), "
                        "time = ?, recorded_at = ?, "
                        "price = CASE WHEN kind = 'open' THEN COALESCE(?, price) "
                        "ELSE price END, request_id = NULL WHERE request_id = ? "
                        "AND (position_id != '' OR ? != '')",
                        (
                            position_id, int(confirmed_at.timestamp()),
                            confirmed_at.isoformat(), fill,
                            request_id, position_id,
                        ),
                    )
                    if position_id and fill is not None:
                        conn.execute(
                            "UPDATE chart_activity SET price = ? WHERE mode = 'real' "
                            "AND event_key = ? AND position_id = ? AND request_id IS NULL "
                            "AND kind = 'open' AND price IS NULL",
                            (fill, f"open:{request_id}", position_id),
                        )
                elif status in ("rejected", "failed"):
                    conn.execute("DELETE FROM chart_activity WHERE request_id = ?", (request_id,))
                elif status == "accepted":
                    conn.execute(
                        "UPDATE chart_activity SET position_id = ? "
                        "WHERE request_id = ? AND position_id = ''",
                        (position_id, request_id),
                    )
        except db.Error:
            logger.warning("Could not reconcile chart activity", exc_info=True)

    def snapshot(
        self,
        mode: str,
        instrument: str,
        positions: list[TradingPosition],
        *,
        live_mid: float | None = None,
        only_instrument: bool = False,
        include_untagged: bool = False,
    ) -> PublicChartActivity:
        """Guest view of ``instrument``.

        Positions, markers and actions always belong to ``instrument``. AI cycles do too when
        ``only_instrument`` is set; ``include_untagged`` then keeps the cycles written before the
        instrument was recorded (they belong to the instrument that is active).
        """
        norm_instrument = _normalize_instrument(instrument)
        cycle_scope, cycle_args = "", ()
        if only_instrument:
            cycle_scope = (
                "AND (instrument = ? OR instrument IS NULL) "
                if include_untagged
                else "AND instrument = ? "
            )
            cycle_args = (norm_instrument,)
        by_id = {
            pos.id: pos
            for pos in positions
            if _normalize_instrument(pos.instrument) == norm_instrument
        }
        levels: list[PublicChartPosition] = []
        with self.store.connect() as conn:
            for pos in by_id.values():
                known = conn.execute(
                    "SELECT 1 FROM chart_activity WHERE mode = ? AND position_id = ? "
                    "AND kind IN ('open', 'sl', 'tp', 'break_even', 'sl_plus', 'remove_tp') "
                    "AND request_id IS NULL LIMIT 1",
                    (mode, pos.id),
                ).fetchone()
                entry = _price(pos.open_price)
                if known is None or entry is None:
                    continue
                stop_loss = _price(pos.stop_loss)
                stop_kind: Literal["sl", "break_even", "sl_plus"] = "sl"
                if stop_loss is not None:
                    stop_event = conn.execute(
                        "SELECT kind FROM chart_activity WHERE mode = ? AND position_id = ? "
                        "AND kind IN ('open','sl','break_even','sl_plus') AND stop_loss = ? "
                        "AND request_id IS NULL "
                        "ORDER BY rowid DESC LIMIT 1",
                        (mode, pos.id, stop_loss),
                    ).fetchone()
                    if stop_event is not None and stop_event["kind"] in ("break_even", "sl_plus"):
                        stop_kind = stop_event["kind"]
                levels.append(
                    PublicChartPosition(
                        side=pos.side,
                        entry_price=entry,
                        stop_loss=stop_loss,
                        take_profit=_price(pos.take_profit),
                        stop_kind=stop_kind,
                    )
                )

            variants = (
                broker_symbol_variants(norm_instrument)
                if is_supported_instrument(norm_instrument)
                else (norm_instrument.upper(),)
            )
            placeholders = ", ".join("?" for _ in variants)
            recent_sql = (
                "SELECT recorded_at, public_id, time, kind, side, position_id, "  # noqa: S608
                "previous_price, price, "
                "stop_loss, take_profit FROM chart_activity "
                f"WHERE mode = ? AND UPPER(instrument) IN ({placeholders}) "
                "AND request_id IS NULL "
                "ORDER BY time DESC, rowid DESC LIMIT 120"
            )
            recent = conn.execute(recent_sql, (mode, *variants)).fetchall()
            cycles = conn.execute(
                "SELECT id, cycle_number, created_at, price_bid, "  # noqa: S608 - fixed fragments
                "public_details_json, plan_visuals_json, "
                "CASE WHEN status = 'ok' THEN analysis END AS analysis, "
                "CASE WHEN status = 'ok' AND actions_json = '[]' THEN 'watching' "
                "WHEN status = 'ok' THEN 'reviewed' "
                "WHEN status = 'skipped' THEN 'skipped' ELSE 'unavailable' END AS outcome "
                "FROM autopilot_logs WHERE mode = ? AND status IN ('ok', 'skipped', 'error') "
                "AND COALESCE(engine_type, '') != 'system' "
                "AND created_at > COALESCE((SELECT MAX(started_at) FROM trading_view_resets "
                "WHERE mode = ? AND section IN ('chat', 'analysis')), '') "
                f"{cycle_scope}ORDER BY created_at DESC LIMIT 20",
                (mode, mode, *cycle_args),
            ).fetchall()
            ledger_start = conn.execute(
                "SELECT started_at FROM trading_view_resets "
                "WHERE mode = ? AND section = 'public_ledger'", (mode,),
            ).fetchone()
            linked_sql = (
                "SELECT a.*, l.cycle_number FROM chart_activity a "  # noqa: S608
                "JOIN autopilot_logs l ON a.cycle_log_id = l.id "
                f"WHERE a.mode = ? AND UPPER(a.instrument) IN ({placeholders}) "
                "AND a.request_id IS NULL "
                "AND l.created_at > COALESCE((SELECT MAX(started_at) FROM trading_view_resets "
                "WHERE mode = ? AND section IN ('chat', 'analysis')), '') "
                "ORDER BY a.rowid DESC LIMIT 120"
            )
            linked_actions = conn.execute(linked_sql, (mode, *variants, mode)).fetchall()
        markers = [
            PublicChartMarker(time=row["time"], kind=row["kind"], side=row["side"])
            for row in reversed(recent)
            if row["kind"] not in ORDER_ACTIONS
            and (row["kind"] in ("open", "close") or row["position_id"] in by_id)
        ]
        decisions = [
            PublicChartDecision(
                time=int(datetime.fromisoformat(row["created_at"]).timestamp()),
                cycle=row["cycle_number"],
                bid=_price(row["price_bid"]),
                outcome=row["outcome"],
                details=_cycle_details(row["public_details_json"]),
                commentary=_public_commentary(row["analysis"]),
            )
            for row in cycles
        ]
        plan_visuals, latest_plan_cycle = _extract_public_plan_visuals(
            cycles, live_mid=live_mid, instrument=norm_instrument
        )

        def project_action(row: db.Row) -> PublicChartAction:
            return PublicChartAction(
                event_id=row["public_id"],
                time=row["time"],
                kind=row["kind"],
                side=row["side"],
                previous_price=row["previous_price"],
                price=row["price"] if row["price"] is not None else (
                    row["stop_loss"] if row["kind"] in ("sl", "sl_plus", "break_even") else None
                ),
                stop_loss=row["stop_loss"] if row["kind"] in (
                    "open", "order_placed", "order_modified"
                ) else None,
                take_profit=row["take_profit"],
            )
        cutoff = ledger_start["started_at"] if ledger_start else ""
        actions = [
            project_action(row) for row in recent
            if row["recorded_at"] and row["recorded_at"] > cutoff
        ][:30]
        visible_cycles = {row["cycle_number"] for row in cycles}
        chat_actions: dict[int, list[PublicChartAction]] = {}
        for row in reversed(linked_actions):
            if row["cycle_number"] in visible_cycles:
                chat_actions.setdefault(row["cycle_number"], []).append(project_action(row))
        cfg = self.store.get_autopilot_config()
        wind_down = getattr(cfg, "wind_down_reason", None)
        if wind_down is None:
            wind_down = self.store.get_wind_down_reason()
        autopilot_phase: Literal["off", "active", "winding_down"] = (
            "winding_down"
            if cfg.enabled and wind_down
            else ("active" if cfg.enabled else "off")
        )
        autopilot_active = autopilot_phase != "off"
        return PublicChartActivity(
            autopilot_active=autopilot_active,
            autopilot_phase=autopilot_phase,
            positions=levels,
            markers=markers,
            decisions=decisions,
            actions=actions,
            chat_actions=chat_actions,
            plan_visuals=plan_visuals,
            latest_plan_cycle=latest_plan_cycle,
        )
