"""Trading-day helpers anchored to Western Indonesia Time (WIB, UTC+7).

Every daily figure (realized PnL today, daily loss cap, day-start baseline, daily breakdown)
uses the same WIB midnight cutoff so the header KPI and the Daily Breakdown agree.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

WIB = ZoneInfo("Asia/Jakarta")


def _as_aware_utc(ts: datetime) -> datetime:
    return ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts.astimezone(UTC)


def parse_ts(raw: str | datetime | None) -> datetime | None:
    """Parse an ISO timestamp (naive means UTC) into an aware UTC datetime."""
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return _as_aware_utc(raw)
    text = str(raw).strip()
    if not text:
        return None
    try:
        return _as_aware_utc(datetime.fromisoformat(text.replace("Z", "+00:00")))
    except ValueError:
        return None


def wib_now(now: datetime | None = None) -> datetime:
    return _as_aware_utc(now or datetime.now(UTC)).astimezone(WIB)


def wib_date(ts: datetime | str | None = None) -> date:
    """Calendar date in WIB for `ts` (defaults to now)."""
    parsed = parse_ts(ts) if ts is not None else datetime.now(UTC)
    return (parsed or datetime.now(UTC)).astimezone(WIB).date()


def wib_date_str(ts: datetime | str | None = None) -> str:
    return wib_date(ts).isoformat()


def wib_day_bounds_utc(day: date | str) -> tuple[datetime, datetime]:
    """[start, end) of a WIB calendar day, expressed in UTC."""
    d = date.fromisoformat(day) if isinstance(day, str) else day
    start = datetime(d.year, d.month, d.day, tzinfo=WIB).astimezone(UTC)
    return start, start + timedelta(days=1)


def wib_day_start(now: datetime | None = None) -> datetime:
    """UTC instant of the most recent WIB midnight at or before `now`."""
    return wib_day_bounds_utc(wib_date(now or datetime.now(UTC)))[0]


def wib_hour_label(utc_start_hour: int, utc_end_hour: int) -> str:
    """Format a UTC hour window as WIB clock hours, e.g. (8, 13) -> '15:00-20:00 WIB'."""
    s = (utc_start_hour + 7) % 24
    e = (utc_end_hour + 7) % 24
    return f"{s:02d}:00-{e:02d}:00 WIB"


_NEW_YORK = ZoneInfo("America/New_York")
_LONDON = ZoneInfo("Europe/London")


def wib_session_opens(day: date | str) -> tuple[tuple[str, int], ...]:
    """WIB clock hours of the Asia, London and New York opens on WIB calendar ``day`` (DST-aware).

    London opens 08:00 Europe/London (14:00 WIB in BST, 15:00 WIB in GMT); New York opens
    08:00 America/New_York (19:00 WIB in EDT, 20:00 WIB in EST); Asia follows the broker
    server-day shift, 19:00 New York time the evening before (06:00 WIB in EDT, 07:00 in EST).
    """
    d = date.fromisoformat(day) if isinstance(day, str) else day

    def at(zone: ZoneInfo, local_day: date, hour: int) -> int:
        local = datetime(local_day.year, local_day.month, local_day.day, hour, tzinfo=zone)
        return local.astimezone(WIB).hour

    return (
        ("asia", at(_NEW_YORK, d - timedelta(days=1), 19)),
        ("london", at(_LONDON, d, 8)),
        ("newyork", at(_NEW_YORK, d, 8)),
    )
