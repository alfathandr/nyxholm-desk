"""Unit tests for Exness-Mirrored Demo Simulator: formulas, SL/TP, Stop-Out, concurrency."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from app.domain import TickSnapshot, TradingAdapter
from app.ledger.reconciler import reconcile_demo_ledger
from app.ledger.store import OptimisticConcurrencyError, TradingStore
from app.market_data.gateway import MarketDataGateway
from app.schemas.trading import (
    TradingCandle,
    TradingCandlesResponse,
    TradingDemoProfileUpdate,
    TradingModifyOrderRequest,
    TradingOpenPositionRequest,
    TradingPlaceOrderRequest,
)
from app.simulator.engine import DemoSimulatorAdapter


def _tick(bid: str, ask: str, *, digits: int = 2) -> TickSnapshot:
    now = datetime.now(UTC)
    return TickSnapshot(
        instrument="XAUUSD",
        bid=Decimal(bid),
        ask=Decimal(ask),
        point_digits=digits,
        source_timestamp=now,
        observed_at=now,
        source="exness_ws",
    )


def _make_sim(tmp_path: Path) -> tuple[TradingStore, MarketDataGateway, DemoSimulatorAdapter]:
    store = TradingStore(tmp_path / "trading.db", audit_jsonl_path=tmp_path / "audit.jsonl")
    md = MarketDataGateway("XAUUSD")
    sim = DemoSimulatorAdapter(store, md)
    assert isinstance(sim, TradingAdapter)
    return store, md, sim


@pytest.mark.asyncio
async def test_exness_formulas_pnl_margin_hedged_and_raw_spread_commission(
    tmp_path: Path,
) -> None:
    store, _, sim = _make_sim(tmp_path)

    # Configure Raw Spread profile ($1000, leverage 1:500, $3.50/lot/side, swap_free=False)
    profile = sim.update_profile(
        TradingDemoProfileUpdate(
            initialBalance="1000.00",
            accountType="raw_spread",
            leverage=500,
            swapFree=False,
        )
    )
    assert profile.commission_per_lot_side == "3.50"
    assert profile.margin_call_level_pct == "30.00"
    assert profile.stop_out_level_pct == "0.00"

    # Open 0.10 lot BUY at Ask = 2500.20 (Bid = 2500.00)
    t0 = _tick("2500.00", "2500.20")
    ack = await sim.open_position(
        TradingOpenPositionRequest(
            side="buy", volume="0.10", stopLoss="2480.00", takeProfit="2530.00"
        ),
        t0,
        client_request_id="c1",
    )
    assert ack.status == "confirmed"

    # Open commission = 0.10 * 3.50 = $0.35 -> balance = 999.65
    # Used margin = 0.10 * 100 * 2500.20 / 500 = $50.004 -> $50.00
    # Floating PnL at t1 (Bid=2505.20, Ask=2505.40) = 0.10 * (2505.20 - 2500.20) * 100 = +$50.00
    t1 = _tick("2505.20", "2505.40")
    acct = await sim.get_account(t1)
    assert acct.balance == "999.65"
    assert acct.floating_pnl == "50.00"
    assert acct.equity == "1049.65"
    assert acct.used_margin == "50.00"
    assert acct.free_margin == "999.65"
    assert acct.margin_level_pct == "2099.30"

    # Open equal opposite 0.10 lot SELL -> Exness hedged margin rule = 0.00 used margin!
    await sim.open_position(
        TradingOpenPositionRequest(side="sell", volume="0.10", stopLoss="2525.00"),
        t1,
        client_request_id="c2",
    )
    acct_hedged = await sim.get_account(t1)
    assert acct_hedged.used_margin == "0.00"
    assert acct_hedged.margin_level_pct is None

    # Apply daily swap (swap_free=False): buy=-18.50*0.10=-1.85, sell=+4.20*0.10=+0.42 -> net -1.43
    swap_total = sim.apply_daily_swap(triple_swap_day=False)
    assert swap_total == Decimal("-1.43")

    # Independent Decimal reconciler must match stored balance & equity to the exact cent
    report = reconcile_demo_ledger(store, t1)
    assert report.ok is True
    assert report.discrepancies == []


@pytest.mark.asyncio
async def test_sl_tp_triggers_strictly_bid_for_buy_and_ask_for_sell(tmp_path: Path) -> None:
    store, _, sim = _make_sim(tmp_path)

    # Open BUY at Ask=2600.50 with SL=2595.00, TP=2610.00
    buy_ack = await sim.open_position(
        TradingOpenPositionRequest(
            side="buy", volume="0.10", stopLoss="2595.00", takeProfit="2610.00"
        ),
        _tick("2600.00", "2600.50"),
        client_request_id="buy-1",
    )

    # Ask hits 2610.20 while Bid is still 2609.80 -> BUY TP MUST NOT trigger yet!
    ev_no_trigger = await sim.on_tick(_tick("2609.80", "2610.20"))
    assert ev_no_trigger == []
    assert len(await sim.list_positions(_tick("2609.80", "2610.20"))) == 1

    # Bid hits 2610.00 -> BUY TP triggers at Bid!
    ev_tp = await sim.on_tick(_tick("2610.00", "2610.40"))
    assert len(ev_tp) == 1
    assert ev_tp[0]["event"] == "tp_triggered"
    assert ev_tp[0]["positionId"] == buy_ack.position_id
    assert len(await sim.list_positions(_tick("2610.00", "2610.40"))) == 0

    # Open SELL at Bid=2610.00 with SL=2615.00, TP=2600.00
    sell_ack = await sim.open_position(
        TradingOpenPositionRequest(
            side="sell", volume="0.10", stopLoss="2615.00", takeProfit="2600.00"
        ),
        _tick("2610.00", "2610.40"),
        client_request_id="sell-1",
    )

    # Bid drops to 2599.80 while Ask is still 2600.20 -> SELL TP MUST NOT trigger yet!
    assert await sim.on_tick(_tick("2599.80", "2600.20")) == []
    # Ask rises to 2615.00 (while Bid is 2614.60) -> SELL SL MUST trigger on Ask!
    ev_sl = await sim.on_tick(_tick("2614.60", "2615.00"))
    assert len(ev_sl) == 1
    assert ev_sl[0]["event"] == "sl_triggered"
    assert ev_sl[0]["positionId"] == sell_ack.position_id

    assert reconcile_demo_ledger(store, _tick("2614.60", "2615.00")).ok is True


@pytest.mark.asyncio
async def test_stop_out_liquidates_worst_position_first_and_optimistic_concurrency(
    tmp_path: Path,
) -> None:
    store, _, sim = _make_sim(tmp_path)

    # Start with $100 balance, 1:1000 leverage, Standard (Stop-Out 0%)
    sim.reset_demo()
    sim.update_profile(
        TradingDemoProfileUpdate(
            initialBalance="100.00",
            accountType="standard",
            leverage=1000,
            swapFree=True,
            stopOutLevelPct="0.00",
        )
    )
    sim.reset_demo()

    # Open 2 BUY positions: small 0.05 lot + larger 0.15 lot at Ask=2500.00
    t_open = _tick("2499.80", "2500.00")
    pos_small = await sim.open_position(
        TradingOpenPositionRequest(side="buy", volume="0.05", stopLoss="2400.00"),
        t_open,
        client_request_id="so-1",
    )
    pos_big = await sim.open_position(
        TradingOpenPositionRequest(side="buy", volume="0.15", stopLoss="2400.00"),
        t_open,
        client_request_id="so-2",
    )

    # Optimistic concurrency check: stale revision must raise OptimisticConcurrencyError
    with pytest.raises(OptimisticConcurrencyError):
        await sim.close_position(
            pos_small.position_id or "",
            volume=None,
            quote=t_open,
            client_request_id="stale-close",
            expected_revision=0,
        )

    # Price drops $5.50 -> combined floating PnL = -$110 -> equity = -$10 <= 0%
    # Worst-loss position (pos_big, -$82.50) must be liquidated first!
    t_crash = _tick("2494.50", "2494.70")
    events = await sim.on_tick(t_crash)
    stop_outs = [e for e in events if e["event"] == "stop_out"]
    assert len(stop_outs) >= 1
    assert stop_outs[0]["positionId"] == pos_big.position_id

    # After liquidating pos_big (-$82.50 -> balance $17.50), remaining pos_small floating is -$27.50
    # -> equity still -$10 <= 0%, so pos_small is liquidated next in the same tick!
    assert len(stop_outs) == 2
    assert stop_outs[1]["positionId"] == pos_small.position_id
    assert len(await sim.list_positions(t_crash)) == 0
    assert reconcile_demo_ledger(store, t_crash).ok is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("side", "price", "stop_loss", "bid", "ask"),
    [
        ("buy", "2600.00", "2599.00", "2598.90", "2599.10"),
        ("sell", "2604.00", "2605.00", "2604.90", "2605.10"),
    ],
)
async def test_pending_fill_rejects_stop_loss_crossed_by_closing_quote(
    tmp_path: Path, side: str, price: str, stop_loss: str, bid: str, ask: str
) -> None:
    _, _, sim = _make_sim(tmp_path)
    ack = await sim.place_order(
        TradingPlaceOrderRequest(
            orderType="limit", side=side, volume="0.01", price=price, stopLoss=stop_loss
        ),
        _tick("2602.00", "2602.20"),
        client_request_id="crossed-stop",
    )
    tick = _tick(bid, ask)
    events = await sim.on_tick(tick)
    assert [(ev["event"], ev["orderId"], ev["reason"]) for ev in events] == [
        ("pending_rejected", ack.order_id, "INVALID_STOP_LOSS_ON_FILL")
    ]
    assert await sim.list_positions(tick) == []
    assert (await sim.list_history()).items == []


@pytest.mark.asyncio
async def test_pending_order_fill_sltp_modify_and_partial_close(tmp_path: Path) -> None:
    store, _, sim = _make_sim(tmp_path)

    # Place Buy Limit at 2620.00
    t0 = _tick("2625.00", "2625.20")
    ord_ack = await sim.place_order(
        TradingPlaceOrderRequest(
            orderType="limit",
            side="buy",
            volume="0.10",
            price="2620.00",
            stopLoss="2610.00",
            takeProfit="2640.00",
        ),
        t0,
        client_request_id="pend-1",
    )
    assert len(await sim.list_orders()) == 1

    # Modify pending order price to 2621.00
    await sim.modify_order(
        ord_ack.order_id or "",
        TradingModifyOrderRequest(price="2621.00"),
        client_request_id="mod-1",
    )

    # Tick reaches Ask=2620.90 -> pending Buy Limit fills!
    events = await sim.on_tick(_tick("2620.70", "2620.90"))
    assert any(e["event"] == "pending_filled" for e in events)
    positions = await sim.list_positions(_tick("2625.00", "2625.20"))
    assert len(positions) == 1
    pos = positions[0]

    # Partial close 0.04 lot at Bid=2625.90 -> remaining 0.06 lot
    await sim.close_position(
        pos.id,
        volume=Decimal("0.04"),
        quote=_tick("2625.90", "2626.10"),
        client_request_id="pclose-1",
    )
    after = await sim.list_positions(_tick("2625.90", "2626.10"))
    assert len(after) == 1
    assert after[0].volume == "0.06"
    assert reconcile_demo_ledger(store, _tick("2625.90", "2626.10")).ok is True


@pytest.mark.asyncio
async def test_update_profile_syncs_balance_when_no_open_positions(tmp_path: Path) -> None:
    _, _, sim = _make_sim(tmp_path)

    # Initial default balance is $20.00 at 1:2000 ($20 micro-account default)
    acct0 = await sim.get_account(None)
    assert acct0.balance == "20.00"
    assert acct0.leverage == 2000

    # Changing initialBalance to $50.00 with 0 open positions updates active balance immediately
    sim.update_profile(
        TradingDemoProfileUpdate(
            initialBalance="50.00",
            accountType="standard",
            leverage=2000,
            swapFree=True,
        )
    )
    acct1 = await sim.get_account(None)
    assert acct1.balance == "50.00"
    assert acct1.equity == "50.00"


@pytest.mark.asyncio
async def test_100pct_hedged_stop_out_and_negative_balance_protection(tmp_path: Path) -> None:
    store, _, sim = _make_sim(tmp_path)
    sim.update_profile(
        TradingDemoProfileUpdate(
            initialBalance="15.00",
            accountType="standard",
            leverage=2000,
            swapFree=False,
            stopOutLevelPct="0.00",
        )
    )
    sim.reset_demo()

    # Open equal opposite 0.10 BUY & 0.10 SELL -> 100% hedged (used_margin=0, margin_level=None)
    t0 = _tick("2500.00", "2500.20")
    await sim.open_position(
        TradingOpenPositionRequest(side="buy", volume="0.10", stopLoss="2400.00"),
        t0,
        client_request_id="h-buy",
    )
    await sim.open_position(
        TradingOpenPositionRequest(side="sell", volume="0.10", stopLoss="2600.00"),
        t0,
        client_request_id="h-sell",
    )
    hedged_acct = await sim.get_account(t0)
    assert hedged_acct.used_margin == "0.00"
    assert hedged_acct.margin_level_pct is None

    # Spread spike ($3.00 -> -$30.00 combined floating vs $15 balance -> equity -$15 <= 0)
    # Must liquidate hedged book instead of staying paralyzed, and NBP clamps balance to $0.00!
    t_spread_crash = _tick("2498.50", "2501.50")
    events = await sim.on_tick(t_spread_crash)
    stop_outs = [e for e in events if e["event"] == "stop_out"]
    assert len(stop_outs) == 2
    assert len(await sim.list_positions(t_spread_crash)) == 0

    acct_after = await sim.get_account(t_spread_crash)
    assert acct_after.balance == "0.00"
    assert acct_after.equity == "0.00"
    assert reconcile_demo_ledger(store, t_spread_crash).ok is True


@pytest.mark.asyncio
async def test_demo_candles_volume_updates_live_and_sltp_cancels_prior_and_reset_clears_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, md, sim = _make_sim(tmp_path)
    sim.update_profile(
        TradingDemoProfileUpdate(
            initialBalance="100.00",
            accountType="standard",
            leverage=2000,
            swapFree=True,
        )
    )
    sim.reset_demo()

    # 1. get_candles must grow live bar.volume above smaller historical volume rather than freezing
    bucket_cur = 1764205200

    async def fake_hist(
        timeframe: str,
        count: int,
        start: datetime | None,
        end: datetime | None,
    ) -> TradingCandlesResponse:
        return TradingCandlesResponse(
            instrument="XAUUSD",
            timeframe="M15",
            source="exness_rest",
            items=[
                TradingCandle(
                    time=bucket_cur,
                    open="2650.00",
                    high="2651.00",
                    low="2649.50",
                    close="2650.50",
                    volume="1",
                )
            ],
        )

    sim.set_historical_candles_provider(fake_hist)
    for step in range(2):
        await md.publish_tick(
            TickSnapshot(
                instrument="XAUUSD",
                bid=Decimal("2650.50") + Decimal(step) * Decimal("0.10"),
                ask=Decimal("2650.70") + Decimal(step) * Decimal("0.10"),
                point_digits=2,
                source_timestamp=datetime.fromtimestamp(bucket_cur + 30 + step * 10, tz=UTC),
                observed_at=datetime.now(UTC),
                source="exness_ws",
            )
        )
    c1 = await sim.get_candles("M15", count=10)
    assert c1.items[-1].volume == "2"

    # 2. place_order(order_type="sltp") cancels prior active 'sltp' orders on same position
    t_open = _tick("2650.00", "2650.20")
    pos_ack = await sim.open_position(
        TradingOpenPositionRequest(side="buy", volume="0.01", stopLoss="2645.00"),
        t_open,
        client_request_id="sltp-open",
    )
    assert pos_ack.position_id is not None
    old_sltp_id = pos_ack.order_id
    assert old_sltp_id is not None

    new_sltp_ack = await sim.place_order(
        TradingPlaceOrderRequest(
            orderType="sltp",
            positionId=pos_ack.position_id,
            stopLoss="2646.00",
            takeProfit="2660.00",
        ),
        t_open,
        client_request_id="sltp-replace",
    )
    active_orders = await sim.list_orders()
    active_sltp = [o for o in active_orders if o.order_type == "sltp"]
    assert len(active_sltp) == 1
    assert active_sltp[0].id == new_sltp_ack.order_id
    with store.connect() as conn:
        old_row = conn.execute(
            "SELECT state FROM demo_orders WHERE id = ?", (old_sltp_id,)
        ).fetchone()
        assert old_row is not None and old_row["state"] == "cancelled"

    # 3. WIB day rollover in get_account and on_tick: 16:59 UTC = 23:59 WIB, +2 min = 00:01 WIB
    day1 = datetime(2026, 5, 1, 16, 59, 0, tzinfo=UTC)
    day2 = day1 + timedelta(minutes=2)
    monkeypatch.setattr("app.simulator.engine.utc_now", lambda: day1)
    sim.reset_demo()
    t_day1 = TickSnapshot(
        instrument="XAUUSD",
        bid=Decimal("2650.00"),
        ask=Decimal("2650.20"),
        point_digits=2,
        source_timestamp=day1,
        observed_at=day1,
        source="exness_ws",
    )
    await sim.open_position(
        TradingOpenPositionRequest(side="buy", volume="0.01", stopLoss="2645.00"),
        t_day1,
        client_request_id="day1-open",
    )
    t_loss = TickSnapshot(
        instrument="XAUUSD",
        bid=Decimal("2648.00"),
        ask=Decimal("2648.20"),
        point_digits=2,
        source_timestamp=day1,
        observed_at=day1,
        source="exness_ws",
    )
    acct_day1 = await sim.get_account(t_loss)
    assert Decimal(acct_day1.daily_drawdown_pct) > Decimal("0")

    monkeypatch.setattr("app.simulator.engine.utc_now", lambda: day2)
    acct_day2 = await sim.get_account(t_loss)
    assert acct_day2.daily_drawdown_pct == "0.00"
    assert store.get_demo_profile_row()["day_start_date"] == "2026-05-02"

    day3 = day2 + timedelta(days=1)
    monkeypatch.setattr("app.simulator.engine.utc_now", lambda: day3)
    await sim.on_tick(t_loss)
    assert store.get_demo_profile_row()["day_start_date"] == "2026-05-03"

    # 4. reset_demo deletes trade_journal rows for mode='demo_sim' without touching 'real'
    store.record_trade_journal_entry(
        {
            "id": "demo_sim:d1",
            "mode": "demo_sim",
            "side": "buy",
            "volume": "0.01",
            "pnlUsd": 1.25,
            "closedAt": day3.isoformat(),
        }
    )
    store.record_trade_journal_entry(
        {
            "id": "real:r1",
            "mode": "real",
            "side": "sell",
            "volume": "0.01",
            "pnlUsd": 2.00,
            "closedAt": day3.isoformat(),
        }
    )
    assert len(store.list_trade_journal("demo_sim")) == 1
    sim.reset_demo()
    assert store.list_trade_journal("demo_sim") == []
    assert len(store.list_trade_journal("real")) == 1


@pytest.mark.asyncio
async def test_idr_profile_converts_account_money_and_preserves_usd_quotes(tmp_path: Path) -> None:
    store, _, sim = _make_sim(tmp_path)
    update = TradingDemoProfileUpdate(
        initialBalance="320001.00",
        accountType="standard",
        currency="IDR",
        accountUnitsPerUsd="16000",
        leverage=2000,
        swapFree=True,
    )
    profile = sim.update_profile(update)
    assert profile.initial_balance == "320001.00"
    assert TradingStore(tmp_path / "trading.db").get_demo_profile().currency == "IDR"
    await sim.open_position(
        TradingOpenPositionRequest(side="buy", volume="0.01", stopLoss="2490.00"),
        _tick("2500.00", "2500.20"),
        client_request_id="idr-open",
    )
    quote = _tick("2500.70", "2500.90")
    account = await sim.get_account(quote)
    (position,) = await sim.list_positions(quote)
    assert account.currency == "IDR"
    assert account.balance == "320001.00"
    assert account.floating_pnl == "8000.00"
    assert account.used_margin == "20001.60"
    assert position.open_price == "2500.20"
    assert position.current_price == "2500.70"
    assert position.floating_pnl == "8000.00"

    await sim.close_position(position.id, volume=None, quote=quote, client_request_id="idr-close")
    assert (await sim.list_history()).items[0].net_pnl == "8000.00"
    assert reconcile_demo_ledger(store).ok
    assert (await sim.get_account(None)).balance == "328001.00"


@pytest.mark.asyncio
async def test_standard_cent_preserves_fractional_usd_and_blocks_contract_revaluation(
    tmp_path: Path,
) -> None:
    _, _, sim = _make_sim(tmp_path)
    update = TradingDemoProfileUpdate(
        initialBalance="2000.00",
        accountType="standard_cent",
        currency="USC",
        leverage=2000,
        swapFree=True,
    )
    assert sim.update_profile(update).contract_size == "1"
    opened = await sim.open_position(
        TradingOpenPositionRequest(side="buy", volume="0.01", stopLoss="2490.00"),
        _tick("2500.00", "2500.20"),
        client_request_id="cent-open",
    )
    quote = _tick("2500.70", "2500.90")
    account = await sim.get_account(quote)
    assert account.floating_pnl == "0.50"
    assert account.used_margin == "1.25"

    with pytest.raises(ValueError, match="switching between standard and cent lots"):
        sim.update_profile(
            update.model_copy(
                update={"account_type": "standard", "currency": "USD", "initial_balance": "20.00"}
            )
        )
    await sim.close_position(
        opened.position_id, volume=None, quote=quote, client_request_id="cent-close"
    )
    assert (await sim.get_account(None)).balance == "2000.50"


@pytest.mark.asyncio
async def test_demo_get_candles_preserves_higher_rest_volume_and_grows_live_volume(
    tmp_path: Path,
) -> None:
    from app.schemas.trading import TradingCandle, TradingCandlesResponse

    _, md, sim = _make_sim(tmp_path)
    t1 = datetime(2026, 6, 1, 10, 0, 10, tzinfo=UTC)
    t2 = datetime(2026, 6, 1, 10, 5, 10, tzinfo=UTC)
    # Seed 2 WS ticks in bucket 10:00 (volume=2) and 5 WS ticks in bucket 10:05 (volume=5)
    for i in range(2):
        await md.publish_tick(
            TickSnapshot(
                instrument="XAUUSD",
                bid=Decimal("3650.00") + Decimal(i) * Decimal("0.10"),
                ask=Decimal("3650.20") + Decimal(i) * Decimal("0.10"),
                point_digits=2,
                source_timestamp=t1,
                observed_at=t1,
                source="exness_ws",
            )
        )
    for i in range(5):
        await md.publish_tick(
            TickSnapshot(
                instrument="XAUUSD",
                bid=Decimal("3652.00") + Decimal(i) * Decimal("0.10"),
                ask=Decimal("3652.20") + Decimal(i) * Decimal("0.10"),
                point_digits=2,
                source_timestamp=t2,
                observed_at=t2,
                source="exness_ws",
            )
        )

    b1 = (int(t1.timestamp()) // 300) * 300
    b2 = (int(t2.timestamp()) // 300) * 300

    async def fake_hist(tf, count, start, end):  # type: ignore[no-untyped-def]
        return TradingCandlesResponse(
            instrument="XAUUSD",
            timeframe=tf,
            source="exness_rest",
            items=[
                TradingCandle(
                    time=b1, open="3649.50", high="3651.00", low="3649.00", close="3650.10",
                    volume="1500",
                ),
                TradingCandle(
                    time=b2, open="3652.00", high="3652.10", low="3651.90", close="3652.00",
                    volume="2",
                ),
            ],
        )

    sim.set_historical_candles_provider(fake_hist)
    res = await sim.get_candles("M5", count=10)
    by_t = {c.time: c for c in res.items}
    # REST full broker volume (1500) must NOT be downgraded to throttled WS count (2)
    assert by_t[b1].volume == "1500"
    # Live forming bar (5 WS ticks > 2 cached REST ticks) must grow to 5
    assert by_t[b2].volume == "5"

