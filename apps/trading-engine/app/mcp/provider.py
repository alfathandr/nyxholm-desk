"""Data provider for the trading MCP server.

``TradingMcpProvider`` is the contract the JSON-RPC layer calls. ``RuntimeMcpProvider`` maps
each method onto the live ``TradingRuntime`` (adapters, store, strategies, autopilot), the
backtest service, the research store and the Gateway internal bridge. Nothing here places,
modifies or closes trades.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

import httpx
from pydantic import ValidationError

from app.backtest.bars import wib_session
from app.bot.quant import analyze_timeframe, build_chart_structures, resample_candles
from app.domain import parse_decimal, utc_now
from app.indicator_settings import (
    DEFAULT_ACCOUNT_KEY,
    IndicatorSettings,
    IndicatorSettingsRecord,
    get_indicator_settings,
)
from app.instruments import evaluate_market_hours, get_instrument_profile, normalize_instrument
from app.ledger.pairing import pair_trades
from app.ledger.store import OptimisticConcurrencyError
from app.risk.ratchet import DEFAULT_R_STEPS, RatchetCurve, RatchetPhase
from app.strategies.runtime_vars import PROFILE_KEYS
from app.strategies.service import build_live_runtime_vars, compile_strategy_prompt
from app.timeutil import WIB, wib_date_str, wib_day_bounds_utc

if TYPE_CHECKING:
    from app.runtime import TradingRuntime

logger = logging.getLogger("nyxholm.trading.mcp")

HISTORY_PAGE_SIZE = 200
HISTORY_MAX_PAGES = 15
AI_ENTRY_SOURCES = frozenset({"autopilot", "armed_plan", "ai"})
MANUAL_ENTRY_SOURCES = frozenset({"manual", "external", "user", "web"})


class McpToolError(Exception):
    """A tool failed in a way the client should see (returned as ``isError: true``)."""


class McpNotFound(McpToolError):
    """A referenced item (run, journal, profile) does not exist."""


@runtime_checkable
class TradingMcpProvider(Protocol):
    async def list_exness_accounts(self) -> dict[str, Any]: ...
    async def get_live_market_snapshot(self, symbol: str | None) -> dict[str, Any]: ...
    async def get_account_portfolio(self) -> dict[str, Any]: ...
    async def get_open_positions(self) -> dict[str, Any]: ...
    async def get_pending_orders(self) -> dict[str, Any]: ...
    async def get_paired_trade_history(
        self,
        *,
        from_wib: str | None,
        to_wib: str | None,
        instrument: str | None,
        direction: str | None,
        origin: str | None,
        session: str | None,
        limit: int,
    ) -> dict[str, Any]: ...
    async def get_chart_candles_and_indicators(
        self, symbol: str | None, timeframe: str, limit: int
    ) -> dict[str, Any]: ...
    async def get_indicator_settings(self) -> dict[str, Any]: ...
    async def update_indicator_settings(
        self, patch: dict[str, Any], expected_revision: int | None
    ) -> dict[str, Any]: ...
    async def get_all_strategies(self, instrument: str | None) -> dict[str, Any]: ...
    async def get_strategy_document(
        self, scope: str, profile_key: str | None
    ) -> dict[str, Any]: ...
    async def propose_strategy_update(
        self,
        *,
        scope: str,
        profile_key: str | None,
        markdown: str,
        rationale: str,
        created_by: str,
    ) -> dict[str, Any]: ...
    async def get_risk_guard_and_ratchet_config(self, instrument: str | None) -> dict[str, Any]: ...
    async def get_autopilot_telemetry(self, log_limit: int) -> dict[str, Any]: ...
    async def query_desk_events(self, filters: dict[str, Any]) -> dict[str, Any]: ...
    async def get_research_journal_and_hypotheses(
        self,
        *,
        wib_date: str | None,
        date_from: str | None,
        date_to: str | None,
        hypothesis_status: str | None,
    ) -> dict[str, Any]: ...
    async def list_backtest_reports(self, limit: int, symbol: str | None) -> dict[str, Any]: ...
    async def get_backtest_report_detail(
        self, run_id: str, max_decisions: int
    ) -> dict[str, Any]: ...
    async def run_backtest_simulation(self, params: dict[str, Any]) -> dict[str, Any]: ...
    async def get_ai_model_routing_config(self) -> dict[str, Any]: ...
    async def update_ai_model_routing_config(self, config: dict[str, Any]) -> dict[str, Any]: ...
    def sensitive_values(self) -> tuple[str, ...]: ...


class ResearchSource(Protocol):
    """Subset of ``app.research.store.ResearchStore`` used here (injected, optional)."""

    def get_journal(self, account_key: str, wib_date: str) -> dict[str, Any] | None: ...
    def list_journals(
        self, account_key: str, date_from: str | None = None, date_to: str | None = None
    ) -> list[dict[str, Any]]: ...
    def list_hypotheses(
        self, account_key: str, status: str | None = None
    ) -> list[dict[str, Any]]: ...


class BacktestSource(Protocol):
    """Subset of ``app.backtest.service.BacktestService`` used here (injected, optional)."""

    def list_runs(self, limit: int = 50, symbol: str | None = None) -> list[dict[str, Any]]: ...
    def get_run(self, run_id: str) -> dict[str, Any] | None: ...
    async def create_run(self, params: dict[str, Any], *, start: bool = True) -> dict[str, Any]: ...


# ---------------------------------------------------------------------------------------------
# Gateway internal bridge
# ---------------------------------------------------------------------------------------------


class GatewayBridge:
    """Calls Gateway ``/internal/trading/*`` like ``app.notifications`` (peer-verified port)."""

    EVENTS_PATH = "/internal/trading/events"
    AI_ROUTER_PATH = "/internal/trading/ai-router/config"
    FX_PATH = "/internal/trading/fx"

    def __init__(
        self,
        base_url: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 10.0,
    ) -> None:
        self.base_url = (base_url or "").rstrip("/")
        self._transport = transport
        self._timeout = timeout

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        what: str,
    ) -> Any:
        if not self.base_url:
            raise McpToolError(f"{what}: Gateway bridge belum dikonfigurasi di engine.")
        url = f"{self.base_url}{path}"
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout, trust_env=False, transport=self._transport
            ) as client:
                resp = await client.request(
                    method,
                    url,
                    params={k: v for k, v in (params or {}).items() if v not in (None, "")},
                    json=body,
                    headers={"Content-Type": "application/json", "Accept": "application/json"},
                )
        except httpx.HTTPError as exc:
            raise McpToolError(
                f"{what}: Gateway tidak dapat dihubungi ({type(exc).__name__})."
            ) from exc
        if resp.status_code == 404:
            raise McpToolError(
                f"{what}: endpoint Gateway {path} belum tersedia (HTTP 404). "
                "Fitur ini aktif setelah Gateway menyediakan endpoint internal tersebut."
            )
        if resp.status_code >= 400:
            raise McpToolError(f"{what}: Gateway menolak permintaan (HTTP {resp.status_code}).")
        try:
            return resp.json()
        except ValueError as exc:
            raise McpToolError(f"{what}: respons Gateway bukan JSON.") from exc

    async def desk_events(self, params: dict[str, Any]) -> Any:
        return await self._request("GET", self.EVENTS_PATH, params=params, what="Event desk")

    async def ai_router_config(self) -> Any:
        return await self._request("GET", self.AI_ROUTER_PATH, what="AI router")

    async def update_ai_router_config(self, body: dict[str, Any]) -> Any:
        return await self._request("PUT", self.AI_ROUTER_PATH, body=body, what="AI router")

    async def usd_idr(self) -> dict[str, Any] | None:
        """USD/IDR snapshot from the Gateway FX service, or ``None`` when unavailable."""
        try:
            data = await self._request("GET", self.FX_PATH, what="Kurs")
        except McpToolError:
            return None
        if not isinstance(data, dict):
            return None
        rate = data.get("usdIdr")
        try:
            value = float(rate)
        except (TypeError, ValueError):
            return None
        if value <= 0:
            return None
        return {
            "usdIdr": value,
            "source": data.get("source"),
            "updatedAt": data.get("updatedAt"),
            "stale": bool(data.get("stale")),
        }


# ---------------------------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------------------------


def _dec(raw: Any) -> Decimal | None:
    if raw is None or raw == "":
        return None
    try:
        return parse_decimal(str(raw))
    except (ValueError, InvalidOperation):
        return None


def _fmt(value: Decimal | float | None, places: int = 2) -> str | None:
    if value is None:
        return None
    return f"{Decimal(str(value)):.{places}f}"


def _idr(value: Any, rate: float | None) -> str | None:
    d = _dec(value)
    if d is None or rate is None:
        return None
    return _fmt(d * Decimal(str(rate)), 0)


def parse_wib_bound(raw: str | None, *, end: bool) -> datetime | None:
    """``YYYY-MM-DD`` (whole WIB day) or ``YYYY-MM-DDTHH:MM[:SS]`` (naive = WIB) to UTC."""
    if raw is None or not raw.strip():
        return None
    text = raw.strip()
    if len(text) == 10:
        try:
            start, stop = wib_day_bounds_utc(text)
        except ValueError as exc:
            raise McpToolError(f"Tanggal WIB tidak valid: {text}") from exc
        return stop if end else start
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise McpToolError(f"Waktu WIB tidak valid: {text}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=WIB)
    return dt.astimezone(UTC)


def _ts_wib(ts: datetime | None) -> str | None:
    if ts is None:
        return None
    return ts.astimezone(WIB).strftime("%Y-%m-%d %H:%M:%S WIB")


def trade_stats(trades: list[dict[str, Any]]) -> dict[str, Any]:
    """Win rate, profit factor and breakdowns for paired trades (net PnL in account money)."""
    nets = [_dec(t.get("netPnl")) or Decimal(0) for t in trades]
    wins = [n for n in nets if n > 0]
    losses = [n for n in nets if n < 0]
    gross_profit = sum(wins, Decimal(0))
    gross_loss = -sum(losses, Decimal(0))

    def group(key: str) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for t, n in zip(trades, nets, strict=True):
            k = str(t.get(key) or "unknown")
            g = out.setdefault(k, {"count": 0, "wins": 0, "netPnl": Decimal(0)})
            g["count"] += 1
            g["wins"] += 1 if n > 0 else 0
            g["netPnl"] += n
        return {
            k: {
                "count": v["count"],
                "winRatePct": _fmt(Decimal(v["wins"]) * 100 / v["count"], 1),
                "netPnl": _fmt(v["netPnl"]),
            }
            for k, v in out.items()
        }

    count = len(trades)
    return {
        "count": count,
        "wins": len(wins),
        "losses": len(losses),
        "winRatePct": _fmt(Decimal(len(wins)) * 100 / count, 1) if count else None,
        "netPnl": _fmt(sum(nets, Decimal(0))),
        "grossProfit": _fmt(gross_profit),
        "grossLoss": _fmt(gross_loss),
        "profitFactor": _fmt(gross_profit / gross_loss) if gross_loss > 0 else None,
        "averageWin": _fmt(gross_profit / len(wins)) if wins else None,
        "averageLoss": _fmt(gross_loss / len(losses)) if losses else None,
        "byDirection": group("direction"),
        "byExitReason": group("exitReason"),
        "byOrigin": group("origin"),
        "bySession": group("session"),
    }


def origin_tag(ctx: dict[str, Any] | None) -> str:
    """AI / MANUAL tag from the autopilot trade context (``entrySource``)."""
    if not ctx:
        return "UNKNOWN"
    src = str(ctx.get("entrySource") or "").lower()
    if src in AI_ENTRY_SOURCES or ctx.get("engineType") or ctx.get("sessionId"):
        return "AI"
    if src in MANUAL_ENTRY_SOURCES:
        return "MANUAL"
    return "UNKNOWN"


def estimate_ratchet(
    peak_money: float,
    currency: str,
    *,
    curve: RatchetCurve | None = None,
    risk_money: float | None = None,
) -> dict[str, Any]:
    """Phase and lock implied by a ratchet curve for a peak floating profit.

    ``curve`` is the desk's active curve (profile R needs ``risk_money``, the initial SL risk);
    without it the shared money curve of ``currency`` is used.
    """
    curve = curve or RatchetCurve.for_currency(currency)
    lock = curve.lock_money_for_peak(peak_money, risk_money)
    if curve.is_big_runner(peak_money, risk_money):
        phase = RatchetPhase.BIG_RUNNER
    elif lock is not None:
        phase = RatchetPhase.TICK_RATCHET
    else:
        phase = RatchetPhase.BREATHING
    return {
        "phase": phase.value,
        "phaseNumber": phase.number,
        "lockedProfit": _fmt(lock)
        if lock is not None and phase != RatchetPhase.BREATHING
        else None,
        "source": "curve_estimate",
    }


# ---------------------------------------------------------------------------------------------
# Runtime adapter
# ---------------------------------------------------------------------------------------------


class RuntimeMcpProvider:
    """``TradingMcpProvider`` backed by a live ``TradingRuntime``."""

    def __init__(
        self,
        runtime: TradingRuntime,
        *,
        backtest: BacktestSource | None = None,
        research: ResearchSource | None = None,
        gateway: GatewayBridge | None = None,
        research_account_key: str | None = None,
    ) -> None:
        self.rt = runtime
        self._backtest = backtest
        self._research = research
        self.gateway = gateway or GatewayBridge(runtime.settings.gateway_ai_bridge_url)
        self._research_account_key = research_account_key

    # ---- shared ------------------------------------------------------------------------------
    def sensitive_values(self) -> tuple[str, ...]:
        s = self.rt.settings
        vals = [s.exness_api_key, s.exness_api_secret, s.hermes_api_key]
        creds = self.rt.active_credentials
        if creds is not None:
            vals += [creds.api_key, creds.api_secret]
        return tuple(v for v in vals if v)

    def _backtest_source(self) -> BacktestSource:
        src: Any = self._backtest
        if src is None:
            wiring = getattr(self.rt, "backtest", None)
            # Runtime owns a BacktestWiring whose ``service`` is the BacktestService.
            src = getattr(wiring, "service", wiring)
        if src is None or not hasattr(src, "list_runs"):
            raise McpToolError("Layanan backtest belum terpasang di engine.")
        return src

    def _research_source(self) -> ResearchSource:
        src = self._research or getattr(self.rt, "research", None)
        if src is None:
            raise McpToolError("Jurnal riset belum tersedia di engine (modul riset belum aktif).")
        return src

    def _account_key(self) -> str:
        if self._research_account_key:
            return self._research_account_key
        creds = self.rt.active_credentials
        if creds is not None and self.rt.active_mode == "real":
            return creds.account_key
        return DEFAULT_ACCOUNT_KEY

    def _require_active(self, symbol: str | None) -> str:
        active = normalize_instrument(self.rt.market_data.instrument)
        if not symbol:
            return active
        canon = normalize_instrument(symbol)
        if canon != active:
            raise McpToolError(
                f"Data live hanya tersedia untuk instrumen aktif ({active}); diminta {canon}."
            )
        return canon

    async def _fx(self) -> dict[str, Any] | None:
        return await self.gateway.usd_idr()

    # ---- accounts ----------------------------------------------------------------------------
    async def list_exness_accounts(self) -> dict[str, Any]:
        rt = self.rt
        view = rt.account_view()
        symbols: dict[str, Any] | None = None
        symbols_error: str | None = None
        try:
            symbols = await rt.active_account_symbols()
        except Exception as exc:  # AccountSwitchError when not connected
            symbols_error = str(exc)
        return {
            "activeAccount": view,
            "activeMode": rt.active_mode,
            "knownAccountScopes": rt.store.list_account_scopes(),
            "demoProfile": rt.demo.get_profile().model_dump(mode="json", by_alias=True),
            "symbols": symbols,
            "symbolsError": symbols_error,
            "tradableInstruments": rt.tradable_instruments(),
        }

    # ---- market ------------------------------------------------------------------------------
    async def get_live_market_snapshot(self, symbol: str | None) -> dict[str, Any]:
        rt = self.rt
        active = normalize_instrument(rt.market_data.instrument)
        canon = normalize_instrument(symbol) if symbol else active
        fx = await self._fx()
        rate = fx["usdIdr"] if fx else None
        now = utc_now()
        mh = evaluate_market_hours(canon)
        out: dict[str, Any] = {
            "instrument": canon,
            "activeInstrument": active,
            "fx": fx,
            "marketHours": {
                "isOpen": mh.is_open,
                "is24x7": mh.is_24x7,
                "status": mh.status,
                "reason": mh.reason,
                "nextTransitionUtc": (
                    mh.next_transition_utc.isoformat() if mh.next_transition_utc else None
                ),
            },
            "session": {
                "wib": wib_session(int(now.timestamp())),
                "wibTime": _ts_wib(now),
            },
        }
        if canon == active:
            limits = rt.store.get_risk_limits(instrument=canon)
            tick = rt.market_data.latest_tick
            quote = None
            if tick is not None:
                quote = tick.to_schema(
                    max_age_ms=limits.max_quote_age_ms,
                    ref_lot=_dec(limits.max_lot_per_trade),
                ).model_dump(mode="json", by_alias=True)
                quote["spreadCostIdr"] = _idr(quote.get("spreadCostUsd"), rate)
            out["quote"] = quote
            out["feedSource"] = rt.market_data.feed_source
            try:
                book = await rt.get_orderbook(depth=20)
                out["orderbook"] = book.model_dump(mode="json", by_alias=True)
            except Exception as exc:
                out["orderbook"] = None
                out["orderbookError"] = str(exc)[:200]
            return out
        try:
            symbols = await rt.active_account_symbols()
        except Exception as exc:
            raise McpToolError(
                f"Quote {canon} tidak tersedia: hanya instrumen aktif ({active}) yang live "
                f"tanpa akun real terhubung ({exc})."
            ) from exc
        item = next(
            (
                i
                for i in symbols.get("items", [])
                if (i.get("canonical") or normalize_instrument(i.get("symbol"))) == canon
            ),
            None,
        )
        if item is None:
            raise McpToolError(f"Simbol {canon} tidak ditawarkan akun aktif.")
        out["quote"] = item
        out["orderbook"] = None
        out["orderbookError"] = "Orderbook hanya untuk instrumen aktif."
        return out

    # ---- account / positions -----------------------------------------------------------------
    async def get_account_portfolio(self) -> dict[str, Any]:
        rt = self.rt
        adapter = rt.active_adapter()
        account = await adapter.get_account(rt.market_data.latest_tick)
        fx = await self._fx()
        rate = fx["usdIdr"] if fx else None
        mode = adapter.mode
        money: dict[str, Any] = {}
        for label, raw in (
            ("balance", account.balance),
            ("equity", account.equity),
            ("freeMargin", account.free_margin),
            ("usedMargin", account.used_margin),
            ("floatingPnl", account.floating_pnl),
            ("realizedPnlToday", account.realized_pnl_today),
        ):
            usd = rt.account_amount_usd(raw, mode) or None
            money[label] = {
                "account": raw,
                "usd": usd,
                "idr": _idr(usd, rate),
            }
        performance: dict[str, Any] | None = None
        perf_error: str | None = None
        try:
            perf = await rt.performance_summary()
            curve = perf.pop("equityCurve", [])
            perf.pop("cumulativeNetPnl", None)
            perf["equityCurveTail"] = curve[-30:]
            performance = perf
        except Exception as exc:
            perf_error = str(exc)[:200]
        return {
            "mode": mode,
            "currency": account.currency,
            "accountType": account.account_type,
            "leverage": account.leverage,
            "marginLevelPct": account.margin_level_pct,
            "dailyDrawdownPct": account.daily_drawdown_pct,
            "dailyProfitPct": account.daily_profit_pct,
            "openPositionsCount": account.open_positions_count,
            "money": money,
            "fx": fx,
            "seasonPerformance": performance,
            "seasonPerformanceError": perf_error,
            "updatedAt": account.updated_at.isoformat(),
        }

    def _ratchet_state(self, position_id: str) -> dict[str, Any] | None:
        for owner in (self.rt.autopilot, getattr(self.rt, "guard", None), self.rt):
            states = getattr(owner, "ratchet_states", None)
            if isinstance(states, dict) and position_id in states:
                st = states[position_id]
                data = st.to_dict() if hasattr(st, "to_dict") else dict(st)
                data["source"] = "live_guard"
                return data
        return None

    async def get_open_positions(self) -> dict[str, Any]:
        rt = self.rt
        adapter = rt.active_adapter()
        account = await adapter.get_account(rt.market_data.latest_tick)
        positions = await adapter.list_positions(rt.market_data.latest_tick)
        ap = rt.autopilot
        rate = rt.account_rate_for_mode(adapter.mode) or Decimal(1)
        items: list[dict[str, Any]] = []
        for pos in positions:
            ctx = ap._trade_context_by_pos_id.get(pos.id)  # noqa: SLF001
            track = ap.position_tracks.get(pos.id)
            peak_usd: Decimal | None = None
            if track is not None:
                peak_usd = track.max_profit_usd
            elif ctx and ctx.get("maxFavorableUsd") is not None:
                peak_usd = _dec(ctx.get("maxFavorableUsd"))
            row = pos.model_dump(mode="json", by_alias=True)
            row["origin"] = origin_tag(ctx)
            row["entrySource"] = (ctx or {}).get("entrySource")
            row["strategyTag"] = (ctx or {}).get("strategyTag")
            row["initialStopLoss"] = (ctx or {}).get("initialStopLoss")
            row["peakFloatingPnLUsd"] = _fmt(peak_usd)
            row["maxAdverseUsd"] = _fmt(track.max_adverse_usd) if track is not None else None
            ratchet = self._ratchet_state(pos.id)
            if ratchet is None and peak_usd is not None:
                ratchet = estimate_ratchet(
                    float(peak_usd * rate),
                    account.currency,
                    **self._ratchet_curve_args(pos, ctx, adapter.mode),
                )
            row["ratchet"] = ratchet
            row["openedAtWib"] = _ts_wib(pos.opened_at)
            items.append(row)
        return {"mode": adapter.mode, "currency": account.currency, "items": items}

    def _ratchet_curve_args(self, pos: Any, ctx: Any, mode: str) -> dict[str, Any]:
        """Active desk curve and initial SL risk for a curve estimate (empty when unknown)."""
        desk = getattr(self.rt.autopilot, "desk", None)
        if desk is None:
            return {}
        try:
            inst = normalize_instrument(pos.instrument)
            curve = desk.curve(mode, inst)
            spec = desk.contract_spec(mode, inst, get_instrument_profile(inst).point_digits)
            entry = float(pos.open_price)
            init_sl = (ctx or {}).get("initialStopLoss") or pos.stop_loss
            risk = (
                abs(entry - float(init_sl)) * spec.money_per_price(float(pos.volume))
                if init_sl and spec is not None
                else None
            )
        except Exception:
            return {}
        return {"curve": curve, "risk_money": risk if risk else None}

    async def get_pending_orders(self) -> dict[str, Any]:
        adapter = self.rt.active_adapter()
        orders = await adapter.list_orders()
        ctx_map = self.rt.autopilot._pending_order_context  # noqa: SLF001
        items = []
        for o in orders:
            row = o.model_dump(mode="json", by_alias=True)
            ctx = ctx_map.get(o.id)
            row["origin"] = origin_tag(ctx) if ctx else "UNKNOWN"
            row["createdAtWib"] = _ts_wib(o.created_at)
            items.append(row)
        return {"mode": adapter.mode, "items": items}

    # ---- history -----------------------------------------------------------------------------
    async def _all_history(self, since: datetime | None) -> list[Any]:
        adapter = self.rt.active_adapter()
        deals: list[Any] = []
        cursor: str | None = None
        seen: set[str] = set()
        for _ in range(HISTORY_MAX_PAGES):
            page = await adapter.list_history(limit=HISTORY_PAGE_SIZE, cursor=cursor)
            deals.extend(page.items)
            cursor = page.next_cursor
            if not cursor or cursor in seen:
                break
            if since is not None and page.items and min(i.timestamp for i in page.items) < since:
                break
            seen.add(cursor)
        return deals

    async def get_paired_trade_history(
        self,
        *,
        from_wib: str | None,
        to_wib: str | None,
        instrument: str | None,
        direction: str | None,
        origin: str | None,
        session: str | None,
        limit: int,
    ) -> dict[str, Any]:
        start = parse_wib_bound(from_wib, end=False)
        stop = parse_wib_bound(to_wib, end=True)
        deals = await self._all_history(start)
        adapter = self.rt.active_adapter()
        hints = self.rt.history_close_hints()
        trades = pair_trades(
            deals,
            known_sides={pid: h.side for pid, h in hints.items() if h.side},
            close_side_is_position_side=adapter.mode == "demo_sim",
        )
        last_close: dict[str, Any] = {}
        for d in sorted(deals, key=lambda x: x.timestamp):
            if d.position_id and d.exit_reason is not None:
                last_close[d.position_id] = d
        want_inst = normalize_instrument(instrument) if instrument else None
        rows: list[dict[str, Any]] = []
        for t in trades.values():
            if not t.is_closed or t.closed_at is None:
                continue
            if start is not None and t.closed_at < start:
                continue
            if stop is not None and t.closed_at >= stop:
                continue
            close = last_close.get(t.position_id)
            t_origin = (close.origin if close is not None else None) or "unknown"
            t_dir = (close.direction if close is not None else None) or t.direction or None
            anchor = t.opened_at or t.closed_at
            t_session = wib_session(int(anchor.timestamp()))
            if want_inst and normalize_instrument(t.instrument) != want_inst:
                continue
            if direction and t_dir != direction:
                continue
            if origin and t_origin != origin:
                continue
            if session and t_session != session:
                continue
            rows.append(
                {
                    "positionId": t.position_id,
                    "instrument": t.instrument,
                    "direction": t_dir,
                    "directionSource": t.direction_source,
                    "entryPrice": str(t.entry_price) if t.entry_price is not None else None,
                    "vwapExit": str(t.vwap_exit) if t.vwap_exit is not None else None,
                    "openVolume": str(t.open_volume),
                    "closedVolume": str(t.closed_volume),
                    "partial": t.is_partial,
                    "closeCount": t.close_count,
                    "commission": _fmt(t.commission),
                    "swap": _fmt(t.swap),
                    "netPnl": _fmt(t.net_pnl),
                    "exitReason": close.exit_reason if close is not None else None,
                    "origin": t_origin,
                    "session": t_session,
                    "openedAt": t.opened_at.isoformat() if t.opened_at else None,
                    "closedAt": t.closed_at.isoformat(),
                    "openedAtWib": _ts_wib(t.opened_at),
                    "closedAtWib": _ts_wib(t.closed_at),
                }
            )
        rows.sort(key=lambda r: r["closedAt"], reverse=True)
        stats = trade_stats(rows)
        return {
            "mode": adapter.mode,
            "filters": {
                "fromWib": from_wib,
                "toWib": to_wib,
                "instrument": want_inst,
                "direction": direction,
                "origin": origin,
                "session": session,
            },
            "stats": stats,
            "truncated": len(rows) > limit,
            "trades": rows[:limit],
        }

    # ---- chart -------------------------------------------------------------------------------
    async def get_chart_candles_and_indicators(
        self, symbol: str | None, timeframe: str, limit: int
    ) -> dict[str, Any]:
        rt = self.rt
        canon = self._require_active(symbol)
        adapter = rt.active_adapter()
        now = utc_now()
        if timeframe == "D1":
            src = await adapter.get_candles("H4", count=min(1000, limit * 6 + 6))
            items = resample_candles(src.items, 86400)
            source = f"{src.source}+resampled_H4"
        else:
            src = await adapter.get_candles(timeframe, count=limit)  # type: ignore[arg-type]
            items = list(src.items)
            source = src.source
        items = items[-limit:]
        try:
            h1 = list((await adapter.get_candles("H1", count=220)).items)
        except Exception:
            h1 = list(rt.market_data.get_candles("H1", count=220).items)
        cfg = get_indicator_settings()
        pivot = await rt.daily_pivot()
        structures = build_chart_structures(
            items,
            "H4" if timeframe == "D1" else timeframe,  # type: ignore[arg-type]
            h1_candles=h1,
            now=now,
            instrument=canon,
            settings=cfg,
        )
        indicators = analyze_timeframe(
            "H4" if timeframe == "D1" else timeframe,  # type: ignore[arg-type]
            items,
            instrument=canon,
            settings=cfg,
        ).to_dict()
        indicators["timeframe"] = timeframe
        positions = await adapter.list_positions(rt.market_data.latest_tick)
        tick = rt.market_data.latest_tick
        live_mid = float((tick.bid + tick.ask) / Decimal(2)) if tick is not None else None
        activity = rt.chart_activity.snapshot(
            adapter.mode, rt.market_data.instrument, positions, live_mid=live_mid
        ).model_dump(mode="json", by_alias=True)
        return {
            "instrument": canon,
            "timeframe": timeframe,
            "source": source,
            "candles": [c.model_dump(mode="json", by_alias=True) for c in items],
            "indicators": indicators,
            "trendContext": indicators.get("trendBias"),
            "dailyPivot": (
                pivot.model_dump(mode="json", by_alias=True)
                if pivot is not None and cfg.daily_pivot_enabled
                else None
            ),
            "structures": structures,
            "aiPlanAndTradeMarkers": activity,
            "indicatorSettings": cfg.model_dump(mode="json", by_alias=True),
        }

    # ---- indicator settings ------------------------------------------------------------------
    def _settings_record(self) -> IndicatorSettingsRecord:
        record = self.rt.store.get_indicator_settings(DEFAULT_ACCOUNT_KEY)
        if record is not None:
            return record
        return IndicatorSettingsRecord(
            settings=get_indicator_settings(DEFAULT_ACCOUNT_KEY), revision=0, updated_at=""
        )

    async def get_indicator_settings(self) -> dict[str, Any]:
        return self._settings_record().model_dump(mode="json", by_alias=True)

    async def update_indicator_settings(
        self, patch: dict[str, Any], expected_revision: int | None
    ) -> dict[str, Any]:
        current = self._settings_record().settings.model_dump(by_alias=True)
        try:
            merged = IndicatorSettings.model_validate({**current, **patch})
        except ValidationError as exc:
            raise McpToolError(
                "Pengaturan indikator tidak valid: "
                + "; ".join(str(e["msg"]) for e in exc.errors(include_url=False))
            ) from exc
        try:
            record = self.rt.store.put_indicator_settings(
                DEFAULT_ACCOUNT_KEY, merged, expected_revision=expected_revision
            )
        except OptimisticConcurrencyError as exc:
            raise McpToolError(f"Revisi tidak cocok: {exc}") from exc
        return record.model_dump(mode="json", by_alias=True)

    # ---- strategies --------------------------------------------------------------------------
    async def get_all_strategies(self, instrument: str | None) -> dict[str, Any]:
        rt = self.rt
        store = rt.strategies
        payload = store.list_active()
        payload["profileKeys"] = list(PROFILE_KEYS)
        payload["proposals"] = store.list_proposals(limit=20)
        rv = await build_live_runtime_vars(rt, instrument=instrument)
        assembled = compile_strategy_prompt(rt, rv)
        payload["activeProfileKey"] = rv.profile_key
        payload["instrument"] = rv.canonical_instrument
        payload["compiledRuntimePrompt"] = assembled.preview()
        return payload

    async def get_strategy_document(self, scope: str, profile_key: str | None) -> dict[str, Any]:
        if scope == "profile" and profile_key not in PROFILE_KEYS:
            raise McpNotFound(f"Profil strategi tidak dikenal: {profile_key}")
        doc = self.rt.strategies.get_active(scope, profile_key)
        if doc is None:
            raise McpNotFound("Dokumen strategi belum ada.")
        return doc.to_dict()

    async def propose_strategy_update(
        self,
        *,
        scope: str,
        profile_key: str | None,
        markdown: str,
        rationale: str,
        created_by: str,
    ) -> dict[str, Any]:
        if scope == "profile" and profile_key not in PROFILE_KEYS:
            raise McpToolError(
                f"profileKey wajib salah satu dari {', '.join(PROFILE_KEYS)} untuk scope profile."
            )
        try:
            proposal = self.rt.strategies.create_proposal(
                scope,
                profile_key if scope == "profile" else None,
                markdown,
                rationale=rationale,
                created_by=created_by,
            )
        except ValueError as exc:
            raise McpToolError(f"Usulan tidak valid: {exc}") from exc
        return {"proposal": proposal, "note": "Usulan menunggu persetujuan pemilik di aplikasi."}

    # ---- risk --------------------------------------------------------------------------------
    async def get_risk_guard_and_ratchet_config(self, instrument: str | None) -> dict[str, Any]:
        rt = self.rt
        canon = normalize_instrument(instrument) if instrument else rt.active_instrument
        limits = rt.store.get_risk_limits(instrument=canon)
        halt = rt.kill_switch.status()
        adapter = rt.active_adapter()
        account = await adapter.get_account(rt.market_data.latest_tick)
        money_curve = RatchetCurve.for_currency(account.currency)
        r_curve = RatchetCurve.r_multiple(DEFAULT_R_STEPS, currency=account.currency)
        cfg = rt.store.get_autopilot_config()
        return {
            "instrument": canon,
            "riskLimits": limits.model_dump(mode="json", by_alias=True),
            "killSwitch": {
                "active": halt.active,
                "filePresent": halt.file_present,
                "dbActive": halt.db_active,
                "reason": halt.reason,
            },
            "fastProfitGuard": cfg.fast_profit_guard,
            "ratchet": {
                "currency": account.currency,
                "phases": [p.value for p in RatchetPhase],
                "moneyCurve": asdict(money_curve),
                "rMultipleCurve": asdict(r_curve),
            },
            "instrumentProfile": {
                "pointDigits": get_instrument_profile(canon).point_digits,
                "volumeMin": str(get_instrument_profile(canon).volume_min),
            },
        }

    # ---- autopilot ---------------------------------------------------------------------------
    async def get_autopilot_telemetry(self, log_limit: int) -> dict[str, Any]:
        ap = self.rt.autopilot
        state = ap.get_state(log_limit=log_limit).model_dump(mode="json", by_alias=True)
        logs = state.pop("recentLogs", [])
        decisions: list[dict[str, Any]] = []
        wait_skip: list[dict[str, Any]] = []
        for log in logs:
            actions = log.get("actions") or []
            kinds = [str(a.get("type") or a.get("action") or "").lower() for a in actions]
            entry = {
                "createdAt": log.get("createdAt"),
                "cycleNumber": log.get("cycleNumber"),
                "status": log.get("status"),
                "model": log.get("modelName"),
                "latencyMs": log.get("latencyMs"),
                "analysis": str(log.get("analysis") or "")[:1200],
                "actions": actions,
                "errorCategory": log.get("errorCategory"),
            }
            decisions.append(entry)
            if (
                log.get("status") == "skipped"
                or not actions
                or any(k in ("wait", "skip", "hold", "none") for k in kinds)
            ):
                wait_skip.append(
                    {
                        "createdAt": log.get("createdAt"),
                        "status": log.get("status"),
                        "reason": str(log.get("analysis") or "")[:400],
                    }
                )
        machine = None
        for name in ("machine_snapshot", "state_machine_snapshot"):
            snap = getattr(ap, name, None)
            if snap is not None:
                machine = snap.to_dict() if hasattr(snap, "to_dict") else snap
                break
        return {
            "state": state,
            "stateMachine": machine,
            "recentDecisions": decisions,
            "waitSkipReasons": wait_skip,
            "armedPlans": list(ap._armed_plans),  # noqa: SLF001
        }

    # ---- gateway -----------------------------------------------------------------------------
    async def query_desk_events(self, filters: dict[str, Any]) -> dict[str, Any]:
        params = {
            "dateWib": filters.get("dateWib"),
            "from": filters.get("from"),
            "to": filters.get("to"),
            "category": filters.get("category"),
            "severity": filters.get("severity"),
            "q": filters.get("q"),
            "limit": filters.get("limit"),
            "cursor": filters.get("cursor"),
        }
        data = await self.gateway.desk_events(params)
        if isinstance(data, list):
            return {"items": data}
        if isinstance(data, dict):
            # Gateway answers {"events": [...], "nextCursor": ...}; keep "items" for MCP clients.
            if "items" not in data and isinstance(data.get("events"), list):
                return {**data, "items": data["events"]}
            return data
        return {"items": []}

    async def get_ai_model_routing_config(self) -> dict[str, Any]:
        data = await self.gateway.ai_router_config()
        return data if isinstance(data, dict) else {"config": data}

    async def update_ai_model_routing_config(self, config: dict[str, Any]) -> dict[str, Any]:
        data = await self.gateway.update_ai_router_config(config)
        return data if isinstance(data, dict) else {"config": data}

    # ---- research ----------------------------------------------------------------------------
    async def get_research_journal_and_hypotheses(
        self,
        *,
        wib_date: str | None,
        date_from: str | None,
        date_to: str | None,
        hypothesis_status: str | None,
    ) -> dict[str, Any]:
        src = self._research_source()
        key = self._account_key()
        if wib_date:
            journal = await asyncio.to_thread(src.get_journal, key, wib_date)
            if journal is None:
                raise McpNotFound(f"Jurnal riset {wib_date} belum ada.")
            journals = [journal]
        else:
            start = date_from or (utc_now() - timedelta(days=7)).astimezone(WIB).date().isoformat()
            journals = await asyncio.to_thread(src.list_journals, key, start, date_to)
        hyps = await asyncio.to_thread(src.list_hypotheses, key, hypothesis_status)
        return {
            "accountKey": key,
            "todayWib": wib_date_str(),
            "journals": journals,
            "hypotheses": hyps,
        }

    # ---- backtest ----------------------------------------------------------------------------
    async def list_backtest_reports(self, limit: int, symbol: str | None) -> dict[str, Any]:
        src = self._backtest_source()
        return {"items": src.list_runs(limit=limit, symbol=symbol)}

    async def get_backtest_report_detail(self, run_id: str, max_decisions: int) -> dict[str, Any]:
        run = self._backtest_source().get_run(run_id)
        if run is None:
            raise McpNotFound(f"Run backtest {run_id} tidak ditemukan.")
        decisions = run.get("decisions") or []
        run["decisionsTotal"] = len(decisions)
        run["decisions"] = decisions[:max_decisions]
        return run

    async def run_backtest_simulation(self, params: dict[str, Any]) -> dict[str, Any]:
        try:
            run = await self._backtest_source().create_run(params)
        except ValidationError as exc:
            raise McpToolError(
                "Parameter backtest tidak valid: "
                + "; ".join(
                    f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}"
                    for e in exc.errors(include_url=False)
                )
            ) from exc
        except ValueError as exc:
            raise McpToolError(f"Backtest ditolak: {exc}") from exc
        return {"run": run, "note": "Run diantrikan; pantau dengan get_backtest_report_detail."}
