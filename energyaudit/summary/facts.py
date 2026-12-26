"""The fact sheet: every figure a summary may mention, taken from the database.

Writers receive this dict and nothing else.  Each figure has a stable key, a numeric value
(rounded to display precision) and a ready-made text form, so a writer can copy rather than compute.
"""
# WHERE THIS FITS: this is step 1 of the summary pipeline. Think of it as the kitchen's "crib sheet":
# one page listing every number the waiter (the AI writer) is allowed to mention.
# WHAT GOES IN, WHAT COMES OUT: in = a database connection, the settings and one day ("2026-10-10");
# out = one plain dict (the fact sheet), or None if that day has not been computed yet.
# Note the verifier (verify.py) does NOT trust this sheet; it re-reads the database itself.
from __future__ import annotations

import sqlite3
from datetime import date

from .. import fmt, insight
from . import uncertainty
from ..analysis import BUILDING
from ..settings import Settings

# The master list of figures a summary may quote.  The key is also the name of the matching column in
# the daily_metrics table, so the loop below can look each one up by name.  "decimals" is how many places
# are shown, so the writer copies "88.2" rather than "88.2371".  The schema (schema.py) also uses these
# keys as the only allowed labels for key_figures.
# key -> (label, unit, decimals)
FIGURES: dict[str, tuple[str, str, int]] = {
    "total_kwh": ("Energy used", "kWh", 1),
    "baseline_kwh": ("Typical energy for this kind of day", "kWh", 1),
    "delta_kwh": ("Difference from typical", "kWh", 1),
    "vs_baseline_pct": ("Difference from typical", "%", 1),
    "peak_kw": ("Peak demand", "kW", 1),
    "baseline_peak_kw": ("Typical peak demand", "kW", 1),
    "avg_kw": ("Average demand", "kW", 1),
    "load_factor_pct": ("Load factor", "%", 1),
    "night_baseload_kw": ("Overnight baseload", "kW", 1),
    "baseline_baseload_kw": ("Typical overnight baseload", "kW", 1),
    "coverage_pct": ("Data coverage", "%", 1),
}


# Round to d places, but let a missing value (None) stay None instead of crashing.
def _r(x, d=1):
    return None if x is None else round(float(x), d)


# Job: turn one day's rows in the database into the fact sheet.  Returns None when the day has no
# daily_metrics row (nothing computed yet), so callers can say "no data" rather than invent a summary.
# ---- Step 1: the building-wide figures ----
def build_facts(conn: sqlite3.Connection, settings: Settings, day: str) -> dict | None:
    row = conn.execute("SELECT * FROM daily_metrics WHERE day=? AND scope=?", (day, BUILDING)).fetchone()
    if row is None:
        return None
    d = date.fromisoformat(day)
    figures: dict[str, dict] = {}
    for key, (label, unit, dec) in FIGURES.items():
        # Only use a figure if the database has a column of that name; anything missing is simply left off
        # the sheet (the writer then cannot mention it).
        col = key if key in row.keys() else None
        v = row[col] if col else None
        if key == "baseline_baseload_kw":
            v = row["baseline_baseload_kw"]
        if v is None:
            continue
        # Gotcha: these two can be negative.  We store the size ("text" is the absolute value) and put the sign
        # into a separate "direction" word, so the writer says "5% below" instead of "-5%" or "5% above".
        if key in ("delta_kwh", "vs_baseline_pct"):
            v = float(v)
        figures[key] = {"label": label, "unit": unit, "value": _r(v, dec), "text": fmt.num(abs(v) if key in ("delta_kwh", "vs_baseline_pct") else v, dec),
                        "direction": ("above" if v > 0 else "below" if v < 0 else "level") if key in ("delta_kwh", "vs_baseline_pct") else None}
    # ---- Step 2: the flagged anomalies, most serious (critical) first, then by start time ----
    anomalies = []
    for a in conn.execute("""SELECT a.*, m.label AS meter_label FROM anomalies a LEFT JOIN meters m ON m.meter_id=a.scope
                             WHERE a.day=? ORDER BY CASE a.severity WHEN 'critical' THEN 0 ELSE 1 END, a.start_ts_utc""", (day,)):
        anomalies.append({
            "id": a["id"], "rule": a["rule"], "severity": a["severity"], "category": a["category"],
            "scope": "Building total" if a["scope"] == BUILDING else (a["meter_label"] or a["scope"]),
            "all_day": bool(a["all_day"]), "from": a["start_local"], "to": a["end_local"],
            "duration_hours": fmt.hours_text(a["duration_hours"]),
            "observed": _r(a["observed"]), "expected": _r(a["expected"]), "deviation_pct": _r(abs(a["deviation_pct"])) if a["deviation_pct"] is not None else None,
            "unit": a["unit"], "message": a["message"]})
    # ---- Step 3: per-meter figures (a meter may be a sub-meter that does not count towards the total) ----
    meters = []
    for m in conn.execute("""SELECT d.scope, d.total_kwh, d.peak_kw, d.coverage_pct, m.label, m.include_in_total FROM daily_metrics d
                             JOIN meters m ON m.meter_id=d.scope WHERE d.day=? ORDER BY d.scope""", (day,)):
        meters.append({"meter": m["label"], "counts_towards_total": bool(m["include_in_total"]),
                       "total_kwh": _r(m["total_kwh"]), "peak_kw": _r(m["peak_kw"]), "coverage_pct": _r(m["coverage_pct"])})
    # ---- Step 3b: building context: the biggest meters of the day, and the newest KPLC bills added up ----
    # Both are optional: a building with few meters, or no bills loaded, simply has an empty list / None here and the writer
    # says nothing about them. Figures are whole kWh / whole KES for bills, one decimal for meter energy and share.
    top_meters = [{"meter_id": l["meter_id"], "meter": l["label"], "total_kwh": l["total_kwh"], "total_kwh_text": fmt.num(l["total_kwh"], 1),
                   "share_pct": l["share_pct"], "share_text": fmt.num(l["share_pct"], 1)}
                  for l in insight.meter_leaders(conn, day, n=insight.LEADERS_SUMMARY)]
    ov = insight.billing_overview(conn, settings, show=0)
    billing = None if ov is None else {
        "bills": ov["bills"], "meters": ov["meters"], "units_kwh": ov["units_kwh"], "units_text": fmt.num(ov["units_kwh"], 0),
        "amount_kes": ov["amount_kes"], "amount_text": fmt.num(ov["amount_kes"], 0), "flagged": ov["flagged"], "estimated": ov["estimated"]}
    # ---- Step 4: data-quality counts and the overall status ----
    gaps = conn.execute("SELECT COUNT(*) n, COALESCE(SUM(intervals),0) s FROM data_gaps WHERE day=?", (day,)).fetchone()
    counts = {"critical": sum(a["severity"] == "critical" for a in anomalies), "warning": sum(a["severity"] == "warning" for a in anomalies)}
    # Status is decided here by simple rules, not by the AI: any critical flag -> "alert", else any
    # warning -> "attention", else "normal".  The verifier recomputes this and rejects a mismatch.
    status = "alert" if counts["critical"] else "attention" if counts["warning"] else "normal"
    # ---- Step 5: pack everything into the one dict handed to the writer ----
    return {
        "day": day, "date_text": fmt.long_date(d), "building": settings["building.name"], "day_type": row["day_type"],
        "status": status, "peak_time": row["peak_time_local"], "baseline_days_used": row["baseline_days_used"],
        "has_baseline": row["baseline_kwh"] is not None,
        "energy_range": uncertainty.fact_block(conn, day),
        "figures": figures, "anomalies": anomalies, "meters": meters, "top_meters": top_meters, "billing": billing,
        "counts": {"critical": counts["critical"], "warning": counts["warning"], "anomalies": len(anomalies),
                   "gap_periods": gaps["n"], "missing_intervals": gaps["s"],
                   "intervals_present": row["intervals_present"], "intervals_expected": row["intervals_expected"]},
        "computed_at": row["computed_at"],
    }
