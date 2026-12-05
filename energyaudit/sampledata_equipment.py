"""Synthetic equipment lists, electrical measurements and planted meter faults for the University of Nairobi Towers sample."""
# WHERE THIS FITS: sampledata_uon.py makes 30 meters with kW readings and KPLC bills. This module adds what the lecturer asked for
# on top: (1) richer meter details (type, floor, area served, make, CT ratio ...), (2) an itemised equipment list for every meter
# (lamps, computers, printers, lifts, chillers ...), (3) voltage / current / power factor / kVA / frequency for every meter and for
# the individually monitored equipment, and (4) meter FAULTS planted on purpose, written to the answer key so a test can check that
# the detector finds every one of them and does not accuse healthy meters.
# EVERYTHING IS MADE UP. Equipment counts and ratings are plausible for an office tower, not a survey of the real building. Replace them
# with the real inventory (Equipment page > Import) and the real meter details (Meters page).
# It uses its own random generator, so adding it did not change a single number in the existing sample files.
from __future__ import annotations

import csv
import math
import random
from datetime import date, datetime, timedelta
from pathlib import Path

from .equipment import est_daily_kwh, est_kw

SQRT3 = math.sqrt(3)

# kind -> power factor of that kind of load at full load, supply phases
PF0 = {"office": .95, "lecture": .93, "lab": .94, "server": .97, "lift": .84, "hvac": .88, "pump": .86, "lighting": .92, "cafe": .90,
       "library": .94, "security": .96, "standby": .95, "bank": .95}
SINGLE_PHASE = {"security", "bank"}

METER_TYPE = {"office": "Floor sub-meter", "lecture": "Sub-meter", "lab": "Sub-meter", "server": "Dedicated meter", "lift": "Plant meter", "hvac": "Plant meter",
              "pump": "Plant meter", "lighting": "Lighting meter", "cafe": "Tenant meter", "library": "Sub-meter", "security": "Sub-meter",
              "standby": "Changeover board", "bank": "Tenant meter"}
AREA = {"office": "Offices", "lecture": "Lecture hall, lighting, projector and air-conditioning", "lab": "Computer laboratory", "server": "Server room and its cooling",
        "lift": "Passenger lifts, motor and controls", "hvac": "Chillers, pumps and air-handling units", "pump": "Water booster and transfer pumps",
        "lighting": "Corridors, car park and external lighting", "cafe": "Kitchen, cold room and dining area", "library": "Reading rooms, public computers and cooling",
        "security": "CCTV, access control and control room", "standby": "Generator changeover and battery charger", "bank": "Bank branch (tenant): ATMs, offices, cooling"}
MAKES = [("Landis+Gyr", "E650 ZMD", "DLMS/COSEM over GSM"), ("Itron", "ACE6000", "DLMS/COSEM over GSM"), ("Hexing", "HXE310", "Modbus RTU via gateway"),
         ("Schneider Electric", "PM5560", "Modbus TCP"), ("Conlog", "BEC23", "STS pulse output + gateway")]

# kind -> list of (name, category, share of the meter's energy, nominal W per unit, standby W per unit, pattern of use, phases, power factor)
TEMPLATES: dict[str, list[tuple]] = {
    "office": [("LED panel 600x600, 36 W", "Lighting", .16, 36, 0, "indoor_lighting", 1, .90), ("Desktop computer", "Computing", .21, 110, 4, "office", 1, .92),
               ("Monitor 24 inch", "Computing", .06, 22, 1, "office", 1, .90), ("Laptop and charger", "Computing", .04, 45, 1, "office", 1, .90),
               ("Network laser printer", "Printing and copying", .05, 450, 8, "office", 1, .80), ("Photocopier", "Printing and copying", .05, 1200, 60, "office", 1, .85),
               ("Split air-conditioner", "Cooling and ventilation", .23, 2200, 15, "office", 1, .88), ("Refrigerator", "Kitchen and catering", .02, 90, 90, "always", 1, .75),
               ("Kettle, microwave and water dispenser", "Kitchen and catering", .04, 1100, 40, "office", 1, .98), ("Wi-Fi access point and network switch", "IT infrastructure", .03, 25, 25, "always", 1, .90)],
    "lecture": [("LED panel 600x600, 36 W", "Lighting", .26, 36, 0, "lecture", 1, .90), ("Ceiling projector", "Teaching and AV", .12, 280, 4, "lecture", 1, .90),
                ("PA system and microphones", "Teaching and AV", .05, 150, 10, "lecture", 1, .85), ("Split air-conditioner", "Cooling and ventilation", .38, 2200, 20, "lecture", 1, .88),
                ("Lectern computer", "Computing", .07, 110, 4, "lecture", 1, .92), ("Extractor fan", "Cooling and ventilation", .07, 60, 0, "lecture", 1, .80)],
    "lab": [("Desktop computer", "Computing", .43, 130, 5, "lab", 1, .92), ("Monitor 24 inch", "Computing", .10, 22, 1, "lab", 1, .90), ("LED panel 600x600, 36 W", "Lighting", .12, 36, 0, "lab", 1, .90),
            ("Split air-conditioner", "Cooling and ventilation", .24, 2200, 15, "lab", 1, .88), ("Network switch", "IT infrastructure", .04, 60, 60, "always", 1, .90), ("Laser printer", "Printing and copying", .03, 450, 8, "lab", 1, .80)],
    "server": [("Server rack", "IT infrastructure", .55, 450, 450, "always", 3, .97), ("Precision cooling unit", "Cooling and ventilation", .28, 4000, 600, "always", 3, .88),
               ("UPS (losses)", "IT infrastructure", .10, 1500, 1500, "always", 3, .95), ("LED lighting", "Lighting", .02, 36, 0, "always", 1, .90), ("Core network switch", "IT infrastructure", .03, 300, 300, "always", 3, .90)],
    "lift": [("Lift traction motor", "Lifts", .76, 15000, 150, "lift", 3, .84), ("Door drives and controller", "Lifts", .16, 800, 50, "lift", 3, .80), ("Car lighting and fan", "Lifts", .06, 100, 40, "lift", 1, .90)],
    "hvac": [("Chiller compressor", "Cooling and ventilation", .56, 55000, 1500, "hvac", 3, .88), ("Chilled-water pump", "Cooling and ventilation", .15, 11000, 0, "hvac", 3, .86),
             ("Air-handling unit fan", "Cooling and ventilation", .21, 7500, 0, "hvac", 3, .86), ("Cooling-tower fan", "Cooling and ventilation", .06, 5500, 0, "hvac", 3, .85)],
    "pump": [("Booster pump", "Water and pumps", .82, 7500, 0, "pump", 3, .86), ("Transfer pump", "Water and pumps", .12, 3000, 0, "pump", 3, .84), ("Pump control panel", "Water and pumps", .04, 150, 150, "always", 1, .90)],
    "lighting": [("LED floodlight, car park", "Lighting", .42, 120, 0, "lighting", 1, .92), ("Fluorescent tube T8 36 W with ballast", "Lighting", .28, 46, 0, "lighting", 1, .85),
                 ("Incandescent bulb 60 W, stairwell", "Lighting", .12, 60, 0, "lighting", 1, 1.0), ("Illuminated signage", "Lighting", .08, 80, 0, "lighting", 1, .90)],
    "cafe": [("Cooking range and oven", "Kitchen and catering", .30, 6000, 100, "cafe", 3, .98), ("Cold room and refrigeration", "Kitchen and catering", .24, 1500, 1500, "always", 3, .80),
             ("Dishwasher", "Kitchen and catering", .10, 3000, 20, "cafe", 3, .95), ("Extractor fan", "Cooling and ventilation", .10, 750, 0, "cafe", 1, .80),
             ("Fluorescent tube T8 36 W with ballast", "Lighting", .10, 46, 0, "cafe", 1, .85), ("Coffee machine and point of sale", "Kitchen and catering", .12, 1800, 40, "cafe", 1, .98)],
    "library": [("LED panel 600x600, 36 W", "Lighting", .28, 36, 0, "library", 1, .90), ("Public computer", "Computing", .20, 110, 4, "library", 1, .92),
                ("Split air-conditioner", "Cooling and ventilation", .32, 2200, 15, "library", 1, .88), ("Printer and copier", "Printing and copying", .06, 600, 30, "library", 1, .82),
                ("Book-security gates and RFID", "Security and safety", .04, 60, 60, "always", 1, .90)],
    "security": [("CCTV cameras and recorders", "Security and safety", .50, 15, 15, "always", 1, .92), ("Access-control panels", "Security and safety", .20, 40, 40, "always", 1, .92),
                 ("Control-room computers and monitors", "Computing", .30, 130, 20, "always", 1, .92)],
    "standby": [("Battery charger and changeover control", "Other", 1.0, 1200, 1200, "always", 1, .95)],
    "bank": [("ATM", "Other", .20, 600, 60, "bank", 1, .90), ("Desktop computer", "Computing", .24, 110, 4, "bank", 1, .92), ("LED panel 600x600, 36 W", "Lighting", .14, 36, 0, "bank", 1, .90),
             ("Split air-conditioner", "Cooling and ventilation", .30, 2200, 15, "bank", 1, .88), ("Safe, alarm and CCTV", "Security and safety", .12, 60, 60, "always", 1, .92)],
}

# Which items carry their own measuring channel in the demo (smart plug or sub-circuit meter): all plant, plus printers and copiers.
def _monitored(kind: str, name: str, category: str, k: int) -> bool:
    if kind in ("hvac", "lift", "pump", "server"):
        return True
    if category == "Printing and copying" and kind == "office" and k < 6:
        return True
    return kind == "cafe" and name.startswith("Cold room")


def _kind_index(meters: list[dict], kind: str, k: int) -> str:
    return [m["meter_id"] for m in meters if m["kind"] == kind][k]


# ---- planted meter faults ----
# Applied to the readings BEFORE the files are written (so the smart-meter CSV shows them) and recorded for the telemetry files.
def plant_meter_faults(meters: list[dict], kw: dict, missing: set, win_days: list[date], truth: list[dict], rng: random.Random) -> dict:
    last, prev = win_days[-1], win_days[-2]
    plan: dict[str, dict] = {}

    def add(mid: str, check: str, note: str, start_day: date, **kw_) -> None:
        plan[mid] = dict(check=check, since=start_day, **kw_)
        truth.append({"layer": "meter_fault", "meter": mid, "check": check, "from": start_day.isoformat(), "note": note})

    # silent: nothing at all for the last 2.5 days (communication failure)
    mid = _kind_index(meters, "lecture", 4)
    start = win_days[-3]
    for d in win_days[-3:]:
        for s in range(48):
            if d == start and s < 20:
                continue
            missing.add((mid, d, s))
    add(mid, "silent", "no readings for the last 2.5 days", start)
    # dead: reads zero for two days
    mid = _kind_index(meters, "lab", 2)
    for d in (prev, last):
        for s in range(48):
            kw[mid][(d, s)] = 0.05
    add(mid, "dead", "reads zero for two days", prev)
    # stuck: frozen at 7.5 kW for 20 hours
    mid = _kind_index(meters, "office", 9)
    for s in range(28, 48):
        kw[mid][(prev, s)] = 7.5
    for s in range(48):
        kw[mid][(last, s)] = 7.5
    add(mid, "stuck", "frozen at 7.5 kW for 34 hours", prev, value=7.5)
    # electrical faults (appear only in the measurements)
    add(_kind_index(meters, "office", 2), "power_balance", "CT ratio programmed twice too high: kW is 2.0x what V x I x PF give", win_days[-7], ratio=2.0)
    add(_kind_index(meters, "lecture", 1), "voltage_range", "voltage input disconnected: reads about 3 V", win_days[-4], volts=3.0)
    add(_kind_index(meters, "hvac", 2), "voltage_range", "reads 478 V (over-voltage or faulty sensing)", win_days[-3], volts=478.0)
    add(_kind_index(meters, "lab", 0), "frequency_range", "frequency reads 61.5 Hz", win_days[-3], hz=61.5)
    add(_kind_index(meters, "lift", 2), "power_factor", "CTs reversed: power factor reads 0.12", win_days[-5], pf=0.12)
    return plan


def meter_details(meters: list[dict], rng: random.Random) -> dict[str, dict]:
    """Richer register columns for every meter (all made up)."""
    out = {}
    for n, m in enumerate(meters):
        make, model, comms = MAKES[rng.randrange(len(MAKES))]
        k = m["kind"]
        loc = m["location"]
        floor = ("Level " + loc.split("Level ")[1].split(",")[0]) if "Level" in loc else loc.split(",")[0]
        amps = 100 if m["peak_kw"] < 20 else 200 if m["peak_kw"] < 45 else 400 if m["peak_kw"] < 90 else 600
        out[m["meter_id"]] = {"meter_type": METER_TYPE[k], "floor": floor, "area_served": f"{AREA[k]}" + (f", {loc}" if k == "office" else ""),
                              "phases": 1 if k in SINGLE_PHASE else 3, "manufacturer": make, "model": model, "serial_no": f"SN{rng.randrange(10 ** 7, 10 ** 8)}",
                              "rated_current_a": amps if k not in SINGLE_PHASE else 60, "ct_ratio": f"{amps}/5" if k not in SINGLE_PHASE else "direct",
                              "accuracy_class": rng.choice(["1.0", "0.5S", "1.0", "0.5S", "2.0"]), "comms": comms,
                              "install_date": date(2019 + rng.randrange(6), 1 + rng.randrange(12), 1 + rng.randrange(28)).isoformat(), "status": "active"}
    return out


def write_equipment(path: Path, meters: list[dict], shape_sum: dict, rng: random.Random) -> list[dict]:
    """The itemised list: every meter gets its equipment, sized so the items explain roughly 80-98% of the meter's typical weekday energy."""
    items: list[dict] = []
    counters: dict[str, int] = {}
    for m in meters:
        kind = m["kind"]
        k_office = counters.get(kind, 0)
        counters[kind] = k_office + 1
        target_total = m["peak_kw"] * shape_sum[(kind, True)] * rng.uniform(0.80, 0.98)
        for j, (name, cat, share, w, sb, prof, ph, pf) in enumerate(TEMPLATES[kind]):
            # offices alternate between old fluorescent lighting and LED so the advice has something to find
            if kind == "office" and name.startswith("LED panel") and k_office % 3 == 1:
                name, w, pf = "Fluorescent tube T8 36 W with ballast, 2 per fitting", 92, .85
            e = {"equipment_id": f"EQ-{m['meter_id'][3:]}-{j + 1:02d}", "name": name, "category": cat, "meter_id": m["meter_id"], "area": m["location"], "qty": 1,
                 "rated_w": float(w), "standby_w": float(sb), "profile": prof, "voltage_v": 400 if ph == 3 else 230, "phases": ph, "power_factor": pf, "notes": ""}
            per_unit = est_daily_kwh(e, True)
            want = target_total * share
            qty = max(1, round(want / per_unit))
            e["qty"] = qty
            if qty < 3 or kind in ("hvac", "lift", "pump", "server"):   # few big machines: fit the rating instead of the count
                scale = want / (est_daily_kwh(e, True) or 1)
                e["rated_w"] = float(max(10, round(e["rated_w"] * scale, -1 if e["rated_w"] > 200 else 0)))
            e["monitored"] = 1 if _monitored(kind, name, cat, k_office) else 0
            items.append(e)
    cols = ["equipment_id", "name", "category", "meter_id", "area", "qty", "rated_w", "standby_w", "profile", "voltage_v", "phases", "power_factor", "monitored", "notes"]
    with path.open("w", newline="") as fh:
        w_ = csv.writer(fh)
        w_.writerow(cols)
        for e in items:
            w_.writerow([e[c] for c in cols])
    return items


def write_telemetry(out: Path, meters: list[dict], items: list[dict], kw: dict, win_days: list[date], missing: set, plan: dict, rng: random.Random, days: int = 7) -> list[str]:
    """Voltage, current, power factor, kVA, frequency for every meter, and kW/V/A/PF for monitored equipment, for the last `days` window days."""
    use = win_days[-days:]
    head = ["timestamp", "source", "kw", "voltage_v", "current_a", "power_factor", "kva", "frequency_hz"]
    mrows = []
    for m in meters:
        mid, kind = m["meter_id"], m["kind"]
        ph = 1 if kind in SINGLE_PHASE else 3
        nominal = 230.0 if ph == 1 else 400.0
        f = plan.get(mid, {})
        for d in use:
            for s in range(48):
                if (mid, d, s) in missing:
                    continue
                p = kw[mid][(d, s)]
                frac = min(1.0, p / m["peak_kw"])
                pf = max(0.5, min(0.99, PF0[kind] - 0.08 * (1 - frac) ** 2 + rng.gauss(0, 0.004)))
                v = nominal * (1 + rng.gauss(0, 0.004))
                hz = 50 + rng.gauss(0, 0.03)
                reported_kw = p
                i = p * 1000 / ((SQRT3 if ph == 3 else 1) * v * pf)
                if f and d >= f["since"]:
                    chk = f["check"]
                    if chk == "power_balance":
                        i = i / f["ratio"]                  # current reads half: the kW is then 2x V x I x PF
                    elif chk == "voltage_range":
                        v = f["volts"] + rng.gauss(0, 0.4 if f["volts"] < 50 else 2)
                        if f["volts"] < 50:
                            i = p * 1000 / ((SQRT3 if ph == 3 else 1) * nominal * pf)   # the current is real; only the voltage reading is wrong
                    elif chk == "frequency_range":
                        hz = f["hz"] + rng.gauss(0, 0.05)
                    elif chk == "power_factor":
                        pf = f["pf"] + rng.gauss(0, 0.01)
                        i = p * 1000 / ((SQRT3 if ph == 3 else 1) * v * pf)
                ts = datetime.combine(d, datetime.min.time()) + timedelta(minutes=s * 30)
                kva = reported_kw / pf if pf > 0 else 0
                mrows.append([ts.strftime("%Y-%m-%d %H:%M:%S"), mid, f"{reported_kw:.2f}", f"{v:.1f}", f"{i:.1f}", f"{pf:.3f}", f"{kva:.2f}", f"{hz:.3f}"])
    p1 = out / "telemetry_meters.csv"
    with p1.open("w", newline="") as fh:
        w_ = csv.writer(fh)
        w_.writerow(head)
        w_.writerows(mrows)
    # monitored equipment: follows the meter's REAL load, split in proportion to each item's modelled load at that time
    by_meter: dict[str, list[dict]] = {}
    for e in items:
        by_meter.setdefault(e["meter_id"], []).append(e)
    kinds = {m["meter_id"]: m["kind"] for m in meters}
    erows = []
    for mid, its in by_meter.items():
        mon = [e for e in its if e["monitored"]]
        if not mon:
            continue
        for d in use:
            wk = d.weekday() < 5
            for s in range(48):
                if (mid, d, s) in missing:
                    continue
                model = {e["equipment_id"]: est_kw(e, s / 2.0, wk) for e in its}
                tot = sum(model.values()) or 1.0
                real = kw[mid][(d, s)]
                ts = datetime.combine(d, datetime.min.time()) + timedelta(minutes=s * 30)
                for e in mon:
                    p = real * model[e["equipment_id"]] / tot * rng.lognormvariate(0, 0.02)
                    ph = e["phases"]
                    nominal = 400.0 if ph == 3 else 230.0
                    pf = max(0.5, min(0.99, e["power_factor"] + rng.gauss(0, 0.004)))
                    v = nominal * (1 + rng.gauss(0, 0.004))
                    i = p * 1000 / ((SQRT3 if ph == 3 else 1) * v * pf)
                    erows.append([ts.strftime("%Y-%m-%d %H:%M:%S"), e["equipment_id"], f"{p:.3f}", f"{v:.1f}", f"{i:.2f}", f"{pf:.3f}", f"{p / pf:.3f}", f"{50 + rng.gauss(0, 0.03):.3f}"])
    p2 = out / "telemetry_equipment.csv"
    with p2.open("w", newline="") as fh:
        w_ = csv.writer(fh)
        w_.writerow(head)
        w_.writerows(erows)
    return [p1.name, p2.name]
