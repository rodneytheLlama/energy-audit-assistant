"""Do the energy ranges contain the truth on REAL meter data?

Method: take a real half-hourly/15-minute kWh series, blank out a window (1.5 h, 3.5 h or 6 h) on about a quarter of the days
that have at least 30 days of history, run the normal pipeline (import -> analyse), and check whether the day's TRUE energy (the
real readings we hid) lies inside [kwh_low, kwh_high].  The 'naive' figure is what the system reported before snapshot 12: the
recorded kWh only.  Data: the Western Cape schools set (30-minute kWh, 52 schools) and the OSF educational building (15-minute kWh).

Usage:  python eval/real_coverage.py --wc-dir "<.../raw_data>" --osf-csv <xzqcwoi.csv> [--schools 12] [--out eval/results/real_coverage.json]
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import pandas as pd  # noqa: E402

from energyaudit import outage  # noqa: E402
from energyaudit.analysis import Analyzer  # noqa: E402
from helpers import build_db  # noqa: E402

DURATIONS_H = [1.5, 3.5, 6.0]
CONFIGS = {"global+10%": outage.OutageParams(), "profile+10%": outage.OutageParams(method="profile"),
           "global+0%": outage.OutageParams(margin=0.0)}


def load_series(path, step_min):
    d = pd.read_csv(path)
    d.columns = ["timestamp", "kwh"]
    d["timestamp"] = pd.to_datetime(d["timestamp"])
    d = d.sort_values("timestamp").drop_duplicates("timestamp").set_index("timestamp")
    full = pd.date_range(d.index.min().floor("D"), d.index.max().ceil("D") - pd.Timedelta(minutes=step_min), freq=f"{step_min}min")
    d = d.reindex(full)
    # keep only whole days with no missing stamps and use them
    day = d.index.date
    ok = d["kwh"].groupby(day).apply(lambda s: s.notna().all())
    keep = [x for x, v in ok.items() if v]
    return d[[x in set(keep) for x in day]]


def run_series(name, df, step_min, seed, tmp, rows_cap=None):
    rng = random.Random(seed)
    hours = step_min / 60.0
    days = sorted(set(df.index.date))
    # use the longest run of consecutive whole days
    best, cur = [], []
    for x in days:
        cur = cur + [x] if cur and (x - cur[-1]).days == 1 else [x]
        if len(cur) > len(best):
            best = cur[:]
    days = best
    if len(days) < 45:
        return None
    df = df[[x in set(days) for x in df.index.date]]
    kwh = df["kwh"].astype(float)
    masked: dict = {}
    n_per_day = 24 * 60 // step_min
    for i, dday in enumerate(days):
        if i >= 30 and rng.random() < 0.25:
            dur = rng.choice(DURATIONS_H)
            ns = round(dur * 60 / step_min)
            s0 = rng.randint(int(6 * 60 / step_min), int(20 * 60 / step_min) - ns)
            masked[dday] = (s0, ns)
    rows, true_day, rec_day = [], {}, {}
    for dday in days:
        sl = kwh[[x == dday for x in kwh.index.date]]
        t = float(sl.sum())
        true_day[dday] = t
        hid = set(range(masked[dday][0], masked[dday][0] + masked[dday][1])) if dday in masked else set()
        rec = 0.0
        for si, (ts, v) in enumerate(sl.items()):
            if si in hid:
                continue
            rec += v
            rows.append(f"{ts:%Y-%m-%dT%H:%M:%SZ},{name},{v / hours:.5f},kW")
        rec_day[dday] = rec
    patch = {r"^interval_minutes\s*=\s*\d+": f"interval_minutes = {step_min}"}
    ctx, conn, s = build_db(Path(tmp), rows, patch=patch)
    out = {k: {"n": 0, "covered": 0, "unbounded": 0, "width_pct": 0.0} for k in CONFIGS}
    naive_err = []
    az = Analyzer(conn, s)
    for k, prm in CONFIGS.items():
        az.outage_params = prm
        for dday in days:
            az.compute_day(dday.isoformat())
        for dday in masked:
            b = outage.get_bounds(conn, dday.isoformat(), name)
            o = out[k]
            if b is None:
                continue
            if b["kwh_high"] is None:
                o["unbounded"] += 1
                continue
            t = true_day[dday]
            o["n"] += 1
            o["covered"] += b["kwh_low"] - 1e-6 <= t <= b["kwh_high"] + 1e-6
            o["width_pct"] += 100 * (b["kwh_high"] - b["kwh_low"]) / t
    for dday in masked:
        naive_err.append(100 * (true_day[dday] - rec_day[dday]) / true_day[dday])
    return out, naive_err, len(masked)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--wc-dir")
    ap.add_argument("--osf-csv")
    ap.add_argument("--schools", type=int, default=12)
    ap.add_argument("--out", default=str(ROOT / "eval" / "results" / "real_coverage.json"))
    a = ap.parse_args()
    jobs = []
    if a.wc_dir:
        files = sorted(Path(a.wc_dir).glob("S[0-9]*.csv"), key=lambda p: int(p.stem[1:]))[: a.schools]
        jobs += [(f.stem, f, 30) for f in files]
    if a.osf_csv:
        jobs.append(("OSF-educational", Path(a.osf_csv), 15))
    agg = {k: {"n": 0, "covered": 0, "unbounded": 0, "width_pct": 0.0} for k in CONFIGS}
    naive, per = [], {}
    for i, (name, f, step) in enumerate(jobs):
        df = load_series(f, step)
        with tempfile.TemporaryDirectory() as tmp:
            res = run_series(name.replace("-", "_"), df, step, seed=100 + i, tmp=tmp)
        if res is None:
            print(name, "skipped (fewer than 45 consecutive whole days)")
            continue
        out, nerr, nmask = res
        naive += nerr
        per[name] = {k: {"n": v["n"], "covered": v["covered"]} for k, v in out.items()}
        for k, v in out.items():
            for kk in v:
                agg[k][kk] += v[kk]
        print(name, {k: f"{v['covered']}/{v['n']}" for k, v in out.items()})
    summ = {}
    for k, v in agg.items():
        summ[k] = {"masked_days_bounded": v["n"], "covered": v["covered"], "coverage_pct": round(100 * v["covered"] / v["n"], 1) if v["n"] else None,
                   "unbounded_days": v["unbounded"], "mean_width_pct_of_true": round(v["width_pct"] / v["n"], 1) if v["n"] else None}
    summ["naive_recorded_only"] = {"masked_days": len(naive), "mean_underestimate_pct": round(sum(naive) / len(naive), 1) if naive else None,
                                   "max_underestimate_pct": round(max(naive), 1) if naive else None}
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps({"summary": summ, "per_series": per}, indent=2))
    print(json.dumps(summ, indent=2))


if __name__ == "__main__":
    main()
