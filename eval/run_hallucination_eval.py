#!/usr/bin/env python3
"""Hallucinated-number evaluation on the 30 held-out days.

    python eval/run_hallucination_eval.py                 # template + simulated writer (no key needed)
    ANTHROPIC_API_KEY=... python eval/run_hallucination_eval.py --claude     # adds the real model (costs API calls)
    GEMINI_API_KEY=...    python eval/run_hallucination_eval.py --gemini     # adds Gemini (free-tier keys are rate limited)
    python eval/run_hallucination_eval.py --gemini --days 1 --rates 0.2 --seeds 1  # small Gemini check

Definitions
  figure             any number, clock time, date, number word or ratio word in a summary's prose fields or key_figures
  unsupported figure a figure that does not match the database at the precision written (see docs/DESIGN.md, "Verification")
  hallucinated-number rate   unsupported figures / all figures   (and, separately, summaries with >=1 problem / summaries)
  raw     one unchecked attempt: what a user would get with no guard
  guarded the production loop: verify, retry with feedback (max_attempts), fall back to the template

The data is the University of Nairobi Towers sample. The 30 held-out days are the last 30 days of its readings; thresholds, prompts and the verifier were developed on earlier days only.
SIMULATED rows come from a stand-in writer with seeded, realistic mistakes. They test the guard, not any real model.
"""
# HOW TO READ THIS FILE: the 'exam'. It builds a throw-away copy of the system (120 days of sample data), then measures how often a
# summary contains a number the database does not support. It tests several writers, each with the guard OFF ('raw') and
# ON ('guarded'), and writes the results to eval/results/. The report is regenerated each run; never edit it by hand.
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# Project folder; added to the import path so the script can import the energyaudit package when run from anywhere.
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from energyaudit import bills as billing, meterreg, sampledata_uon     # noqa: E402
from energyaudit.analysis import analyse_all                           # noqa: E402
from energyaudit.db import Ctx                                         # noqa: E402
from energyaudit.ingest import import_csv                              # noqa: E402
from energyaudit.summary import engine                                 # noqa: E402
from energyaudit.summary.facts import build_facts                      # noqa: E402
from energyaudit.summary.providers import ClaudeProvider, GeminiProvider, SimulatedProvider, TemplateProvider  # noqa: E402
from energyaudit.summary.verify import verify_summary                  # noqa: E402

# Where the JSON results and the markdown report are written.
OUT = ROOT / "eval" / "results"

# Which project snapshot produced the run; recorded in run_meta.json so a result can be tied to the code that made it.
SNAPSHOT = 12


# Build the evaluation world inside the run folder: the settings the application ships with (config/settings.toml), the University of
# Nairobi Towers sample (30 meters, KPLC bills, 60 days of half-hourly readings, planted faults), imported exactly as `demo` does it.
# The held-out days are the LAST 30 days of readings; thresholds, prompts and the verifier were developed without looking at them.
def select_held_out_days(all_days: list[str], count: int, skip_last: int = 0) -> list[str]:
    if not 1 <= count <= 30:
        raise ValueError("count must be between 1 and 30")
    if len(all_days) < count:
        raise ValueError(f"only {len(all_days)} days are available; need {count}")
    if skip_last:
        if len(all_days) < count + skip_last:
            raise ValueError(f"only {len(all_days)} days are available; need {count + skip_last}")
        return all_days[len(all_days) - skip_last - count: len(all_days) - skip_last]
    return all_days[-count:]


def build_env(tmp: Path, day_count: int = 30, skip_last: int = 0):
    cfg_dir = tmp / "config"
    cfg_dir.mkdir()
    shutil.copyfile(ROOT / "config" / "settings.toml", cfg_dir / "settings.toml")
    data = tmp / "data"
    info = sampledata_uon.generate(data)
    ctx = Ctx.load(cfg_dir / "settings.toml")
    conn = ctx.connect()
    s = ctx.settings(conn)
    n, errs = meterreg.import_meter_list(conn, s, (data / info["register"]).read_bytes())
    assert n == info["meters"] and not errs, errs
    for f in info["bill_files"]:
        billing.import_bills(conn, s, (data / f).read_bytes(), f, "eval")
    for f in info["meter_files"]:
        import_csv(conn, s, (data / f).read_bytes(), f, "eval")
    analyse_all(conn, s)
    all_days = [r["day"] for r in conn.execute("SELECT day FROM daily_metrics WHERE scope='__BUILDING__' ORDER BY day")]
    days = select_held_out_days(all_days, day_count, skip_last)
    info["held_out_from"] = days[0]
    return conn, s, days, info


# Ask one writer for a summary of every held-out day and tally the scores: figures counted, unsupported figures, the rate,
# summaries published, attempts needed, fallbacks to the template. Every summary and every draft is saved in the run's database
# (created_by = label names the condition), so the run can be re-examined and exported later.
def measure(conn, s, days, provider, mode, label, pause=0.0):
    rows = []
    for d in days:
        rec = engine.generate_summary(conn, s, d, label, provider=provider, mode=mode, store=True)
        rows.append(rec)
        if pause and provider.name in ("claude", "gemini"):
            time.sleep(pause)
    n_fig = sum(r["n_numbers"] for r in rows)
    n_bad = sum(r["n_unsupported"] for r in rows)
    published = [r for r in rows if r["verified"]]
    return {
        "summaries": len(rows), "figures": n_fig, "unsupported_figures": n_bad,
        "figure_rate_pct": round(100 * n_bad / n_fig, 2) if n_fig else None,
        "summaries_with_unsupported_figure": sum(1 for r in rows if r["n_unsupported"]),
        "summaries_failing_any_check": sum(1 for r in rows if not r["verification"]["ok"]),
        "published": len(published), "published_with_unsupported_figure": sum(1 for r in published if r["n_unsupported"]),
        "mean_attempts": round(sum(r["attempts"] for r in rows) / len(rows), 2),
        "fallback_to_template": sum(r["fallback_used"] for r in rows),
    }


def per_slip_detection(conn, s, days):
    """Inject one kind of slip at a time and see whether the verifier notices.  Applicable = the slip changed the text."""
    out = {}
    for kind in SimulatedProvider.KINDS:
        applicable = caught = 0
        for d in days:
            facts = build_facts(conn, s, d)
            clean = SimulatedProvider(error_rate=0).generate(facts, s).summary
            slipped = SimulatedProvider(error_rate=0, force=(kind,)).generate(facts, s).summary
            if json.dumps(clean, sort_keys=True) == json.dumps(slipped, sort_keys=True):
                continue
            applicable += 1
            caught += 0 if verify_summary(conn, s, d, slipped).ok else 1
        out[kind] = {"applicable_days": applicable, "caught": caught, "detection_pct": round(100 * caught / applicable, 1) if applicable else None}
    return out


# Command-line entry: choose conditions, run them, save results. Template = the control; simulated writer at several error
# rates and seeds (pooled); optionally the real Claude (costs API calls).
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--claude", action="store_true", help="include the real Claude writer (needs ANTHROPIC_API_KEY)")
    ap.add_argument("--gemini", action="store_true", help="include the Gemini writer (needs GEMINI_API_KEY)")
    ap.add_argument("--pause", type=float, default=0.0, help="seconds to wait after each real-model call (free API keys are rate limited)")
    ap.add_argument("--days", type=int, choices=range(1, 31), default=30,
                    help="number of latest held-out days to evaluate (1-30; fewer days make fewer real-model calls)")
    ap.add_argument("--skip-last", type=int, default=0,
                    help="leave out the newest N held-out days (use 3 to avoid the days already seen in the first Gemini test)")
    ap.add_argument("--rates", default="0.2,0.35,0.6", help="simulated writer error rates")
    ap.add_argument("--seeds", type=int, default=5, help="seeds per simulated rate (results are pooled)")
    a = ap.parse_args()
    # Fail before creating anything if a requested model has no key.
    for flag, ok, var in ((a.claude, ClaudeProvider.available(), "ANTHROPIC_API_KEY"), (a.gemini, GeminiProvider.available(), "GEMINI_API_KEY")):
        if flag and not ok:
            print(f"{var} is not set; cannot run that condition.", file=sys.stderr)
            return 2
    OUT.mkdir(parents=True, exist_ok=True)
    # Each run keeps its own folder (settings, generated CSVs, the SQLite database with every summary and draft, run_meta.json).
    # Nothing is deleted afterwards: the database is the raw evidence behind the report.
    run_id = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S") + "_hallucination"
    run_dir = OUT / "runs" / run_id
    run_dir.mkdir(parents=True)
    conn, s, days, info = build_env(run_dir, a.days, a.skip_last)
    assert len(days) == a.days, len(days)
    res = {"held_out_days": days, "period": [days[0], days[-1]], "conditions": {}}
    res["conditions"]["template (control)"] = {"kind": "real", "raw": measure(conn, s, days, TemplateProvider(), "raw", "template")}
    for rate in [float(x) for x in a.rates.split(",")]:
        pooled_raw, pooled_g = [], []
        for seed in range(a.seeds):
            sim = SimulatedProvider(error_rate=rate, seed=seed)
            lab = f"simulated|rate={rate}|seed={seed}"
            pooled_raw.append(measure(conn, s, days, sim, "raw", lab))
            pooled_g.append(measure(conn, s, days, sim, "guarded", lab))

        # Add up the results from the several random seeds into one combined row.
        def pool(ms):
            out = {k: sum(m[k] for m in ms) for k in ("summaries", "figures", "unsupported_figures", "summaries_with_unsupported_figure",
                                                      "summaries_failing_any_check", "published", "published_with_unsupported_figure", "fallback_to_template")}
            out["figure_rate_pct"] = round(100 * out["unsupported_figures"] / out["figures"], 2) if out["figures"] else None
            out["mean_attempts"] = round(sum(m["mean_attempts"] for m in ms) / len(ms), 2)
            return out
        res["conditions"][f"SIMULATED writer, error rate {rate}"] = {"kind": "simulated", "seeds": a.seeds, "raw": pool(pooled_raw), "guarded": pool(pooled_g)}
    res["per_slip_detection (SIMULATED slips, one kind at a time)"] = per_slip_detection(conn, s, days)
    real = []
    if a.claude:
        real.append(("Claude", ClaudeProvider(s), s["summary.model"]))
    if a.gemini:
        real.append(("Gemini", GeminiProvider(s), s["summary.gemini_model"]))
    for label, prov, model in real:
        res["conditions"][f"{label} ({model})"] = {"kind": "real", "raw": measure(conn, s, days, prov, "raw", label.lower(), a.pause),
                                                    "guarded": measure(conn, s, days, prov, "guarded", label.lower(), a.pause)}
    if not real:
        res["conditions"]["Real model"] = {"kind": "not run", "note": "no --claude/--gemini given: the real-model figure has NOT been measured"}
    write_run_meta(run_dir, run_id, s, days, info, real, a)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")      # fold the write-ahead log in: audit.db is then one self-contained file
    conn.close()
    (OUT / "hallucination_results.json").write_text(json.dumps(res, indent=2))
    (run_dir / "hallucination_results.json").write_text(json.dumps(res, indent=2))
    write_report(res)
    shutil.copyfile(OUT / "hallucination_report.md", run_dir / "hallucination_report.md")
    # Flat CSVs for this run (summaries, every draft, every checked figure, per-condition rates); see eval/export_log.py to merge runs.
    from energyaudit.summary.export import export_many
    counts = export_many([(run_id, run_dir / "instance" / "audit.db")], run_dir / "export")
    print(f"Run kept in {run_dir}\nCSV export: " + ", ".join(f"{k} {n} rows" for k, n in counts.items()), file=sys.stderr)
    print((OUT / "hallucination_report.md").read_text())
    return 0


# Everything needed to say later exactly what was run: code version, which models, the prompt fingerprint, the settings that matter, the held-out days.
def write_run_meta(run_dir: Path, run_id: str, s, days, info, real, args) -> None:
    import energyaudit
    from energyaudit.summary.providers import prompt_fingerprint
    meta = {"run_id": run_id, "script": "run_hallucination_eval.py", "started_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "snapshot": SNAPSHOT, "energyaudit_version": energyaudit.__version__, "python": sys.version.split()[0],
            "held_out_days": [days[0], days[-1], len(days)], "real_models": [{"writer": n, "model": m} for n, _, m in real],
            "prompt_sha": prompt_fingerprint(s), "max_attempts": s["summary.max_attempts"], "fallback_to_template": s["summary.fallback_to_template"],
            "style_notes": s["summary.style_notes"], "max_tokens": s["summary.max_tokens"], "args": vars(args)}
    (run_dir / "run_meta.json").write_text(json.dumps(meta, indent=2))


# Turn the results into a readable markdown table plus plain notes on how to read it, including honest limits
# (the simulated rows test the guard, not a real model; the Claude row says 'not measured' if no key was given).
def write_report(res: dict) -> None:
    day_count = len(res["held_out_days"])
    L = [f"# Hallucinated-number evaluation ({day_count} held-out days)", "",
         f"Held-out period: {res['period'][0]} to {res['period'][1]} ({day_count} days). Generated by `eval/run_hallucination_eval.py`; do not edit by hand.", "",
         "A *figure* is any number, time, date, number word or ratio word in a summary. It is *unsupported* when it does not match the database at the precision written.", "",
         "| Condition | Mode | Summaries | Figures | Unsupported figures | Figure rate | Summaries with a bad figure | Summaries failing any check | Published with a bad figure |",
         "|---|---|---|---|---|---|---|---|---|"]
    for name, c in res["conditions"].items():
        if c["kind"] == "not run":
            L.append(f"| {name} | – | – | – | – | **not measured** | – | – | – |")
            continue
        for mode in ("raw", "guarded"):
            if mode in c:
                m = c[mode]
                tag = " (SIMULATED)" if c["kind"] == "simulated" else ""
                pub = m["published_with_unsupported_figure"] if mode == "guarded" else "n/a (nothing is blocked)"
                L.append(f"| {name}{tag} | {mode} | {m['summaries']} | {m['figures']} | {m['unsupported_figures']} | {m['figure_rate_pct']}% | "
                         f"{m['summaries_with_unsupported_figure']} | {m['summaries_failing_any_check']} | {pub} |")
    L += ["", "## Does the verifier catch each kind of slip? (SIMULATED slips, one at a time)", "",
          "| Slip | Days it applied to | Caught | Detection |", "|---|---|---|---|"]
    for k, v in res["per_slip_detection (SIMULATED slips, one kind at a time)"].items():
        L.append(f"| {k.replace('_', ' ')} | {v['applicable_days']} | {v['caught']} | {v['detection_pct']}% |" if v["applicable_days"] else f"| {k.replace('_', ' ')} | 0 | – | not applicable on these days |")
    L += ["", "## How to read this", "",
          "- **Template (control)** is deterministic and copies figures from the database, so 0 unsupported figures is expected; it shows the verifier does not raise false alarms on correct text.",
          "- **SIMULATED** rows come from a stand-in writer that makes seeded, realistic mistakes (drifted figures, derived percentages, invented savings, swapped values, wrong status, ghost flags, false 'no gaps', flipped direction). They measure the *guard*, not any real model. Real-model behaviour must be measured with `--claude` or `--gemini`.",
          "- **Swap** (a valid database figure placed in the wrong sentence, e.g. today's peak given as the typical peak) is a known blind spot of a number-provenance check: both numbers are real. It is partly covered by the direction check and by rendering the figures table from the database rather than from the model; see docs/DESIGN.md.",
          "- **Regression result, not independent validation.** The verifier and the simulated writer were built by the same author, and the detection rates above were measured while tuning the verifier. Treat them as regression evidence that known slip types are caught, not as a guarantee against unknown ones.",
          "- **What the guard does not check:** qualitative or causal claims (e.g. 'caused by the chiller'), and a swap inside a sentence that legitimately mentions both today's and the typical figure. Human review remains necessary for those.",
          "- Real-model rows: " + ("measured." if any(k.startswith(("Claude (", "Gemini (")) for k in res["conditions"]) else "**not measured in this run** (no API key was available).")]
    (OUT / "hallucination_report.md").write_text("\n".join(L) + "\n")


if __name__ == "__main__":
    raise SystemExit(main())
