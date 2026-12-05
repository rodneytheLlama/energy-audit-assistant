"""Figures for the welcome dashboard (the page people land on after the front page)."""
# WHERE THIS FITS: reads only stored results (daily figures, meter health, equipment list, live samples). It adds nothing new to the
# analysis; it picks the handful of numbers a facilities manager wants first thing and shapes them for the page.
from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta, timezone

from . import advice, equipment as eqm, faults, periodic, telemetry
from .analysis import BUILDING
from .settings import Settings
from .timeutil import day_bounds, fmt_utc, parse_utc


def greeting(now_local: datetime) -> str:
    h = now_local.hour
    return "Good morning" if h < 12 else "Good afternoon" if h < 17 else "Good evening"


def build(conn: sqlite3.Connection, s: Settings, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    loc = now.astimezone(s.tz)
    out: dict = {"greeting": greeting(loc), "today": loc.strftime("%A %d %B %Y"), "has_data": False}
    row = conn.execute("SELECT * FROM daily_metrics WHERE scope=? ORDER BY day DESC LIMIT 1", (BUILDING,)).fetchone()
    cnt = faults.counts(conn)
    out["meters"] = {"total": cnt["total"], "faulty": cnt["faulty"], "suspect": cnt["suspect"]}
    live = telemetry.building_live(conn, s, now)
    out["live"] = live
    out["live_age_s"] = int((now - parse_utc(live["as_of"])).total_seconds()) if live else None
    out["params"] = len(telemetry.parameters(conn))
    if row is None:
        return out
    out["has_data"] = True
    day = row["day"]
    d0 = date.fromisoformat(day)
    out["day"], out["day_label"] = day, f"{d0.strftime('%A')} {d0.day} {d0.strftime('%B')}"
    out["day_row"] = dict(row)
    lo, hi = day_bounds(d0, s.tz)
    pts = conn.execute("""SELECT r.ts_utc t, SUM(r.kw) kw FROM readings r JOIN meters m ON m.meter_id=r.meter_id WHERE r.day=? AND m.include_in_total=1 GROUP BY r.ts_utc ORDER BY r.ts_utc""", (day,)).fetchall()
    by = {parse_utc(r["t"]): r["kw"] for r in pts}
    slots = [lo + timedelta(minutes=30 * i) for i in range(int((hi - lo).total_seconds() // 1800))]
    out["load"] = {"values": [by.get(t) for t in slots], "labels": [t.astimezone(s.tz).strftime("%H:%M") for t in slots]}
    pk = max((v for v in by.values()), default=0.0)
    out["peak_scale"] = max(100, (int(pk * 1.25 / 100) + 1) * 100) if pk else 100
    out["anoms"] = conn.execute("SELECT SUM(severity='critical') c, SUM(severity='warning') w, SUM(status='open') o FROM anomalies WHERE day=?", (day,)).fetchone()
    # month so far against a target (or last month if no target is set)
    ms, me = periodic.bounds("month", d0)
    used = conn.execute("SELECT COALESCE(SUM(total_kwh),0) k, COUNT(*) n FROM daily_metrics WHERE scope=? AND day BETWEEN ? AND ?", (BUILDING, ms.isoformat(), d0.isoformat())).fetchone()
    target = float(s["energy.monthly_target_kwh"])
    prev_start = periodic.previous("month", ms)
    prev = conn.execute("SELECT COALESCE(SUM(total_kwh),0) k, COUNT(*) n FROM daily_metrics WHERE scope=? AND day BETWEEN ? AND ?", (BUILDING, prev_start.isoformat(), (ms - timedelta(days=1)).isoformat())).fetchone()
    if target > 0:
        ref, ref_name = target, "monthly target"
    elif prev["k"]:
        ref, ref_name = prev["k"], f"{prev_start.strftime('%B')} total"
    else:
        ref, ref_name = 0.0, ""
    out["month"] = {"label": ms.strftime("%B %Y"), "used": used["k"], "days": used["n"], "of_days": (me - ms).days + 1, "ref": ref, "ref_name": ref_name,
                    "pct": used["k"] / ref * 100 if ref else None, "projected": used["k"] / used["n"] * ((me - ms).days + 1) if used["n"] else None}
    items = eqm.all_items(conn)
    cats = eqm.category_totals(items)[:4]
    out["categories"] = [{"label": c["category"].split(" and ")[0], "pct": c["share_pct"], "value_text": f"{c['share_pct']:.0f}%"} for c in cats]
    recs = advice.recommendations(conn, s) if items else []
    out["saving_kes"] = sum(r["kes_month"] for r in recs)
    out["rec_count"] = len(recs)
    out["top_rec"] = recs[0] if recs else None
    return out
