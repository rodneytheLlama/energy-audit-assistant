"""Read-side queries shared by the web app, the CLI and the exports."""
from __future__ import annotations

import csv
import io
import sqlite3
from datetime import date, datetime, timedelta

from .analysis import BUILDING, Analyzer
from .settings import Settings
from .summary.engine import latest_summary
from .timeutil import day_bounds, parse_utc


def latest_day(conn: sqlite3.Connection) -> str | None:
    r = conn.execute("SELECT MAX(day) d FROM daily_metrics WHERE scope=?", (BUILDING,)).fetchone()
    return r["d"] if r else None


def neighbours(conn: sqlite3.Connection, day: str) -> tuple[str | None, str | None]:
    p = conn.execute("SELECT MAX(day) d FROM daily_metrics WHERE scope=? AND day<?", (BUILDING, day)).fetchone()["d"]
    n = conn.execute("SELECT MIN(day) d FROM daily_metrics WHERE scope=? AND day>?", (BUILDING, day)).fetchone()["d"]
    return p, n


def trend_rows(conn: sqlite3.Connection, end_day: str, days: int = 45) -> list[dict]:
    lo = (date.fromisoformat(end_day) - timedelta(days=days - 1)).isoformat()
    rows = conn.execute(
        """SELECT d.day, d.day_type, d.total_kwh, d.baseline_kwh, d.peak_kw, d.coverage_pct,
                  (SELECT COUNT(*) FROM anomalies a WHERE a.day=d.day AND a.severity='critical') n_critical,
                  (SELECT COUNT(*) FROM anomalies a WHERE a.day=d.day AND a.severity='warning') n_warning
           FROM daily_metrics d WHERE d.scope=? AND d.day BETWEEN ? AND ? ORDER BY d.day""", (BUILDING, lo, end_day)).fetchall()
    return [dict(r) for r in rows]


def day_report(conn: sqlite3.Connection, s: Settings, day: str, scope: str = BUILDING) -> dict | None:
    row = conn.execute("SELECT * FROM daily_metrics WHERE day=? AND scope=?", (day, BUILDING)).fetchone()
    if row is None:
        return None
    meters = {r["meter_id"]: dict(r) for r in conn.execute("SELECT * FROM meters")}
    scopes = conn.execute("SELECT * FROM daily_metrics WHERE day=? ORDER BY CASE scope WHEN ? THEN 0 ELSE 1 END, scope", (day, BUILDING)).fetchall()
    if scope not in {r["scope"] for r in scopes}:
        scope = BUILDING
    anomalies = []
    for a in conn.execute("SELECT * FROM anomalies WHERE day=? ORDER BY CASE severity WHEN 'critical' THEN 0 ELSE 1 END, start_ts_utc", (day,)):
        d = dict(a)
        d["scope_label"] = "Building total" if a["scope"] == BUILDING else meters.get(a["scope"], {}).get("label", a["scope"])
        anomalies.append(d)
    gaps = [dict(g, label=meters.get(g["meter_id"], {}).get("label", g["meter_id"]),
                 start=parse_utc(g["start_ts_utc"]).astimezone(s.tz).strftime("%H:%M"),
                 end=parse_utc(g["end_ts_utc"]).astimezone(s.tz).strftime("%H:%M"))
            for g in conn.execute("SELECT * FROM data_gaps WHERE day=? ORDER BY meter_id, start_ts_utc", (day,))]
    az = Analyzer(conn, s)
    d = date.fromisoformat(day)
    day_type = s.day_type(d)
    base, donors = az._baseline(scope, d, day_type)
    typical = az._typical_profile(scope, donors) if base["kwh"] is not None else None
    points = az.scope_points(scope, day)
    start, end = day_bounds(d, s.tz)
    bands = []
    for a in anomalies:
        if a["scope"] == scope and not a["all_day"]:
            bands.append({"start": parse_utc(a["start_ts_utc"]), "end": parse_utc(a["end_ts_utc"]), "severity": a["severity"],
                          "label": f"{a['message']}"})
    prev_day, next_day = neighbours(conn, day)
    return {"day": day, "date": d, "day_type": day_type, "m": dict(row),
            "scopes": [dict(r, label=("Building total" if r["scope"] == BUILDING else meters.get(r["scope"], {}).get("label", r["scope"]))) for r in scopes],
            "scope": scope, "scope_label": "Building total" if scope == BUILDING else meters[scope]["label"],
            "anomalies": anomalies, "gaps": gaps, "points": points, "typical": typical, "bands": bands,
            "start": start, "end": end, "prev": prev_day, "next": next_day, "summary": latest_summary(conn, day, verified_only=True)}


def daily_csv(conn: sqlite3.Connection, lo: str | None, hi: str | None) -> str:
    q = """SELECT d.day, CASE d.scope WHEN '__BUILDING__' THEN 'Building total' ELSE COALESCE(m.label, d.scope) END AS scope,
                  d.day_type, ROUND(d.total_kwh,1) total_kwh, ROUND(d.peak_kw,1) peak_kw, d.peak_time_local,
                  ROUND(d.avg_kw,1) avg_kw, ROUND(d.load_factor_pct,1) load_factor_pct, ROUND(d.night_baseload_kw,1) night_baseload_kw,
                  ROUND(d.baseline_kwh,1) typical_kwh, ROUND(d.vs_baseline_pct,1) vs_typical_pct, ROUND(d.coverage_pct,1) coverage_pct
           FROM daily_metrics d LEFT JOIN meters m ON m.meter_id=d.scope WHERE d.day BETWEEN ? AND ? ORDER BY d.day, d.scope"""
    return _csv(conn.execute(q, (lo or "0000-01-01", hi or "9999-12-31")))


def anomalies_csv(conn: sqlite3.Connection, lo: str | None, hi: str | None) -> str:
    q = """SELECT a.day, CASE a.scope WHEN '__BUILDING__' THEN 'Building total' ELSE COALESCE(m.label, a.scope) END AS scope,
                  a.rule, a.severity, a.start_local, a.end_local, ROUND(a.observed,1) observed, ROUND(a.expected,1) expected, a.unit,
                  a.message, a.status, a.ack_by, a.ack_at, a.ack_note
           FROM anomalies a LEFT JOIN meters m ON m.meter_id=a.scope WHERE a.day BETWEEN ? AND ? ORDER BY a.day, a.severity, a.start_ts_utc"""
    return _csv(conn.execute(q, (lo or "0000-01-01", hi or "9999-12-31")))


def _csv(cur) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([c[0] for c in cur.description])
    for r in cur:
        w.writerow(["" if v is None else (("'" + v) if isinstance(v, str) and v[:1] in "=+-@" else v) for v in r])   # neutralise spreadsheet formulas
    return buf.getvalue()
