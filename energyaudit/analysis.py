"""Energy maths: interval energy, daily totals, peak demand, baselines.  Writes ``daily_metrics``.

Definitions (also in docs/DESIGN.md)
------------------------------------
interval energy   kWh = kW x (interval minutes / 60)         (or the meter's own kWh)
daily energy      sum of the interval kWh actually received that local day
peak demand       the highest interval-average kW of the day; for the building, the highest
                  sum of the included meters at an instant when *every* active included meter reported
average demand    mean kW over the same readings the peak is taken from
load factor       average demand / peak demand x 100
overnight base    mean kW inside [analysis.night_start, analysis.night_end)
coverage          readings received / readings expected for the local day x 100
baseline          *median* of the same quantity over up to ``analysis.baseline_days`` earlier days of
                  the same type (weekday vs weekend/holiday) whose coverage is acceptable
"""
# WHERE THIS FITS: this is the "scales" stage of the kitchen. The inspector (validation) has already put clean
# readings in the SQLite pantry. Here we weigh them (kWh, peak kW, load factor ...), compare each day with a
# "normal" baseline, and save one row per meter per day. The smoke alarm (anomalies.py) then looks at those rows.
# WHAT GOES IN, WHAT COMES OUT: IN = rows of the `readings` table (one per meter per 15-minute slot, UTC
# timestamps) plus the settings. OUT = rows in `daily_metrics`, `data_gaps` and `anomalies`. The AI summary later
# reads ONLY these stored numbers, never the raw readings.
from __future__ import annotations

import math
import sqlite3
import statistics
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Iterable

from . import outage
from .anomalies import Anomaly, ScopeInput, detect
from .db import now_precise
from .settings import Settings
from .timeutil import day_bounds, day_slots, fmt_utc, hhmm, minutes_of_day, parse_utc, hhmm_to_minutes

# A made-up scope name meaning "the whole building". Real meters use their meter_id as their scope; the building
# total is stored in the same tables under this special name so one query can fetch both kinds of row.
BUILDING = "__BUILDING__"
# One reading: (start of the interval in UTC, average kW during that interval).
Point = tuple[datetime, float]


# Median = the middle value once sorted. Unlike the average, one freak day (an event, an outage) barely moves it,
# which is why baselines use it. Empty list -> None ("no history yet").
def _median(xs: list[float]) -> float | None:
    return statistics.median(xs) if xs else None


# Does the energy maths for one database. Make one, then call compute_day(day) for each day in date order (see
# analyse_days at the bottom). It caches what it has loaded, so each meter-day is read from SQLite only once.
class Analyzer:
    def __init__(self, conn: sqlite3.Connection, settings: Settings):
        self.conn, self.s = conn, settings
        self.tz = settings.tz
        # meter_id -> that meter's row from the `meters` table (label, include_in_total, ...).
        self.meters = {r["meter_id"]: dict(r) for r in conn.execute("SELECT * FROM meters")}
        # For each meter, its first and last day that has any readings. Days outside that span are ignored for the meter
        # (it did not exist yet / was removed); days inside it with no readings show up as gaps.
        self.span = {r["meter_id"]: (r["a"], r["b"]) for r in conn.execute(
            "SELECT meter_id, MIN(day) a, MAX(day) b FROM readings GROUP BY meter_id")}
        # Caches, keyed by (meter, day): the raw rows, and the kW-over-time line built from them.
        self._kwh: dict[tuple[str, str], list[tuple[datetime, float, float]]] = {}
        self._pts: dict[tuple[str, str], list[Point]] = {}
        self.outage_params = outage.OutageParams()

    # ---------------------------------------------------------------- data access
    # One meter's readings for one day as (time in UTC, kW, kWh), oldest first. `day` is the local calendar day the
    # readings belong to; the timestamps themselves stay in UTC. Loaded once, then served from the cache.
    def _meter_rows(self, meter: str, day: str) -> list[tuple[datetime, float, float]]:
        key = (meter, day)
        if key not in self._kwh:
            self._kwh[key] = [(parse_utc(r["ts_utc"]), r["kw"], r["kwh"]) for r in self.conn.execute(
                "SELECT ts_utc, kw, kwh FROM readings WHERE meter_id=? AND day=? ORDER BY ts_utc", (meter, day))]
        return self._kwh[key]

    # Meters that count toward the building total AND actually sent data that day. Sub-meters (HVAC, lighting) are
    # normally marked include_in_total = off, because the main incomer already measures them: adding both would
    # count the same groceries twice.
    def _included_active(self, day: str) -> list[str]:
        return [m for m, meta in self.meters.items() if meta["include_in_total"] and self._meter_rows(m, day)]

    # The kW-over-time line for one meter, or for the whole building. The building line adds up the included meters
    # at each time slot, but keeps a slot ONLY if every active meter reported then. Like counting votes: a total
    # with one polling station missing looks falsely low, and its "peak" would be wrong.
    def scope_points(self, scope: str, day: str) -> list[Point]:
        """kW series for a meter, or the aligned building total (all active included meters present)."""
        key = (scope, day)
        if key in self._pts:
            return self._pts[key]
        if scope != BUILDING:
            pts = [(t, k) for t, k, _ in self._meter_rows(scope, day)]
        else:
            active = self._included_active(day)
            # acc = running kW total per time slot; cnt = how many meters have contributed to that slot so far.
            acc: dict[datetime, float] = defaultdict(float)
            cnt: dict[datetime, int] = defaultdict(int)
            for m in active:
                for t, k, _ in self._meter_rows(m, day):
                    acc[t] += k
                    cnt[t] += 1
            # Keep only slots where every active meter reported (cnt == number of active meters).
            pts = [(t, acc[t]) for t in sorted(acc) if cnt[t] == len(active)]
        self._pts[key] = pts
        return pts

    # ---------------------------------------------------------------- baselines
    # "What is normal?" Looks back up to analysis.baseline_days days for days of the SAME type (weekday vs weekend or
    # holiday) that have decent coverage, and takes the MEDIAN of their kWh, peak kW and night baseload. Returns
    # (the figures, the list of donor days). Too few donor days -> all None, so no rule fires on a brand-new system.
    def _baseline(self, scope: str, d: date, day_type: str) -> tuple[dict, list[str]]:
        s = self.s
        # Start of the look-back window. E.g. with a 28-day window and d = Oct 10, lo = Sep 12; the query below takes
        # days from Sep 12 up to (not including) Oct 10, so a day never judges itself.
        lo = (d - timedelta(days=s["analysis.baseline_days"])).isoformat()
        # Only earlier days that are the same kind of day, have enough readings (data.min_coverage_pct) and a real total.
        # Those earlier days must already be saved in daily_metrics, which is why days are computed in date order.
        rows = self.conn.execute(
            """SELECT day, total_kwh, peak_kw, night_baseload_kw FROM daily_metrics
               WHERE scope=? AND day>=? AND day<? AND day_type=? AND coverage_pct>=? AND total_kwh IS NOT NULL
               ORDER BY day""", (scope, lo, d.isoformat(), day_type, s["data.min_coverage_pct"])).fetchall()
        n = len(rows)
        if n < s["analysis.min_baseline_days"]:
            return {"kwh": None, "peak": None, "baseload": None, "days": n}, []
        # Median of each quantity (not the average) so one odd day cannot drag "normal" with it. Peak and baseload skip
        # donor days where that particular figure is missing.
        return ({"kwh": _median([r["total_kwh"] for r in rows]),
                 "peak": _median([r["peak_kw"] for r in rows if r["peak_kw"] is not None]),
                 "baseload": _median([r["night_baseload_kw"] for r in rows if r["night_baseload_kw"] is not None]),
                 "days": n}, [r["day"] for r in rows])

    # Builds a "typical day" curve: for each time of day (e.g. '14:30') the median kW over the donor days at that
    # time. Used by the spike rule and by the chart's dotted line. Times are LOCAL 'HH:MM', so 14:30 is compared with
    # 14:30 even across a clock change. A time of day is kept only if enough donor days have it.
    def _typical_profile(self, scope: str, donors: list[str]) -> dict[str, float] | None:
        if not donors:
            return None
        buckets: dict[str, list[float]] = defaultdict(list)
        for dd in donors:
            for t, k in self.scope_points(scope, dd):
                buckets[hhmm(t, self.tz)].append(k)
        need = self.s["analysis.min_baseline_days"]
        prof = {hh: statistics.median(v) for hh, v in buckets.items() if len(v) >= need}
        return prof or None

    # ---------------------------------------------------------------- one scope
    # Turns one scope's kW points into the headline figures for the day. total_kwh is passed in (it was summed from
    # the kWh column), not recomputed here. Anything that cannot be worked out stays None rather than being guessed.
    def _scope_metrics(self, points: list[Point], total_kwh: float | None, present: int, expected: int,
                       night_expected: int) -> dict:
        s = self.s
        # Night window as minutes after local midnight, e.g. '00:00' to '05:00' becomes 0 and 300.
        ns, ne = hhmm_to_minutes(s["analysis.night_start"]), hhmm_to_minutes(s["analysis.night_end"])
        # Start with every figure empty (None = "could not be worked out"), then fill in what the data allows.
        # Coverage = readings received / readings expected x 100, e.g. 90 of 96 -> 93.75%.
        m: dict = {"intervals_present": present, "intervals_expected": expected,
                   "coverage_pct": (100.0 * present / expected) if expected else 0.0,
                   "total_kwh": total_kwh, "avg_kw": None, "min_kw": None, "peak_kw": None, "peak_ts_utc": None,
                   "peak_time_local": None, "load_factor_pct": None, "night_baseload_kw": None}
        if points:
            ks = [k for _, k in points]
            # Average demand and peak come from the SAME points, so the load factor below compares like with like.
            # (fsum adds floats accurately, with less rounding drift than plain sum.)
            m["avg_kw"] = math.fsum(ks) / len(ks)
            m["min_kw"] = min(ks)
            # Hand-rolled "find the biggest" that also remembers WHEN. On a tie the earlier reading wins (strict >).
            # This is peak demand: the loudest moment of the concert, not the average volume.
            best_t, best_k = points[0]
            for t, k in points:
                if k > best_k:
                    best_t, best_k = t, k
            m["peak_kw"], m["peak_ts_utc"], m["peak_time_local"] = best_k, fmt_utc(best_t), hhmm(best_t, self.tz)
            # Load factor = average / peak x 100: how full a bus is on average vs at rush hour. E.g. average 60 kW, peak
            # 100 kW -> 60%. A low value means spiky use. Skipped when the peak is 0 (cannot divide by zero).
            if best_k > 0:
                m["load_factor_pct"] = 100.0 * m["avg_kw"] / best_k
            # Night baseload = the fridge hum: mean kW inside the night window, judged in local time.
            night = [k for t, k in points if ns <= minutes_of_day(t, self.tz) < ne]
            # Only trust it if at least half of the expected night readings exist; otherwise leave it None.
            if night_expected and len(night) >= 0.5 * night_expected:
                m["night_baseload_kw"] = math.fsum(night) / len(night)
        return m

    # ---------------------------------------------------------------- one day
    # The main routine for ONE local day. Steps: (1) work out which time slots SHOULD exist, (2) metrics and gaps for
    # each meter, (3) the building total, (4) compare with baselines and save, (5) run the anomaly rules and save
    # their flags. Recomputing a day wipes its old rows first, so it is safe to repeat. Returns the anomalies found.
    def compute_day(self, day: str) -> list[Anomaly]:
        s, conn, tz = self.s, self.conn, self.tz
        # ---- Step 1: what should this day contain? ----
        d = date.fromisoformat(day)
        day_type = s.day_type(d)
        # Every interval start (UTC) that belongs to this LOCAL day. Normally 96 at 15 minutes, but 92 on the spring
        # clock change and 100 on the autumn one. That is why we count slots instead of assuming 96.
        slots = day_slots(d, tz, s.interval_seconds)
        expected = len(slots)
        ns, ne = hhmm_to_minutes(s["analysis.night_start"]), hhmm_to_minutes(s["analysis.night_end"])
        # How many of those slots fall in the night window, so a partly missing night can be recognised later.
        night_expected = sum(1 for t in slots if ns <= minutes_of_day(t, tz) < ne)
        # Meters that existed on this day (the day lies between their first and last reading).
        relevant = [m for m, (a, b) in self.span.items() if a <= day <= b and m in self.meters]
        now = now_precise()

        # Wipe this day's old results first so recomputing never leaves stale rows behind. `with conn:` = one
        # all-or-nothing database transaction (saved together, or not at all).
        with conn:
            conn.execute("DELETE FROM daily_metrics WHERE day=?", (day,))
            conn.execute("DELETE FROM data_gaps WHERE day=?", (day,))
            conn.execute("DELETE FROM daily_bounds WHERE day=?", (day,))
        # No meter has data for this day: clear any old flags and stop.
        if not relevant:
            with conn:
                conn.execute("DELETE FROM anomalies WHERE day=?", (day,))
            return []

        # ---- Step 2: metrics and data gaps for each real meter ----
        # rows collects (scope, metrics, baseline, donor days) for every scope, to be saved in step 4.
        rows: list[tuple[str, dict, dict, list[str]]] = []   # scope, metrics, baseline, donors
        gaps: list[tuple] = []
        for m in sorted(relevant):
            data = self._meter_rows(m, day)
            # present = the slot times this meter actually reported; anything in `slots` not in here is a hole.
            present = {t for t, _, _ in data}
            # Daily energy = sum of the interval kWh actually received (the kWh column was filled at load time: kW x interval
            # minutes / 60, or the meter's own kWh). A meter with holes therefore reads low; coverage_pct is the warning.
            total = math.fsum(kwh for _, _, kwh in data) if data else None
            met = self._scope_metrics(self.scope_points(m, day), total, len(data), expected, night_expected)
            base, donors = self._baseline(m, d, day_type)
            rows.append((m, met, base, donors))
            # Walk every expected slot. A run of consecutive missing slots is one gap (run_start remembers where it began).
            # The extra None on the end of the list is a sentinel that closes a gap still open at midnight.
            run_start = None
            for i, t in enumerate(slots + [None]):  # type: ignore[list-item]
                missing = t is not None and t not in present
                if missing and run_start is None:
                    run_start = i
                if not missing and run_start is not None:
                    # A gap ends where the next present slot starts; if it runs to the end of the day, it ends one interval after the
                    # last slot.
                    end_t = slots[i] if i < expected else slots[-1] + timedelta(seconds=s.interval_seconds)
                    gaps.append((day, m, fmt_utc(slots[run_start]), fmt_utc(end_t), i - run_start))
                    run_start = None

        # ---- Step 3: the building total (only meters flagged include_in_total) ----
        # inc_rel = included meters that exist on this day; active = those that actually have readings.
        inc_rel = [m for m in relevant if self.meters[m]["include_in_total"]]
        active = self._included_active(day)
        if active:
            bt = self.scope_points(BUILDING, day)
            # Building kWh = sum of the active included meters' kWh. Unlike the peak, this is NOT limited to slots where
            # everyone reported.
            total = math.fsum(kwh for m in active for _, _, kwh in self._meter_rows(m, day))
            # Coverage is counted across ALL included meters (expected = slots x number of meters), so a silent meter lowers it.
            present_n = sum(len(self._meter_rows(m, day)) for m in inc_rel)
            met = self._scope_metrics(bt, total, present_n, expected * len(inc_rel), night_expected * 1)
            met["intervals_expected"] = expected * len(inc_rel)
            base, donors = self._baseline(BUILDING, d, day_type)
            # Insert at the front so the building row comes first.
            rows.insert(0, (BUILDING, met, base, donors))

        # ---- Step 3b: the day's energy range when readings are missing (outage.py) ----
        # With no gaps low = high = recorded. The anomaly rules use it so a day with missing readings is judged on what is certain
        # (e.g. "even the lowest possible total is 30% above typical"), not on the partial recorded total.
        bound_rows = outage.compute_day_bounds(self, day, d, day_type, slots, relevant, inc_rel, self.outage_params)
        bounds = {r[1]: r for r in bound_rows}      # scope -> (day, scope, recorded, low, high, missing, cause, method, donors, bounded)

        # ---- Step 4: compare with baselines, then save one daily_metrics row per scope ----
        # --- baselines and comparisons, then persist ------------------------
        scope_inputs: list[ScopeInput] = []
        for scope, met, base, donors in rows:
            br = bounds.get(scope)
            met["kwh_low"], met["kwh_high"], met["gap_slots"] = (br[3], br[4], br[5]) if br else (None, None, 0)
            # Attach the baseline figures to the metrics so they are saved alongside today's numbers.
            met["baseline_kwh"], met["baseline_peak_kw"], met["baseline_baseload_kw"] = base["kwh"], base["peak"], base["baseload"]
            met["baseline_days_used"] = base["days"]
            met["vs_baseline_pct"] = met["delta_kwh"] = met["peak_vs_baseline_pct"] = met["baseload_vs_baseline_pct"] = None
            # Percent versus baseline = (today / typical - 1) x 100. E.g. typical 2,200 kWh, today 2,750 kWh -> +25%.
            # Each comparison stays None when the baseline or today's figure is missing or zero (no dividing by zero).
            if base["kwh"] and met["total_kwh"] is not None and base["kwh"] > 0:
                met["vs_baseline_pct"] = (met["total_kwh"] / base["kwh"] - 1) * 100
                met["delta_kwh"] = met["total_kwh"] - base["kwh"]
            if base["peak"] and met["peak_kw"] is not None and base["peak"] > 0:
                met["peak_vs_baseline_pct"] = (met["peak_kw"] / base["peak"] - 1) * 100
            if base["baseload"] and met["night_baseload_kw"] is not None and base["baseload"] > 0:
                met["baseload_vs_baseline_pct"] = (met["night_baseload_kw"] / base["baseload"] - 1) * 100
            # Save this scope's row in daily_metrics: one ? placeholder per column, and the values tuple lists the values
            # in exactly the same order.
            with conn:
                conn.execute(
                    """INSERT INTO daily_metrics(day,scope,day_type,intervals_expected,intervals_present,coverage_pct,total_kwh,
                         avg_kw,min_kw,peak_kw,peak_ts_utc,peak_time_local,load_factor_pct,night_baseload_kw,baseline_kwh,
                         baseline_peak_kw,baseline_baseload_kw,baseline_days_used,vs_baseline_pct,delta_kwh,
                         peak_vs_baseline_pct,baseload_vs_baseline_pct,computed_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (day, scope, day_type, met["intervals_expected"], met["intervals_present"], met["coverage_pct"],
                     met["total_kwh"], met["avg_kw"], met["min_kw"], met["peak_kw"], met["peak_ts_utc"],
                     met["peak_time_local"], met["load_factor_pct"], met["night_baseload_kw"], base["kwh"], base["peak"],
                     base["baseload"], base["days"], met["vs_baseline_pct"], met["delta_kwh"],
                     met["peak_vs_baseline_pct"], met["baseload_vs_baseline_pct"], now))
            # A friendly name for messages, and the typical-day curve (only available when a baseline exists).
            label = "The building" if scope == BUILDING else self.meters[scope]["label"]
            typical = self._typical_profile(scope, donors) if base["kwh"] is not None else None
            is_b = scope == BUILDING
            # Bundle everything the anomaly rules need for this scope. check_ratio_rules is off for the building row when only
            # one meter is included (it would just repeat that meter's flags); check_data_rules (coverage, flatline) applies
            # to real meters only, not the building.
            scope_inputs.append(ScopeInput(
                scope=scope, label=label, metrics=met, points=self.scope_points(scope, day), typical=typical,
                check_ratio_rules=(not is_b) or len(active) > 1, check_data_rules=not is_b, is_building=is_b))
        # Save the gaps found in step 2.
        with conn:
            conn.executemany("INSERT INTO data_gaps(day,meter_id,start_ts_utc,end_ts_utc,intervals) VALUES(?,?,?,?,?)", gaps)
            # Energy range for the day (computed above, before the anomaly rules needed it).
            conn.executemany(outage.INSERT_SQL, bound_rows)

        # ---- Step 5: run the smoke alarm and save what it finds ----
        # day_bounds = local midnight to the next local midnight, as UTC (23 or 25 hours long on clock-change days).
        start, end = day_bounds(d, tz)
        found = detect(day, day_type, scope_inputs, s, start, end, slots)
        self._persist_anomalies(day, found, now)
        return found

    # Make the `anomalies` table match today's findings. Flags no longer found are deleted; flags still found are
    # updated in place (an "upsert"), and the update leaves the status / acknowledgement columns alone, so notes a
    # person added to a flag survive a recompute.
    def _persist_anomalies(self, day: str, found: list[Anomaly], now: str) -> None:
        conn = self.conn
        # A flag's identity = (scope, rule, start time). Two runs that find the same thing produce the same key.
        keys = {(a.scope, a.rule, fmt_utc(a.start)) for a in found}
        with conn:
            # First delete stored flags that this run no longer produces.
            for row in conn.execute("SELECT id, scope, rule, start_ts_utc FROM anomalies WHERE day=?", (day,)).fetchall():
                if (row["scope"], row["rule"], row["start_ts_utc"]) not in keys:
                    conn.execute("DELETE FROM anomalies WHERE id=?", (row["id"],))
            # Then insert each flag; if one with the same (day, scope, rule, start) already exists, update its numbers and
            # text instead of adding a duplicate.
            for a in found:
                conn.execute(
                    """INSERT INTO anomalies(day,scope,rule,category,severity,start_ts_utc,end_ts_utc,start_local,end_local,all_day,
                         duration_hours,observed,expected,threshold,deviation_pct,unit,message,detected_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(day,scope,rule,start_ts_utc) DO UPDATE SET
                         category=excluded.category, severity=excluded.severity, end_ts_utc=excluded.end_ts_utc,
                         start_local=excluded.start_local, end_local=excluded.end_local, all_day=excluded.all_day,
                         duration_hours=excluded.duration_hours, observed=excluded.observed, expected=excluded.expected,
                         threshold=excluded.threshold, deviation_pct=excluded.deviation_pct, unit=excluded.unit,
                         message=excluded.message, detected_at=excluded.detected_at""",
                    (day, a.scope, a.rule, a.category, a.severity, fmt_utc(a.start), fmt_utc(a.end), a.start_local,
                     a.end_local, int(a.all_day), a.duration_hours, a.observed, a.expected, a.threshold,
                     a.deviation_pct, a.unit, a.message, now))


# ------------------------------------------------------------------------------ public API
# Every local day that has at least one reading, oldest first.
def data_days(conn: sqlite3.Connection) -> list[str]:
    return [r["day"] for r in conn.execute("SELECT DISTINCT day FROM readings ORDER BY day")]


def analyse_days(conn: sqlite3.Connection, settings: Settings, days: Iterable[str]) -> list[str]:
    """Recompute the given days in chronological order (baselines need earlier days first)."""
    # One Analyzer for the whole run so its caches are reused. Sorting matters: baselines read earlier days' results.
    az = Analyzer(conn, settings)
    done = []
    for day in sorted(set(days)):
        az.compute_day(day)
        done.append(day)
    return done


# Recompute every day (e.g. after a bulk import).
def analyse_all(conn: sqlite3.Connection, settings: Settings) -> list[str]:
    return analyse_days(conn, settings, data_days(conn))


# Why later days too: changing a day changes the baselines of the days after it, up to baseline_days ahead. E.g.
# a new Oct 1 with a 28-day window -> refresh Oct 1 to Oct 29 (those that have data).
def days_to_refresh(conn: sqlite3.Connection, settings: Settings, changed: Iterable[str]) -> list[str]:
    """Changed days plus later days whose baselines could depend on them."""
    changed = sorted(set(changed))
    if not changed:
        return []
    lo = changed[0]
    hi = (date.fromisoformat(changed[-1]) + timedelta(days=settings["analysis.baseline_days"])).isoformat()
    return [d for d in data_days(conn) if lo <= d <= hi]
