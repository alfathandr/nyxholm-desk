"""Desk events (accountId/severity/category), read-only quote, season daily loss, audit origin.

Every order goes to the demo simulator; the quote endpoint never sends an order.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from app.api.router import router as trading_router
from app.config import Settings
from app.domain import TickSnapshot
from app.ledger import season as season_ledger
from app.notifications import (
    EVENT_DEFAULTS,
    TradeNotifier,
    daily_journal_event,
    normalize_event_payload,
)
from app.runtime import TradingRuntime
from app.schemas.trading import (
    TradingDemoProfileUpdate,
    TradingOpenPositionRequest,
    TradingOperationAck,
)

NEW_EVENT_TYPES = (
    "ratchet",
    "ratchet_big_runner",
    "audit_started",
    "cooldown_started",
    "reevaluation_passed",
    "feed_stale",
    "order_rejected",
    "requote",
    "llm_timeout",
    "router_fallback",
    "bucket_low",
    "daily_journal",
)


def _settings(tmp_path: Path, bridge: str = "") -> Settings:
    return Settings(
        env="test",
        log_level="warning",
        http_host="127.0.0.1",
        http_port=8090,
        data_dir=tmp_path,
        instrument="XAUUSD",
        exness_discovery_base_url="",
        exness_api_key="",
        exness_api_secret="",
        exness_account_id="",
        egress_proxy_url="",
        hermes_base_url="",
        hermes_api_key="",
        hermes_model="",
        gateway_ai_bridge_url=bridge,
    )


def _tick(bid: str, spread: str = "0.20", at: datetime | None = None) -> TickSnapshot:
    now = at or datetime.now(UTC)
    b = Decimal(bid)
    return TickSnapshot(
        instrument="XAUUSD",
        bid=b,
        ask=b + Decimal(spread),
        point_digits=2,
        source_timestamp=now,
        observed_at=now,
        source="exness_ws",
    )


def _runtime(tmp_path: Path, **limits: Any) -> TradingRuntime:
    rt = TradingRuntime(_settings(tmp_path))
    rt.demo.update_profile(
        TradingDemoProfileUpdate(
            initialBalance="100.00", accountType="standard", leverage=2000, swapFree=True
        )
    )
    update: dict[str, Any] = {"max_open_positions": 3, "max_total_lots": "0.03"}
    update.update(limits)
    rt.store.update_risk_limits(rt.store.get_risk_limits().model_copy(update=update))
    return rt


def _capture(rt: TradingRuntime) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []

    def emit(payload: dict[str, Any], *args: Any, **kwargs: Any) -> None:
        events.append(normalize_event_payload(payload, rt._gateway_account_id()))

    rt.notifier.emit = emit  # type: ignore[method-assign]
    return events


def _no_dash(text: str) -> bool:
    return "\u2014" not in text and "\u2013" not in text


# ------------------------------------------------------------------------------------------------
# Butir C: TradeNotifier sends accountId, severity and category for every event type
# ------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_notifier_fills_account_severity_and_category_for_every_event(tmp_path: Path):
    posted: list[dict[str, Any]] = []

    async def gateway(request: httpx.Request) -> httpx.Response:
        posted.append(json.loads(request.content))
        return httpx.Response(204)

    notifier = TradeNotifier(
        _settings(tmp_path, bridge="http://gateway.local"),
        transport=httpx.MockTransport(gateway),
        retry_delays=(),
    )
    notifier.account_id_fn = lambda: "gw-acc-7"
    for name in NEW_EVENT_TYPES:
        notifier.emit({"event": name, "mode": "demo_sim", "instrument": "XAUUSD", "reason": "x"})
    notifier.emit(daily_journal_event(wib_date="2026-12-13", summary="2 trade AI, net +$1.20"))
    # Explicit values win; an invalid severity falls back to the event default.
    notifier.emit({"event": "feed_stale", "severity": "warning", "accountId": "gw-other"})
    notifier.emit({"event": "order_rejected", "severity": "LOUD"})
    await notifier.drain()

    by_event: dict[str, list[dict[str, Any]]] = {}
    for body in posted:
        by_event.setdefault(body["event"], []).append(body)
    for name in NEW_EVENT_TYPES:
        body = by_event[name][0]
        assert body["severity"] in ("info", "warning", "critical"), name
        assert body["category"] in (
            "execution",
            "ratchet",
            "audit_cooldown",
            "system_health",
            "daily_report",
        ), name
        assert body["accountId"] in ("gw-acc-7", "gw-other"), name
    assert by_event["ratchet"][0]["category"] == "ratchet"
    assert by_event["ratchet_big_runner"][0]["category"] == "ratchet"
    assert by_event["audit_started"][0]["category"] == "audit_cooldown"
    assert by_event["cooldown_started"][0]["category"] == "audit_cooldown"
    assert by_event["reevaluation_passed"][0]["category"] == "audit_cooldown"
    for name in ("feed_stale", "order_rejected", "requote", "llm_timeout", "router_fallback"):
        assert by_event[name][0]["category"] == "system_health"
    assert by_event["bucket_low"][0]["category"] == "system_health"
    journal = by_event["daily_journal"][0]
    assert journal["category"] == "daily_report" and journal["severity"] == "info"
    assert "2026-12-13 WIB" in by_event["daily_journal"][1]["reason"]
    assert by_event["feed_stale"][0]["severity"] == "critical"
    assert by_event["feed_stale"][1]["severity"] == "warning"
    assert by_event["feed_stale"][1]["accountId"] == "gw-other"
    assert by_event["order_rejected"][1]["severity"] == "warning"
    assert set(NEW_EVENT_TYPES) <= set(EVENT_DEFAULTS) | {
        "ratchet_big_runner",
        "audit_started",
        "cooldown_started",
        "reevaluation_passed",
    }


def test_normalize_keeps_execution_events_deliverable_and_omits_unknown_account() -> None:
    body = normalize_event_payload({"event": "position_opened", "side": "buy"})
    assert body["category"] == "execution" and body["severity"] == "warning"
    assert "accountId" not in body  # gateway falls back to the active account


@pytest.mark.asyncio
async def test_feed_stale_emits_once_per_stall_with_age_and_positions(tmp_path: Path):
    rt = _runtime(tmp_path)
    events = _capture(rt)
    desk = rt.autopilot.desk
    now = datetime.now(UTC)
    old = _tick("3500.00", at=now - timedelta(seconds=95))

    assert not desk.check_feed_stale(_tick("3500.00", at=now - timedelta(seconds=30)),
                                     open_positions=1, now=now)
    assert desk.check_feed_stale(old, open_positions=2, now=now)
    assert desk.check_feed_stale(old, open_positions=2, now=now + timedelta(seconds=5))
    stale = [e for e in events if e["event"] == "feed_stale"]
    assert len(stale) == 1
    ev = stale[0]
    assert ev["severity"] == "critical" and ev["category"] == "system_health"
    assert ev["ageSeconds"] == "95"
    assert "95 detik" in ev["reason"] and "2 posisi" in ev["reason"] and _no_dash(ev["reason"])

    # Fresh quote ends the stall; the next stall alerts again.
    assert not desk.check_feed_stale(_tick("3500.00", at=now), open_positions=0, now=now)
    later = now + timedelta(minutes=10)
    assert desk.check_feed_stale(_tick("3500.00", at=later - timedelta(seconds=70)),
                                 open_positions=0, now=later)
    stale = [e for e in events if e["event"] == "feed_stale"]
    assert len(stale) == 2 and stale[1]["severity"] == "warning"


def test_order_rejected_and_requote_events_are_throttled(tmp_path: Path):
    rt = _runtime(tmp_path)
    events = _capture(rt)
    rejected = TradingOperationAck(
        operationId="op-1", status="rejected", mode="real", message="Invalid stops"
    )
    rt._trace_ack("modify", "cid-1", rejected, position_id="P-9")
    rt._trace_ack("modify", "cid-2", rejected, position_id="P-9")  # same reason within 60 s
    requote = TradingOperationAck(
        operationId="op-2",
        status="rejected",
        mode="real",
        message="REQUOTE: harga berubah saat open",
        reasonCode="REQUOTE",
    )
    rt._trace_ack("market", "cid-3", requote)

    rej = [e for e in events if e["event"] == "order_rejected"]
    req = [e for e in events if e["event"] == "requote"]
    assert len(rej) == 1 and len(req) == 1
    assert rej[0]["category"] == "system_health" and rej[0]["severity"] == "warning"
    assert rej[0]["positionId"] == "P-9"
    assert rej[0]["reason"] == "Broker menolak perubahan SL/TP XAUUSD posisi #P-9: Invalid stops"
    assert req[0]["brokerCode"] == "REQUOTE"
    assert "requote pada order market XAUUSD" in req[0]["reason"]
    assert all(_no_dash(e["reason"]) for e in rej + req)


# ------------------------------------------------------------------------------------------------
# Butir E: read-only quote endpoint
# ------------------------------------------------------------------------------------------------


def _app(rt: TradingRuntime) -> FastAPI:
    app = FastAPI()
    app.include_router(trading_router)
    app.state.runtime = rt
    return app


@pytest.mark.asyncio
async def test_quote_endpoint_is_read_only_and_404_for_usdidr(tmp_path: Path):
    rt = _runtime(tmp_path)
    await rt.market_data.publish_tick(_tick("3500.00"))
    placed: list[str] = []
    for name in ("open_position_guarded", "place_order_guarded", "close_position_guarded",
                 "modify_order_guarded"):
        async def _forbidden(*_a: Any, _n: str = name, **_k: Any) -> Any:
            placed.append(_n)
            raise AssertionError("quote must never send an order")
        setattr(rt, name, _forbidden)

    transport = httpx.ASGITransport(app=_app(rt))
    async with httpx.AsyncClient(transport=transport, base_url="http://engine") as client:
        miss = await client.get("/v1/trading/quote", params={"symbol": "USDIDR"})
        assert miss.status_code == 404
        assert miss.json()["code"] == "symbol_unavailable"
        assert "USDIDR" in miss.json()["detail"]

        ok = await client.get("/v1/trading/quote", params={"symbol": "xauusd"})
        assert ok.status_code == 200
        body = ok.json()
        assert set(body) == {"symbol", "bid", "ask", "time"}
        assert body["symbol"] == "XAUUSD" and body["bid"] == "3500.00" and body["ask"] == "3500.20"
        parsed = datetime.fromisoformat(body["time"].replace("Z", "+00:00"))
        assert parsed.tzinfo is not None and body["time"].endswith("Z")

        # Not offered by the broker for this instrument (no tick, no real account): 404.
        btc = await client.get("/v1/trading/quote", params={"symbol": "BTCUSD"})
        assert btc.status_code == 404
        bad = await client.get("/v1/trading/quote", params={"symbol": "XAU;DROP"})
        assert bad.status_code == 422
    assert placed == []
    assert await rt.demo.list_positions(rt.market_data.latest_tick) == []
    assert [o for o in await rt.demo.list_orders() if o.state == "placed"] == []


# ------------------------------------------------------------------------------------------------
# Butir G: simulator daily loss counted from the season baseline
# ------------------------------------------------------------------------------------------------


async def _losing_trade(rt: TradingRuntime) -> None:
    await rt.market_data.publish_tick(_tick("3500.00"))
    decision, ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="XAUUSD", side="buy", volume="0.01", stopLoss="3495.00"
        ),
        source="manual",
    )
    assert decision.allowed and ack is not None and ack.position_id
    await rt.market_data.publish_tick(_tick("3498.80"))  # -$1.40 incl. spread
    await rt.close_position_guarded(ack.position_id, quote=rt.market_data.latest_tick)


@pytest.mark.asyncio
async def test_simulator_daily_loss_restarts_from_season_baseline(tmp_path: Path):
    rt = _runtime(tmp_path, max_daily_loss_usd="1.00")
    await _losing_trade(rt)
    acct = await rt.demo.get_account(rt.market_data.latest_tick)
    assert Decimal(acct.realized_pnl_today or "0") <= Decimal("-1.00")
    blocked, ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="XAUUSD", side="buy", volume="0.01", stopLoss="3495.00"
        ),
        source="manual",
    )
    assert ack is None
    assert any(r.startswith("DAILY_LOSS_LIMIT_REACHED") for r in blocked.reasons)

    result = await season_ledger.reset_season(rt)
    assert result["seasonId"] == 2

    acct = await rt.demo.get_account(rt.market_data.latest_tick)
    assert Decimal(acct.realized_pnl_today or "1") == Decimal("0")
    assert Decimal(acct.daily_drawdown_pct) == Decimal("0")
    allowed, ack = await rt.open_position_guarded(
        TradingOpenPositionRequest(
            instrument="XAUUSD", side="buy", volume="0.01", stopLoss="3495.00"
        ),
        source="manual",
    )
    assert allowed.allowed and ack is not None, allowed.reasons

    # A loss after the baseline counts again in the same WIB day.
    await rt.market_data.publish_tick(_tick("3497.60"))
    await rt.close_position_guarded(ack.position_id or "", quote=rt.market_data.latest_tick)
    acct = await rt.demo.get_account(rt.market_data.latest_tick)
    assert Decimal(acct.realized_pnl_today or "0") < Decimal("-1.00")
    assert Decimal(acct.daily_drawdown_pct) > Decimal("0")


@pytest.mark.asyncio
async def test_halt_reset_restarts_daily_loss_window_and_lifts_desk_halt(tmp_path: Path):
    rt = _runtime(tmp_path, max_daily_loss_usd="1.00")
    await _losing_trade(rt)
    rt.autopilot.desk.daily_loss_hit()
    assert rt.autopilot.desk.snapshot().resume_state.value == "DAY_HALTED"  # autopilot is OFF
    req = TradingOpenPositionRequest(
        instrument="XAUUSD", side="buy", volume="0.01", stopLoss="3495.00"
    )
    blocked, ack = await rt.open_position_guarded(req, source="manual")
    assert ack is None and any(r.startswith("DAILY_LOSS_LIMIT_REACHED") for r in blocked.reasons)

    state = await rt.autopilot.halt_reset()
    assert state is not None
    assert rt.autopilot.desk.snapshot().resume_state is None
    assert rt.store.get_loss_reset_at() is not None
    acct = await rt.demo.get_account(rt.market_data.latest_tick)
    assert Decimal(acct.realized_pnl_today or "1") == Decimal("0")
    allowed, ack = await rt.open_position_guarded(req, source="manual")
    assert allowed.allowed and ack is not None, allowed.reasons

    # A new loss after the reset counts again and halts again.
    await rt.market_data.publish_tick(_tick("3497.60"))
    await rt.close_position_guarded(ack.position_id or "", quote=rt.market_data.latest_tick)
    acct = await rt.demo.get_account(rt.market_data.latest_tick)
    assert Decimal(acct.realized_pnl_today or "0") < Decimal("-1.00")


# ------------------------------------------------------------------------------------------------
# Butir H: autopilot audit filtered by origin
# ------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_autopilot_audit_filters_trades_by_origin(tmp_path: Path):
    rt = _runtime(tmp_path, max_daily_loss_usd="50.00")
    await rt.market_data.publish_tick(_tick("3500.00"))
    await rt.autopilot.start()
    ids: dict[str, str] = {}
    for source in ("autopilot", "manual"):
        await rt.market_data.publish_tick(_tick("3500.00"))
        decision, ack = await rt.open_position_guarded(
            TradingOpenPositionRequest(
                instrument="XAUUSD", side="buy", volume="0.01", stopLoss="3498.20"
            ),
            source=source,
        )
        assert decision.allowed and ack is not None and ack.position_id
        ids[source] = ack.position_id
        await rt.market_data.publish_tick(_tick("3500.60"))
        await rt.close_position_guarded(ack.position_id, quote=rt.market_data.latest_tick)
    await rt.autopilot.sync_trade_journal()

    transport = httpx.ASGITransport(app=_app(rt))
    async with httpx.AsyncClient(transport=transport, base_url="http://engine") as client:
        every = (await client.get("/v1/trading/autopilot/audit")).json()
        ai = (await client.get("/v1/trading/autopilot/audit", params={"origin": "AI"})).json()
        manual = (
            await client.get("/v1/trading/autopilot/audit", params={"origin": "MANUAL"})
        ).json()
        bad = await client.get("/v1/trading/autopilot/audit", params={"origin": "robot"})
        export = await client.get(
            "/v1/trading/autopilot/audit/export",
            params={"origin": "ai", "format": "json"},
        )

    def pids(report: dict[str, Any]) -> set[str]:
        return {str(t.get("positionId")) for t in report["trades"]}

    assert {ids["autopilot"], ids["manual"]} <= pids(every)
    assert pids(ai) == {ids["autopilot"]}
    assert pids(manual) == {ids["manual"]}
    assert all(t["origin"] == "AI_AUTOPILOT" for t in ai["trades"])
    assert all(t["origin"] != "AI_AUTOPILOT" for t in manual["trades"])
    assert ai["filters"]["origin"] == "ai" and manual["filters"]["origin"] == "manual"
    assert ai["overall"]["totalTrades"] == 1 and manual["overall"]["totalTrades"] == 1
    assert bad.status_code == 422
    assert export.status_code == 200
    assert {str(t["positionId"]) for t in export.json()["trades"]} == {ids["autopilot"]}
