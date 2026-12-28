"""Regression tests for full-stack audit fixes across Exness, risk guard, manual, and ledger."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app import db
from app.alerts import AlertDesk
from app.domain import InstrumentSpec, TickSnapshot, utc_now
from app.exness.client import ExnessRealAdapter, ExnessRestClient, _normalize_op_status
from app.exness.hmr import HmrPeriods, period_active
from app.journal import mark_reentries
from app.ledger.performance import Baseline, build_performance_summary
from app.ledger.store import TradingStore
from app.manual import ManualDesk
from app.pybots.replay import ReplayDesk
from app.risk.guard import HardRiskGuard, RiskEvaluationInput
from app.risk.halt import DualKillSwitch
from app.schemas.trading import (
    TradingAccount,
    TradingHistoryItem,
    TradingModifyOrderRequest,
    TradingOpenPositionRequest,
    TradingPlaceOrderRequest,
    TradingPosition,
    TradingRiskLimits,
)
from tests.pg import db_url
from tests.test_notifications import _make_real_test_runtime


def _tick(
    instrument: str, bid: str, ask: str, digits: int = 2, now: datetime | None = None
) -> TickSnapshot:
    ts = now or datetime.now(UTC)
    return TickSnapshot(
        instrument=instrument,
        bid=Decimal(bid),
        ask=Decimal(ask),
        point_digits=digits,
        source_timestamp=ts,
        observed_at=ts,
        source="exness_ws",
    )


def _acct(now: datetime, **overrides: Any) -> TradingAccount:
    base: dict[str, Any] = {
        "mode": "real",
        "accountType": "standard",
        "currency": "USD",
        "accountUnitsPerUsd": "1",
        "contractSize": "100",
        "leverage": 500,
        "balance": "5000.00",
        "equity": "5000.00",
        "usedMargin": "0.00",
        "freeMargin": "5000.00",
        "marginLevelPct": None,
        "floatingPnl": "0.00",
        "realizedPnlToday": "0.00",
        "dailyDrawdownPct": "0.00",
        "dailyProfitPct": "0.00",
        "marginCallLevelPct": "60",
        "stopOutLevelPct": "0",
        "openPositionsCount": 1,
        "revision": 1,
        "updatedAt": now,
    }
    base.update(overrides)
    return TradingAccount(**base)


def test_normalize_op_status_maps_all_exness_terminal_values() -> None:
    assert _normalize_op_status("success") == "confirmed"
    assert _normalize_op_status("completed") == "confirmed"
    assert _normalize_op_status("confirmed") == "confirmed"
    assert _normalize_op_status("cancelled") == "rejected"
    assert _normalize_op_status("requote") == "rejected"
    assert _normalize_op_status("rejected") == "rejected"
    assert _normalize_op_status("failed") == "failed"
    assert _normalize_op_status("accepted") == "accepted"
    assert _normalize_op_status(None) == "accepted"


@pytest.mark.asyncio
async def test_modify_and_cancel_order_handle_sync_success_and_cancelled_statuses() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/access-point"):
            return httpx.Response(200, json={"access_point": "https://ap.exness.com"})
        if req.url.path.endswith("/snapshot"):
            return httpx.Response(
                200,
                json={
                    "account_state": {
                        "balance": "1000.00",
                        "equity": "1000.00",
                        "used_margin": "0",
                    },
                    "positions": [],
                    "orders": [
                        {
                            "order_id": "ord-1",
                            "order_type": "limit",
                            "instrument": "XAUUSD",
                            "state": "placed",
                        }
                    ],
                },
            )
        if req.method == "PATCH":
            return httpx.Response(200, json={"operation_id": "op-m", "status": "success"})
        if req.method == "DELETE":
            return httpx.Response(200, json={"operation_id": "op-c", "status": "cancelled"})
        return httpx.Response(200, json={})

    rest = ExnessRestClient(
        discovery_base_url="https://api.exness.com",
        api_key="k",
        private_key=Ed25519PrivateKey.generate(),
        account_id="12345",
        transport=httpx.MockTransport(handler),
    )
    try:
        await rest.discover_access_point()
        adapter = ExnessRealAdapter(rest)
        m_ack = await adapter.modify_order(
            "ord-1", TradingModifyOrderRequest(price="2600.00"), "cid-m"
        )
        assert m_ack.status == "confirmed"
        c_ack = await adapter.cancel_order("ord-1", "cid-c")
        assert c_ack.status == "rejected"
    finally:
        await rest.aclose()


def test_hmr_supports_nested_payload_and_tz_aware_offsets() -> None:
    hmr = HmrPeriods()
    hmr.apply(
        {
            "event_type": "hmr_snapshot",
            "payload": {
                "periods": [
                    {
                        "period_id": "p1",
                        "event_type": "regular",
                        "instruments": ["XAUUSDm"],
                        "leverage": "200",
                        "start_time": "2026-05-01T19:00:00+02:00",  # 17:00 UTC
                        "end_time": "2026-05-01T21:00:00+02:00",  # 19:00 UTC
                    }
                ]
            },
        }
    )
    assert hmr.active("XAUUSD", datetime(2026, 5, 1, 17, 30, tzinfo=UTC))
    assert not hmr.active("XAUUSD", datetime(2026, 5, 1, 19, 30, tzinfo=UTC))
    assert period_active(
        {
            "event_type": "regular",
            "start_time": "2026-05-01T19:00:00+02:00",
            "end_time": "2026-05-01T20:00:00+02:00",
        },
        datetime(2026, 5, 1, 17, 15, tzinfo=UTC),
    )


def test_total_lots_hold_bots_only_and_cross_instrument_slot_cost_isolated(
    tmp_path: Path,
) -> None:
    store = TradingStore(db_url(tmp_path / "guard.db"))
    ks = DualKillSwitch(tmp_path / "HALT", store)
    guard = HardRiskGuard(store, ks)
    now = datetime.now(UTC)
    acct = _acct(now)
    existing_xau = TradingPosition(
        id="p1",
        mode="real",
        instrument="XAUUSD",
        side="buy",
        volume="0.02",
        openPrice="2650.00",
        currentPrice="2650.00",
        stopLoss="2645.00",
        takeProfit=None,
        floatingPnl="0.00",
        commission="0.00",
        swap="0.00",
        usedMargin="10.00",
        openedAt=now,
    )
    limits = TradingRiskLimits(maxLotPerTrade="0.05", maxTotalLots="0.02")
    dec = guard.evaluate(
        RiskEvaluationInput(
            instrument="XAUUSD", side="buy", volume="0.01", stop_loss=None, source="ai_agent"
        ),
        account=acct,
        quote=_tick("XAUUSD", "2650.00", "2650.20", now=now),
        limits=limits,
        open_positions=[existing_xau],
        pending_orders=[],
    )
    assert not dec.allowed
    assert any("TOTAL_LOT_LIMIT_EXCEEDED" in r for r in dec.reasons)

    # The cap is for bots and AI; the user's own order goes through.
    dec_manual = guard.evaluate(
        RiskEvaluationInput(
            instrument="XAUUSD", side="buy", volume="0.01", stop_loss=None, source="manual"
        ),
        account=acct,
        quote=_tick("XAUUSD", "2650.00", "2650.20", now=now),
        limits=limits,
        open_positions=[existing_xau],
        pending_orders=[],
    )
    assert dec_manual.allowed

    # Cross-instrument Slot Guard: a EURUSD runner with SL locked in profit must NOT be priced
    # with BTCUSD's 25.00 spread when evaluating a BTCUSD bot entry.
    eur_runner = TradingPosition(
        id="p-eur",
        mode="real",
        instrument="EURUSD",
        side="buy",
        volume="0.01",
        openPrice="1.08000",
        currentPrice="1.08100",
        stopLoss="1.08050",
        takeProfit=None,
        floatingPnl="1.00",
        commission="0.00",
        swap="0.00",
        usedMargin="2.00",
        openedAt=now,
    )
    btc_limits = TradingRiskLimits(
        activeInstrument="BTCUSD",
        maxLotPerTrade="0.05",
        maxTotalLots="0.05",
        maxOpenPositions=2,
        maxRiskPositions=1,
        maxSpreadUsd="30.00",
    )
    btc_dec = guard.evaluate(
        RiskEvaluationInput(
            instrument="BTCUSD",
            side="buy",
            volume="0.01",
            stop_loss="94800.00",
            source="python_bot",
        ),
        account=acct.model_copy(update={"contract_size": "1"}),
        quote=_tick("BTCUSD", "95000.00", "95025.00", digits=2, now=now),
        limits=btc_limits,
        open_positions=[eur_runner],
        pending_orders=[],
        instrument_spec=InstrumentSpec(
            instrument="BTCUSD", point_digits=2, contract_size=Decimal(1)
        ),
    )
    assert not any("SLOT_LIMIT_REACHED" in r for r in btc_dec.reasons), btc_dec.reasons


@pytest.mark.asyncio
async def test_manual_cross_instrument_order_rejected_and_cent_status_not_double_divided(
    tmp_path: Path,
) -> None:
    rt, _ = await _make_real_test_runtime(
        tmp_path,
        lambda r: httpx.Response(
            200,
            json={"account_state": {"balance": "5000.00", "equity": "5000.00", "used_margin": "0"}}
            if r.url.path.endswith("/snapshot")
            else {},
        ),
    )
    try:
        assert rt.real is not None
        await rt.market_data.publish_tick(_tick("XAUUSDc", "2650.00", "2650.20", digits=2))

        # H3: Manual market & pending orders on non-active instrument must be rejected.
        dec_mkt, ack_mkt = await rt.open_position_guarded(
            TradingOpenPositionRequest(instrument="EURUSD", side="buy", volume="0.01"),
            source="manual",
        )
        assert not dec_mkt.allowed and ack_mkt is None
        assert any("INSTRUMENT_MISMATCH" in r for r in dec_mkt.reasons)

        dec_lim, ack_lim = await rt.place_order_guarded(
            TradingPlaceOrderRequest(
                instrument="EURUSD",
                orderType="limit",
                side="buy",
                volume="0.01",
                price="1.08000",
            ),
            source="manual",
        )
        assert not dec_lim.allowed and ack_lim is None
        assert any("INSTRUMENT_MISMATCH" in r for r in dec_lim.reasons)

        # H8: standard_cent contract_size (1 for XAUUSDc) must NOT be divided by 100 again.
        rt.real.rest._account_settings = {"currency": "USC", "account_type": "standard_cent"}
        rt.real.rest._instrument_spec = InstrumentSpec(
            instrument="XAUUSDc", point_digits=2, contract_size=Decimal("1")
        )
        status = rt.get_status()
        assert status.quote is not None
        # spread = 0.20, lot = 0.01, contract_size = 1 -> 0.002 USD (NOT 0.00002).
        assert Decimal(status.quote.spread_cost_usd or "0") == Decimal("0.002")
    finally:
        if rt.real is not None:
            await rt.real.rest.aclose()


@pytest.mark.asyncio
async def test_trailing_stop_moves_even_when_db_is_down_and_account_info_reads_flat_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    modified: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/account"):
            return httpx.Response(
                200,
                json={
                    "account_id": "12345",
                    "currency": "USD",
                    "leverage": "1:500",
                    "margin_call_level": "60",
                    "stop_out_level": "0",
                },
            )
        if req.url.path.endswith("/limits"):
            return httpx.Response(200, json={"limits": {"rest": {"methods": []}}})
        if req.url.path.endswith("/snapshot"):
            return httpx.Response(
                200,
                json={
                    "account_state": {
                        "balance": "5000.00",
                        "equity": "5000.00",
                        "used_margin": "0",
                    },
                    "positions": [
                        {
                            "position_id": "p-trail",
                            "instrument": "XAUUSD",
                            "direction": "buy",
                            "volume": "0.01",
                            "open_price": "2650.00",
                            "state": "open",
                        }
                    ],
                    "orders": [
                        {
                            "order_id": "sl-1",
                            "order_type": "sltp",
                            "position_id": "p-trail",
                            "stop_loss_price": "2645.00",
                            "state": "placed",
                        }
                    ],
                },
            )
        if req.method == "PATCH" and req.url.path.endswith("/orders/sl-1"):
            modified.append({"ok": True})
            return httpx.Response(200, json={"operation_id": "op-t", "status": "confirmed"})
        return httpx.Response(200, json={})

    rt, _ = await _make_real_test_runtime(tmp_path, handler)
    try:
        assert rt.real is not None
        rt.real.rest.access_point = "https://ap.exness.com"
        desk = ManualDesk(rt)

        # M1: flat account response with stop_out_level
        info = await desk.account_info()
        assert info["currency"] == "USD"
        assert info["leverage"] == "1:500"
        assert info["marginCallLevel"] == "60"
        assert info["stopOutLevel"] == "0"

        # H7: trailing stop keeps tightening when DB raises db.Error
        now = datetime.now(UTC)
        pos = TradingPosition(
            id="p-trail",
            mode="real",
            instrument="XAUUSD",
            side="buy",
            volume="0.01",
            openPrice="2650.00",
            currentPrice="2655.00",
            stopLoss="2645.00",
            takeProfit=None,
            floatingPnl="5.00",
            commission="0.00",
            swap="0.00",
            usedMargin="5.00",
            openedAt=now,
        )
        rt._real_positions_seeded = True
        rt._known_real_positions = {"p-trail": pos}
        await rt.market_data.publish_tick(_tick("XAUUSD", "2655.00", "2655.20", now=now))
        desk._trails[rt._origin_account_key()] = {"p-trail": Decimal("2.00")}

        def db_down(*_a: Any, **_k: Any) -> Any:
            raise db.Error("postgres unavailable")

        monkeypatch.setattr(rt.store, "get_risk_limits", db_down)
        monkeypatch.setattr(rt.store, "record_pending_action", db_down)
        await desk.step()
        assert len(modified) == 1
    finally:
        if rt.real is not None:
            await rt.real.rest.aclose()


@pytest.mark.asyncio
async def test_history_cursor_does_not_duplicate_submicrosecond_deals() -> None:
    base = utc_now() - timedelta(minutes=5)
    items = [
        {
            "event_time": (base + timedelta(microseconds=i * 7)).isoformat().replace("+00:00", "Z"),
            "deal": {
                "deal_id": f"d-{i}",
                "type": "balance",
                "profit": {"amount": "1.00", "currency": "USD"},
                "create_time": (base + timedelta(microseconds=i * 7))
                .isoformat()
                .replace("+00:00", "Z"),
            },
        }
        for i in range(15)
    ]

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/access-point"):
            return httpx.Response(200, json={"access_point": "https://ap.exness.com"})
        if req.url.path.endswith("/deals"):
            return httpx.Response(200, json={"items": items, "has_more": False})
        return httpx.Response(200, json={"items": []})

    rest = ExnessRestClient(
        discovery_base_url="https://api.exness.com",
        api_key="k",
        private_key=Ed25519PrivateKey.generate(),
        account_id="12345",
        transport=httpx.MockTransport(handler),
    )
    try:
        await rest.discover_access_point()
        adapter = ExnessRealAdapter(rest)
        seen: list[str] = []
        cursor: str | None = None
        while True:
            page = await adapter.list_history(limit=4, cursor=cursor)
            seen.extend(i.id for i in page.items)
            cursor = page.next_cursor
            if not cursor:
                break
        assert seen == [f"d-{i}" for i in reversed(range(15))]
    finally:
        await rest.aclose()


@pytest.mark.asyncio
async def test_replay_deduplicates_chunk_boundary_candles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt, _ = await _make_real_test_runtime(tmp_path, lambda _r: httpx.Response(200, json={}))
    try:
        assert rt.real is not None
        monkeypatch.setattr("app.pybots.replay.FETCH_PAUSE", 0.0)

        class FakeLimits:
            def get_operation_constant(self, *_a: Any) -> int:
                return 60

            def has_rule(self, *_a: Any) -> bool:
                return True

        class FakeRest:
            rate_limiter = FakeLimits()

            async def get_candles(
                self, _sym: str, _tf: str, *, from_ts: datetime, to_ts: datetime, **_k: Any
            ) -> list[dict[str, Any]]:
                return [
                    {
                        "time": int(ts.timestamp()),
                        "open": "2650.00",
                        "high": "2651.00",
                        "low": "2649.00",
                        "close": "2650.50",
                    }
                    for ts in (from_ts, to_ts)
                ]

        class FakeEngine:
            _rt = rt

        monkeypatch.setattr(rt.real, "_rest", FakeRest())
        desk = ReplayDesk(FakeEngine())  # type: ignore[arg-type]
        desk._job = {"progress": 0.0}
        now = datetime(2026, 5, 10, 12, 0, tzinfo=UTC)
        bars = await desk._candles("XAUUSD", now - timedelta(hours=1), now)
        for tf, rows in bars.items():
            times = [b.t for b in rows]
            assert times == sorted(set(times)), f"duplicate/unsorted bars in {tf}"
    finally:
        if rt.real is not None and hasattr(rt.real._rest, "aclose"):
            await rt.real._rest.aclose()


def test_mark_reentries_handles_none_closed_at_and_performance_counts_standalone_fees() -> None:
    trades = [
        {
            "origin": "MANUAL",
            "openedAt": "2026-05-01T10:00:00Z",
            "closedAt": None,
            "net": "-5.00",
            "flags": [],
        },
        {
            "origin": "MANUAL",
            "openedAt": "2026-05-01T10:05:00Z",
            "closedAt": "2026-05-01T10:10:00Z",
            "net": "-3.00",
            "flags": [],
        },
        {
            "origin": "MANUAL",
            "openedAt": "2026-05-01T10:12:00Z",
            "closedAt": "2026-05-01T10:20:00Z",
            "net": "4.00",
            "flags": [],
        },
    ]
    mark_reentries(trades)
    assert "QUICK_REENTRY" in trades[2]["flags"]

    now = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
    history = [
        TradingHistoryItem(
            id="d1",
            mode="real",
            kind="swap_fee",
            instrument="XAUUSD",
            volume="0.01",
            commission="0.00",
            swap="0.00",
            netPnl="-1.25",
            timestamp=now,
        ),
        TradingHistoryItem(
            id="d2",
            mode="real",
            kind="commission",
            instrument="XAUUSD",
            volume="0.01",
            commission="0.00",
            swap="0.00",
            netPnl="-0.70",
            timestamp=now,
        ),
    ]
    summary = build_performance_summary(
        account=_acct(now, balance="1000.00", equity="1000.00"),
        deals=history,
        baseline=Baseline(
            account_key="real:12345",
            balance=Decimal("1001.95"),
            timestamp=now - timedelta(hours=1),
            source="initial_balance",
        ),
        now=now + timedelta(minutes=1),
    )
    assert summary["swap"] == "-1.25"
    assert summary["commission"] == "0.70"


@pytest.mark.asyncio
async def test_margin_alert_fires_at_broker_margin_call_even_if_user_level_is_lower(
    tmp_path: Path,
) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/snapshot"):
            return httpx.Response(
                200,
                json={
                    "account_state": {
                        "balance": "55.00",
                        "equity": "55.00",
                        "used_margin": "100.00",
                    },
                    "positions": [],
                    "orders": [],
                },
            )
        return httpx.Response(200, json={})

    rt, told = await _make_real_test_runtime(tmp_path, handler)
    try:
        assert rt.real is not None
        rt.real.rest.access_point = "https://ap.exness.com"
        rt.real.rest._account_settings = {"currency": "USD", "margin_call_level": "60"}
        rt._known_real_positions = {"p1": object()}  # type: ignore[dict-item]
        alerts = AlertDesk(rt)
        alerts._margin_pct = Decimal("50")  # user threshold lower than broker's 60% margin call
        await alerts.check_margin()
        await rt.notifier.drain()
        assert len(told) == 1
        assert told[0]["event"] == "margin_low"
        assert told[0]["marginCall"] is True
    finally:
        if rt.real is not None:
            await rt.real.rest.aclose()
