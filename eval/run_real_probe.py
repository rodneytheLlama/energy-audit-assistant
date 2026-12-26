#!/usr/bin/env python3
"""Real-model probe, saved call by call and resumable (snapshot 12).

    GEMINI_API_KEY=... python eval/run_real_probe.py --per-condition 2 --pause 20
    python eval/run_real_probe.py --per-condition 2 --offset 2        # next days; days already drafted are skipped
    python eval/run_real_probe.py --report-only                       # pool every saved row and print the table, no API calls

The question (see run_uncertainty_eval.py for the world and the measures): on days with an outage, does a real model keep the uncertainty
when it is handed the energy range ('range') and when it is not ('partial')? Only FIRST drafts are measured.

Why this script exists: the first live attempts with an earlier version of this script lost everything when a run was interrupted, because results were written at the
end, and they burned quota on calls that could not succeed. Here
  * every call is appended to eval/results/probe/probe_rows.jsonl the moment it returns, so nothing is lost;
  * a (variant, day) that already has a real draft is skipped on the next run, so you can stop and continue on another day;
  * after --stop-after failures in a row (default 4) it stops and says why, and a spent DAILY quota stops it at once;
  * calls that returned nothing (time-out, quota, 503, cut-off reply) are availability failures: counted, shown, and left out of every rate.
Zero events are reported with the rule of three (about 3/n is the 95% upper limit), never as 'never happens'.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from run_uncertainty_eval import CONDITIONS, HISTORY_DAYS, build_world, run_writer, score  # noqa: E402
from energyaudit.summary.providers import FactsWithoutRange, GeminiProvider          # noqa: E402

SNAPSHOT = 12
DEFAULT_DIR = ROOT / "eval" / "results" / "probe"


def load_rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:        # a half-written last line after a crash: ignore it
                continue
    return out


def choose_days(eval_days, assign, per_condition: int, offset: int):
    chosen = []
    for name, _, _ in CONDITIONS:
        days_c = [d for d in eval_days if assign[d[0]] == name]
        hi = len(days_c) - offset
        chosen += days_c[max(0, hi - per_condition):hi]
    return chosen


def aggregate(rows: list[dict]) -> dict:
    """Pool rows from every session. Latest row per (variant, day) wins, so a day that failed and was later drafted counts once, as drafted."""
    latest = {}
    for r in rows:
        key = (r["variant"], r["day"])
        if r["drafted"] or key not in latest or not latest[key]["drafted"]:
            latest[key] = r
    out = {}
    for v in sorted({k[0] for k in latest}):
        rs = [r for k, r in latest.items() if k[0] == v]
        drafted = [r for r in rs if r["drafted"]]
        sc = score(drafted)
        gap = [r for r in drafted if r["has_gap"]]
        n = len(gap)
        out[v] = {"days_attempted": len(rs), "drafts_returned": len(drafted),
                  "availability_failures": dict(Counter((r.get("error") or "")[:80] for r in rs if not r["drafted"])),
                  "models": sorted({r.get("model") for r in drafted if r.get("model")}),
                  "all_drafted_days": sc,
                  "gap_days_drafted": n,
                  "laundered_gap_days": sum(1 for r in gap if r["codes"]),
                  "rule_of_three_upper_pct": round(300 / n, 1) if n and not any(r["codes"] for r in gap) else None,
                  "mentions_gap_pct": round(100 * sum(1 for r in gap if r["mentions_gap"]) / n, 1) if n else None}
    return out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-condition", type=int, default=2)
    ap.add_argument("--offset", type=int, default=0, help="skip this many of the latest days per condition")
    ap.add_argument("--pause", type=float, default=20.0, help="seconds between calls (free keys allow only a few calls per minute)")
    ap.add_argument("--variants", nargs="*", default=["range", "partial"], choices=["range", "partial"])
    ap.add_argument("--model", default=None, help="override summary.gemini_model (a pinned, dated name is best for a publication)")
    ap.add_argument("--max-tokens", type=int, default=8000)
    ap.add_argument("--stop-after", type=int, default=4, help="stop after this many failed calls in a row")
    ap.add_argument("--out", default=str(DEFAULT_DIR))
    ap.add_argument("--seed", type=int, default=21)
    ap.add_argument("--report-only", action="store_true")
    a = ap.parse_args(argv)

    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    rows_path = out / "probe_rows.jsonl"

    if not a.report_only:
        site, conn, s, assign, tmp = build_world(a.seed)
        over = {"summary.max_tokens": a.max_tokens}
        if a.model:
            over["summary.gemini_model"] = a.model
        s = s.replace(over)
        gp = GeminiProvider(s)
        if not gp.key:
            print("GEMINI_API_KEY is not set (use the hidden-prompt recipe in the README).", file=sys.stderr)
            return 1
        eval_days = [(i, site.day_str(i)) for i in range(HISTORY_DAYS, site.days)]
        chosen = choose_days(eval_days, assign, a.per_condition, a.offset)
        done = {(r["variant"], r["day"]) for r in load_rows(rows_path) if r["drafted"]}
        fails = 0
        stopped = None
        for variant in a.variants:
            prov = gp if variant == "range" else FactsWithoutRange(gp)
            for item in chosen:
                if (variant, item[1]) in done:
                    continue
                r = run_writer(conn, s, [item], assign, prov, "raw", f"gemini_{variant}")[0]
                row = {"variant": variant, "day": r["day"], "condition": r["condition"], "has_gap": r["has_gap"], "drafted": r["drafted"],
                       "n_numbers": r["n_numbers"], "n_unsupported": r["n_unsupported"], "codes": r["codes"], "mentions_gap": r["mentions_gap"],
                       "number_only_ok": r["number_only_ok"], "error": r["error"], "model": r.get("model"),
                       "snapshot": SNAPSHOT, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
                with open(rows_path, "a") as f:
                    f.write(json.dumps(row) + "\n")
                print(f"{variant:8s} {r['day']} {r['condition']:14s} " + ("drafted codes=" + (";".join(r["codes"]) or "none") if r["drafted"] else "FAILED " + (r["error"] or "")[:110]))
                fails = 0 if r["drafted"] else fails + 1
                if not r["drafted"] and "DAILY quota" in (r["error"] or ""):
                    stopped = "the daily quota for this key and model is spent; nothing more can succeed today"
                elif fails >= a.stop_after:
                    stopped = f"{fails} calls failed in a row (last: {(r['error'] or '')[:120]})"
                if stopped:
                    break
                time.sleep(a.pause)
            if stopped:
                break
        if stopped:
            print("\nSTOPPED:", stopped, "\nEverything so far is saved; run the same command later and it continues where it stopped.")

    res = {"snapshot": SNAPSHOT, "variants": aggregate(load_rows(rows_path))}
    (out / "probe_summary.json").write_text(json.dumps(res, indent=2))
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
