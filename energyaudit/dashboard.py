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


def _num(x: float | None, d: int = 0) -> str:
    return "–" if x is None else f"{x:,.{d}f}"


def _label(d0: date) -> str:
    return f"{d0.strftime('%A')} {d0.day} {d0.strftime('%B')}"


def available_days(conn: sqlite3.Connection) -> list[dict]:
    """Every day that has a daily figure, oldest first: [{day, kwh}]. This is the list the date controls move through."""
    return [{"day": r["day"], "kwh": r["total_kwh"]} for r in conn.execute("SELECT day, total_kwh FROM daily_metrics WHERE scope=? ORDER BY day", (BUILDING,))]


def snap_day(days: list[str], wanted: str | None) -> str | None:
    """The available day to show for a requested one: itself, else the nearest, else the newest. Bad input falls back to the newest."""
    if not days:
        return None
    if wanted:
        try:
            date.fromisoformat(wanted)
        except ValueError:
            return days[-1]
        if wanted in days:
            return wanted
        return min(days, key=lambda x: abs((date.fromisoformat(x) - date.fromisoformat(wanted)).days))
    return days[-1]


def build(conn: sqlite3.Connection, s: Settings, now: datetime | None = None, day: str | None = None) -> dict:
    """Everything the dashboard shows for one day (default: the newest). `t` holds ready-made text and `n` the numbers behind it,
    so the page and the JSON the date controls fetch are the same figures, formatted once."""
    now = now or datetime.now(timezone.utc)
    loc = now.astimezone(s.tz)
    out: dict = {"greeting": greeting(loc), "today": loc.strftime("%A %d %B %Y"), "has_data": False}
    cnt = faults.counts(conn)
    out["meters"] = {"total": cnt["total"], "faulty": cnt["faulty"], "suspect": cnt["suspect"]}
    live = telemetry.building_live(conn, s, now)
    out["live"] = live
    out["live_age_s"] = int((now - parse_utc(live["as_of"])).total_seconds()) if live else None
    out["params"] = len(telemetry.parameters(conn))
    alld = available_days(conn)
    if not alld:
        return out
    names = [x["day"] for x in alld]
    day = snap_day(names, day)
    row = conn.execute("SELECT * FROM daily_metrics WHERE scope=? AND day=?", (BUILDING, day)).fetchone()
    out["has_data"] = True
    idx = names.index(day)
    d0 = date.fromisoformat(day)
    is_latest = idx == len(names) - 1
    out["day"], out["day_label"] = day, _label(d0)
    out["day_row"] = dict(row)
    out["nav"] = {"days": alld, "index": idx, "count": len(names), "first": names[0], "last": names[-1],
                  "prev": names[idx - 1] if idx > 0 else None, "next": names[idx + 1] if idx < len(names) - 1 else None,
                  "is_latest": is_latest, "is_first": idx == 0}
    lo, hi = day_bounds(d0, s.tz)
    pts = conn.execute("""SELECT r.ts_utc t, SUM(r.kw) kw FROM readings r JOIN meters m ON m.meter_id=r.meter_id WHERE r.day=? AND m.include_in_total=1 GROUP BY r.ts_utc ORDER BY r.ts_utc""", (day,)).fetchall()
    by = {parse_utc(r["t"]): r["kw"] for r in pts}
    slots = [lo + timedelta(minutes=30 * i) for i in range(int((hi - lo).total_seconds() // 1800))]
    out["load"] = {"values": [by.get(t) for t in slots], "labels": [t.astimezone(s.tz).strftime("%H:%M") for t in slots]}
    pk = max((v for v in by.values()), default=0.0)
    out["peak_scale"] = max(100, (int(pk * 1.25 / 100) + 1) * 100) if pk else 100
    out["anoms"] = conn.execute("SELECT COALESCE(SUM(severity='critical'),0) c, COALESCE(SUM(severity='warning'),0) w, COALESCE(SUM(status='open'),0) o FROM anomalies WHERE day=?", (day,)).fetchone()
    # month so far against a target (or last month if no target is set), as it stood on the chosen day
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
    of_days = (me - ms).days + 1
    out["month"] = {"label": ms.strftime("%B %Y"), "used": used["k"], "days": used["n"], "of_days": of_days, "ref": ref, "ref_name": ref_name,
                    "pct": used["k"] / ref * 100 if ref else None, "projected": used["k"] / used["n"] * of_days if used["n"] else None}
    # equipment shares are estimates for a typical weekday or weekend day, so they change with the kind of day chosen
    items = eqm.all_items(conn)
    weekday = d0.weekday() < 5
    key = "wk_kwh" if weekday else "we_kwh"
    base = eqm.category_totals(items)[:4]
    tot = sum(i[key] for i in items) or 1.0
    per = {c["category"]: sum(i[key] for i in items if i["category"] == c["category"]) for c in base}
    out["categories"] = [{"label": c["category"].split(" and ")[0], "pct": per[c["category"]] / tot * 100, "value_text": f"{per[c['category']] / tot * 100:.0f}%"} for c in base]
    out["split_kind"] = "weekday" if weekday else "weekend"
    recs = advice.recommendations(conn, s) if items else []
    out["saving_kes"] = sum(r["kes_month"] for r in recs)
    out["rec_count"] = len(recs)
    out["top_rec"] = recs[0] if recs else None

    # ---- the day before, for "up or down on yesterday" ----
    pv = conn.execute("SELECT total_kwh FROM daily_metrics WHERE scope=? AND day=?", (BUILDING, out["nav"]["prev"],)).fetchone() if out["nav"]["prev"] else None
    vs_prev = (row["total_kwh"] - pv["total_kwh"]) / pv["total_kwh"] * 100 if pv and pv["total_kwh"] else None

    # ---- ready-made text and numbers (the page and the JSON both read these) ----
    use_live = bool(live) and is_latest
    gauge_val = live["kw"] if use_live else row["peak_kw"]
    flags = out["anoms"]["c"] + out["anoms"]["w"]
    ago = len(names) - 1 - idx
    n = {"total_kwh": row["total_kwh"], "peak_kw": row["peak_kw"], "coverage": row["coverage_pct"], "flags": flags, "month_used": out["month"]["used"],
         "month_pct": out["month"]["pct"], "gauge": gauge_val, "gauge_max": out["peak_scale"], "pos": idx + 1, "count": len(names)}
    t = {
        "day_label": out["day_label"],
        "lede": (f"The newest day with data is {out['day_label']}. Here is where the building stands and what needs a look." if is_latest else
                 f"Looking back at {out['day_label']}, {ago} day{'s' if ago != 1 else ''} before the newest. Every card shows that day."),
        "status_chip": out["day_label"],
        "status_note": f"Energy used by the building on {out['day_label']}" + (f", {row['vs_baseline_pct']:+.0f}% against a typical {row['day_type']}" if row["vs_baseline_pct"] is not None else "")
                       + (f". {abs(vs_prev):.0f}% {'more' if vs_prev > 0 else 'less'} than {date.fromisoformat(out['nav']['prev']).strftime('%A')}, the day before." if vs_prev is not None and abs(vs_prev) >= 0.5 else "."),
        "peak": f"{_num(row['peak_kw'])} kW at {row['peak_time_local']}",
        "coverage": f"{_num(row['coverage_pct'])}%",
        "flags": f"{flags}",
        "flags_note": f"({out['anoms']['c']} critical)",
        "load_title": f"Building load through {out['day_label']}",
        "month_title": f"{out['month']['label']} so far",
        "month_days": f"{out['month']['days']} of {of_days} days",
        "month_note": (f"{out['month']['pct']:.0f}% of the {ref_name} ({_num(ref)} kWh)." + (f" At this pace the month ends near {_num(out['month']['projected'])} kWh." if out['month']['projected'] else "")) if out["month"]["pct"] is not None else "",
        "gauge_title": "Right now" if use_live else "Peak of the day",
        "gauge_note": (f"{live['reporting']} of {live['meters']} meters reporting." + (f" Last reading {out['live_age_s']} s ago." if out["live_age_s"] is not None else "")) if use_live
                      else f"Highest 30-minute demand on {out['day_label']}." + (" No live feed is connected, so this is from the day's file." if is_latest else ""),
        "split_note": f"Share of estimated {out['split_kind']} energy by kind of equipment.",
        "pos": f"Day {idx + 1} of {len(names)}",
        "badge": "Latest day" if is_latest else (f"{ago} day{'s' if ago != 1 else ''} before the latest"),
        "dow": d0.strftime("%A"),
        "date": f"{d0.day} {d0.strftime('%B %Y')}",
    }
    out["t"], out["n"] = t, n
    out["show"] = {"live": use_live, "pct": out["month"]["pct"] is not None}
    return out


def payload(d: dict) -> dict:
    """The JSON the date controls fetch: figures and text only, no markup."""
    nav = d["nav"]
    return {"day": d["day"], "t": d["t"], "n": d["n"], "show": d["show"], "load": d["load"]["values"], "load_labels": d["load"]["labels"],
            "categories": d["categories"], "month_pct": d["month"]["pct"],
            "nav": {k: nav[k] for k in ("index", "count", "first", "last", "prev", "next", "is_latest", "is_first")}}
