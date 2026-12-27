"""Exness Higher Margin Requirement periods (docs: ``hmr_snapshot`` and ``hmr_update``)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from app.instruments import normalize_instrument

logger = logging.getLogger("nyxholm.exness.hmr")

_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def _in_week(text: str) -> timedelta:
    """``Mon, 13:00:00`` as time since Monday 00:00 UTC."""
    day, _, clock = text.partition(",")
    t = datetime.strptime(clock.strip(), "%H:%M:%S")  # noqa: DTZ007 - only the clock is used
    return timedelta(
        days=_DAYS.index(day.strip()[:3].lower()), hours=t.hour, minutes=t.minute, seconds=t.second
    )


def _parse_utc(text: str) -> datetime:
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def period_active(period: dict[str, Any], now: datetime) -> bool:
    start, end = str(period.get("start_time") or ""), str(period.get("end_time") or "")
    if period.get("event_type") != "periodic":
        begin, until = _parse_utc(start), _parse_utc(end)
        return begin <= now < until
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    monday = midnight - timedelta(days=now.weekday())
    at, first, last = now - monday, _in_week(start), _in_week(end)
    # A period may run over the end of the week, from Friday to Monday.
    return first <= at < last if first <= last else at >= first or at < last


def period_window(period: dict[str, Any], now: datetime) -> tuple[datetime, datetime]:
    """When the period starts and ends: the one that runs at ``now``, else the next one."""
    start, end = str(period.get("start_time") or ""), str(period.get("end_time") or "")
    if period.get("event_type") != "periodic":
        begin, until = _parse_utc(start), _parse_utc(end)
        return begin, until
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    first, last = _in_week(start), _in_week(end)
    length = last - first if first <= last else last - first + timedelta(days=7)
    begin = midnight - timedelta(days=now.weekday() + 7) + first
    while begin + length <= now:
        begin += timedelta(days=7)
    return begin, begin + length


class HmrPeriods:
    def __init__(self) -> None:
        self._periods: dict[str, dict[str, Any]] = {}

    def apply(self, event: dict[str, Any]) -> None:
        ev_type = event.get("event_type") or event.get("event")
        if ev_type == "hmr_snapshot":
            self._periods = {}
        body = event.get("payload") if isinstance(event.get("payload"), dict) else event
        removed = body.get("removed_period_ids") or event.get("removed_period_ids") or []
        for period_id in removed:
            self._periods.pop(str(period_id), None)
        periods = (
            body.get("periods")
            or body.get("upserted_periods")
            or event.get("periods")
            or event.get("upserted_periods")
            or []
        )
        for period in periods:
            try:
                period_active(period, datetime.now(UTC))
            except (ValueError, AttributeError) as exc:
                logger.warning("Exness HMR period with an unknown time was ignored: %s", exc)
                continue
            self._periods[str(period.get("period_id"))] = period

    def active(self, instrument: str, now: datetime) -> bool:
        canon = normalize_instrument(instrument)
        return any(
            canon in {normalize_instrument(str(s)) for s in p.get("instruments") or []}
            and period_active(p, now)
            for p in self._periods.values()
        )

    def of(self, instrument: str, now: datetime) -> list[dict[str, Any]]:
        """Periods of the instrument that run or are still to come, the first one first."""
        canon = normalize_instrument(instrument)
        found = [
            (*period_window(p, now), p)
            for p in self._periods.values()
            if canon in {normalize_instrument(str(s)) for s in p.get("instruments") or []}
        ]
        return [
            {
                "startsAt": begin.isoformat(),
                "endsAt": until.isoformat(),
                "leverage": str(p["leverage"]) if p.get("leverage") else None,
            }
            for begin, until, p in sorted(found, key=lambda x: x[:2])
            if until > now
        ]
