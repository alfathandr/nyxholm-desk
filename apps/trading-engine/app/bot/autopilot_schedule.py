"""Scheduled active-hours evaluator for Always-On AI Autopilot."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

_FIXED_TZ_FALLBACKS: dict[str, tzinfo] = {
    "UTC": UTC,
    "Asia/Jakarta": timezone(timedelta(hours=7)),
    "Asia/Makassar": timezone(timedelta(hours=8)),
    "Asia/Jayapura": timezone(timedelta(hours=9)),
    "Asia/Singapore": timezone(timedelta(hours=8)),
}

_TZ_SHORT_LABELS: dict[str, str] = {
    "Asia/Jakarta": "WIB",
    "Asia/Makassar": "WITA",
    "Asia/Jayapura": "WIT",
    "Asia/Singapore": "SGT",
    "UTC": "UTC",
}


def resolve_schedule_tz(tz_name: str) -> tzinfo:
    """Resolve an IANA timezone name, falling back cleanly for common Asia/UTC offsets."""
    cleaned = tz_name.strip() if isinstance(tz_name, str) else ""
    if not cleaned:
        raise ValueError("Timezone must not be empty")
    try:
        return ZoneInfo(cleaned)
    except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
        fallback = _FIXED_TZ_FALLBACKS.get(cleaned)
        if fallback is not None:
            return fallback
        raise ValueError(f"Unsupported timezone: {tz_name!r}") from exc


def format_timezone_short(tz_name: str) -> str:
    """Return short human label (e.g. WIB/WITA/WIT/UTC) for an active schedule timezone."""
    cleaned = tz_name.strip() if isinstance(tz_name, str) else ""
    return _TZ_SHORT_LABELS.get(cleaned, cleaned or "UTC")


def parse_hhmm(value: str) -> tuple[int, int]:
    """Parse strict 24-hour HH:MM string into (hour, minute)."""
    cleaned = value.strip() if isinstance(value, str) else ""
    match = _HHMM_RE.match(cleaned)
    if match is None:
        raise ValueError(f"Invalid HH:MM time format: {value!r}")
    return int(match.group(1)), int(match.group(2))


def normalize_schedule_days(days: Sequence[int]) -> list[int]:
    """Validate weekday indices (0=Mon..6=Sun) and return sorted deduplicated list."""
    out: set[int] = set()
    for d in days:
        if isinstance(d, bool) or not isinstance(d, int) or d < 0 or d > 6:
            raise ValueError(f"Invalid schedule day index {d!r}; expected 0..6")
        out.add(d)
    return sorted(out)


@dataclass(frozen=True, slots=True)
class ScheduleWindowSnapshot:
    in_window: bool
    window_key: str | None
    window_start: datetime | None
    window_end: datetime | None
    next_start_at: datetime | None
    next_stop_at: datetime | None
    timezone_label: str


def evaluate_schedule_window(
    *,
    start_time: str,
    end_time: str,
    days: Sequence[int],
    timezone_name: str,
    now: datetime,
) -> ScheduleWindowSnapshot:
    """Evaluate whether ``now`` falls inside the recurring weekly active window."""
    sh, sm = parse_hhmm(start_time)
    eh, em = parse_hhmm(end_time)
    start_min = sh * 60 + sm
    end_min = eh * 60 + em
    day_set = set(normalize_schedule_days(days))
    tz = resolve_schedule_tz(timezone_name)
    tz_label = format_timezone_short(timezone_name)

    if not day_set or start_min == end_min:
        return ScheduleWindowSnapshot(
            in_window=False,
            window_key=None,
            window_start=None,
            window_end=None,
            next_start_at=None,
            next_stop_at=None,
            timezone_label=tz_label,
        )

    now_utc = now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC)
    local_now = now_utc.astimezone(tz)
    cur_min = local_now.hour * 60 + local_now.minute

    def _window_for_start_date(d: date) -> tuple[datetime, datetime]:
        ws = datetime(d.year, d.month, d.day, sh, sm, tzinfo=tz)
        end_date = d if start_min < end_min else d + timedelta(days=1)
        we = datetime(end_date.year, end_date.month, end_date.day, eh, em, tzinfo=tz)
        return ws, we

    active_ws: datetime | None = None
    active_we: datetime | None = None
    if start_min < end_min:
        if local_now.weekday() in day_set and start_min <= cur_min < end_min:
            active_ws, active_we = _window_for_start_date(local_now.date())
    else:
        if cur_min >= start_min and local_now.weekday() in day_set:
            active_ws, active_we = _window_for_start_date(local_now.date())
        elif cur_min < end_min and ((local_now.weekday() - 1) % 7) in day_set:
            active_ws, active_we = _window_for_start_date(local_now.date() - timedelta(days=1))

    in_window = active_ws is not None and active_we is not None

    next_ws: datetime | None = None
    next_we: datetime | None = None
    for offset in range(0, 8):
        cand_date = local_now.date() + timedelta(days=offset)
        if cand_date.weekday() not in day_set:
            continue
        ws, we = _window_for_start_date(cand_date)
        if in_window:
            assert active_ws is not None and active_we is not None
            if ws > active_ws and ws >= active_we:
                next_ws, next_we = ws, we
                break
        else:
            if ws > local_now:
                next_ws, next_we = ws, we
                break

    if in_window:
        assert active_ws is not None and active_we is not None
        win_start_utc = active_ws.astimezone(UTC)
        win_end_utc = active_we.astimezone(UTC)
        return ScheduleWindowSnapshot(
            in_window=True,
            window_key=win_start_utc.isoformat(),
            window_start=win_start_utc,
            window_end=win_end_utc,
            next_start_at=next_ws.astimezone(UTC) if next_ws is not None else None,
            next_stop_at=win_end_utc,
            timezone_label=tz_label,
        )

    return ScheduleWindowSnapshot(
        in_window=False,
        window_key=None,
        window_start=None,
        window_end=None,
        next_start_at=next_ws.astimezone(UTC) if next_ws is not None else None,
        next_stop_at=next_we.astimezone(UTC) if next_we is not None else None,
        timezone_label=tz_label,
    )
