"""TradingRuntime container coordinating MarketDataGateway, Demo/Real adapters, Guard & Ledger."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import re
import sqlite3
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from time import monotonic
from typing import Any

from app.accounts import (
    AccountCredentials,
    CredentialSourceError,
    GatewayCredentialSource,
    env_credentials,
)
from app.backtest.wiring import BacktestWiring
from app.bot.autopilot import AIAutopilotRunner
from app.bot.autopilot_schedule import evaluate_schedule_window
from app.bot.quant import compute_fibonacci_pivots
from app.chat.hermes import HermesTradingChat
from app.config import Settings
from app.domain import (
    ZERO,
    InstrumentSpec,
    TickSnapshot,
    TradingAdapter,
    compute_true_breakeven,
    fmt_lot,
    fmt_money,
    fmt_price,
    parse_decimal,
    utc_now,
)
from app.economic_calendar import EconomicCalendar
from app.exness.client import (
    ExnessRealAdapter,
    ExnessRestClient,
    ExnessWsClient,
    pick_broker_symbol,
)
from app.exness.connection_test import build_symbol_spec, margin_levels
from app.exness.errors import ExnessAuthError, ExnessError, ExnessTradingRuleError
from app.exness.requote import (
    REQUOTE_REASON_CODE,
    is_requote_error,
    is_requote_execution_symbol,
    pro_open_deviation_points,
)
from app.exness.signing import load_ed25519_private_key
from app.indicator_settings import (
    bind_indicator_settings_store,
    invalidate_indicator_settings_cache,
)
from app.instruments import (
    SUPPORTED_INSTRUMENTS,
    evaluate_market_hours,
    get_instrument_profile,
    is_demo_hmr_window,
    is_supported_instrument,
    normalize_instrument,
)
from app.ledger import lifecycle
from app.ledger.origins import (
    PositionOriginRegistry,
    ai_autopilot_only,
    consecutive_ai_losses,
    normalize_origin_filter,
    origin_for_source,
    tag_comment,
)
from app.ledger.pairing import CloseHint, opposite_side, resolve_direction, vwap
from app.ledger.performance import DEMO_ACCOUNT_KEY, build_performance_summary, ensure_baseline
from app.ledger.reconciler import DeltaKind, reconcile_broker_state
from app.ledger.season import build_origin_kpis, current_baseline_timestamp, current_season_id
from app.ledger.store import TradingStore
from app.market_data.gateway import MarketDataGateway
from app.notifications import TradeNotifier
from app.orderbook import CryptoOrderBookClient
from app.public_board import PublicBoardBuilder
from app.public_chart import (
    AI_SOURCES,
    ChartActionKind,
    ChartActivity,
    OrderActionKind,
    active_cycle_log_id,
)
from app.pybots.config import BOT_IDS, BOT_NAMES
from app.pybots.execution import CURRENT_ACTOR, CURRENT_BOT
from app.pybots.market import parse_bar_ts
from app.pybots.orchestrator import PyBotsEngine
from app.risk.guard import (
    AI_ORDER_SOURCES,
    PYTHON_BOT_SOURCES,
    HardRiskGuard,
    RiskDecision,
    RiskEvaluationInput,
    account_units_per_usd,
    compute_remaining_daily_risk_budget_usd,
    equity_pct_reason,
)
from app.risk.halt import DualKillSwitch
from app.risk.limits_version import describe_risk_limits
from app.schemas.trading import (
    TradingAccount,
    TradingDailyPivot,
    TradingKillSwitchResetResult,
    TradingKillSwitchResult,
    TradingMarketHours,
    TradingMode,
    TradingModifyOrderRequest,
    TradingOpenPositionRequest,
    TradingOperationAck,
    TradingOrder,
    TradingOrderBookResponse,
    TradingPlaceOrderRequest,
    TradingPosition,
    TradingStatus,
)
from app.simulator.engine import DemoSimulatorAdapter
from app.strategies.store import StrategyStore

logger = logging.getLogger("nyxholm.trading.runtime")


def _live_spec_mismatch(
    canon: str,
    symbol: str,
    known: InstrumentSpec,
    fresh: InstrumentSpec,
    raw: dict[str, Any],
) -> str | None:
    """Difference between the broker's current conditions and the cached spec (None = same)."""
    if str(raw.get("instrument") or fresh.instrument).casefold() != symbol.casefold():
        return f"SYMBOL_SPEC_MISMATCH:{canon}:instrument={raw.get('instrument')}"
    if not is_supported_instrument(fresh.instrument) or normalize_instrument(
        fresh.instrument
    ) != canon:
        return f"SYMBOL_SPEC_MISMATCH:{canon}:instrument={fresh.instrument}"
    trade_mode = str(raw.get("trade_mode") or "").strip().lower()
    if trade_mode != "enabled":
        return f"SYMBOL_TRADE_DISABLED:{canon}:trade_mode={trade_mode or 'missing'}"
    for key in ("contract_size", "volume_min", "volume_step", "volume_max", "point_digits"):
        if raw.get(key) in (None, ""):
            return f"SYMBOL_SPEC_INCOMPLETE:{canon}:{key}"
    pairs = (
        ("contract_size", known.contract_size, fresh.contract_size),
        ("volume_step", known.volume_step, fresh.volume_step),
        ("volume_min", known.volume_min, fresh.volume_min),
        ("volume_max", known.volume_max, fresh.volume_max),
        ("point_digits", Decimal(known.point_digits), Decimal(fresh.point_digits)),
    )
    for key, a, b in pairs:
        if Decimal(a) != Decimal(b):
            return f"SYMBOL_SPEC_MISMATCH:{canon}:{key}={b}!={a}"
    if fresh.volume_step <= ZERO or fresh.contract_size <= ZERO:
        return f"SYMBOL_SPEC_MISMATCH:{canon}:non_positive"
    return None


def _price_digits(sample: str | None) -> int:
    text = str(sample or "")
    return max(2, len(text.split(".", 1)[1])) if "." in text else 2


FEED_STALE_SECONDS = 60.0
ORDER_ISSUE_NOTIFY_SECONDS = 60.0
# Live multi-instrument: a broker spec re-check (getInstrumentCondition) before live orders on
# a non-active symbol. A passed check is reused for this long; a failed one is retried sooner.
LIVE_SYMBOL_CHECK_OK_SECONDS = 6 * 3600.0
LIVE_SYMBOL_CHECK_FAIL_SECONDS = 60.0
LIVE_MULTI_SETTING_KEY = "live_multi_instrument"
ORDER_KIND_LABELS: dict[str, str] = {
    "market": "order market",
    "open": "order market",
    "limit": "order limit",
    "stop": "order stop",
    "sltp": "perubahan SL/TP",
    "modify": "perubahan SL/TP",
    "close": "penutupan posisi",
    "cancel": "pembatalan order",
}
SYMBOL_QUOTE_CACHE_SECONDS = 15.0
# Minimum seconds between two REST quote polls of one non-active instrument while its market is
# open. Well under the default ``maxQuoteAgeMs`` (5000) so a REST fallback never reads stale.
INSTRUMENT_QUOTE_POLL_SECONDS = 1.25
# Same, while the instrument's market is closed (the last bar is all there is to read).
INSTRUMENT_QUOTE_CLOSED_POLL_SECONDS = 30.0
# A WebSocket quote older than this no longer suppresses the REST fallback poll.
INSTRUMENT_WS_FRESH_MS = 1500
# Tick of the background loop that keeps every non-active instrument's quote fresh.
INSTRUMENT_QUOTE_LOOP_SECONDS = 0.25
# An open-market symbol subscribed on the ticks WebSocket that stays silent this long gets the
# subscription re-sent (at most every 20 s).
WS_SYMBOL_SILENCE_SECONDS = 10.0
# A symbol counts as streaming on the ticks WebSocket while its last tick is this recent, across
# reconnect blips (the subscription set is empty for a moment during a reconnect). It is also
# the grace before a missing stream may block live execution (``NO_LIVE_STREAM``).
WS_STREAM_GRACE_SECONDS = 15.0
# Exness pushes a tick only when the price changes: while the connection is up, a symbol that
# ticked within this window keeps its last WS quote current (no REST poll takes it over).
WS_QUIET_MAX_SECONDS = 120.0
# A WebSocket tick may replace a REST quote stamped up to this much later than itself (the REST
# time is the end of an M1 bar capped at now, the tick time is when the tick really arrived).
WS_OVER_REST_TOLERANCE_MS = 2500
# How long a close sent by this app explains the broker's close event for the same position.
CLOSE_INTENT_SECONDS = 120.0


@dataclasses.dataclass(frozen=True)
class CloseIntent:
    """A close this app sent to the broker: who asked for it, and for how much."""

    source: str
    trigger: str
    reason: str
    partial: bool
    volume: Decimal
    cid: str
    actor: str  # "ai_autopilot" when the AI closed a Python bot's position
    at: float


def positive_lot(raw: Any) -> Decimal:
    """Lots as a number, zero when missing, unreadable or not positive."""
    try:
        value = parse_decimal(str(raw))
    except ValueError:
        return ZERO
    return value if value > ZERO else ZERO


def first_lot(*candidates: Any) -> str:
    """The first real lot size, "" when there is none. Zero lots is never a closed volume."""
    return next((str(c) for c in candidates if positive_lot(c) > ZERO), "")


def final_close_deals(deals: list[Any], volume: Any) -> list[Any]:
    """The newest closing deals (oldest first) that add up to ``volume``: earlier partial closes
    were reported on their own and must not be counted again."""
    left = positive_lot(volume)
    if left == ZERO:
        return deals
    out: list[Any] = []
    for deal in reversed(deals):
        if left <= ZERO:
            break
        out.append(deal)
        left -= positive_lot(deal.volume)
    return out[::-1]


class AccountSwitchError(RuntimeError):
    """Switching the active trading account failed; ``status`` is the HTTP status to return."""

    def __init__(self, message: str, *, status: int = 502, code: str = "account_switch_failed"):
        super().__init__(message)
        self.status = status
        self.code = code


@dataclasses.dataclass(frozen=True)
class _RealBootstrap:
    """Result of discovery + account + symbol resolution for one Exness account."""

    canonical: str
    spec: InstrumentSpec
    available: list[str]
    symbols: dict[str, str]
    specs: dict[str, InstrumentSpec]


def _opt_positive(raw: str | None) -> Decimal | None:
    if raw is None or not str(raw).strip():
        return None
    try:
        val = parse_decimal(str(raw))
    except ValueError:
        return None
    return val if val > ZERO else None


def describe_account_error(exc: BaseException) -> str:
    """Short Indonesian description of an account connect failure (never includes secrets)."""
    if isinstance(exc, ExnessAuthError):
        return "Autentikasi Exness gagal: API key/secret ditolak."
    if isinstance(exc, CredentialSourceError):
        return f"Registry akun Gateway tidak dapat dibaca: {exc}"
    if isinstance(exc, ExnessError):
        if exc.error_message == "MARKET_INSTRUMENT_NOT_FOUND":
            return str(exc)
        return f"Exness menolak koneksi (HTTP {exc.http_status or '-'}, kode {exc.code or '-'})."
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return "Timeout saat menghubungi Exness."
    return f"Gagal terhubung ke Exness ({type(exc).__name__})."


class TradingRuntime:
    """Owns all live trading subsystems inside apps/trading-engine."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.economic_calendar = EconomicCalendar(settings)
        self.orderbook = CryptoOrderBookClient(settings)
        self._pivot_lock = asyncio.Lock()
        self._order_entry_lock = asyncio.Lock()
        self._pivot_cache: tuple[date, float, TradingDailyPivot | None] | None = None
        self.store = TradingStore(settings.db_path, audit_jsonl_path=settings.audit_log_path)
        bind_indicator_settings_store(self.store)
        self.strategies = StrategyStore(self.store)
        active_instrument = self.store.get_instrument() or normalize_instrument(settings.instrument)
        self.market_data = MarketDataGateway(instrument=active_instrument)
        self.kill_switch = DualKillSwitch(settings.halt_file_path, self.store)
        self.demo = DemoSimulatorAdapter(self.store, self.market_data)
        try:
            demo_prof = self.demo.get_profile()
            inst_prof = get_instrument_profile(active_instrument)
            expected_cs = inst_prof.effective_contract_size(demo_prof.account_type)
            with self.store.connect() as conn:
                open_cnt = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM demo_positions WHERE state = 'open'"
                    ).fetchone()[0]
                )
            if open_cnt == 0 and parse_decimal(demo_prof.contract_size) != expected_cs:
                self.demo.sync_instrument(active_instrument)
        except Exception as exc:
            logger.warning("Startup demo profile instrument sync skipped: %s", exc)
        self.real: ExnessRealAdapter | None = None
        self.ws_client: ExnessWsClient | None = None
        self._exness_connect_task: asyncio.Task[None] | None = None
        # Multi-account: Gateway registry first, EXN_* secret files as fallback
        self.gateway_accounts = GatewayCredentialSource.from_settings(settings)
        self.active_credentials: AccountCredentials | None = None
        self._account_switch_lock = asyncio.Lock()
        self._account_status: str = "not_configured"
        self._account_error: str | None = None
        self._broker_symbols: list[str] = []
        self._symbol_map: dict[str, str] = {}
        self._symbol_specs: dict[str, InstrumentSpec] = {}
        self._symbol_quote_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        # Latest quote per non-active instrument (Python bots trade every toggled instrument in
        # demo_sim; the active instrument keeps its own WebSocket stream in market_data).
        self._instrument_quotes: dict[str, TickSnapshot] = {}
        self._instrument_rest_at: dict[str, float] = {}
        self._instrument_quote_task: asyncio.Task[None] | None = None
        self._no_stream_since: dict[str, float] = {}
        # Live multi-instrument: per canonical instrument (monotonic ts, ok, reason, details)
        self._live_symbol_checks: dict[str, tuple[float, bool, str, dict[str, Any]]] = {}
        self._live_symbol_check_lock = asyncio.Lock()
        # Test seams: HTTP transport for Exness REST and WebSocket connect factory
        self._exness_transport: Any = None
        self._ws_connect: Any = None
        self._hmr_by_instrument: dict[str, bool] = {}
        self._hmr_global: bool = False
        self._demo_swap_task: asyncio.Task[None] | None = None
        self._known_real_positions: dict[str, TradingPosition] = {}
        self._missing_real_positions: dict[str, tuple[TradingPosition, float]] = {}
        self._close_intents: dict[str, CloseIntent] = {}
        self._real_positions_seeded: bool = False
        self._real_close_sync_lock = asyncio.Lock()
        self._last_real_position_poll_at: float = 0.0
        self.guard = HardRiskGuard(self.store, self.kill_switch)
        self._ws_event_queues: set[asyncio.Queue[dict[str, Any]]] = set()
        self.notifier = TradeNotifier(settings)
        # Every desk event carries the gateway account id of the active credentials.
        self.notifier.account_id_fn = self._gateway_account_id
        self.notifier.secrets_fn = self._notification_secrets
        self._order_issue_notified_at: dict[str, float] = {}
        self.chart_activity = ChartActivity(self.store)
        self.public_board = PublicBoardBuilder(self)
        self.autopilot = AIAutopilotRunner(self)
        # AI entries obey the desk state machine (cooldown / self audit / day halt / hold).
        self.guard.entry_gate = self.autopilot.desk.entry_block_reason
        self.chat = HermesTradingChat(self)
        self.origins = PositionOriginRegistry(self.store, self._origin_account_key)
        # Python bots (MM Hunter, Hyper Scalper, Trend Runner); orders go through this runtime.
        self.pybots = PyBotsEngine(self)
        self.origins.bot_owner_fn = self.position_bot
        self.origins.bot_owners_fn = lambda: self.pybots.store.owners_map(
            self._origin_account_key()
        )
        # WhatsApp/desk events name the bot that owns the position or acted (botId/botName).
        self.notifier.bot_fields_fn = self._notification_bot_fields
        self.backtest = BacktestWiring(self)
        # Two-lane LLM gate: live Autopilot/Hermes calls use ``high()``, backtests ``low()``.
        self.llm_priority_gate = self.backtest.gate

        # Wire live tick fan-out into Demo Simulator (SL/TP, pending fills, Stop-Out)
        self.market_data.add_listener(self._on_tick)

        self.demo.history_hint_provider = self.history_close_hints
        self.demo.quote_lookup = self.quote_for_instrument
        self.demo.hmr_provider = lambda inst: self.is_hmr_active(inst, mode="demo_sim")
        self.demo.dynamic_leverage_enabled = settings.env != "test"
        # With a Gateway registry the account is chosen in start(); otherwise use EXN_* now.
        env_creds = env_credentials(settings)
        if env_creds is not None:
            # With a Gateway registry the scope is only claimed once start() knows which
            # account the registry has active (it may replace this env adapter).
            self._install_credentials(env_creds, activate_scope=self.gateway_accounts is None)

    def history_close_hints(self) -> dict[str, CloseHint]:
        """Runtime knowledge the broker deal lacks: who closed it, last SL/TP, open side."""
        hints: dict[str, CloseHint] = {}
        ap = self.autopilot
        pos_ids = (
            set(ap._trade_context_by_pos_id)
            | set(ap._closed_hints_by_pos_id)
            | set(self._known_real_positions)
            | {pid for pid in self._missing_real_positions}
        )
        for pid in pos_ids:
            ctx = ap._trade_context_by_pos_id.get(pid) or {}
            hint = ap._closed_hints_by_pos_id.get(pid) or {}
            known = self._known_real_positions.get(pid) or (
                self._missing_real_positions[pid][0]
                if pid in self._missing_real_positions
                else None
            )
            side = str(ctx.get("side") or (known.side if known is not None else "") or "")
            hints[pid] = CloseHint(
                actor=str(hint.get("actor") or ""),
                close_kind=str(hint.get("closeKind") or ""),
                stop_loss=(
                    str(ctx.get("stopLoss") or "")
                    or (known.stop_loss if known is not None else None)
                    or None
                ),
                take_profit=(
                    str(ctx.get("takeProfit") or "")
                    or (known.take_profit if known is not None else None)
                    or None
                ),
                side=side or None,
            )
        return hints

    async def daily_pivot(self) -> TradingDailyPivot | None:
        async with self._pivot_lock:
            now = utc_now()
            cached = self._pivot_cache
            if cached and cached[0] == now.date() and monotonic() < cached[1]:
                return cached[2]

            pivot = None
            try:
                if self.real is not None:
                    candles = await self.real.get_candles("H1", count=220)
                    pivot = compute_fibonacci_pivots(
                        candles.items, now=now, instrument=self.active_instrument
                    )
                if pivot is None:
                    local_h1 = self.market_data.get_candles("H1", count=220)
                    if local_h1.items:
                        pivot = compute_fibonacci_pivots(
                            local_h1.items, now=now, instrument=self.active_instrument
                        )
            except Exception:
                logger.warning("Could not load history for the daily pivot", exc_info=True)

            # Completed prices stay fixed throughout the UTC day. Retry missing
            # history without making every chart refresh call the upstream.
            retry_at = float("inf") if pivot else monotonic() + 60
            self._pivot_cache = (now.date(), retry_at, pivot)
            return pivot

    async def get_orderbook(self, depth: int = 20) -> TradingOrderBookResponse:
        return await self.orderbook.fetch(
            self.active_instrument,
            depth=depth,
            quote=self.market_data.latest_tick,
        )

    def subscribe_ws_events(self, maxsize: int = 64) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=maxsize)
        self._ws_event_queues.add(q)
        return q

    def unsubscribe_ws_events(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._ws_event_queues.discard(q)

    async def broadcast_ws_event(self, payload: dict[str, Any]) -> None:
        for q in list(self._ws_event_queues):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                pass

    def _account_type_for_mode(self, mode: str) -> str:
        if mode == "real" and self.real is not None:
            return self.real.account_type
        return self.demo.get_profile().account_type

    def active_account_type(self) -> str:
        return self._account_type_for_mode(self.active_mode)

    def account_rate_for_mode(self, mode: str) -> Decimal | None:
        if mode == "real":
            return self.real.account_rate if self.real is not None else None
        return parse_decimal(self.demo.get_profile().account_units_per_usd)

    def close_commission_usd_for_mode(
        self, mode: str, volume: Decimal, instrument: str | None = None
    ) -> Decimal | None:
        return (
            self.demo.close_commission_usd(volume, instrument=instrument)
            if mode == "demo_sim"
            else None
        )

    @property
    def hmr_active(self) -> bool:
        return self.is_hmr_active(self.active_instrument, mode="real")

    @hmr_active.setter
    def hmr_active(self, value: bool) -> None:
        flag = bool(value)
        self._hmr_global = flag
        if not flag:
            self._hmr_by_instrument.clear()
        else:
            self._hmr_by_instrument[normalize_instrument(self.active_instrument)] = True

    def is_hmr_active(self, instrument: str | None = None, *, mode: str | None = None) -> bool:
        eff_mode = mode or self.active_mode
        canon = normalize_instrument(instrument or self.active_instrument)
        if eff_mode == "real":
            return bool(self._hmr_by_instrument.get(canon, self._hmr_global))
        if eff_mode == "demo_sim":
            now = utc_now()
            return is_demo_hmr_window(
                canon,
                now,
                calendar_blackout=(self.economic_calendar.cached_active_blackout(now) is not None),
            )
        return False

    def contract_size_for_mode(self, mode: str) -> Decimal:
        if mode == "real" and self.real is not None:
            return self.real.rest.instrument_spec.contract_size
        return parse_decimal(self.demo.get_profile().contract_size)

    def contract_size_for_instrument(self, mode: str, instrument: str | None) -> Decimal:
        """Contract size of ``instrument``: the account value for the active instrument, the
        instrument profile (account type aware) for any other one."""
        if not instrument or normalize_instrument(instrument) == normalize_instrument(
            self.market_data.instrument
        ):
            return self.contract_size_for_mode(mode)
        return get_instrument_profile(instrument).effective_contract_size(
            self._account_type_for_mode(mode)
        )

    def account_amount_usd(self, value: str | None, mode: str) -> str:
        rate = self.account_rate_for_mode(mode)
        if not value or rate is None:
            return ""
        try:
            return fmt_money(parse_decimal(value) / rate)
        except ValueError:
            return ""

    def _demo_currency(self) -> str:
        """ISO currency of the simulated account (ledger amounts are kept in this currency)."""
        try:
            return str(self.demo.get_profile().currency or "").strip().upper() or "USD"
        except Exception:
            return "USD"

    def _real_currency(self) -> str:
        if self.real is None:
            return "USD"
        return self.real._account_currency() or "USD"

    def _cached_real_balance_raw(self) -> str:
        if self.real is None:
            return ""
        snap = getattr(self.real, "_snapshot_cache", None)
        if not isinstance(snap, dict):
            return ""
        acct = snap.get("account_state")
        if not isinstance(acct, dict) or acct.get("balance") is None:
            return ""
        return str(acct["balance"]).strip()

    async def _fetch_real_balance_raw(self, *, force_refresh: bool = False) -> str:
        if self.real is None:
            return ""
        fetcher = getattr(self.real, "_get_snapshot_cached", None)
        if callable(fetcher):
            try:
                snap = await fetcher(force_refresh=force_refresh)
                if isinstance(snap, dict):
                    acct = snap.get("account_state")
                    if isinstance(acct, dict) and acct.get("balance") is not None:
                        return str(acct["balance"]).strip()
            except Exception as exc:
                logger.debug("Real balance snapshot fetch skipped: %s", exc)
        return self._cached_real_balance_raw()

    def _format_real_money_for_notification(self, raw_amount: str | None) -> tuple[str, str]:
        """Broker amount as a plain number plus the ISO currency of the active real account.

        Event text must follow the account currency (EUR, JPY, USC, ...), so the amount is not
        converted to USD. The currency code travels with the amount and the gateway formats it.
        Falls back to the USD conversion only when the account currency is unknown.
        """
        rate = self.account_rate_for_mode("real")
        acct_curr = self._real_currency()
        known = self.real is not None and bool(self.real._account_currency())
        unusable = ("", "USD" if rate is not None and not known else acct_curr)
        if raw_amount is None or str(raw_amount).strip() == "":
            return unusable
        try:
            dec = parse_decimal(str(raw_amount))
        except ValueError:
            return unusable
        if known:
            return (fmt_money(dec), acct_curr)
        if rate is not None:
            return (fmt_money(dec / rate), "USD")
        return (fmt_money(dec), acct_curr)

    def _compute_estimated_pnl_usd(
        self,
        *,
        instrument: str,
        side: str,
        volume: str,
        entry_price: str,
        exit_price: str,
        mode: str,
        commission_usd: str = "0",
        swap_usd: str = "0",
    ) -> str:
        if side not in ("buy", "sell") or not volume or not entry_price or not exit_price:
            return ""
        try:
            entry_p = parse_decimal(entry_price)
            exit_p = parse_decimal(exit_price)
            vol = parse_decimal(volume)
            if vol <= ZERO:
                return ""
            profile = get_instrument_profile(instrument)
            acct_type = self._account_type_for_mode(mode)
            eff_cs = (
                profile.effective_contract_size(acct_type)
                if acct_type != "unknown"
                else self.contract_size_for_mode(mode)
            )
            gross = (
                (exit_p - entry_p) * vol * eff_cs
                if side == "buy"
                else (entry_p - exit_p) * vol * eff_cs
            )
            comm = abs(parse_decimal(commission_usd or "0"))
            swap = parse_decimal(swap_usd or "0")
            return fmt_money(gross - comm + swap)
        except Exception:
            return ""

    def _classify_sltp_change(
        self,
        *,
        pos: Any,
        old_sl: str | None,
        new_sl: str | None,
        old_tp: str | None,
        new_tp: str | None,
        quote: TickSnapshot | None,
        account_type: str = "standard",
        account_rate: Decimal | None = Decimal(1),
        contract_size: Decimal | None = None,
        close_commission_usd: Decimal | None = None,
    ) -> tuple[str, str]:
        """Classify an SL/TP edit and estimate locked net PnL at the new SL."""
        old_sl_s = (old_sl or "").strip()
        new_sl_s = (new_sl or "").strip()
        old_tp_s = (old_tp or "").strip()
        new_tp_s = (new_tp or "").strip()
        sl_changed = old_sl_s != new_sl_s
        tp_removed = bool(old_tp_s) and not new_tp_s
        tp_changed = old_tp_s != new_tp_s

        locked_str = ""
        change_kind = "sltp_updated"
        try:
            inst = getattr(pos, "instrument", None) or self.active_instrument
            profile = get_instrument_profile(inst)
            eff_contract_size = (
                contract_size if contract_size is not None else profile.contract_size
            )
            entry = parse_decimal(pos.open_price)
            vol = parse_decimal(pos.volume)
            if account_rate is None:
                raise ValueError("Account currency conversion unavailable")
            usd_per_price = vol * eff_contract_size
            comm = parse_decimal(getattr(pos, "commission", "0") or "0") / account_rate
            swap = parse_decimal(getattr(pos, "swap", "0") or "0") / account_rate
            spread = quote.spread_usd if quote is not None else ZERO
            digits = quote.point_digits if quote is not None else profile.point_digits
            true_be, fee_buf = compute_true_breakeven(
                side=pos.side,
                open_price=entry,
                volume=vol,
                spread_usd=spread,
                commission_usd=comm,
                swap_usd=swap,
                contract_size=eff_contract_size,
                point_digits=digits,
                account_type=account_type,
                close_commission_usd=close_commission_usd,
                instrument=inst,
            )
            be_rel = (true_be - entry) if pos.side == "buy" else (entry - true_be)

            if new_sl_s:
                sl_dec = parse_decimal(new_sl_s)
                rel = (sl_dec - entry) if pos.side == "buy" else (entry - sl_dec)
                locked_net = rel * usd_per_price - fee_buf
                if sl_changed:
                    if rel > be_rel + profile.sl_plus_buffer and locked_net > ZERO:
                        change_kind = "sl_plus"
                        locked_str = fmt_money(locked_net)
                    elif rel >= be_rel:
                        change_kind = "break_even"
                    else:
                        change_kind = "sl_tighten"
                locked_str = fmt_money(locked_net)
        except Exception:
            logger.debug("Stop loss change could not be classified from prices", exc_info=True)

        if not sl_changed:
            if tp_removed:
                change_kind = "tp_removed"
            elif tp_changed:
                change_kind = "tp_adjusted"
        return change_kind, locked_str

    def _classify_sl_close_trigger(
        self,
        *,
        side: str,
        entry_price: str,
        exit_price: str,
        volume: str,
        net_pnl: str = "",
        commission: str = "0",
        swap: str = "0",
        quote: TickSnapshot | None = None,
        account_type: str = "standard",
        contract_size: Decimal | None = None,
        instrument: str | None = None,
    ) -> str:
        """Distinguish a Stop-Loss hit into 'sl', 'break_even' (BE+), or 'sl_plus'."""
        try:
            inst = instrument or self.active_instrument
            profile = get_instrument_profile(inst)
            eff_contract_size = (
                contract_size if contract_size is not None else profile.contract_size
            )
            entry = parse_decimal(entry_price)
            exit_p = parse_decimal(exit_price)
            vol = parse_decimal(volume) if volume else profile.volume_min
            comm = parse_decimal(commission or "0")
            sw = parse_decimal(swap or "0")
            spread = quote.spread_usd if quote is not None else ZERO
            digits = quote.point_digits if quote is not None else profile.point_digits
            true_be, _ = compute_true_breakeven(
                side=side,
                open_price=entry,
                volume=vol,
                spread_usd=spread,
                commission_usd=comm,
                swap_usd=sw,
                contract_size=eff_contract_size,
                point_digits=digits,
                account_type=account_type,
                instrument=inst,
            )
            rel = (exit_p - entry) if side == "buy" else (entry - exit_p)
            be_offset = abs(true_be - entry)
            net_dec = parse_decimal(net_pnl) if net_pnl else None

            if net_dec is not None and net_dec < ZERO:
                return "sl"
            if rel > be_offset + profile.sl_plus_buffer and (net_dec is None or net_dec > ZERO):
                return "sl_plus"
            if rel >= (ZERO if net_dec is not None else be_offset):
                return "break_even"
            return "sl"
        except Exception:
            try:
                net_dec = parse_decimal(net_pnl)
                if net_dec > Decimal("0.30"):
                    return "sl_plus"
                if net_dec >= ZERO:
                    return "break_even"
            except Exception:
                return "sl"
            return "sl"

    def _emit_sltp_notification(
        self,
        *,
        mode: str,
        pos: Any,
        old_sl: str | None,
        new_sl: str | None,
        old_tp: str | None,
        new_tp: str | None,
        quote: TickSnapshot | None,
        source: str,
        reason: str | None,
        cid: str,
        ack_status: str,
    ) -> None:
        old_sl_s = (old_sl or "").strip()
        new_sl_s = (new_sl or "").strip()
        old_tp_s = (old_tp or "").strip()
        new_tp_s = (new_tp or "").strip()
        if old_sl_s == new_sl_s and old_tp_s == new_tp_s:
            return
        change_kind, locked_str = self._classify_sltp_change(
            pos=pos,
            old_sl=old_sl_s,
            new_sl=new_sl_s,
            old_tp=old_tp_s,
            new_tp=new_tp_s,
            quote=quote,
            account_type=self._account_type_for_mode(mode),
            account_rate=self.account_rate_for_mode(mode),
            contract_size=self.contract_size_for_instrument(mode, getattr(pos, "instrument", None)),
            close_commission_usd=self.close_commission_usd_for_mode(
                mode, parse_decimal(pos.volume), instrument=getattr(pos, "instrument", None)
            ),
        )
        if source in AI_SOURCES and (
            ack_status == "confirmed" or (mode == "real" and ack_status == "accepted")
        ):
            pending = cid if ack_status == "accepted" else None
            if old_sl_s != new_sl_s:
                stop_kind: ChartActionKind = "sl"
                if change_kind == "break_even":
                    stop_kind = "break_even"
                elif change_kind == "sl_plus":
                    stop_kind = "sl_plus"
                self.chart_activity.record(
                    mode, pos.id, pos.instrument, pos.side, stop_kind,
                    f"sltp:{pos.id}:{cid}:sl", stop_loss=new_sl_s, request_id=pending,
                    previous_price=old_sl_s, price=new_sl_s,
                )
            if old_tp_s != new_tp_s:
                self.chart_activity.record(
                    mode, pos.id, pos.instrument, pos.side,
                    "tp" if new_tp_s else "remove_tp", f"sltp:{pos.id}:{cid}:tp",
                    request_id=pending,
                    previous_price=old_tp_s, price=new_tp_s,
                )
        cur_px = ""
        if quote is not None:
            px = quote.bid if pos.side == "buy" else quote.ask
            cur_px = fmt_price(px, quote.point_digits)
        elif getattr(pos, "current_price", None):
            cur_px = str(pos.current_price)

        self.notifier.emit(
            {
                "event": "sltp_modified",
                "mode": mode,
                "instrument": pos.instrument,
                "side": pos.side,
                "volume": pos.volume,
                "positionId": pos.id,
                "entryPrice": pos.open_price,
                "currentPrice": cur_px,
                "oldStopLoss": old_sl_s,
                "stopLoss": new_sl_s,
                "oldTakeProfit": old_tp_s,
                "takeProfit": new_tp_s,
                "floatingPnl": self.account_amount_usd(getattr(pos, "floating_pnl", None), mode),
                "lockedPnl": locked_str,
                # Both amounts above are normalised to USD, so the gateway must not guess.
                "currency": "USD",
                "changeKind": change_kind,
                "source": source,
                "reason": reason or "",
            },
            dedupe_key=f"sltp:{pos.id}:{cid}",
        )

    def _emit_demo_tick_notifications(
        self, sim_events: list[dict[str, Any]], *, quote: TickSnapshot | None = None
    ) -> None:
        quote = quote if quote is not None else self.market_data.latest_tick
        for ev in sim_events:
            kind = str(ev.get("event") or "")
            pos_id = str(ev.get("positionId") or "")
            trace_status = {
                "pending_filled": "filled",
                "pending_rejected": "rejected",
                "pending_cancelled": "cancelled",
                "sl_triggered": "closed",
                "tp_triggered": "closed",
                "stop_out": "closed",
            }.get(kind)
            if trace_status:
                self._trace(
                    "demo_sim", "position" if trace_status == "closed" else "order",
                    trace_status, order_id=ev.get("orderId"), position_id=pos_id or None,
                    timestamp=ev.get("timestamp"), reason=ev.get("reason") or kind,
                    price=(
                        ev.get("entryPrice") if trace_status == "filled"
                        else ev.get("exitPrice") or ev.get("price")
                    ),
                )
            if kind in ("pending_cancelled", "pending_rejected"):
                order_id = str(ev["orderId"])
                if kind == "pending_cancelled":
                    self.autopilot.record_pending_reap_feedback(
                        order_id=order_id,
                        side=str(ev.get("side") or ""),
                        price=str(ev.get("price") or "") or None,
                        reason=str(ev.get("reason") or "cancelled"),
                    )
                self.autopilot.forget_pending_order(order_id)
                if kind == "pending_cancelled":
                    self.chart_activity.record(
                        "demo_sim", order_id, str(ev["instrument"]), str(ev["side"]),
                        "order_cancelled", f"order_cancelled:{order_id}", price=str(ev["price"]),
                    )
            elif kind == "pending_filled":
                order_id = str(ev.get("orderId") or "")
                if order_id and pos_id:
                    self.origins.bind_order(order_id, str(pos_id))
                if order_id:
                    self.chart_activity.record(
                        "demo_sim", pos_id,
                        str(ev.get("instrument") or self.market_data.instrument),
                        str(ev.get("side") or ""), "open", f"open:{pos_id}",
                        price=str(ev.get("entryPrice") or ""),
                        stop_loss=str(ev.get("stopLoss") or ""),
                        take_profit=str(ev.get("takeProfit") or ""),
                        originating_order=order_id,
                    )
                self.autopilot.bind_position_context(
                    position_id=pos_id,
                    order_id=order_id or None,
                    entry_price=str(ev.get("entryPrice") or "") or None,
                    stop_loss=str(ev.get("stopLoss") or "") or None,
                    take_profit=str(ev.get("takeProfit") or "") or None,
                    side=str(ev.get("side") or "") or None,
                )
                if order_id:
                    self.autopilot.forget_pending_order(order_id)
                self.notifier.emit(
                    {
                        "event": "position_opened",
                        "mode": "demo_sim",
                        "instrument": ev.get("instrument") or self.market_data.instrument,
                        "side": ev.get("side") or "",
                        "volume": ev.get("volume") or "",
                        "positionId": pos_id,
                        "entryPrice": ev.get("entryPrice") or "",
                        "stopLoss": ev.get("stopLoss") or "",
                        "takeProfit": ev.get("takeProfit") or "",
                        "source": "pending",
                    },
                    dedupe_key=f"open:{pos_id}" if pos_id else None,
                )
            elif kind in ("sl_triggered", "tp_triggered", "stop_out"):
                src = kind.removesuffix("_triggered")
                trade_net = ev.get("tradeNetPnl", ev.get("netPnl"))
                trade_net_s = ""
                # Ledger amounts are in the demo account currency; the estimate below is USD.
                demo_notif_currency = self._demo_currency()
                if trade_net is not None and str(trade_net).strip() != "":
                    try:
                        trade_net_s = fmt_money(parse_decimal(str(trade_net)))
                    except ValueError:
                        trade_net_s = str(trade_net).strip()
                if not trade_net_s:
                    demo_notif_currency = "USD"
                    trade_net_s = self._compute_estimated_pnl_usd(
                        instrument=str(ev.get("instrument") or self.market_data.instrument),
                        side=str(ev.get("side") or ""),
                        volume=str(ev.get("volume") or ""),
                        entry_price=str(ev.get("entryPrice") or ""),
                        exit_price=str(ev.get("exitPrice") or ""),
                        mode="demo_sim",
                        commission_usd=str(ev.get("commission") or "0"),
                        swap_usd=str(ev.get("swap") or "0"),
                    )
                raw_bal = ev.get("balance")
                bal_s = ""
                if raw_bal is not None and str(raw_bal).strip() != "":
                    try:
                        bal_s = fmt_money(parse_decimal(str(raw_bal)))
                    except ValueError:
                        bal_s = str(raw_bal).strip()
                if kind == "sl_triggered":
                    close_trigger = self._classify_sl_close_trigger(
                        side=str(ev.get("side") or ""),
                        entry_price=str(ev.get("entryPrice") or ""),
                        exit_price=str(ev.get("exitPrice") or ""),
                        volume=str(ev.get("volume") or ""),
                        net_pnl=trade_net_s,
                        contract_size=self.contract_size_for_instrument(
                            "demo_sim", str(ev.get("instrument") or "") or None
                        ),
                        commission=str(ev.get("commission") or "0"),
                        swap=str(ev.get("swap") or "0"),
                        quote=quote,
                        account_type=self._account_type_for_mode("demo_sim"),
                        instrument=str(ev.get("instrument") or self.market_data.instrument),
                    )
                elif kind == "tp_triggered":
                    close_trigger = "tp"
                else:
                    close_trigger = "stop_out"
                self.autopilot.record_close_hint(pos_id, close_kind=src, reason=kind)
                self.autopilot.record_position_close_event(
                    mode="demo_sim",
                    position_id=pos_id,
                    side=str(ev.get("side") or ""),
                    exit_price=str(ev.get("exitPrice") or ""),
                    pnl_usd=trade_net_s or trade_net,
                    reason=kind,
                    quote=quote,
                    instrument=str(ev.get("instrument") or "") or None,
                )
                self.chart_activity.record(
                    "demo_sim", pos_id, str(ev.get("instrument") or self.market_data.instrument),
                    str(ev.get("side") or ""), "close", f"close:{pos_id}:{kind}", ai_only=True,
                    price=str(ev.get("exitPrice") or ""),
                )
                self.notifier.emit(
                    {
                        "event": "position_closed",
                        "mode": "demo_sim",
                        "instrument": ev.get("instrument") or self.market_data.instrument,
                        "side": ev.get("side") or "",
                        "volume": ev.get("volume") or "",
                        "positionId": pos_id,
                        "entryPrice": ev.get("entryPrice") or "",
                        "exitPrice": ev.get("exitPrice") or "",
                        "netPnl": trade_net_s,
                        "balance": bal_s,
                        "currency": demo_notif_currency,
                        "source": src,
                        "closeTrigger": close_trigger,
                        "reason": kind,
                    },
                    dedupe_key=f"close:{pos_id}" if pos_id else None,
                )
            elif kind == "margin_call":
                self.notifier.emit(
                    {
                        "event": "margin_call",
                        "mode": "demo_sim",
                        "marginLevelPct": str(ev.get("marginLevelPct") or ""),
                        "marginCallLevelPct": str(ev.get("marginCallLevelPct") or ""),
                        "equity": str(ev.get("equity") or ""),
                        "currency": self._demo_currency(),
                    },
                    dedupe_key=f"margin_call:demo:{ev.get('marginLevelPct')}",
                )

    async def _on_tick(self, tick: TickSnapshot) -> None:
        sim_events: list[dict[str, Any]] = []
        is_demo = self.active_mode == "demo_sim"
        if is_demo:
            validate_pending = self.autopilot.prepare_demo_pending_validation(tick)
            sim_events = (
                await self.demo.on_tick(tick, validate_pending=validate_pending)
                if validate_pending is not None
                else await self.demo.on_tick(tick)
            )
            if sim_events:
                self._emit_demo_tick_notifications(sim_events)
        # Wake the AI on urgent position events and enforce daily-loss / wind-down transitions
        await self.autopilot.on_tick(
            tick, pending_validated=is_demo and self.active_mode == "demo_sim"
        )
        if self.active_mode == "real":
            await self._poll_real_positions_for_closes(tick)
        if any(
            ev.get("event") in ("sl_triggered", "tp_triggered", "stop_out")
            for ev in sim_events
        ):
            await self.autopilot.sync_trade_journal()
            await self.autopilot._broadcast_state()
        elif any(ev.get("event") == "pending_cancelled" for ev in sim_events):
            await self.autopilot._broadcast_state()

    # -- trading account lifecycle (multi-account) ---------------------------

    def _build_real_adapter(self, creds: AccountCredentials) -> ExnessRealAdapter:
        """Create an unconnected adapter for ``creds`` (raises ValueError on a bad key)."""
        private_key = load_ed25519_private_key(creds.api_secret)
        rest = ExnessRestClient(
            discovery_base_url=creds.discovery_base_url,
            api_key=creds.api_key,
            private_key=private_key,
            account_id=creds.account_id,
            proxy_url=self.settings.egress_proxy_url,
            transport=self._exness_transport,
        )
        adapter = ExnessRealAdapter(
            rest,
            store=self.store,
            account_type=creds.account_type_hint,
            account_units_per_usd=creds.account_units_per_usd,
            rate_currency=creds.currency if creds.account_units_per_usd else "",
        )
        adapter.history_hint_provider = self.history_close_hints
        adapter.deviation_provider = self._pro_deviation_points
        adapter.quote_provider = lambda: self.market_data.latest_tick
        adapter.spec_provider = self.broker_spec
        adapter.instrument_quote_provider = self.quote_for_instrument
        return adapter

    def _install_credentials(
        self, creds: AccountCredentials, *, activate_scope: bool = True
    ) -> bool:
        """Synchronously adopt ``creds`` as the active account (no network I/O)."""
        try:
            adapter = self._build_real_adapter(creds)
        except Exception as exc:
            logger.warning(
                "Failed to initialize Exness adapter for account %s (staying demo_sim): %s",
                creds.account_key, type(exc).__name__,
            )
            self._account_status = "error"
            self._account_error = "Format API secret akun tidak valid."
            return False
        self.real = adapter
        self.active_credentials = creds
        self._account_status = "connecting"
        self._account_error = None
        if activate_scope:
            self.store.activate_account_scope(creds.account_key)
        return True

    def _pro_deviation_points(self, symbol: str) -> int | None:
        """Pro instant execution deviation: factor x maxChasePrice, in broker points."""
        canon = normalize_instrument(symbol)
        limits = self.store.get_risk_limits(instrument=canon)
        profile = get_instrument_profile(canon)
        inst = limits.instruments.get(canon)
        chase = (
            _opt_positive(inst.max_chase_price if inst else limits.max_chase_price)
            or _opt_positive(inst.max_entry_drift_price if inst else limits.max_entry_drift_price)
            or profile.default_max_entry_drift
        )
        digits = profile.point_digits
        if self.real is not None:
            spec = self.real.rest.instrument_spec
            if spec.instrument.upper() == symbol.upper():
                digits = spec.point_digits
            elif canon in self._symbol_specs:
                digits = self._symbol_specs[canon].point_digits
        return pro_open_deviation_points(chase, limits.pro_deviation_factor, digits)

    async def _bootstrap_real(self, adapter: ExnessRealAdapter) -> _RealBootstrap:
        """Discovery -> limits -> account -> real symbol list -> specs (read-only)."""
        rest = adapter.rest
        await rest.discover_access_point()
        await rest.fetch_limits()
        await rest.get_account_details()
        available = await rest.list_instruments()
        symbols: dict[str, str] = {}
        for canon in SUPPORTED_INSTRUMENTS:
            sym = pick_broker_symbol(canon, available)
            if sym is not None:
                symbols[canon] = sym
        if not symbols:
            raise ExnessError(
                f"Akun Exness {rest.account_id} tidak memiliki simbol yang didukung "
                f"({', '.join(SUPPORTED_INSTRUMENTS)})",
                http_status=404,
                code=4000,
                error_message="MARKET_INSTRUMENT_NOT_FOUND",
            )
        active = normalize_instrument(self.active_instrument)
        target = active if active in symbols else next(iter(symbols))
        spec = await rest.get_instrument_conditions(symbols[target])
        specs: dict[str, InstrumentSpec] = {target: spec}
        for canon, sym in symbols.items():
            if canon == target:
                continue
            try:
                specs[canon], _ = await rest.fetch_instrument_conditions(sym)
            except ExnessAuthError:
                raise
            except (ExnessError, ValueError) as exc:
                logger.info("Spec for %s unavailable on this account: %s", sym, exc)
        return _RealBootstrap(target, spec, available, symbols, specs)

    def _apply_bootstrap(self, boot: _RealBootstrap, *, reset_feed: bool) -> None:
        self._broker_symbols = list(boot.available)
        self._symbol_map = dict(boot.symbols)
        self._symbol_specs = dict(boot.specs)
        if normalize_instrument(self.active_instrument) != boot.canonical:
            logger.warning(
                "Active instrument %s is not offered by this account; switching to %s",
                self.active_instrument, boot.canonical,
            )
            self.store.set_instrument(boot.canonical)
            self.store.sync_active_instrument_risk_limits(boot.canonical)
            try:
                self.demo.sync_instrument(boot.canonical)
            except Exception as exc:
                logger.warning("Demo instrument sync skipped: %s", exc)
            reset_feed = True
        if reset_feed:
            self.market_data.reset(boot.spec.instrument, boot.spec.point_digits)
        else:
            self.market_data.instrument = boot.spec.instrument

    async def _start_ws(self, instrument: str) -> None:
        if self.real is None:
            return
        if self.ws_client is not None:
            await self.ws_client.stop()
        self.ws_client = ExnessWsClient(
            rest_client=self.real.rest,
            on_tick=self.market_data.publish_tick,
            on_event=self._on_exness_event,
            on_reconnect=self._reconcile_real_startup,
            ws_connect=self._ws_connect,
        )
        self.ws_client.on_extra_tick = self._on_extra_stream_tick
        self.ws_client.digits_provider = self._broker_symbol_digits
        await self.ws_client.set_extra_symbols(self._wanted_extra_symbols(instrument))
        await self.ws_client.start(instrument)

    # -- live multi-instrument (one ticks WebSocket, per-symbol broker spec) -------------------

    def _broker_symbol_digits(self, symbol: str) -> int | None:
        if not is_supported_instrument(symbol):
            return None
        canon = normalize_instrument(symbol)
        mapped = self._symbol_map.get(canon)
        if mapped is None or mapped.casefold() != symbol.casefold():
            return None  # a symbol this account did not map: never priced
        spec = self.broker_spec(canon)
        return spec.point_digits if spec is not None else get_instrument_profile(canon).point_digits

    def _wanted_extra_symbols(self, active_symbol: str | None = None) -> list[str]:
        """Broker symbols streamed besides the active one: every mapped symbol."""
        active = normalize_instrument(active_symbol or self.market_data.instrument)
        return [
            sym
            for canon, sym in self._symbol_map.items()
            if canon != active
        ]

    async def sync_instrument_streams(self) -> None:
        if self.ws_client is None:
            return
        try:
            await self.ws_client.set_extra_symbols(self._wanted_extra_symbols())
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("extra tick subscription sync skipped: %s", exc)

    async def _on_extra_stream_tick(self, tick: TickSnapshot) -> None:
        canon = normalize_instrument(tick.instrument)
        if self._is_active_instrument(canon):
            return
        await self.ingest_instrument_quote(
            dataclasses.replace(tick, instrument=canon), streamed=True
        )

    def broker_spec(self, instrument: str) -> InstrumentSpec | None:
        """Broker spec of a canonical instrument on the connected account (None if unknown)."""
        if not is_supported_instrument(instrument):
            return None
        canon = normalize_instrument(instrument)
        if self.real is not None:
            active = self.real.rest.instrument_spec
            if normalize_instrument(active.instrument) == canon and self._is_active_instrument(
                canon
            ):
                return active
        spec = self._symbol_specs.get(canon)
        if spec is not None and normalize_instrument(spec.instrument) == canon:
            return spec
        return None

    def lot_rules(self, instrument: str, mode: str | None = None) -> dict[str, Decimal]:
        """volume min / step / max for sizing: the broker spec in live (stricter of broker and
        profile), the instrument profile otherwise (the demo simulator's own rules)."""
        prof = get_instrument_profile(instrument)
        rules = {
            "volume_min": prof.volume_min,
            "volume_step": prof.volume_step,
            "volume_max": prof.volume_max,
        }
        eff_mode = mode or self.active_mode
        if eff_mode == "real":
            spec = self.broker_spec(instrument)
            if spec is not None:
                rules = {
                    "volume_min": max(spec.volume_min, prof.volume_min),
                    "volume_step": max(spec.volume_step, prof.volume_step),
                    "volume_max": min(spec.volume_max, prof.volume_max),
                }
        return rules

    def live_multi_instrument_state(self) -> dict[str, Any]:
        stored = self.pybots.store.get_setting(LIVE_MULTI_SETTING_KEY, None)
        return {
            "enabled": True,
            "envEnabled": True,
            "runtimeEnabled": True,
            "updatedAt": stored.get("updatedAt") if isinstance(stored, dict) else None,
            "updatedBy": stored.get("updatedBy") if isinstance(stored, dict) else None,
            "reason": stored.get("reason") if isinstance(stored, dict) else None,
            "env": "PYBOTS_LIVE_MULTI_INSTRUMENT",
        }

    def live_multi_instrument_enabled(self) -> bool:
        return True

    def set_live_multi_instrument(
        self, enabled: bool, *, by: str, reason: str | None = None
    ) -> dict[str, Any]:
        """Backwards-compatible no-op toggle; live multi-instrument is always enabled."""
        self.pybots.store.set_setting(
            LIVE_MULTI_SETTING_KEY,
            {
                "enabled": True,
                "updatedAt": utc_now().isoformat(),
                "updatedBy": by,
                "reason": (reason or "").strip() or None,
            },
        )
        self._live_symbol_checks.clear()  # re-verify every symbol on next live order
        state = self.live_multi_instrument_state()
        self.store.append_audit(
            "pybots.live_multi_instrument.set",
            {
                "enabled": True,
                "requested": bool(enabled),
                "effective": state["enabled"],
                "by": by,
                "reason": state["reason"],
            },
        )
        return state

    def live_symbol_check(self, instrument: str) -> dict[str, Any] | None:
        entry = self._live_symbol_checks.get(normalize_instrument(instrument))
        if entry is None:
            return None
        ts, ok, why, details = entry
        return {"ok": ok, "reason": why or None, "ageSeconds": round(monotonic() - ts, 1),
                **details}

    async def verify_live_symbol(self, instrument: str, *, force: bool = False) -> str | None:
        """Re-read the broker spec of a non-active symbol (getInstrumentCondition) before a
        live order and compare it with what the engine trades with. None = verified.

        Checks (official InstrumentConditionResponse fields only): the response names the
        mapped symbol, ``trade_mode`` is exactly ``enabled`` (TradeMode enum), and
        ``contract_size`` / ``volume_min`` / ``volume_step`` / ``volume_max`` /
        ``point_digits`` are present and equal to the cached spec the orders are built from.
        Anything missing or different refuses the order (fail closed)."""
        canon = normalize_instrument(instrument)
        now_m = monotonic()
        cached = self._live_symbol_checks.get(canon)
        if cached is not None and not force:
            ttl = LIVE_SYMBOL_CHECK_OK_SECONDS if cached[1] else LIVE_SYMBOL_CHECK_FAIL_SECONDS
            if now_m - cached[0] < ttl:
                return None if cached[1] else cached[2]
        async with self._live_symbol_check_lock:
            symbol = self._symbol_map.get(canon)
            known = self._symbol_specs.get(canon)
            why: str | None = None
            details: dict[str, Any] = {"symbol": symbol}
            if self.real is None or symbol is None:
                why = f"SYMBOL_NOT_MAPPED:{canon}"
            elif known is None:
                why = f"SYMBOL_SPEC_MISSING:{canon}"
            else:
                try:
                    fresh, raw = await self.real.rest.fetch_instrument_conditions(symbol)
                except Exception as exc:
                    why = f"SYMBOL_SPEC_UNVERIFIED:{canon}:{type(exc).__name__}"
                    fresh, raw = None, {}
                if fresh is not None:
                    why = _live_spec_mismatch(canon, symbol, known, fresh, raw)
                    details.update(
                        {
                            "tradeMode": raw.get("trade_mode"),
                            "contractSize": raw.get("contract_size"),
                            "volumeMin": raw.get("volume_min"),
                            "volumeStep": raw.get("volume_step"),
                            "volumeMax": raw.get("volume_max"),
                            "pointDigits": raw.get("point_digits"),
                            "execMode": raw.get("exec_mode"),
                        }
                    )
            self._live_symbol_checks[canon] = (monotonic(), why is None, why or "", details)
            self.store.append_audit(
                "pybots.live_symbol.verified" if why is None else "pybots.live_symbol.rejected",
                {"instrument": canon, "reason": why, **details},
            )
            return why

    def live_cross_problem(self, instrument: str) -> str | None:
        """Synchronous reason a NEW live order on a non-active ``instrument`` is impossible
        right now (mapping, spec, account mode, quote/stream availability)."""
        canon = normalize_instrument(instrument)
        if canon not in self._symbol_map:
            return f"SYMBOL_NOT_MAPPED:{canon}"
        if self.broker_spec(canon) is None:
            return f"SYMBOL_SPEC_MISSING:{canon}"
        settings = getattr(self.real.rest, "_account_settings", {}) if self.real else {}
        if str(settings.get("account_status") or "").lower() == "close_only":
            return "ACCOUNT_CLOSE_ONLY"
        if str(settings.get("trade_mode") or "enabled").lower() == "trading_disabled":
            return "ACCOUNT_TRADING_DISABLED"
        if self._live_feed_ok(canon):
            self._no_stream_since.pop(canon, None)
            return None
        # Grace window: a gap between ticks or a reconnect blip must not flip the bot to shadow.
        # Order-time checks still refuse a stale quote (STALE_QUOTE), so this only keeps the
        # executable state steady.
        since = self._no_stream_since.setdefault(canon, monotonic())
        if monotonic() - since < WS_STREAM_GRACE_SECONDS:
            return None
        return f"NO_LIVE_STREAM:{canon}"

    def _live_feed_ok(self, canon: str) -> bool:
        ws = self.ws_client
        symbol = self._symbol_map[canon]
        if ws is not None and (ws.extra_streamed(symbol) or self.instrument_stream_live(canon)):
            return True
        quote = self._instrument_quotes.get(canon)
        if quote is not None and quote.source in ("exness_ws", "exness_rest"):
            max_age = self.store.get_risk_limits(instrument=canon).max_quote_age_ms
            if not quote.is_stale(max_age):
                return True
        return False

    async def _live_cross_order_problem(
        self, instrument: str, quote: TickSnapshot | None
    ) -> str | None:
        why = self.live_cross_problem(instrument)
        if why:
            return why
        canon = normalize_instrument(instrument)
        if quote is None:
            return f"MISSING_QUOTE:{canon}"
        if quote.source not in ("exness_ws", "exness_rest"):
            return f"QUOTE_NOT_STREAMED:{canon}:{quote.source}"
        return None

    async def _connect_exness_once(self) -> bool:
        if self.real is None:
            return True
        self._account_status = "connecting"
        try:
            boot = await self._bootstrap_real(self.real)
        except Exception as exc:
            self._account_status = "error"
            self._account_error = describe_account_error(exc)
            raise
        self._apply_bootstrap(boot, reset_feed=False)
        self.demo.set_historical_candles_provider(self.real.get_candles)
        await self._reconcile_real_startup()
        await self._start_ws(boot.spec.instrument)
        self._ensure_instrument_quote_loop()
        self._account_status = "connected"
        self._account_error = None
        return True

    async def _retry_exness_connect_loop(self) -> None:
        backoff = 5.0
        while True:
            await asyncio.sleep(backoff)
            try:
                if self.real is None and self.gateway_accounts is not None:
                    creds = await self.gateway_accounts.fetch_active()
                    if creds is None:
                        creds = env_credentials(self.settings)
                    if creds is None:
                        self._account_status = "not_configured"
                        return
                    if not self._install_credentials(creds):
                        return
                if self.real is None:
                    return
                if await self._connect_exness_once():
                    logger.info("Exness background reconnect succeeded")
                    return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Exness background reconnect attempt failed: %s", exc)
                backoff = min(backoff * 2.0, 60.0)

    def _schedule_connect_retry(self) -> None:
        if self._exness_connect_task is None or self._exness_connect_task.done():
            self._exness_connect_task = asyncio.create_task(
                self._retry_exness_connect_loop(), name="exness-bootstrap-retry"
            )

    async def _resolve_startup_account(self) -> None:
        """Pick the startup account: Gateway active account, else EXN_* secrets."""
        if self.gateway_accounts is None:
            return
        env_creds = env_credentials(self.settings)
        try:
            creds = await self.gateway_accounts.fetch_active()
        except CredentialSourceError as exc:
            last = self.store.active_account_key
            if env_creds is not None and (not last or last == env_creds.account_key):
                logger.warning("Gateway registry unavailable (%s); using EXN_* secrets", exc)
                await self._replace_unconnected_account(env_creds)
                return
            logger.warning(
                "Gateway registry unavailable (%s); last active account %s needs it, retrying",
                exc, last or "-",
            )
            await self._drop_unconnected_account()
            self._account_status = "error"
            self._account_error = describe_account_error(exc)
            self._schedule_connect_retry()
            return
        if creds is not None:
            await self._replace_unconnected_account(creds)
        elif env_creds is not None:
            await self._replace_unconnected_account(env_creds)
        else:
            await self._drop_unconnected_account()

    async def _drop_unconnected_account(self) -> None:
        old = self.real
        self.real = None
        self.active_credentials = None
        if old is not None:
            await old.rest.aclose()

    async def _replace_unconnected_account(self, creds: AccountCredentials) -> None:
        """Adopt ``creds`` before any broker connection exists (startup only)."""
        if self._same_credentials(self.active_credentials, creds) and self.real is not None:
            self.store.activate_account_scope(creds.account_key)
            return
        await self._drop_unconnected_account()
        self._install_credentials(creds)

    async def _run_demo_swap_loop(self) -> None:
        """Apply Exness-mirrored daily overnight swap at 22:00 UTC (triple swap on Wednesday)."""
        while True:
            try:
                now_utc = utc_now()
                if (
                    self.active_mode == "demo_sim"
                    and now_utc.weekday() < 5
                    and now_utc.hour >= 22
                ):
                    today_iso = now_utc.date().isoformat()
                    last_swap = self.pybots.store.get_setting("demo_last_swap_utc_date", "")
                    if last_swap != today_iso:
                        triple = now_utc.weekday() == 2
                        total = self.demo.apply_daily_swap(triple_swap_day=triple)
                        self.pybots.store.set_setting("demo_last_swap_utc_date", today_iso)
                        logger.info(
                            "Demo daily swap applied date=%s triple=%s total=%s",
                            today_iso,
                            triple,
                            total,
                        )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Demo daily swap check failed: %s", exc)
            await asyncio.sleep(60.0)

    async def _run_instrument_quote_loop(self) -> None:
        """Keep every mapped non-active instrument's quote fresh, independent of bot cycles:
        the WebSocket feeds it, and ``refresh_instrument_quote`` falls back to a REST poll
        whenever that stream is quiet. Without this the quote only moved when a bot happened to
        ask for it, so its age followed the bot cycle interval."""
        while True:
            try:
                if self.real is not None and self._symbol_map:
                    targets = [
                        c for c in list(self._symbol_map) if not self._is_active_instrument(c)
                    ]
                    await self._resubscribe_silent_symbols()
                    if targets:
                        await asyncio.gather(
                            *(self.refresh_instrument_quote(c) for c in targets),
                            return_exceptions=True,
                        )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover - defensive
                logger.debug("instrument quote loop iteration skipped: %s", exc)
            await asyncio.sleep(INSTRUMENT_QUOTE_LOOP_SECONDS)

    async def _resubscribe_silent_symbols(self) -> None:
        ws = self.ws_client
        silent_fn = getattr(ws, "silent_extra_symbols", None)
        if ws is None or not callable(silent_fn):
            return
        silent = []
        for sym in silent_fn(WS_SYMBOL_SILENCE_SECONDS):
            try:
                if evaluate_market_hours(sym).is_open:
                    silent.append(sym)
            except Exception:  # pragma: no cover - defensive
                silent.append(sym)
        if silent:
            logger.info("Exness ticks WS silent for %s; re-sending subscription", silent)
            await ws.resubscribe_extras()

    def _ensure_instrument_quote_loop(self) -> None:
        if self._instrument_quote_task is None or self._instrument_quote_task.done():
            self._instrument_quote_task = asyncio.create_task(
                self._run_instrument_quote_loop(), name="instrument-quote-feed"
            )

    async def start(self) -> None:
        """Start the AI Autopilot loop (auto-resumes if persisted ON) and connect Exness."""
        await self._resolve_startup_account()
        self.autopilot.start_background_loop()
        self.backtest.start()
        await self.pybots.start()
        if self._demo_swap_task is None or self._demo_swap_task.done():
            self._demo_swap_task = asyncio.create_task(
                self._run_demo_swap_loop(), name="demo-daily-swap"
            )
        if self.real is None:
            logger.info("Exness credentials not configured; running smoothly in demo_sim mode")
            return
        try:
            await self._connect_exness_once()
        except Exception as exc:
            logger.warning(
                "Exness startup connect failed (demo_sim available; retrying in background): %s",
                exc,
            )
            self._schedule_connect_retry()

    async def stop(self) -> None:
        if self._instrument_quote_task is not None:
            self._instrument_quote_task.cancel()
            try:
                await self._instrument_quote_task
            except asyncio.CancelledError:
                pass
            self._instrument_quote_task = None
        if self._demo_swap_task is not None:
            self._demo_swap_task.cancel()
            try:
                await self._demo_swap_task
            except asyncio.CancelledError:
                pass
            self._demo_swap_task = None
        if self._exness_connect_task is not None:
            self._exness_connect_task.cancel()
            try:
                await self._exness_connect_task
            except asyncio.CancelledError:
                pass
            self._exness_connect_task = None
        await self.autopilot.stop_background_loop()
        await self.pybots.stop()
        await self.backtest.stop()
        await self.notifier.drain()
        if self.ws_client is not None:
            await self.ws_client.stop()
        if self.real is not None:
            await self.real.rest.aclose()

    def _reset_account_runtime_state(self) -> None:
        """Forget every in-memory trace of the previous account (broker positions untouched)."""
        self._known_real_positions.clear()
        self._missing_real_positions.clear()
        self._close_intents.clear()
        self._real_positions_seeded = False
        self._last_real_position_poll_at = 0.0
        self.hmr_active = False
        self._pivot_cache = None
        self._symbol_quote_cache.clear()
        self.demo.clear_candles_cache()
        self.autopilot.reset_for_account_switch()
        invalidate_indicator_settings_cache()

    @staticmethod
    def _same_credentials(a: AccountCredentials | None, b: AccountCredentials) -> bool:
        return a is not None and (
            a.account_key, a.account_id, a.api_key, a.api_secret, a.discovery_base_url,
            a.account_type_hint,
        ) == (
            b.account_key, b.account_id, b.api_key, b.api_secret, b.discovery_base_url,
            b.account_type_hint,
        )

    def _refresh_account_rate(self, creds: AccountCredentials) -> None:
        """Same account re-activated: adopt the gateway FX rate without swapping the broker."""
        adapter = self.real
        if adapter is None or not hasattr(adapter, "update_configured_rate"):
            return
        try:
            adapter.update_configured_rate(
                creds.account_units_per_usd,
                creds.currency if creds.account_units_per_usd else "",
            )
        except ValueError:
            logger.warning("Ignoring invalid FX rate for account %s", creds.account_key)
            return
        self.active_credentials = creds

    async def switch_active_account(self, gateway_account_id: str) -> dict[str, Any]:
        """Activate a Gateway registry account: fetch credentials, then hot-swap the broker."""
        if self.gateway_accounts is None:
            raise AccountSwitchError(
                "Registry akun Gateway belum dikonfigurasi di trading engine.",
                status=503, code="account_registry_unavailable",
            )
        try:
            creds = await self.gateway_accounts.fetch(gateway_account_id)
        except ValueError as exc:
            raise AccountSwitchError(str(exc), status=400, code="invalid_account_id") from exc
        except CredentialSourceError as exc:
            raise AccountSwitchError(describe_account_error(exc), status=502) from exc
        if creds is None:
            raise AccountSwitchError(
                "Akun tidak ditemukan di registry Gateway.", status=404, code="account_not_found"
            )
        return await self.activate_credentials(creds)

    async def activate_credentials(self, creds: AccountCredentials) -> dict[str, Any]:
        """Hot-swap the active Exness account without closing any position.

        The new account is fully bootstrapped (discovery, account, symbols, specs) *before*
        the old one is torn down, so a failed switch leaves the current account untouched.
        """
        async with self._account_switch_lock:
            if self._same_credentials(self.active_credentials, creds) and self.real is not None:
                self._refresh_account_rate(creds)
                if self._account_status != "connected":
                    await self._connect_exness_once()
                return self.account_view()
            try:
                adapter = self._build_real_adapter(creds)
            except ValueError as exc:
                raise AccountSwitchError(
                    "Format API secret akun tidak valid.", status=422, code="invalid_credentials"
                ) from exc
            try:
                boot = await self._bootstrap_real(adapter)
            except Exception as exc:
                await adapter.rest.aclose()
                status = 404 if isinstance(exc, ExnessError) and exc.http_status == 404 else 502
                raise AccountSwitchError(describe_account_error(exc), status=status) from exc

            previous_key = self.active_credentials.account_key if self.active_credentials else ""
            logger.info(
                "Switching trading account %s -> %s", previous_key or "-", creds.account_key
            )
            # Gracefully stop everything bound to the old account; positions stay open.
            await self.autopilot.pause_for_account_switch()
            async with self._order_entry_lock:
                if self._exness_connect_task is not None:
                    self._exness_connect_task.cancel()
                    try:
                        await self._exness_connect_task
                    except (asyncio.CancelledError, Exception) as exc:
                        logger.debug("Reconnect task stopped for account switch: %r", exc)
                    self._exness_connect_task = None
                if self.ws_client is not None:
                    await self.ws_client.stop()
                    self.ws_client = None
                old = self.real
                self.real = adapter
                self.active_credentials = creds
                if old is not None:
                    await old.rest.aclose()
                scope = self.store.activate_account_scope(creds.account_key)
                self._reset_account_runtime_state()
                self._apply_bootstrap(boot, reset_feed=True)
                self.demo.set_historical_candles_provider(adapter.get_candles)
                try:
                    await self._reconcile_real_startup()
                except Exception as exc:
                    logger.warning("Post-switch reconciliation failed: %s", exc)
                await self._start_ws(boot.spec.instrument)
                self._account_status = "connected"
                self._account_error = None
            self.autopilot.start_background_loop()
            self.store.append_audit(
                "trading.account.switched",
                {
                    "from": previous_key or None,
                    "to": creds.account_key,
                    "source": creds.source,
                    "restoredScope": bool(scope.get("restored")),
                    "instrument": boot.spec.instrument,
                },
            )
            status = self.get_status()
            await self.broadcast_ws_event(
                {"type": "status", "status": status.model_dump(mode="json", by_alias=True)}
            )
            return self.account_view()

    async def deactivate_account(self) -> dict[str, Any]:
        """Detach the active Exness account (registry has no active account any more).

        Stops the Autopilot loop and the account's WS streams, closes the broker client and
        returns the engine to ``demo_sim``. Positions stay open at the broker. The account's
        persisted limits and Autopilot config stay in the ledger scope and come back on the
        next activation of that account.
        """
        async with self._account_switch_lock:
            if self.real is None and self.active_credentials is None:
                return self.account_view()
            previous_key = self.active_credentials.account_key if self.active_credentials else ""
            logger.info("Deactivating trading account %s", previous_key or "-")
            await self.autopilot.pause_for_account_switch()
            async with self._order_entry_lock:
                if self._exness_connect_task is not None:
                    self._exness_connect_task.cancel()
                    try:
                        await self._exness_connect_task
                    except (asyncio.CancelledError, Exception) as exc:
                        logger.debug("Reconnect task stopped for deactivation: %r", exc)
                    self._exness_connect_task = None
                if self.ws_client is not None:
                    await self.ws_client.stop()
                    self.ws_client = None
                await self._drop_unconnected_account()
                if self.store.get_autopilot_config().enabled:
                    self.store.set_autopilot_enabled(False, reason="account_deactivated")
                if self.active_mode != "demo_sim":
                    self.store.set_mode("demo_sim")
                self._reset_account_runtime_state()
                self._broker_symbols = []
                self._symbol_map = {}
                self._symbol_specs = {}
                self._account_status = "not_configured"
                self._account_error = None
            self.autopilot.start_background_loop()
            self.store.append_audit(
                "trading.account.deactivated", {"from": previous_key or None}
            )
            status = self.get_status()
            await self.broadcast_ws_event(
                {"type": "status", "status": status.model_dump(mode="json", by_alias=True)}
            )
            return self.account_view()

    def _connection_status(self) -> str:
        if self.real is None:
            return "error" if self._account_status == "error" else "not_configured"
        if self._account_status == "error":
            return "error"
        if self.real.rest.access_point is None:
            return "connecting"
        if self.ws_client is not None and not self.ws_client.ticks_connected:
            return "reconnecting"
        return "connected"

    def account_view(self) -> dict[str, Any]:
        """Engine view of the active trading account (no secrets)."""
        creds = self.active_credentials
        real = self.real
        tick = self.market_data.latest_tick
        last_tick_at = tick.observed_at if tick is not None and tick.source == "exness_ws" else None
        stale = (
            last_tick_at is None
            or (utc_now() - last_tick_at).total_seconds() > FEED_STALE_SECONDS
        )
        settings_map: dict[str, Any] = dict(real.rest._account_settings) if real else {}
        leverage: int | None = None
        if settings_map.get("leverage"):
            try:
                raw_lev = str(settings_map["leverage"]).split(":")[-1]
                leverage = int(raw_lev)
            except ValueError:
                leverage = None
        account_type = real.account_type if real is not None else None
        mc, so = margin_levels(settings_map, account_type or "standard")
        return {
            "gatewayAccountId": (creds.gateway_account_id or None) if creds else None,
            "accountKey": creds.account_key if creds else None,
            "alias": (creds.alias or None) if creds else None,
            "source": creds.source if creds else None,
            "accountIdMasked": creds.masked_account_id if creds else None,
            "accountType": account_type,
            "accountTypeHint": (creds.account_type_hint or None) if creds else None,
            "currency": (str(settings_map.get("currency") or "").upper() or None),
            "leverage": leverage,
            "marginCallPct": mc if real is not None else None,
            "stopOutPct": so if real is not None else None,
            "connectionStatus": self._connection_status(),
            "lastError": self._account_error,
            "lastTickAt": last_tick_at.isoformat() if last_tick_at else None,
            "feedStale": stale,
            "instrument": self.market_data.instrument,
            "mode": self.active_mode,
            "symbols": [
                self._symbol_map[c] for c in SUPPORTED_INSTRUMENTS if c in self._symbol_map
            ],
            "wsTicksConnected": bool(self.ws_client and self.ws_client.ticks_connected),
            "wsEventsConnected": bool(self.ws_client and self.ws_client.events_connected),
        }

    async def _symbol_quote(self, canon: str, symbol: str, digits: int) -> dict[str, Any]:
        tick = self.market_data.latest_tick
        if (
            tick is not None
            and tick.source == "exness_ws"
            and tick.instrument.upper() == symbol.upper()
        ):
            return {
                "bid": fmt_price(tick.bid, digits),
                "ask": fmt_price(tick.ask, digits),
                "spread": fmt_price(tick.spread_price, digits),
                "spreadPoints": str(int(tick.spread_points)),
                "quoteAt": tick.observed_at.isoformat(),
                "quoteSource": "exness_ws",
            }
        cached = self._symbol_quote_cache.get(canon)
        now_m = monotonic()
        if cached is not None and now_m - cached[0] < SYMBOL_QUOTE_CACHE_SECONDS:
            return cached[1]
        quote: dict[str, Any] = {
            "bid": None, "ask": None, "spread": None, "spreadPoints": None,
            "quoteAt": None, "quoteSource": None,
        }
        if self.real is not None:
            now = utc_now()
            try:
                bid_c, ask_c = await asyncio.gather(
                    self.real.rest.get_candles(
                        symbol, "M1", from_ts=now - timedelta(minutes=5), to_ts=now,
                        price_type="bid",
                    ),
                    self.real.rest.get_candles(
                        symbol, "M1", from_ts=now - timedelta(minutes=5), to_ts=now,
                        price_type="ask",
                    ),
                )
                if bid_c and ask_c:
                    bid = parse_decimal(str(bid_c[-1]["close"]))
                    ask = parse_decimal(str(ask_c[-1]["close"]))
                    spread = max(ask - bid, ZERO)
                    quote = {
                        "bid": fmt_price(bid, digits),
                        "ask": fmt_price(ask, digits),
                        "spread": fmt_price(spread, digits),
                        "spreadPoints": str(int(spread * (Decimal(10) ** digits))),
                        "quoteAt": now.isoformat(),
                        "quoteSource": "exness_rest_m1",
                    }
            except (ExnessError, ValueError, KeyError) as exc:
                logger.info("Quote snapshot for %s unavailable: %s", symbol, exc)
        self._symbol_quote_cache[canon] = (now_m, quote)
        return quote

    async def active_account_symbols(self) -> dict[str, Any]:
        """Valid broker symbols of the active account with live quote snapshot and specs."""
        if self.real is None or self.real.rest.access_point is None or not self._symbol_map:
            raise AccountSwitchError(
                "Akun trading aktif belum terhubung ke Exness.", status=409,
                code="account_not_connected",
            )
        settings_map = dict(self.real.rest._account_settings)
        currency = str(settings_map.get("currency") or "").upper()
        account_type = self.real.account_type
        mc, so = margin_levels(settings_map, account_type)
        active_canon = normalize_instrument(self.market_data.instrument)
        items: list[dict[str, Any]] = []
        for canon in SUPPORTED_INSTRUMENTS:
            symbol = self._symbol_map.get(canon)
            if symbol is None:
                continue
            spec = self._symbol_specs.get(canon)
            if spec is None:
                profile = get_instrument_profile(canon)
                spec = InstrumentSpec(
                    instrument=symbol,
                    point_digits=profile.point_digits,
                    contract_size=profile.effective_contract_size(account_type),
                    volume_min=profile.volume_min,
                    volume_max=profile.volume_max,
                    volume_step=profile.volume_step,
                )
            item = build_symbol_spec(
                spec, account_type=account_type, currency=currency,
                margin_call_pct=mc, stop_out_pct=so,
            )
            item["active"] = canon == active_canon
            item.update(await self._symbol_quote(canon, symbol, spec.point_digits))
            items.append(item)
        return {
            "gatewayAccountId": (
                self.active_credentials.gateway_account_id or None
                if self.active_credentials else None
            ),
            "accountKey": self.active_credentials.account_key if self.active_credentials else None,
            "accountType": account_type,
            "currency": currency,
            "items": items,
        }

    def tradable_instruments(self) -> list[str]:
        """Canonical instruments the active real account actually offers (all in demo)."""
        if self.active_mode == "real" and self._symbol_map:
            return [c for c in SUPPORTED_INSTRUMENTS if c in self._symbol_map]
        return list(SUPPORTED_INSTRUMENTS)

    # -- per-instrument quotes (multi-instrument Python bots) --------------------------------

    def _is_active_instrument(self, instrument: str | None) -> bool:
        return not instrument or normalize_instrument(instrument) == normalize_instrument(
            self.market_data.instrument
        )

    def quote_for_instrument(self, instrument: str) -> TickSnapshot | None:
        """Latest quote of ``instrument``: the live stream for the active instrument, the
        per-instrument book (REST poll / ingested ticks) for any other. May be stale: callers
        check the age (the Hard Risk Guard rejects a stale quote)."""
        canon = normalize_instrument(instrument)
        if self._is_active_instrument(canon):
            tick = self.market_data.latest_tick
            if tick is not None and normalize_instrument(tick.instrument) == canon:
                return tick
            return None
        return self._instrument_quotes.get(canon)

    def instrument_quote_source(self, instrument: str) -> str | None:
        """Where quotes of ``instrument`` come from: ``stream`` (active WebSocket), ``rest``
        (Exness REST M1 poll), ``book`` (ingested ticks only) or ``None`` (no source)."""
        canon = normalize_instrument(instrument)
        if self._is_active_instrument(canon):
            return "stream"
        if self.real is not None and canon in self._symbol_map:
            ws = self.ws_client
            if ws is not None and ws.extra_streamed(self._symbol_map[canon]):
                return "stream"
            return "rest"
        if canon in self._instrument_quotes:
            return "book"
        return None

    @staticmethod
    def _quote_supersedes(prev: TickSnapshot, new: TickSnapshot) -> bool:
        """Whether ``new`` may replace ``prev`` in the per-instrument book. Quotes of one source
        never go back in time. A live WebSocket tick also replaces a REST bar-close quote that is
        stamped a little later (the REST time is capped at now, so it would otherwise shadow
        every tick and keep the source on ``exness_rest``), but a long-old snapshot tick does
        not replace a fresh REST quote."""
        if new.observed_at >= prev.observed_at:
            return True
        if new.source == "exness_ws" and prev.source != "exness_ws":
            return (prev.observed_at - new.observed_at).total_seconds() * 1000 <= (
                WS_OVER_REST_TOLERANCE_MS
            )
        return False

    def _ws_tick_age_ms(self, canon: str) -> int | None:
        """Milliseconds since the last WebSocket tick of ``canon`` arrived (None: never)."""
        ws = self.ws_client
        if ws is None:
            return None
        if self._is_active_instrument(canon):
            tick = self.market_data.latest_tick
            if tick is None or tick.source != "exness_ws":
                return None
            return tick.age_ms()
        symbol = self._symbol_map.get(canon)
        age_fn = getattr(ws, "extra_tick_age_ms", None)
        if symbol is None or not callable(age_fn):
            return None
        return age_fn(symbol)

    def instrument_stream_live(self, instrument: str) -> bool:
        """``instrument`` is streaming on the ticks WebSocket: a tick arrived within
        ``WS_STREAM_GRACE_SECONDS`` (a reconnect blip does not end it), or the connection is up
        and the symbol is subscribed and ticked within ``WS_QUIET_MAX_SECONDS`` (Exness pushes
        only price changes). Being subscribed alone is not enough: the gateway may ignore a
        symbol it never ticked."""
        canon = normalize_instrument(instrument)
        ws = self.ws_client
        if ws is None:
            return False
        age = self._ws_tick_age_ms(canon)
        if age is None:
            return False
        if age <= WS_STREAM_GRACE_SECONDS * 1000:
            return True
        if not ws.ticks_connected or age > WS_QUIET_MAX_SECONDS * 1000:
            return False
        if self._is_active_instrument(canon):
            return True
        symbol = self._symbol_map.get(canon)
        return bool(symbol and ws.extra_streamed(symbol))

    def instrument_ws_subscribed(self, instrument: str) -> bool:
        """The ticks WebSocket carries ``instrument``: it is in the live subscription, or it
        ticked within the grace window (the subscription set is empty during a reconnect)."""
        canon = normalize_instrument(instrument)
        ws = self.ws_client
        if ws is None:
            return False
        if self._is_active_instrument(canon):
            return bool(ws.ticks_connected) or self.instrument_stream_live(canon)
        symbol = self._symbol_map.get(canon)
        if symbol is None:
            return False
        return bool(ws.extra_streamed(symbol)) or self.instrument_stream_live(canon)

    async def ingest_instrument_quote(
        self, tick: TickSnapshot, *, streamed: bool = False
    ) -> list[dict[str, Any]]:
        """Record a quote of a NON-active instrument and, in demo_sim, run the simulator's
        SL/TP and Stop-Out for that instrument's positions at it. The active instrument is
        ignored here (its WebSocket stream drives ``_on_tick``)."""
        canon = normalize_instrument(tick.instrument)
        if self._is_active_instrument(canon):
            return []
        prev = self._instrument_quotes.get(canon)
        if prev is not None and not self._quote_supersedes(prev, tick):
            return []
        self._instrument_quotes[canon] = tick
        if streamed:
            try:
                self.pybots.hub.on_tick(tick)
            except Exception as exc:  # pragma: no cover - defensive
                logger.debug("pybots hub tick %s skipped: %s", canon, exc)
        events: list[dict[str, Any]] = []
        if self.active_mode == "demo_sim":
            events = await self.demo.on_tick(tick)
            if events:
                self._emit_demo_tick_notifications(events, quote=tick)
                if any(
                    ev.get("event") in ("sl_triggered", "tp_triggered", "stop_out")
                    for ev in events
                ):
                    try:
                        await self.autopilot.sync_trade_journal()
                        await self.autopilot._broadcast_state()
                    except Exception as exc:
                        logger.debug("journal sync after %s tick skipped: %s", canon, exc)
        return events

    async def refresh_instrument_quote(self, instrument: str) -> TickSnapshot | None:
        """Poll a NON-active instrument's bid/ask from Exness REST (last M1 bid and ask close)
        and ingest it. The quote time is the end of that M1 bar capped at now, so a closed
        market or a lagging feed reads as stale instead of fresh."""
        canon = normalize_instrument(instrument)
        if self._is_active_instrument(canon):
            return self.quote_for_instrument(canon)
        book = self._instrument_quotes.get(canon)
        symbol = self._symbol_map.get(canon)
        if self.real is None or symbol is None:
            return book
        ws = self.ws_client
        if (
            ws is not None
            and ws.ticks_connected
            and book is not None
            and book.source == "exness_ws"
            and self.instrument_stream_live(canon)
        ):
            # The connection is up and the symbol streams: Exness pushes only price changes, so
            # no tick means the last WS price still holds. Keep it current instead of letting a
            # REST bar close take the book over (that flipped quoteSource to exness_rest).
            if book.age_ms() > INSTRUMENT_WS_FRESH_MS:
                book = dataclasses.replace(book, observed_at=utc_now())
                self._instrument_quotes[canon] = book
            return book
        if ws is not None and ws.ticks_connected and not ws.extra_streamed(symbol):
            await self.sync_instrument_streams()
        # WS quiet or not subscribed: fall back to REST, fast enough to stay under maxQuoteAgeMs.
        # A closed market is only re-read rarely: its last bar is all there is.
        try:
            market_open = evaluate_market_hours(canon).is_open
        except Exception:  # pragma: no cover - defensive
            market_open = True
        poll_gap = (
            INSTRUMENT_QUOTE_POLL_SECONDS if market_open else INSTRUMENT_QUOTE_CLOSED_POLL_SECONDS
        )
        now_m = monotonic()
        if now_m - self._instrument_rest_at.get(canon, -1e9) < poll_gap:
            return book
        self._instrument_rest_at[canon] = now_m
        now = utc_now()
        try:
            bid_c, ask_c = await asyncio.gather(
                self.real.rest.get_candles(
                    symbol, "M1", from_ts=now - timedelta(minutes=5), to_ts=now,
                    price_type="bid",
                ),
                self.real.rest.get_candles(
                    symbol, "M1", from_ts=now - timedelta(minutes=5), to_ts=now,
                    price_type="ask",
                ),
            )
            if not bid_c or not ask_c:
                return book
            bar_ts = parse_bar_ts(
                bid_c[-1].get("time") if "time" in bid_c[-1] else bid_c[-1].get("timestamp")
            )
            observed = min(now, datetime.fromtimestamp(bar_ts + 60, tz=UTC))
            spec = self._symbol_specs.get(canon)
            digits = spec.point_digits if spec is not None else (
                get_instrument_profile(canon).point_digits
            )
            tick = TickSnapshot(
                instrument=canon,
                bid=parse_decimal(str(bid_c[-1]["close"])),
                ask=parse_decimal(str(ask_c[-1]["close"])),
                point_digits=digits,
                source_timestamp=observed,
                observed_at=observed,
                source="exness_rest",  # type: ignore[arg-type]
            )
        except (ExnessError, ValueError, KeyError, TypeError) as exc:
            logger.info("Quote poll for %s unavailable: %s", canon, exc)
            return book
        current = self._instrument_quotes.get(canon)
        if (
            current is not None
            and current.source == "exness_ws"
            and ws is not None
            and ws.ticks_connected
            and self.instrument_stream_live(canon)
        ):
            return current  # the WebSocket came back while REST was in flight: it wins
        await self.ingest_instrument_quote(tick)
        return self._instrument_quotes.get(canon)

    def _bot_cross_instrument(self, source: str, instrument: str | None) -> bool:
        """A Python bot order on an instrument other than the active one."""
        return source in PYTHON_BOT_SOURCES and not self._is_active_instrument(instrument)

    def _bot_quote_problem(
        self, source: str, instrument: str | None, quote: TickSnapshot | None
    ) -> str | None:
        """Why a position-level order cannot be validated: no quote of that instrument, or a
        Python bot order on a non-active instrument whose quote is stale (fail closed)."""
        canon = normalize_instrument(instrument or self.market_data.instrument)
        if quote is None:
            return f"MISSING_QUOTE:{canon}"
        if source in PYTHON_BOT_SOURCES and not self._is_active_instrument(canon):
            max_age = self.store.get_risk_limits(instrument=canon).max_quote_age_ms
            if quote.is_stale(max_age):
                return f"STALE_QUOTE:{canon}:age_ms={quote.age_ms()}>{max_age}"
        return None

    def _position_quote(
        self, source: str, mode: str, instrument: str | None, default: TickSnapshot | None
    ) -> TickSnapshot | None:
        """Quote to validate an order on a position of ``instrument``. The active instrument
        keeps the live stream (unchanged behavior). A non-active instrument uses its own quote
        for Python bot orders and in demo_sim (where bot positions on other instruments live);
        real mode keeps the legacy behavior for every other source."""
        if self._is_active_instrument(instrument):
            return default
        if source in PYTHON_BOT_SOURCES or mode == "demo_sim":
            return self.quote_for_instrument(str(instrument))
        return default

    def _stamp_limits_receipt(
        self, ack: TradingOperationAck, cid: str, decision: RiskDecision
    ) -> TradingOperationAck:
        """Attach the risk limits version to the receipt and record it in the audit ledger."""
        if decision.risk_limits_version is None:
            return ack
        self.store.append_audit(
            "trading.execution_receipt",
            {
                "clientRequestId": cid,
                "operationId": ack.operation_id,
                "mode": ack.mode,
                "status": ack.status,
                "positionId": ack.position_id,
                "orderId": ack.order_id,
                "riskLimitsVersion": decision.risk_limits_version,
                "limitsSnapshot": decision.risk_limits_snapshot,
            },
        )
        return ack.model_copy(update={"risk_limits_version": decision.risk_limits_version})

    def _trace(
        self, mode: TradingMode, kind: str, status: str, **details: Any,
    ) -> None:
        details.setdefault("cycle_log_id", active_cycle_log_id.get())
        lifecycle.record(self.store, mode, kind, status, **details)

    def _trace_error(
        self, mode: TradingMode, kind: str, exc: Exception, **details: Any,
    ) -> None:
        status = "rejected" if isinstance(exc, (ValueError, ExnessTradingRuleError)) else "failed"
        self._trace(mode, kind, status, reason=str(exc), **details)
        self._notify_order_issue(
            mode,
            kind,
            str(exc),
            requote=is_requote_error(exc),
            broker_code=getattr(exc, "code", None),
            position_id=details.get("position_id"),
        )

    def _trace_ack(
        self, kind: str, cid: str, ack: TradingOperationAck, **details: Any,
    ) -> None:
        details["order_id"] = ack.order_id or details.get("order_id")
        details["position_id"] = ack.position_id or details.get("position_id")
        if ack.message and (not details.get("reason") or ack.status in ("failed", "rejected")):
            details["reason"] = ack.message
        self._trace(
            ack.mode, kind, ack.status, request_id=cid, operation_id=ack.operation_id, **details,
        )
        if ack.status in ("rejected", "failed"):
            self._notify_order_issue(
                ack.mode,
                kind,
                str(ack.message or details.get("reason") or ack.status),
                requote=(ack.reason_code or "").upper() == REQUOTE_REASON_CODE,
                broker_code=ack.reason_code,
                position_id=details.get("position_id"),
            )

    def _notify_order_issue(
        self,
        mode: str,
        kind: str,
        reason: str,
        *,
        requote: bool,
        broker_code: Any = None,
        position_id: Any = None,
    ) -> None:
        """``order_rejected`` / ``requote`` desk events, at most once a minute per kind+reason.

        A rejected SL modify is retried by the ratchet every 1.5 s on real accounts; the throttle
        keeps that from flooding WhatsApp.
        """
        event = "requote" if requote else "order_rejected"
        clean = " ".join(str(reason or "").split())[:240] or "tanpa alasan dari broker"
        key = f"{event}:{mode}:{kind}:{clean[:80]}"
        now_m = monotonic()
        last = self._order_issue_notified_at.get(key)
        if last is not None and now_m - last < ORDER_ISSUE_NOTIFY_SECONDS:
            return
        self._order_issue_notified_at[key] = now_m
        if len(self._order_issue_notified_at) > 256:
            oldest = min(self._order_issue_notified_at, key=self._order_issue_notified_at.get)
            self._order_issue_notified_at.pop(oldest, None)
        label = ORDER_KIND_LABELS.get(kind, kind)
        instrument = self.market_data.instrument
        where = f" posisi #{position_id}" if position_id else ""
        if requote:
            text = (
                f"Broker memberi requote pada {label} {instrument}{where}: {clean}. "
                "Engine tidak mengejar harga; AI mengevaluasi ulang di siklus berikutnya."
            )
        else:
            text = f"Broker menolak {label} {instrument}{where}: {clean}"
        payload: dict[str, Any] = {
            "event": event,
            "severity": "warning",
            "category": "system_health",
            "mode": mode,
            "instrument": instrument,
            "reason": text,
            "positionId": str(position_id) if position_id else None,
            "brokerCode": str(broker_code) if broker_code not in (None, "") else None,
            "source": kind,
        }
        try:
            self.notifier.emit({k: v for k, v in payload.items() if v is not None})
        except Exception as exc:  # notifications never break trading
            logger.warning("Order issue notification skipped: %s", exc)

    def _trace_real_event(self, event_type: str, event: dict[str, Any]) -> None:
        state = str(event.get("state") or event.get("status") or "").lower()
        position_id = str(event.get("position_id") or "") or None
        order_id = str(event.get("order_id") or "") or None
        request_id = str(event.get("client_request_id") or "") or None
        operation_id = str(event.get("operation_id") or "") or None
        kind = "operation"
        if event_type == "transaction_event":
            status = {
                "success": "confirmed", "completed": "confirmed", "confirmed": "confirmed",
                "rejected": "rejected", "failed": "failed", "cancelled": "cancelled",
            }.get(state)
        elif event_type == "order_event" and order_id:
            kind = "order"
            status = {
                "filled": "filled", "cancelled": "cancelled", "canceled": "cancelled",
                "rejected": "rejected", "expired": "expired", "placed": "placed",
            }.get(state)
        elif event_type == "position_event" and position_id:
            kind = "position"
            status = {
                "opened": "filled", "open": "filled", "active": "filled",
                "closed": "closed", "deleted": "closed", "filled": "closed",
            }.get(state)
            if status == "filled" and not (request_id or order_id or operation_id):
                return
        else:
            return
        if status and (order_id or position_id or request_id or operation_id):
            timestamp = event.get("timestamp") or event.get("time")
            reason = str(event.get("reason") or event.get("message") or "") or None
            price = str(
                event.get("fill_price") or event.get("close_price")
                or event.get("open_price") or event.get("price") or ""
            ) or None
            event_key = json.dumps([
                kind, status, request_id, operation_id, order_id, position_id,
                timestamp, reason, price, event.get("deal_id"), event.get("volume"),
            ])
            self._trace(
                "real", kind, status, request_id=request_id, operation_id=operation_id,
                order_id=order_id, position_id=position_id, timestamp=timestamp,
                reason=reason, price=price, source_event_key=event_key,
            )

    def _record_or_resolve_real_ack(self, cid: str, ack: TradingOperationAck) -> None:
        """Keep async 202 Accepted actions unresolved until WS/operation status confirms them."""
        if ack.status in ("confirmed", "rejected", "failed"):
            self.store.resolve_pending_action(cid, status=ack.status, operation_id=ack.operation_id)
        else:
            self.store.mark_pending_action_accepted(cid, operation_id=ack.operation_id)

    async def _reconcile_real_startup(self) -> None:
        if self.real is None:
            return
        self.real.invalidate_cache()
        unresolved = self.store.list_unresolved_pending_actions(mode="real")
        if unresolved:
            # First query terminal operation status for any accepted action with an operation_id
            for action in unresolved:
                cid = str(action["client_request_id"])
                op_id = str(action.get("operation_id") or "")
                if not op_id:
                    continue
                try:
                    op_data = await self.real.rest.get_operation_status(op_id)
                    raw_status = str(op_data.get("status") or "").lower()
                    self._trace_real_event(
                        "transaction_event",
                        {**op_data, "client_request_id": cid, "operation_id": op_id},
                    )
                    if raw_status in ("completed", "confirmed", "success"):
                        self.store.resolve_pending_action(
                            cid, status="confirmed", operation_id=op_id
                        )
                        self.chart_activity.settle(
                            cid, "confirmed", str(op_data.get("position_id") or ""),
                            order_id=str(op_data.get("order_id") or ""),
                        )
                    elif raw_status in ("rejected", "failed", "cancelled"):
                        self.store.resolve_pending_action(
                            cid, status=raw_status, operation_id=op_id
                        )
                        self.chart_activity.settle(cid, "failed")
                except ExnessError as exc:
                    logger.warning("Operation status check for %s failed: %s", op_id, exc)

            still_unresolved = self.store.list_unresolved_pending_actions(mode="real")
            if still_unresolved:
                snap = await self.real.rest.get_trading_state_snapshot()
                broker_pos_ids = {str(p["position_id"]) for p in (snap.get("positions") or [])}
                broker_ord_ids = {str(o["order_id"]) for o in (snap.get("orders") or [])}
                report = reconcile_broker_state(
                    unresolved_actions=still_unresolved,
                    recorded_position_ids=broker_pos_ids,
                    recorded_order_ids=broker_ord_ids,
                    broker_snapshot=snap,
                )
                for delta in report.deltas:
                    if delta.kind == DeltaKind.MATCHED and delta.client_request_id:
                        self.store.resolve_pending_action(
                            delta.client_request_id, status="confirmed"
                        )
                        matched_pid = ""
                        matched_oid = ""
                        matched_px: str | None = None
                        for p in snap.get("positions") or []:
                            if str(p.get("client_request_id") or "") == delta.client_request_id or (
                                delta.identity
                                and str(p.get("operation_id") or "") == delta.identity
                            ):
                                matched_pid = str(p.get("position_id") or "")
                                matched_px = str(p.get("open_price") or "") or None
                                break
                        for o in snap.get("orders") or []:
                            if str(o.get("client_request_id") or "") == delta.client_request_id or (
                                delta.identity
                                and str(o.get("operation_id") or "") == delta.identity
                            ):
                                matched_oid = str(o.get("order_id") or "")
                                if not matched_pid:
                                    matched_pid = str(o.get("position_id") or "")
                                break
                        self._trace(
                            "real", "operation", "confirmed", request_id=delta.client_request_id,
                            position_id=matched_pid or None, order_id=matched_oid or None,
                            price=matched_px, reason="broker_snapshot_reconciliation",
                        )
                        self.chart_activity.settle(
                            delta.client_request_id,
                            "confirmed",
                            matched_pid,
                            fill_price=matched_px,
                            order_id=matched_oid,
                        )
                if report.should_halt:
                    self.kill_switch.trip(
                        by="reconciler",
                        reason="ambiguous_real_broker_state_on_startup",
                    )

        if self.active_mode == "real" and callable(getattr(self.real, "list_positions", None)):
            await self._poll_real_positions_for_closes(
                self.market_data.latest_tick, force_refresh=True
            )

    def _cached_real_balance_usd(self) -> str:
        raw_bal = self._cached_real_balance_raw()
        if not raw_bal:
            return ""
        return self.account_amount_usd(raw_bal, "real")

    def _infer_real_close_source_and_trigger(
        self,
        *,
        instrument: str,
        side: str,
        entry_price: str,
        exit_price: str,
        volume: str,
        net_pnl: str = "",
        commission: str = "0",
        swap: str = "0",
        raw_kind: str = "",
        raw_reason: str = "",
        prev_pos: TradingPosition | None = None,
        pos_id: str = "",
        raw_pnl_sign: int | None = None,
    ) -> tuple[str, str]:
        kl = raw_kind.strip().lower()
        rl = raw_reason.strip().lower()
        quote = self.market_data.latest_tick

        def _classify_sl() -> str:
            if raw_pnl_sign is not None and raw_pnl_sign < 0:
                return "sl"
            return self._classify_sl_close_trigger(
                side=side,
                entry_price=entry_price,
                exit_price=exit_price,
                volume=volume,
                net_pnl=net_pnl,
                commission=commission,
                swap=swap,
                quote=quote,
                account_type=self._account_type_for_mode("real"),
                instrument=instrument,
                contract_size=self.contract_size_for_mode("real"),
            )

        if kl == "tp" or re.search(
            r"(?:\btp\b|\[tp\b|take[_\s-]?profit|takeprofit|tp[_\s-]?trigger)", rl
        ):
            return "tp", "tp"
        if kl == "stop_out" or re.search(
            r"(?:stop[_\s-]?out|stopout|\bso:|\[so\b|margin)", rl
        ):
            return "stop_out", "stop_out"
        if kl == "sl" or re.search(
            r"(?:\bsl\b|\[sl\b|stop[_\s-]?loss|stoploss|sl[_\s-]?trigger)", rl
        ):
            return "sl", _classify_sl()

        intent = self._close_intent(pos_id)
        if intent is not None and not intent.partial:
            # We asked for this close: not a level that happened to be near.
            return intent.source, intent.trigger

        ctx = self.autopilot._trade_context_by_pos_id.get(pos_id) if pos_id else None
        sl_ref = (prev_pos.stop_loss if prev_pos is not None else "") or (
            str(ctx.get("stopLoss") or "") if isinstance(ctx, dict) else ""
        )
        tp_ref = (prev_pos.take_profit if prev_pos is not None else "") or (
            str(ctx.get("takeProfit") or "") if isinstance(ctx, dict) else ""
        )
        if side in ("buy", "sell") and exit_price and (sl_ref or tp_ref):
            try:
                exit_p = parse_decimal(exit_price)
                profile = get_instrument_profile(instrument)
                spread_tol = quote.spread_usd * Decimal("2") if quote is not None else ZERO
                tol = max(profile.sl_plus_buffer * Decimal("3"), spread_tol)
                if tp_ref:
                    tp_p = parse_decimal(tp_ref)
                    hit_tp = (exit_p >= tp_p - tol) if side == "buy" else (exit_p <= tp_p + tol)
                    if hit_tp:
                        return "tp", "tp"
                if sl_ref:
                    sl_p = parse_decimal(sl_ref)
                    hit_sl = (exit_p <= sl_p + tol) if side == "buy" else (exit_p >= sl_p - tol)
                    if hit_sl:
                        return "sl", _classify_sl()
            except Exception as exc:
                logger.debug("Price-based SL/TP inference skipped: %s", exc)

        hint = self.autopilot._closed_hints_by_pos_id.get(pos_id) if pos_id else None
        if isinstance(hint, dict):
            hk = str(hint.get("closeKind") or "").strip().lower()
            hr = str(hint.get("reason") or "").strip().lower()
            if hk == "tp" or hr == "tp_triggered":
                return "tp", "tp"
            if hk == "stop_out" or hr == "stop_out":
                return "stop_out", "stop_out"
            if hk == "sl" or hr == "sl_triggered":
                return "sl", _classify_sl()

        return "broker", "broker"

    @staticmethod
    def _extract_real_ws_close_records(event: dict[str, Any]) -> list[dict[str, Any]]:
        ev_type = str(event.get("event_type") or event.get("event") or "").lower()
        if ev_type not in (
            "position_event",
            "transaction_event",
            "deal_event",
            "transactions",
        ):
            return []

        roots: list[dict[str, Any]] = [event]
        for key in ("payload", "data"):
            sub = event.get(key)
            if isinstance(sub, dict):
                roots.append(sub)

        candidates: list[dict[str, Any]] = []
        for root in roots:
            for singular in ("position", "deal"):
                sub = root.get(singular)
                if isinstance(sub, dict):
                    merged = dict(sub)
                    for fallback_k in (
                        "reason",
                        "status",
                        "instrument",
                        "client_request_id",
                        "operation_id",
                        "balance",
                    ):
                        if fallback_k not in merged and root.get(fallback_k) is not None:
                            merged[fallback_k] = root.get(fallback_k)
                    candidates.append(merged)
            for plural in ("positions", "deals"):
                items = root.get(plural)
                if isinstance(items, list):
                    for item in items:
                        if isinstance(item, dict):
                            candidates.append(item)
            if root.get("position_id"):
                candidates.append(root)

        closed: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, str]] = set()
        for rec in candidates:
            pos_id = str(rec.get("position_id") or "").strip()
            if not pos_id:
                continue
            state = str(rec.get("state") or rec.get("status") or "").strip().lower()
            rec_type = str(
                rec.get("type") or rec.get("deal_type") or rec.get("action") or ""
            ).strip().lower()
            if rec_type == "open" or state in (
                "open",
                "opened",
                "active",
                "placed",
                "pending",
                "pending_new",
            ):
                continue
            is_close_deal = (
                rec_type in ("close", "sl", "tp", "stop_out", "stopout", "take_profit", "stop_loss")
                or "close" in rec_type
                or "stop_out" in rec_type
                or "stopout" in rec_type
                or "take_profit" in rec_type
                or "stop_loss" in rec_type
            )
            if ev_type == "position_event":
                if not (state in ("closed", "deleted", "filled") or is_close_deal):
                    continue
            else:
                is_closed_state = state in ("closed", "deleted")
                has_close_fields = rec.get("close_price") is not None
                if not (is_closed_state or is_close_deal or has_close_fields):
                    continue
            dedup = (
                pos_id,
                str(rec.get("deal_id") or rec.get("id") or rec.get("close_price") or ""),
            )
            if dedup in seen_keys:
                continue
            seen_keys.add(dedup)
            closed.append(rec)
        return closed

    async def _handle_real_position_closed(
        self,
        *,
        pos_id: str,
        instrument: str,
        side: str,
        volume: str,
        entry_price: str,
        exit_price: str,
        net_pnl: str,
        src: str,
        close_trigger: str,
        raw_reason: str,
        balance: str = "",
        currency: str = "USD",
        pnl_usd: str | None = None,
    ) -> None:
        self._known_real_positions.pop(pos_id, None)
        self._missing_real_positions.pop(pos_id, None)
        intent = self._close_intent(pos_id)
        self._close_intents.pop(pos_id, None)
        actor = ""
        if intent is not None and not intent.partial and src == intent.source:
            raw_reason, actor = intent.reason or raw_reason, intent.actor
        self.autopilot.record_close_hint(
            pos_id,
            close_kind=src if src in ("sl", "tp", "stop_out") else "close",
            reason=raw_reason,
        )
        journal_pnl = (
            pnl_usd
            if pnl_usd is not None
            else (net_pnl if currency == "USD" else self.account_amount_usd(net_pnl, "real"))
        )
        closed_ev = self.autopilot.record_position_close_event(
            mode="real",
            position_id=pos_id,
            side=side,
            exit_price=exit_price,
            pnl_usd=journal_pnl,
            reason=raw_reason,
            instrument=instrument,
        )
        self.chart_activity.record(
            "real",
            pos_id,
            instrument,
            side,
            "close",
            f"close:{pos_id}",
            ai_only=True,
            price=exit_price,
        )
        self.notifier.emit(
            {
                "event": "position_closed",
                "mode": "real",
                "instrument": instrument,
                "side": side,
                "volume": volume,
                "positionId": pos_id,
                "entryPrice": entry_price,
                "exitPrice": exit_price,
                "netPnl": net_pnl,
                "balance": balance,
                "currency": currency,
                "source": src,
                "closeTrigger": close_trigger,
                "reason": raw_reason,
                **({"actor": actor} if actor else {}),
            },
            dedupe_key=f"close:{pos_id}",
        )
        try:
            await self.autopilot.sync_trade_journal()
        except Exception as exc:
            logger.debug("Exness close journal sync skipped: %s", exc)
        if closed_ev is not None:
            await self.autopilot._broadcast_state()

    def _close_intent(self, position_id: str) -> CloseIntent | None:
        """The close this app sent for the position, while its result can still arrive."""
        intent = self._close_intents.get(position_id)
        if intent is not None and monotonic() - intent.at > CLOSE_INTENT_SECONDS:
            self._close_intents.pop(position_id, None)
            return None
        return intent

    def _is_partial_close_record(
        self, rec: dict[str, Any], pos_id: str, known: TradingPosition | None
    ) -> bool:
        """A closing deal that does not cover the whole position."""
        if str(rec.get("state") or rec.get("status") or "").lower() in ("closed", "deleted"):
            return False
        volume = positive_lot(rec.get("volume"))
        intent = self._close_intent(pos_id)
        if intent is not None and intent.partial and volume in (ZERO, intent.volume):
            return True
        return known is not None and ZERO < volume < positive_lot(known.volume)

    async def _recent_close_deals(self, position_id: str, volume: Decimal) -> list[Any]:
        """The broker's newest closing deals of the position covering exactly ``volume``, []
        while its history does not show them yet."""
        if self.real is None or not callable(getattr(self.real, "list_history", None)):
            return []
        cache = getattr(self.real, "_history_cache", None)
        if isinstance(cache, dict):
            cache.clear()
        try:
            items = (await self.real.list_history(limit=50)).items or []
        except Exception as exc:
            logger.debug("Partial close history fetch failed: %s", exc)
            return []
        since = utc_now() - timedelta(seconds=CLOSE_INTENT_SECONDS)
        found = [
            d for d in items
            if d.position_id == position_id
            and d.kind in ("close", "sl", "tp", "stop_out")
            and d.timestamp >= since
        ]
        deals = final_close_deals(sorted(found, key=lambda d: d.timestamp), volume)
        return deals if sum((positive_lot(d.volume) for d in deals), ZERO) == volume else []

    async def _notify_real_partial_close(self, prev: TradingPosition, now: TradingPosition) -> None:
        """The broker shows fewer lots than before: report the part that was closed, with the
        broker's own fill when its history has it, else valued at the last known price."""
        was, left = positive_lot(prev.volume), positive_lot(now.volume)
        closed = was - left
        intent = self._close_intent(prev.id)
        if intent is not None and not intent.partial:
            intent = None
        key = f"close:{now.id}:{intent.cid if intent is not None else fmt_lot(left)}"
        if self.notifier.is_delivered_or_pending(key):
            return
        deals = await self._recent_close_deals(now.id, closed)
        try:
            raw = fmt_money(
                sum((parse_decimal(str(d.net_pnl)) for d in deals), ZERO)
                if deals
                else parse_decimal(str(prev.floating_pnl)) * closed / was
            )
        except (ValueError, ArithmeticError):
            raw = ""
        exit_price = str(deals[-1].exit_price or "") if deals else ""
        if not exit_price and now.floating_pnl is not None:  # None: no quote, price is the entry
            exit_price = now.current_price
        rest = now
        if now.floating_pnl is None and prev.floating_pnl is not None:
            try:
                value = fmt_money(parse_decimal(str(prev.floating_pnl)) * left / was)
                rest = now.model_copy(update={"floating_pnl": value})
            except (ValueError, ArithmeticError):
                pass
        net, currency = self._format_real_money_for_notification(raw) if raw else ("", "USD")
        self.notifier.emit(
            {
                "event": "position_closed",
                "mode": "real",
                "instrument": now.instrument,
                "side": now.side,
                "volume": fmt_lot(closed),
                "positionId": now.id,
                "entryPrice": now.open_price,
                "exitPrice": exit_price,
                "netPnl": net,
                "currency": currency,
                "source": intent.source if intent is not None else "broker",
                "closeTrigger": intent.trigger if intent is not None else "broker",
                "partial": True,
                **self._remainder_fields(rest, left, currency),
                "reason": intent.reason if intent is not None else "",
                **({"actor": intent.actor} if intent is not None and intent.actor else {}),
            },
            dedupe_key=key,
        )

    async def observe_real_positions(
        self,
        positions: list[TradingPosition],
        quote: TickSnapshot | None = None,
        *,
        check_history_immediately: bool = True,
    ) -> None:
        """Detect broker-side position closes whenever known real positions disappear."""
        if self.active_mode != "real" or self.real is None:
            return
        try:
            self.origins.reconcile(positions)
        except Exception as exc:
            logger.warning("Position origin reconcile skipped: %s", exc)
        async with self._real_close_sync_lock:
            current_by_id = {p.id: p for p in positions}
            if not self._real_positions_seeded:
                self._known_real_positions = dict(current_by_id)
                self._real_positions_seeded = True
                return

            for pid in list(self._missing_real_positions):
                if pid in current_by_id:
                    self._missing_real_positions.pop(pid, None)

            disappeared = [
                prev
                for pid, prev in self._known_real_positions.items()
                if pid not in current_by_id
            ]
            before = self._known_real_positions
            self._known_real_positions = dict(current_by_id)
            for pid, prev in list(before.items()):
                now_pos = current_by_id.get(pid)
                if now_pos is not None and ZERO < positive_lot(now_pos.volume) < positive_lot(
                    prev.volume
                ):
                    await self._notify_real_partial_close(prev, now_pos)

            now_m = monotonic()
            for prev in disappeared:
                if not self.notifier.is_delivered_or_pending(f"close:{prev.id}"):
                    self._missing_real_positions.setdefault(prev.id, (prev, now_m))

            if not self._missing_real_positions:
                return

            history_items = []
            if check_history_immediately and callable(getattr(self.real, "list_history", None)):
                hist_cache = getattr(self.real, "_history_cache", None)
                if isinstance(hist_cache, dict):
                    hist_cache.clear()
                try:
                    history_resp = await self.real.list_history(limit=50)
                    history_items = list(history_resp.items or [])
                except Exception as exc:
                    logger.debug("Real close fallback history fetch failed: %s", exc)

            open_deal_by_pos: dict[str, Any] = {}
            for deal in history_items:
                if getattr(deal, "kind", "") == "open" and getattr(deal, "position_id", ""):
                    open_deal_by_pos.setdefault(deal.position_id, deal)

            bal_raw = await self._fetch_real_balance_raw(force_refresh=check_history_immediately)
            for pid, (prev_pos, missing_since) in list(self._missing_real_positions.items()):
                if self.notifier.is_delivered_or_pending(f"close:{pid}"):
                    self._missing_real_positions.pop(pid, None)
                    continue

                matched = [
                    d
                    for d in history_items
                    if d.position_id == pid and d.kind in ("close", "sl", "tp", "stop_out")
                ]
                open_deal = open_deal_by_pos.get(pid)
                ctx = self.autopilot._trade_context_by_pos_id.get(pid)
                if matched:
                    matched_sorted = final_close_deals(
                        sorted(matched, key=lambda d: d.timestamp), prev_pos.volume
                    )
                    latest = matched_sorted[-1]
                    total_raw_net = Decimal("0")
                    total_raw_comm = Decimal("0")
                    total_raw_swap = Decimal("0")
                    has_broker_pnl = False
                    has_raw_comm = False
                    has_raw_swap = False
                    for deal in matched_sorted:
                        if str(deal.net_pnl or "").strip():
                            try:
                                total_raw_net += parse_decimal(str(deal.net_pnl))
                                has_broker_pnl = True
                            except ValueError:
                                pass
                        if str(deal.commission or "").strip():
                            try:
                                total_raw_comm += parse_decimal(str(deal.commission))
                                has_raw_comm = True
                            except ValueError:
                                pass
                        if str(deal.swap or "").strip():
                            try:
                                total_raw_swap += parse_decimal(str(deal.swap))
                                has_raw_swap = True
                            except ValueError:
                                pass

                    instrument = (
                        latest.instrument
                        or prev_pos.instrument
                        or (open_deal.instrument if open_deal is not None else "")
                        or self.market_data.instrument
                    )
                    # Direction = opening side. Exness reports a SELL position's close deal as
                    # BUY, so the close deal side is only an inverted last resort.
                    side, _dir_src = resolve_direction(
                        open_side=open_deal.side if open_deal is not None else None,
                        known_side=prev_pos.side
                        or (str(ctx.get("side") or "") if isinstance(ctx, dict) else ""),
                        close_side=latest.side,
                    )
                    entry_price = (
                        latest.entry_price
                        or prev_pos.open_price
                        or (open_deal.entry_price if open_deal is not None else "")
                        or (str(ctx.get("entryPrice") or "") if isinstance(ctx, dict) else "")
                    )
                    vwap_exit = vwap((d.exit_price, d.volume) for d in matched_sorted)
                    exit_price = (
                        (latest.vwap_exit if latest.vwap_exit else None)
                        or (
                            fmt_price(vwap_exit, _price_digits(latest.exit_price))
                            if vwap_exit is not None and len(matched_sorted) > 1
                            else ""
                        )
                        or latest.exit_price
                        or prev_pos.current_price
                        or prev_pos.open_price
                    )
                    vol = first_lot(
                        prev_pos.volume,
                        latest.volume,
                        open_deal.volume if open_deal is not None else None,
                    )

                    comm_usd = (
                        self.account_amount_usd(str(total_raw_comm), "real")
                        if has_raw_comm
                        else ""
                    ) or "0"
                    swap_usd = (
                        self.account_amount_usd(str(total_raw_swap), "real")
                        if has_raw_swap
                        else ""
                    ) or "0"

                    raw_pnl_sign: int | None = None
                    if has_broker_pnl:
                        raw_pnl_sign = (
                            1 if total_raw_net > ZERO else (-1 if total_raw_net < ZERO else 0)
                        )
                        net_str, notif_currency = self._format_real_money_for_notification(
                            str(total_raw_net)
                        )
                    else:
                        notif_currency = "USD"
                        net_str = self._compute_estimated_pnl_usd(
                            instrument=instrument,
                            side=side,
                            volume=vol,
                            entry_price=entry_price,
                            exit_price=exit_price,
                            mode="real",
                            commission_usd=comm_usd,
                            swap_usd=swap_usd,
                        )

                    usd_pnl_for_trigger = (
                        self.account_amount_usd(str(total_raw_net), "real")
                        if has_broker_pnl
                        else ""
                    ) or self._compute_estimated_pnl_usd(
                        instrument=instrument,
                        side=side,
                        volume=vol,
                        entry_price=entry_price,
                        exit_price=exit_price,
                        mode="real",
                        commission_usd=comm_usd,
                        swap_usd=swap_usd,
                    )

                    bal_str = ""
                    if bal_raw:
                        bal_fmt, bal_curr = self._format_real_money_for_notification(bal_raw)
                        if bal_curr == notif_currency:
                            bal_str = bal_fmt

                    raw_kind = str(latest.kind or "")
                    raw_reason = str(latest.reason or "") or (
                        f"{raw_kind}_triggered"
                        if raw_kind in ("sl", "tp", "stop_out")
                        else "broker_close"
                    )
                    src, close_trigger = self._infer_real_close_source_and_trigger(
                        instrument=instrument,
                        side=side,
                        entry_price=entry_price,
                        exit_price=exit_price,
                        volume=vol,
                        net_pnl=usd_pnl_for_trigger,
                        commission=comm_usd,
                        swap=swap_usd,
                        raw_kind=raw_kind,
                        raw_reason=raw_reason,
                        prev_pos=prev_pos,
                        pos_id=pid,
                        raw_pnl_sign=raw_pnl_sign,
                    )
                    await self._handle_real_position_closed(
                        pos_id=pid,
                        instrument=instrument,
                        side=side,
                        volume=vol,
                        entry_price=entry_price,
                        exit_price=exit_price,
                        net_pnl=net_str,
                        src=src,
                        close_trigger=close_trigger,
                        raw_reason=raw_reason,
                        balance=bal_str,
                        currency=notif_currency,
                        pnl_usd=usd_pnl_for_trigger,
                    )
                elif (now_m - missing_since) >= 8.0:
                    q = quote or self.market_data.latest_tick
                    instrument = prev_pos.instrument or self.market_data.instrument
                    side = (
                        prev_pos.side
                        or (open_deal.side if open_deal is not None else "")
                        or (str(ctx.get("side") or "") if isinstance(ctx, dict) else "")
                        or ""
                    ).lower()
                    same_inst = (
                        q is not None
                        and normalize_instrument(q.instrument) == normalize_instrument(instrument)
                    )
                    if same_inst and q is not None:
                        exit_px = q.bid if side == "buy" else (q.ask if side == "sell" else q.bid)
                        exit_price = fmt_price(exit_px, q.point_digits)
                    else:
                        exit_price = prev_pos.current_price or prev_pos.open_price

                    entry_price = (
                        prev_pos.open_price
                        or (open_deal.entry_price if open_deal is not None else "")
                        or (str(ctx.get("entryPrice") or "") if isinstance(ctx, dict) else "")
                    )
                    vol = first_lot(
                        prev_pos.volume, open_deal.volume if open_deal is not None else None
                    )
                    comm_usd = self.account_amount_usd(prev_pos.commission, "real") or "0"
                    swap_usd = self.account_amount_usd(prev_pos.swap, "real") or "0"

                    raw_float = str(prev_pos.floating_pnl or "").strip()
                    raw_pnl_sign = None
                    if raw_float:
                        try:
                            dec_f = parse_decimal(raw_float)
                            raw_pnl_sign = 1 if dec_f > ZERO else (-1 if dec_f < ZERO else 0)
                        except ValueError:
                            pass
                        net_str, notif_currency = self._format_real_money_for_notification(
                            raw_float
                        )
                    else:
                        net_str = ""
                        notif_currency = "USD"
                    if not net_str:
                        notif_currency = "USD"
                        net_str = self._compute_estimated_pnl_usd(
                            instrument=instrument,
                            side=side,
                            volume=vol,
                            entry_price=entry_price,
                            exit_price=exit_price,
                            mode="real",
                            commission_usd=comm_usd,
                            swap_usd=swap_usd,
                        )

                    usd_pnl_for_trigger = (
                        self.account_amount_usd(raw_float, "real") if raw_float else ""
                    ) or self._compute_estimated_pnl_usd(
                        instrument=instrument,
                        side=side,
                        volume=vol,
                        entry_price=entry_price,
                        exit_price=exit_price,
                        mode="real",
                        commission_usd=comm_usd,
                        swap_usd=swap_usd,
                    )

                    bal_str = ""
                    if bal_raw:
                        bal_fmt, bal_curr = self._format_real_money_for_notification(bal_raw)
                        if bal_curr == notif_currency:
                            bal_str = bal_fmt

                    src, close_trigger = self._infer_real_close_source_and_trigger(
                        instrument=instrument,
                        side=side,
                        entry_price=entry_price,
                        exit_price=exit_price,
                        volume=vol,
                        net_pnl=usd_pnl_for_trigger,
                        commission=comm_usd,
                        swap=swap_usd,
                        raw_kind="",
                        raw_reason="broker_close",
                        prev_pos=prev_pos,
                        pos_id=pid,
                        raw_pnl_sign=raw_pnl_sign,
                    )
                    await self._handle_real_position_closed(
                        pos_id=pid,
                        instrument=instrument,
                        side=side,
                        volume=vol,
                        entry_price=entry_price,
                        exit_price=exit_price,
                        net_pnl=net_str,
                        src=src,
                        close_trigger=close_trigger,
                        raw_reason="broker_close",
                        balance=bal_str,
                        currency=notif_currency,
                        pnl_usd=usd_pnl_for_trigger,
                    )

    async def _poll_real_positions_for_closes(
        self, tick: TickSnapshot | None, *, force_refresh: bool = False
    ) -> None:
        if (
            self.active_mode != "real"
            or self.real is None
            or not callable(getattr(self.real, "list_positions", None))
        ):
            return
        now_m = monotonic()
        if not force_refresh:
            interval = (
                5.0
                if (
                    not self._real_positions_seeded
                    or self._known_real_positions
                    or self._missing_real_positions
                )
                else 15.0
            )
            if (
                self._last_real_position_poll_at > 0
                and (now_m - self._last_real_position_poll_at) < interval
            ):
                return
        self._last_real_position_poll_at = now_m
        if force_refresh and callable(getattr(self.real, "invalidate_cache", None)):
            self.real.invalidate_cache()
        try:
            positions = await self.real.list_positions(tick)
            await self.observe_real_positions(positions, tick)
        except Exception as exc:
            logger.debug("Real position close polling skipped: %s", exc)

    async def _on_exness_event(self, event: dict[str, Any]) -> None:
        pre_balance_raw = self._cached_real_balance_raw()
        if self.real is not None:
            self.real.apply_ws_event(event)
        ev_type = str(event.get("event_type") or event.get("event") or "").lower()
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else (
            event.get("data") if isinstance(event.get("data"), dict) else None
        )
        ev_body = payload if isinstance(payload, dict) else event

        def _pick(key: str) -> Any:
            val = ev_body.get(key)
            return val if val is not None else event.get(key)

        self._trace_real_event(ev_type, event)
        if ev_type in ("hmr", "hmr_event"):
            hmr_body = event.get("hmr") if isinstance(event.get("hmr"), dict) else ev_body
            active_val: bool | None = None
            if isinstance(hmr_body.get("active"), bool):
                active_val = bool(hmr_body["active"])
            elif isinstance(hmr_body.get("is_active"), bool):
                active_val = bool(hmr_body["is_active"])
            else:
                st_val = str(hmr_body.get("state") or hmr_body.get("status") or "").lower()
                if st_val in ("active", "started", "on", "true"):
                    active_val = True
                elif st_val in ("inactive", "ended", "off", "false"):
                    active_val = False
            if active_val is not None:
                raw_inst = (
                    hmr_body.get("instrument")
                    or hmr_body.get("symbol")
                    or event.get("instrument")
                    or event.get("symbol")
                )
                if raw_inst and is_supported_instrument(str(raw_inst)):
                    self._hmr_by_instrument[normalize_instrument(str(raw_inst))] = active_val
                else:
                    self._hmr_global = active_val
        elif ev_type in ("instruments", "instrument_event", "instrument_condition_event"):
            inst_body = (
                event.get("instrument_data")
                if isinstance(event.get("instrument_data"), dict)
                else ev_body
            )
            raw_inst = inst_body.get("instrument") or inst_body.get("symbol")
            new_mode = str(inst_body.get("trade_mode") or "").strip().lower()
            if raw_inst and new_mode and is_supported_instrument(str(raw_inst)):
                canon = normalize_instrument(str(raw_inst))
                cached_spec = self._symbol_specs.get(canon)
                if cached_spec is not None and cached_spec.trade_mode != new_mode:
                    self._symbol_specs[canon] = dataclasses.replace(
                        cached_spec, trade_mode=new_mode
                    )
                if (
                    self.real is not None
                    and normalize_instrument(self.real.rest.instrument_spec.instrument) == canon
                    and self.real.rest.instrument_spec.trade_mode != new_mode
                ):
                    self.real.rest._instrument_spec = dataclasses.replace(
                        self.real.rest.instrument_spec, trade_mode=new_mode
                    )
        elif ev_type == "transaction_event":
            cid = _pick("client_request_id")
            status = str(_pick("status") or "").lower()
            op_id = str(_pick("operation_id") or "") or None
            if cid and status in ("success", "confirmed", "completed", "rejected", "failed"):
                mapped = "confirmed" if status in ("success", "completed") else status
                self.store.resolve_pending_action(str(cid), status=mapped, operation_id=op_id)
                raw_pos_sub = ev_body.get("position")
                pos_sub = raw_pos_sub if isinstance(raw_pos_sub, dict) else {}
                pos_ev_id = str(_pick("position_id") or pos_sub.get("position_id") or "")
                ord_ev_id = str(_pick("order_id") or pos_sub.get("order_id") or "")
                fill_px = str(_pick("fill_price") or pos_sub.get("open_price") or "")
                self.chart_activity.settle(
                    str(cid), mapped, pos_ev_id,
                    fill_price=fill_px,
                    order_id=ord_ev_id,
                )
                if mapped == "confirmed" and pos_ev_id:
                    self.origins.bind_parked(f"cid:{cid}", pos_ev_id)
                    if ord_ev_id:
                        self.origins.bind_order(ord_ev_id, pos_ev_id)
                    self.autopilot.bind_position_context(
                        position_id=pos_ev_id,
                        client_request_id=str(cid),
                        order_id=ord_ev_id or None,
                        entry_price=fill_px or None,
                    )
                    if pos_ev_id not in self._known_real_positions:
                        self._last_real_position_poll_at = 0.0
        elif ev_type == "position_event":
            raw_pos_sub = ev_body.get("position")
            pos_sub = raw_pos_sub if isinstance(raw_pos_sub, dict) else ev_body
            state = str(
                pos_sub.get("state") or pos_sub.get("status") or event.get("state") or ""
            ).lower()
            pos_id = str(pos_sub.get("position_id") or event.get("position_id") or "")
            cid = pos_sub.get("client_request_id") or _pick("client_request_id")
            open_px = str(pos_sub.get("open_price") or _pick("open_price") or "")
            order_id = str(pos_sub.get("order_id") or _pick("order_id") or "")
            direction = str(
                pos_sub.get("direction")
                or pos_sub.get("side")
                or _pick("direction")
                or _pick("side")
                or ""
            ).lower()
            inst_ev = str(
                pos_sub.get("instrument") or _pick("instrument") or self.market_data.instrument
            )
            sl_ev = str(pos_sub.get("stop_loss_price") or _pick("stop_loss_price") or "")
            tp_ev = str(pos_sub.get("take_profit_price") or _pick("take_profit_price") or "")
            if cid and pos_id and state in ("open", "opened", "active"):
                self.origins.bind_parked(f"cid:{cid}", pos_id)
                self.chart_activity.settle(str(cid), "confirmed", pos_id, fill_price=open_px)
            if order_id and pos_id and state in ("open", "opened", "active"):
                self.origins.bind_order(order_id, pos_id)
                self.chart_activity.record(
                    "real", pos_id, inst_ev, direction,
                    "open", f"open:{pos_id}", price=open_px,
                    stop_loss=sl_ev, take_profit=tp_ev, originating_order=order_id,
                )
            if pos_id and state in ("open", "opened", "active"):
                self.autopilot.bind_position_context(
                    position_id=pos_id,
                    client_request_id=str(cid) if cid else None,
                    order_id=order_id or None,
                    entry_price=open_px or None,
                    stop_loss=sl_ev or None,
                    take_profit=tp_ev or None,
                    side=direction or None,
                )
                if pos_id not in self._known_real_positions:
                    self._last_real_position_poll_at = 0.0

        close_recs = (
            self._extract_real_ws_close_records(event) if self.active_mode == "real" else []
        )
        history_items: list[Any] = []
        history_fetched = False
        fetched_bal_raw: str | None = None
        for rec in close_recs:
            pos_id = str(rec.get("position_id") or "")
            if pos_id and self.notifier.is_delivered_or_pending(f"close:{pos_id}"):
                continue
            prev_pos = self._known_real_positions.get(pos_id) or (
                self._missing_real_positions[pos_id][0]
                if pos_id in self._missing_real_positions
                else None
            )
            if self._is_partial_close_record(rec, pos_id, prev_pos):
                # Part of it is still open. The position read tells what is left.
                await self._poll_real_positions_for_closes(
                    self.market_data.latest_tick, force_refresh=True
                )
                continue
            ctx = self.autopilot._trade_context_by_pos_id.get(pos_id) if pos_id else None
            instrument = str(
                rec.get("instrument")
                or (prev_pos.instrument if prev_pos is not None else "")
                or self.market_data.instrument
            )
            raw_kind = str(rec.get("type") or rec.get("deal_type") or "")
            kind_reason = (
                f"{raw_kind.lower()}_triggered"
                if raw_kind.lower() in ("sl", "tp", "stop_out")
                else ""
            )
            raw_reason = str(
                rec.get("reason")
                or rec.get("close_reason")
                or event.get("reason")
                or kind_reason
                or ""
            ).strip()
            # A position record's direction is the position side; a deal record's direction is
            # the CLOSING deal side (opposite of the position on Exness) and never wins.
            rec_is_position = ev_type == "position_event" or rec.get("open_price") is not None
            rec_side = str(rec.get("direction") or rec.get("side") or "").lower()
            known_side = str(
                (prev_pos.side if prev_pos is not None else "")
                or (str(ctx.get("side") or "") if isinstance(ctx, dict) else "")
                or (rec_side if rec_is_position else "")
            ).lower()
            close_side_hint = "" if rec_is_position else rec_side
            side_str = known_side
            entry_str = str(
                rec.get("open_price")
                or rec.get("entry_price")
                or (prev_pos.open_price if prev_pos is not None else "")
                or (str(ctx.get("entryPrice") or "") if isinstance(ctx, dict) else "")
            )
            exit_str = str(
                rec.get("close_price")
                or rec.get("exit_price")
                or rec.get("price")
                or ""
            )
            # A closed position is reported with volume 0 (what is left); take the closed lots.
            vol_str = first_lot(
                rec.get("volume"), prev_pos.volume if prev_pos is not None else None
            )
            event_net = rec.get("net_pnl")
            if isinstance(event_net, dict):
                event_net = event_net.get("amount")
            event_profit = rec.get("profit")
            if isinstance(event_profit, dict):
                event_profit = event_profit.get("amount")
            raw_comm_val = rec.get("commission")
            if isinstance(raw_comm_val, dict):
                raw_comm_val = raw_comm_val.get("amount")
            raw_swap_val = rec.get("swap")
            if isinstance(raw_swap_val, dict):
                raw_swap_val = raw_swap_val.get("amount")

            raw_comm_str = (
                str(raw_comm_val).strip()
                if raw_comm_val is not None and str(raw_comm_val).strip() != ""
                else (prev_pos.commission if prev_pos is not None else "")
            )
            raw_swap_str = (
                str(raw_swap_val).strip()
                if raw_swap_val is not None and str(raw_swap_val).strip() != ""
                else (prev_pos.swap if prev_pos is not None else "")
            )
            raw_pnl_str = ""
            if event_net is not None and str(event_net).strip() != "":
                raw_pnl_str = str(event_net).strip()
            elif event_profit is not None and str(event_profit).strip() != "":
                try:
                    p_dec = parse_decimal(str(event_profit))
                    c_dec = abs(parse_decimal(raw_comm_str)) if raw_comm_str else ZERO
                    s_dec = parse_decimal(raw_swap_str) if raw_swap_str else ZERO
                    raw_pnl_str = fmt_money(p_dec - c_dec + s_dec)
                except ValueError:
                    raw_pnl_str = str(event_profit).strip()

            bal_ev_val = rec.get("balance") or event.get("balance")
            if isinstance(bal_ev_val, dict):
                bal_ev_val = bal_ev_val.get("amount")
            bal_raw = str(bal_ev_val).strip() if bal_ev_val is not None else ""

            reason_generic = raw_reason.lower() in (
                "",
                "close",
                "closed",
                "broker_close",
                "deal",
                "position_closed",
            )
            needs_history = (
                not raw_pnl_str
                or not entry_str
                or not exit_str
                or not vol_str
                or not side_str
                or reason_generic
            )
            if not bal_raw and self.real is not None:
                if fetched_bal_raw is None:
                    fetched_bal_raw = await self._fetch_real_balance_raw(force_refresh=True)
                    if fetched_bal_raw:
                        self._last_real_position_poll_at = monotonic()
                bal_raw = fetched_bal_raw or ""
            if (
                needs_history
                and self.real is not None
                and callable(getattr(self.real, "list_history", None))
            ):
                if not history_fetched:
                    history_fetched = True
                    hist_cache = getattr(self.real, "_history_cache", None)
                    if isinstance(hist_cache, dict):
                        hist_cache.clear()
                    try:
                        hist_resp = await self.real.list_history(limit=50)
                        history_items = list(hist_resp.items or [])
                    except Exception as exc:
                        logger.debug("WS close history enrichment failed: %s", exc)
                matched = [
                    d
                    for d in history_items
                    if d.position_id == pos_id and d.kind in ("close", "sl", "tp", "stop_out")
                ]
                open_deal = next(
                    (
                        d
                        for d in history_items
                        if d.position_id == pos_id and getattr(d, "kind", "") == "open"
                    ),
                    None,
                )
                if matched:
                    matched_sorted = final_close_deals(
                        sorted(matched, key=lambda d: d.timestamp),
                        prev_pos.volume if prev_pos is not None else None,
                    )
                    latest = matched_sorted[-1]
                    total_raw_net = Decimal("0")
                    total_raw_comm = Decimal("0")
                    total_raw_swap = Decimal("0")
                    has_hist_net = False
                    has_hist_comm = False
                    has_hist_swap = False
                    for deal in matched_sorted:
                        if str(deal.net_pnl or "").strip():
                            try:
                                total_raw_net += parse_decimal(str(deal.net_pnl))
                                has_hist_net = True
                            except ValueError:
                                pass
                        if str(deal.commission or "").strip():
                            try:
                                total_raw_comm += parse_decimal(str(deal.commission))
                                has_hist_comm = True
                            except ValueError:
                                pass
                        if str(deal.swap or "").strip():
                            try:
                                total_raw_swap += parse_decimal(str(deal.swap))
                                has_hist_swap = True
                            except ValueError:
                                pass
                    if not raw_pnl_str and has_hist_net:
                        raw_pnl_str = str(total_raw_net)
                    if not raw_comm_str and has_hist_comm:
                        raw_comm_str = str(total_raw_comm)
                    if not raw_swap_str and has_hist_swap:
                        raw_swap_str = str(total_raw_swap)
                    instrument = latest.instrument or instrument
                    close_side_hint = close_side_hint or str(latest.side or "").lower()
                    if not side_str and latest.direction_source in ("open_deal", "registry"):
                        side_str = str(latest.direction or "")
                    entry_str = latest.entry_price or entry_str
                    exit_str = latest.vwap_exit or latest.exit_price or exit_str
                    vol_str = vol_str or latest.volume
                    if not raw_kind and latest.kind:
                        raw_kind = str(latest.kind)
                    if reason_generic and latest.reason:
                        raw_reason = str(latest.reason).strip()
                    elif reason_generic and latest.kind in ("sl", "tp", "stop_out"):
                        raw_reason = f"{latest.kind}_triggered"
                if open_deal is not None:
                    entry_str = entry_str or open_deal.entry_price
                    vol_str = vol_str or open_deal.volume
                    side_str = side_str or str(open_deal.side or "").lower()
                    instrument = instrument or open_deal.instrument
            if not side_str and close_side_hint:
                side_str = opposite_side(close_side_hint)

            if not raw_pnl_str and (
                not entry_str or not exit_str or not vol_str or not side_str
            ):
                if pos_id:
                    snapshot_pos = prev_pos or TradingPosition(
                        id=pos_id,
                        mode="real",
                        instrument=instrument,
                        side=side_str if side_str in ("buy", "sell") else "buy",
                        volume=vol_str,
                        open_price=entry_str,
                        current_price=exit_str,
                        floating_pnl=None,
                        commission=raw_comm_str or "0",
                        swap=raw_swap_str or "0",
                        used_margin="0.00",
                        opened_at=utc_now(),
                    )
                    self._known_real_positions.pop(pos_id, None)
                    self._missing_real_positions.setdefault(pos_id, (snapshot_pos, monotonic()))
                continue

            raw_reason = raw_reason or "broker_close"
            comm_usd = self.account_amount_usd(raw_comm_str, "real") or "0"
            swap_usd = self.account_amount_usd(raw_swap_str, "real") or "0"

            raw_pnl_sign: int | None = None
            if raw_pnl_str:
                try:
                    p_dec = parse_decimal(raw_pnl_str)
                    raw_pnl_sign = 1 if p_dec > ZERO else (-1 if p_dec < ZERO else 0)
                except ValueError:
                    pass
                pnl_str, notif_currency = self._format_real_money_for_notification(raw_pnl_str)
            else:
                notif_currency = "USD"
                pnl_str = self._compute_estimated_pnl_usd(
                    instrument=instrument,
                    side=side_str,
                    volume=vol_str,
                    entry_price=entry_str,
                    exit_price=exit_str,
                    mode="real",
                    commission_usd=comm_usd,
                    swap_usd=swap_usd,
                )

            usd_pnl_for_trigger = (
                self.account_amount_usd(raw_pnl_str, "real") if raw_pnl_str else ""
            ) or self._compute_estimated_pnl_usd(
                instrument=instrument,
                side=side_str,
                volume=vol_str,
                entry_price=entry_str,
                exit_price=exit_str,
                mode="real",
                commission_usd=comm_usd,
                swap_usd=swap_usd,
            )

            if not bal_raw and pre_balance_raw and raw_pnl_str:
                try:
                    est_bal = parse_decimal(pre_balance_raw) + parse_decimal(raw_pnl_str)
                    bal_raw = fmt_money(est_bal)
                except ValueError:
                    pass

            bal_str = ""
            if bal_raw:
                bal_fmt, bal_curr = self._format_real_money_for_notification(bal_raw)
                if bal_curr == notif_currency:
                    bal_str = bal_fmt

            src, close_trigger = self._infer_real_close_source_and_trigger(
                instrument=instrument,
                side=side_str,
                entry_price=entry_str,
                exit_price=exit_str,
                volume=vol_str,
                net_pnl=usd_pnl_for_trigger,
                commission=comm_usd,
                swap=swap_usd,
                raw_kind=raw_kind,
                raw_reason=raw_reason,
                prev_pos=prev_pos,
                pos_id=pos_id,
                raw_pnl_sign=raw_pnl_sign,
            )
            await self._handle_real_position_closed(
                pos_id=pos_id,
                instrument=instrument,
                side=side_str,
                volume=vol_str,
                entry_price=entry_str,
                exit_price=exit_str,
                net_pnl=pnl_str,
                src=src,
                close_trigger=close_trigger,
                raw_reason=raw_reason,
                balance=bal_str,
                currency=notif_currency,
                pnl_usd=usd_pnl_for_trigger,
            )

        ev_type_field = str(_pick("type") or _pick("deal_type") or "").strip().lower()
        ev_state_field = str(_pick("state") or "").strip().lower()
        is_explicit_open = ev_type_field == "open" or ev_state_field in (
            "open",
            "opened",
            "active",
        )
        if (
            self.active_mode == "real"
            and ev_type
            in ("transaction_event", "position_event", "order_event", "deal_event", "transactions")
            and (
                self._missing_real_positions
                or (
                    not close_recs
                    and not is_explicit_open
                    and bool(self._known_real_positions)
                )
            )
        ):
            await self._poll_real_positions_for_closes(
                self.market_data.latest_tick, force_refresh=True
            )

    @property
    def active_mode(self) -> TradingMode:
        raw = str(self.store.get_app_state()["mode"])
        return "real" if raw == "real" else "demo_sim"

    @property
    def active_instrument(self) -> str:
        return self.store.get_instrument()

    def _notification_secrets(self) -> tuple[str, ...]:
        """Credentials of the active account, scrubbed from every outgoing desk event."""
        creds = self.active_credentials
        if creds is None:
            return ()
        return tuple(v for v in (creds.api_key, creds.api_secret) if v)

    def _notification_bot_fields(self, payload: dict[str, Any]) -> dict[str, Any]:
        """botId / botName / positionOrigin for a desk event.

        Order: an explicit ``botId`` in the payload, the Python bot whose runtime call is in
        progress (its position row is written only after the call returns), then the owner of
        ``positionId`` (Python bot row, else AI Autopilot by origin). Manual and external
        positions get ``positionOrigin`` only. A Python bot closing its own position is a bot
        close, not a manual close.
        """
        out: dict[str, Any] = {}
        pid = str(payload.get("positionId") or "").strip()
        origin = self.origins.get_origin(pid) if pid else None
        bot = str(payload.get("botId") or "").strip() or CURRENT_BOT.get()
        if not bot and pid:
            bot = self.position_bot(pid)
        if not bot and origin in ("AI_AUTOPILOT", "PYTHON_BOT"):
            # A bot position that is not booked yet is still never called manual.
            bot = "ai_autopilot" if origin == "AI_AUTOPILOT" else "python_bot"
        if not payload.get("actor") and (actor := CURRENT_ACTOR.get()):
            out["actor"] = actor
        if bot:
            out["botId"] = bot
            name = str(payload.get("botName") or "").strip()
            if bot != "python_bot" and (not name or name == "python_bot"):
                out["botName"] = BOT_NAMES.get(bot, bot)
            if bot in BOT_IDS and (origin is None or origin == "EXTERNAL"):
                origin = "PYTHON_BOT"
        if origin and not payload.get("positionOrigin"):
            out["positionOrigin"] = origin
        if (
            payload.get("event") == "position_closed"
            and str(payload.get("source") or "") == "python_bot"
            and str(payload.get("closeTrigger") or "") in ("", "manual_close")
        ):
            out["closeTrigger"] = "bot_close"
        return out

    def position_bot(self, position_id: str) -> str | None:
        """Python bot whose ledger holds the position on the active account, else None."""
        try:
            return self.pybots.store.owner_of(self._origin_account_key(), str(position_id))
        except sqlite3.Error as exc:
            logger.debug("bot owner lookup for %s failed: %s", position_id, exc)
            return None

    def _gateway_account_id(self) -> str | None:
        """Gateway account registry id of the active credentials (desk event ``accountId``)."""
        creds = self.active_credentials
        gw = str(getattr(creds, "gateway_account_id", "") or "").strip() if creds else ""
        return gw or None

    async def symbol_quote(self, symbol: str) -> dict[str, Any] | None:
        """Read-only bid/ask of ``symbol`` for the gateway FX provider; never sends an order.

        Only symbols that map to a supported instrument and that the active broker account
        offers are answered (``None`` otherwise, the API turns it into 404). USDIDR is not an
        engine instrument, so it is unavailable by default.
        """
        raw = (symbol or "").strip().upper()
        if not raw or not is_supported_instrument(raw):
            return None
        canon = normalize_instrument(raw)
        if not raw.startswith(canon):
            return None
        profile = get_instrument_profile(canon)
        tick = self.market_data.latest_tick
        if tick is not None and normalize_instrument(tick.instrument) == canon:
            return {
                "symbol": raw,
                "bid": fmt_price(tick.bid, tick.point_digits),
                "ask": fmt_price(tick.ask, tick.point_digits),
                "time": tick.observed_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
            }
        broker_symbol = self._symbol_map.get(canon)
        if self.real is None or broker_symbol is None:
            return None
        snap = await self._symbol_quote(canon, broker_symbol, profile.point_digits)
        if snap.get("bid") is None or snap.get("ask") is None or not snap.get("quoteAt"):
            return None
        quote_at = datetime.fromisoformat(str(snap["quoteAt"]).replace("Z", "+00:00"))
        return {
            "symbol": raw,
            "bid": snap["bid"],
            "ask": snap["ask"],
            "time": quote_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        }

    def _origin_account_key(self) -> str:
        if self.active_mode == "real":
            return self.store.active_account_key or "real"
        return DEMO_ACCOUNT_KEY

    def _tag_entry_comment(self, source: str, cid: str, comment: str | None) -> str:
        return tag_comment(origin_for_source(source), cid, comment)

    def _register_origin(
        self,
        source: str,
        cid: str,
        comment: str | None,
        *,
        position_id: str | None = None,
        order_id: str | None = None,
    ) -> None:
        """Persist who opened a position (or park the row for a resting order)."""
        try:
            origin = origin_for_source(source)
            parked = f"order:{order_id}" if order_id and not position_id else None
            self.origins.register(
                position_id,
                origin,
                client_order_id=cid,
                comment_tag=comment if (comment or "").startswith("nyx:") else None,
                parked_key=parked,
            )
        except Exception as exc:  # registry failures must never block an order
            logger.warning("Position origin registration failed: %s", exc)

    def season_account_key(self, account: TradingAccount) -> str:
        """desk_baselines / season_archive key of the active account."""
        if self.active_adapter().mode == "demo_sim":
            return DEMO_ACCOUNT_KEY
        real_id = getattr(getattr(self.real, "_rest", None), "account_id", "") or ""
        return f"real:{real_id}:{account.currency}"

    async def season_cutoff(self) -> datetime | None:
        """Baseline timestamp of the current season once a Reset Desk created season 2+."""
        adapter = self.active_adapter()
        account = await adapter.get_account(self.market_data.latest_tick)
        return current_baseline_timestamp(self.store, self.season_account_key(account))

    def ai_journal_entries(self, *, mode: TradingMode | None = None, limit: int = 200) -> list[Any]:
        """Closed-trade journal rows of AI_AUTOPILOT positions only (newest first).

        Loss streaks, the state machine and the AI journal evaluation read this, never the
        manual or external trades.
        """
        entries = self.store.list_trade_journal(mode=mode or self.active_mode, limit=limit)
        return ai_autopilot_only(entries, self.origins.origin_map())

    def consecutive_ai_losses(self, *, mode: TradingMode | None = None) -> int:
        return consecutive_ai_losses(self.ai_journal_entries(mode=mode))

    async def performance_summary(
        self, *, season_id: int | None = None, origin: str = "all"
    ) -> dict[str, Any]:
        """Period Start Balance, growth, equity curve and true max drawdown since the baseline.

        Without ``season_id`` the latest season (set by Reset Desk) is used, so KPIs, the equity
        curve and the max drawdown only cover trades after that season's baseline timestamp.
        """
        origin_filter = normalize_origin_filter(origin)
        adapter = self.active_adapter()
        account = await adapter.get_account(self.market_data.latest_tick)
        deals: list[Any] = []
        cursor: str | None = None
        seen: set[str] = set()
        for _ in range(10):
            page = await adapter.list_history(limit=200, cursor=cursor)
            deals.extend(page.items)
            cursor = page.next_cursor
            if not cursor or cursor in seen:
                break
            seen.add(cursor)
        known_initial: Decimal | None = None
        account_key = self.season_account_key(account)
        if adapter.mode == "demo_sim":
            row = self.store.get_demo_profile_row()
            try:
                known_initial = parse_decimal(str(row["initial_balance"])) * parse_decimal(
                    str(row["account_units_per_usd"])
                )
            except (KeyError, ValueError):
                known_initial = None
        effective_season = season_id or current_season_id(self.store, account_key)
        baseline = ensure_baseline(
            self.store,
            account_key=account_key,
            current_balance=parse_decimal(account.balance),
            deals=deals,
            known_initial_balance=known_initial,
            season_id=effective_season,
        )
        summary = build_performance_summary(account=account, deals=deals, baseline=baseline)
        origins = self.origins.origin_map()
        period = [d for d in deals if d.timestamp >= baseline.timestamp]
        summary["origin"] = origin_filter
        summary["kpis"] = build_origin_kpis(period, origins, origin_filter)
        summary["byOrigin"] = {
            "ai": build_origin_kpis(period, origins, "ai"),
            "manual": build_origin_kpis(period, origins, "manual"),
            # Subset of "manual" (everything that is not AI): the Python bots on their own.
            "bot": build_origin_kpis(period, origins, "bot"),
        }
        return summary

    def active_adapter(self) -> TradingAdapter:
        if self.active_mode == "real":
            if self.real is None:
                raise RuntimeError("Real Exness adapter is not configured")
            return self.real
        return self.demo

    def set_mode(self, mode: TradingMode) -> TradingStatus:
        if mode == "real":
            if self.real is None:
                raise ValueError("Cannot switch to real mode: Exness credentials not configured")
            if self.real.rest.access_point is None:
                raise ValueError("Cannot switch to real mode: Exness access point not connected")
        prev_mode = self.active_mode
        if mode != prev_mode:
            self._known_real_positions.clear()
            self._missing_real_positions.clear()
            self._close_intents.clear()
            self._real_positions_seeded = False
            self._last_real_position_poll_at = 0.0
            cfg_ap = self.store.get_autopilot_config()
            if cfg_ap.enabled:
                self.store.set_autopilot_enabled(False, reason="mode_switched")
            if mode == "real":
                if cfg_ap.schedule_enabled:
                    self.store.set_autopilot_schedule_enabled(
                        False, reason="mode_switched_to_real"
                    )
            elif cfg_ap.schedule_enabled:
                snap = evaluate_schedule_window(
                    start_time=cfg_ap.schedule_start_time,
                    end_time=cfg_ap.schedule_end_time,
                    days=cfg_ap.schedule_days,
                    timezone_name=cfg_ap.schedule_timezone,
                    now=utc_now(),
                )
                self.store.set_autopilot_schedule_runtime(
                    suppressed_window_key=snap.window_key if snap.in_window else None,
                    override_outside=False,
                )
            self.autopilot._active_session_id = None
            self.autopilot._armed_plans = []
        self.store.set_mode(mode)
        return self.get_status()

    async def set_instrument(self, instrument: str) -> TradingStatus:
        """Switch the single active trading instrument when no open exposure exists."""
        if not is_supported_instrument(instrument):
            supported = ", ".join(SUPPORTED_INSTRUMENTS)
            raise ValueError(
                f"Simbol {str(instrument)[:32]!r} tidak didukung engine. "
                f"Engine hanya memperdagangkan: {supported}."
            )
        canonical = normalize_instrument(instrument)
        if canonical == self.active_instrument:
            return self.get_status()
        if canonical not in self.tradable_instruments():
            offered = ", ".join(self.tradable_instruments()) or "-"
            raise ValueError(
                f"Instrumen {canonical} tidak tersedia di akun Exness aktif. "
                f"Simbol yang tersedia: {offered}"
            )

        adapter = self.active_adapter()
        quote = self.market_data.latest_tick
        open_positions = await adapter.list_positions(quote)
        orders = await adapter.list_orders()
        active_pending = [
            o
            for o in orders
            if o.order_type in ("limit", "stop") and o.state in ("pending_new", "placed")
        ]
        if open_positions or active_pending:
            raise RuntimeError(
                f"Cannot switch instrument to {canonical}: "
                f"{len(open_positions)} open position(s) and "
                f"{len(active_pending)} active pending order(s) exist. "
                "Close all open positions and cancel active pending orders first."
            )

        self.store.set_instrument(canonical)
        profile = get_instrument_profile(canonical)
        self.demo.sync_instrument(canonical)

        self.store.sync_active_instrument_risk_limits(canonical)

        self.market_data.reset(canonical, profile.point_digits)
        self._pivot_cache = None
        self.demo.clear_candles_cache()
        self.hmr_active = False
        if self.real is not None:
            self.real.clear_caches()
            self.real.invalidate_cache()
            is_real_cent = self.real.account_type == "standard_cent"
            self.real.rest._instrument_spec = InstrumentSpec(
                instrument=canonical,
                point_digits=profile.point_digits,
                contract_size=profile.effective_contract_size(
                    "standard_cent" if is_real_cent else "standard"
                ),
                volume_min=profile.volume_min,
                volume_max=profile.volume_max,
                volume_step=profile.volume_step,
            )

        reset_autopilot = getattr(self.autopilot, "reset_for_instrument_switch", None)
        if callable(reset_autopilot):
            reset_autopilot()

        if self.real is not None and self.real.rest.access_point is not None:
            try:
                if self.ws_client is not None:
                    await self.ws_client.stop()
                symbol = self._symbol_map.get(canonical) or await self.real.rest.resolve_instrument(
                    canonical
                )
                spec = await self.real.rest.get_instrument_conditions(symbol)
                self._symbol_specs[canonical] = spec
                self.market_data.reset(spec.instrument, spec.point_digits)
                self._instrument_quotes.pop(canonical, None)
                self._live_symbol_checks.clear()
                if self.ws_client is not None:
                    await self.ws_client.set_extra_symbols(
                        self._wanted_extra_symbols(spec.instrument)
                    )
                    await self.ws_client.start(spec.instrument)
            except Exception as exc:
                logger.warning(
                    "Exness re-subscription for %s failed (continuing non-fatally): %s",
                    canonical,
                    exc,
                )

        status = self.get_status()
        await self.broadcast_ws_event(
            {"type": "status", "status": status.model_dump(mode="json", by_alias=True)}
        )
        return status

    def get_status(self) -> TradingStatus:
        active_inst = normalize_instrument(self.market_data.instrument)
        limits = self.store.get_risk_limits(instrument=active_inst)
        halt = self.kill_switch.status()
        autopilot_state = self.store.get_autopilot_state(halt_active_override=halt.active)
        quote = self.market_data.latest_tick
        mh = evaluate_market_hours(active_inst)
        profile = get_instrument_profile(active_inst)
        exness_connected = bool(
            self.real is not None
            and self.real.rest.access_point is not None
            and (self.ws_client is None or self.ws_client.ticks_connected)
        )
        eff_cs = profile.contract_size
        real_spec = getattr(getattr(self.real, "rest", None), "instrument_spec", None)
        if self.active_mode == "real" and real_spec is not None:
            spec_cs = real_spec.contract_size
            acct_type = getattr(self.real, "account_type", "standard")
            eff_cs = (
                spec_cs / Decimal("100")
                if acct_type == "standard_cent" and profile.supports_cent
                else spec_cs
            )
        else:
            try:
                demo_row = self.store.get_demo_profile_row()
                raw_units = str(demo_row.get("account_units_per_usd") or "1")
                units = max(Decimal("1"), parse_decimal(raw_units))
                eff_cs = parse_decimal(str(demo_row["contract_size"])) / units
            except Exception:
                eff_cs = profile.contract_size
        try:
            ref_lot = parse_decimal(limits.max_lot_per_trade)
        except ValueError:
            ref_lot = profile.volume_min

        return TradingStatus(
            mode=self.active_mode,
            instrument=self.market_data.instrument,
            supportedInstruments=self.tradable_instruments(),
            exnessConnected=exness_connected,
            exnessAccessPoint=self.real.rest.access_point if self.real else None,
            marketFeedSource=self.market_data.feed_source,  # type: ignore[arg-type]
            realAccountConfigured=self.real is not None,
            autopilotPhase=autopilot_state.phase,
            haltActive=halt.active,
            haltReason=halt.reason,
            marketHours=TradingMarketHours(
                instrument=mh.instrument,
                isOpen=mh.is_open,
                is24x7=mh.is_24x7,
                status=mh.status,
                reason=mh.reason,
                nextTransitionUtc=mh.next_transition_utc,
            ),
            quote=(
                quote.to_schema(
                    max_age_ms=limits.max_quote_age_ms,
                    contract_size=eff_cs,
                    ref_lot=ref_lot,
                )
                if quote
                else None
            ),
        )

    def _guard_spec(
        self, mode: TradingMode, contract_size: str, *, instrument: str | None = None
    ) -> InstrumentSpec:
        if instrument is not None and not self._is_active_instrument(instrument):
            if mode == "real":
                # Live multi-instrument: the broker spec of THAT symbol (raw contract size,
                # volume rules, digits), exactly as the active instrument uses its own.
                spec = self.broker_spec(instrument)
                if spec is None:
                    raise ValueError(f"SYMBOL_SPEC_MISSING:{normalize_instrument(instrument)}")
                return spec
            other = get_instrument_profile(instrument)
            return InstrumentSpec(
                instrument=other.symbol,
                point_digits=other.point_digits,
                contract_size=self.contract_size_for_instrument(mode, other.symbol),
                volume_min=other.volume_min,
                volume_max=other.volume_max,
                volume_step=other.volume_step,
            )
        if mode == "real" and self.real is not None:
            return self.real.rest.instrument_spec
        profile = get_instrument_profile(self.active_instrument)
        return InstrumentSpec(
            instrument=self.market_data.instrument,
            point_digits=profile.point_digits,
            contract_size=parse_decimal(contract_size),
            volume_min=profile.volume_min,
            volume_max=profile.volume_max,
            volume_step=profile.volume_step,
        )

    async def _entry_risk_account(
        self, adapter: TradingAdapter, quote: TickSnapshot | None, orders: list[TradingOrder]
    ) -> TradingAccount:
        account = await adapter.get_account(quote)
        pending = sum(
            1
            for order in orders
            if order.order_type in ("limit", "stop") and order.state in ("placed", "pending_new")
        )
        return account.model_copy(
            update={"open_positions_count": account.open_positions_count + pending}
        )

    async def open_position_guarded(
        self,
        req: TradingOpenPositionRequest,
        *,
        source: str = "manual",
        client_request_id: str | None = None,
        expected_entry_price: str | None = None,
        max_drift_usd: Decimal | None = None,
        reason: str | None = None,
        entry_cycle_log_id: str | None = None,
        armed_plan: bool = False,
    ) -> tuple[RiskDecision, TradingOperationAck | None]:
        async with self._order_entry_lock:
            adapter = self.active_adapter()
            cid = client_request_id or str(uuid.uuid4())
            eff_instrument = (
                normalize_instrument(req.instrument)
                if req.instrument and req.instrument.strip()
                else self.market_data.instrument
            )
            # A Python bot order on another instrument is checked against THAT instrument's
            # quote, contract spec and limits; everything else keeps the active stream.
            cross = self._bot_cross_instrument(source, eff_instrument)
            quote = (
                self.quote_for_instrument(eff_instrument)
                if cross
                else self.market_data.latest_tick
            )
            eff_req = req.model_copy(
                update={
                    "instrument": eff_instrument,
                    "comment": self._tag_entry_comment(source, cid, req.comment),
                }
            )
            trace_entry = {
                "entry_type": "armed_plan" if armed_plan else "market",
                "cycle_log_id": entry_cycle_log_id or active_cycle_log_id.get(),
                "instrument": eff_instrument,
                "side": req.side,
                "stop_loss": req.stop_loss,
            }
            if cross and adapter.mode == "real":
                why = await self._live_cross_order_problem(eff_instrument, quote)
                if why:
                    self._trace(
                        adapter.mode, "market", "rejected", request_id=cid, reason=why,
                        **trace_entry,
                    )
                    return RiskDecision(allowed=False, reasons=[why]), None
            if source in AI_SOURCES:
                blackout = await self.economic_calendar.active_blackout(utc_now())
                if blackout is not None:
                    self._trace(
                        adapter.mode, "market", "rejected", request_id=cid,
                        reason=f"HIGH_IMPACT_NEWS_BLACKOUT ({blackout.name})", **trace_entry,
                    )
                    return (
                        RiskDecision(
                            allowed=False,
                            reasons=[f"HIGH_IMPACT_NEWS_BLACKOUT ({blackout.name})"],
                        ),
                        None,
                    )
            open_positions = await adapter.list_positions(quote)
            pending_orders = await adapter.list_orders()
            account = await self._entry_risk_account(adapter, quote, pending_orders)
            decision = self.guard.evaluate(
                RiskEvaluationInput(
                    instrument=eff_instrument,
                    side=req.side,
                    volume=req.volume,
                    stop_loss=req.stop_loss,
                    take_profit=req.take_profit,
                    source=source,
                    order_type="market",
                    expected_entry_price=expected_entry_price,
                    max_drift_usd=max_drift_usd,
                    hmr_active=self.is_hmr_active(eff_instrument, mode=adapter.mode),
                ),
                account=account,
                quote=quote,
                limits=self.store.get_risk_limits(instrument=eff_instrument),
                open_positions=open_positions,
                pending_orders=pending_orders,
                instrument_spec=self._guard_spec(
                    adapter.mode,
                    account.contract_size,
                    instrument=eff_instrument if cross else None,
                ),
                enforce_market_hours=(
                    adapter.mode == "real"
                    and (source in AI_ORDER_SOURCES or source in PYTHON_BOT_SOURCES)
                ),
            )
            if not decision.allowed or quote is None:
                self._trace(
                    adapter.mode, "market", "rejected", request_id=cid,
                    reason=", ".join(decision.reasons) or "MISSING_QUOTE", **trace_entry,
                )
                return decision, None

            self._trace(
                adapter.mode, "market", "submitted", request_id=cid,
                reason=reason or req.comment or source, **trace_entry,
            )
            if adapter.mode == "real":
                self.store.record_pending_action(
                    client_request_id=cid,
                    mode="real",
                    action_type="open_position",
                    instrument=eff_instrument,
                    side=req.side,
                    volume=req.volume,
                    risk_limits_version=decision.risk_limits_version,
                    risk_limits_snapshot=decision.risk_limits_snapshot,
                )
            if adapter.mode == "real" and source in AI_SOURCES:
                self.chart_activity.record(
                    "real", "", eff_instrument, req.side,
                    "open", f"open:{cid}", stop_loss=req.stop_loss, request_id=cid,
                    take_profit=req.take_profit,
                )
            try:
                if adapter is self.demo:
                    if (
                        eff_req.deviation_points is None
                        and self.active_account_type() == "pro"
                        and is_requote_execution_symbol("pro", eff_instrument)
                    ):
                        dev = self._pro_deviation_points(eff_instrument)
                        if dev is not None:
                            eff_req = eff_req.model_copy(update={"deviation_points": dev})
                    ack = await self.demo.open_position(
                        eff_req, quote, cid, requested_price=expected_entry_price
                    )
                else:
                    ack = await adapter.open_position(eff_req, quote, cid)
            except (ValueError, ExnessError) as exc:
                self._trace_error(adapter.mode, "market", exc, request_id=cid)
                raise
            ack = self._stamp_limits_receipt(ack, cid, decision)
            fill_price = None
            if adapter.mode == "demo_sim" and ack.status == "confirmed":
                fill = quote.ask if req.side == "buy" else quote.bid
                fill_price = fmt_price(fill, quote.point_digits)
            # The simulator returns a protective SL/TP order ID for a market entry.
            trace_ack = ack.model_copy(update={"order_id": None}) if ack.mode == "demo_sim" else ack
            self._trace_ack("market", cid, trace_ack, price=fill_price)
            if adapter.mode == "real":
                self._record_or_resolve_real_ack(cid, ack)
                self.chart_activity.settle(cid, ack.status, ack.position_id or "")
            elif ack.status == "confirmed" and ack.position_id and source in AI_SOURCES:
                fill = quote.ask if req.side == "buy" else quote.bid
                self.chart_activity.record(
                    adapter.mode, ack.position_id, req.instrument or quote.instrument, req.side,
                    "open", f"open:{ack.position_id}", stop_loss=req.stop_loss,
                    price=fmt_price(fill, quote.point_digits), take_profit=req.take_profit,
                )
            if ack.status not in ("rejected", "failed"):
                entry_px = quote.ask if req.side == "buy" else quote.bid
                entry_px_str = fmt_price(entry_px, quote.point_digits)
                pos_id = ack.position_id or ack.operation_id
                self._register_origin(
                    source, cid, eff_req.comment, position_id=ack.position_id,
                )
                self.autopilot.capture_open_trade_context(
                    position_id=ack.position_id,
                    client_request_id=cid,
                    side=req.side,
                    entry_price=entry_px_str,
                    stop_loss=req.stop_loss,
                    take_profit=req.take_profit,
                    spread_usd=float(quote.spread_usd),
                    entry_source=source,
                    opened_at=utc_now().isoformat(),
                )
                self.notifier.emit(
                    {
                        "event": "position_opened",
                        "mode": adapter.mode,
                        "instrument": req.instrument or self.market_data.instrument,
                        "side": req.side,
                        "volume": req.volume,
                        "positionId": pos_id,
                        "entryPrice": entry_px_str,
                        "stopLoss": req.stop_loss or "",
                        "takeProfit": req.take_profit or "",
                        "source": source,
                    },
                    dedupe_key=f"open:{pos_id}" if pos_id else None,
                )
                if adapter.mode == "real":
                    if ack.position_id:
                        self._known_real_positions[ack.position_id] = TradingPosition(
                            id=ack.position_id,
                            mode="real",
                            instrument=req.instrument or self.market_data.instrument,
                            side=req.side,
                            volume=req.volume,
                            openPrice=entry_px_str,
                            currentPrice=entry_px_str,
                            stopLoss=req.stop_loss,
                            takeProfit=req.take_profit,
                            floatingPnl="0.00",
                            commission="0.00",
                            swap="0.00",
                            usedMargin="0.00",
                            openedAt=utc_now(),
                        )
                        self._real_positions_seeded = True
                    self._last_real_position_poll_at = 0.0
            return decision, ack

    def _latest_demo_close_details(self, position_id: str) -> tuple[str, str]:
        """Return (net_pnl, current_balance) for the most recent close deal of a demo position."""
        try:
            with self.store.connect() as conn:
                deal = conn.execute(
                    "SELECT net_pnl, swap, volume FROM demo_deals "
                    "WHERE position_id = ? AND kind != 'open' "
                    "ORDER BY rowid DESC LIMIT 1",
                    (position_id,),
                ).fetchone()
                pos_row = conn.execute(
                    "SELECT commission, volume, state FROM demo_positions WHERE id = ?",
                    (position_id,),
                ).fetchone()
                if pos_row is None:
                    pos_row = conn.execute(
                        "SELECT commission, volume, 'closed' AS state FROM demo_deals "
                        "WHERE position_id = ? AND kind = 'open' "
                        "ORDER BY rowid DESC LIMIT 1",
                        (position_id,),
                    ).fetchone()
                prof = conn.execute("SELECT balance FROM demo_profile WHERE id = 1").fetchone()
                pnl = ""
                if deal is not None and deal["net_pnl"] is not None:
                    net_dec = parse_decimal(str(deal["net_pnl"]))
                    open_comm = (
                        abs(parse_decimal(str(pos_row["commission"])))
                        if pos_row is not None and pos_row["commission"] is not None
                        else ZERO
                    )
                    left = parse_decimal(str(pos_row["volume"])) if pos_row is not None else ZERO
                    if pos_row is not None and pos_row["state"] == "open" and left > ZERO:
                        # Partial close: the row now carries the commission of what is left.
                        open_comm *= parse_decimal(str(deal["volume"])) / left
                    swap_dec = (
                        parse_decimal(str(deal["swap"]))
                        if deal["swap"] is not None
                        else ZERO
                    )
                    pnl = fmt_money(net_dec - open_comm + swap_dec)
                bal = fmt_money(parse_decimal(str(prof["balance"]))) if prof is not None else ""
                return pnl, bal
        except Exception as exc:
            logger.debug("Latest demo close details lookup skipped: %s", exc)
            return "", ""

    def _broker_lot_rules(self, instrument: str) -> tuple[Decimal, Decimal, str]:
        """(minLot, lotStep, symbol) from the live broker spec, profile as fallback."""
        canon = normalize_instrument(instrument)
        if self.real is not None:
            spec = self.real.rest.instrument_spec
            if normalize_instrument(spec.instrument) == canon:
                return spec.volume_min, spec.volume_step, spec.instrument
            cached = self._symbol_specs.get(canon)
            if cached is not None:
                return cached.volume_min, cached.volume_step, cached.instrument
        profile = get_instrument_profile(canon)
        return profile.volume_min, profile.volume_step, canon

    def _validate_partial_close(self, position: TradingPosition, volume: Decimal) -> None:
        """Partial closes must respect broker minLot/lotStep for both legs."""
        try:
            open_vol = parse_decimal(position.volume)
        except ValueError:
            return
        min_lot, step, symbol = self._broker_lot_rules(position.instrument)
        if volume <= ZERO or volume > open_vol:
            raise ValueError(
                f"Volume close {fmt_lot(volume)} tidak valid untuk posisi {fmt_lot(open_vol)} lot."
            )
        if volume == open_vol:
            return
        remainder = open_vol - volume
        if volume < min_lot:
            raise ValueError(
                f"Partial close ditolak: volume {fmt_lot(volume)} lot di bawah minimum broker "
                f"{fmt_lot(min_lot)} lot untuk {symbol}."
            )
        if step > ZERO and (volume % step != ZERO or remainder % step != ZERO):
            raise ValueError(
                f"Partial close ditolak: volume harus kelipatan lot step {fmt_lot(step)} "
                f"untuk {symbol}."
            )
        if remainder < min_lot:
            raise ValueError(
                f"Partial close ditolak: sisa posisi {fmt_lot(remainder)} lot di bawah minimum "
                f"broker {fmt_lot(min_lot)} lot untuk {symbol}. Tutup penuh, atau sisakan minimal "
                f"{fmt_lot(min_lot)} lot."
            )

    def _reject_protected(
        self,
        mode: TradingMode,
        kind: str,
        cid: str,
        decision: RiskDecision,
        trace_fields: dict[str, Any],
    ) -> tuple[RiskDecision, None]:
        """Trace an AI attempt on a MANUAL/EXTERNAL position (the guard already audited it)."""
        fields = {k: v for k, v in trace_fields.items() if k != "request_id"}
        self._trace(
            mode, kind, "rejected", request_id=cid, reason=", ".join(decision.reasons), **fields
        )
        return decision, None

    async def close_position_guarded(
        self,
        position_id: str,
        *,
        volume: Decimal | None = None,
        quote: TickSnapshot,
        source: str = "manual",
        client_request_id: str | None = None,
        reason: str | None = None,
    ) -> TradingOperationAck:
        adapter = self.active_adapter()
        pre_balance_raw = self._cached_real_balance_raw() if adapter.mode == "real" else ""
        target_pos = None
        try:
            positions = await adapter.list_positions(quote)
            target_pos = next((p for p in positions if p.id == position_id), None)
        except Exception:
            target_pos = None
        if target_pos is None and adapter.mode == "real":
            target_pos = self._known_real_positions.get(position_id)
        cid = client_request_id or str(uuid.uuid4())
        protected = self.guard.check_position_protection(
            self.origins, source=source, position_id=position_id,
            comment=target_pos.comment if target_pos is not None else None,
        )
        if not protected.allowed:
            self._reject_protected(
                adapter.mode, "close", cid, protected, {"position_id": position_id}
            )
            return TradingOperationAck(
                operationId=cid,
                clientRequestId=cid,
                status="rejected",
                mode=adapter.mode,
                positionId=position_id,
                message="; ".join(protected.reasons),
                reasonCode="MANUAL_POSITION_PROTECTED",
            )
        if adapter.mode == "real" and volume is not None and target_pos is not None:
            self._validate_partial_close(target_pos, volume)
        open_vol = positive_lot(target_pos.volume) if target_pos is not None else ZERO
        # The whole volume given explicitly is a full close, not a partial one.
        partial = volume is not None and not (open_vol > ZERO and volume >= open_vol)
        remaining = open_vol - volume if partial and volume is not None else ZERO
        close_trigger, close_actor = {
            "ai_agent": ("ai_close", "ai"),
            "autopilot": ("ai_close", "ai"),
            "bot": ("ai_close", "ai"),
            "mcp": ("ai_close", "ai"),
            "python_bot": ("bot_close", "python_bot"),
        }.get(source, ("manual_close", "manual"))
        if CURRENT_ACTOR.get() == "ai_autopilot":
            close_trigger, close_actor = "ai_close", "ai"

        if adapter.mode == "real":
            self.store.record_pending_action(
                client_request_id=cid,
                mode="real",
                action_type="close_position",
                instrument=(
                    target_pos.instrument
                    if target_pos is not None and target_pos.instrument
                    else self.market_data.instrument
                ),
                side=None,
                volume=str(volume) if volume is not None else None,
            )
        self._trace(
            adapter.mode, "close", "submitted", request_id=cid, position_id=position_id,
            reason=reason or source,
        )
        if adapter.mode == "real":
            # Known before it is sent: the broker's own event can arrive before the answer.
            self._close_intents[position_id] = CloseIntent(
                source=source,
                trigger=close_trigger,
                reason=reason or "",
                partial=partial,
                volume=volume if partial and volume is not None else open_vol,
                cid=cid,
                actor=CURRENT_ACTOR.get() or "",
                at=monotonic(),
            )
        try:
            ack = await adapter.close_position(position_id, volume, quote, cid)
        except Exception as exc:
            status = exc.http_status if isinstance(exc, ExnessError) else None
            if isinstance(exc, ValueError) or (status is not None and 400 <= status < 500):
                self._close_intents.pop(position_id, None)  # refused; anything else may still fill
            raise
        if ack.status in ("rejected", "failed"):
            self._close_intents.pop(position_id, None)
        self._trace_ack("close", cid, ack, position_id=position_id, reason=reason or source)
        if adapter.mode == "real":
            self._record_or_resolve_real_ack(cid, ack)
        if ack.status == "confirmed" and target_pos is not None:
            fill = quote.bid if target_pos.side == "buy" else quote.ask
            self.chart_activity.record(
                adapter.mode, position_id, target_pos.instrument, target_pos.side,
                "close", (
                    f"close:{position_id}:{cid}" if partial else f"close:{position_id}"
                ), ai_only=source not in AI_SOURCES,
                price=fmt_price(fill, quote.point_digits) if adapter.mode == "demo_sim" else None,
            )
        if ack.status not in ("rejected", "failed"):
            ctx = self.autopilot._trade_context_by_pos_id.get(position_id)
            side = (
                target_pos.side
                if target_pos is not None
                else (str(ctx.get("side") or "") if isinstance(ctx, dict) else "")
            ).lower()
            instrument = (
                target_pos.instrument if target_pos is not None else self.market_data.instrument
            )
            closed_vol = (
                fmt_lot(volume)
                if volume is not None
                else (target_pos.volume if target_pos is not None else "")
            )
            entry_price = (
                target_pos.open_price
                if target_pos is not None
                else (str(ctx.get("entryPrice") or "") if isinstance(ctx, dict) else "")
            )
            exit_px = quote.bid if side == "buy" else (quote.ask if side == "sell" else quote.bid)
            exit_px_str = fmt_price(exit_px, quote.point_digits)
            net_pnl = ""
            balance = ""
            notif_currency = "USD"
            usd_pnl_for_journal = ""
            if adapter.mode == "demo_sim":
                net_pnl, balance = self._latest_demo_close_details(position_id)
                if net_pnl:
                    notif_currency = self._demo_currency()
                if not net_pnl:
                    net_pnl = self._compute_estimated_pnl_usd(
                        instrument=instrument,
                        side=side,
                        volume=closed_vol,
                        entry_price=entry_price,
                        exit_price=exit_px_str,
                        mode="demo_sim",
                    )
                usd_pnl_for_journal = net_pnl
            else:
                share = volume / open_vol if partial and volume and open_vol > ZERO else Decimal(1)

                def of_closed(raw: Any) -> str:
                    """The part of a whole-position amount that belongs to the closed lots."""
                    text = str(raw or "").strip()
                    if not text or share == 1:
                        return text
                    try:
                        return fmt_money(parse_decimal(text) * share)
                    except ValueError:
                        return ""

                raw_float = of_closed(target_pos.floating_pnl) if target_pos is not None else ""
                comm_usd = (
                    self.account_amount_usd(of_closed(target_pos.commission), "real") or "0"
                    if target_pos is not None
                    else "0"
                )
                swap_usd = (
                    self.account_amount_usd(of_closed(target_pos.swap), "real") or "0"
                    if target_pos is not None
                    else "0"
                )
                raw_pnl_for_bal = ""
                if raw_float:
                    net_pnl, notif_currency = self._format_real_money_for_notification(raw_float)
                    raw_pnl_for_bal = raw_float
                    usd_pnl_for_journal = self.account_amount_usd(raw_float, "real")
                if not net_pnl:
                    notif_currency = "USD"
                    net_pnl = self._compute_estimated_pnl_usd(
                        instrument=instrument,
                        side=side,
                        volume=closed_vol,
                        entry_price=entry_price,
                        exit_price=exit_px_str,
                        mode="real",
                        commission_usd=comm_usd,
                        swap_usd=swap_usd,
                    )
                    usd_pnl_for_journal = net_pnl
                elif not usd_pnl_for_journal:
                    usd_pnl_for_journal = self._compute_estimated_pnl_usd(
                        instrument=instrument,
                        side=side,
                        volume=closed_vol,
                        entry_price=entry_price,
                        exit_price=exit_px_str,
                        mode="real",
                        commission_usd=comm_usd,
                        swap_usd=swap_usd,
                    )
                post_bal_raw = await self._fetch_real_balance_raw(force_refresh=True)
                if not post_bal_raw and pre_balance_raw and raw_pnl_for_bal:
                    try:
                        est_bal = parse_decimal(pre_balance_raw) + parse_decimal(raw_pnl_for_bal)
                        post_bal_raw = fmt_money(est_bal)
                    except ValueError:
                        pass
                if post_bal_raw:
                    bal_fmt, bal_curr = self._format_real_money_for_notification(post_bal_raw)
                    if bal_curr == notif_currency:
                        balance = bal_fmt
            self.autopilot.record_close_hint(
                position_id,
                close_kind="close",
                reason=reason or close_trigger,
                actor=close_actor,
            )
            outside_ai_cycle = active_cycle_log_id.get() is None
            if outside_ai_cycle and (adapter.mode == "demo_sim" or ack.status == "confirmed"):
                self.autopilot.record_position_close_event(
                    mode=adapter.mode,
                    position_id=position_id,
                    side=side,
                    exit_price=exit_px_str,
                    pnl_usd=usd_pnl_for_journal,
                    reason=reason or close_trigger,
                    is_partial=partial,
                    quote=quote,
                    instrument=target_pos.instrument if target_pos is not None else None,
                )
            elif not outside_ai_cycle and not partial and position_id:
                self.autopilot._recorded_close_event_pos_ids.add(position_id)
            self.notifier.emit(
                {
                    "event": "position_closed",
                    "mode": adapter.mode,
                    "instrument": instrument,
                    "side": side,
                    "volume": closed_vol,
                    "positionId": position_id,
                    "entryPrice": entry_price,
                    "exitPrice": exit_px_str,
                    "netPnl": net_pnl,
                    "balance": balance,
                    "currency": notif_currency,
                    "source": source,
                    "closeTrigger": close_trigger,
                    "partial": partial,
                    **(
                        self._remainder_fields(target_pos, remaining, notif_currency)
                        if partial and target_pos is not None
                        else {}
                    ),
                    "reason": reason or "",
                },
                dedupe_key=(
                    f"close:{position_id}:{cid}" if partial else f"close:{position_id}"
                ),
            )
            if adapter.mode == "real" and not partial:
                self._known_real_positions.pop(position_id, None)
                self._missing_real_positions.pop(position_id, None)
            elif adapter.mode == "real" and target_pos is not None:
                known = self._known_real_positions.get(position_id) or target_pos
                if positive_lot(known.volume) > remaining:
                    self._known_real_positions[position_id] = known.model_copy(
                        update={"volume": fmt_lot(remaining)}
                    )
            try:
                await self.autopilot.sync_trade_journal()
            except Exception as exc:
                logger.debug("Close journal sync skipped: %s", exc)
            if outside_ai_cycle and (adapter.mode == "demo_sim" or ack.status == "confirmed"):
                await self.autopilot._broadcast_state()
        return ack

    def _remainder_fields(
        self, before: TradingPosition, remaining: Decimal, currency: str
    ) -> dict[str, Any]:
        """What still runs after a partial close: lots, floating PnL (in ``currency``), SL, TP.
        ``before`` is the position as it was with its old volume."""
        fields: dict[str, Any] = {
            "remainingVolume": fmt_lot(remaining),
            "stopLoss": before.stop_loss or "",
            "takeProfit": before.take_profit or "",
        }
        was = positive_lot(before.volume)
        try:
            floating = parse_decimal(str(before.floating_pnl)) * remaining / was
        except (ValueError, ArithmeticError):
            return fields
        if before.mode == "real":
            text, cur = self._format_real_money_for_notification(fmt_money(floating))
        else:
            text, cur = fmt_money(floating), self._demo_currency()
        if text and cur == currency:
            fields["floatingPnl"] = text
        return fields

    def _record_public_order(
        self,
        ack: TradingOperationAck,
        cid: str,
        *,
        source: str,
        kind: OrderActionKind,
        instrument: str,
        side: str | None,
        order_id: str | None = None,
        price: str | None = None,
        previous_price: str | None = None,
        stop_loss: str | None = None,
        take_profit: str | None = None,
    ) -> None:
        if source not in AI_SOURCES or not side:
            return
        pending = ack.status == "accepted" and ack.mode == "real"
        if ack.status != "confirmed" and not pending:
            return
        self.chart_activity.record(
            ack.mode, ack.order_id or order_id or cid, instrument, side, kind, f"{kind}:{cid}",
            request_id=cid if pending else None, price=price, previous_price=previous_price,
            stop_loss=stop_loss, take_profit=take_profit,
        )

    @staticmethod
    def _order_levels_changed(
        levels: tuple[tuple[str | None, str | None], ...],
    ) -> bool:
        try:
            return any(
                (parse_decimal(old) if old else None) != (parse_decimal(new) if new else None)
                for old, new in levels
            )
        except ValueError:
            return False

    async def place_order_guarded(
        self,
        req: TradingPlaceOrderRequest,
        *,
        source: str = "manual",
        client_request_id: str | None = None,
        reason: str | None = None,
        entry_cycle_log_id: str | None = None,
        armed_plan: bool = False,
    ) -> tuple[RiskDecision, TradingOperationAck | None]:
        async with self._order_entry_lock:
            adapter = self.active_adapter()
            cid = client_request_id or str(uuid.uuid4())
            eff_instrument = (
                normalize_instrument(req.instrument)
                if req.instrument and req.instrument.strip()
                else self.market_data.instrument
            )
            cross = self._bot_cross_instrument(source, eff_instrument)
            quote = (
                self.quote_for_instrument(eff_instrument)
                if cross
                else self.market_data.latest_tick
            )
            eff_req = req.model_copy(update={"instrument": eff_instrument})
            kind = "stop_loss" if req.order_type == "sltp" else "place"
            if req.order_type != "sltp":
                eff_req = eff_req.model_copy(
                    update={"comment": self._tag_entry_comment(source, cid, req.comment)}
                )
            entry_type = None
            if kind == "place":
                if armed_plan:
                    entry_type = "armed_plan"
                elif req.order_type == "limit" and source in AI_SOURCES:
                    entry_type = "ai_limit"
                else:
                    entry_type = req.order_type
            trace_entry = {
                "entry_type": entry_type,
                "cycle_log_id": entry_cycle_log_id or active_cycle_log_id.get(),
                "position_id": req.position_id,
                "instrument": eff_instrument,
                "side": req.side,
                "price": req.price,
                "stop_loss": req.stop_loss,
            }
            cross_spec_missing = (
                cross and adapter.mode == "real" and self.broker_spec(eff_instrument) is None
            )
            if cross and (cross_spec_missing or req.order_type != "sltp"):
                # Python bots only send market entries and SL/TP. A live SL/TP on another
                # symbol needs that symbol's broker spec (digits); the live switch does NOT
                # block it, so open positions keep their protection when the switch is off.
                why = (
                    f"SYMBOL_SPEC_MISSING:{eff_instrument}"
                    if cross_spec_missing and req.order_type == "sltp"
                    else f"BOT_ORDER_TYPE_NOT_ALLOWED:{req.order_type}:{eff_instrument}"
                )
                self._trace(adapter.mode, kind, "rejected", request_id=cid, reason=why,
                            **trace_entry)
                return RiskDecision(allowed=False, reasons=[why]), None
            if quote is None:
                self._trace(
                    adapter.mode, kind, "rejected", request_id=cid,
                    reason="MISSING_QUOTE", **trace_entry,
                )
                return RiskDecision(allowed=False, reasons=["MISSING_QUOTE"]), None

            limits = self.store.get_risk_limits(instrument=eff_instrument)
            open_positions = await adapter.list_positions(quote)
            target_pos = None

            if req.order_type == "sltp":
                if not req.position_id:
                    raise ValueError("positionId is required for sltp order")
                target_pos = next((p for p in open_positions if p.id == req.position_id), None)
                if target_pos is None:
                    self._trace(
                        adapter.mode, kind, "rejected", request_id=cid,
                        reason="POSITION_NOT_FOUND", **trace_entry,
                    )
                    raise KeyError(f"Open position not found: {req.position_id}")
                # Validate against the position's own instrument quote (bot positions may sit
                # on an instrument other than the active one).
                pos_quote = self._position_quote(
                    source, adapter.mode, target_pos.instrument, quote
                )
                stale_why = self._bot_quote_problem(source, target_pos.instrument, pos_quote)
                if stale_why:
                    self._trace(adapter.mode, kind, "rejected", request_id=cid,
                                reason=stale_why, **trace_entry)
                    return RiskDecision(allowed=False, reasons=[stale_why]), None
                assert pos_quote is not None  # noqa: S101 - checked by _bot_quote_problem
                quote = pos_quote
                ref_price = quote.bid if target_pos.side == "buy" else quote.ask
                if not self._order_levels_changed(((target_pos.stop_loss, req.stop_loss),)):
                    kind = "modify"
                trace_entry["previous_stop_loss"] = target_pos.stop_loss
                protected = self.guard.check_position_protection(
                    self.origins, source=source, position_id=target_pos.id,
                    comment=target_pos.comment,
                )
                if not protected.allowed:
                    return self._reject_protected(adapter.mode, kind, cid, protected, trace_entry)
                decision = self.guard.validate_sl_tp(
                    side=target_pos.side,
                    ref_price=ref_price,
                    stop_loss=req.stop_loss,
                    take_profit=req.take_profit,
                    source=source,
                    ref_label="current_price",
                    existing_stop_loss=target_pos.stop_loss,
                    tighten_only=source in AI_SOURCES,
                )
                lim_version, lim_snapshot = describe_risk_limits(limits, eff_instrument)
                decision = dataclasses.replace(
                    decision,
                    risk_limits_version=lim_version,
                    risk_limits_snapshot=lim_snapshot,
                )
            else:
                if not req.side or not req.volume or not req.price:
                    raise ValueError("Pending limit/stop order requires side, volume, and price")
                if source in AI_SOURCES:
                    blackout = await self.economic_calendar.active_blackout(utc_now())
                    if blackout is not None:
                        self._trace(
                            adapter.mode, kind, "rejected", request_id=cid,
                            reason=f"HIGH_IMPACT_NEWS_BLACKOUT ({blackout.name})", **trace_entry,
                        )
                        return (
                            RiskDecision(
                                allowed=False,
                                reasons=[f"HIGH_IMPACT_NEWS_BLACKOUT ({blackout.name})"],
                            ),
                            None,
                        )
                pending_orders = await adapter.list_orders()
                account = await self._entry_risk_account(adapter, quote, pending_orders)
                decision = self.guard.evaluate(
                    RiskEvaluationInput(
                        instrument=eff_instrument,
                        side=req.side,
                        volume=req.volume,
                        stop_loss=req.stop_loss,
                        take_profit=req.take_profit,
                        entry_price=req.price,
                        source=source,
                        order_type=req.order_type,
                        hmr_active=self.is_hmr_active(eff_instrument, mode=adapter.mode),
                    ),
                    account=account,
                    quote=quote,
                    limits=limits,
                    open_positions=open_positions,
                    pending_orders=pending_orders,
                    instrument_spec=self._guard_spec(adapter.mode, account.contract_size),
                    enforce_market_hours=(adapter.mode == "real" and source in AI_ORDER_SOURCES),
                )

            if not decision.allowed:
                self._trace(
                    adapter.mode, kind, "rejected", request_id=cid,
                    reason=", ".join(decision.reasons), **trace_entry,
                )
                return decision, None

            self._trace(
                adapter.mode, kind, "submitted", request_id=cid,
                reason=reason or req.comment or source, **trace_entry,
            )
            if adapter.mode == "real":
                self.store.record_pending_action(
                    client_request_id=cid,
                    mode="real",
                    action_type=f"place_order:{req.order_type}",
                    instrument=eff_instrument,
                    side=req.side,
                    volume=req.volume,
                    risk_limits_version=decision.risk_limits_version,
                    risk_limits_snapshot=decision.risk_limits_snapshot,
                )
            try:
                ack = await adapter.place_order(eff_req, quote, cid)
            except (ValueError, ExnessError) as exc:
                self._trace_error(adapter.mode, kind, exc, request_id=cid)
                raise
            ack = self._stamp_limits_receipt(ack, cid, decision)
            if req.order_type != "sltp" and ack.status not in ("rejected", "failed"):
                self._register_origin(source, cid, eff_req.comment, order_id=ack.order_id)
            self._trace_ack(
                kind, cid, ack, position_id=req.position_id, price=req.price,
                reason=reason, stop_loss=req.stop_loss,
                previous_stop_loss=target_pos.stop_loss if target_pos else None,
            )
            if adapter.mode == "real":
                self._record_or_resolve_real_ack(cid, ack)
            if req.order_type != "sltp":
                self._record_public_order(
                    ack, cid, source=source, kind="order_placed",
                    instrument=req.instrument or quote.instrument, side=req.side,
                    price=req.price, stop_loss=req.stop_loss, take_profit=req.take_profit,
                )
                if ack.status not in ("rejected", "failed") and req.side:
                    self.autopilot.capture_pending_order_context(
                        order_id=ack.order_id,
                        client_request_id=cid,
                        side=req.side,
                        price=req.price,
                        stop_loss=req.stop_loss,
                        take_profit=req.take_profit,
                        spread_usd=float(quote.spread_usd),
                        entry_source=source,
                        placed_price=fmt_price(
                            quote.bid if req.side == "buy" else quote.ask,
                            quote.point_digits,
                        ),
                    )
            if req.order_type == "sltp" and req.position_id:
                if ack.status not in ("rejected", "failed") and target_pos is not None:
                    self._emit_sltp_notification(
                        mode=adapter.mode,
                        pos=target_pos,
                        old_sl=target_pos.stop_loss,
                        new_sl=req.stop_loss,
                        old_tp=target_pos.take_profit,
                        new_tp=req.take_profit,
                        quote=quote,
                        source=source,
                        reason=reason,
                        cid=cid,
                        ack_status=ack.status,
                    )
                if adapter.mode == "real" and ack.status not in ("rejected", "failed"):
                    base_pos = self._known_real_positions.get(req.position_id) or target_pos
                    if base_pos is not None:
                        self._known_real_positions[req.position_id] = base_pos.model_copy(
                            update={
                                "stop_loss": req.stop_loss,
                                "take_profit": req.take_profit,
                            }
                        )
                        self._real_positions_seeded = True
                await self.autopilot.notify_sltp_changed(
                    position_id=req.position_id,
                    stop_loss=req.stop_loss,
                    take_profit=req.take_profit,
                    source=source,
                )
            return decision, ack

    async def modify_order_guarded(
        self,
        order_id: str,
        req: TradingModifyOrderRequest,
        *,
        source: str = "manual",
        client_request_id: str | None = None,
        reason: str | None = None,
    ) -> tuple[RiskDecision, TradingOperationAck | None]:
        adapter = self.active_adapter()
        quote = self.market_data.latest_tick
        limits = self.store.get_risk_limits()
        orders = await adapter.list_orders()
        target = next((o for o in orders if o.id == order_id), None)
        cid = client_request_id or str(uuid.uuid4())
        if target is None:
            self._trace(
                adapter.mode, "modify", "rejected", request_id=cid,
                order_id=order_id, reason="ACTIVE_ORDER_NOT_FOUND",
            )
            raise KeyError(f"Active order not found: {order_id}")

        fields_set = req.model_fields_set
        new_price = req.price if "price" in fields_set else target.price
        new_sl = req.stop_loss if "stop_loss" in fields_set else target.stop_loss
        new_tp = req.take_profit if "take_profit" in fields_set else target.take_profit

        sl_changed = self._order_levels_changed(((target.stop_loss, new_sl),))
        kind = "stop_loss" if sl_changed else "modify"
        trace_order = {
            "request_id": cid, "order_id": order_id, "position_id": target.position_id,
            "previous_stop_loss": target.stop_loss, "stop_loss": new_sl, "price": new_price,
        }
        if limits.require_stop_loss and (new_sl is None or str(new_sl).strip() == ""):
            reasons = ["STOP_LOSS_REQUIRED:cannot_remove_stop_loss"]
            self.store.append_audit(
                "risk.guard.blocked",
                {"source": source, "orderId": order_id, "reasons": reasons},
            )
            self._trace(adapter.mode, kind, "rejected", reason=", ".join(reasons), **trace_order)
            return RiskDecision(allowed=False, reasons=reasons), None

        side = target.side
        parent = None
        open_positions = await adapter.list_positions(quote)
        if target.position_id:
            parent = next((p for p in open_positions if p.id == target.position_id), None)
            if side is None and parent is not None:
                side = parent.side

        if target.position_id:
            protected = self.guard.check_position_protection(
                self.origins, source=source, position_id=target.position_id,
                comment=parent.comment if parent is not None else None,
            )
            if not protected.allowed:
                return self._reject_protected(adapter.mode, kind, cid, protected, trace_order)

        if side is None:
            raise ValueError(f"Cannot determine side for order {order_id}")

        if not self._is_active_instrument(target.instrument):
            if adapter.mode == "real" and self.broker_spec(target.instrument) is None:
                reasons = [f"SYMBOL_SPEC_MISSING:{normalize_instrument(target.instrument)}"]
                self._trace(adapter.mode, kind, "rejected", reason=reasons[0], **trace_order)
                return RiskDecision(allowed=False, reasons=reasons), None
            quote = self._position_quote(source, adapter.mode, target.instrument, quote)
            problem = self._bot_quote_problem(source, target.instrument, quote)
            if problem and (source in PYTHON_BOT_SOURCES or quote is None):
                self._trace(adapter.mode, kind, "rejected", reason=problem, **trace_order)
                return RiskDecision(allowed=False, reasons=[problem]), None

        if (
            target.order_type == "sltp"
            and parent is not None
            and source in AI_SOURCES
            and (source == "autopilot" or active_cycle_log_id.get() is not None)
            and "take_profit" in fields_set
        ):
            # Coupled TP release: when the Autopilot AI removes/extends a TP the SL must sit at
            # the ratchet lock floor. Chat orders outside an Autopilot cycle follow the user's
            # explicit command.
            release = self.autopilot.desk.tp_release_floor(
                parent, new_tp, new_sl, quote, mode=adapter.mode
            )
            if not release.allowed:
                reasons = [f"TP_RELEASE_NEEDS_SL_FLOOR:{release.note}"]
                self.store.append_audit(
                    "risk.guard.blocked",
                    {"source": source, "orderId": order_id, "reasons": reasons},
                )
                self._trace(
                    adapter.mode, kind, "rejected", reason=", ".join(reasons), **trace_order
                )
                return RiskDecision(allowed=False, reasons=reasons), None
            if release.stop_loss is not None and release.stop_loss != new_sl:
                self.store.append_audit(
                    "ratchet.tp_release_sl_raised",
                    {
                        "source": source,
                        "orderId": order_id,
                        "positionId": target.position_id,
                        "requestedStopLoss": new_sl,
                        "stopLoss": release.stop_loss,
                        "takeProfit": new_tp,
                        "note": release.note,
                    },
                )
                new_sl = release.stop_loss
                req = req.model_copy(update={"stop_loss": new_sl})
                sl_changed = self._order_levels_changed(((target.stop_loss, new_sl),))
                kind = "stop_loss" if sl_changed else "modify"
                trace_order["stop_loss"] = new_sl
                reason = f"{reason or source} | {release.note}"

        if target.order_type == "sltp":
            if quote is not None:
                ref_price = quote.bid if side == "buy" else quote.ask
            elif target.price:
                ref_price = parse_decimal(target.price, name="price")
            else:
                raise ValueError("Live quote required to validate SL/TP modification")
            decision = self.guard.validate_sl_tp(
                side=side,
                ref_price=ref_price,
                stop_loss=new_sl,
                take_profit=new_tp,
                source=source,
                ref_label="current_price",
                existing_stop_loss=target.stop_loss,
                tighten_only=source in AI_SOURCES,
            )
        else:
            if not new_price:
                raise ValueError("Pending order price cannot be empty")
            ref_price = parse_decimal(new_price, name="price")
            decision = self.guard.validate_sl_tp(
                side=side,
                ref_price=ref_price,
                stop_loss=new_sl,
                take_profit=new_tp,
                source=source,
                ref_label="entry",
            )
            if decision.allowed and quote is not None:
                extra_reasons: list[str] = []
                if target.order_type == "limit":
                    if side == "buy" and ref_price >= quote.ask:
                        extra_reasons.append(
                            f"INVALID_PENDING_PRICE:buy_limit_{ref_price}_must_be_below_ask_{quote.ask}"
                        )
                    elif side == "sell" and ref_price <= quote.bid:
                        extra_reasons.append(
                            f"INVALID_PENDING_PRICE:sell_limit_{ref_price}_must_be_above_bid_{quote.bid}"
                        )
                elif target.order_type == "stop":
                    if side == "buy" and ref_price <= quote.ask:
                        extra_reasons.append(
                            f"INVALID_PENDING_PRICE:buy_stop_{ref_price}_must_be_above_ask_{quote.ask}"
                        )
                    elif side == "sell" and ref_price >= quote.bid:
                        extra_reasons.append(
                            f"INVALID_PENDING_PRICE:sell_stop_{ref_price}_must_be_below_bid_{quote.bid}"
                        )

                if new_sl and target.volume:
                    try:
                        vol_dec = parse_decimal(target.volume)
                        sl_dec = parse_decimal(new_sl)
                        account = await adapter.get_account(quote)
                        spec = self._guard_spec(
                            adapter.mode,
                            account.contract_size,
                            instrument=(
                                None
                                if self._is_active_instrument(target.instrument)
                                else target.instrument
                            ),
                        )
                        contract_size = spec.contract_size
                        risk_usd = abs(ref_price - sl_dec) * vol_dec * contract_size
                        if limits.max_risk_per_trade_usd:
                            max_trade = parse_decimal(limits.max_risk_per_trade_usd)
                            if max_trade > ZERO and risk_usd > max_trade:
                                extra_reasons.append(
                                    f"ENTRY_STOP_RISK_EXCEEDS_PER_TRADE_CAP:"
                                    f"${risk_usd:.2f}>${max_trade:.2f}"
                                )
                        if limits.max_risk_pct_of_equity:
                            over = equity_pct_reason(
                                account,
                                account_units_per_usd(account),
                                risk_usd,
                                limits.max_risk_pct_of_equity,
                            )
                            if over:
                                extra_reasons.append(over)
                        if source in AI_SOURCES:
                            max_loss = parse_decimal(limits.max_daily_loss_usd)
                            if max_loss > ZERO:
                                _, remaining = compute_remaining_daily_risk_budget_usd(
                                    account,
                                    max_loss,
                                    open_positions=open_positions,
                                    pending_orders=orders,
                                    contract_size=contract_size,
                                    exclude_order_id=order_id,
                                )
                                if risk_usd > remaining:
                                    extra_reasons.append(
                                        f"ENTRY_STOP_RISK_EXCEEDS_BUDGET:"
                                        f"${risk_usd:.2f}>${remaining:.2f}"
                                    )
                    except ValueError:
                        pass

                if extra_reasons:
                    decision = RiskDecision(
                        allowed=False,
                        reasons=extra_reasons,
                        checked_rules=[*decision.checked_rules, "pending_modify_risk"],
                    )
        if not decision.allowed:
            self._trace(
                adapter.mode, kind, "rejected", reason=", ".join(decision.reasons), **trace_order,
            )
            return decision, None

        self._trace(adapter.mode, kind, "submitted", reason=reason or source, **trace_order)
        if adapter.mode == "real":
            self.store.record_pending_action(
                client_request_id=cid,
                mode="real",
                action_type="modify_order",
                instrument=target.instrument,
                side=side,
                volume=target.volume,
            )
        try:
            ack = await adapter.modify_order(order_id, req, cid)
        except (ValueError, KeyError, ExnessError) as exc:
            self._trace_error(adapter.mode, kind, exc, **trace_order)
            raise
        self._trace_ack(
            kind, cid, ack, order_id=order_id, position_id=target.position_id,
            previous_stop_loss=target.stop_loss, stop_loss=new_sl, price=new_price, reason=reason,
        )
        if adapter.mode == "real":
            self._record_or_resolve_real_ack(cid, ack)
        if target.order_type != "sltp" and self._order_levels_changed(
            ((target.price, new_price), (target.stop_loss, new_sl), (target.take_profit, new_tp))
        ):
            self._record_public_order(
                ack, cid, source=source, kind="order_modified", instrument=target.instrument,
                side=side, order_id=order_id, previous_price=target.price, price=new_price,
                stop_loss=new_sl, take_profit=new_tp,
            )
        if target.order_type == "sltp" and target.position_id:
            if ack.status not in ("rejected", "failed") and parent is not None:
                self._emit_sltp_notification(
                    mode=adapter.mode,
                    pos=parent,
                    old_sl=target.stop_loss,
                    new_sl=new_sl,
                    old_tp=target.take_profit,
                    new_tp=new_tp,
                    quote=quote,
                    source=source,
                    reason=reason,
                    cid=cid,
                    ack_status=ack.status,
                )
            if adapter.mode == "real" and ack.status not in ("rejected", "failed"):
                base_pos = self._known_real_positions.get(target.position_id) or parent
                if base_pos is not None:
                    self._known_real_positions[target.position_id] = base_pos.model_copy(
                        update={
                            "stop_loss": new_sl,
                            "take_profit": new_tp,
                        }
                    )
                    self._real_positions_seeded = True
            await self.autopilot.notify_sltp_changed(
                position_id=target.position_id,
                stop_loss=new_sl,
                take_profit=new_tp,
                source=source,
            )
        return decision, ack

    async def cancel_order_guarded(
        self,
        order_id: str,
        *,
        source: str = "manual",
        client_request_id: str | None = None,
        reason: str | None = None,
    ) -> tuple[RiskDecision, TradingOperationAck | None]:
        adapter = self.active_adapter()
        quote = self.market_data.latest_tick
        limits = self.store.get_risk_limits()
        orders = await adapter.list_orders()
        target = next((o for o in orders if o.id == order_id), None)
        cid = client_request_id or str(uuid.uuid4())
        if target is None:
            self._trace(
                adapter.mode, "cancel", "rejected", request_id=cid,
                order_id=order_id, reason="ACTIVE_ORDER_NOT_FOUND",
            )
            raise KeyError(f"Active order not found: {order_id}")

        trace_order = {
            "request_id": cid, "order_id": order_id, "position_id": target.position_id,
        }
        if target.order_type == "sltp" and limits.require_stop_loss and target.position_id:
            positions = await adapter.list_positions(quote)
            if any(p.id == target.position_id for p in positions):
                reasons = ["STOP_LOSS_REQUIRED:cannot_cancel_sltp_on_open_position"]
                self.store.append_audit(
                    "risk.guard.blocked",
                    {
                        "source": source,
                        "orderId": order_id,
                        "positionId": target.position_id,
                        "reasons": reasons,
                    },
                )
                self._trace(
                    adapter.mode, "cancel", "rejected", reason=", ".join(reasons), **trace_order,
                )
                return RiskDecision(allowed=False, reasons=reasons), None

        self._trace(adapter.mode, "cancel", "submitted", reason=reason or source, **trace_order)
        if adapter.mode == "real":
            self.store.record_pending_action(
                client_request_id=cid,
                mode="real",
                action_type="cancel_order",
                instrument=target.instrument,
                side=target.side,
                volume=target.volume,
            )
        try:
            ack = await adapter.cancel_order(order_id, cid)
        except (ValueError, KeyError, ExnessError) as exc:
            self._trace_error(adapter.mode, "cancel", exc, **trace_order)
            raise
        self._trace_ack(
            "cancel", cid, ack, order_id=order_id, position_id=target.position_id,
            reason=reason or source,
        )
        if adapter.mode == "real":
            self._record_or_resolve_real_ack(cid, ack)
        if target.order_type != "sltp":
            self._record_public_order(
                ack, cid, source=source, kind="order_cancelled", instrument=target.instrument,
                side=target.side, order_id=order_id, price=target.price,
            )
        return RiskDecision(allowed=True), ack

    async def trigger_kill_switch(self, *, by: str, reason: str) -> TradingKillSwitchResult:
        """Trip dual kill switch (/data/HALT + SQLite OFF) and flatten all open exposure."""
        self.kill_switch.trip(by=by, reason=reason)
        if self.store.get_autopilot_config().enabled:
            self.store.set_autopilot_enabled(False, reason=f"kill_switch:{reason}")
        try:
            self.pybots.on_kill_switch(reason)
        except Exception as exc:  # the flatten below must still run
            logger.warning("Python bots kill-switch stop failed: %s", exc)
        adapter = self.active_adapter()
        est_bal_raw = self._cached_real_balance_raw() if adapter.mode == "real" else ""
        quote = self.market_data.latest_tick
        closed = 0
        cancelled = 0
        errors: list[str] = []

        try:
            for order in await adapter.list_orders():
                if order.order_type == "sltp":
                    continue
                try:
                    cid = f"ks-ord-{uuid.uuid4().hex[:8]}"
                    ack = await adapter.cancel_order(order.id, client_request_id=cid)
                    self._trace_ack(
                        "cancel", cid, ack, order_id=order.id, reason=f"kill_switch:{reason}",
                    )
                    cancelled += 1
                except Exception as exc:
                    errors.append(f"cancel_order({order.id}): {exc}")
        except Exception as exc:
            errors.append(f"list_orders: {exc}")

        try:
            positions = await adapter.list_positions(quote)
            for pos in positions:
                pos_q = quote
                if not self._is_active_instrument(pos.instrument):
                    # Each position flattens at its own instrument's quote (demo_sim and live;
                    # live without a quote sends no price and the broker fills at market).
                    pos_q = self.quote_for_instrument(pos.instrument)
                if pos_q is None and adapter.mode == "demo_sim":
                    # Fallback to position openPrice if disconnected so demo flatten still completes
                    fallback_p = Decimal(pos.open_price)
                    close_quote = TickSnapshot(
                        instrument=pos.instrument,
                        bid=fallback_p,
                        ask=fallback_p,
                        point_digits=get_instrument_profile(pos.instrument).point_digits,
                        source_timestamp=utc_now(),
                        observed_at=utc_now(),
                        source="simulated_fallback",
                    )
                else:
                    close_quote = pos_q
                try:
                    if close_quote is None and adapter.mode != "real":
                        raise RuntimeError("no live quote for close")
                    await adapter.close_position(
                        pos.id,
                        volume=None,
                        quote=close_quote,
                        client_request_id=f"ks-pos-{uuid.uuid4().hex[:8]}",
                    )
                    closed += 1
                    if adapter.mode == "real":
                        self._known_real_positions.pop(pos.id, None)
                        self._missing_real_positions.pop(pos.id, None)
                    if close_quote is not None:
                        exit_px = close_quote.bid if pos.side == "buy" else close_quote.ask
                        exit_px_str = fmt_price(exit_px, close_quote.point_digits)
                    else:
                        exit_px_str = str(pos.current_price or pos.open_price)
                    notif_currency = "USD"
                    usd_pnl_for_journal = ""
                    if adapter.mode == "demo_sim":
                        net_pnl, balance = self._latest_demo_close_details(pos.id)
                        if net_pnl:
                            notif_currency = self._demo_currency()
                        if not net_pnl:
                            net_pnl = self._compute_estimated_pnl_usd(
                                instrument=pos.instrument,
                                side=pos.side,
                                volume=pos.volume,
                                entry_price=pos.open_price,
                                exit_price=exit_px_str,
                                mode="demo_sim",
                            )
                        usd_pnl_for_journal = net_pnl
                    else:
                        raw_float = str(pos.floating_pnl or "").strip()
                        comm_usd = self.account_amount_usd(pos.commission, "real") or "0"
                        swap_usd = self.account_amount_usd(pos.swap, "real") or "0"
                        raw_pnl_for_bal = ""
                        net_pnl = ""
                        if raw_float:
                            net_pnl, notif_currency = self._format_real_money_for_notification(
                                raw_float
                            )
                            raw_pnl_for_bal = raw_float
                            usd_pnl_for_journal = self.account_amount_usd(raw_float, "real")
                        if not net_pnl:
                            notif_currency = "USD"
                            net_pnl = self._compute_estimated_pnl_usd(
                                instrument=pos.instrument,
                                side=pos.side,
                                volume=pos.volume,
                                entry_price=pos.open_price,
                                exit_price=exit_px_str,
                                mode="real",
                                commission_usd=comm_usd,
                                swap_usd=swap_usd,
                            )
                            usd_pnl_for_journal = net_pnl
                        elif not usd_pnl_for_journal:
                            usd_pnl_for_journal = self._compute_estimated_pnl_usd(
                                instrument=pos.instrument,
                                side=pos.side,
                                volume=pos.volume,
                                entry_price=pos.open_price,
                                exit_price=exit_px_str,
                                mode="real",
                                commission_usd=comm_usd,
                                swap_usd=swap_usd,
                            )
                        post_bal_raw = await self._fetch_real_balance_raw(force_refresh=True)
                        if not post_bal_raw and est_bal_raw and raw_pnl_for_bal:
                            try:
                                est_dec = parse_decimal(est_bal_raw) + parse_decimal(
                                    raw_pnl_for_bal
                                )
                                est_bal_raw = fmt_money(est_dec)
                                post_bal_raw = est_bal_raw
                            except ValueError:
                                pass
                        balance = ""
                        if post_bal_raw:
                            bal_fmt, bal_curr = self._format_real_money_for_notification(
                                post_bal_raw
                            )
                            if bal_curr == notif_currency:
                                balance = bal_fmt
                    self.autopilot.record_close_hint(
                        pos.id,
                        close_kind="close",
                        reason=f"kill_switch:{reason}",
                        actor="kill_switch",
                    )
                    self.autopilot.record_position_close_event(
                        mode=adapter.mode,
                        position_id=pos.id,
                        side=pos.side,
                        exit_price=exit_px_str,
                        pnl_usd=usd_pnl_for_journal,
                        reason=f"kill_switch:{reason}",
                        quote=close_quote,
                        instrument=pos.instrument,
                    )
                    self.notifier.emit(
                        {
                            "event": "position_closed",
                            "mode": adapter.mode,
                            "instrument": pos.instrument,
                            "side": pos.side,
                            "volume": pos.volume,
                            "positionId": pos.id,
                            "entryPrice": pos.open_price,
                            "exitPrice": exit_px_str,
                            "netPnl": net_pnl,
                            "balance": balance,
                            "currency": notif_currency,
                            "source": "kill_switch",
                            "closeTrigger": "kill_switch",
                            "reason": reason,
                        },
                        dedupe_key=f"close:{pos.id}",
                    )
                except Exception as exc:
                    errors.append(f"close_position({pos.id}): {exc}")
        except Exception as exc:
            errors.append(f"list_positions: {exc}")

        self.autopilot._active_session_id = None
        if closed > 0:
            try:
                await self.autopilot.sync_trade_journal()
                await self.autopilot._broadcast_state()
            except Exception as exc:
                logger.debug("Kill-switch journal sync skipped: %s", exc)

        return TradingKillSwitchResult(
            autopilotState="OFF",
            haltActive=True,
            closedPositions=closed,
            cancelledOrders=cancelled,
            errors=errors,
            timestamp=utc_now(),
        )

    async def reset_kill_switch(
        self, *, by: str, reason: str | None = None
    ) -> TradingKillSwitchResetResult:
        """Clear dual kill switch (/data/HALT + SQLite) so trading and bots can resume."""
        before = self.kill_switch.status()
        after = self.kill_switch.clear(by=by if not reason else f"{by}:{reason}")
        try:
            await self.autopilot._broadcast_state()
        except Exception as exc:
            logger.debug("Kill-switch reset broadcast skipped: %s", exc)
        return TradingKillSwitchResetResult(
            haltActive=after.active,
            wasActive=before.active,
            previousReason=before.reason,
            timestamp=utc_now(),
        )
