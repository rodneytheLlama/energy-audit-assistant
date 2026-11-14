"""Building-level context for the daily report and the summary: which meters used the most, and what the latest KPLC bills say."""
# WHERE THIS FITS: the report page, the summary's fact sheet (summary/facts.py) and the number checker (summary/verify.py) all
# need the same two answers: "which meters used the most today?" and "what do the newest KPLC bills add up to?". Asking one
# place keeps the three from ever disagreeing. Read-only: nothing here writes to the database.
# WHAT GOES IN, WHAT COMES OUT: in = a database connection (and settings, for bills); out = plain dicts and lists.
# WHY A MINIMUM OF METERS: "the largest consumer" says little for a building with two or three meters, so the leaders list stays
# empty below LEADERS_MIN_METERS and the report simply leaves that section out.
from __future__ import annotations

import sqlite3

from . import bills
from .analysis import BUILDING
from .settings import Settings

LEADERS_MIN_METERS = 5
LEADERS_SHOWN = 5
LEADERS_SUMMARY = 3        # the summary names only the biggest few; the report page lists LEADERS_SHOWN


# The meters that used the most energy on `day`, biggest first. Only meters that count towards the building total are ranked,
# so a sub-meter that sits inside another meter is never listed twice. 'share_pct' is the meter's kWh as a percentage of the
# building's kWh for that day, rounded to one decimal. Returns [] when the day has no building total or too few meters.
def meter_leaders(conn: sqlite3.Connection, day: str, n: int = LEADERS_SHOWN) -> list[dict]:
    b = conn.execute("SELECT total_kwh FROM daily_metrics WHERE day=? AND scope=?", (day, BUILDING)).fetchone()
    rows = conn.execute("""SELECT d.scope AS meter_id, d.total_kwh, d.peak_kw, d.coverage_pct, d.vs_baseline_pct,
                                  m.label, m.kplc_account, m.meter_no, m.location
                           FROM daily_metrics d JOIN meters m ON m.meter_id=d.scope
                           WHERE d.day=? AND d.scope!=? AND m.include_in_total=1 AND d.total_kwh IS NOT NULL
                           ORDER BY d.total_kwh DESC, d.scope""", (day, BUILDING)).fetchall()
    if not b or not b["total_kwh"] or len(rows) < LEADERS_MIN_METERS:
        return []
    out = []
    for r in rows[:n]:
        d = dict(r)
        d["total_kwh"] = round(float(r["total_kwh"]), 1)
        d["share_pct"] = round(float(r["total_kwh"]) / float(b["total_kwh"]) * 100, 1)
        out.append(d)
    return out


# How many meters are registered, and how many of them have readings on `day`.
def meter_counts(conn: sqlite3.Connection, day: str) -> dict:
    reg = conn.execute("SELECT COUNT(*) c FROM meters").fetchone()["c"]
    rep = conn.execute("SELECT COUNT(*) c FROM daily_metrics WHERE day=? AND scope!=?", (day, BUILDING)).fetchone()["c"]
    return {"registered": reg, "reporting": rep}


# The newest billing month on file, added up: how many bills, kWh, KES, how many were flagged (a 'warning' on the Bills page),
# how many readings were estimated, plus the flagged bills themselves (worst first, at most `show`). Whole kWh and whole KES are
# used on purpose: they are what a facilities manager quotes, and the number checker accepts exactly these rounded values.
# Returns None when no bills have been loaded.
def billing_overview(conn: sqlite3.Connection, settings: Settings, show: int = 5) -> dict | None:
    months = bills.bill_months(conn)
    if not months:
        return None
    month = months[0]
    rows = bills.bill_rows(conn, settings, month=month)
    if not rows:
        return None
    flagged = [r for r in rows if r["severity"] == "warning"]
    flagged.sort(key=lambda r: -abs(r["vs_history_pct"] or r["metered_diff_pct"] or 0))
    return {"month": month, "bills": len(rows), "meters": len({r["meter_id"] for r in rows}),
            "units_kwh": int(round(sum(r["units_kwh"] for r in rows))),
            "amount_kes": int(round(sum(r["total_amount"] or 0 for r in rows))),
            "flagged": len(flagged), "estimated": sum(1 for r in rows if r["read_type"] == "estimated"),
            "flagged_bills": flagged[:show]}


# What the register and the newest bill say about ONE meter (shown when a single meter is chosen on the report). Any part may be None.
def meter_card(conn: sqlite3.Connection, settings: Settings, meter_id: str) -> dict | None:
    m = conn.execute("SELECT * FROM meters WHERE meter_id=?", (meter_id,)).fetchone()
    if m is None:
        return None
    last = conn.execute("SELECT MAX(period_end) p FROM bills WHERE meter_id=?", (meter_id,)).fetchone()["p"]
    bill = None
    if last:
        rows = bills.bill_rows(conn, settings, month=last[:7], meter=meter_id)
        bill = next((r for r in rows if r["period_end"] == last), None)
    return {"meter": dict(m), "bill": bill}
