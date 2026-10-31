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
from __future__ import annotations

import math
import sqlite3
import statistics
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Iterable

from .anomalies import Anomaly, ScopeInput, detect
from .db import now_precise
from .settings import Settings
from .timeutil import day_bounds, day_slots, fmt_utc, hhmm, minutes_of_day, parse_utc, hhmm_to_minutes

BUILDING = "__BUILDING__"
Point = tuple[datetime, float]


def _median(xs: list[float]) -> float | None:
    return statistics.median(xs) if xs else None


class Analyzer:
    def __init__(self, conn: sqlite3.Connection, settings: Settings):
        self.conn, self.s = conn, settings
        self.tz = settings.tz
        self.meters = {r["meter_id"]: dict(r) for r in conn.execute("SELECT * FROM meters")}
        self.span = {r["meter_id"]: (r["a"], r["b"]) for r in conn.execute(
            "SELECT meter_id, MIN(day) a, MAX(day) b FROM readings GROUP BY meter_id")}
        self._kwh: dict[tuple[str, str], list[tuple[datetime, float, float]]] = {}
        self._pts: dict[tuple[str, str], list[Point]] = {}

    # ---------------------------------------------------------------- data access
    def _meter_rows(self, meter: str, day: str) -> list[tuple[datetime, float, float]]:
        key = (meter, day)
        if key not in self._kwh:
            self._kwh[key] = [(parse_utc(r["ts_utc"]), r["kw"], r["kwh"]) for r in self.conn.execute(
                "SELECT ts_utc, kw, kwh FROM readings WHERE meter_id=? AND day=? ORDER BY ts_utc", (meter, day))]
        return self._kwh[key]

    def _included_active(self, day: str) -> list[str]:
        return [m for m, meta in self.meters.items() if meta["include_in_total"] and self._meter_rows(m, day)]

    def scope_points(self, scope: str, day: str) -> list[Point]:
        """kW series for a meter, or the aligned building total (all active included meters present)."""
        key = (scope, day)
        if key in self._pts:
            return self._pts[key]
        if scope != BUILDING:
            pts = [(t, k) for t, k, _ in self._meter_rows(scope, day)]
        else:
            active = self._included_active(day)
            acc: dict[datetime, float] = defaultdict(float)
            cnt: dict[datetime, int] = defaultdict(int)
            for m in active:
                for t, k, _ in self._meter_rows(m, day):
                    acc[t] += k
                    cnt[t] += 1
            pts = [(t, acc[t]) for t in sorted(acc) if cnt[t] == len(active)]
        self._pts[key] = pts
        return pts

    # ---------------------------------------------------------------- baselines
    def _baseline(self, scope: str, d: date, day_type: str) -> tuple[dict, list[str]]:
        s = self.s
        lo = (d - timedelta(days=s["analysis.baseline_days"])).isoformat()
        rows = self.conn.execute(
            """SELECT day, total_kwh, peak_kw, night_baseload_kw FROM daily_metrics
               WHERE scope=? AND day>=? AND day<? AND day_type=? AND coverage_pct>=? AND total_kwh IS NOT NULL
               ORDER BY day""", (scope, lo, d.isoformat(), day_type, s["data.min_coverage_pct"])).fetchall()
        n = len(rows)
        if n < s["analysis.min_baseline_days"]:
            return {"kwh": None, "peak": None, "baseload": None, "days": n}, []
        return ({"kwh": _median([r["total_kwh"] for r in rows]),
                 "peak": _median([r["peak_kw"] for r in rows if r["peak_kw"] is not None]),
                 "baseload": _median([r["night_baseload_kw"] for r in rows if r["night_baseload_kw"] is not None]),
                 "days": n}, [r["day"] for r in rows])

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
    def _scope_metrics(self, points: list[Point], total_kwh: float | None, present: int, expected: int,
                       night_expected: int) -> dict:
        s = self.s
        ns, ne = hhmm_to_minutes(s["analysis.night_start"]), hhmm_to_minutes(s["analysis.night_end"])
        m: dict = {"intervals_present": present, "intervals_expected": expected,
                   "coverage_pct": (100.0 * present / expected) if expected else 0.0,
                   "total_kwh": total_kwh, "avg_kw": None, "min_kw": None, "peak_kw": None, "peak_ts_utc": None,
                   "peak_time_local": None, "load_factor_pct": None, "night_baseload_kw": None}
        if points:
            ks = [k for _, k in points]
            m["avg_kw"] = math.fsum(ks) / len(ks)
            m["min_kw"] = min(ks)
            best_t, best_k = points[0]
            for t, k in points:
                if k > best_k:
                    best_t, best_k = t, k
            m["peak_kw"], m["peak_ts_utc"], m["peak_time_local"] = best_k, fmt_utc(best_t), hhmm(best_t, self.tz)
            if best_k > 0:
                m["load_factor_pct"] = 100.0 * m["avg_kw"] / best_k
            night = [k for t, k in points if ns <= minutes_of_day(t, self.tz) < ne]
            if night_expected and len(night) >= 0.5 * night_expected:
                m["night_baseload_kw"] = math.fsum(night) / len(night)
        return m

    # ---------------------------------------------------------------- one day
    def compute_day(self, day: str) -> list[Anomaly]:
        s, conn, tz = self.s, self.conn, self.tz
        d = date.fromisoformat(day)
        day_type = s.day_type(d)
        slots = day_slots(d, tz, s.interval_seconds)
        expected = len(slots)
        ns, ne = hhmm_to_minutes(s["analysis.night_start"]), hhmm_to_minutes(s["analysis.night_end"])
        night_expected = sum(1 for t in slots if ns <= minutes_of_day(t, tz) < ne)
        relevant = [m for m, (a, b) in self.span.items() if a <= day <= b and m in self.meters]
        now = now_precise()

        with conn:
            conn.execute("DELETE FROM daily_metrics WHERE day=?", (day,))
            conn.execute("DELETE FROM data_gaps WHERE day=?", (day,))
        if not relevant:
            with conn:
                conn.execute("DELETE FROM anomalies WHERE day=?", (day,))
            return []

        rows: list[tuple[str, dict, dict, list[str]]] = []   # scope, metrics, baseline, donors
        gaps: list[tuple] = []
        for m in sorted(relevant):
            data = self._meter_rows(m, day)
            present = {t for t, _, _ in data}
            total = math.fsum(kwh for _, _, kwh in data) if data else None
            met = self._scope_metrics(self.scope_points(m, day), total, len(data), expected, night_expected)
            base, donors = self._baseline(m, d, day_type)
            rows.append((m, met, base, donors))
            run_start = None
            for i, t in enumerate(slots + [None]):  # type: ignore[list-item]
                missing = t is not None and t not in present
                if missing and run_start is None:
                    run_start = i
                if not missing and run_start is not None:
                    end_t = slots[i] if i < expected else slots[-1] + timedelta(seconds=s.interval_seconds)
                    gaps.append((day, m, fmt_utc(slots[run_start]), fmt_utc(end_t), i - run_start))
                    run_start = None

        inc_rel = [m for m in relevant if self.meters[m]["include_in_total"]]
        active = self._included_active(day)
        if active:
            bt = self.scope_points(BUILDING, day)
            total = math.fsum(kwh for m in active for _, _, kwh in self._meter_rows(m, day))
            present_n = sum(len(self._meter_rows(m, day)) for m in inc_rel)
            met = self._scope_metrics(bt, total, present_n, expected * len(inc_rel), night_expected * 1)
            met["intervals_expected"] = expected * len(inc_rel)
            base, donors = self._baseline(BUILDING, d, day_type)
            rows.insert(0, (BUILDING, met, base, donors))

        # --- baselines and comparisons, then persist ------------------------
        scope_inputs: list[ScopeInput] = []
        for scope, met, base, donors in rows:
            met["baseline_kwh"], met["baseline_peak_kw"], met["baseline_baseload_kw"] = base["kwh"], base["peak"], base["baseload"]
            met["baseline_days_used"] = base["days"]
            met["vs_baseline_pct"] = met["delta_kwh"] = met["peak_vs_baseline_pct"] = met["baseload_vs_baseline_pct"] = None
            if base["kwh"] and met["total_kwh"] is not None and base["kwh"] > 0:
                met["vs_baseline_pct"] = (met["total_kwh"] / base["kwh"] - 1) * 100
                met["delta_kwh"] = met["total_kwh"] - base["kwh"]
            if base["peak"] and met["peak_kw"] is not None and base["peak"] > 0:
                met["peak_vs_baseline_pct"] = (met["peak_kw"] / base["peak"] - 1) * 100
            if base["baseload"] and met["night_baseload_kw"] is not None and base["baseload"] > 0:
                met["baseload_vs_baseline_pct"] = (met["night_baseload_kw"] / base["baseload"] - 1) * 100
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
            label = "The building" if scope == BUILDING else self.meters[scope]["label"]
            typical = self._typical_profile(scope, donors) if base["kwh"] is not None else None
            is_b = scope == BUILDING
            scope_inputs.append(ScopeInput(
                scope=scope, label=label, metrics=met, points=self.scope_points(scope, day), typical=typical,
                check_ratio_rules=(not is_b) or len(active) > 1, check_data_rules=not is_b, is_building=is_b))
        with conn:
            conn.executemany("INSERT INTO data_gaps(day,meter_id,start_ts_utc,end_ts_utc,intervals) VALUES(?,?,?,?,?)", gaps)

        start, end = day_bounds(d, tz)
        found = detect(day, day_type, scope_inputs, s, start, end, slots)
        self._persist_anomalies(day, found, now)
        return found

    def _persist_anomalies(self, day: str, found: list[Anomaly], now: str) -> None:
        conn = self.conn
        keys = {(a.scope, a.rule, fmt_utc(a.start)) for a in found}
        with conn:
            for row in conn.execute("SELECT id, scope, rule, start_ts_utc FROM anomalies WHERE day=?", (day,)).fetchall():
                if (row["scope"], row["rule"], row["start_ts_utc"]) not in keys:
                    conn.execute("DELETE FROM anomalies WHERE id=?", (row["id"],))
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
def data_days(conn: sqlite3.Connection) -> list[str]:
    return [r["day"] for r in conn.execute("SELECT DISTINCT day FROM readings ORDER BY day")]


def analyse_days(conn: sqlite3.Connection, settings: Settings, days: Iterable[str]) -> list[str]:
    """Recompute the given days in chronological order (baselines need earlier days first)."""
    az = Analyzer(conn, settings)
    done = []
    for day in sorted(set(days)):
        az.compute_day(day)
        done.append(day)
    return done


def analyse_all(conn: sqlite3.Connection, settings: Settings) -> list[str]:
    return analyse_days(conn, settings, data_days(conn))


def days_to_refresh(conn: sqlite3.Connection, settings: Settings, changed: Iterable[str]) -> list[str]:
    """Changed days plus later days whose baselines could depend on them."""
    changed = sorted(set(changed))
    if not changed:
        return []
    lo = changed[0]
    hi = (date.fromisoformat(changed[-1]) + timedelta(days=settings["analysis.baseline_days"])).isoformat()
    return [d for d in data_days(conn) if lo <= d <= hi]
