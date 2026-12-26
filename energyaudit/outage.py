"""Outage-aware energy ranges: when readings are missing, the day's energy is a range, not a single number.

The problem this solves
-----------------------
``daily_metrics.total_kwh`` adds up the readings that arrived.  If a power cut or a logger fault removed some
readings, that figure is too low, and the AI summary would happily repeat it as if it were complete.  This module
works out, for every meter and for the building, the *lowest and highest energy the day could really have been*,
and why (see docs/DESIGN.md, "Outage-aware ranges").

Definitions
-----------
recorded kWh   the sum of the interval kWh that arrived (what ``total_kwh`` already is)
gap slot       an expected interval for which a meter sent nothing
cause          decided per gap slot from how many meters are silent at the same moment:
                 building_wide  at least ``building_share`` of the meters are silent together (and there are at least
                                ``min_meters`` meters). A power cut and a logger/gateway fault look the same here, so
                                the energy during the gap could be anything from zero up to the usual maximum.
                 single_meter   exactly one meter is silent. The building was powered, so the meter kept using at least
                                its usual minimum.
                 several_meters more than one but fewer than ``building_share`` of the meters (e.g. one feeder).
                 Not enough meters to compare -> only ``single_meter`` can be told apart from ``building_wide``.
gap bound      per missing slot, kW low/high x interval hours:
                 high  the largest kW this meter drew in the same time slot on comparable earlier days
                       ("profile"), or its largest kW at any time ("global", the default), times (1 + margin), default margin 10%
                 low   0 for building_wide / several_meters (the power may have been off);
                       the smallest comparable kW for single_meter
range          kwh_low = recorded + sum of gap lows;  kwh_high = recorded + sum of gap highs.
               If a meter has fewer than ``min_donor_days`` comparable days there is no basis for a high bound and the
               range is marked *unbounded* (kwh_high is NULL) instead of being guessed.
The building range is the sum of the meter ranges of the meters counted in the building total.
"""
# WHERE THIS FITS: it runs inside analysis.compute_day, right after the gaps are found. It only READS readings and the
# gaps the analyser already computed, and WRITES one row per meter/building per day to `daily_bounds`. Nothing else in the
# pipeline changes, so days without gaps produce a range of zero width (low = high = recorded).
from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from .timeutil import hhmm

BUILDING = "__BUILDING__"

CAUSE_BUILDING = "building_wide"
CAUSE_SEVERAL = "several_meters"
CAUSE_SINGLE = "single_meter"
CAUSE_NONE = "none"
# When a day has more than one cause, the day's cause is the first of these that occurred.
CAUSE_ORDER = (CAUSE_BUILDING, CAUSE_SEVERAL, CAUSE_SINGLE)


@dataclass(frozen=True)
class OutageParams:
    building_share: float = 0.6     # share of meters silent at once that counts as "building-wide"
    min_meters: int = 3             # below this many meters a "share" is meaningless
    method: str = "global"          # "global" (largest kW at any time of day: safest) or "profile" (same time of day: tighter, covers less)
    history_days: int = 28          # how far back comparable days are searched
    min_donor_days: int = 5         # comparable days needed before a high bound is stated
    margin: float = 0.10            # extra head-room on the high bound, as a fraction (coverage is empirical, see tests/eval)


@dataclass
class SlotBound:
    cause: str
    kw_low: float
    kw_high: float | None           # None = no basis for a bound


def classify_slot(silent: int, total: int, p: OutageParams) -> str:
    """Cause for one expected slot in which ``silent`` of ``total`` meters sent nothing."""
    if silent <= 0:
        return CAUSE_NONE
    if total >= p.min_meters and silent / total >= p.building_share:
        return CAUSE_BUILDING
    if silent == 1:
        return CAUSE_SINGLE
    return CAUSE_SEVERAL


def day_cause(causes) -> str:
    seen = set(causes)
    for c in CAUSE_ORDER:
        if c in seen:
            return c
    return CAUSE_NONE


class _Donors:
    """Comparable earlier days for one meter: slot -> list of kW, plus every kW seen."""

    def __init__(self, an, meter: str, d: date, day_type: str, p: OutageParams):
        self.by_slot: dict[str, list[float]] = defaultdict(list)
        self.all_kw: list[float] = []
        self.n_days = 0
        s = an.s
        lo = (d - timedelta(days=p.history_days)).isoformat()
        rows = an.conn.execute(
            "SELECT day FROM daily_metrics WHERE scope=? AND day>=? AND day<? AND day_type=? AND coverage_pct>=? ORDER BY day",
            (meter, lo, d.isoformat(), day_type, s["data.min_coverage_pct"])).fetchall()
        for r in rows:
            data = an._meter_rows(meter, r["day"])
            if not data:
                continue
            self.n_days += 1
            for t, kw, _ in data:
                self.by_slot[hhmm(t, an.tz)].append(kw)
                self.all_kw.append(kw)

    def bounds(self, slot_key: str, p: OutageParams) -> tuple[float, float | None]:
        """(kW low, kW high) for one time of day; high is None when there is no basis."""
        if self.n_days < p.min_donor_days or not self.all_kw:
            return 0.0, None
        vals = self.by_slot.get(slot_key) if p.method == "profile" else None
        if not vals or len(vals) < p.min_donor_days:
            vals = self.all_kw
        return min(vals), max(vals) * (1.0 + p.margin)


def compute_day_bounds(an, day: str, d: date, day_type: str, slots: list[datetime],
                       relevant: list[str], included: list[str], p: OutageParams) -> list[tuple]:
    """Rows for ``daily_bounds`` (one per meter and one for the building) for one local day.

    ``an`` is the Analyzer (used for its cached reading access); ``relevant`` are the meters that exist that day,
    ``included`` those counted in the building total.
    """
    hours = an.s.interval_seconds / 3600.0
    present = {m: {t for t, _, _ in an._meter_rows(m, day)} for m in relevant}
    recorded = {m: math.fsum(kwh for _, _, kwh in an._meter_rows(m, day)) for m in relevant}
    n_rel = len(relevant)
    donors: dict[str, _Donors] = {}

    per_meter: dict[str, dict] = {}
    for m in relevant:
        per_meter[m] = {"low": recorded[m], "high": recorded[m], "missing": 0, "causes": [], "unbounded": False,
                        "donors": 0}
    for t in slots:
        silent = [m for m in relevant if t not in present[m]]
        if not silent:
            continue
        cause = classify_slot(len(silent), n_rel, p)
        key = hhmm(t, an.tz)
        for m in silent:
            if m not in donors:
                donors[m] = _Donors(an, m, d, day_type, p)
            dn = donors[m]
            lo_kw, hi_kw = dn.bounds(key, p)
            if cause == CAUSE_SINGLE:
                lo = lo_kw
            else:
                lo = 0.0
            row = per_meter[m]
            row["missing"] += 1
            row["causes"].append(cause)
            row["donors"] = dn.n_days
            row["low"] += lo * hours
            if hi_kw is None:
                row["unbounded"] = True
            else:
                row["high"] += hi_kw * hours

    out: list[tuple] = []
    for m in sorted(relevant):
        r = per_meter[m]
        high = None if r["unbounded"] else r["high"]
        out.append((day, m, recorded[m], r["low"], high, r["missing"], day_cause(r["causes"]), p.method,
                    r["donors"], 0 if r["unbounded"] else 1))
    inc = [m for m in included if m in per_meter]
    if inc:
        unb = any(per_meter[m]["unbounded"] for m in inc)
        causes = [c for m in inc for c in per_meter[m]["causes"]]
        out.insert(0, (day, BUILDING, math.fsum(recorded[m] for m in inc),
                       math.fsum(per_meter[m]["low"] for m in inc),
                       None if unb else math.fsum(per_meter[m]["high"] for m in inc),
                       sum(per_meter[m]["missing"] for m in inc), day_cause(causes), p.method,
                       min(per_meter[m]["donors"] for m in inc) if any(per_meter[m]["missing"] for m in inc) else 0,
                       0 if unb else 1))
    return out


INSERT_SQL = ("INSERT INTO daily_bounds(day,scope,kwh_recorded,kwh_low,kwh_high,missing_intervals,cause,method,donor_days,bounded)"
              " VALUES(?,?,?,?,?,?,?,?,?,?)")


def get_bounds(conn, day: str, scope: str = BUILDING) -> dict | None:
    r = conn.execute("SELECT * FROM daily_bounds WHERE day=? AND scope=?", (day, scope)).fetchone()
    return dict(r) if r else None
