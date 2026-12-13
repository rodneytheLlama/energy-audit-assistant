#!/usr/bin/env python3
"""Merge every saved evaluation run (and optionally the live app database) into one set of CSV files for the write-up.

    python eval/export_log.py                       # all runs in eval/results/runs/  ->  eval/results/export/
    python eval/export_log.py --run 20261213-101500_hallucination
    python eval/export_log.py --app-db instance/audit.db --label '%'     # also include the live app's summaries

Output (eval/results/export/): summaries.csv, attempts.csv, figures.csv, conditions.csv. Column meanings: energyaudit/summary/export.py.
"""
# HOW TO READ THIS FILE: a thin wrapper. It finds the saved run folders and hands their databases to the exporter.
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from energyaudit.summary.export import export_many  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", action="append", help="only this run folder name (repeatable); default: all")
    ap.add_argument("--app-db", help="also export this live application database (run name 'app')")
    ap.add_argument("--label", help="with --app-db: only summaries whose created_by matches this SQL LIKE pattern")
    ap.add_argument("--out", default=str(ROOT / "eval" / "results" / "export"))
    a = ap.parse_args()
    runs = ROOT / "eval" / "results" / "runs"
    dbs = [(d.name, d / "instance" / "audit.db") for d in sorted(runs.glob("*")) if (d / "instance" / "audit.db").exists() and (not a.run or d.name in a.run)]
    if a.app_db:
        dbs.append(("app", Path(a.app_db)))
    if not dbs:
        print("No saved runs found. Run eval/run_hallucination_eval.py or eval/make_reader_sheet.py first.", file=sys.stderr)
        return 2
    counts = export_many(dbs, a.out, label_like=a.label if a.app_db and not a.run else None)
    print(f"{len(dbs)} database(s) -> {a.out}: " + ", ".join(f"{k}.csv ({n} rows)" for k, n in counts.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
