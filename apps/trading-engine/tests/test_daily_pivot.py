from datetime import UTC, datetime, timedelta

from app.bot.quant import compute_fibonacci_pivots
from app.schemas.trading import TradingCandle


def test_daily_fibonacci_pivot_uses_previous_completed_trading_day():
    friday = datetime(2026, 11, 27, tzinfo=UTC)
    sunday = friday + timedelta(days=2)

    def bar(at: datetime, high: str, low: str, close: str) -> TradingCandle:
        return TradingCandle(time=int(at.timestamp()), open=close, high=high, low=low, close=close)

    earlier = bar(friday - timedelta(hours=1), "3800", "3300", "3700")
    last = bar(friday + timedelta(hours=21), "3590", "3510", "3550")
    friday_high_low = bar(friday + timedelta(hours=4), "3600", "3500", "3540")
    sunday_live = bar(sunday + timedelta(hours=23), "4000", "3400", "3800")

    pivot = compute_fibonacci_pivots(
        [sunday_live, earlier, last, friday_high_low], now=sunday + timedelta(hours=23, minutes=30)
    )
    assert pivot is not None
    assert pivot.model_dump(by_alias=True) == {
        "sourceDay": "2026-11-27",
        "p": "3550.00",
        "r1": "3588.20",
        "r2": "3611.80",
        "r3": "3650.00",
        "s1": "3511.80",
        "s2": "3488.20",
        "s3": "3450.00",
    }
    assert compute_fibonacci_pivots([last, friday_high_low], now=sunday) is None
    assert compute_fibonacci_pivots([sunday_live], now=sunday) is None
