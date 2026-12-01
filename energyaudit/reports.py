"""Read-side queries shared by the web app, the CLI and the exports."""
# WHERE THIS FITS: the dining room's order desk. The web pages, the command-line tool and the CSV downloads all ask
# THIS module what to show. It mostly reads (SELECT) what analysis.py already saved; there is no new energy maths here.
# WHAT GOES IN, WHAT COMES OUT: IN = an open SQLite connection, the settings and a day. OUT = plain dicts, lists
# and CSV text, ready for the page templates.
from __future__ import annotations

import csv
import io
import sqlite3
from datetime import date, datetime, timedelta

from . import insight
from .analysis import BUILDING, Analyzer
from .settings import Settings
from .summary.engine import latest_summary
from .timeutil import day_bounds, parse_utc


# Newest day that has building-level results (None on an empty database).
def latest_day(conn: sqlite3.Connection) -> str | None:
    r = conn.execute("SELECT MAX(day) d FROM daily_metrics WHERE scope=?", (BUILDING,)).fetchone()
    return r["d"] if r else None


# Previous and next day that have results; they drive the prev / next buttons. None at either end. Days without
# data are skipped, so these need not be consecutive dates.
def neighbours(conn: sqlite3.Connection, day: str) -> tuple[str | None, str | None]:
    p = conn.execute("SELECT MAX(day) d FROM daily_metrics WHERE scope=? AND day<?", (BUILDING, day)).fetchone()["d"]
    n = conn.execute("SELECT MIN(day) d FROM daily_metrics WHERE scope=? AND day>?", (BUILDING, day)).fetchone()["d"]
    return p, n


# The last `days` days of building figures for the trend chart, plus how many critical / warning flags each day
# has (the two sub-queries in the SELECT). Window = end_day minus (days - 1) up to end_day, inclusive.
def trend_rows(conn: sqlite3.Connection, end_day: str, days: int = 45) -> list[dict]:
    lo = (date.fromisoformat(end_day) - timedelta(days=days - 1)).isoformat()
    rows = conn.execute(
        """SELECT d.day, d.day_type, d.total_kwh, d.baseline_kwh, d.peak_kw, d.coverage_pct,
                  (SELECT COUNT(*) FROM anomalies a WHERE a.day=d.day AND a.severity='critical') n_critical,
                  (SELECT COUNT(*) FROM anomalies a WHERE a.day=d.day AND a.severity='warning') n_warning
           FROM daily_metrics d WHERE d.scope=? AND d.day BETWEEN ? AND ? ORDER BY d.day""", (BUILDING, lo, end_day)).fetchall()
    return [dict(r) for r in rows]


# Collects EVERYTHING the day page needs into one dict: headline numbers, the per-meter table, flags, gaps, the
# chart line, the typical-day curve, shaded bands, prev / next days and the summary. Returns None if the day has
# no results. `scope` picks the meter (or building) the chart shows; an unknown scope falls back to the building.
def day_report(conn: sqlite3.Connection, s: Settings, day: str, scope: str = BUILDING) -> dict | None:
    # The headline row is always the building's. If it is missing, the day was never analysed.
    row = conn.execute("SELECT * FROM daily_metrics WHERE day=? AND scope=?", (day, BUILDING)).fetchone()
    if row is None:
        return None
    # meter_id -> info, to turn ids like 'HVAC-01' into friendly labels.
    meters = {r["meter_id"]: dict(r) for r in conn.execute("SELECT * FROM meters")}
    # One row per scope for the day, building first (the CASE gives it sort key 0).
    scopes = conn.execute("SELECT * FROM daily_metrics WHERE day=? ORDER BY CASE scope WHEN ? THEN 0 ELSE 1 END, scope", (day, BUILDING)).fetchall()
    # Guard: an unknown scope (say, from a hand-edited URL) falls back to the whole building.
    if scope not in {r["scope"] for r in scopes}:
        scope = BUILDING
    # Flags for the day: critical before warning, then by time, each with a human-readable scope label.
    anomalies = []
    for a in conn.execute("SELECT * FROM anomalies WHERE day=? ORDER BY CASE severity WHEN 'critical' THEN 0 ELSE 1 END, start_ts_utc", (day,)):
        d = dict(a)
        d["scope_label"] = "Building total" if a["scope"] == BUILDING else meters.get(a["scope"], {}).get("label", a["scope"])
        anomalies.append(d)
    # Data gaps with their times converted from UTC to local 'HH:MM' for display.
    gaps = [dict(g, label=meters.get(g["meter_id"], {}).get("label", g["meter_id"]),
                 start=parse_utc(g["start_ts_utc"]).astimezone(s.tz).strftime("%H:%M"),
                 end=parse_utc(g["end_ts_utc"]).astimezone(s.tz).strftime("%H:%M"))
            for g in conn.execute("SELECT * FROM data_gaps WHERE day=? ORDER BY meter_id, start_ts_utc", (day,))]
    # Re-use the Analyzer's helpers (rather than duplicating the logic) to get the baseline, the typical-day curve and
    # the kW points for the chart. This only reads stored data; nothing is written here.
    az = Analyzer(conn, s)
    d = date.fromisoformat(day)
    day_type = s.day_type(d)
    base, donors = az._baseline(scope, d, day_type)
    typical = az._typical_profile(scope, donors) if base["kwh"] is not None else None
    points = az.scope_points(scope, day)
    start, end = day_bounds(d, s.tz)
    # Shaded bands on the chart: only flags tied to a time window on the scope being shown. All-day flags (such as
    # daily energy) have no band.
    bands = []
    for a in anomalies:
        if a["scope"] == scope and not a["all_day"]:
            bands.append({"start": parse_utc(a["start_ts_utc"]), "end": parse_utc(a["end_ts_utc"]), "severity": a["severity"],
                          "label": f"{a['message']}"})
    prev_day, next_day = neighbours(conn, day)
    # The final package for the template. `summary` asks for a summary that passed the checker (verified_only=True),
    # so unchecked AI text is not meant to reach the page.
    return {"day": day, "date": d, "day_type": day_type, "m": dict(row),
            "scopes": [dict(r, label=("Building total" if r["scope"] == BUILDING else meters.get(r["scope"], {}).get("label", r["scope"]))) for r in scopes],
            "scope": scope, "scope_label": "Building total" if scope == BUILDING else meters[scope]["label"],
            "anomalies": anomalies, "gaps": gaps, "points": points, "typical": typical, "bands": bands,
            "start": start, "end": end, "prev": prev_day, "next": next_day, "summary": latest_summary(conn, day, verified_only=True),
            # Context added with the KPLC work: the biggest meters of the day, the newest bills added up, and (when one meter
            # is chosen) that meter's register entry and latest bill. See insight.py.
            "leaders": insight.meter_leaders(conn, day), "meter_counts": insight.meter_counts(conn, day),
            "billing": insight.billing_overview(conn, s), "card": None if scope == BUILDING else insight.meter_card(conn, s, scope)}


# CSV export of daily_metrics: one row per day per scope, rounded to 1 decimal for readability. The LEFT JOIN
# brings in friendly meter names; the building sentinel is renamed 'Building total'. The '0000-01-01' and
# '9999-12-31' fallbacks simply mean "no date limit".
def daily_csv(conn: sqlite3.Connection, lo: str | None, hi: str | None) -> str:
    q = """SELECT d.day, CASE d.scope WHEN '__BUILDING__' THEN 'Building total' ELSE COALESCE(m.label, d.scope) END AS scope,
                  d.day_type, ROUND(d.total_kwh,1) total_kwh, ROUND(d.peak_kw,1) peak_kw, d.peak_time_local,
                  ROUND(d.avg_kw,1) avg_kw, ROUND(d.load_factor_pct,1) load_factor_pct, ROUND(d.night_baseload_kw,1) night_baseload_kw,
                  ROUND(d.baseline_kwh,1) typical_kwh, ROUND(d.vs_baseline_pct,1) vs_typical_pct, ROUND(d.coverage_pct,1) coverage_pct
           FROM daily_metrics d LEFT JOIN meters m ON m.meter_id=d.scope WHERE d.day BETWEEN ? AND ? ORDER BY d.day, d.scope"""
    return _csv(conn.execute(q, (lo or "0000-01-01", hi or "9999-12-31")))


# CSV export of the flags, including who acknowledged them and any note (status, ack_by, ack_at, ack_note).
def anomalies_csv(conn: sqlite3.Connection, lo: str | None, hi: str | None) -> str:
    q = """SELECT a.day, CASE a.scope WHEN '__BUILDING__' THEN 'Building total' ELSE COALESCE(m.label, a.scope) END AS scope,
                  a.rule, a.severity, a.start_local, a.end_local, ROUND(a.observed,1) observed, ROUND(a.expected,1) expected, a.unit,
                  a.message, a.status, a.ack_by, a.ack_at, a.ack_note
           FROM anomalies a LEFT JOIN meters m ON m.meter_id=a.scope WHERE a.day BETWEEN ? AND ? ORDER BY a.day, a.severity, a.start_ts_utc"""
    return _csv(conn.execute(q, (lo or "0000-01-01", hi or "9999-12-31")))


# Shared CSV writer: header row from the cursor, None -> empty cell. Safety gotcha on the last line: a text cell
# starting with = + - or @ gets a leading apostrophe, so Excel / Sheets cannot run it as a formula (CSV injection).
def _csv(cur) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([c[0] for c in cur.description])
    for r in cur:
        w.writerow(["" if v is None else (("'" + v) if isinstance(v, str) and v[:1] in "=+-@" else v) for v in r])   # neutralise spreadsheet formulas
    return buf.getvalue()
