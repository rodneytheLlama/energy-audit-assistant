"""Synthetic data for the University of Nairobi Towers scenario: 30 meters, each with its own KPLC account.

Writes four kinds of file into one folder, exactly the way real files would arrive:

* ``meters_register.csv``     - the meter list (ID, name, KPLC account, meter number, floor/location)
* ``kplc_bills_YYYY-MM.csv``  - one file per billing month, KPLC-style, one row per account
* ``meter_export_YYYY-MM.csv``- smart-meter readings (30-minute) for the most recent weeks
* ``kplc_bills_messy_example.csv`` - a small hand-made file with every kind of bill problem, for practice

The bills and the smart-meter readings come from the SAME daily energy figures, so for the weeks where both exist
they agree (except where a discrepancy was planted on purpose). All account and meter numbers are made up; replace
them with the real ones from the KPLC bills. Tariff rates are ILLUSTRATIVE (based on the shape of the published KPLC
tariff, not today's approved rates) and must not be used for real costing.
"""
# WHERE THIS FITS: a stage prop, like sampledata.py, but for the real scenario the course asked for (a University of Nairobi
# building whose meters each have a KPLC account). Real bills cannot be shared in a repository, so this MANUFACTURES believable
# ones. It also writes the 'answer key' (ground_truth_uon.json): every fault planted on purpose, so tests can check the
# software finds each one.
# HOW IT IS BUILT: (1) invent 30 meters from a short list of kinds (office floor, lecture hall, lift, ...); (2) work out each
# meter's energy for every day from March to the end date; (3) turn the last 60 days into 30-minute readings that add up to
# exactly that daily figure; (4) add up the days between two meter-reading dates to make each monthly bill. Seeded: the same
# run always produces the same files.
from __future__ import annotations

import csv
import json
import math
import random
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

INTERVAL_MIN = 30
SLOTS = 24 * 60 // INTERVAL_MIN                   # 48 readings a day
WINDOW_DAYS = 60                                  # how many recent days get smart-meter readings
BILL_FIRST_MONTH = (2026, 4)                      # first bill month; the file set runs up to the month of the end date
BUILDING = "University of Nairobi Towers"


# ---- shapes: how busy a kind of meter is through the day (0 = off, 1 = full) ----
def _trap(h: float, a: float, b: float, c: float, d: float) -> float:
    """0 before a, ramps up to 1 at b, stays 1 until c, ramps down to 0 at d."""
    if h <= a or h >= d:
        return 0.0
    if h < b:
        return (h - a) / (b - a)
    return 1.0 if h <= c else (d - h) / (d - c)


def _gauss(h: float, mid: float, width: float) -> float:
    return math.exp(-((h - mid) / width) ** 2)


def shape(kind: str, h: float, weekday: bool) -> float:
    if kind == "office":
        return _trap(h, 6, 8.5, 17, 20) if weekday else 0.14 * _trap(h, 9, 10, 16, 17) + 0.10
    if kind == "lecture":
        t = _trap(h, 6.5, 8, 19, 21) * (1 - 0.3 * _gauss(h, 13.2, 0.7))
        return t if weekday else 0.08 * _trap(h, 9, 10, 15, 16)
    if kind == "lab":
        return 0.55 + 0.45 * _trap(h, 7, 9, 18, 22) if weekday else 0.6
    if kind == "server":
        return 0.9 + 0.1 * _trap(h, 8, 10, 17, 19)
    if kind == "lift":
        base = 0.08 + 0.55 * _trap(h, 6, 8, 18, 21) + 0.35 * max(_gauss(h, 8.2, 0.8), _gauss(h, 13, 0.8), _gauss(h, 17.3, 0.8))
        return min(1.0, base) if weekday else 0.12 * _trap(h, 8, 10, 16, 18) + 0.05
    if kind == "hvac":
        return 0.15 + 0.85 * _trap(h, 6, 8, 18, 21) if weekday else 0.15 + 0.12 * _trap(h, 9, 10, 16, 17)
    if kind == "pump":
        return (0.05 + 0.95 * max(_gauss(h, 7, 1.2), _gauss(h, 18.5, 1.5))) * (1 if weekday else 0.8)
    if kind == "lighting":
        return 0.04 + 0.96 * (1 - _trap(h, 6, 7, 18, 19))
    if kind == "cafe":
        return (0.05 + 0.95 * max(_gauss(h, 8, 0.9), _gauss(h, 13, 1.1), _gauss(h, 18, 0.9))) * (1 if weekday else 0.3)
    if kind == "library":
        return 0.08 + 0.88 * _trap(h, 7, 9, 21, 22.5) if weekday else 0.08 + 0.45 * _trap(h, 9, 10, 16, 17)
    if kind == "security":
        return 0.85 + 0.15 * math.sin(h / 24 * 2 * math.pi)
    if kind == "standby":
        return 1.0
    if kind == "bank":
        return 0.25 + 0.75 * _trap(h, 7.5, 8.5, 17, 18) if weekday else 0.25
    raise ValueError(kind)


# kind -> (how many, name pattern, peak kW range, tariff-size note)
KINDS = [
    ("office", 10, "Level {lvl:02d} {wing} - Offices", (9, 28)),
    ("lecture", 5, "Lecture hall LH-{n}", (14, 45)),
    ("lab", 3, "Computer laboratory {n}", (12, 30)),
    ("server", 1, "Server room {n}", (20, 45)),
    ("lift", 3, "Passenger lift bank {n}", (12, 30)),
    ("hvac", 3, "Chiller / AHU plant {n}", (60, 150)),
    ("pump", 1, "Water booster pumps {n}", (8, 25)),
    ("lighting", 1, "Common-area and parking lighting {n}", (5, 18)),
    ("cafe", 1, "Cafeteria and kitchen {n}", (15, 40)),
    ("library", 1, "Library reading room {n}", (15, 35)),
    ("security", 1, "Security and CCTV room {n}", (1.5, 3.0)),
]

# Illustrative rates (KES). Shape follows the KPLC bill lines described at kplc.co.ke/knowyourbill: consumption, fuel cost charge,
# forex (FERFA), inflation adjustment, ERC/EPRA levy, WARMA levy, REP levy (5%), VAT (16%). The numbers are NOT today's tariff.
RATE = {"SC": 21.1, "CI1": 16.5}
DEMAND_CHARGE_PER_KVA = 1100.0
FUEL, FOREX, INFLATION, ERC, WARMA, REP_PCT, VAT_PCT = 3.60, 0.81, 0.35, 0.03, 0.0134, 0.05, 0.16


def _fmt_money(v: float) -> str:
    return f"{v:,.2f}"


# Build everything. Returns a summary dict (also used by the demo command and the tests).
def generate(out_dir: str | Path, end_day: date | None = None, seed: int = 11, window_days: int = WINDOW_DAYS) -> dict:
    rng = random.Random(seed)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    end_day = end_day or date(2026, 11, 12)
    win_start = end_day - timedelta(days=window_days - 1)
    first_day = date(BILL_FIRST_MONTH[0], BILL_FIRST_MONTH[1], 1) - timedelta(days=31)          # a month before the first bill
    all_days = [first_day + timedelta(days=i) for i in range((end_day - first_day).days + 1)]

    # ---- Stage 1: invent the meters ----
    meters: list[dict] = []
    n = 0
    for kind, count, pattern, (lo, hi) in KINDS:
        for k in range(count):
            n += 1
            lvl = 1 + k // 2
            meters.append({
                "meter_id": f"UT-{n:03d}", "kind": kind, "peak_kw": round(rng.uniform(lo, hi), 1),
                "label": pattern.format(lvl=lvl, wing="East" if k % 2 == 0 else "West", n=k + 1),
                "location": (f"Level {lvl}, {'East' if k % 2 == 0 else 'West'} wing" if kind == "office" else
                             {"lecture": "Teaching block", "lab": "Level 2", "server": "Basement", "lift": "Core", "hvac": "Roof plant room",
                              "pump": "Basement", "lighting": "Whole building", "cafe": "Ground floor", "library": "Level 3-4",
                              "security": "Ground floor", "standby": "Basement", "bank": "Ground floor"}[kind]),
                "account": f"9000{n + 100:04d}", "meter_no": f"4{rng.randrange(10 ** 9, 10 ** 10)}",
                "read_day": 1 + (n * 7) % 10,                                         # KPLC reads each meter on its own day, 1st-10th
            })
    ids = [m["meter_id"] for m in meters]

    # ---- Stage 2: daily energy for every meter ----
    # daily kWh = peak kW x (sum of the day's shape) x hours per slot x a gentle seasonal factor x a little noise.
    shape_sum = {(m["kind"], wk): sum(shape(m["kind"], s * INTERVAL_MIN / 60, wk) for s in range(SLOTS)) * INTERVAL_MIN / 60
                 for m in meters for wk in (True, False)}
    daily: dict[str, dict[date, float]] = {m["meter_id"]: {} for m in meters}
    for d in all_days:
        wk = d.weekday() < 5
        season = 1 + 0.05 * math.sin(2 * math.pi * (d.timetuple().tm_yday - 30) / 365)
        for m in meters:
            daily[m["meter_id"]][d] = m["peak_kw"] * shape_sum[(m["kind"], wk)] * season * rng.lognormvariate(0, 0.035)

    # ---- Stage 3: 30-minute readings for the recent window, adding up to the daily figure ----
    # Each slot = shape x noise, then rescaled so the slots add up to the day's energy exactly. Faults are planted AFTER, so the
    # daily figure used by the bills includes them (the bills are what KPLC's own meter recorded).
    win_days = [d for d in all_days if d >= win_start]
    kw: dict[str, dict[tuple[date, int], float]] = {mid: {} for mid in ids}
    for m in meters:
        mid = m["meter_id"]
        for d in win_days:
            wk = d.weekday() < 5
            raw = [shape(m["kind"], s * INTERVAL_MIN / 60, wk) * rng.lognormvariate(0, 0.03) for s in range(SLOTS)]
            scale = daily[mid][d] / (sum(raw) * INTERVAL_MIN / 60)
            for s in range(SLOTS):
                kw[mid][(d, s)] = max(0.05, raw[s] * scale)

    truth: list[dict] = []
    missing: set[tuple[str, date, int]] = set()
    by_id = {m["meter_id"]: m for m in meters}

    def pick_meter(kind: str, k: int = 0) -> str:
        return [m["meter_id"] for m in meters if m["kind"] == kind][k]

    def weekday_in(lo: int, hi: int) -> date:
        for _ in range(500):
            d = win_days[rng.randrange(lo, hi)]
            if d.weekday() < 5:
                return d
        return win_days[lo]

    # planted interval faults (one set in the earlier part of the window, one in the last 30 days = held out)
    split = max(10, len(win_days) - 30)
    for lo, hi in ((8, split), (split, len(win_days))):
        d = weekday_in(lo, hi)                                                   # chiller left running through the night
        mid = pick_meter("hvac", 0)
        for s in range(0, 12):
            kw[mid][(d, s)] += by_id[mid]["peak_kw"] * 0.55
        truth.append({"layer": "readings", "day": d.isoformat(), "kind": "night_baseload", "meters": [mid], "start": "00:00", "end": "06:00", "held_out": hi == len(win_days),
                      "note": "chiller left running overnight"})
        d = weekday_in(lo, hi)                                                   # lift motor fault: a mid-morning spike
        mid = pick_meter("lift", 1)
        for s in range(20, 24):
            kw[mid][(d, s)] += by_id[mid]["peak_kw"] * 2.4
        truth.append({"layer": "readings", "day": d.isoformat(), "kind": "spike", "meters": [mid], "start": "10:00", "end": "12:00", "held_out": hi == len(win_days),
                      "note": "lift drive fault"})
        d = weekday_in(lo, hi)                                                   # a stuck meter on a floor
        mid = pick_meter("office", 5 if hi == len(win_days) else 7)
        for s in range(26, 36):
            kw[mid][(d, s)] = 6.25
        truth.append({"layer": "readings", "day": d.isoformat(), "kind": "flatline", "meters": [mid], "start": "13:00", "end": "18:00", "held_out": hi == len(win_days),
                      "note": "meter reports a constant 6.25 kW"})
        d = weekday_in(lo, hi)                                                   # communications outage (readings missing)
        mid = pick_meter("lecture", 2 if hi == len(win_days) else 3)
        for s in range(20, 28):
            missing.add((mid, d, s))
        truth.append({"layer": "readings", "day": d.isoformat(), "kind": "gap", "meters": [mid], "start": "10:00", "end": "14:00", "held_out": hi == len(win_days),
                      "note": "data logger offline"})
    # the daily energy the bills will use is the sum of the (faulted) readings for window days
    for mid in ids:
        for d in win_days:
            daily[mid][d] = sum(kw[mid][(d, s)] for s in range(SLOTS)) * INTERVAL_MIN / 60

    # ---- Stage 4: bills ----
    # One bill per meter per month: from the day after its previous read date up to its read date. Meter index = running total
    # of energy; readings are printed on the dial (divided by the CT multiplier, wrapping at 100000 for one meter).
    months = []
    y, mo = BILL_FIRST_MONTH
    while (y, mo) <= (end_day.year, end_day.month):
        months.append((y, mo))
        y, mo = (y + 1, 1) if mo == 12 else (y, mo + 1)
    bills_by_month: dict[str, list[list]] = defaultdict(list)
    rollover_meter = pick_meter("office", 6)
    estimated_meters = {pick_meter("office", 3), pick_meter("lecture", 3), pick_meter("cafe", 0), pick_meter("library", 0)}
    high_meters = {pick_meter("office", 4): 1.45, pick_meter("lab", 1): 1.5, pick_meter("hvac", 1): 1.38}
    low_meter = pick_meter("office", 0)
    mismatch = {(pick_meter("office", 1), (2026, 9)), (pick_meter("lecture", 2), (2026, 10))}
    recon_meters = {pick_meter("office", 8): 1.13, pick_meter("lecture", 0): 1.10, pick_meter("lab", 0): 0.88}
    last_month = months[-1]
    prev_month_of = lambda ym: (ym[0] - 1, 12) if ym[1] == 1 else (ym[0], ym[1] - 1)
    for m in meters:
        mid = m["meter_id"]
        # kWh per month decides the tariff: above 15,000 kWh a month is 'CI1' (billed with a maximum-demand charge), else 'SC'.
        month_kwh = sum(daily[mid][d] for d in all_days[-31:])
        tariff = "CI1" if month_kwh > 15000 else "SC"
        mult = rng.choice([40, 80, 100]) if tariff == "CI1" else 1
        dial = 100000 if mid == rollover_meter else 10 ** 7
        index = (dial - 700.0 * 1) if mid == rollover_meter else rng.uniform(2000, 60000)       # rollover meter wraps within ~2 months
        index_units = index * mult
        for ym in months:
            read = date(ym[0], ym[1], m["read_day"])
            pm = prev_month_of(ym)
            prev_read = date(pm[0], pm[1], m["read_day"])
            if read > end_day:
                continue
            days = [prev_read + timedelta(days=i) for i in range(1, (read - prev_read).days + 1)]
            kwh = sum(daily[mid][d] for d in days if d in daily[mid])
            note = None
            if mid in high_meters and ym == (2026, 10):
                kwh *= high_meters[mid]
                note = "high_bill"
            if mid == low_meter and ym == (2026, 10):
                kwh *= 0.38
                note = "low_bill"
            if mid in recon_meters and ym == last_month:
                kwh *= recon_meters[mid]
                note = "bill_vs_smart_meter"
            units = max(mult, round(kwh / mult) * mult)
            prev_idx = index_units
            index_units += units
            printed_prev, printed_curr = (prev_idx / mult) % dial, (index_units / mult) % dial
            units_printed = units
            if (mid, ym) in mismatch:
                units_printed = round(units * 1.12 / mult) * mult
                note = "readings_mismatch"
            est = mid in estimated_meters and ym == (2026, 10)
            if est:
                note = "estimated"
            if mid == rollover_meter and printed_curr < printed_prev:
                note = note or "meter_rollover"
            kva = round(max(daily[mid][d] for d in days) / 24 * 1.9 / 0.92, 1) if tariff == "CI1" else None
            energy = units_printed * RATE[tariff]
            demand = (kva or 0) * DEMAND_CHARGE_PER_KVA
            fuel, forex, infl, erc, warma = (units_printed * x for x in (FUEL, FOREX, INFLATION, ERC, WARMA))
            rep = REP_PCT * energy
            vat = VAT_PCT * (energy + demand + fuel + forex + infl)
            total = energy + demand + fuel + forex + infl + erc + warma + rep + vat
            bill_date = read + timedelta(days=3)
            bills_by_month[f"{ym[0]}-{ym[1]:02d}"].append([
                m["account"], m["meter_no"], tariff, f"B{ym[0] % 100:02d}{ym[1]:02d}{m['account'][-4:]}", bill_date.strftime("%d/%m/%Y"),
                prev_read.strftime("%d/%m/%Y"), read.strftime("%d/%m/%Y"), "Estimated" if est else "Actual",
                f"{printed_prev:.0f}", f"{printed_curr:.0f}", mult, f"{units_printed:,.0f}", "" if kva is None else f"{kva:.1f}",
                _fmt_money(energy), _fmt_money(demand) if tariff == "CI1" else "", _fmt_money(fuel), _fmt_money(forex), _fmt_money(infl),
                _fmt_money(erc), _fmt_money(warma), _fmt_money(rep), _fmt_money(vat), _fmt_money(total), (bill_date + timedelta(days=21)).strftime("%d/%m/%Y")])
            if note:
                truth.append({"layer": "bills", "meter": mid, "account": m["account"], "month": f"{ym[0]}-{ym[1]:02d}", "kind": note})
    bill_header = ["Account No", "Meter No", "Tariff", "Bill No", "Bill Date", "Previous Read Date", "Current Read Date", "Read Type", "Previous Reading",
                   "Current Reading", "Multiplier", "Units (kWh)", "Max Demand (kVA)", "Energy Charge (KES)", "Demand Charge (KES)", "Fuel Cost Charge (KES)",
                   "Forex Adjustment (KES)", "Inflation Adjustment (KES)", "ERC Levy (KES)", "WARMA Levy (KES)", "REP Levy (KES)", "VAT (KES)",
                   "Total Amount (KES)", "Due Date"]
    bill_files = []
    for month, rows in sorted(bills_by_month.items()):
        p = out / f"kplc_bills_{month}.csv"
        with p.open("w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(bill_header)
            w.writerows(rows)
        bill_files.append(p.name)

    # ---- Stage 4b: meter faults planted for the faulty-meter checks (own random generator: nothing above changes) ----
    from . import sampledata_equipment as eq_data
    fault_plan = eq_data.plant_meter_faults(meters, kw, missing, win_days, truth, random.Random(seed + 101))

    # ---- Stage 5: smart-meter files (by month) ----
    by_month: dict[str, list[list]] = defaultdict(list)
    for d in win_days:
        for s in range(SLOTS):
            ts = datetime.combine(d, datetime.min.time()) + timedelta(minutes=s * INTERVAL_MIN)
            for mid in ids:
                if (mid, d, s) in missing:
                    continue
                by_month[d.strftime("%Y-%m")].append([ts.strftime("%Y-%m-%d %H:%M:%S"), mid, f"{kw[mid][(d, s)]:.2f}", "kW"])
    meter_files = []
    for month, rows in sorted(by_month.items()):
        p = out / f"meter_export_{month}.csv"
        with p.open("w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["timestamp", "meter_id", "value", "unit"])
            w.writerows(rows)
        meter_files.append(p.name)

    # ---- Stage 6: the meter list and a practice file ----
    with (out / "meters_register.csv").open("w", newline="") as fh:
        w = csv.writer(fh)
        details = eq_data.meter_details(meters, random.Random(seed + 102))
        extra_cols = ["meter_type", "status", "floor", "area_served", "serial_no", "manufacturer", "model", "phases", "rated_current_a", "ct_ratio",
                      "accuracy_class", "comms", "install_date"]
        w.writerow(["meter_id", "label", "kplc_account", "meter_no", "location", "include_in_total"] + extra_cols)
        for m in meters:
            w.writerow([m["meter_id"], m["label"], m["account"], m["meter_no"], m["location"], "yes"] + [details[m["meter_id"]][c] for c in extra_cols])
    items = eq_data.write_equipment(out / "equipment_register.csv", meters, shape_sum, random.Random(seed + 103))
    telemetry_files = eq_data.write_telemetry(out, meters, items, kw, win_days, missing, fault_plan, random.Random(seed + 104))
    _write_messy(out / "kplc_bills_messy_example.csv", meters, end_day)
    (out / "ground_truth_uon.json").write_text(json.dumps({"building": BUILDING, "end_day": end_day.isoformat(), "window_start": win_start.isoformat(),
                                                           "events": truth}, indent=2))
    return {"building": BUILDING, "meters": len(meters), "bill_files": bill_files, "meter_files": meter_files, "register": "meters_register.csv",
            "messy": "kplc_bills_messy_example.csv", "equipment": "equipment_register.csv", "telemetry_files": telemetry_files, "equipment_items": len(items), "start": win_start.isoformat(), "end": end_day.isoformat(), "events": len(truth),
            "bill_rows": sum(len(r) for r in bills_by_month.values())}


# A short hand-made file, written the way a person might copy bills out of the KPLC portal: different headings, 'KES' in the
# amounts, a credit in brackets, one unknown account, a bad date, a month-first date, units that do not match the readings, a
# negative unit count, an estimated read, and a repeated row. Good for practising the upload page.
def _write_messy(path: Path, meters: list[dict], end_day: date) -> None:
    a, b, c, d, e = meters[0], meters[1], meters[2], meters[3], meters[4]
    lines = [
        "A/C NO,METER NUMBER,Billing Period,Prev. Reading,Present Reading,Units Consumed,Fuel Energy Cost,VAT,Amount Due,Estimated",
        f"{a['account']},{a['meter_no']},01/12/2026 - 31/12/2026,1000,1450,450,\"KES 1,620.00\",\"KES 2,103.84\",\"KES 15,301.40\",N",     # fine
        f"{b['account']},{b['meter_no']},01/12/2026 - 31/12/2026,5000,5300,512,\"KES 1,843.20\",\"KES 2,391.00\",\"KES 17,402.10\",N",      # units do not match readings
        f"{c['account']},{c['meter_no']},01/12/2026 - 31/12/2026,200,260,60,\"KES 216.00\",(250.00),\"KES 1,823.00\",Y",                     # credit in brackets, estimated
        f"{d['account']},{d['meter_no']},31/12/2026 - 01/12/2026,300,360,60,\"KES 216.00\",\"KES 280.00\",\"KES 2,100.00\",N",              # period ends before it starts
        f"{e['account']},{e['meter_no']},01/12/2026 - 31/12/2026,10,-5,-15,\"KES 0.00\",\"KES 0.00\",\"KES 0.00\",N",                          # negative units
        "9999999,4000000000,01/12/2026 - 31/12/2026,0,100,100,\"KES 360.00\",\"KES 450.00\",\"KES 3,300.00\",N",                              # account nobody registered
        f"{a['account']},{a['meter_no']},01/12/2026 - 31/12/2026,1000,1450,450,\"KES 1,620.00\",\"KES 2,103.84\",\"KES 15,301.40\",N",     # same bill again
        f"{b['account']},{b['meter_no']},45/12/2026 - 31/12/2026,5000,5300,300,\"KES 1,080.00\",\"KES 1,400.00\",\"KES 10,000.00\",N",       # impossible date
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
