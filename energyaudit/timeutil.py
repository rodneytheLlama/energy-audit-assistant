"""Time helpers.  All stored timestamps are UTC ISO-8601 strings (``2026-10-10T14:15:00Z``).

A *day* is a local calendar day in the building's time zone, so on a daylight-saving
change a day really has 23 or 25 hours of readings and the maths copes with it.
"""
# WHERE THIS FITS: small clock helpers used by validation, the database import and the energy maths.
# They keep one rule everywhere: store time in UTC (one universal clock), but group readings into
# days using the building's local clock, because that is how people think about "yesterday".
# WHAT GOES IN, WHAT COMES OUT: datetimes and a time zone go in; UTC text, local-day text,
# day boundaries and the list of interval slots in a day come out.
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone, tzinfo

# ---- Step 1: UTC text format ----
# The Z at the end means "UTC". Because every stored stamp has this same fixed shape, plain
# text comparison in SQL (BETWEEN, ORDER BY) sorts them correctly in time order.
UTC = timezone.utc
_FMT = "%Y-%m-%dT%H:%M:%SZ"


# ---- Step 2: convert between datetime objects and stored text ----
def fmt_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime(_FMT)


def parse_utc(s: str) -> datetime:
    return datetime.strptime(s, _FMT).replace(tzinfo=UTC)


# ---- Step 3: local days ----
# Which calendar day does this instant belong to on the building's wall clock?
# Gotcha: 23:30 UTC may already be "tomorrow" locally, so we convert before taking the date.
def local_day(dt: datetime, tz: tzinfo) -> str:
    return dt.astimezone(tz).date().isoformat()


# Local midnight to the next local midnight, expressed in UTC. The end is exclusive.
# Gotcha: on clock-change days the gap between them is 23 or 25 hours, not 24.
def day_bounds(day: date, tz: tzinfo) -> tuple[datetime, datetime]:
    """UTC instants of local midnight at the start and end of ``day``."""
    start = datetime.combine(day, time(0, 0), tzinfo=tz).astimezone(UTC)
    end = datetime.combine(day + timedelta(days=1), time(0, 0), tzinfo=tz).astimezone(UTC)
    return start, end


# Lists every interval start in the day by stepping in UTC. Stepping in UTC (not local time) is what
# makes a 23- or 25-hour day come out with the right number of slots; it is the "how many
# readings should there be" list that gaps and coverage are measured against.
def day_slots(day: date, tz: tzinfo, interval_s: int) -> list[datetime]:
    """Every interval start (UTC) that belongs to the local day."""
    start, end = day_bounds(day, tz)
    step = timedelta(seconds=interval_s)
    out, cur = [], start
    while cur < end:
        out.append(cur)
        cur += step
    return out


# ---- Step 4: small display helpers (local wall-clock time) ----
def hhmm(dt: datetime, tz: tzinfo) -> str:
    return dt.astimezone(tz).strftime("%H:%M")


def minutes_of_day(dt: datetime, tz: tzinfo) -> int:
    loc = dt.astimezone(tz)
    return loc.hour * 60 + loc.minute


# Turns "14:30" into 870 (minutes since midnight).
def hhmm_to_minutes(s: str) -> int:
    h, m = s.split(":")
    return int(h) * 60 + int(m)
