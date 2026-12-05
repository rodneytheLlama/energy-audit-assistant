"""Faulty-meter detection: rule-based checks that say which meters should not be trusted, and why."""
# WHERE THIS FITS: the anomaly rules ask 'did the BUILDING behave oddly?'. This module asks a different question: 'is the METER
# itself telling the truth?'. A meter that is stuck, dead, silent or wired wrongly still produces numbers, and every total,
# baseline and summary built on them inherits the error. The lecturer asked for this check.
# THE CHECKS (each is a plain rule with a threshold in settings, so a reader can see why a meter was flagged):
#   silent             no reading for hours while the rest of the building still reports (communication or power failure)
#   stuck              exactly the same value for many intervals in a row while there is load (frozen register)
#   dead               zero readings for many intervals at a time the meter normally shows load
#   voltage_range      voltage far from nominal, or missing while the meter shows load (voltage connection or sensing fault)
#   frequency_range    frequency far from 50 Hz (cannot happen on a healthy grid: a sensing fault)
#   power_factor       power factor impossible for the load (current sensing or wiring fault)
#   power_balance      reported kW does not equal voltage x current x power factor (wrong CT ratio, phase wiring, scaling)
#   bill_mismatch      the KPLC bill and this meter disagree by more than the tolerance (drift, wrong multiplier, or a billing error)
# WHAT IT CANNOT DO: it cannot tell which side of a disagreement is wrong (see bill_mismatch), and a meter can fail in ways that
# produce believable numbers. A 'suspect' result means: check it on site before relying on it. It is not a verdict.
# NOTHING IS CHANGED BY THE CHECKS: readings stay as they are. Faults are stored separately and shown beside the meter.
from __future__ import annotations

import json
import sqlite3
import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from . import bills
from .db import now_iso
from .settings import Settings
from .telemetry import expected_kw
from .timeutil import fmt_utc, parse_utc

# id -> (short title, what it means, what to do). Shown on the Meter health page and in the docs.
CHECKS: dict[str, tuple[str, str, str]] = {
    "silent": ("Silent", "The meter stopped sending readings while other meters kept reporting.",
               "Check the meter's power, its communication link (cable, modem, gateway) and its battery or supply fuse."),
    "stuck": ("Stuck value", "The meter repeated exactly the same reading for hours while there was load. Real loads always vary a little.",
              "Power-cycle the meter's display or logger. If the value stays frozen, the register or the logger is faulty."),
    "dead": ("Reads zero", "The meter reported zero for hours at a time when it normally shows load.",
             "Check the current sensors (CTs) are connected and not shorted, and that the meter has voltage."),
    "voltage_range": ("Voltage out of range", "Voltage is far from nominal, or missing while the meter shows load.",
                      "Check the voltage connections and fuses. If they are fine, the supply itself may be out of range: tell KPLC."),
    "frequency_range": ("Frequency out of range", "The grid frequency cannot move this far, so the meter's measurement is wrong.",
                        "Check the meter's voltage input and firmware; replace the meter if it persists."),
    "power_factor": ("Power factor impossible", "The power factor is too low (or too inconsistent) to be real for this load.",
                     "Check CT polarity and phase order. Reversed or swapped CTs give very low or erratic power factor."),
    "power_balance": ("Power does not add up", "Reported kW differs from voltage x current x power factor.",
                      "Check the CT ratio programmed in the meter against the CTs fitted, and the phase wiring."),
    "bill_mismatch": ("Disagrees with the KPLC bill", "The smart meter and the KPLC bill for the same period differ by more than the tolerance.",
                      "Compare both with a manual reading. One of the two meters has drifted, or a multiplier is wrong."),
}


@dataclass
class Finding:
    meter_id: str
    check_id: str
    severity: str                       # warning | critical
    message: str
    evidence: dict = field(default_factory=dict)
    last_day: str | None = None


def _runs(points: list[tuple[datetime, float]], interval_s: int, pred, same=False):
    """Consecutive stretches (adjacent intervals) where pred holds; with same=True the value must also stay identical."""
    out, cur = [], []
    for ts, v in points:
        ok = pred(ts, v)
        if ok and cur and (ts - cur[-1][0]).total_seconds() == interval_s and (not same or round(v, 2) == round(cur[-1][1], 2)):
            cur.append((ts, v))
        elif ok:
            if cur:
                out.append(cur)
            cur = [(ts, v)]
        else:
            if cur:
                out.append(cur)
            cur = []
    if cur:
        out.append(cur)
    return out


def _hm(dt: datetime, s: Settings) -> str:
    return dt.astimezone(s.tz).strftime("%d %b %H:%M")


def evaluate(conn: sqlite3.Connection, s: Settings, lookback_days: int | None = None) -> list[Finding]:
    """Run every check on every meter that is not decommissioned. Returns findings; call save() to store them."""
    latest_day = conn.execute("SELECT MAX(day) d FROM readings").fetchone()["d"]
    if latest_day is None:
        return []
    lb = int(lookback_days or s["faults.lookback_days"])
    lo_day = (date.fromisoformat(latest_day) - timedelta(days=lb - 1)).isoformat()
    iv = s.interval_seconds
    global_last = parse_utc(conn.execute("SELECT MAX(ts_utc) m FROM readings").fetchone()["m"])
    meters = {r["meter_id"]: dict(r) for r in conn.execute("SELECT * FROM meters WHERE COALESCE(status,'active')!='decommissioned'")}
    rows: dict[str, list[tuple[datetime, float]]] = defaultdict(list)
    for r in conn.execute("SELECT meter_id, ts_utc, kw FROM readings WHERE day>=? ORDER BY meter_id, ts_utc", (lo_day,)):
        rows[r["meter_id"]].append((parse_utc(r["ts_utc"]), r["kw"]))
    lo_iso = fmt_utc(datetime.fromisoformat(lo_day + "T00:00:00+00:00") - timedelta(hours=14))
    out: list[Finding] = []
    flat_floor, zero_kw = float(s["anomaly.flatline_ignore_below_kw"]), float(s["faults.zero_kw"])
    tol_v, tol_f = float(s["faults.voltage_tolerance_pct"]), float(s["faults.frequency_tolerance_hz"])
    tol_p, share = float(s["faults.power_balance_pct"]), float(s["faults.min_share_pct"])

    for mid, m in meters.items():
        pts = rows.get(mid, [])
        if not pts:
            had = conn.execute("SELECT MAX(ts_utc) t FROM readings WHERE meter_id=?", (mid,)).fetchone()["t"]
            if had:
                hours = (global_last - parse_utc(had)).total_seconds() / 3600
                out.append(Finding(mid, "silent", "critical", f"No readings for {hours / 24:.0f} days (last at {_hm(parse_utc(had), s)}), while other meters kept reporting.",
                                   {"hours_silent": round(hours, 1), "last_reading": had}, None))
            continue
        # --- silent
        gap_h = (global_last - pts[-1][0]).total_seconds() / 3600
        if gap_h >= float(s["faults.silent_hours"]):
            out.append(Finding(mid, "silent", "critical" if gap_h >= 24 else "warning",
                               f"No reading for {gap_h:.0f} hours (last at {_hm(pts[-1][0], s)}), while other meters kept reporting.",
                               {"hours_silent": round(gap_h, 1), "last_reading": fmt_utc(pts[-1][0])}, None))
        # --- stuck
        stuck = [r for r in _runs(pts, iv, lambda t, v: v >= flat_floor, same=True) if len(r) >= int(s["faults.stuck_intervals"])]
        if stuck:
            longest = max(stuck, key=len)
            hrs = len(longest) * iv / 3600
            out.append(Finding(mid, "stuck", "critical" if hrs >= 24 else "warning",
                               f"Reported exactly {longest[0][1]:g} kW for {hrs:.1f} hours (from {_hm(longest[0][0], s)})" + (f"; {len(stuck)} such episodes in the window." if len(stuck) > 1 else "."),
                               {"episodes": len(stuck), "longest_hours": round(hrs, 1), "value_kw": longest[0][1], "from": fmt_utc(longest[0][0])},
                               longest[-1][0].astimezone(s.tz).date().isoformat()))
        # --- dead (zero where the meter's own usual level is clearly above zero)
        # 'usual' = the meter's own median at this time of day, kept separately for working days and weekends/holidays (a lecture hall
        # that is dark on Saturday is not dead).
        def key(t: datetime) -> tuple[str, int, int]:
            lt = t.astimezone(s.tz)
            return (s.day_type(lt.date()), lt.hour, lt.minute)
        slot: dict[tuple[str, int, int], list[float]] = defaultdict(list)
        for ts, v in pts:
            slot[key(ts)].append(v)
        usual = {k: statistics.median(v) for k, v in slot.items() if len(v) >= 3}
        dead = [r for r in _runs(pts, iv, lambda t, v: v <= zero_kw and usual.get(key(t), 0) >= 1.0)
                if len(r) >= int(s["faults.zero_intervals"])]
        if dead:
            longest = max(dead, key=len)
            hrs = len(longest) * iv / 3600
            out.append(Finding(mid, "dead", "critical", f"Read zero for {hrs:.1f} hours (from {_hm(longest[0][0], s)}) at a time it normally shows load.",
                               {"episodes": len(dead), "longest_hours": round(hrs, 1), "from": fmt_utc(longest[0][0])}, longest[-1][0].astimezone(s.tz).date().isoformat()))
        # --- electrical checks (need measurements)
        meas: dict[str, dict[str, float]] = defaultdict(dict)
        for r in conn.execute("SELECT ts_utc, param, value FROM measurements WHERE source=? AND ts_utc>=? ORDER BY ts_utc", (mid, lo_iso)):
            meas[r["ts_utc"]][r["param"]] = r["value"]
        if meas:
            phases = int(m["phases"] or 3)
            nominal = float(m["rated_voltage_v"] or (s["faults.nominal_voltage_3ph"] if phases == 3 else s["faults.nominal_voltage_1ph"]))
            loaded = {t: v for t, v in meas.items() if v.get("kw", 0) > 1.0 or (v.get("current_a", 0) > 1.0)}
            last_t = max(meas) if meas else None
            # voltage
            vs = [(t, v["voltage_v"]) for t, v in loaded.items() if "voltage_v" in v]
            bad = [(t, x) for t, x in vs if abs(x - nominal) / nominal * 100 > tol_v]
            if vs and len(bad) / len(vs) * 100 >= share:
                med = statistics.median(x for _, x in bad)
                missing = med < nominal * 0.2
                out.append(Finding(mid, "voltage_range", "critical" if missing or len(bad) / len(vs) >= 0.8 else "warning",
                                   (f"Voltage reads about {med:.0f} V while the meter shows load: the voltage input is probably disconnected." if missing else
                                    f"Voltage is outside {nominal:.0f} V ±{tol_v:g}% in {len(bad) / len(vs) * 100:.0f}% of readings (typically {med:.0f} V)."),
                                   {"nominal_v": nominal, "median_bad_v": round(med, 1), "share_pct": round(len(bad) / len(vs) * 100, 1), "readings": len(vs)},
                                   parse_utc(max(t for t, _ in bad)).astimezone(s.tz).date().isoformat()))
            # frequency
            fs = [(t, v["frequency_hz"]) for t, v in meas.items() if "frequency_hz" in v]
            badf = [(t, x) for t, x in fs if abs(x - 50.0) > tol_f]
            if fs and len(badf) / len(fs) * 100 >= share:
                med = statistics.median(x for _, x in badf)
                out.append(Finding(mid, "frequency_range", "warning", f"Frequency reads {med:.2f} Hz in {len(badf) / len(fs) * 100:.0f}% of readings; the grid holds 50 Hz ±{tol_f:g}.",
                                   {"median_hz": round(med, 2), "share_pct": round(len(badf) / len(fs) * 100, 1)}, parse_utc(max(t for t, _ in badf)).astimezone(s.tz).date().isoformat()))
            # power factor: impossible values for a loaded meter
            pfs = [(t, v["power_factor"]) for t, v in loaded.items() if "power_factor" in v]
            badp = [(t, x) for t, x in pfs if x < 0.35]
            if pfs and len(badp) / len(pfs) * 100 >= share:
                med = statistics.median(x for _, x in badp)
                out.append(Finding(mid, "power_factor", "warning", f"Power factor reads {med:.2f} in {len(badp) / len(pfs) * 100:.0f}% of readings; office, plant and lighting loads are far above that.",
                                   {"median_pf": round(med, 2), "share_pct": round(len(badp) / len(pfs) * 100, 1)}, parse_utc(max(t for t, _ in badp)).astimezone(s.tz).date().isoformat()))
            # power balance
            ratios, nbad, ntot = [], 0, 0
            for t, v in loaded.items():
                # Skip readings whose voltage is itself out of range: the balance cannot be judged then, and the voltage finding already says so.
                if all(k in v for k in ("kw", "voltage_v", "current_a", "power_factor")) and v["kw"] > 1.0 and abs(v["voltage_v"] - nominal) / nominal * 100 <= tol_v:
                    calc = expected_kw(v["voltage_v"], v["current_a"], v["power_factor"], phases)
                    if calc <= 0.05:
                        continue
                    ntot += 1
                    if abs(v["kw"] - calc) / calc * 100 > tol_p:
                        nbad += 1
                        ratios.append(v["kw"] / calc)
            if ntot and nbad / ntot * 100 >= share:
                r = statistics.median(ratios)
                out.append(Finding(mid, "power_balance", "critical" if abs(r - 1) > 0.3 else "warning",
                                   f"Reported kW is about {r:.2f}× what voltage × current × power factor give, in {nbad / ntot * 100:.0f}% of readings.",
                                   {"ratio": round(r, 3), "share_pct": round(nbad / ntot * 100, 1), "readings": ntot},
                                   parse_utc(last_t).astimezone(s.tz).date().isoformat() if last_t else None))
    # --- bills versus smart meter
    seen = set()
    for month in bills.bill_months(conn)[:2]:
        for b in bills.bill_rows(conn, s, month=month):
            if b["meter_id"] in meters and b["meter_id"] not in seen and b.get("metered_diff_pct") is not None and abs(b["metered_diff_pct"]) > float(s["bills.reconcile_pct"]):
                seen.add(b["meter_id"])
                out.append(Finding(b["meter_id"], "bill_mismatch", "warning",
                                   f"The {month} KPLC bill is {b['metered_diff_pct']:+.1f}% against this smart meter ({b['metered_kwh']:,.0f} kWh metered, {b['units_kwh']:,.0f} kWh billed).",
                                   {"month": month, "diff_pct": round(b["metered_diff_pct"], 1), "metered_kwh": round(b["metered_kwh"], 1), "billed_kwh": round(b["units_kwh"], 1)}, None))
    return out


# ---- storing ----
def save(conn: sqlite3.Connection, findings: list[Finding]) -> dict:
    """Write findings. A fault seen again keeps its first-seen date and review; one not seen any more becomes 'cleared'."""
    now = now_iso()
    opened = reopened = cleared = 0
    current = {(f.meter_id, f.check_id) for f in findings}
    for f in findings:
        old = conn.execute("SELECT * FROM meter_faults WHERE meter_id=? AND check_id=?", (f.meter_id, f.check_id)).fetchone()
        ev = json.dumps(f.evidence)
        if old is None:
            conn.execute("INSERT INTO meter_faults(meter_id,check_id,severity,message,evidence,first_seen,last_seen,last_day) VALUES(?,?,?,?,?,?,?,?)",
                         (f.meter_id, f.check_id, f.severity, f.message, ev, now, now, f.last_day))
            opened += 1
        else:
            status = old["status"]
            first = old["first_seen"]
            if status == "cleared":
                status, first, reopened = "open", now, reopened + 1
            elif status == "acknowledged" and f.severity == "critical" and old["severity"] != "critical":
                status, reopened = "open", reopened + 1                 # it got worse after someone looked: ask again
            conn.execute("UPDATE meter_faults SET severity=?, message=?, evidence=?, last_seen=?, last_day=?, status=?, first_seen=?, "
                         "cleared_at=CASE WHEN ?='cleared' THEN cleared_at ELSE NULL END WHERE id=?", (f.severity, f.message, ev, now, f.last_day, status, first, status, old["id"]))
    for r in conn.execute("SELECT id, meter_id, check_id FROM meter_faults WHERE status IN ('open','acknowledged')").fetchall():
        if (r["meter_id"], r["check_id"]) not in current:
            conn.execute("UPDATE meter_faults SET status='cleared', cleared_at=? WHERE id=?", (now, r["id"]))
            cleared += 1
    conn.commit()
    return {"found": len(findings), "new": opened, "reopened": reopened, "cleared": cleared}


def run(conn: sqlite3.Connection, s: Settings) -> dict:
    res = save(conn, evaluate(conn, s))
    conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('faults_checked_at',?)", (now_iso(),))
    conn.commit()
    return res


# ---- reading back ----
def health(conn: sqlite3.Connection) -> dict[str, dict]:
    """meter_id -> {state: ok|suspect|faulty|maintenance, faults: [...]}. 'faulty' = a critical finding; 'suspect' = only warnings."""
    out: dict[str, dict] = {}
    for m in conn.execute("SELECT meter_id, COALESCE(status,'active') st FROM meters"):
        out[m["meter_id"]] = {"state": "maintenance" if m["st"] == "maintenance" else "ok", "faults": [], "status": m["st"]}
    for f in conn.execute("SELECT * FROM meter_faults WHERE status IN ('open','acknowledged') ORDER BY CASE severity WHEN 'critical' THEN 0 ELSE 1 END, check_id"):
        h = out.get(f["meter_id"])
        if h is None:
            continue
        d = dict(f)
        d["title"] = CHECKS.get(f["check_id"], (f["check_id"],))[0]
        d["action"] = CHECKS[f["check_id"]][2] if f["check_id"] in CHECKS else ""
        d["evidence"] = json.loads(f["evidence"] or "{}")
        h["faults"].append(d)
        if h["state"] != "maintenance":
            h["state"] = "faulty" if f["severity"] == "critical" else (h["state"] if h["state"] == "faulty" else "suspect")
    return out


def counts(conn: sqlite3.Connection) -> dict:
    h = health(conn)
    c = {"faulty": 0, "suspect": 0, "ok": 0, "maintenance": 0}
    for v in h.values():
        c[v["state"]] += 1
    c["total"] = len(h)
    return c
