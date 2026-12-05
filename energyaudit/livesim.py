"""A stand-in for real devices: posts believable live readings so the live feed can be shown and tested without hardware."""
# WHERE THIS FITS: real smart meters or a gateway would send readings to /api/v1/readings. This building has none, so this module
# plays their part. It looks at each meter's own recent pattern (same time of day, same kind of day), adds a little noise and sends
# voltage, current, power factor, kVA, frequency and kW through the SAME intake code real devices use (telemetry.ingest_live), so
# nothing is faked downstream. Everything it sends is stored with origin 'simulator' and the pages say 'simulated'.
# A glitch can be switched on for one meter (stuck, voltage_lost, silent) to show the faulty-meter checks reacting to live data.
from __future__ import annotations

import math
import random
import statistics
import threading
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from . import equipment as eqm
from . import telemetry
from .analysis import analyse_days
from .settings import Settings
from .timeutil import fmt_utc, parse_utc

SQRT3 = math.sqrt(3)


class Simulator:
    def __init__(self, conn, s: Settings, meters: int | None = None, glitches: dict[str, str] | None = None, seed: int | None = None):
        self.s, self.rng = s, random.Random(seed)
        self.glitches = glitches or {}
        self.last: dict[str, float] = {}
        rows = conn.execute("SELECT meter_id, COALESCE(phases,3) ph FROM meters WHERE COALESCE(status,'active')!='decommissioned' ORDER BY meter_id").fetchall()
        self.total = len(rows)
        if meters:
            rows = rows[:meters]
        self.full = len(rows) == self.total
        self.phases = {r["meter_id"]: int(r["ph"]) for r in rows}
        latest = conn.execute("SELECT MAX(day) d FROM readings").fetchone()["d"]
        self.base: dict[str, dict] = defaultdict(lambda: defaultdict(list))
        if latest:
            lo = (datetime.fromisoformat(latest) - timedelta(days=14)).date().isoformat()
            for r in conn.execute("SELECT meter_id, ts_utc, kw FROM readings WHERE day>=?", (lo,)):
                if r["meter_id"] in self.phases:
                    lt = parse_utc(r["ts_utc"]).astimezone(s.tz)
                    self.base[r["meter_id"]][(s.day_type(lt.date()), lt.hour, lt.minute)].append(r["kw"])
        self.pf = {}
        for mid in self.phases:
            v = telemetry.latest_values(conn, mid).get("power_factor")
            self.pf[mid] = v["value"] if v else 0.92
        self.items: dict[str, list[dict]] = defaultdict(list)
        for e in eqm.all_items(conn):
            if e["meter_id"] in self.phases:
                self.items[e["meter_id"]].append(e)

    def typical(self, mid: str, lt: datetime) -> float:
        slots = self.base.get(mid, {})
        vals = slots.get((self.s.day_type(lt.date()), lt.hour, 30 if lt.minute >= 30 else 0))
        return statistics.median(vals) if vals else 1.0

    def payload(self, now: datetime) -> list[dict]:
        lt = now.astimezone(self.s.tz)
        out = []
        for mid, ph in self.phases.items():
            g = self.glitches.get(mid)
            if g == "silent":
                continue
            kw = max(0.05, self.typical(mid, lt) * (1 + self.rng.gauss(0, 0.025)))
            if g == "stuck":
                kw = self.last.setdefault(mid, kw)
            self.last[mid] = kw
            nominal = 400.0 if ph == 3 else 230.0
            v = nominal * (1 + self.rng.gauss(0, 0.004))
            pf = max(0.5, min(0.99, self.pf[mid] + self.rng.gauss(0, 0.004)))
            amps = kw * 1000 / ((SQRT3 if ph == 3 else 1) * v * pf)
            if g == "voltage_lost":
                v = 3.0 + self.rng.gauss(0, 0.3)
            out.append({"source": mid, "ts": fmt_utc(now), "values": {"kw": round(kw, 3), "voltage_v": round(v, 1), "current_a": round(amps, 2),
                                                                      "power_factor": round(pf, 3), "kva": round(kw / pf, 3), "frequency_hz": round(50 + self.rng.gauss(0, 0.03), 3)}})
            its = self.items.get(mid)
            if its and any(e["monitored"] for e in its):
                wk = lt.weekday() < 5 and self.s.day_type(lt.date()) == "weekday"
                model = {e["equipment_id"]: eqm.est_kw(e, lt.hour + lt.minute / 60, wk) for e in its}
                tot = sum(model.values())
                ratio = kw / max(tot, 1e-6) if tot else 1.0
                ratio = min(ratio, 3.0)
                for e in (x for x in its if x["monitored"]):
                    p = model[e["equipment_id"]] * ratio * self.rng.lognormvariate(0, 0.02)
                    eph = e["phases"]
                    ev = (400.0 if eph == 3 else 230.0) * (1 + self.rng.gauss(0, 0.004))
                    epf = max(0.5, min(0.99, (e["power_factor"] or 0.9) + self.rng.gauss(0, 0.004)))
                    out.append({"source": e["equipment_id"], "ts": fmt_utc(now), "values": {"kw": round(p, 3), "voltage_v": round(ev, 1),
                                "current_a": round(p * 1000 / ((SQRT3 if eph == 3 else 1) * ev * epf), 2), "power_factor": round(epf, 3), "kva": round(p / epf, 3),
                                "frequency_hz": round(50 + self.rng.gauss(0, 0.03), 3)}})
        return out

    def tick(self, conn, now: datetime | None = None):
        now = now or datetime.now(timezone.utc)
        return telemetry.ingest_live(conn, self.s, self.payload(now), origin="simulator", now=now)


def run(ctx, tick_s: float, stop: threading.Event, meters: int | None = None, glitches: dict[str, str] | None = None) -> None:
    """Loop until `stop` is set: send a tick, and about once a minute store finished intervals and analyse finished days."""
    conn = ctx.connect()
    s = ctx.settings(conn)
    sim = Simulator(conn, s, meters, glitches)
    n = 0
    try:
        while not stop.is_set():
            sim.tick(conn)
            n += 1
            if sim.full and n % max(1, int(60 / tick_s)) == 0:
                res = telemetry.rollup_live(conn, s)
                done = telemetry.finished_days(res["days"], s)
                if done:
                    analyse_days(conn, s, done)
            stop.wait(tick_s)
    finally:
        conn.close()
