"""The candles the engine builds from every tick and sends along with the price."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.domain import TickSnapshot
from app.market_data.gateway import MarketDataGateway

START = datetime(2026, 1, 7, 8, 0, tzinfo=UTC)


def _tick(second: int, bid: str, instrument: str = "XAUUSD") -> TickSnapshot:
    at = START + timedelta(seconds=second)
    return TickSnapshot(
        instrument=instrument,
        bid=Decimal(bid),
        ask=Decimal(bid) + Decimal("0.20"),
        point_digits=2,
        source_timestamp=at,
        observed_at=at,
        source="exness_ws",
    )


def _m1(md: MarketDataGateway, instrument: str = "XAUUSD") -> list[list[float]]:
    return md.live_bars(instrument)["M1"]


async def test_every_tick_counts_and_the_closed_candle_stays() -> None:
    md = MarketDataGateway("XAUUSD")
    for second, bid in ((1, "10"), (2, "15"), (3, "8"), (4, "11")):
        await md.publish_tick(_tick(second, bid))
    t = int(START.timestamp())
    assert _m1(md) == [[t, 10.0, 15.0, 8.0, 11.0]]
    await md.publish_tick(_tick(61, "12"))
    await md.publish_tick(_tick(59, "16"))  # arrives late: widens the old candle only
    assert _m1(md) == [[t, 10.0, 16.0, 8.0, 11.0], [t + 60, 12.0, 12.0, 12.0, 12.0]]
    await md.publish_tick(_tick(121, "13"))
    assert [b[0] for b in _m1(md)] == [t + 60, t + 120]


def test_streamed_instruments_have_their_own_candles_until_the_account_changes() -> None:
    md = MarketDataGateway("XAUUSD")
    md.publish_extra_tick(_tick(1, "90000", "BTCUSD"))
    assert _m1(md, "BTCUSD")[0][1] == 90000.0
    assert md.live_bars("XAUUSD") == {}
    md.reset("BTCUSD", 2)  # switching the chart keeps what was already seen
    assert _m1(md, "BTCUSD")
    epoch = md.live_epoch
    md.clear_live()
    assert md.live_bars("BTCUSD") == {} and md.live_epoch > epoch
