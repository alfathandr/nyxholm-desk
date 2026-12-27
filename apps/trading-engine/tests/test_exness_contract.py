"""The engine against the shapes Exness documents: https://www.exness-api.com/openapi/trading.public.yaml"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.domain import InstrumentSpec, TickSnapshot
from app.exness.client import ExnessRealAdapter, ExnessRestClient
from app.exness.hmr import HmrPeriods, period_active, period_window
from app.exness.requote import is_requote_ack
from app.ledger.origins import ORIGIN_PYTHON_BOT
from app.ledger.pairing import pair_trades
from app.schemas.trading import TradingModifyOrderRequest, TradingOpenPositionRequest
from tests import fake_exness as fake
from tests.test_notifications import _make_real_test_runtime

EURUSD = InstrumentSpec(instrument="EURUSD", point_digits=5, contract_size=Decimal(100000))


def tick(spec: InstrumentSpec, account: fake.Account) -> TickSnapshot:
    now = datetime.now(UTC)
    bid, ask = account.quote(spec.instrument)
    return TickSnapshot(
        instrument=spec.instrument, bid=Decimal(bid), ask=Decimal(ask),
        point_digits=spec.point_digits, source_timestamp=now, observed_at=now, source="exness_ws",
    )  # fmt: skip


@pytest.fixture
def account(monkeypatch: pytest.MonkeyPatch) -> fake.Account:
    acc = fake.Account("10010001", "USD", 5000)
    monkeypatch.setitem(fake.ACCOUNTS, "10010001", acc)
    return acc


@pytest_asyncio.fixture
async def adapter(account: fake.Account) -> AsyncIterator[ExnessRealAdapter]:
    rest = ExnessRestClient(
        discovery_base_url="http://127.0.0.1:4600", api_key="kunci-10010001",
        private_key=Ed25519PrivateKey.generate(), account_id="10010001",
        transport=httpx.ASGITransport(app=fake.app),
    )  # fmt: skip
    await rest.discover_access_point()
    await rest.get_account_details()
    real = ExnessRealAdapter(rest)
    real.spec_provider = lambda canon: EURUSD if canon == "EURUSD" else None
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    account.streams.add(queue)

    async def events() -> None:
        while True:
            real.apply_ws_event(await queue.get())

    task = asyncio.create_task(events())
    yield real
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await rest.aclose()


async def buy(real: ExnessRealAdapter, acc: fake.Account, cid: str = "buka-0001") -> Any:
    spec = real.rest.instrument_spec
    req = TradingOpenPositionRequest(side="buy", volume="0.02", stopLoss="2000.00")
    return await real.open_position(req, tick(spec, acc), cid)


@pytest.mark.asyncio
async def test_open_position_learns_its_ids_from_the_transaction(
    adapter: ExnessRealAdapter, account: fake.Account
) -> None:
    ack = await buy(adapter, account)
    assert ack.status == "confirmed"
    assert ack.position_id in account.positions


@pytest.mark.asyncio
async def test_a_request_that_is_rejected_after_the_ack_is_reported(
    adapter: ExnessRealAdapter, account: fake.Account
) -> None:
    pid = (await buy(adapter, account)).position_id
    order = next(iter(account.orders))
    new_sl = TradingModifyOrderRequest(stopLoss="2100.00")
    calls = [
        lambda: buy(adapter, account, "tolak-0001"),
        lambda: adapter.close_position(pid, None, None, "tolak-0002"),
        lambda: adapter.modify_order(order, new_sl, "tolak-0003"),
        lambda: adapter.cancel_order(order, "tolak-0004"),
    ]
    for call in calls:
        account.refuse_next = (4003, "MARKET_SESSION_CLOSED")
        ack = await call()
        assert (ack.status, ack.message) == ("rejected", "MARKET_SESSION_CLOSED")
    assert pid in account.positions
    assert is_requote_ack({"status": "rejected", "error_code": 6000})


@pytest.mark.asyncio
async def test_history_is_newest_first_beyond_one_page(
    adapter: ExnessRealAdapter, account: fake.Account
) -> None:
    now = datetime.now(UTC)
    for i in range(450):
        at = (now - timedelta(minutes=460 - i)).isoformat().replace("+00:00", "Z")
        row = {"deal_id": str(i), "type": "balance", "create_time": at,
               "profit": {"amount": "1.00", "currency": "USD"}}  # fmt: skip
        account.deals.append({"event_time": at, "deal": row})
    first = await adapter.list_history(limit=100)
    assert [i.id for i in first.items[:3]] == ["449", "448", "447"]
    ids, cursor = [i.id for i in first.items], first.next_cursor
    while cursor:
        page = await adapter.list_history(limit=100, cursor=cursor)
        ids += [i.id for i in page.items]
        cursor = page.next_cursor
    assert ids == [str(i) for i in reversed(range(450))]

    await buy(adapter, account)
    adapter.invalidate_cache()
    assert (await adapter.list_history(limit=1)).items[0].kind == "open"


@pytest.mark.asyncio
async def test_the_reason_of_a_close_comes_from_its_order(
    adapter: ExnessRealAdapter, account: fake.Account
) -> None:
    kinds = []
    for reason in ("sl", "tp", "so", "undefined"):
        pid = (await buy(adapter, account, f"buka-{reason}-1")).position_id
        fake.finished(account, fake.close(account, pid, None, reason))
        adapter.invalidate_cache()
        kinds.append((await adapter.list_history(limit=5, kind="close")).items[0].kind)
    assert kinds == ["sl", "tp", "stop_out", "close"]


@pytest.mark.asyncio
async def test_a_stop_loss_order_takes_the_instrument_of_its_position(
    adapter: ExnessRealAdapter, account: fake.Account
) -> None:
    account.positions["7"] = {
        "position_id": "7", "instrument": "EURUSD", "direction": "buy", "volume": "0.10",
        "open_price": "1.08000", "state": "open", "create_time": "2026-05-01T00:00:00Z",
    }  # fmt: skip
    account.orders["8"] = {
        "order_id": "8", "order_type": "sltp", "position_id": "7", "state": "placed",
        "stop_loss_price": "1.07000", "create_time": "2026-05-01T00:00:00Z",
    }  # fmt: skip
    assert (await adapter.list_orders())[0].instrument == "EURUSD"
    await adapter.modify_order("8", TradingModifyOrderRequest(stopLoss="1.07512"), "ubah-0001")
    assert account.orders["8"]["stop_loss_price"] == "1.07512"


@pytest.mark.asyncio
async def test_positions_are_read_again_although_only_the_balance_keeps_coming(
    adapter: ExnessRealAdapter, account: fake.Account, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert await adapter.list_positions(None) == []
    account.positions["7"] = {
        "position_id": "7", "instrument": "XAUUSD", "direction": "buy", "volume": "0.10",
        "open_price": "2600.00", "state": "open", "create_time": "2026-05-01T00:00:00Z",
    }  # fmt: skip
    clock = [100000.0]
    monkeypatch.setattr("app.exness.client.time.monotonic", lambda: clock[0])
    adapter._snapshot_ts = adapter._snapshot_read_at = clock[0]
    for _ in range(20):
        clock[0] += 2
        adapter.apply_ws_event(
            {"event_type": "account_state_event", "payload": {"account_state": account.state()}}
        )
    assert len(await adapter.list_positions(None)) == 1


@pytest.mark.asyncio
async def test_history_window_follows_the_limits_of_the_account(adapter: ExnessRealAdapter) -> None:
    assert adapter.rest.history_window("getDealsHistory") < timedelta(days=7)
    adapter.rest.rate_limiter.configure_from_response(
        {
            "limits": {
                "rest": {
                    "methods": [
                        {
                            "api_operation_id": "getDealsHistory",
                            "rate_limit": {"limit": 10, "window_seconds": 60},
                            "limits": {"history_range_days": 3, "history_age_days": 30},
                        }
                    ]
                }
            }
        }
    )
    assert adapter.rest.history_window("getDealsHistory") == timedelta(days=3, minutes=-1)


@pytest.mark.asyncio
async def test_runtime_reads_a_filled_pending_order_and_its_stop_loss(tmp_path: Path) -> None:
    rt, captured = await _make_real_test_runtime(
        tmp_path,
        lambda r: httpx.Response(
            200,
            json={"account_state": {"balance": "4990.00", "equity": "4990.00", "used_margin": "0"}}
            if r.url.path.endswith("/snapshot")
            else {"items": []},
        ),
    )
    try:
        rt._real_positions_seeded = True
        rt.origins.register("order:55", ORIGIN_PYTHON_BOT)
        position = {
            "position_id": "77", "instrument": "XAUUSD", "direction": "buy", "volume": "0.10",
            "open_price": "2650.00", "state": "open", "swap": "0.00",
        }  # fmt: skip
        side = {"instrument": "XAUUSD", "volume": "0.10", "position_id": "77"}
        await rt._on_exness_event(
            {
                "event_type": "transaction_event",
                "status": "success",
                "payload": {
                    "orders": [{"order_id": "55", "order_type": "limit", "state": "filled"}],
                    "deals": [{**side, "deal_id": "1", "order_id": "55", "type": "open",
                               "direction": "buy", "price": "2650.00"}],
                    "positions": [position],
                },
            }
        )  # fmt: skip
        assert rt.origins.get_origin("77") == ORIGIN_PYTHON_BOT
        await rt.notifier.drain()
        [filled] = captured  # a filled pending order is a trigger: reported
        assert [filled[k] for k in ("event", "source", "positionId", "volume", "entryPrice")] == [
            "position_opened", "pending", "77", "0.10", "2650.00",
        ]  # fmt: skip
        captured.clear()

        await rt._on_exness_event(
            {
                "event_type": "transaction_event",
                "status": "success",
                "payload": {
                    "orders": [{"order_id": "56", "order_type": "sltp", "state": "filled",
                                "position_id": "77", "reason": "sl"}],
                    "deals": [{**side, "deal_id": "2", "order_id": "56", "type": "close",
                               "direction": "sell", "price": "2649.00", "commission": "0.00",
                               "profit": {"amount": "-10.00", "currency": "USD"}}],
                    "positions": [{**position, "volume": "0.00", "state": "closed"}],
                    "account_state": {"balance": "4990.00", "equity": "4990.00", "leverage": "500"},
                },
            }
        )  # fmt: skip
        await rt.notifier.drain()
        assert len(captured) == 1
        with rt.store.connect() as conn:
            rows = conn.execute("SELECT kind, status, price FROM trade_lifecycle").fetchall()
        traced = {tuple(row[k] for k in ("kind", "status", "price")) for row in rows}
        assert traced == {("order", "filled", None), ("position", "closed", "2649.00")}
        told = {k: captured[0].get(k) for k in (
            "side", "volume", "entryPrice", "exitPrice", "netPnl", "balance", "closeTrigger",
        )}  # fmt: skip
        assert told == {
            "side": "buy", "volume": "0.10", "entryPrice": "2650.00", "exitPrice": "2649.00",
            "netPnl": "-10.00", "balance": "4990.00", "closeTrigger": "sl",
        }  # fmt: skip
    finally:
        await rt.real.rest.aclose()


def test_hmr_periods_follow_the_clock() -> None:
    weekend = {
        "period_id": "1", "event_type": "periodic", "instruments": ["XAUUSDm"], "leverage": "200",
        "start_time": "Fri, 18:00:00", "end_time": "Mon, 01:00:00",
    }  # fmt: skip
    friday = datetime(2026, 5, 1, 18, 0, tzinfo=UTC)
    assert not period_active(weekend, friday - timedelta(seconds=1))
    assert period_active(weekend, friday)
    assert period_active(weekend, datetime(2026, 5, 4, 0, 59, tzinfo=UTC))
    assert not period_active(weekend, datetime(2026, 5, 4, 1, 0, tzinfo=UTC))

    hmr = HmrPeriods()
    hmr.apply({"event_type": "hmr_snapshot", "periods": [weekend]})
    assert hmr.active("XAUUSD", friday) and not hmr.active("BTCUSD", friday)
    news = {**weekend, "period_id": "2", "event_type": "regular", "instruments": ["BTCUSDm"],
            "start_time": "2026-05-01 17:00:00", "end_time": "2026-05-01 19:00:00"}  # fmt: skip
    hmr.apply(
        {"event_type": "hmr_update", "upserted_periods": [news], "removed_period_ids": ["1"]}
    )
    assert hmr.active("BTCUSD", friday) and not hmr.active("XAUUSD", friday)
    [period] = hmr.of("BTCUSD", friday)
    assert (period["startsAt"], period["endsAt"], period["leverage"]) == (
        "2026-05-01T17:00:00+00:00", "2026-05-01T19:00:00+00:00", "200"
    )  # fmt: skip
    assert hmr.of("BTCUSD", friday + timedelta(hours=1)) == []  # over
    # A weekly period: the one that runs, then the next one.
    start = friday.isoformat()
    monday = friday + timedelta(days=2, hours=7)
    for now, begin in (
        (friday - timedelta(days=2), start),
        (monday - timedelta(hours=1), start),
        (monday, "2026-05-08T18:00:00+00:00"),
    ):
        assert period_window(weekend, now)[0].isoformat() == begin
    assert period_window(weekend, friday)[1].isoformat() == "2026-05-04T01:00:00+00:00"


def test_a_swap_booked_as_its_own_deal_belongs_to_the_trade() -> None:
    now = datetime.now(UTC)
    row = {"position_id": "1", "instrument": "XAUUSD", "volume": "0.10", "timestamp": now}
    trade = pair_trades(
        [
            {**row, "kind": "open", "side": "buy", "entry_price": "2650.00", "net_pnl": "-0.35"},
            {**row, "kind": "swap_fee", "net_pnl": "-1.25"},
            {**row, "kind": "close", "side": "sell", "exit_price": "2651.00", "net_pnl": "10.00"},
        ]
    )["1"]
    assert (trade.net_pnl, trade.swap) == (Decimal("8.40"), Decimal("-1.25"))
