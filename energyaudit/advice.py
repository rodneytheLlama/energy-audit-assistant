"""Analytics: what uses the most power, when, and what to do about it (rule-based expert advice)."""
# WHERE THIS FITS: the lecturer asked for a section that finds the equipment using the most power, shows WHEN it uses it, and gives
# expert advice on improving efficiency. This module computes the three answers from stored data only (equipment list, readings,
# measurements, bills). It never invents a figure and it does not use the AI: every recommendation is a written rule with a visible
# trigger, so a facilities manager can see exactly why it appears and check the arithmetic.
# THE RECOMMENDATION RULES (each says what it saw, why it matters, what to do and what it would save, with the assumption stated):
#   out_of_hours   the building keeps drawing power at night      standby   items draw power while 'off'
#   lighting       old lamps that LEDs can replace                cooling   cooling that runs outside occupied hours
#   power_factor   meters with a low power factor                 demand    a peaky load profile that raises the demand charge
#   categories     the biggest category gets its own tips         inventory gaps and untrusted meters
# SAVINGS ARE ESTIMATES. Each carries its assumption ("assumes half the standby draw is removed") and is priced at the building's own
# average rate from its KPLC bills, or the fallback price in settings when there are no bills.
from __future__ import annotations

import sqlite3
import statistics
from collections import defaultdict
from datetime import date, datetime, timedelta

from . import equipment as eqm
from . import faults
from .analysis import BUILDING
from .settings import Settings
from .timeutil import fmt_utc, parse_utc

DAYS_PER_MONTH = 30.4


# ---- price of a kWh ----
def energy_rate(conn: sqlite3.Connection, s: Settings) -> dict:
    """KES per kWh saved. From the newest month of KPLC bills: everything except the demand charge (and the VAT on it) divided by the units.
    Saving a kWh does not reduce the demand charge, so it is left out. Falls back to the setting when no bills are loaded."""
    r = conn.execute("""SELECT SUM(total_amount) t, SUM(COALESCE(demand_charge,0)) d, SUM(units_kwh) u, SUM(COALESCE(vat,0)) v,
                               SUM(COALESCE(energy_charge,0)+COALESCE(demand_charge,0)+COALESCE(fuel_cost_charge,0)+COALESCE(forex_adjustment,0)+COALESCE(inflation_adjustment,0)) base
                        FROM bills WHERE substr(period_end,1,7)=(SELECT MAX(substr(period_end,1,7)) FROM bills)""").fetchone()
    if r and r["u"] and r["t"]:
        vat = (r["v"] / r["base"]) if r["base"] else 0.0
        rate = (r["t"] - (r["d"] or 0) * (1 + vat)) / r["u"]
        if rate > 0:
            return {"kes_per_kwh": rate, "source": "your latest KPLC bills (energy-related charges only)"}
    return {"kes_per_kwh": float(s["energy.tariff_fallback_kes"]), "source": "the fallback price in Settings (no KPLC bills loaded)"}


def demand_rate(conn: sqlite3.Connection) -> float | None:
    """KES per kVA of maximum demand per month, from bills that have a demand charge."""
    r = conn.execute("SELECT SUM(demand_charge) d, SUM(max_demand_kva) k FROM bills WHERE demand_charge>0 AND max_demand_kva>0 AND substr(period_end,1,7)=(SELECT MAX(substr(period_end,1,7)) FROM bills)").fetchone()
    return (r["d"] / r["k"]) if r and r["k"] else None


# ---- the biggest consumers ----
def top_consumers(conn: sqlite3.Connection, n: int = 12, category: str | None = None) -> list[dict]:
    """Equipment ranked by estimated energy on a typical month (weekdays and weekends weighted by the calendar)."""
    items = eqm.all_items(conn, category=category)
    total = sum(i["wk_kwh"] * 22 + i["we_kwh"] * 8.4 for i in items) or 1.0
    out = []
    for i in items:
        month = i["wk_kwh"] * 22 + i["we_kwh"] * 8.4
        stand = eqm.est_standby_kwh(i, True) * 22 + eqm.est_standby_kwh(i, False) * 8.4
        curve = eqm.est_curve(i, True)
        pk = max(range(len(curve)), key=lambda k: curve[k])
        out.append({**i, "month_kwh": month, "share_pct": month / total * 100, "standby_month_kwh": stand,
                    "standby_pct": stand / month * 100 if month else 0, "peak_kw": curve[pk], "peak_time": f"{pk // 2:02d}:{(pk % 2) * 30:02d}",
                    "hours_on": sum(1 for c in curve if c > i["qty"] * i["rated_w"] / 1000 * 0.5) / 2.0})
    out.sort(key=lambda r: -r["month_kwh"])
    return out[:n]


# ---- when the power is used ----
def load_heatmap(conn: sqlite3.Connection, s: Settings, days: int = 28) -> dict | None:
    """Mean building kW for each weekday (0=Mon) and hour of the day, over the last `days` days that have readings. Also the peak slot and
    the out-of-hours level, so the page can say it in words."""
    last = conn.execute("SELECT MAX(day) d FROM daily_metrics WHERE scope=?", (BUILDING,)).fetchone()["d"]
    if last is None:
        return None
    lo = (date.fromisoformat(last) - timedelta(days=days - 1)).isoformat()
    cells: dict[tuple[int, int], list[float]] = defaultdict(list)
    q = """SELECT r.ts_utc t, SUM(r.kw) kw, COUNT(*) n FROM readings r JOIN meters m ON m.meter_id=r.meter_id
           WHERE r.day BETWEEN ? AND ? AND m.include_in_total=1 GROUP BY r.ts_utc"""
    rows = conn.execute(q, (lo, last)).fetchall()
    nmax = max((r["n"] for r in rows), default=0)
    for r in rows:
        if r["n"] < nmax * 0.95:                      # an interval where many meters were missing would look like a dip
            continue
        lt = parse_utc(r["t"]).astimezone(s.tz)
        cells[(lt.weekday(), lt.hour)].append(r["kw"])
    if not cells:
        return None
    grid = [[(statistics.mean(cells[(d, h)]) if cells.get((d, h)) else None) for h in range(24)] for d in range(7)]
    flat = [(grid[d][h], d, h) for d in range(7) for h in range(24) if grid[d][h] is not None]
    pk = max(flat)
    wk = [grid[d][h] for d in range(5) for h in range(24) if grid[d][h] is not None]
    night = [grid[d][h] for d in range(7) for h in (0, 1, 2, 3, 4) if grid[d][h] is not None]
    wk_day = [grid[d][h] for d in range(5) for h in range(8, 17) if grid[d][h] is not None]
    return {"grid": grid, "max": pk[0], "peak": {"kw": pk[0], "weekday": pk[1], "hour": pk[2]}, "night_kw": statistics.mean(night) if night else None,
            "day_kw": statistics.mean(wk_day) if wk_day else None, "from": lo, "to": last, "mean_kw": statistics.mean(wk) if wk else None}


# ---- recommendations ----
def _rec(rid, title, finding, why, actions, kwh_month=0.0, assumption="", evidence=None, effort="Low", rate=0.0, extra_kes=0.0):
    return {"id": rid, "title": title, "finding": finding, "why": why, "actions": actions, "kwh_month": max(0.0, kwh_month), "kes_month": max(0.0, kwh_month) * rate + extra_kes,
            "assumption": assumption, "evidence": evidence or [], "effort": effort}


# keyword in an item's name -> (lamp it can be replaced by, watts of the replacement per unit counted in the item's rating)
LAMP_UPGRADES = [("incandescent", 9.0, "9 W LED bulb"), ("halogen", 8.0, "8 W LED lamp"), ("fluorescent", 0.5, "LED tube / panel (about half the power)"), ("cfl", 0.4, "LED lamp")]


def recommendations(conn: sqlite3.Connection, s: Settings) -> list[dict]:
    rate = energy_rate(conn, s)["kes_per_kwh"]
    items = eqm.all_items(conn)
    recs: list[dict] = []
    inv_month = sum(i["wk_kwh"] * 22 + i["we_kwh"] * 8.4 for i in items) or 0.0

    # 1. out-of-hours load
    hm = load_heatmap(conn, s)
    if hm and hm["night_kw"] and hm["day_kw"] and hm["night_kw"] / hm["day_kw"] >= 0.25:
        night, day = hm["night_kw"], hm["day_kw"]
        saving = 0.20 * night * 8 * DAYS_PER_MONTH                  # assume a fifth of the night load can be switched off
        recs.append(_rec("out_of_hours", "Cut the load that runs overnight",
                         f"Between 00:00 and 05:00 the building still draws {night:,.0f} kW on average, {night / day * 100:.0f}% of its weekday working-hours level ({day:,.0f} kW).",
                         "Power that runs when nobody is working buys nothing. It is usually left-on equipment, lighting and cooling that nobody owns.",
                         ["Do a night walk-round with the Overnight baseload anomaly list in hand and write down what is still on.",
                          "Put timers or building-management schedules on cooling plant, pumps and corridor lighting.",
                          "Agree a switch-off routine (screens, printers, kitchen equipment) and give it an owner per floor."],
                         saving, "Assumes 20% of the overnight load can be switched off for 8 hours a night.", [("Overnight baseload", "/anomalies")], "Low", rate))
    # 2. standby
    stand = sum(eqm.est_standby_kwh(i, True) * 22 + eqm.est_standby_kwh(i, False) * 8.4 for i in items if i["profile"] != "always")
    if inv_month and stand / inv_month >= 0.02:
        top = sorted(items, key=lambda i: -(eqm.est_standby_kwh(i, True) * 22 + eqm.est_standby_kwh(i, False) * 8.4) * (i["profile"] != "always"))[:3]
        recs.append(_rec("standby", "Stop equipment drawing power while switched off",
                         f"Itemised equipment draws about {stand:,.0f} kWh a month on standby when it is not in use ({stand / inv_month * 100:.1f}% of the itemised energy). "
                         f"Largest: {', '.join(i['name'] for i in top)}.",
                         "Computers, monitors, printers and copiers use power all night and weekend to stay 'ready'.",
                         ["Set printers and copiers to deep sleep after 15 minutes and to power off overnight.", "Use smart power strips on desks so screens and chargers switch off with the computer.",
                          "Enable computer sleep and hibernate through group policy and check it actually applies."],
                         stand * 0.5, "Assumes half of the standby draw is removed.", [("Equipment", "/equipment")], "Low", rate))
    # 3. lighting
    lamp_save, lamp_units, lamp_names = 0.0, 0, []
    for i in items:
        if i["category"] != "Lighting":
            continue
        nm = i["name"].lower()
        for kw_, factor, _what in LAMP_UPGRADES:
            if kw_ in nm:
                new_w = factor if factor >= 5 else i["rated_w"] * factor
                new_w = min(new_w, i["rated_w"])
                lamp_save += i["qty"] * (i["rated_w"] - new_w) / 1000 * (i["wk_kwh"] / max(i["qty"] * i["rated_w"] / 1000, 1e-9) * 22 + i["we_kwh"] / max(i["qty"] * i["rated_w"] / 1000, 1e-9) * 8.4)
                lamp_units += i["qty"]
                lamp_names.append(i["name"])
                break
    if lamp_save > 100:
        recs.append(_rec("lighting", "Replace old lamps with LED",
                         f"{lamp_units:,} older lamps and tubes ({', '.join(sorted(set(lamp_names))[:3])}) are still in use.",
                         "LED gives the same light for roughly half to a tenth of the power and lasts several times longer, so it also cuts maintenance.",
                         ["Replace the oldest and longest-running fittings first (stairwells, corridors, car park).", "Add occupancy or daylight sensors in meeting rooms, stores and toilets.",
                          "Keep a note of the lamps you replaced so the Equipment list stays correct."],
                         lamp_save, "Assumes each old lamp is replaced by an LED with the power shown, and the same hours of use.", [("Lighting equipment", "/equipment?category=Lighting")], "Medium", rate))
    # 4. cooling outside occupied hours
    cool = [i for i in items if i["category"] == "Cooling and ventilation"]
    if cool:
        we_share = sum(i["we_kwh"] * 8.4 for i in cool) / max(sum(i["wk_kwh"] * 22 + i["we_kwh"] * 8.4 for i in cool), 1)
        off_hours = 0.0
        for i in cool:
            for wk, n in ((True, 22), (False, 8.4)):
                for k, v in enumerate(eqm.est_curve(i, wk)):
                    h = k / 2.0
                    if (not wk) or h < 6 or h >= 20:
                        off_hours += v * 0.5 * n
        tot_cool = sum(i["wk_kwh"] * 22 + i["we_kwh"] * 8.4 for i in cool)
        if tot_cool and off_hours / tot_cool >= 0.15:
            recs.append(_rec("cooling", "Run cooling only when people are there",
                             f"About {off_hours / tot_cool * 100:.0f}% of the itemised cooling energy ({off_hours:,.0f} kWh a month) is used at night and at weekends.",
                             "Cooling is usually the largest single load in an office tower. Pre-cooling needs an hour, not a night.",
                             ["Schedule chillers and air-handling units to start about one hour before occupancy and stop 30 minutes before the end of the day.",
                              "Raise the cooling set-point by 1-2 °C (each degree saves roughly 3-5% of cooling energy).", "Check the chiller sequencing so only the plant needed is running."],
                             off_hours * 0.35, "Assumes 35% of the night and weekend cooling energy can be avoided with schedules and set-points.", [("Cooling equipment", "/equipment?category=Cooling+and+ventilation")], "Medium", rate))
    # 5. power factor
    pfs = []
    for r in conn.execute("""SELECT m.meter_id, m.label, AVG(x.value) pf FROM measurements x JOIN meters m ON m.meter_id=x.source
                             JOIN measurements k ON k.source=x.source AND k.ts_utc=x.ts_utc AND k.param='kw' AND k.value>1
                             WHERE x.param='power_factor' GROUP BY m.meter_id"""):
        pfs.append(dict(r))
    healthy = faults.health(conn)
    low = [p for p in pfs if p["pf"] < float(s["energy.pf_target"]) and healthy.get(p["meter_id"], {}).get("state", "ok") == "ok"]
    if low:
        low.sort(key=lambda p: p["pf"])
        kva_cut = 0.0
        for p in low:
            kw = conn.execute("SELECT AVG(value) v FROM measurements WHERE source=? AND param='kw'", (p["meter_id"],)).fetchone()["v"] or 0
            kva_cut += max(0.0, kw / p["pf"] - kw / float(s["energy.pf_target"]))
        dr = demand_rate(conn)
        recs.append(_rec("power_factor", "Correct low power factor",
                         f"{len(low)} meters average a power factor below {float(s['energy.pf_target']):.2f}; the lowest are " + ", ".join(f"{p['label']} ({p['pf']:.2f})" for p in low[:3]) + ".",
                         "A low power factor means the supply and cables carry more current than the useful power needs. It limits capacity, adds losses and many tariffs surcharge it.",
                         ["Fit automatic power-factor-correction capacitor banks on the plant meters first (lifts, pumps, chillers).", "Check with KPLC what power-factor threshold and surcharge your tariff applies.",
                          "Replace old ballasts and lightly loaded motors that run at poor power factor."],
                         0.0, f"Raising each to {float(s['energy.pf_target']):.2f} would lower apparent power by about {kva_cut:,.0f} kVA." + (" Priced at your demand charge." if dr else " No demand charge on file, so no money value is given."),
                         [("Meters", "/meters")], "Medium", rate, extra_kes=(kva_cut * dr if dr else 0.0)))
    # 6. peaky profile
    if hm and hm["max"] and hm["mean_kw"] and hm["mean_kw"] / hm["max"] < 0.55 and demand_rate(conn):
        dr = demand_rate(conn)
        cut_kva = hm["max"] * 0.05 / 0.92
        recs.append(_rec("demand", "Flatten the demand peak",
                         f"The building's busiest hour averages {hm['max']:,.0f} kW but a typical weekday hour is {hm['mean_kw']:,.0f} kW: the peak is {hm['max'] / hm['mean_kw']:.1f}× the average.",
                         "KPLC bills a maximum-demand charge on the highest demand in the month, so a short peak costs a whole month.",
                         ["Stagger the start-up of chillers, pumps and lifts instead of starting them all at 06:00-07:00.", "Pre-cool before the peak and shed non-essential loads for the peak hour.",
                          "Watch the Anomalies page for peak-demand flags and find the cause the same day."],
                         0.0, "Assumes the peak can be cut by 5%. Priced at your demand charge per kVA.", [("When it is used", "/analytics#when")], "Medium", rate, extra_kes=cut_kva * dr))
    # 7. biggest categories
    cats = eqm.category_totals(items)
    have = {r["id"] for r in recs}
    for c in cats[:3]:
        tip = CATEGORY_TIPS.get(c["category"])
        if (c["category"] == "Cooling and ventilation" and "cooling" in have) or (c["category"] == "Lighting" and "lighting" in have):
            continue                                                 # a more specific recommendation already covers it
        if tip and c["share_pct"] >= 12:
            recs.append(_rec("cat_" + c["category"].lower().split()[0], f"{c['category']}: where the savings usually are",
                             f"{c['category']} is {c['share_pct']:.0f}% of the itemised energy ({c['units']:,} units, {c['installed_kw']:,.0f} kW installed).", tip["why"], tip["actions"],
                             c["wk_kwh"] * DAYS_PER_MONTH * tip["pct"] / 100, f"Assumes a {tip['pct']}% reduction is achievable (typical for these measures).", [(c["category"], f"/equipment?category={c['category'].replace(' ', '+')}")], tip["effort"], rate))
    # 8. data you can trust
    cnt = faults.counts(conn)
    if cnt["faulty"] + cnt["suspect"]:
        recs.append(_rec("meters", "Fix the meters before trusting their numbers",
                         f"{cnt['faulty']} meters look faulty and {cnt['suspect']} are suspect.",
                         "Every total, baseline, bill check and recommendation on this page is only as good as the meters under it.",
                         ["Open Meter health and work down the list, critical first.", "Record the result on each fault (acknowledge with a note) and mark repaired meters as active.", "Re-run the checks after the repair."],
                         0.0, "", [("Meter health", "/meters/health")], "Low", rate))
    # 9. inventory
    gaps = []
    for m in conn.execute("SELECT DISTINCT meter_id FROM equipment WHERE meter_id IS NOT NULL"):
        cv = eqm.inventory_coverage(conn, m["meter_id"])
        if cv and cv["pct"] is not None and cv["pct"] < 75:
            gaps.append((m["meter_id"], cv["pct"]))
    nometer = conn.execute("SELECT COUNT(*) c FROM meters m WHERE NOT EXISTS (SELECT 1 FROM equipment e WHERE e.meter_id=m.meter_id)").fetchone()["c"]
    if gaps or nometer:
        recs.append(_rec("inventory", "Complete the equipment list",
                         (f"{len(gaps)} meters have equipment that explains less than 75% of their energy. " if gaps else "") + (f"{nometer} meters have no equipment listed at all." if nometer else ""),
                         "Advice can only name what is itemised. The gap between a meter and its equipment is energy that nobody has accounted for.",
                         ["Walk the floors of the largest gaps and add what you find on the Equipment page.", "Import a list from your asset register (Equipment > Import)."],
                         0.0, "", [("Equipment", "/equipment")], "Low", rate))
    # order: money first, then ones with a kWh figure, then the rest
    recs.sort(key=lambda r: (-r["kes_month"], -r["kwh_month"]))
    total_kes = sum(r["kes_month"] for r in recs) or 1
    for r in recs:
        share = r["kes_month"] / total_kes
        r["priority"] = "high" if share >= 0.30 else ("medium" if share >= 0.10 else "low")
        if r["kes_month"] == 0:
            r["priority"] = "medium" if r["id"] in ("meters", "power_factor") else "low"
    return recs


CATEGORY_TIPS = {
    "Cooling and ventilation": {"pct": 12, "effort": "Medium", "why": "Cooling is normally the biggest load in an office tower, and it follows the weather and the occupancy.",
                                "actions": ["Use variable-speed drives on fans and pumps.", "Clean coils and filters twice a year.", "Seal and shade the windows that let in the most sun."]},
    "Computing": {"pct": 10, "effort": "Low", "why": "Many computers are left on out of hours, and old desktops use two to three times what a laptop does.",
                  "actions": ["Enable sleep after 10 minutes and shut down at the end of the day.", "Prefer laptops or small-form-factor desktops when replacing.", "Use eco-mode on monitors."]},
    "Lighting": {"pct": 25, "effort": "Medium", "why": "Lighting runs for most of the day in offices and is the easiest load to cut with sensors and LED.",
                 "actions": ["Fit occupancy sensors in intermittently used rooms.", "Split switching so rooms by the window can be off in daylight.", "Clean fittings: dirt can cut light by 20%."]},
    "Lifts": {"pct": 8, "effort": "High", "why": "Lift energy is mostly motor and standby; modern drives recover energy when going down.",
              "actions": ["Switch off car lights and fans when idle.", "Use group control so fewer lifts run at quiet times.", "Ask about regenerative drives at the next upgrade."]},
    "Printing and copying": {"pct": 25, "effort": "Low", "why": "A copier draws far more while warming up than printing, and idle machines still draw all night.",
                             "actions": ["Replace many small printers by a few shared devices.", "Make duplex and sleep mode the default.", "Switch machines off overnight with a timer."]},
    "IT infrastructure": {"pct": 10, "effort": "Medium", "why": "Server rooms run all day, and every watt of IT needs about half a watt of cooling on top.",
                          "actions": ["Raise the cold-aisle temperature to 24-26 °C.", "Retire or virtualise idle servers.", "Separate hot and cold air with blanking panels."]},
    "Water and pumps": {"pct": 10, "effort": "Medium", "why": "Pumps often run at full speed against a throttled valve.",
                        "actions": ["Fit variable-speed drives.", "Fill tanks outside the electricity peak where possible.", "Fix leaks: pumping water that leaks is energy lost twice."]},
    "Kitchen and catering": {"pct": 10, "effort": "Low", "why": "Cooking and cold storage are heavy, and equipment is often switched on long before it is needed.",
                             "actions": ["Switch on cooking equipment only when needed.", "Check cold-room door seals and set-points (-18 °C freezer, 3-5 °C cold room).", "Fit timers to hot-water and heating equipment."]},
}


def overview(conn: sqlite3.Connection, s: Settings) -> dict:
    items = eqm.all_items(conn)
    recs = recommendations(conn, s)
    rate = energy_rate(conn, s)
    return {"items": len(items), "units": sum(i["qty"] for i in items), "installed_kw": sum(i["installed_kw"] for i in items), "top": top_consumers(conn, 12),
            "categories": eqm.category_totals(items), "heatmap": load_heatmap(conn, s), "recs": recs, "rate": rate,
            "saving_kwh": sum(r["kwh_month"] for r in recs), "saving_kes": sum(r["kes_month"] for r in recs)}
