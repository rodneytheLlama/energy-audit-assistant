"""Synthetic smart-meter data for the demo, the tests and the evaluation.

Three meters (a main incomer plus HVAC and lighting sub-meters) at 15-minute resolution for a
university science building.  Known faults are injected on purpose and written to
``ground_truth.json`` so the detector can be scored against them.  The data is entirely invented.

The last 30 days are the *held-out* period used by the evaluation; thresholds and prompts are
tuned on the earlier days only.
"""
from __future__ import annotations

import csv
import json
import math
import random
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

INTERVAL_MIN = 15
SLOTS = 24 * 60 // INTERVAL_MIN
METERS = {"MAIN-01": "Main incomer", "HVAC-01": "HVAC plant", "LIGHT-01": "Lighting circuits"}


def _occupancy(minute: int, weekday: bool) -> float:
    h = minute / 60
    if weekday:
        if h < 6:
            return 0.0
        if h < 8:
            return (h - 6) / 2 * 0.8
        if h < 17:
            return 0.8 + 0.2 * math.sin((h - 8) / 9 * math.pi)
        if h < 21:
            return 0.8 * (21 - h) / 4
        return 0.0
    return 0.18 * math.sin(max(0.0, min(1.0, (h - 9) / 8)) * math.pi) if 9 <= h < 17 else 0.0


def generate(out_dir: str | Path, days: int = 120, end_day: date | None = None, seed: int = 7) -> dict:
    rng = random.Random(seed)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    end_day = end_day or date(2026, 10, 10)
    start_day = end_day - timedelta(days=days - 1)
    all_days = [start_day + timedelta(days=i) for i in range(days)]
    heldout_from = all_days[max(0, days - 30)]

    # ---- baseline physics --------------------------------------------------
    series: dict[str, dict[tuple[date, int], float]] = {m: {} for m in METERS}
    ar = {m: 0.0 for m in METERS}
    for d in all_days:
        weekday = d.weekday() < 5
        doy = d.timetuple().tm_yday
        temp = 12.0 + 9.0 * math.sin(2 * math.pi * (doy - 110) / 365) + rng.gauss(0, 2.0)
        cooling, heating = max(0.0, temp - 19.0), max(0.0, 14.0 - temp)
        for i in range(SLOTS):
            occ = _occupancy(i * INTERVAL_MIN, weekday)
            light = 6.0 + 34.0 * occ
            hvac = 20.0 + (2.0 * cooling + 2.8 * heating) * (0.35 + 0.65 * occ) + 14.0 * occ
            other = 18.0 + 62.0 * occ
            for m, base in (("LIGHT-01", light), ("HVAC-01", hvac), ("MAIN-01", light + hvac + other)):
                ar[m] = 0.7 * ar[m] + rng.gauss(0, 0.015)
                series[m][(d, i)] = max(0.5, base * (1 + ar[m] + rng.gauss(0, 0.012)))

    # ---- injected faults (ground truth) ------------------------------------
    truth: list[dict] = []
    missing: set[tuple[str, date, int]] = set()

    def add(day: date, kind: str, meters: list[str], s_slot: int, e_slot: int, delta=None, factor=None, note="") -> None:
        for m in meters:
            for i in range(s_slot, e_slot):
                v = series[m][(day, i)]
                series[m][(day, i)] = v * factor if factor is not None else v + (delta or {}).get(m, 0.0)
        truth.append({"day": day.isoformat(), "kind": kind, "meters": meters,
                      "start": f"{s_slot * INTERVAL_MIN // 60:02d}:{s_slot * INTERVAL_MIN % 60:02d}",
                      "end": f"{e_slot * INTERVAL_MIN // 60:02d}:{e_slot * INTERVAL_MIN % 60:02d}",
                      "held_out": day >= heldout_from, "note": note})

    def pick(lo: int, hi: int, weekday: bool | None = None) -> date:
        for _ in range(500):
            d = all_days[rng.randrange(lo, hi)]
            if weekday is None or (d.weekday() < 5) == weekday:
                return d
        return all_days[lo]

    n = len(all_days)
    split = max(35, n - 30)
    for lo, hi in ((35, split), (split, n)):           # one set in the dev period, one in the held-out period
        d = pick(lo, hi, True)
        add(d, "night_baseload", ["MAIN-01", "HVAC-01"], 0, 20, delta={"MAIN-01": 52.0, "HVAC-01": 52.0}, note="HVAC left running overnight")
        d = pick(lo, hi, True)
        add(d, "spike", ["MAIN-01", "HVAC-01"], 52, 58, delta={"MAIN-01": 95.0, "HVAC-01": 95.0}, note="chiller fault at midday")
        d = pick(lo, hi, False)
        add(d, "daily_high", ["MAIN-01"], 0, SLOTS, delta={"MAIN-01": 42.0}, note="weekend event with full lighting and plant")
        d = pick(lo, hi, True)
        s0 = 30 + rng.randrange(0, 12)
        for i in range(s0, s0 + 16):                  # lighting meter frozen for 4 hours
            series["LIGHT-01"][(d, i)] = 31.25
        truth.append({"day": d.isoformat(), "kind": "flatline", "meters": ["LIGHT-01"], "start": f"{s0 * 15 // 60:02d}:{s0 * 15 % 60:02d}",
                      "end": f"{(s0 + 16) * 15 // 60:02d}:{(s0 + 16) * 15 % 60:02d}", "held_out": d >= heldout_from, "note": "meter stuck"})
        d = pick(lo, hi, True)
        s0 = 36 + rng.randrange(0, 20)
        for i in range(s0, s0 + 12):                  # HVAC meter offline for 3 hours
            missing.add(("HVAC-01", d, i))
        truth.append({"day": d.isoformat(), "kind": "gap", "meters": ["HVAC-01"], "start": f"{s0 * 15 // 60:02d}:{s0 * 15 % 60:02d}",
                      "end": f"{(s0 + 12) * 15 // 60:02d}:{(s0 + 12) * 15 % 60:02d}", "held_out": d >= heldout_from, "note": "comms outage"})
    d = pick(60, split, True)
    add(d, "daily_low", ["MAIN-01", "HVAC-01", "LIGHT-01"], 0, SLOTS, factor=0.45, note="building closure / partial outage")

    # ---- write monthly CSV files -------------------------------------------
    by_month: dict[str, list[list]] = defaultdict(list)
    dup_days = {all_days[40], all_days[n - 12]}
    kwh_month = (all_days[n // 2].year, all_days[n // 2].month)       # one month of MAIN-01 supplied as interval kWh
    for d in all_days:
        for i in range(SLOTS):
            ts = datetime.combine(d, datetime.min.time()) + timedelta(minutes=i * INTERVAL_MIN)
            for m in METERS:
                if (m, d, i) in missing:
                    continue
                v = series[m][(d, i)]
                if m == "MAIN-01" and (d.year, d.month) == kwh_month:
                    row = [ts.strftime("%Y-%m-%d %H:%M:%S"), m, f"{v * INTERVAL_MIN / 60:.4f}", "kWh"]
                else:
                    row = [ts.strftime("%Y-%m-%d %H:%M:%S"), m, f"{v:.3f}", "kW"]
                by_month[d.strftime("%Y-%m")].append(row)
                if d in dup_days and m == "MAIN-01" and 40 <= i < 44:
                    by_month[d.strftime("%Y-%m")].append(list(row))     # exact duplicate rows
    files = []
    for month, rows in sorted(by_month.items()):
        p = out / f"meter_export_{month}.csv"
        with p.open("w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["timestamp", "meter_id", "value", "unit"])
            w.writerows(rows)
        files.append(p.name)

    # ---- a deliberately messy file to practise on -----------------------------
    messy = out / "messy_example.csv"
    base = datetime.combine(end_day + timedelta(days=1), datetime.min.time())
    lines = ["timestamp,meter_id,value,unit"]
    for i in range(SLOTS):
        ts = base + timedelta(minutes=i * 15)
        if 20 <= i < 26:
            continue                                                       # gap
        lines.append(f"{ts:%Y-%m-%d %H:%M:%S},MAIN-01,{series['MAIN-01'][(end_day, i)] * 1000:.0f},W")  # watts
        lines.append(f"{ts:%Y-%m-%d %H:%M:%S},HVAC-01,{series['HVAC-01'][(end_day, i)]:.3f},kW")
        if i == 10:
            lines.append(f"{ts:%Y-%m-%d %H:%M:%S},HVAC-01,{series['HVAC-01'][(end_day, i)]:.3f},kW")      # exact duplicate
            lines.append(f"{ts:%Y-%m-%d %H:%M:%S},HVAC-01,999.000,kW")                                     # conflicting duplicate
        if i == 12:
            lines.append(f"{ts:%Y-%m-%d %H:%M:%S},LIGHT-01,not-a-number,kW")
            lines.append(f"{ts:%Y-%m-%d} 99:99:00,LIGHT-01,12.0,kW")
            lines.append(f"{ts:%Y-%m-%d %H:%M:%S},LIGHT-01,12.0,furlongs")
            lines.append(f"{ts:%Y-%m-%d %H:%M:%S},LIGHT-01,-4.0,kW")
            lines.append(f"{ts:%Y-%m-%d %H:%M:%S},LIGHT-01,99999999,kW")
    messy.write_text("\n".join(lines) + "\n")

    gt = out / "ground_truth.json"
    gt.write_text(json.dumps({"period": [start_day.isoformat(), end_day.isoformat()],
                              "held_out_from": heldout_from.isoformat(), "events": sorted(truth, key=lambda e: e["day"])}, indent=2))
    return {"files": files, "messy": messy.name, "ground_truth": gt.name, "start": start_day.isoformat(),
            "end": end_day.isoformat(), "held_out_from": heldout_from.isoformat(), "events": len(truth)}
