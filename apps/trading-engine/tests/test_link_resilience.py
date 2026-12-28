"""A slow bot or database must not hold up prices, and a quiet socket still beats."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.domain import TickSnapshot
from app.market_data.gateway import PENDING_TICKS, MarketDataGateway


def _tick(bid: str) -> TickSnapshot:
    at = datetime.now(UTC)
    return TickSnapshot(
        instrument="XAUUSD",
        bid=Decimal(bid),
        ask=Decimal(bid) + Decimal("0.20"),
        point_digits=2,
        source_timestamp=at,
        observed_at=at,
        source="exness_ws",
    )


@pytest.fixture(autouse=True)
def live_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.market_data.gateway.LISTENER_WAIT_SECONDS", 0.05)


async def test_a_slow_listener_does_not_hold_up_the_next_price() -> None:
    md = MarketDataGateway("XAUUSD")
    queue = md.subscribe_queue()
    seen: list[str] = []
    release = asyncio.Event()

    async def slow(tick: TickSnapshot) -> None:
        await release.wait()
        seen.append(str(tick.bid))

    md.add_listener(slow)
    loop = asyncio.get_running_loop()
    started = loop.time()
    for bid in ("1", "2", "3"):
        await md.publish_tick(_tick(bid))
    assert loop.time() - started < 0.5
    assert queue.qsize() == 3 and seen == []
    release.set()
    await asyncio.sleep(0.01)
    assert seen == ["1", "2", "3"]  # nothing skipped, in order


async def test_a_stuck_listener_keeps_only_recent_prices_and_stops_on_close() -> None:
    md = MarketDataGateway("XAUUSD")

    async def stuck(_tick: TickSnapshot) -> None:
        await asyncio.Event().wait()

    md.add_listener(stuck)
    for i in range(PENDING_TICKS + 10):
        await md.publish_tick(_tick(str(i + 1)))
    assert len(md._pending) == PENDING_TICKS  # noqa: SLF001
    await md.close()


async def test_a_failing_listener_does_not_stop_the_others() -> None:
    md = MarketDataGateway("XAUUSD")
    seen: list[str] = []

    async def broken(_tick: TickSnapshot) -> None:
        raise RuntimeError("x")

    async def fine(tick: TickSnapshot) -> None:
        seen.append(str(tick.bid))

    md.add_listener(broken)
    md.add_listener(fine)
    await md.publish_tick(_tick("5"))
    assert seen == ["5"]
