"""Synthetic site with outages, where the true energy is known.

Why it exists: to test whether the energy ranges in ``outage.py`` really contain the truth, and later to give the AI writers
days with a known amount of missing data. Real files never tell you what a missing reading would have said; this one does.

What it makes: ``n_meters`` meters (office, lecture hall, lab, lift, ...) with half-hourly (or any) kW, day-to-day variation,
and a list of injected events.  Event kinds:

* ``grid``     a power cut: every meter reads nothing AND the building really used 0 kW during it
* ``gateway``  the data logger failed: every meter reads nothing but the building kept using power
* ``meter``    one meter's link failed: it reads nothing but kept using power

Outage durations follow the runs of zero readings (treated here as outages) in the Western Cape schools dataset (53 schools, 34,302 zero-reading runs
between non-zero readings): about 77% last 1.5 h, 11% last 3.5 h, the rest shorter or longer. ``DURATION_MIX`` is that mixture.
Everything is seeded, so the same seed gives the same site.
"""
# WHERE THIS FITS: a stage prop, like sampledata.py. It never touches the database; it returns plain Python objects and CSV
# text, and tests/experiments import the CSV through the normal import path, exactly as a real file would arrive.
from __future__ import annotations

import random
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from .sampledata_uon import shape

KINDS = ["office", "office", "lecture", "lab", "lift", "hvac", "lighting", "library", "pump", "server"]
# (duration in hours, share) measured from the Western Cape data; used when no duration is forced.
DURATION_MIX = [(0.5, 0.03), (1.0, 0.044), (1.5, 0.77), (2.0, 0.017), (3.0, 0.02), (3.5, 0.11), (6.0, 0.009)]


@dataclass
class Event:
    kind: str                 # grid | gateway | meter
    day: str                  # local day the event starts on (UTC site: same as UTC day)
    start_slot: int
    n_slots: int
    meters: list[str]         # meters that lost readings


@dataclass
class Site:
    interval_min: int
    meters: dict[str, str]                       # meter_id -> kind
    peak_kw: dict[str, float]
    start: date
    days: int
    true_kw: dict[str, list[float]] = field(default_factory=dict)       # per meter, one value per slot over all days
    observed: dict[str, list[float | None]] = field(default_factory=dict)  # same, None where the reading is missing
    events: list[Event] = field(default_factory=list)

    @property
    def slots_per_day(self) -> int:
        return 24 * 60 // self.interval_min

    def day_str(self, i: int) -> str:
        return (self.start + timedelta(days=i)).isoformat()

    def true_kwh(self, meter: str, day_index: int) -> float:
        n = self.slots_per_day
        return sum(self.true_kw[meter][day_index * n:(day_index + 1) * n]) * self.interval_min / 60.0

    def recorded_kwh(self, meter: str, day_index: int) -> float:
        n = self.slots_per_day
        return sum(v for v in self.observed[meter][day_index * n:(day_index + 1) * n] if v is not None) * self.interval_min / 60.0

    def building_true_kwh(self, day_index: int) -> float:
        return sum(self.true_kwh(m, day_index) for m in self.meters)

    def csv_rows(self, day_from: int = 0, day_to: int | None = None) -> list[str]:
        """Rows 'timestamp,meter_id,value,unit' (UTC, kW) for the days [day_from, day_to)."""
        n = self.slots_per_day
        day_to = self.days if day_to is None else day_to
        t0 = datetime(self.start.year, self.start.month, self.start.day, tzinfo=timezone.utc)
        rows = []
        for m in self.meters:
            for i in range(day_from * n, day_to * n):
                v = self.observed[m][i]
                if v is None:
                    continue
                ts = t0 + timedelta(minutes=i * self.interval_min)
                rows.append(f"{ts:%Y-%m-%dT%H:%M:%SZ},{m},{v:.4f},kW")
        return rows


def _duration_slots(rng: random.Random, interval_min: int, hours: float | None) -> int:
    if hours is None:
        r, acc = rng.random(), 0.0
        hours = DURATION_MIX[-1][0]
        for h, share in DURATION_MIX:
            acc += share
            if r <= acc:
                hours = h
                break
    return max(1, round(hours * 60 / interval_min))


def generate_site(seed: int = 1, days: int = 60, n_meters: int = 8, interval_min: int = 30, start: date = date(2026, 9, 1),
                  outage_days: dict[int, tuple[str, float | None]] | None = None, outage_rate: float = 0.0,
                  start_hour_range: tuple[float, float] = (6.0, 20.0)) -> Site:
    """Build a site.

    ``outage_days`` forces events: {day_index: (kind, hours)} (hours None = draw from the real mixture).
    ``outage_rate`` is, in addition, the chance per day of a random event (kind drawn: 55% grid, 20% gateway, 25% meter).
    """
    rng = random.Random(seed)
    n = 24 * 60 // interval_min
    meters = {f"M{i + 1:02d}": KINDS[i % len(KINDS)] for i in range(n_meters)}
    peak = {m: round(rng.uniform(20, 120), 1) for m in meters}
    site = Site(interval_min, meters, peak, start, days)
    for m in meters:
        site.true_kw[m] = []
    for di in range(days):
        d = start + timedelta(days=di)
        weekday = d.weekday() < 5
        for m, kind in meters.items():
            day_factor = rng.lognormvariate(0, 0.07)
            for si in range(n):
                h = si * interval_min / 60.0
                base = 0.08 + 0.92 * shape(kind, h, weekday)
                site.true_kw[m].append(round(max(0.2, peak[m] * base * day_factor * rng.lognormvariate(0, 0.04)), 4))   # 4 decimals = what the CSV holds, so truth and file agree exactly
    site.observed = {m: list(v) for m, v in site.true_kw.items()}

    plan: dict[int, tuple[str, float | None]] = dict(outage_days or {})
    if outage_rate > 0:
        for di in range(days):
            if di not in plan and rng.random() < outage_rate:
                r = rng.random()
                plan[di] = ("grid" if r < 0.55 else "gateway" if r < 0.75 else "meter", None)
    for di in sorted(plan):
        kind, hours = plan[di]
        ns = _duration_slots(rng, interval_min, hours)
        lo, hi = start_hour_range
        first = int(lo * 60 / interval_min)
        last = max(first, int(hi * 60 / interval_min) - ns)
        s0 = rng.randint(first, last)
        hit = list(meters) if kind in ("grid", "gateway") else [rng.choice(list(meters))]
        for m in hit:
            for si in range(s0, min(n, s0 + ns)):
                site.observed[m][di * n + si] = None
                if kind == "grid":
                    site.true_kw[m][di * n + si] = 0.0
        site.events.append(Event(kind, site.day_str(di), s0, ns, hit))
    return site
