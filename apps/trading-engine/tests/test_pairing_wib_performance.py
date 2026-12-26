"""Canonical trade pairing, WIB day cutoff and period-start performance summary."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from app.domain import utc_now
from app.ledger.pairing import (
    CloseHint,
    annotate_history,
    classify_exit_reason,
    enrich_close_event,
    exit_reason_from_trigger,
    pair_trades,
    resolve_direction,
)
from app.ledger.performance import (
    build_performance_summary,
    ensure_baseline,
    get_baseline,
    reconstruct_start_balance,
)
from app.ledger.store import TradingStore
from app.schemas.trading import TradingAccount, TradingHistoryItem
from app.timeutil import wib_date_str, wib_day_bounds_utc, wib_day_start
from tests.pg import db_url
from tests.test_notifications import _make_real_test_runtime, _tick

T0 = datetime(2026, 12, 10, 3, 0, tzinfo=UTC)


def _deal(
    deal_id: str,
    kind: str,
    side: str,
    *,
    pos: str = "p1",
    volume: str = "0.01",
    price: str | None = None,
    net: str = "0.00",
    commission: str = "0.00",
    minutes: int = 0,
    reason: str | None = None,
) -> TradingHistoryItem:
    return TradingHistoryItem(
        id=deal_id,
        mode="real",
        kind=kind,  # type: ignore[arg-type]
        positionId=pos,
        instrument="XAUUSD",
        side=side,  # type: ignore[arg-type]
        volume=volume,
        entryPrice=price if kind == "open" else None,
        exitPrice=price if kind != "open" else None,
        commission=commission,
        swap="0.00",
        netPnl=net,
        reason=reason,
        timestamp=T0 + timedelta(minutes=minutes),
    )


# -- pairing ------------------------------------------------------------------------------


def test_sell_closed_by_broker_sl_with_buy_close_deal_is_sell_sl_hit() -> None:
    items = [
        _deal("o1", "open", "sell", price="2650.00", net="-0.05", commission="0.05"),
        _deal("c1", "close", "buy", price="2651.29", net="-1.29", minutes=5),
    ]
    out = annotate_history(
        items,
        close_side_is_position_side=False,
        hints={"p1": CloseHint(stop_loss="2651.30")},
        price_tolerance=Decimal("0.05"),
    )
    close = out[1]
    assert close.direction == "sell"
    assert close.direction_source == "open_deal"
    assert close.exit_reason == "SL_HIT"
    assert close.origin == "broker"
    assert close.exit_reason not in ("TP_HIT", "AI_CLOSE")
    # The raw broker side stays as reported.
    assert close.side == "buy"


def test_direction_falls_back_to_inverted_close_side_with_flag() -> None:
    out = annotate_history([_deal("c1", "sl", "buy", price="2651.29", net="-1.29")])
    assert out[0].direction == "sell"
    assert out[0].direction_source == "close_inverted"
    assert out[0].exit_reason == "SL_HIT"
    assert resolve_direction(open_side="sell", known_side="buy", close_side="sell") == (
        "sell",
        "open_deal",
    )
    assert resolve_direction(known_side="buy", close_side="buy") == ("buy", "registry")


def test_partial_closes_aggregate_with_vwap_exit() -> None:
    items = [
        _deal("o1", "open", "buy", volume="0.05", price="2640.00", net="-0.25"),
        _deal("c1", "tp", "sell", volume="0.01", price="2650.00", net="10.00", minutes=3),
        _deal("c2", "tp", "sell", volume="0.02", price="2653.00", net="26.00", minutes=6),
    ]
    trade = pair_trades(items)["p1"]
    assert trade.direction == "buy"
    assert trade.closed_volume == Decimal("0.03")
    assert trade.vwap_exit == Decimal("2652.00")
    assert trade.net_pnl == Decimal("35.75")
    assert trade.is_partial is True
    out = annotate_history(items)
    assert out[2].vwap_exit == "2652.00"
    assert out[2].exit_reason == "TP_PARTIAL"


def test_stop_classification_sl_plus_and_break_even() -> None:
    assert (
        classify_exit_reason(direction="buy", raw_kind="sl", net_pnl="2.50") == "SL_PLUS_HIT"
    )
    assert classify_exit_reason(direction="buy", raw_kind="sl", net_pnl="0.04") == "BE_HIT"
    assert classify_exit_reason(direction="sell", raw_kind="sl", net_pnl="-0.01") == "SL_HIT"
    # Price-based: exit at the recorded SL that sits in profit for a SELL.
    assert (
        classify_exit_reason(
            direction="sell",
            entry_price="2650.00",
            exit_price="2646.00",
            stop_loss="2646.00",
            raw_kind="close",
        )
        == "SL_PLUS_HIT"
    )
    assert classify_exit_reason(direction="buy", raw_kind="close", actor="ai") == "AI_CLOSE"
    assert classify_exit_reason(direction="buy", raw_kind="close", actor="manual") == (
        "MANUAL_CLOSE"
    )
    assert classify_exit_reason(direction="buy", raw_kind="close") == "UNKNOWN"
    assert exit_reason_from_trigger("sl_plus") == "SL_PLUS_HIT"
    assert exit_reason_from_trigger("tp", partial=True) == "TP_PARTIAL"
    ev = enrich_close_event(
        {"event": "position_closed", "side": "sell", "closeTrigger": "break_even"}
    )
    assert ev["direction"] == "sell"
    assert ev["exitReason"] == "BE_HIT"


@pytest.mark.asyncio
async def test_real_sell_closed_by_sl_emits_sell_direction_and_sl_hit(tmp_path: Path) -> None:
    from app.schemas.trading import TradingPosition

    deals: list[dict[str, object]] = [
        {
            "deal_id": "d-open-s",
            "position_id": "ex-sell-1",
            "type": "open",
            "instrument": "XAUUSD",
            "direction": "sell",
            "volume": "0.01",
            "price": "2650.00",
            "profit": "0",
            "commission": "0",
            "swap": "0",
            "event_time": (utc_now() - timedelta(minutes=10)).isoformat(),
        }
    ]

    def exness_mock(request: httpx.Request) -> httpx.Response:
        if "/deals" in request.url.path or "/history" in request.url.path:
            return httpx.Response(200, json={"items": deals})
        return httpx.Response(200, json={})

    rt, captured = await _make_real_test_runtime(tmp_path, exness_mock)
    assert rt.real is not None
    try:
        pos = TradingPosition(
            id="ex-sell-1",
            mode="real",
            instrument="XAUUSD",
            side="sell",
            volume="0.01",
            openPrice="2650.00",
            currentPrice="2651.20",
            stopLoss="2651.30",
            takeProfit="2640.00",
            floatingPnl="-1.20",
            commission="0.00",
            swap="0.00",
            usedMargin="0.00",
            openedAt=utc_now(),
        )
        await rt.observe_real_positions([pos], _tick("2651.00", "2651.20"))
        # Exness reports the SL close of a SELL position as a BUY deal.
        deals.append(
            {
                "deal_id": "d-close-s",
                "position_id": "ex-sell-1",
                "type": "close",
                "instrument": "XAUUSD",
                "direction": "buy",
                "volume": "0.01",
                "price": "2651.29",
                "profit": "-1.29",
                "commission": "0",
                "swap": "0",
                "event_time": utc_now().isoformat(),
            }
        )
        await rt.observe_real_positions([], _tick("2651.10", "2651.30"))
        await rt.notifier.drain()
        closed = [e for e in captured if e.get("event") == "position_closed"]
        assert len(closed) == 1
        ev = closed[0]
        assert ev["side"] == "sell"
        assert ev["direction"] == "sell"
        assert ev["exitReason"] == "SL_HIT"
        assert ev["closeTrigger"] == "sl"
        assert ev["netPnl"] == "-1.29"

        hist = await rt.real.list_history(limit=50)
        close_item = next(i for i in hist.items if i.kind == "close")
        assert close_item.direction == "sell"
        assert close_item.exit_reason == "SL_HIT"
    finally:
        await rt.real.rest.aclose()


# -- WIB cutoff ---------------------------------------------------------------------------


def test_wib_day_boundary_at_17_utc() -> None:
    before = datetime(2026, 12, 11, 16, 59, tzinfo=UTC)  # 23:59 WIB Dec 11
    after = datetime(2026, 12, 11, 17, 1, tzinfo=UTC)  # 00:01 WIB Dec 12
    assert wib_date_str(before) == "2026-12-11"
    assert wib_date_str(after) == "2026-12-12"
    assert wib_day_start(before) == datetime(2026, 12, 10, 17, 0, tzinfo=UTC)
    assert wib_day_start(after) == datetime(2026, 12, 11, 17, 0, tzinfo=UTC)
    assert wib_day_bounds_utc("2026-12-12") == (
        datetime(2026, 12, 11, 17, 0, tzinfo=UTC),
        datetime(2026, 12, 12, 17, 0, tzinfo=UTC),
    )


def test_demo_realized_today_uses_wib_cutoff(tmp_path: Path) -> None:
    from app.market_data.gateway import MarketDataGateway
    from tests.sim_broker import DemoSimulatorAdapter

    store = TradingStore(db_url(tmp_path / "t.db"))
    sim = DemoSimulatorAdapter(store, MarketDataGateway.__new__(MarketDataGateway))
    rows = [
        ("d1", "2026-12-11T16:59:00+00:00", "-3.00"),  # 23:59 WIB Dec 11
        ("d2", "2026-12-11T17:01:00+00:00", "-2.00"),  # 00:01 WIB Dec 12
        ("d3", "2026-12-12T09:00:00.123456+00:00", "1.50"),
    ]
    with store.transaction() as conn:
        for deal_id, ts, delta in rows:
            conn.execute(
                "INSERT INTO demo_deals (id, kind, instrument, volume, net_pnl, balance_delta, "
                "timestamp) VALUES (?, 'close', 'XAUUSD', '0.01', ?, ?, ?)",
                (deal_id, delta, delta, ts),
            )
    with store.connect() as conn:
        assert sim._realized_pnl_today(conn, "2026-12-12") == Decimal("-0.50")
        assert sim._realized_pnl_today(conn, "2026-12-11") == Decimal("-3.00")


def test_real_daily_baseline_reconstructs_when_missing_mid_day(tmp_path: Path) -> None:
    store = TradingStore(db_url(tmp_path / "t.db"))
    day_start, dd_pct, _ = store.sync_real_daily_baseline(
        Decimal("95.00"),
        today="2026-12-12",
        account_key="acct:USD",
        balance=Decimal("95.00"),
        realized_today=Decimal("-5.00"),
    )
    assert day_start == Decimal("100.00")
    assert dd_pct == Decimal("5.00")
    # Same WIB day keeps the stored baseline.
    again, _, _ = store.sync_real_daily_baseline(
        Decimal("96.00"), today="2026-12-12", account_key="acct:USD"
    )
    assert again == Decimal("100.00")


# -- Period start balance / performance summary ------------------------------------------


def _account(balance: str, equity: str, floating: str) -> TradingAccount:
    return TradingAccount(
        mode="real",
        accountType="standard",
        currency="USD",
        leverage=200,
        balance=balance,
        equity=equity,
        usedMargin="0.00",
        freeMargin=equity,
        floatingPnl=floating,
        realizedPnlToday="0.00",
        dailyDrawdownPct="0.00",
        dailyProfitPct="0.00",
        marginCallLevelPct="60",
        stopOutLevelPct="0",
        openPositionsCount=0,
        revision=1,
        updatedAt=utc_now(),
    )


def test_baseline_reconstruction_is_never_zero() -> None:
    deals = [
        _deal("dep", "balance", "buy", pos="", net="100.00", minutes=0),
        _deal("c1", "close", "sell", net="-10.00", minutes=10),
    ]
    bal, ts = reconstruct_start_balance(Decimal("90.00"), deals)
    assert bal == Decimal("100.00")
    assert ts == T0


def test_performance_summary_separates_deposits_and_tracks_drawdown(tmp_path: Path) -> None:
    store = TradingStore(db_url(tmp_path / "t.db"))
    deals = [
        _deal("o1", "open", "buy", net="-0.50", commission="0.50", minutes=1),
        _deal("c1", "close", "sell", net="20.00", minutes=2),
        _deal("o2", "open", "sell", pos="p2", net="-0.50", commission="0.50", minutes=3),
        _deal("c2", "close", "buy", pos="p2", net="-30.00", minutes=4),
        _deal("dep", "balance", "buy", pos="", net="500.00", minutes=5),
    ]
    baseline = ensure_baseline(
        store, account_key="real:1:USD", current_balance=Decimal("1489.00"), deals=deals
    )
    assert baseline.balance == Decimal("1000.00")
    assert get_baseline(store, "real:1:USD") == baseline
    summary = build_performance_summary(
        account=_account("1489.00", "1494.00", "5.00"), deals=deals, baseline=baseline
    )
    assert summary["periodStartBalance"] == "1000.00"
    assert summary["deposits"] == "500.00"
    assert summary["withdrawals"] == "0.00"
    assert summary["realizedPnl"] == "-11.00"
    assert summary["commission"] == "1.00"
    # Growth = (realized + floating) / baseline, deposits excluded.
    assert summary["portfolioGrowthPct"] == "-0.60"
    # Peak 1019.50 (after +20 minus first commission) down to 989.00 = 30.50.
    assert summary["trueMaxDrawdown"] == "30.50"
    assert summary["equityCurve"][-1]["balance"] == "1489.00"
    assert summary["equityCurve"][-1]["equity"] == "1494.00"
    assert summary["cumulativeNetPnl"][-1]["cumulativeNetPnl"] == "-6.00"


def test_python_bot_actor_is_a_bot_close_and_bot_kpis_are_a_manual_subset() -> None:
    from app.ledger.origins import origin_matches_filter
    from app.ledger.pairing import origin_for_reason

    assert origin_for_reason("BOT_CLOSE") == "bot"
    assert origin_matches_filter("PYTHON_BOT", "bot")
    assert origin_matches_filter("PYTHON_BOT", "manual")
    assert not origin_matches_filter("MANUAL", "bot")
    assert not origin_matches_filter("AI_AUTOPILOT", "bot")
