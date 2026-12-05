"""Weekly and monthly reports, built only from the stored daily figures."""
# WHERE THIS FITS: the daily report answers 'what happened on this day?'. Managers also need 'how was the week?' and 'how was the
# month?'. This module adds the days up, compares with the period before and with the typical level, and lists what needs attention.
# NO NEW MATHS, NO AI: every figure is a sum, maximum or count of rows that analysis.py already stored, so a report always agrees with
# the daily pages. The wording is a fixed template filled with those figures (it cannot invent a number).
# WEEKS run Monday to Sunday; MONTHS are calendar months. A period still in progress is shown with the days it has so far.
from __future__ import annotations

import csv
import io
import sqlite3
from calendar import monthrange
from datetime import date, timedelta

from . import advice, faults
from . import bills as billing
from .analysis import BUILDING
from .settings import Settings


def bounds(kind: str, anchor: date) -> tuple[date, date]:
    if kind == "week":
        start = anchor - timedelta(days=anchor.weekday())
        return start, start + timedelta(days=6)
    start = anchor.replace(day=1)
    return start, anchor.replace(day=monthrange(anchor.year, anchor.month)[1])


def previous(kind: str, start: date) -> date:
    return start - timedelta(days=7) if kind == "week" else (start - timedelta(days=1)).replace(day=1)


def following(kind: str, start: date) -> date:
    return start + timedelta(days=7) if kind == "week" else (start + timedelta(days=32)).replace(day=1)


def label(kind: str, start: date, end: date) -> str:
    if kind == "week":
        return f"Week of {start.day} {start.strftime('%B %Y')}" if start.month == end.month else f"{start.day} {start.strftime('%b')} to {end.day} {end.strftime('%b %Y')}"
    return start.strftime("%B %Y")


def periods(conn: sqlite3.Connection, kind: str, limit: int = 26) -> list[date]:
    """Starts of every week or month that has at least one analysed day, newest first."""
    seen: list[date] = []
    for r in conn.execute("SELECT day FROM daily_metrics WHERE scope=? ORDER BY day DESC", (BUILDING,)):
        st = bounds(kind, date.fromisoformat(r["day"]))[0]
        if not seen or seen[-1] != st:
            seen.append(st)
        if len(seen) >= limit:
            break
    return seen


def _rows(conn: sqlite3.Connection, lo: date, hi: date) -> list[dict]:
    return [dict(r) for r in conn.execute(
        """SELECT d.day, d.day_type, d.total_kwh, d.baseline_kwh, d.peak_kw, d.peak_time_local, d.coverage_pct, d.load_factor_pct, d.vs_baseline_pct,
                  (SELECT COUNT(*) FROM anomalies a WHERE a.day=d.day AND a.severity='critical') n_critical,
                  (SELECT COUNT(*) FROM anomalies a WHERE a.day=d.day AND a.severity='warning') n_warning
           FROM daily_metrics d WHERE d.scope=? AND d.day BETWEEN ? AND ? ORDER BY d.day""", (BUILDING, lo.isoformat(), hi.isoformat()))]


def _pct(a: float | None, b: float | None) -> float | None:
    return None if a is None or not b else (a - b) / b * 100


def _n(x: float, d: int = 0) -> str:
    return f"{x:,.{d}f}"


def build(conn: sqlite3.Connection, s: Settings, kind: str, start: date) -> dict | None:
    """Everything one weekly or monthly report shows. None if the period has no analysed day."""
    start, end = bounds(kind, start)
    days = _rows(conn, start, end)
    if not days:
        return None
    thr = float(s["data.min_coverage_pct"])
    ok = [d for d in days if d["total_kwh"] is not None]
    complete = [d for d in ok if d["coverage_pct"] >= thr]
    total = sum(d["total_kwh"] for d in ok)
    n_expected = (end - start).days + 1
    avg = total / len(ok) if ok else 0
    wk = [d["total_kwh"] for d in ok if d["day_type"] == "weekday"]
    we = [d["total_kwh"] for d in ok if d["day_type"] != "weekday"]
    peak = max(ok, key=lambda d: d["peak_kw"] or 0) if ok else None
    base_days = [d for d in ok if d["baseline_kwh"]]
    vs_typical = _pct(sum(d["total_kwh"] for d in base_days), sum(d["baseline_kwh"] for d in base_days)) if base_days else None
    ps = previous(kind, start)
    pe = bounds(kind, ps)[1]
    prev_days = [d for d in _rows(conn, ps, pe) if d["total_kwh"] is not None]
    prev_avg = sum(d["total_kwh"] for d in prev_days) / len(prev_days) if prev_days else None
    # leaders: biggest meters by energy over the period (only meters that count towards the building total)
    leaders = [dict(r) for r in conn.execute(
        """SELECT d.scope AS meter_id, m.label, m.location, SUM(d.total_kwh) kwh, MAX(d.peak_kw) peak_kw FROM daily_metrics d JOIN meters m ON m.meter_id=d.scope
           WHERE d.day BETWEEN ? AND ? AND d.scope!=? AND m.include_in_total=1 AND d.total_kwh IS NOT NULL GROUP BY d.scope ORDER BY kwh DESC LIMIT 5""",
        (start.isoformat(), end.isoformat(), BUILDING))]
    for l in leaders:
        l["share_pct"] = l["kwh"] / total * 100 if total else 0
    flags = [dict(r) for r in conn.execute(
        """SELECT a.id, a.day, a.rule, a.severity, a.status, a.message, a.scope, COALESCE(m.label, 'Building total') label FROM anomalies a LEFT JOIN meters m ON m.meter_id=a.scope
           WHERE a.day BETWEEN ? AND ? ORDER BY CASE a.severity WHEN 'critical' THEN 0 ELSE 1 END, a.day""", (start.isoformat(), end.isoformat()))]
    fl = {"critical": sum(1 for f in flags if f["severity"] == "critical"), "warning": sum(1 for f in flags if f["severity"] == "warning"),
          "open": sum(1 for f in flags if f["status"] == "open")}
    lowcov = conn.execute("SELECT COUNT(*) c FROM daily_metrics WHERE day BETWEEN ? AND ? AND scope!=? AND coverage_pct<?", (start.isoformat(), end.isoformat(), BUILDING, thr)).fetchone()["c"]
    h = faults.health(conn)
    bad = [dict(meter_id=k, label=conn.execute("SELECT label FROM meters WHERE meter_id=?", (k,)).fetchone()["label"], state=v["state"],
                what="; ".join(f["title"] for f in v["faults"])) for k, v in h.items() if v["state"] in ("faulty", "suspect")]
    bad.sort(key=lambda x: (x["state"] != "faulty", x["meter_id"]))
    bill = None
    if kind == "month":
        rows = billing.bill_rows(conn, s, month=start.strftime("%Y-%m"))
        if rows:
            bill = {"bills": len(rows), "units_kwh": sum(r["units_kwh"] for r in rows), "amount_kes": sum(r["total_amount"] or 0 for r in rows), "flagged": sum(1 for r in rows if r["severity"] == "warning")}
    recs = advice.recommendations(conn, s)[:3]
    cats = advice.eqm.category_totals(advice.eqm.all_items(conn))[:5]
    r = {"kind": kind, "start": start, "end": end, "label": label(kind, start, end), "days": days, "n_days": len(ok), "n_expected": n_expected, "n_complete": len(complete),
         "total_kwh": total, "avg_kwh": avg, "weekday_avg": sum(wk) / len(wk) if wk else None, "weekend_avg": sum(we) / len(we) if we else None,
         "peak": {"kw": peak["peak_kw"], "day": peak["day"], "time": peak["peak_time_local"]} if peak else None,
         "load_factor": sum(d["load_factor_pct"] for d in ok if d["load_factor_pct"] is not None) / max(1, sum(1 for d in ok if d["load_factor_pct"] is not None)),
         "vs_typical_pct": vs_typical, "prev": {"label": label(kind, ps, pe), "avg_kwh": prev_avg, "days": len(prev_days), "change_pct": _pct(avg, prev_avg)},
         "leaders": leaders, "flags": flags[:8], "flag_counts": fl, "low_coverage_meter_days": lowcov, "bad_meters": bad[:8], "bad_total": len(bad), "bill": bill,
         "recs": recs, "categories": cats, "prev_start": ps if periods_has(conn, ps, pe) else None, "next_start": following(kind, start) if periods_has(conn, following(kind, start), bounds(kind, following(kind, start))[1]) else None}
    r["narrative"] = narrative(r)
    return r


def periods_has(conn: sqlite3.Connection, lo: date, hi: date) -> bool:
    return conn.execute("SELECT 1 FROM daily_metrics WHERE scope=? AND day BETWEEN ? AND ? LIMIT 1", (BUILDING, lo.isoformat(), hi.isoformat())).fetchone() is not None


def narrative(r: dict) -> list[str]:
    """Plain-English paragraphs from the figures. A fixed template: it can only repeat numbers it was given."""
    out = []
    who = "week" if r["kind"] == "week" else "month"
    s1 = f"Over {r['n_days']} day{'' if r['n_days'] == 1 else 's'} the building used {_n(r['total_kwh'])} kWh, an average of {_n(r['avg_kwh'])} kWh a day."
    ch = r["prev"]["change_pct"]
    if ch is not None:
        s1 += f" That is {abs(ch):.1f}% {'more' if ch > 0 else 'less'} per day than the {'previous week' if who == 'week' else 'previous month'} ({r['prev']['label']})."
    if r["n_days"] < r["n_expected"]:
        s1 += f" Only {r['n_days']} of the {r['n_expected']} days in this {who} have data so far, so totals are partial."
    out.append(s1)
    if r["vs_typical_pct"] is not None:
        out.append(f"Compared with the typical level for the same kind of days, the {who} was {abs(r['vs_typical_pct']):.1f}% {'above' if r['vs_typical_pct'] > 0 else 'below'} typical.")
    if r["peak"] and r["peak"]["kw"]:
        p = r["peak"]
        out.append(f"Peak demand was {_n(p['kw'])} kW on {date.fromisoformat(p['day']).strftime('%A %d %B')} at {p['time']}." +
                   (f" Working days averaged {_n(r['weekday_avg'])} kWh and non-working days {_n(r['weekend_avg'])} kWh." if r["weekday_avg"] and r["weekend_avg"] else ""))
    if r["leaders"]:
        l = r["leaders"][0]
        out.append(f"The largest meter was {l['label']} with {_n(l['kwh'])} kWh, {l['share_pct']:.1f}% of the building total.")
    fc = r["flag_counts"]
    out.append(f"{fc['critical'] + fc['warning']} anomalies were flagged ({fc['critical']} critical, {fc['warning']} warning); {fc['open']} still need review." if fc["critical"] + fc["warning"] else "No anomalies were flagged.")
    if r["bad_total"]:
        out.append(f"{r['bad_total']} meters currently look faulty or suspect, so their figures should be checked before they are relied on.")
    if r["n_complete"] < r["n_days"]:
        out.append(f"{r['n_days'] - r['n_complete']} day(s) had less than complete building data; totals for those days may be low.")
    if r["bill"]:
        b = r["bill"]
        out.append(f"{b['bills']} KPLC bills end in this month: {_n(b['units_kwh'])} kWh billed for KES {_n(b['amount_kes'])}" + (f", {b['flagged']} of them flagged." if b["flagged"] else "."))
    return out


def csv_text(rep: dict) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["report", rep["label"], "from", rep["start"].isoformat(), "to", rep["end"].isoformat()])
    w.writerow(["day", "day_type", "total_kwh", "peak_kw", "peak_time", "coverage_pct", "typical_kwh", "vs_typical_pct", "critical_flags", "warning_flags"])
    for d in rep["days"]:
        w.writerow([d["day"], d["day_type"], _r(d["total_kwh"]), _r(d["peak_kw"]), d["peak_time_local"], _r(d["coverage_pct"]), _r(d["baseline_kwh"]), _r(d["vs_baseline_pct"]), d["n_critical"], d["n_warning"]])
    w.writerow([])
    w.writerow(["total_kwh", _r(rep["total_kwh"], 0), "average_kwh_per_day", _r(rep["avg_kwh"], 0)])
    w.writerow(["largest meters", "kwh", "share_pct"])
    for l in rep["leaders"]:
        w.writerow([l["label"], _r(l["kwh"], 0), _r(l["share_pct"])])
    return buf.getvalue()


def _r(v, d=1):
    return "" if v is None else round(v, d)
