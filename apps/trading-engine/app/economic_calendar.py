"""Public release schedules from BLS, BEA and the Federal Reserve."""

from __future__ import annotations

import asyncio
import calendar
import logging
import re
from datetime import UTC, datetime, timedelta
from time import monotonic
from zoneinfo import ZoneInfo

import httpx

from app.config import Settings
from app.schemas.trading import TradingCalendarEvent, TradingEconomicCalendar

logger = logging.getLogger(__name__)
BLS_URL = "https://www.bls.gov/schedule/news_release/bls.ics"
BEA_URL = "https://www.bea.gov/news/schedule/ics/online-calendar-subscription.ics"
FED_BASE = "https://www.federalreserve.gov/newsevents"
EASTERN = ZoneInfo("America/New_York")
HISTORY = timedelta(days=7)
UPCOMING = timedelta(days=7)
_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,text/calendar,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}
_RELEASES = {
    "BLS": {
        "Consumer Price Index": "CPI",
        "Producer Price Index": "PPI",
        "Employment Situation": "NFP / Employment Situation",
        "Job Openings and Labor Turnover Survey": "JOLTS",
        "JOLTS": "JOLTS",
    },
    "BEA": {"Gross Domestic Product": "GDP", "Personal Income and Outlays": "PCE"},
    "Fed": {
        "FOMC Meeting": "FOMC rate decision",
        "FOMC Press Conference": "FOMC press conference",
        "FOMC Minutes": "FOMC minutes",
    },
}
_FED_ROW = re.compile(
    r'<div class="col-xs-2">(?:\s*<p>(?:(?P<hour>\d{1,2}:\d{2})'
    r'\s*(?P<period>[ap])\.m\.[^<]*|[^<]*)</p>)?'
    r'\s*</div>\s*<div class="col-xs-7">\s*<p>(?:<a[^>]*>)?'
    r"(?P<title>FOMC Meeting|FOMC Press Conference|FOMC Minutes)(?:</a>)?\s*</p>"
    r'[^<]*(?:(?!<div class="col-xs-).)*?<div class="col-xs-3">\s*<p>'
    r"(?:\d{1,2}\s*[-–—]\s*)?(?P<day>\d{1,2})\s*\*?\s*</p>",
    re.DOTALL,
)


def _ical_events(body: str, source: str) -> list[TradingCalendarEvent]:
    # These feeds use UTC (BEA) or US Eastern (BLS); unfold RFC 5545 line breaks first.
    unfolded = re.sub(r"\r?\n[ \t]", "", body)
    if "BEGIN:VCALENDAR" not in unfolded or "END:VCALENDAR" not in unfolded:
        raise ValueError("Invalid release calendar")

    events = []
    for entry in re.findall(r"BEGIN:VEVENT\r?\n(.*?)END:VEVENT", unfolded, re.DOTALL):
        summary = re.search(r"^SUMMARY:(.+)", entry, re.MULTILINE)
        date = re.search(r"^DTSTART([^:]*):(\d{8}T\d{6}Z?)\s*$", entry, re.MULTILINE)
        if not summary or not date or re.search(r"^STATUS:CANCELLED\s*$", entry, re.MULTILINE):
            continue
        name = next(
            (name for label, name in _RELEASES[source].items() if summary[1].startswith(label)),
            None,
        )
        if name is None:
            continue
        tz_match = re.search(r';TZID="?([^";:]+)"?', date[1])
        if date[2].endswith("Z"):
            zone = UTC
        elif tz_match and tz_match.group(1) in ("US-Eastern", "America/New_York"):
            zone = EASTERN
        else:
            continue
        at = datetime.strptime(date[2].removesuffix("Z"), "%Y%m%dT%H%M%S").replace(tzinfo=zone)
        events.append(TradingCalendarEvent(source=source, name=name, time=int(at.timestamp())))
    if not events:
        raise ValueError("No recognized events in release calendar")
    return events


def _fed_events(body: str, year: int, month: int) -> list[TradingCalendarEvent]:
    if "cal-nojs__rowTitle" not in body:
        raise ValueError("Federal Reserve calendar layout missing")
    events = []
    for match in _FED_ROW.finditer(body):
        title = match["title"]
        hour = match["hour"]
        period = match["period"]
        if not hour or not period:
            if title != "FOMC Meeting":
                continue
            hour, period = "2:00", "p"
        at = datetime.strptime(
            f"{year}-{month}-{match['day']} {hour} {period.upper()}M",
            "%Y-%m-%d %I:%M %p",
        ).replace(tzinfo=EASTERN)
        events.append(
            TradingCalendarEvent(
                source="Fed",
                name=_RELEASES["Fed"][title],
                time=int(at.timestamp()),
            )
        )
    # A month can legitimately have no FOMC events. Surface format errors if the
    # page lists an FOMC release but none of its rows can be parsed.
    if not events and any(f"<p>{name}</p>" in body for name in _RELEASES["Fed"]):
        raise ValueError("Unrecognized FOMC schedule format")
    return events


NEWS_BLACKOUT_BEFORE = timedelta(minutes=15)
NEWS_BLACKOUT_AFTER = timedelta(minutes=10)


def find_active_blackout(
    events: list[TradingCalendarEvent],
    now: datetime,
    before: timedelta = NEWS_BLACKOUT_BEFORE,
    after: timedelta = NEWS_BLACKOUT_AFTER,
) -> TradingCalendarEvent | None:
    """The high-impact USD event whose release is close: from ``before`` it to ``after`` it."""
    now_ts = now.timestamp()
    before_s = before.total_seconds()
    after_s = after.total_seconds()
    for event in events:
        if (event.time - before_s) <= now_ts <= (event.time + after_s):
            return event
    return None


class EconomicCalendar:
    def __init__(self, settings: Settings) -> None:
        self._proxy = settings.egress_proxy_url or None
        self._enabled = settings.env != "test"
        self._lock = asyncio.Lock()
        self._retry_at = 0.0
        self._events: dict[str, list[TradingCalendarEvent]] = {}
        self._fresh: set[str] = set()
        self._refresh_task: asyncio.Task[None] | None = None

    async def active_blackout(
        self,
        now: datetime,
        before: timedelta = NEWS_BLACKOUT_BEFORE,
        after: timedelta = NEWS_BLACKOUT_AFTER,
    ) -> TradingCalendarEvent | None:
        schedule = await self.snapshot(now)
        return find_active_blackout(schedule.events, now, before, after)

    async def _run_refresh(self, now: datetime) -> None:
        async with self._lock:
            if not self._enabled or monotonic() < self._retry_at:
                return
            await self._refresh(now)
            backoff = 600 if len(self._fresh) == len(_RELEASES) else 60
            self._retry_at = monotonic() + backoff

    def _schedule_background_refresh(self, now: datetime) -> None:
        if self._refresh_task is not None and not self._refresh_task.done():
            return
        task = asyncio.create_task(self._run_refresh(now))
        self._refresh_task = task

        def _done(t: asyncio.Task[None]) -> None:
            if not t.cancelled() and t.exception() is not None:
                logger.warning("Background calendar refresh failed: %s", t.exception())

        task.add_done_callback(_done)

    async def snapshot(self, now: datetime) -> TradingEconomicCalendar:
        if self._enabled and monotonic() >= self._retry_at:
            if self._events:
                # Warm cache: serve immediately and refresh in background to avoid 4s spikes.
                self._schedule_background_refresh(now)
            else:
                await self._run_refresh(now)

        start = (now - HISTORY).timestamp()
        end = (now + UPCOMING).timestamp()
        events = {
            (event.source, event.time, event.name): event
            for entries in list(self._events.values())
            for event in entries
            if start <= event.time <= end
        }
        return TradingEconomicCalendar(
            status=(
                "fresh"
                if len(self._fresh) == len(_RELEASES)
                else "partial"
                if self._fresh
                else "stale"
                if self._events
                else "unavailable"
            ),
            events=sorted(events.values(), key=lambda event: (event.time, event.name)),
        )

    def known_times(self) -> list[int]:
        """Release times of everything in the cache, without the window of ``snapshot``."""
        return sorted({e.time for entries in list(self._events.values()) for e in entries})

    async def _refresh(self, now: datetime) -> None:
        async with httpx.AsyncClient(
            proxy=self._proxy,
            trust_env=False,
            timeout=4,
            headers=_BROWSER_HEADERS,
            follow_redirects=True,
        ) as client:
            sources = {"BLS": BLS_URL, "BEA": BEA_URL}
            requests = {
                source: self._fetch_ics(client, source, url) for source, url in sources.items()
            }
            requests["Fed"] = self._fetch_fed(client, now)
            results = await asyncio.gather(*requests.values(), return_exceptions=True)

        self._fresh = set()
        for source, result in zip(requests, results, strict=True):
            if isinstance(result, (httpx.HTTPError, ValueError)):
                logger.warning("Calendar source %s unavailable (%s)", source, type(result).__name__)
            elif isinstance(result, BaseException):
                raise result
            else:
                self._events[source] = result
                self._fresh.add(source)

    async def _fetch_ics(
        self, client: httpx.AsyncClient, source: str, url: str
    ) -> list[TradingCalendarEvent]:
        response = await client.get(url)
        response.raise_for_status()
        return _ical_events(response.text, source)

    async def _fetch_fed(
        self, client: httpx.AsyncClient, now: datetime
    ) -> list[TradingCalendarEvent]:
        months = {(day.year, day.month) for day in (now - HISTORY, now, now + UPCOMING)}

        async def fetch_month(year: int, month: int) -> list[TradingCalendarEvent]:
            slug = "04" if month == 4 else calendar.month_name[month].lower()
            response = await client.get(f"{FED_BASE}/{year}-{slug}.htm")
            response.raise_for_status()
            return _fed_events(response.text, year, month)

        groups = await asyncio.gather(*(fetch_month(year, month) for year, month in sorted(months)))
        return [event for group in groups for event in group]
