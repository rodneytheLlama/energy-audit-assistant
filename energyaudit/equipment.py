"""Itemised equipment: lamps, computers, printers, lifts, chillers ... and how much power each item uses."""
# WHERE THIS FITS: the meter register says WHERE power is measured; this module says WHAT uses it. The lecturer asked to go down to
# the individual equipment, so each item has a nameplate power, a standby power and a daily pattern of use.
# TWO KINDS OF NUMBER, NEVER MIXED UP: an item with its own measuring channel (monitored = 1, e.g. a smart plug or a sub-circuit
# meter) shows MEASURED values (kW, voltage, current, power factor). Every other item shows an ESTIMATE = quantity x power x how
# much of the day it normally runs. The page always says which one you are looking at.
# HOW THE ESTIMATE WORKS: kW at a time of day = qty x (running W x duty + standby W x (1 - duty)) / 1000, where duty (0..1) is the
# share of the item that is normally on at that time, taken from a named daily PATTERN (profile) such as 'office' or 'lighting'.
from __future__ import annotations

import csv
import io
import re
import sqlite3
from datetime import date, datetime, timedelta

from .db import now_iso
from .sampledata_uon import shape as _shape

# Daily patterns an item can follow. Each maps to a curve of 0..1 over the day (weekday, weekend) used by the sample building.
PROFILES = {
    "office": "Office hours (about 07:00-19:00 on weekdays)", "lecture": "Teaching hours", "lab": "Labs: long hours, some use at weekends",
    "server": "Always on, slightly busier by day", "lift": "Peaks at start, lunch and end of day", "hvac": "Cooling follows occupancy",
    "pump": "Morning and evening filling", "lighting": "Dusk to dawn (common areas, parking)", "cafe": "Meal times",
    "library": "Long opening hours", "security": "Always on", "standby": "Always on", "bank": "Banking hours",
    "always": "Always on", "indoor_lighting": "Lit while people are in",
}

CATEGORIES = ["Lighting", "Computing", "Printing and copying", "Cooling and ventilation", "Lifts", "Water and pumps", "IT infrastructure",
              "Kitchen and catering", "Security and safety", "Teaching and AV", "Other"]

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")


def duty(profile: str, hour: float, weekday: bool) -> float:
    """Share (0..1) of the item normally running at this local hour."""
    if profile == "always":
        return 1.0
    if profile == "indoor_lighting":
        return min(1.0, _shape("office", hour, weekday) * 1.05 + (0.04 if weekday else 0.02))
    try:
        return max(0.0, min(1.0, _shape(profile, hour, weekday)))
    except ValueError:
        return _shape("office", hour, weekday)


def est_kw(eq: dict, hour: float, weekday: bool) -> float:
    d = duty(eq["profile"], hour, weekday)
    return eq["qty"] * (eq["rated_w"] * d + eq["standby_w"] * (1 - d)) / 1000.0


def est_curve(eq: dict, weekday: bool, step_min: int = 30) -> list[float]:
    """Estimated kW for every slot of a typical weekday / weekend day."""
    return [est_kw(eq, i * step_min / 60.0, weekday) for i in range(24 * 60 // step_min)]


def est_daily_kwh(eq: dict, weekday: bool, step_min: int = 30) -> float:
    return sum(est_curve(eq, weekday, step_min)) * step_min / 60.0


def est_standby_kwh(eq: dict, weekday: bool, step_min: int = 30) -> float:
    """Part of the day's energy that is standby draw (the item is 'off' but still plugged in)."""
    tot = 0.0
    for i in range(24 * 60 // step_min):
        d = duty(eq["profile"], i * step_min / 60.0, weekday)
        tot += eq["qty"] * eq["standby_w"] * (1 - d) / 1000.0 * step_min / 60.0
    return tot


def month_kwh(eq: dict, year: int, month: int) -> float:
    first = date(year, month, 1)
    nxt = date(year + (month == 12), month % 12 + 1, 1)
    wk = est_daily_kwh(eq, True)
    we = est_daily_kwh(eq, False)
    n = (nxt - first).days
    weekend = sum(1 for i in range(n) if (first + timedelta(days=i)).weekday() >= 5)
    return wk * (n - weekend) + we * weekend


def problems(conn: sqlite3.Connection, f: dict, current_id: str | None = None) -> list[str]:
    out = []
    eid = (f.get("equipment_id") or "").strip()
    if not ID_RE.match(eid):
        out.append("The equipment ID may use letters, digits, dot, dash and underscore (up to 40 characters).")
    elif current_id is None and conn.execute("SELECT 1 FROM equipment WHERE equipment_id=?", (eid,)).fetchone():
        out.append(f"Equipment {eid} already exists.")
    elif current_id is None and conn.execute("SELECT 1 FROM meters WHERE meter_id=?", (eid,)).fetchone():
        out.append(f"{eid} is already a meter ID. Equipment and meters share one ID space.")
    if not (f.get("name") or "").strip():
        out.append("Give the item a name such as “LED panel 600x600, 36 W”.")
    try:
        if float(f.get("rated_w")) <= 0:
            raise ValueError
    except (TypeError, ValueError):
        out.append("Running power must be a number above 0 (watts for ONE unit).")
    try:
        if int(f.get("qty") or 1) < 1:
            raise ValueError
    except (TypeError, ValueError):
        out.append("Quantity must be a whole number of at least 1.")
    try:
        if float(f.get("standby_w") or 0) < 0:
            raise ValueError
    except (TypeError, ValueError):
        out.append("Standby power must be 0 or more.")
    if f.get("profile") and f["profile"] not in PROFILES:
        out.append(f"Pattern of use must be one of: {', '.join(PROFILES)}.")
    if f.get("meter_id") and not conn.execute("SELECT 1 FROM meters WHERE meter_id=?", (f["meter_id"],)).fetchone():
        out.append(f"Meter {f['meter_id']} is not registered.")
    pf = f.get("power_factor")
    if pf not in (None, "") and not (0.1 <= float(pf) <= 1.0):
        out.append("Power factor must be between 0.1 and 1.")
    return out


def save(conn: sqlite3.Connection, f: dict, current_id: str | None = None) -> list[str]:
    """Insert or update one item. Returns problems (empty = saved)."""
    errs = problems(conn, f, current_id)
    if errs:
        return errs
    pf = f.get("power_factor")
    vals = (f["name"].strip()[:100], (f.get("category") or "Other").strip()[:60], (f.get("meter_id") or None), (f.get("area") or "").strip()[:80] or None,
            int(f.get("qty") or 1), float(f["rated_w"]), float(f.get("standby_w") or 0), f.get("profile") or "office",
            float(f["voltage_v"]) if f.get("voltage_v") not in (None, "") else None, int(f.get("phases") or 1),
            float(pf) if pf not in (None, "") else None, 1 if str(f.get("monitored", "")).lower() in ("1", "yes", "true", "y", "on") else 0,
            (f.get("notes") or "").strip()[:300] or None)
    if current_id:
        conn.execute("UPDATE equipment SET name=?,category=?,meter_id=?,area=?,qty=?,rated_w=?,standby_w=?,profile=?,voltage_v=?,phases=?,power_factor=?,monitored=?,notes=? WHERE equipment_id=?",
                     vals + (current_id,))
    else:
        conn.execute("INSERT INTO equipment(name,category,meter_id,area,qty,rated_w,standby_w,profile,voltage_v,phases,power_factor,monitored,notes,equipment_id,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     vals + (f["equipment_id"].strip(), now_iso()))
    conn.commit()
    return []


_HEAD = {"equipmentid": "equipment_id", "id": "equipment_id", "name": "name", "item": "name", "category": "category", "meterid": "meter_id", "meter": "meter_id",
         "area": "area", "location": "area", "qty": "qty", "quantity": "qty", "ratedw": "rated_w", "watts": "rated_w", "power": "rated_w", "standbyw": "standby_w",
         "standby": "standby_w", "profile": "profile", "pattern": "profile", "voltagev": "voltage_v", "voltage": "voltage_v", "phases": "phases",
         "powerfactor": "power_factor", "pf": "power_factor", "monitored": "monitored", "notes": "notes"}


def import_list(conn: sqlite3.Connection, data: bytes) -> tuple[int, int, list[str]]:
    """Add or update items from a CSV (equipment_id, name, category, meter_id, area, qty, rated_w, standby_w, profile ...). Returns (added, updated, problems)."""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1252")
    rows = [r for r in csv.reader(io.StringIO(text)) if any(c.strip() for c in r)]
    if not rows:
        return 0, 0, ["The file is empty."]
    cols = {}
    for i, h in enumerate(rows[0]):
        k = _HEAD.get(re.sub(r"[^a-z0-9]", "", h.lower()))
        if k and k not in cols:
            cols[k] = i
    for need in ("equipment_id", "name", "rated_w"):
        if need not in cols:
            return 0, 0, [f"The file needs a header row with at least equipment_id, name and rated_w (missing {need})."]
    added = updated = 0
    errs = []
    for n, r in enumerate(rows[1:], start=2):
        f = {k: (r[i].strip() if i < len(r) else "") for k, i in cols.items()}
        exists = conn.execute("SELECT 1 FROM equipment WHERE equipment_id=?", (f.get("equipment_id", ""),)).fetchone() is not None
        e = save(conn, f, current_id=f.get("equipment_id") if exists else None)
        if e:
            errs.append(f"Row {n} ({f.get('equipment_id') or 'no ID'}): {e[0]}")
        elif exists:
            updated += 1
        else:
            added += 1
    return added, updated, errs


# ---- queries ----
def all_items(conn: sqlite3.Connection, category: str | None = None, meter: str | None = None, q: str | None = None) -> list[dict]:
    sql, args = """SELECT e.*, m.label AS meter_label FROM equipment e LEFT JOIN meters m ON m.meter_id=e.meter_id WHERE 1=1""", []
    if category:
        sql += " AND e.category=?"; args.append(category)
    if meter:
        sql += " AND e.meter_id=?"; args.append(meter)
    if q:
        sql += " AND (e.name LIKE ? OR e.area LIKE ? OR e.equipment_id LIKE ?)"; args += [f"%{q}%"] * 3
    out = []
    for r in conn.execute(sql + " ORDER BY e.category, e.name", args):
        d = dict(r)
        d["wk_kwh"] = est_daily_kwh(d, True)
        d["we_kwh"] = est_daily_kwh(d, False)
        d["installed_kw"] = d["qty"] * d["rated_w"] / 1000.0
        d["standby_kw"] = d["qty"] * d["standby_w"] / 1000.0
        out.append(d)
    return out


def category_totals(items: list[dict]) -> list[dict]:
    tot = sum(i["wk_kwh"] for i in items) or 1.0
    by: dict[str, dict] = {}
    for i in items:
        c = by.setdefault(i["category"], {"category": i["category"], "items": 0, "units": 0, "installed_kw": 0.0, "wk_kwh": 0.0, "standby_wk_kwh": 0.0})
        c["items"] += 1
        c["units"] += i["qty"]
        c["installed_kw"] += i["installed_kw"]
        c["wk_kwh"] += i["wk_kwh"]
        c["standby_wk_kwh"] += est_standby_kwh(i, True)
    for c in by.values():
        c["share_pct"] = c["wk_kwh"] / tot * 100
    return sorted(by.values(), key=lambda c: -c["wk_kwh"])


def measured_day(conn: sqlite3.Connection, equipment_id: str, day: str, s) -> list[tuple[datetime, dict]]:
    """Measured samples for one local day: [(time, {param: value})]. Empty if the item has no channel or no data that day."""
    from .timeutil import day_bounds, parse_utc
    lo, hi = day_bounds(date.fromisoformat(day), s.tz)
    from .timeutil import fmt_utc
    d: dict[str, dict] = {}
    for r in conn.execute("SELECT ts_utc, param, value FROM measurements WHERE source=? AND ts_utc>=? AND ts_utc<? ORDER BY ts_utc", (equipment_id, fmt_utc(lo), fmt_utc(hi))):
        d.setdefault(r["ts_utc"], {})[r["param"]] = r["value"]
    return [(parse_utc(t), v) for t, v in sorted(d.items())]


def inventory_coverage(conn: sqlite3.Connection, meter_id: str, weekday: bool = True) -> dict | None:
    """How much of a meter's typical daily energy the itemised equipment explains (estimate / metered). None if nothing to compare."""
    items = [i for i in all_items(conn, meter=meter_id)]
    if not items:
        return None
    est = sum(i["wk_kwh"] if weekday else i["we_kwh"] for i in items)
    r = conn.execute("SELECT baseline_kwh, total_kwh FROM daily_metrics WHERE scope=? AND day_type=? AND total_kwh IS NOT NULL ORDER BY day DESC LIMIT 1", (meter_id, "weekday" if weekday else "weekend")).fetchone()
    if not r:
        return None
    metered = r["baseline_kwh"] or r["total_kwh"]
    return {"estimated_kwh": est, "metered_kwh": metered, "pct": est / metered * 100 if metered else None, "items": len(items)}
