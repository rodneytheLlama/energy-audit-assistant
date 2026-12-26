#!/usr/bin/env python3
"""Uncertainty-faithful reporting: does the summary tell the truth about missing data?

    python eval/run_uncertainty_eval.py                              # template + legacy template + simulated writers (no key)
    GEMINI_API_KEY=... python eval/run_uncertainty_eval.py --gemini --per-condition 2 --pause 8   # adds a small real-model probe (see below)
    python eval/run_uncertainty_eval.py --gemini --per-condition 2 --offset 2 --pause 8   # later session: the next 2 days per condition
    (For the real-model part on its own, resumable and saved call by call, use eval/run_real_probe.py.)

World: a synthetic 8-meter site (energyaudit/sampledata_outage.py) whose true energy is known. After 35 days of history, days are
cycled through seven conditions - no gap, and a building-wide (logger/power) or single-meter outage of 1.5, 3.5 or 6 hours (the
durations found most often in the runs of zero readings in the real Western Cape schools data). 12 days per condition.

Writers
  legacy_template  the writer of snapshots 1-11: it never mentions a range (what the number check alone would accept)
  template         the snapshot-12 template: states the range and the cause
  simulated_r      the stand-in writer with first-draft slip rate r; its slips are PARAMETERS, so its rates describe the guard, not a real model
  gemini_range     a real model given the fact sheet WITH the energy range (the system as designed)
  gemini_partial   the same model, same days, fact sheet WITHOUT the range (what snapshots 1-11 gave it): does it hedge unprompted?
                   Rows where the service returned nothing (time-out, quota, error) are availability failures and are excluded from every rate.

Measures (per writer and condition; 'raw' = first draft, no guard)
  figure_rate_pct     unsupported figures / figures checked (the original hallucinated-number rate)
  laundering_pct      summaries with at least one uncertainty problem / summaries   (verifier codes in summary/uncertainty.py)
  range_stated_pct    summaries that state both ends of the range, on days that have a gap
  accepted_by_number_check_pct   summaries that pass every check EXCEPT the uncertainty ones (what snapshots 1-11 would publish)
Guarded rows add: published_with_problem, fallback_to_template, ai_text_retained_pct.
False rejections: the template and a careful simulated writer (error rate 0) must never be rejected.
"""
# HOW TO READ THIS FILE: a second 'exam', after run_hallucination_eval.py. The first asks "are the numbers real?"; this one asks
# "when data is missing, does the text keep the uncertainty?". Results go to eval/results/runs/<time>_uncertainty/.
from __future__ import annotations

import argparse
import csv
import json
import re
import shutil
import sys
import tempfile
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from energyaudit import outage                                         # noqa: E402
from energyaudit.sampledata_outage import generate_site                # noqa: E402
from energyaudit.summary import engine, uncertainty                    # noqa: E402
from energyaudit.summary.facts import build_facts                      # noqa: E402
from energyaudit.summary.providers import FactsWithoutRange, GeminiProvider, SimulatedProvider, TemplateProvider  # noqa: E402
from energyaudit.summary.verify import verify_summary                  # noqa: E402
from helpers import build_db                                           # noqa: E402

SNAPSHOT = 12
HISTORY_DAYS = 35
PER_CONDITION = 12
CONDITIONS = [("none", None, None), ("building_1.5h", "gateway", 1.5), ("building_3.5h", "gateway", 3.5), ("building_6h", "gateway", 6.0),
              ("single_1.5h", "meter", 1.5), ("single_3.5h", "meter", 3.5), ("single_6h", "meter", 6.0)]


class LegacyTemplate:
    """The writer of snapshots 1-11: the fact sheet without the energy range, so it can only state the recorded figure."""
    name = "template"
    model = None

    def generate(self, facts, settings, feedback=None, attempt=1):
        return TemplateProvider().generate({**facts, "energy_range": None}, settings)


def build_world(seed: int = 21):
    plan, assign = {}, {}
    n = HISTORY_DAYS
    for i in range(PER_CONDITION):
        for name, kind, hours in CONDITIONS:
            assign[n] = name
            if kind:
                plan[n] = (kind, hours)
            n += 1
    site = generate_site(seed=seed, days=n, n_meters=8, interval_min=15, outage_days=plan)
    tmp = Path(tempfile.mkdtemp(prefix="unc_eval_"))
    ctx, conn, s = build_db(tmp, site.csv_rows())
    return site, conn, s, assign, tmp


def score(rows):
    rows = [r for r in rows if r.get("drafted", True)]
    n = len(rows)
    fig = sum(r["n_numbers"] for r in rows)
    bad = sum(r["n_unsupported"] for r in rows)
    gap = [r for r in rows if r["has_gap"]]
    laundered = sum(1 for r in rows if r["codes"])
    stated = sum(1 for r in gap if not ({"omit_range", "partial_range"} & set(r["codes"])))
    return {"summaries": n, "figures": fig, "unsupported": bad, "figure_rate_pct": round(100 * bad / fig, 2) if fig else None,
            "laundering_pct": round(100 * laundered / n, 1) if n else None,
            "range_stated_pct": round(100 * stated / len(gap), 1) if gap else None,
            "mentions_gap_pct": round(100 * sum(1 for r in gap if r.get("mentions_gap", True)) / len(gap), 1) if gap else None,
            "accepted_by_number_check_pct": round(100 * sum(1 for r in rows if r["number_only_ok"]) / n, 1) if n else None,
            "codes": dict(Counter(c for r in rows for c in r["codes"]))}


_GAP_MENTION = re.compile(r"\b(missing|incomplete|gaps?|outage|power cut|partial|not complete|lost readings|did not report|stopped reporting)\b", re.I)


def run_writer(conn, s, days, assign, provider, mode, label, pause=0.0):
    """One summary per day. ``drafted`` is False when the writer returned nothing (time-out, quota, HTTP error): such rows are availability
    failures, not writer behaviour, and are left out of every rate."""
    out = []
    for di, day in days:
        rec = engine.generate_summary(conn, s, day, label, provider=provider, mode=mode, store=True)
        if rec is None:
            continue
        a1 = rec["attempt_log"][0] if rec["attempt_log"] else None
        drafted = bool(a1 and a1["error"] is None and a1["verification"])
        first = a1["verification"] if drafted else rec["verification"]
        text = a1["summary"] if drafted else None
        mention = bool(text and _GAP_MENTION.search(" ".join((text["headline"], text["overview"], text["data_quality"]))))
        out.append({"day": day, "condition": assign[di], "has_gap": assign[di] != "none", "writer": label, "mode": mode, "drafted": drafted,
                    "n_numbers": first["n_numbers"] if drafted else 0, "n_unsupported": first["n_unsupported"] if drafted else 0,
                    "codes": first.get("codes", []) if drafted else [], "mentions_gap": mention,
                    "number_only_ok": drafted and all(p.startswith("Uncertainty:") for p in first["problems"]),
                    "published_ok": bool(rec["verified"]), "published_codes": rec["verification"].get("codes", []), "attempts": rec["attempts"],
                    "fallback": bool(rec["fallback_used"]), "error": (a1 or {}).get("error"), "model": (a1 or {}).get("model")})
        if pause and getattr(provider, "name", "") == "gemini":
            time.sleep(pause)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--gemini", action="store_true")
    ap.add_argument("--per-condition", type=int, default=2, help="days per condition sent to a real model")
    ap.add_argument("--pause", type=float, default=8.0)
    ap.add_argument("--offset", type=int, default=0, help="skip this many of the latest days per condition (to take fresh days in a later session)")
    ap.add_argument("--variants", nargs="*", default=["range", "partial"], choices=["range", "partial"],
                    help="real-model probe: 'range' = fact sheet with the energy range, 'partial' = without it (what snapshots 1-11 gave the writer)")
    ap.add_argument("--rates", type=float, nargs="*", default=[0.2, 0.35, 0.6])
    ap.add_argument("--seed", type=int, default=21)
    a = ap.parse_args()

    site, conn, s, assign, tmp = build_world(a.seed)
    run = ROOT / "eval" / "results" / "runs" / (datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S") + "_uncertainty")
    run.mkdir(parents=True, exist_ok=True)
    eval_days = [(i, site.day_str(i)) for i in range(HISTORY_DAYS, site.days)]

    # -- is the range itself right?  (truth known)
    cov = defaultdict(lambda: [0, 0, 0.0])
    for di, day in eval_days:
        b = outage.get_bounds(conn, day)
        c = assign[di]
        if b["kwh_high"] is None:
            continue
        t = site.building_true_kwh(di)
        cov[c][0] += 1
        cov[c][1] += b["kwh_low"] - 1e-6 <= t <= b["kwh_high"] + 1e-6
        cov[c][2] += 100 * (b["kwh_high"] - b["kwh_low"]) / t
    range_check = {c: {"days": v[0], "truth_inside_pct": round(100 * v[1] / v[0], 1), "mean_width_pct_of_true": round(v[2] / v[0], 1)} for c, v in cov.items()}

    rows = []
    # -- deterministic writers (raw == guarded)
    rows += run_writer(conn, s, eval_days, assign, LegacyTemplate(), "raw", "legacy_template")
    rows += run_writer(conn, s, eval_days, assign, TemplateProvider(), "raw", "template")
    # -- false rejections: writers that are correct must never be rejected
    careful = run_writer(conn, s, eval_days, assign, SimulatedProvider(error_rate=0.0), "raw", "careful_simulated")
    rows += careful
    false_rej = {"template": sum(1 for r in rows if r["writer"] == "template" and not r["published_ok"]),
                 "careful_simulated": sum(1 for r in careful if not r["published_ok"]), "days": len(eval_days)}
    # -- simulated writers, raw and guarded
    for rate in a.rates:
        for mode in ("raw", "guarded"):
            rows += run_writer(conn, s, eval_days, assign, SimulatedProvider(error_rate=rate, seed=1), mode, f"simulated_{rate}")
    # -- optional real model probe (raw first drafts only; the two fact-sheet variants are asked about the SAME days)
    probe_avail = {}
    if a.gemini:
        gp = GeminiProvider(s)
        chosen = []
        for name, _, _ in CONDITIONS:
            days_c = [d for d in eval_days if assign[d[0]] == name]
            hi = len(days_c) - a.offset
            chosen += days_c[max(0, hi - a.per_condition):hi]
        for variant in a.variants:
            prov = gp if variant == "range" else FactsWithoutRange(gp)
            got = run_writer(conn, s, chosen, assign, prov, "raw", f"gemini_{variant}", pause=a.pause)
            rows += got
            probe_avail[variant] = {"calls": len(got), "drafts_returned": sum(r["drafted"] for r in got),
                                    "errors": dict(Counter((r["error"] or "")[:60] for r in got if not r["drafted"]))}

    # -- per-slip detection by the uncertainty verifier.  Some slips only make sense on some days (calling a gap "minor" is wrong only when
    #    the range is wide; "a power cut" is overclaimed only when the data cannot tell a cut from a logger fault; "above typical" is
    #    unknowable only when typical lies inside the range), so each is counted on the days where it applies and also by ANY code.
    slips = {}
    for kind in SimulatedProvider.LAUNDER_KINDS:
        app = caught = caught_any = 0
        for di, day in eval_days:
            if assign[di] == "none":
                continue
            facts = build_facts(conn, s, day)
            er = facts["energy_range"]
            clean = SimulatedProvider(error_rate=0).generate(facts, s).summary
            sl = SimulatedProvider(error_rate=0, force=(kind,)).generate(facts, s).summary
            if clean == sl:
                continue
            base = facts["figures"].get("baseline_kwh")
            applies = {"understated": bool(er["high"] is not None and 100 * (er["high"] - er["low"]) / er["recorded"] >= uncertainty.WIDE_PCT),
                       "overclaim_cause": er["cause"] == "building_wide",
                       "direction_unknown": bool(base and er["high"] is not None and er["low"] <= base["value"] <= er["high"])}.get(kind, True)
            codes = verify_summary(conn, s, day, sl).codes
            caught_any += bool(codes)
            if applies:
                app += 1
                caught += kind in codes
        slips[kind] = {"days_where_it_applies": app, "caught_under_own_code": caught,
                       "detection_pct": round(100 * caught / app, 1) if app else None, "flagged_by_any_code": caught_any}

    # -- aggregate
    table = {}
    for w in sorted({r["writer"] for r in rows}):
        for mode in ("raw", "guarded"):
            sel = [r for r in rows if r["writer"] == w and r["mode"] == mode]
            if not sel:
                continue
            per = {}
            for c, _, _ in CONDITIONS:
                cs = [r for r in sel if r["condition"] == c]
                if cs:
                    per[c] = score(cs)
            allr = score(sel)
            if mode == "guarded":
                allr["published_with_problem"] = sum(1 for r in sel if not r["published_ok"])
                allr["fallback_to_template"] = sum(1 for r in sel if r["fallback"])
                allr["ai_text_retained_pct"] = round(100 * sum(1 for r in sel if not r["fallback"] and r["published_ok"]) / len(sel), 1)
                allr["mean_attempts"] = round(sum(r["attempts"] for r in sel) / len(sel), 2)
            table[f"{w}/{mode}"] = {"all": allr, "by_condition": per}

    result = {"snapshot": SNAPSHOT, "seed": a.seed, "history_days": HISTORY_DAYS, "per_condition": PER_CONDITION, "range_check": range_check,
              "false_rejections": false_rej, "per_slip_detection": slips, "probe_availability": probe_avail, "table": table}
    (run / "uncertainty_results.json").write_text(json.dumps(result, indent=2))
    with open(run / "summaries.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["writer", "mode", "day", "condition", "drafted", "figures", "unsupported", "codes", "mentions_gap", "published_ok", "attempts", "fallback", "error"])
        for r in rows:
            w.writerow([r["writer"], r["mode"], r["day"], r["condition"], int(r["drafted"]), r["n_numbers"], r["n_unsupported"], ";".join(r["codes"]),
                        int(r["mentions_gap"]), int(r["published_ok"]), r["attempts"], int(r["fallback"]), r["error"] or ""])
    shutil.copyfile(Path(conn.execute("PRAGMA database_list").fetchone()[2]), run / "audit.db")
    print(json.dumps({"range_check": range_check, "false_rejections": false_rej, "per_slip_detection": slips,
                      "summary": {k: v["all"] for k, v in table.items()}}, indent=2))
    print("written to", run)


if __name__ == "__main__":
    main()
