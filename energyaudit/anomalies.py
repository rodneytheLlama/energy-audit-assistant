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
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from . import fmt
from .settings import Settings
from .timeutil import hhmm, hhmm_to_minutes, minutes_of_day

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
    observed: float | None
    expected: float | None
    threshold: float | None
    deviation_pct: float | None
    unit: str
    message: str

    @property
    def category(self) -> str:
        return RULES[self.rule]["category"]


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


def _sev_high(ratio: float, warn: float, crit: float) -> str | None:
    if ratio >= crit:
        return "critical"
    if ratio >= warn:
        return "warning"
    return None


def detect(day: str, day_type: str, scopes: list[ScopeInput], s: Settings,
           day_start: datetime, day_end: datetime, slots: list[datetime]) -> list[Anomaly]:
    tz = s.tz
    ih = s.interval_hours
    step = timedelta(seconds=s.interval_seconds)
    out: list[Anomaly] = []
    all_hours = (day_end - day_start).total_seconds() / 3600.0
    ns, ne = hhmm_to_minutes(s["analysis.night_start"]), hhmm_to_minutes(s["analysis.night_end"])

    def mk(sc: ScopeInput, rule: str, sev: str, start: datetime, end: datetime, all_day: bool,
           obs, exp, thr, dev, unit: str, msg: str) -> None:
        out.append(Anomaly(day, sc.scope, rule, sev, start, end, hhmm(start, tz), hhmm(end, tz), all_day,
                           (end - start).total_seconds() / 3600.0, obs, exp, thr, dev, unit, msg))

    for sc in scopes:
        m, lab = sc.metrics, sc.label
        # ------------------------------------------------------------ ratio rules
        if sc.check_ratio_rules:
            base_kwh, base_peak, base_load = m.get("baseline_kwh"), m.get("baseline_peak_kw"), m.get("baseline_baseload_kw")
            total, peak = m.get("total_kwh"), m.get("peak_kw")
            cov_ok = m["coverage_pct"] >= s["data.min_coverage_pct"]
            if base_kwh and base_kwh > 0 and total is not None and cov_ok:
                ratio = total / base_kwh
                sev = _sev_high(ratio, s["anomaly.daily_high_warn"], s["anomaly.daily_high_critical"])
                if sev:
                    dev = (ratio - 1) * 100
                    mk(sc, "daily_energy_high", sev, day_start, day_end, True, total, base_kwh,
                       base_kwh * s["anomaly.daily_high_warn"], dev, "kWh",
                       f"{lab} used {fmt.kwh(total)} kWh, {fmt.pct(dev)}% above its typical {day_type} level of {fmt.kwh(base_kwh)} kWh.")
                else:
                    sev_low = None
                    if ratio <= s["anomaly.daily_low_critical"]:
                        sev_low = "critical"
                    elif ratio <= s["anomaly.daily_low_warn"]:
                        sev_low = "warning"
                    if sev_low:
                        dev = (1 - ratio) * 100
                        mk(sc, "daily_energy_low", sev_low, day_start, day_end, True, total, base_kwh,
                           base_kwh * s["anomaly.daily_low_warn"], -dev, "kWh",
                           f"{lab} used {fmt.kwh(total)} kWh, {fmt.pct(dev)}% below its typical {day_type} level of {fmt.kwh(base_kwh)} kWh.")
            if base_peak and base_peak > 0 and peak is not None:
                ratio = peak / base_peak
                sev = _sev_high(ratio, s["anomaly.peak_high_warn"], s["anomaly.peak_high_critical"])
                if sev:
                    pts = datetime.strptime(m["peak_ts_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=day_start.tzinfo)
                    dev = (ratio - 1) * 100
                    mk(sc, "peak_demand_high", sev, pts, pts + step, False, peak, base_peak,
                       base_peak * s["anomaly.peak_high_warn"], dev, "kW",
                       f"{lab} peaked at {fmt.kw(peak)} kW at {hhmm(pts, tz)}, {fmt.pct(dev)}% above its typical peak of {fmt.kw(base_peak)} kW.")
            # overnight baseload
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
            if sc.typical:
                warn, crit = s["anomaly.spike_warn"], s["anomaly.spike_critical"]
                min_ex, min_len = s["anomaly.spike_min_excess_kw"], s["anomaly.spike_min_intervals"]
                flagged: list[tuple[datetime, float, float]] = []
                for t, k in sc.points:
                    typ = sc.typical.get(hhmm(t, tz))
                    if typ is None or typ < 0.1:
                        continue
                    if k >= typ * warn and k - typ >= min_ex:
                        flagged.append((t, k, typ))
                runs: list[list[tuple[datetime, float, float]]] = []
                for f in flagged:
                    if runs and f[0] - runs[-1][-1][0] == step:
                        runs[-1].append(f)
                    else:
                        runs.append([f])
                for run in runs:
                    if len(run) < min_len:
                        continue
                    t_max, k_max, typ_max = max(run, key=lambda x: x[1])
                    worst = max(k / typ for _, k, typ in run)
                    sev = "critical" if worst >= crit else "warning"
                    st, en = run[0][0], run[-1][0] + step
                    dev = (k_max / typ_max - 1) * 100
                    mk(sc, "interval_spike", sev, st, en, False, k_max, typ_max, typ_max * warn, dev, "kW",
                       f"{lab} demand reached {fmt.kw(k_max)} kW between {hhmm(st, tz)} and {hhmm(en, tz)}, "
                       f"{fmt.pct(dev)}% above the {fmt.kw(typ_max)} kW typical for that time of day.")

        # ------------------------------------------------------- absolute peak limit
        limit = s["anomaly.peak_kw_limit"]
        if sc.is_building and limit > 0 and m.get("peak_kw") is not None and m["peak_kw"] > limit:
            pts = datetime.strptime(m["peak_ts_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=day_start.tzinfo)
            dev = (m["peak_kw"] / limit - 1) * 100
            mk(sc, "peak_limit_exceeded", "critical", pts, pts + step, False, m["peak_kw"], limit, limit, dev, "kW",
               f"{lab} peaked at {fmt.kw(m['peak_kw'])} kW at {hhmm(pts, tz)}, {fmt.pct(dev)}% above the configured limit of {fmt.kw(limit)} kW.")

        # ----------------------------------------------------------- data rules
        if sc.check_data_rules:
            cov = m["coverage_pct"]
            if cov < s["data.min_coverage_pct"]:
                sev = "critical" if cov < 50 else "warning"
                mk(sc, "low_coverage", sev, day_start, day_end, True, cov, 100.0, s["data.min_coverage_pct"], cov - 100.0, "%",
                   f"{lab} delivered {fmt.pct(cov)}% of the expected readings ({m['intervals_present']} of {m['intervals_expected']} intervals).")
            n_flat = s["anomaly.flatline_intervals"]
            ignore = s["anomaly.flatline_ignore_below_kw"]
            run: list[tuple[datetime, float]] = []

            def flush(run=run) -> None:
                if len(run) >= n_flat and run[0][1] >= ignore:
                    st, en = run[0][0], run[-1][0] + step
                    mk(sc, "flatline", "warning", st, en, False, run[0][1], None, float(n_flat), None, "kW",
                       f"{lab} reported the same value ({fmt.kw(run[0][1])} kW) for {len(run)} consecutive intervals "
                       f"({hhmm(st, tz)} to {hhmm(en, tz)}); the meter may be stuck.")

            for t, k in sc.points:
                if run and t - run[-1][0] == step and abs(k - run[-1][1]) <= 1e-9:
                    run.append((t, k))
                else:
                    flush()
                    run.clear()
                    run.append((t, k))
            flush()
    return out
