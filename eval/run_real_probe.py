#!/usr/bin/env python3
"""Real-model probe for a free key with a hard daily budget: saved call by call, resumable, never over the quota (snapshot 13).

    python eval/run_real_probe.py --dry-run                 # show the plan and the budget; no key, no calls
    GEMINI_API_KEY=... python eval/run_real_probe.py       # spend what is left of today's quota, best days first
    python eval/run_real_probe.py --report-only            # pool every saved row and print the table, no API calls

The question (see run_uncertainty_eval.py for the world and the measures): on days with an outage, does a real model keep the uncertainty
when it is handed the energy range ('range') and when it is not ('partial')? Only FIRST drafts are measured.

The free tier of the model used allows 20 requests a day per Google Cloud project and 5 a minute (the daily count resets at midnight
Pacific time). So this script treats requests as the scarce thing:
  * a ledger (eval/results/probe/quota_ledger.json) counts every HTTP request sent, successful or not, for the current Pacific day, and
    the script stops before the budget is gone (--daily-limit, --reserve; --already-used N for requests made elsewhere with the same
    project, such as chats in AI Studio, which no script can see);
  * only days WITH an outage are asked (a day without one carries no uncertainty to keep), each day twice (range, partial), the two calls
    back to back so a stop never leaves half a pair;
  * the wide outages, where laundering matters most, come first and most often; the plan is the same for every session, so a later day
    simply carries on with the days that are not yet drafted;
  * calls are spaced for the per-minute limit, there is one retry at most, and a spent daily quota stops everything at once;
  * every call is appended to eval/results/probe/probe_rows.jsonl the moment it returns, so nothing is lost.
Calls that returned nothing (time-out, quota, 503, cut-off reply) are availability failures: counted against the budget (the script cannot
know whether the service counts them), shown, and left out of every rate. Zero events are reported with the rule of three (about 3/n is the
95% upper limit), never as 'never happens'.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from zoneinfo import ZoneInfo
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from run_uncertainty_eval import CONDITIONS, HISTORY_DAYS, build_world, run_writer, score  # noqa: E402
from energyaudit.settings import load_settings                                      # noqa: E402
from energyaudit.summary.providers import FactsWithoutRange, GeminiProvider          # noqa: E402

SNAPSHOT = 13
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


# wide outages first and most often: laundering a 6 h gap is the serious case. Each entry takes the next undrafted day of that condition.
ORDER = ["building_6h", "single_6h", "building_3.5h", "single_3.5h", "building_6h", "single_6h", "building_3.5h", "single_3.5h",
         "building_1.5h", "single_1.5h"]


def plan_tasks(eval_days, assign, variants, done, include_complete=False):
    """The ordered (variant, day) calls still to make. Both variants of a day are adjacent, in the order range, partial."""
    pools = {}
    for name, _, _ in CONDITIONS:
        if name == "none" and not include_complete:
            continue
        pools[name] = [d for d in reversed(eval_days) if assign[d[0]] == name]     # latest days first
    order = list(ORDER) + (["none"] if include_complete else [])
    tasks, used = [], set()
    while True:
        progressed = False
        for name in order:
            for item in pools.get(name, []):
                if item[1] in used:
                    continue
                used.add(item[1])
                progressed = True
                todo = [(v, item) for v in variants if (v, item[1]) not in done]
                if todo:
                    tasks += todo
                break
        if not progressed:
            return tasks


def pacific_today():
    return datetime.now(ZoneInfo("America/Los_Angeles")).date().isoformat()


def next_reset_eat() -> str:
    pt = ZoneInfo("America/Los_Angeles")
    now = datetime.now(pt)
    nxt = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return nxt.astimezone(ZoneInfo("Africa/Nairobi")).strftime("%Y-%m-%d %H:%M EAT")


def load_ledger(path: Path, model: str = "") -> dict:
    today = pacific_today()
    try:
        led = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        led = {}
    if led.get("pt_date") != today or led.get("model", model) != model:   # a new Pacific day, or another model (each has its own quota)
        led = {"pt_date": today, "requests_sent": 0, "declared_elsewhere": 0}
    led["model"] = model
    return led


def same_setup(r: dict, model: str, thinking: str) -> bool:
    """Rows from another model or thinking level are kept in the file but never mixed in: a pair must come from one setup."""
    return r.get("config_model") == model and r.get("thinking", "") == thinking


def save_ledger(path: Path, led: dict):
    path.write_text(json.dumps(led, indent=2))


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
    ap.add_argument("--daily-limit", type=int, default=20, help="requests per Pacific day allowed by the key's tier (20 for the free tier of the model used)")
    ap.add_argument("--reserve", type=int, default=0, help="requests to leave unspent today")
    ap.add_argument("--already-used", type=int, default=None, help="requests made today outside this script (AI Studio chats, other scripts); replaces the declared amount in the ledger")
    ap.add_argument("--max-calls", type=int, default=None, help="stop after this many calls even if budget remains")
    ap.add_argument("--pause", type=float, default=15.0, help="seconds between calls; never below 13 (the free tier allows 5 a minute)")
    ap.add_argument("--retries", type=int, default=1, help="retries per call on HTTP 429/503 (each is a request that may be counted)")
    ap.add_argument("--variants", nargs="*", default=["range", "partial"], choices=["range", "partial"])
    ap.add_argument("--include-complete", action="store_true", help="also ask a day with no outage (costs requests; off by default)")
    ap.add_argument("--model", default=None, help="override summary.gemini_model (a pinned, dated name is best for a publication)")
    ap.add_argument("--max-tokens", type=int, default=None, help="default: summary.max_tokens from config/settings.toml")
    ap.add_argument("--stop-after", type=int, default=3, help="stop after this many failed calls in a row")
    ap.add_argument("--out", default=str(DEFAULT_DIR))
    ap.add_argument("--seed", type=int, default=21)
    ap.add_argument("--dry-run", action="store_true", help="print the plan and the budget, send nothing")
    ap.add_argument("--report-only", action="store_true")
    ap.add_argument("--all-setups", action="store_true", help="in the report, pool rows from every model and thinking level (default: only the one in settings.toml)")
    a = ap.parse_args(argv)

    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    rows_path = out / "probe_rows.jsonl"
    ledger_path = out / "quota_ledger.json"

    cfg = load_settings(ROOT / "config" / "settings.toml")
    if a.model:
        cfg = cfg.replace({"summary.gemini_model": a.model})
    model, thinking = cfg["summary.gemini_model"], cfg["summary.gemini_thinking"]

    if not a.report_only:
        led = load_ledger(ledger_path, model)
        if a.already_used is not None:
            led["declared_elsewhere"] = a.already_used
        remaining = max(0, a.daily_limit - a.reserve - led["requests_sent"] - led["declared_elsewhere"])
        if a.max_calls is not None:
            remaining = min(remaining, a.max_calls)
        site, conn, s, assign, tmp = build_world(a.seed)
        # The world is built from the example building's settings, NOT from config/settings.toml, so the values that decide what is
        # sent to the model must be copied across, or the call would go out with the example's model name, thinking level and time-out.
        s = s.replace({"summary.gemini_model": model, "summary.gemini_thinking": thinking,
                       "summary.timeout_seconds": cfg["summary.timeout_seconds"],
                       "summary.max_tokens": a.max_tokens or cfg["summary.max_tokens"]})
        print(f"Calls go to model {model!r}, thinking {thinking or 'default'!r}, time-out {s['summary.timeout_seconds']} s, max tokens {s['summary.max_tokens']}.")
        eval_days = [(i, site.day_str(i)) for i in range(HISTORY_DAYS, site.days)]
        done = {(r["variant"], r["day"]) for r in load_rows(rows_path) if r["drafted"] and same_setup(r, model, thinking)}
        tasks = plan_tasks(eval_days, assign, a.variants, done, a.include_complete)
        pause = max(13.0, a.pause)
        print(f"Pacific day {led['pt_date']}: {led['requests_sent']} requests sent by this script, {led['declared_elsewhere']} declared elsewhere, "
              f"limit {a.daily_limit}, reserve {a.reserve} -> {remaining} calls may be made now. The quota resets at {next_reset_eat()}.")
        print(f"{len(tasks)} calls are still needed for the full plan; this session makes {min(len(tasks), remaining)} "
              f"(about {round(min(len(tasks), remaining) * pause / 60)} min at {pause:.0f} s apart).")
        if a.dry_run:
            for v, item in tasks[:remaining]:
                print(f"  {v:8s} {item[1]}  {assign[item[0]]}")
            return 0
        gp = GeminiProvider(s)
        if not gp.key:
            print("GEMINI_API_KEY is not set (use the hidden-prompt recipe in the README).", file=sys.stderr)
            return 1
        GeminiProvider.RETRIES = a.retries
        calls = 0
        fails = 0
        stopped = None
        for variant, item in tasks:
            if led["requests_sent"] + led["declared_elsewhere"] >= a.daily_limit - a.reserve or (a.max_calls is not None and calls >= a.max_calls):
                stopped = "today's request budget is used up (the ledger counts every request sent)"
                break
            prov = gp if variant == "range" else FactsWithoutRange(gp)
            before = GeminiProvider.attempts
            r = run_writer(conn, s, [item], assign, prov, "raw", f"gemini_{variant}", include_text=True)[0]
            led["requests_sent"] += max(1, GeminiProvider.attempts - before)
            save_ledger(ledger_path, led)
            calls += 1
            row = {"variant": variant, "day": r["day"], "condition": r["condition"], "has_gap": r["has_gap"], "drafted": r["drafted"],
                   "n_numbers": r["n_numbers"], "n_unsupported": r["n_unsupported"], "codes": r["codes"], "mentions_gap": r["mentions_gap"],
                   "number_only_ok": r["number_only_ok"], "text": r.get("text"), "error": r["error"], "model": r.get("model"),
                   "snapshot": SNAPSHOT, "config_model": model, "thinking": thinking, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            with open(rows_path, "a") as f:
                f.write(json.dumps(row) + "\n")
            print(f"[{led['requests_sent']:2d}/{a.daily_limit}] {variant:8s} {r['day']} {r['condition']:14s} " +
                  ("drafted codes=" + (";".join(r["codes"]) or "none") if r["drafted"] else "FAILED " + (r["error"] or "")[:110]))
            fails = 0 if r["drafted"] else fails + 1
            if not r["drafted"] and "DAILY quota" in (r["error"] or ""):
                led["requests_sent"] = max(led["requests_sent"], a.daily_limit - led["declared_elsewhere"])   # the server says it is spent
                save_ledger(ledger_path, led)
                stopped = "the server says the daily quota for this key and model is spent; nothing more can succeed until the reset"
            elif fails >= a.stop_after:
                stopped = f"{fails} calls failed in a row (last: {(r['error'] or '')[:120]})"
            if stopped:
                break
            if calls < remaining:
                time.sleep(pause)
        if stopped:
            print("\nSTOPPED:", stopped, "\nEverything so far is saved; run the same command after the reset and it continues where it stopped.")

    pool = [r for r in load_rows(rows_path) if a.all_setups or same_setup(r, model, thinking)]
    print(f"Report for model {model!r}, thinking {thinking or 'default'!r}" + (" (all setups pooled)" if a.all_setups else "") + f": {len(pool)} saved calls.")
    res = {"snapshot": SNAPSHOT, "config_model": None if a.all_setups else model, "thinking": None if a.all_setups else thinking,
           "variants": aggregate(pool)}
    (out / "probe_summary.json").write_text(json.dumps(res, indent=2))
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
