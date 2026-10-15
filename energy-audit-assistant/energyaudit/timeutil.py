"""Time helpers.  All stored timestamps are UTC ISO-8601 strings (``2026-10-10T14:15:00Z``).

A *day* is a local calendar day in the building's time zone, so on a daylight-saving
change a day really has 23 or 25 hours of readings and the maths copes with it.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone, tzinfo

UTC = timezone.utc
_FMT = "%Y-%m-%dT%H:%M:%SZ"


def fmt_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime(_FMT)


def parse_utc(s: str) -> datetime:
    return datetime.strptime(s, _FMT).replace(tzinfo=UTC)


def local_day(dt: datetime, tz: tzinfo) -> str:
    return dt.astimezone(tz).date().isoformat()


def day_bounds(day: date, tz: tzinfo) -> tuple[datetime, datetime]:
    """UTC instants of local midnight at the start and end of ``day``."""
    start = datetime.combine(day, time(0, 0), tzinfo=tz).astimezone(UTC)
    end = datetime.combine(day + timedelta(days=1), time(0, 0), tzinfo=tz).astimezone(UTC)
    return start, end


def day_slots(day: date, tz: tzinfo, interval_s: int) -> list[datetime]:
    """Every interval start (UTC) that belongs to the local day."""
    start, end = day_bounds(day, tz)
    step = timedelta(seconds=interval_s)
    out, cur = [], start
    while cur < end:
        out.append(cur)
        cur += step
    return out


def hhmm(dt: datetime, tz: tzinfo) -> str:
    return dt.astimezone(tz).strftime("%H:%M")


def minutes_of_day(dt: datetime, tz: tzinfo) -> int:
    loc = dt.astimezone(tz)
    return loc.hour * 60 + loc.minute


def hhmm_to_minutes(s: str) -> int:
    h, m = s.split(":")
    return int(h) * 60 + int(m)
