#!/usr/bin/env python3
"""Analyse the two readers' sheets against the key.

    python eval/analyse_ratings.py                      # reads eval/results/reader_study/
    python eval/analyse_ratings.py --selftest           # checks this script on made-up ratings (says nothing about the real study)

Reports, per condition (AI, template): mean clarity and usefulness for each reader and pooled; the paired AI-minus-template
difference with a bootstrap 95% interval; preference counts with an exact sign test (ties excluded); and agreement between the
readers (percent agreement and Cohen's kappa on the preference, Spearman correlation on the scores).
With two readers and about 30 items the study can show a clear difference or fail to; it cannot show that two writers are 'equal'.
"""
# HOW TO READ THIS FILE: step 2 of the reader study. It reads the two readers' filled-in sheets, un-blinds them using the key, and
# reports plain statistics: averages per writer, the AI-minus-template difference with a 95% bootstrap range, how often each was
# preferred (sign test), and how well the two readers agree. Standard-library only, so there is nothing to install.
from __future__ import annotations

import argparse
import csv
import json
import math
import random
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIR = ROOT / "eval" / "results" / "reader_study"
# The two things readers score: how clear the text is, and how useful it is.
DIMS = ("clarity", "usefulness")


# Load one reader's CSV into a dictionary keyed by day.
def read_sheet(path: Path) -> dict[str, dict]:
    with path.open(newline="") as fh:
        return {r["day"]: r for r in csv.DictReader(fh)}


# Check one row: each score must be a whole number 1-5 and 'preferred' must be A, B or tie. Problems are collected, not hidden.
def parse(r: dict, errs: list[str], who: str) -> dict:
    out: dict = {}
    for k in ("A_clarity", "A_usefulness", "B_clarity", "B_usefulness"):
        try:
            v = int(str(r[k]).strip())
            if not 1 <= v <= 5:
                raise ValueError
            out[k] = v
        except (ValueError, TypeError, KeyError):
            errs.append(f"{who} {r.get('day')}: {k} must be a whole number 1-5 (got {r.get(k)!r})")
    p = str(r.get("preferred", "")).strip().upper()
    if p not in ("A", "B", "TIE"):
        errs.append(f"{who} {r.get('day')}: preferred must be A, B or tie (got {r.get('preferred')!r})")
    out["preferred"] = p
    return out


# Rank correlation: do two readers put the summaries in a similar order of quality? (+1 = same order, -1 = opposite.) Ties share average ranks.
def spearman(x: list[float], y: list[float]) -> float | None:
    def ranks(v: list[float]) -> list[float]:
        order = sorted(range(len(v)), key=lambda i: v[i])
        r = [0.0] * len(v)
        i = 0
        while i < len(v):
            j = i
            while j + 1 < len(v) and v[order[j + 1]] == v[order[i]]:
                j += 1
            for k in range(i, j + 1):
                r[order[k]] = (i + j) / 2 + 1
            i = j + 1
        return r
    if len(x) < 3:
        return None
    rx, ry = ranks(x), ranks(y)
    mx, my = statistics.mean(rx), statistics.mean(ry)
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    den = math.sqrt(sum((a - mx) ** 2 for a in rx) * sum((b - my) ** 2 for b in ry))
    return None if den == 0 else num / den


# Cohen's kappa: agreement between readers after removing the agreement expected by pure chance (1 = perfect, 0 = chance).
def kappa(a: list[str], b: list[str]) -> float | None:
    n = len(a)
    if n == 0:
        return None
    cats = sorted(set(a) | set(b))
    po = sum(x == y for x, y in zip(a, b)) / n
    pe = sum((a.count(c) / n) * (b.count(c) / n) for c in cats)
    return None if pe == 1 else (po - pe) / (1 - pe)


# Exact sign test: if readers had no real preference, how likely is a split this lopsided? Small p = unlikely by luck. Ties are ignored.
def sign_test_p(wins: int, losses: int) -> float | None:
    n = wins + losses
    if n == 0:
        return None
    k = min(wins, losses)
    return min(1.0, 2 * sum(math.comb(n, i) for i in range(k + 1)) / 2 ** n)


# Re-sample the paired differences thousands of times to get a 95% range for the average difference, without assuming a bell curve.
def bootstrap_ci(diffs: list[float], seed: int = 1, n: int = 5000) -> tuple[float, float] | None:
    if len(diffs) < 3:
        return None
    rng = random.Random(seed)
    means = sorted(statistics.mean(rng.choices(diffs, k=len(diffs))) for _ in range(n))
    return means[int(0.025 * n)], means[int(0.975 * n) - 1]


# The main calculation. Only days where the AI draft was verified are used. Returns the results, or a list of problems if a sheet is incomplete.
def analyse(key: dict, sheets: dict[str, dict[str, dict]]) -> tuple[dict, list[str]]:
    errs: list[str] = []
    days = [d for d, k in key["days"].items() if k["usable_pair"]]
    excluded = [d for d, k in key["days"].items() if not k["usable_pair"]]
    per: dict[str, dict[str, dict]] = {who: {} for who in sheets}
    for who, sh in sheets.items():
        for d in days:
            if d not in sh:
                errs.append(f"{who}: missing day {d}")
                continue
            per[who][d] = parse(sh[d], errs, who)
    if errs:
        return {}, errs
    res: dict = {"n_days": len(days), "excluded_ai_fell_back": excluded, "simulated_ai": key.get("simulated_ai", False), "readers": {}}
    pooled = {c: {dm: [] for dm in DIMS} for c in ("AI", "template")}
    prefs_by: dict[str, list[str]] = {}
    for who in sheets:
        r = {c: {dm: [] for dm in DIMS} for c in ("AI", "template")}
        prefs = []
        for d in days:
            row, k = per[who][d], key["days"][d]
            for cond in ("AI", "template"):
                for dm in DIMS:
                    v = row[f"{k[cond]}_{dm}"]
                    r[cond][dm].append(v)
                    pooled[cond][dm].append(v)
            p = row["preferred"]
            prefs.append("tie" if p == "TIE" else ("AI" if p == k["AI"] else "template"))
        prefs_by[who] = prefs
        res["readers"][who] = {"mean": {c: {dm: round(statistics.mean(v), 2) for dm, v in dd.items()} for c, dd in r.items()},
                               "preference": {x: prefs.count(x) for x in ("AI", "template", "tie")}}
    res["pooled_mean"] = {c: {dm: round(statistics.mean(v), 2) for dm, v in dd.items()} for c, dd in pooled.items()}
    res["paired_difference_AI_minus_template"] = {}
    for dm in DIMS:
        diffs = [a - b for a, b in zip(pooled["AI"][dm], pooled["template"][dm])]
        ci = bootstrap_ci(diffs)
        res["paired_difference_AI_minus_template"][dm] = {"mean": round(statistics.mean(diffs), 2), "ci95": [round(ci[0], 2), round(ci[1], 2)] if ci else None}
    allp = [p for ps in prefs_by.values() for p in ps]
    w, l = allp.count("AI"), allp.count("template")
    res["preference_pooled"] = {"AI": w, "template": l, "tie": allp.count("tie"), "sign_test_p_two_sided": sign_test_p(w, l)}
    if len(sheets) == 2:
        (n1, p1), (n2, p2) = list(prefs_by.items())
        kp = kappa(p1, p2)
        res["agreement"] = {"preference_percent_agreement": round(100 * sum(x == y for x, y in zip(p1, p2)) / len(p1), 1),
                            "preference_cohens_kappa": None if kp is None else round(kp, 2)}
        for dm in DIMS:
            def flat(who: str) -> list[int]:
                return [per[who][d][f"{key['days'][d][c]}_{dm}"] for d in days for c in ("AI", "template")]
            sp = spearman(flat(n1), flat(n2))
            res["agreement"][f"{dm}_spearman"] = None if sp is None else round(sp, 2)
    return res, []


# Check the maths on made-up ratings whose true answer we chose (AI clearer by about 1 point, equal usefulness, preferred about 70% of the time) and on bad input.
def selftest() -> int:
    """Made-up ratings with a known answer: AI about +1 on clarity, equal on usefulness, preferred about 70% of the time."""
    rng = random.Random(5)
    days = [f"2026-09-{d:02d}" for d in range(1, 31)]
    key = {"days": {d: {"AI": rng.choice("AB"), "usable_pair": True} for d in days}}
    for d in days:
        key["days"][d]["template"] = "B" if key["days"][d]["AI"] == "A" else "A"

    def score(mu: float) -> int:
        return min(5, max(1, round(rng.gauss(mu, 0.5))))
    sheets = {}
    for who in ("r1", "r2"):
        sh = {}
        for d in days:
            k = key["days"][d]
            row = {"day": d, f"{k['AI']}_clarity": score(4.2), f"{k['AI']}_usefulness": score(3.8),
                   f"{k['template']}_clarity": score(3.2), f"{k['template']}_usefulness": score(3.8)}
            row["preferred"] = k["AI"] if rng.random() < 0.7 else ("tie" if rng.random() < 0.3 else k["template"])
            sh[d] = row
        sheets[who] = sh
    res, errs = analyse(key, sheets)
    assert not errs, errs
    d = res["paired_difference_AI_minus_template"]
    assert 0.6 < d["clarity"]["mean"] < 1.4 and abs(d["usefulness"]["mean"]) < 0.5, d
    assert res["preference_pooled"]["AI"] > res["preference_pooled"]["template"]
    assert abs(sign_test_p(10, 0) - 2 / 1024) < 1e-12 and sign_test_p(5, 5) == 1.0
    assert kappa(list("aabb"), list("aabb")) == 1.0 and abs(kappa(list("abab"), list("baba")) + 1) < 1e-9
    assert abs(spearman([1, 2, 3, 4], [2, 4, 6, 8]) - 1) < 1e-9 and abs(spearman([1, 2, 3, 4], [4, 3, 2, 1]) + 1) < 1e-9
    bad = {"r1": {days[0]: {"day": days[0], "A_clarity": 9, "A_usefulness": 3, "B_clarity": 3, "B_usefulness": 3, "preferred": "C"}}}
    _, errs = analyse({"days": {days[0]: key["days"][days[0]]}}, bad)
    assert len(errs) == 2, errs
    print("selftest passed: scoring, sign test, kappa, Spearman and input checks behave. (No real ratings were used.)")
    return 0


# Command-line entry: read the study folder, analyse, print JSON; warns loudly if the AI text was simulated.
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=str(DIR))
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    d = Path(a.dir)
    try:
        key = json.loads((d / "key.json").read_text())
        sheets = {p.stem.replace("ratings_", ""): read_sheet(p) for p in sorted(d.glob("ratings_reader*.csv"))}
    except FileNotFoundError as e:
        print(f"Missing file: {e}. Run eval/make_reader_sheet.py first.", file=sys.stderr)
        return 2
    res, errs = analyse(key, sheets)
    if errs:
        print("The rating sheets are incomplete or invalid:\n  - " + "\n  - ".join(errs[:30]), file=sys.stderr)
        return 1
    (d / "reader_results.json").write_text(json.dumps(res, indent=2))
    print(json.dumps(res, indent=2))
    if res["simulated_ai"]:
        print("\nWARNING: the AI summaries in this study were SIMULATED. This is a rehearsal, not evidence.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
