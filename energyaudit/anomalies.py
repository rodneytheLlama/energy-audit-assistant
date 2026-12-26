"""Rule-based anomaly detection.

Every rule is a plain threshold on a number that is already stored in the database, so
each flag can be explained in one sentence and re-checked by hand.  Thresholds live in
``config/settings.toml`` ([anomaly]) and in Admin > Settings.

Rules
-----
daily_energy_high / daily_energy_low   day's kWh vs the median of comparable recent days
peak_demand_high                       day's peak kW vs the median peak of comparable days
peak_limit_exceeded                    building peak above an absolute kW limit (optional)
interval_spike                         kW at a time of day vs the typical kW at that time of day
night_baseload_high                    average overnight kW vs typical overnight kW
flatline                               a meter repeating the identical value (stuck / frozen)
low_coverage                           too many expected readings missing for the day
"""
# WHERE THIS FITS: the smoke alarm. analysis.py has already weighed each day and saved the numbers; detect() takes
# those numbers and asks "is any of this unusual enough to ring?". It never touches the database or the AI.
# WHAT GOES IN, WHAT COMES OUT: IN = one ScopeInput per meter (plus the building) holding that day's metrics, kW
# points and typical-day curve, and the thresholds from Settings. OUT = a list of Anomaly objects; analysis.py
# saves them and the summary writer and web pages read them later.
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from . import fmt
from .settings import Settings
from .timeutil import hhmm, hhmm_to_minutes, minutes_of_day

# Catalogue of rule names -> plain title, category (energy / demand / data) and the "what to do next" advice shown
# to staff. To add a rule: add it here, then raise it from detect() below.
RULES: dict[str, dict[str, str]] = {
    "daily_energy_high": {"title": "Daily energy high", "category": "energy",
                          "advice": "Check whether heating, cooling or equipment ran longer or harder than usual."},
    "daily_energy_low": {"title": "Daily energy low", "category": "energy",
                         "advice": "Check the meter and supply; unusually low use can mean an outage or a faulty meter."},
    "peak_demand_high": {"title": "Peak demand high", "category": "demand",
                         "advice": "Look at what switched on around the peak; staggering the start-up of large plant lowers peaks."},
    "peak_limit_exceeded": {"title": "Demand limit exceeded", "category": "demand",
                            "advice": "Review what was running at the peak; repeated breaches can raise capacity or tariff charges."},
    "interval_spike": {"title": "Demand spike", "category": "demand",
                       "advice": "Find out what started at that time (plant, lab equipment, an event) and whether it was planned."},
    "night_baseload_high": {"title": "Overnight baseload high", "category": "energy",
                            "advice": "Walk the building or check controls for HVAC, lighting or equipment left running out of hours."},
    "flatline": {"title": "Possible stuck meter", "category": "data",
                 "advice": "Check the meter and its communications link; a frozen meter hides real consumption."},
    "low_coverage": {"title": "Incomplete data", "category": "data",
                     "advice": "Ask for a fresh export covering the missing period so the day can be fully assessed."},
}


# One flag raised by a rule: what (rule), where (scope), when (start/end), the numbers (observed vs expected vs
# threshold) and a ready-written sentence. start/end are UTC; start_local/end_local are for display.
@dataclass
class Anomaly:
    day: str
    scope: str
    rule: str
    severity: str
    start: datetime          # UTC
    end: datetime            # UTC, exclusive
    start_local: str
    end_local: str
    all_day: bool
    duration_hours: float
    # observed = what we measured; expected = the typical value; threshold = the line that was crossed;
    # deviation_pct = how far observed is from expected, in percent (negative = below).
    observed: float | None
    expected: float | None
    threshold: float | None
    deviation_pct: float | None
    unit: str
    message: str

    @property
    def category(self) -> str:
        return RULES[self.rule]["category"]


# Everything detect() needs to know about one scope (a meter, or the building) for one day. analysis.py fills it in.
@dataclass
class ScopeInput:
    scope: str
    label: str
    metrics: dict[str, Any]                       # daily_metrics values for this scope
    points: list[tuple[datetime, float]]          # (interval start UTC, kW), ascending
    typical: dict[str, float] | None              # 'HH:MM' -> typical kW, or None if no baseline
    check_ratio_rules: bool                       # False for the building row when it duplicates a single meter
    check_data_rules: bool                        # coverage / flatline (real meters only)
    is_building: bool = False


# Ratio -> severity. E.g. with warn = 1.25 and critical = 1.5: ratio 1.30 -> "warning", 1.60 -> "critical",
# 1.10 -> None (no flag).
def _sev_high(ratio: float, warn: float, crit: float) -> str | None:
    if ratio >= crit:
        return "critical"
    if ratio >= warn:
        return "warning"
    return None


# Runs every rule over every scope for one day. The pattern throughout: ratio = today's number / typical number,
# then compare with a warn line and a critical line from settings. Worked example: typical day 2,200 kWh and warn
# 1.25 -> a warning at 2,750 kWh. No baseline (a new system) -> the ratio rules are quietly skipped.
def detect(day: str, day_type: str, scopes: list[ScopeInput], s: Settings,
           day_start: datetime, day_end: datetime, slots: list[datetime]) -> list[Anomaly]:
    tz = s.tz
    ih = s.interval_hours
    # One interval (e.g. 15 minutes) as a timedelta: used to find "the next slot" and to turn a slot's start into its end.
    step = timedelta(seconds=s.interval_seconds)
    out: list[Anomaly] = []
    all_hours = (day_end - day_start).total_seconds() / 3600.0
    ns, ne = hhmm_to_minutes(s["analysis.night_start"]), hhmm_to_minutes(s["analysis.night_end"])

    # Small helper that builds an Anomaly and adds it to `out`, filling in the local times and the duration for us.
    def mk(sc: ScopeInput, rule: str, sev: str, start: datetime, end: datetime, all_day: bool,
           obs, exp, thr, dev, unit: str, msg: str) -> None:
        out.append(Anomaly(day, sc.scope, rule, sev, start, end, hhmm(start, tz), hhmm(end, tz), all_day,
                           (end - start).total_seconds() / 3600.0, obs, exp, thr, dev, unit, msg))

    # Go through each meter, and the building, one at a time.
    for sc in scopes:
        m, lab = sc.metrics, sc.label
        # ------------------------------------------------------------ ratio rules
        # Ratio rules compare today with the baseline, so they need one: without a baseline the base_* values are None
        # and the rule is skipped.
        if sc.check_ratio_rules:
            base_kwh, base_peak, base_load = m.get("baseline_kwh"), m.get("baseline_peak_kw"), m.get("baseline_baseload_kw")
            total, peak = m.get("total_kwh"), m.get("peak_kw")
            # Don't judge the day's TOTAL when many readings are missing: a half-empty day would look falsely "low".
            cov_ok = m["coverage_pct"] >= s["data.min_coverage_pct"]
            if base_kwh and base_kwh > 0 and total is not None and m.get("gap_slots"):
                # Readings are missing: judge the day on its energy RANGE (outage.py), flagging only what is certain. "High" needs even
                # the lowest possible total to be high; "low" needs even the highest possible total to be low (impossible when no
                # upper bound exists). Anything in between is uncertain, so no energy flag; the data-quality rules and the summary
                # report the range instead.
                lo_b, hi_b = m.get("kwh_low"), m.get("kwh_high")
                sev = _sev_high(lo_b / base_kwh, s["anomaly.daily_high_warn"], s["anomaly.daily_high_critical"]) if lo_b is not None else None
                if sev:
                    dev = (lo_b / base_kwh - 1) * 100
                    mk(sc, "daily_energy_high", sev, day_start, day_end, True, lo_b, base_kwh, base_kwh * s["anomaly.daily_high_warn"], dev, "kWh",
                       f"{lab} used at least {fmt.kwh(lo_b)} kWh (readings were missing), {fmt.pct(dev)}% above its typical {day_type} level of {fmt.kwh(base_kwh)} kWh.")
                elif hi_b is not None:
                    r_hi = hi_b / base_kwh
                    sev_low = "critical" if r_hi <= s["anomaly.daily_low_critical"] else "warning" if r_hi <= s["anomaly.daily_low_warn"] else None
                    if sev_low:
                        dev = (1 - r_hi) * 100
                        mk(sc, "daily_energy_low", sev_low, day_start, day_end, True, hi_b, base_kwh, base_kwh * s["anomaly.daily_low_warn"], -dev, "kWh",
                           f"{lab} used at most {fmt.kwh(hi_b)} kWh (readings were missing), {fmt.pct(dev)}% below its typical {day_type} level of {fmt.kwh(base_kwh)} kWh.")
            elif base_kwh and base_kwh > 0 and total is not None and cov_ok:
                # Daily energy: today / typical. 1.30 means 30% above typical.
                ratio = total / base_kwh
                sev = _sev_high(ratio, s["anomaly.daily_high_warn"], s["anomaly.daily_high_critical"])
                if sev:
                    dev = (ratio - 1) * 100
                    mk(sc, "daily_energy_high", sev, day_start, day_end, True, total, base_kwh,
                       base_kwh * s["anomaly.daily_high_warn"], dev, "kWh",
                       f"{lab} used {fmt.kwh(total)} kWh, {fmt.pct(dev)}% above its typical {day_type} level of {fmt.kwh(base_kwh)} kWh.")
                else:
                    # Not high, so check the other direction: unusually LOW use can mean an outage or a faulty meter. These low
                    # thresholds are ratios below 1, e.g. a low-warn of 0.7 means "under 70% of typical".
                    sev_low = None
                    if ratio <= s["anomaly.daily_low_critical"]:
                        sev_low = "critical"
                    elif ratio <= s["anomaly.daily_low_warn"]:
                        sev_low = "warning"
                    if sev_low:
                        # dev = how far below typical, as a positive percent for the message; it is stored as a negative number.
                        dev = (1 - ratio) * 100
                        mk(sc, "daily_energy_low", sev_low, day_start, day_end, True, total, base_kwh,
                           base_kwh * s["anomaly.daily_low_warn"], -dev, "kWh",
                           f"{lab} used {fmt.kwh(total)} kWh, {fmt.pct(dev)}% below its typical {day_type} level of {fmt.kwh(base_kwh)} kWh.")
            # Peak demand: the same idea applied to the day's highest kW (the loudest moment of the concert).
            if base_peak and base_peak > 0 and peak is not None:
                ratio = peak / base_peak
                sev = _sev_high(ratio, s["anomaly.peak_high_warn"], s["anomaly.peak_high_critical"])
                if sev:
                    # Turn the stored peak timestamp text back into a UTC datetime; the flag lasts one interval from that moment.
                    pts = datetime.strptime(m["peak_ts_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=day_start.tzinfo)
                    dev = (ratio - 1) * 100
                    mk(sc, "peak_demand_high", sev, pts, pts + step, False, peak, base_peak,
                       base_peak * s["anomaly.peak_high_warn"], dev, "kW",
                       f"{lab} peaked at {fmt.kw(peak)} kW at {hhmm(pts, tz)}, {fmt.pct(dev)}% above its typical peak of {fmt.kw(base_peak)} kW.")
            # overnight baseload
            # Only the points inside the night window (local time), so the message can say when the high overnight use
            # started and ended. This is the baseload rule: has the fridge hum got louder than usual?
            night_pts = [(t, k) for t, k in sc.points if ns <= minutes_of_day(t, tz) < ne]
            if base_load and base_load > 0 and m.get("night_baseload_kw") is not None and night_pts:
                load = m["night_baseload_kw"]
                ratio = load / base_load
                sev = _sev_high(ratio, s["anomaly.baseload_warn"], s["anomaly.baseload_critical"])
                if sev:
                    w_start = night_pts[0][0]
                    w_end = night_pts[-1][0] + step
                    dev = (ratio - 1) * 100
                    mk(sc, "night_baseload_high", sev, w_start, w_end, False, load, base_load,
                       base_load * s["anomaly.baseload_warn"], dev, "kW",
                       f"Overnight demand on {lab} averaged {fmt.kw(load)} kW ({hhmm(w_start, tz)} to {hhmm(w_end, tz)}), "
                       f"{fmt.pct(dev)}% above the typical {fmt.kw(base_load)} kW.")
            # interval spikes
            # Spike rule: compare each reading with the typical kW for the SAME time of day. Needs the typical-day curve
            # (None when there is no baseline). Three passes: find high readings, group neighbours into runs, keep long runs.
            if sc.typical:
                warn, crit = s["anomaly.spike_warn"], s["anomaly.spike_critical"]
                min_ex, min_len = s["anomaly.spike_min_excess_kw"], s["anomaly.spike_min_intervals"]
                flagged: list[tuple[datetime, float, float]] = []
                # A reading counts only if BOTH (a) it is at least `warn` x typical and (b) it exceeds typical by at least
                # spike_min_excess_kw. Part (b) stops tiny wobbles on a small load from ringing the alarm. E.g. typical 10 kW,
                # warn 1.5x, min excess 5 kW: 16 kW counts (1.6x and +6 kW); 14 kW does not (only +4 kW).
                for t, k in sc.points:
                    typ = sc.typical.get(hhmm(t, tz))
                    # Skip times with no typical value, or a near-zero one (a ratio against ~0 means nothing).
                    if typ is None or typ < 0.1:
                        continue
                    if k >= typ * warn and k - typ >= min_ex:
                        flagged.append((t, k, typ))
                # Group consecutive flagged readings: if one starts exactly one interval after the previous, it extends the
                # current run; otherwise it starts a new run.
                runs: list[list[tuple[datetime, float, float]]] = []
                for f in flagged:
                    if runs and f[0] - runs[-1][-1][0] == step:
                        runs[-1].append(f)
                    else:
                        runs.append([f])
                for run in runs:
                    # A single blip is ignored: a spike must last at least spike_min_intervals readings.
                    if len(run) < min_len:
                        continue
                    # Describe the run by its biggest reading. Severity is "critical" if ANY reading in it reached the critical ratio.
                    t_max, k_max, typ_max = max(run, key=lambda x: x[1])
                    worst = max(k / typ for _, k, typ in run)
                    sev = "critical" if worst >= crit else "warning"
                    st, en = run[0][0], run[-1][0] + step
                    dev = (k_max / typ_max - 1) * 100
                    mk(sc, "interval_spike", sev, st, en, False, k_max, typ_max, typ_max * warn, dev, "kW",
                       f"{lab} demand reached {fmt.kw(k_max)} kW between {hhmm(st, tz)} and {hhmm(en, tz)}, "
                       f"{fmt.pct(dev)}% above the {fmt.kw(typ_max)} kW typical for that time of day.")

        # ------------------------------------------------------- absolute peak limit
        # Optional hard cap on the building's peak kW; 0 or less switches it off. It needs no baseline, just a fixed line,
        # so a breach is always "critical".
        limit = s["anomaly.peak_kw_limit"]
        if sc.is_building and limit > 0 and m.get("peak_kw") is not None and m["peak_kw"] > limit:
            pts = datetime.strptime(m["peak_ts_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=day_start.tzinfo)
            dev = (m["peak_kw"] / limit - 1) * 100
            mk(sc, "peak_limit_exceeded", "critical", pts, pts + step, False, m["peak_kw"], limit, limit, dev, "kW",
               f"{lab} peaked at {fmt.kw(m['peak_kw'])} kW at {hhmm(pts, tz)}, {fmt.pct(dev)}% above the configured limit of {fmt.kw(limit)} kW.")

        # ----------------------------------------------------------- data rules
        # Data-quality rules: can we trust the readings themselves? Real meters only (the building row is skipped).
        if sc.check_data_rules:
            cov = m["coverage_pct"]
            if cov < s["data.min_coverage_pct"]:
                # Below the minimum coverage -> flag. Under 50% is critical, otherwise warning. E.g. 40 of 96 intervals = 41.7%.
                sev = "critical" if cov < 50 else "warning"
                mk(sc, "low_coverage", sev, day_start, day_end, True, cov, 100.0, s["data.min_coverage_pct"], cov - 100.0, "%",
                   f"{lab} delivered {fmt.pct(cov)}% of the expected readings ({m['intervals_present']} of {m['intervals_expected']} intervals).")
            # Flatline rule: a real meter's kW wobbles a little every interval, so the identical value many times in a row
            # suggests a frozen meter. Values below flatline_ignore_below_kw are ignored (a quiet load can sit flat honestly).
            n_flat = s["anomaly.flatline_intervals"]
            ignore = s["anomaly.flatline_ignore_below_kw"]
            # run = the current streak of identical readings.
            run: list[tuple[datetime, float]] = []

            # Called when a streak ends: if it was long enough (>= flatline_intervals) record one warning. `run=run` binds
            # this scope's list at definition time, since `run` is created afresh for each scope.
            def flush(run=run) -> None:
                if len(run) >= n_flat and run[0][1] >= ignore:
                    st, en = run[0][0], run[-1][0] + step
                    mk(sc, "flatline", "warning", st, en, False, run[0][1], None, float(n_flat), None, "kW",
                       f"{lab} reported the same value ({fmt.kw(run[0][1])} kW) for {len(run)} consecutive intervals "
                       f"({hhmm(st, tz)} to {hhmm(en, tz)}); the meter may be stuck.")

            # Extend the streak when the next reading is exactly one interval later and (almost) identical (1e-9 tolerance
            # for float noise). Otherwise close the streak, then start a new one.
            for t, k in sc.points:
                if run and t - run[-1][0] == step and abs(k - run[-1][1]) <= 1e-9:
                    run.append((t, k))
                else:
                    flush()
                    run.clear()
                    run.append((t, k))
            # Close any streak still open at the end of the day.
            flush()
    return out
