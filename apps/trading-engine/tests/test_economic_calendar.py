from datetime import UTC, datetime

import pytest

from app.economic_calendar import _fed_events, _ical_events
from tests.pg import db_url

BLS_ICS = """BEGIN:VCALENDAR
BEGIN:VEVENT
SUMMARY:Consumer Price Index
DTSTART;TZID=US-Eastern:20260714T083000
END:VEVENT
BEGIN:VEVENT
SUMMARY:Employment Situation
DTSTART;TZID=US-Eastern:20261204T083000
END:VEVENT
BEGIN:VEVENT
SUMMARY:Producer Price Index
DTSTART;TZID=US-Eastern:20261215T083000
STATUS:CANCELLED
END:VEVENT
END:VCALENDAR
"""
BEA_ICS = """BEGIN:VCALENDAR
BEGIN:VEVENT
SUMMARY:Personal Income and Outlays,
 November 2026
DTSTART;VALUE=DATE-TIME:20261223T133000Z
END:VEVENT
END:VCALENDAR
"""
FED_HTML = """
<div class="row cal-nojs__rowTitle"><h4>FOMC Meetings</h4></div>
<div class="col-xs-2"><p>2:00 p.m.</p></div>
<div class="col-xs-7"><p>FOMC Meeting</p><p>Two-day meeting, December 8 - 9</p></div>
<div class="col-xs-3"><p>9</p></div>
<div class="col-xs-2"><p>2:30 p.m.</p></div>
<div class="col-xs-7"><p><a href="/live-broadcast.htm">FOMC Press Conference</a></p></div>
<div class="col-xs-3"><p>9</p></div>
"""


def test_official_ics_release_times_respect_eastern_dst_and_utc():
    assert [
        (e.name, datetime.fromtimestamp(e.time, UTC).isoformat())
        for e in _ical_events(BLS_ICS, "BLS")
    ] == [
        ("CPI", "2026-07-14T12:30:00+00:00"),
        ("NFP / Employment Situation", "2026-12-04T13:30:00+00:00"),
    ]
    (event,) = _ical_events(BEA_ICS, "BEA")
    assert event.name == "PCE"
    assert datetime.fromtimestamp(event.time, UTC).hour == 13


def test_fomc_uses_published_decision_and_conference_times():
    decision, conference = _fed_events(FED_HTML, 2026, 12)
    assert decision.name == "FOMC rate decision"
    assert datetime.fromtimestamp(decision.time, UTC).isoformat() == "2026-12-09T19:00:00+00:00"
    assert conference.time - decision.time == 1800
    with pytest.raises(ValueError):
        _fed_events("<html>Service unavailable</html>", 2026, 12)


def test_fomc_two_day_rows_and_quoted_tzid_and_jolts():
    two_day_html = """
    <div class="row cal-nojs__rowTitle"><h4>FOMC Meetings</h4></div>
    <div class="col-xs-2"><p>2:00 p.m.</p></div>
    <div class="col-xs-7"><p>FOMC Meeting</p></div>
    <div class="col-xs-3"><p>16-17</p></div>
    <div class="col-xs-2"><p></p></div>
    <div class="col-xs-7"><p>FOMC Meeting</p></div>
    <div class="col-xs-3"><p>28-29*</p></div>
    """
    ev1, ev2 = _fed_events(two_day_html, 2026, 9)
    assert ev1.name == "FOMC rate decision"
    assert datetime.fromtimestamp(ev1.time, UTC).isoformat() == "2026-09-17T18:00:00+00:00"
    assert ev2.name == "FOMC rate decision"
    assert datetime.fromtimestamp(ev2.time, UTC).isoformat() == "2026-09-29T18:00:00+00:00"

    bls_quoted_jolts = """BEGIN:VCALENDAR
BEGIN:VEVENT
SUMMARY:Job Openings and Labor Turnover Survey
DTSTART;TZID="America/New_York":20260707T100000
END:VEVENT
END:VCALENDAR
"""
    (jolts,) = _ical_events(bls_quoted_jolts, "BLS")
    assert jolts.name == "JOLTS"
    assert datetime.fromtimestamp(jolts.time, UTC).isoformat() == "2026-07-07T14:00:00+00:00"


@pytest.mark.asyncio
async def test_economic_calendar_transient_backoff_and_browser_headers(monkeypatch, tmp_path):
    from pathlib import Path

    import httpx

    from app.config import Settings
    from app.economic_calendar import EconomicCalendar

    captured: dict = {}

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            captured["headers"] = kwargs.get("headers") or {}
            captured["follow_redirects"] = kwargs.get("follow_redirects")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url: str):
            raise httpx.ConnectError("transient network hiccup")

    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)
    mono_vals = iter([100.0, 100.0, 100.0])
    monkeypatch.setattr("app.economic_calendar.monotonic", lambda: next(mono_vals, 100.0))

    cfg = Settings(
        env="production",
        log_level="warning",
        http_host="127.0.0.1",
        http_port=8090,
        data_dir=Path(tmp_path),
        database_url=db_url(Path(tmp_path)),
        instrument="XAUUSD",
        exness_discovery_base_url="",
        exness_api_key="",
        exness_api_secret="",
        exness_account_id="",
        egress_proxy_url="",
        hermes_base_url="",
        hermes_api_key="",
        hermes_model="",
    )
    cal = EconomicCalendar(cfg)
    snap = await cal.snapshot(datetime(2026, 9, 15, 12, 0, tzinfo=UTC))
    assert snap.status == "unavailable"
    assert captured["follow_redirects"] is True
    assert "Mozilla/5.0" in str(captured["headers"].get("User-Agent", ""))
    # Transient error uses 60s backoff instead of 600s
    assert cal._retry_at == pytest.approx(160.0)
