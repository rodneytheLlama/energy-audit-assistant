#!/usr/bin/env python3
"""Prepare the blinded two-reader comparison: AI summary vs template summary.

    ANTHROPIC_API_KEY=... python eval/make_reader_sheet.py                # real model, 30 held-out days
    GEMINI_API_KEY=...    python eval/make_reader_sheet.py --provider gemini
    python eval/make_reader_sheet.py --allow-simulated --days 6          # dry run of the process only (key file says so)

Writes eval/results/reader_study/
    summaries_for_readers.md   the blinded pairs (A/B order random per day): give this to BOTH readers
    ratings_reader1.csv, ratings_reader2.csv    blank rating sheets: one per reader, filled in independently
    key.json                   which of A/B is the AI summary: keep from readers until both have finished
Protocol: docs/READER_STUDY.md.  Analyse with: python eval/analyse_ratings.py
"""
# HOW TO READ THIS FILE: step 1 of the human reader study. For each held-out day it makes two summaries (one by the AI, one by the
# plain template), shuffles which one is 'A' and which is 'B' so readers cannot tell, and writes: a reading pack for both
# readers, two blank rating sheets, and a secret key saying which was the AI. Nobody opens key.json until both readers finish.
from __future__ import annotations

import argparse
import csv
import json
import random
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from run_hallucination_eval import ROOT, SNAPSHOT, build_env, write_run_meta                      # noqa: E402

from energyaudit.summary import engine                                  # noqa: E402
from energyaudit.summary.providers import SimulatedProvider, TemplateProvider, make_provider  # noqa: E402

# Output folder for the study files.
OUT = ROOT / "eval" / "results" / "reader_study"


# Show both writers' summaries in exactly the same layout (headline, overview, flag notes, data line, actions) so only the wording differs.
def render(sm: dict) -> str:
    """Identical layout for both writers, so readers compare wording, not formatting."""
    lines = [f"**{sm['headline']}**", "", sm["overview"], ""]
    for n in sm["anomaly_notes"]:
        lines.append(f"- {n['note']}")
    lines += ["", f"Data: {sm['data_quality']}", ""]
    if sm["actions"]:
        lines += ["Worth checking:"] + [f"- {a}" for a in sm["actions"]]
    return "\n".join(lines)


# Command-line entry. Needs a real API key (a study of fake AI text would prove nothing); --allow-simulated exists only to rehearse the process.
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=30, help="how many of the held-out days (newest first)")
    ap.add_argument("--provider", choices=["auto", "claude", "gemini"], default="auto", help="which real model writes the AI summaries")
    ap.add_argument("--seed", type=int, default=2026)
    ap.add_argument("--allow-simulated", action="store_true", help="use the simulated writer when no API key (process rehearsal only)")
    a = ap.parse_args()
    simulated = False
    # The run folder is kept (database with both summaries per day and every draft, settings, run_meta.json) so each rating
    # can be traced back to the exact text and the checker's verdict. key.json records the run and the summary ids.
    run_id = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S") + "_reader"
    run_dir = ROOT / "eval" / "results" / "runs" / run_id
    run_dir.mkdir(parents=True)
    conn, s, days, info = build_env(run_dir)
    days = days[-a.days:]
    ai = make_provider(s, a.provider)           # a real writer has a .key; the template does not
    if not getattr(ai, "key", ""):
        if not a.allow_simulated:
            print("No ANTHROPIC_API_KEY or GEMINI_API_KEY. A reader study needs real AI summaries; use --allow-simulated only to rehearse the process.", file=sys.stderr)
            return 2
        ai, simulated = SimulatedProvider(error_rate=0.0), True
    # A seeded random generator so the A/B shuffle is repeatable but unpredictable to readers.
    rng = random.Random(a.seed)
    key: dict[str, dict] = {}
    blocks = ["# Daily summaries: which reads better?", "",
              "For each day you see two summaries, A and B, of the same building day, with the figures they describe.",
              "Rate each on the 1-5 scales in your own sheet, then say which you prefer. Do not discuss with the other reader until both sheets are done.", ""]
    for i, d in enumerate(days, 1):
        tmpl = engine.generate_summary(conn, s, d, "reader|template", provider=TemplateProvider(), store=True)
        ai_rec = engine.generate_summary(conn, s, d, "reader|ai", provider=ai, store=True)
        ai_is_a = rng.random() < 0.5
        pair = {"A": ai_rec["summary"] if ai_is_a else tmpl["summary"], "B": tmpl["summary"] if ai_is_a else ai_rec["summary"]}
        m = conn.execute("SELECT total_kwh, baseline_kwh, peak_kw, peak_time_local FROM daily_metrics WHERE day=? AND scope='__BUILDING__'", (d,)).fetchone()
        # A pair is 'usable' only if the AI draft passed verification on its own; if the guard swapped in the template, that day is not a fair AI-vs-template comparison and is excluded later.
        usable = ai_rec["provider"] != "template" and bool(ai_rec["verified"])
        key[d] = {"AI": "A" if ai_is_a else "B", "template": "B" if ai_is_a else "A", "ai_provider": ai_rec["provider"],
                  "ai_verified": bool(ai_rec["verified"]), "ai_fell_back_to_template": bool(ai_rec["fallback_used"]),
                  "ai_attempts": ai_rec["attempts"], "usable_pair": usable, "simulated": simulated,
                  "ai_summary_id": ai_rec["id"], "template_summary_id": tmpl["id"]}
        typical = f" (typical {m['baseline_kwh']:,.1f})" if m["baseline_kwh"] else ""
        blocks += [f"## Item {i}: {d}", "",
                   f"*Figures for this day: {m['total_kwh']:,.1f} kWh used{typical}; peak {m['peak_kw']:,.1f} kW at {m['peak_time_local']}.*", "",
                   "### Summary A", "", render(pair["A"]), "", "### Summary B", "", render(pair["B"]), ""]
    write_run_meta(run_dir, run_id, s, days, info, [] if simulated else [(ai.name.capitalize(), ai, getattr(ai, "model", ""))], a)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")      # fold the write-ahead log in: audit.db is then one self-contained file
    conn.close()
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "summaries_for_readers.md").write_text("\n".join(blocks))
    (OUT / "key.json").write_text(json.dumps({"seed": a.seed, "simulated_ai": simulated, "run_id": run_id, "snapshot": SNAPSHOT, "days": key}, indent=2))
    shutil.copytree(OUT, run_dir / "reader_study_files", dirs_exist_ok=True)
    # Rating-sheet columns: clarity and usefulness (1-5) for each of A and B, an overall preference, and a free comment.
    cols = ["day", "A_clarity", "A_usefulness", "B_clarity", "B_usefulness", "preferred", "comment"]
    for r in ("reader1", "reader2"):
        with (OUT / f"ratings_{r}.csv").open("w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(cols)
            for d in key:
                w.writerow([d, "", "", "", "", "", ""])
    print(f"Run kept in {run_dir}")
    print(f"Wrote {len(key)} blinded pairs to {OUT}" + ("  (SIMULATED AI: rehearsal only)" if simulated else ""))
    print("Scales: clarity 1-5 (1 = confusing, 5 = instantly clear); usefulness 1-5 (1 = nothing to act on, 5 = exactly what I need); preferred = A, B or tie.")
    unusable = [d for d, k in key.items() if not k["usable_pair"]]
    if unusable:
        print(f"Note: {len(unusable)} day(s) where the AI draft failed verification and the template was shown instead; they are excluded at analysis.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
