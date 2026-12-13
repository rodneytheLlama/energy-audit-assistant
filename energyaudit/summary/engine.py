"""Generate -> verify -> retry with feedback -> fall back -> store (the summary AND every draft behind it)."""
# WHERE THIS FITS: the head chef of the pipeline.  It asks the writer for a summary, has the verifier
# inspect it, sends it back with the inspector's notes if it fails, and as a last resort serves the safe
# form letter (template).  Whatever it ends up with is saved in the "summaries" table.
# WHAT GOES IN, WHAT COMES OUT: in = database, settings, a day, the user's name; out = a record dict
# (summary, verification result, how many attempts, whether the fallback was used) or None for an unknown day.
from __future__ import annotations

import json
import sqlite3
import time

from ..db import audit, now_iso
from ..settings import Settings
from .facts import build_facts
from .providers import ProviderError, TemplateProvider, make_provider, prompt_fingerprint
from .verify import Verification, feedback_text, verify_summary


# Job: the whole generate -> verify -> retry -> fall back -> store loop for one day.
# mode="raw" means one single unchecked attempt with no fallback; it exists so we can measure how often
# a writer gets numbers wrong (the evaluation), so such records are never shown as the real report.
def generate_summary(conn: sqlite3.Connection, settings: Settings, day: str, user: str, provider=None,
                     mode: str = "guarded", store: bool = True) -> dict | None:
    """Return the stored summary record (a dict).  ``mode='raw'`` makes one unchecked attempt (for evaluation)."""
    # ---- Step 1: build the fact sheet (stop if the day has no data) ----
    facts = build_facts(conn, settings, day)
    if facts is None:
        return None
    provider = provider or make_provider(settings)
    # ---- Step 2: ask the writer, check, and retry with feedback ----
    max_attempts = 1 if mode == "raw" else settings["summary.max_attempts"]
    feedback, last, last_v, attempts, errors = None, None, None, 0, []
    in_tok = out_tok = 0
    result = None
    # The attempt log: one entry per draft, kept even when the draft fails, so the whole history can be studied later.
    sha = prompt_fingerprint(settings) if provider.name in ("claude", "gemini") else None
    log: list[dict] = []
    # Each pass: writer drafts -> verifier inspects.  If it passes we stop; if not, the list of problems
    # becomes "feedback" for the next draft.  A provider error (e.g. network down) just uses up an attempt.
    for attempt in range(1, max_attempts + 1):
        attempts = attempt
        t0 = time.perf_counter()
        try:
            result = provider.generate(facts, settings, feedback, attempt)
        except ProviderError as e:
            errors.append(str(e))
            log.append({"attempt": attempt, "role": "draft", "provider": provider.name, "model": getattr(provider, "model", None), "prompt_sha": sha,
                        "ok": 0, "summary": None, "verification": None, "error": str(e), "input_tokens": None, "output_tokens": None,
                        "latency_ms": round(1000 * (time.perf_counter() - t0))})
            continue
        ms = round(1000 * (time.perf_counter() - t0))
        in_tok += result.input_tokens or 0
        out_tok += result.output_tokens or 0
        last = result.summary
        last_v = verify_summary(conn, settings, day, last)
        log.append({"attempt": attempt, "role": "draft", "provider": provider.name, "model": result.model, "prompt_sha": sha, "ok": int(last_v.ok),
                    "summary": last, "verification": last_v.to_dict(), "error": None, "input_tokens": result.input_tokens,
                    "output_tokens": result.output_tokens, "latency_ms": ms})
        if last_v.ok:
            break
        feedback = feedback_text(last_v)
    # ---- Step 3: still not verified?  Serve the form letter ----
    # The template writes from the fact sheet with fixed sentences, so it should pass; but we verify it too
    # and only use it if it passes.  The 'fallback' flag records that the AI's draft was not what was used.
    used_provider, fallback = provider.name, False
    verified = bool(last_v and last_v.ok)
    if not verified and mode != "raw" and settings["summary.fallback_to_template"] and provider.name != "template":
        tp = TemplateProvider()
        res = tp.generate(facts, settings)
        v2 = verify_summary(conn, settings, day, res.summary)
        log.append({"attempt": attempts + 1, "role": "fallback", "provider": "template", "model": None, "prompt_sha": None, "ok": int(v2.ok),
                    "summary": res.summary, "verification": v2.to_dict(), "error": None, "input_tokens": None, "output_tokens": None, "latency_ms": 0})
        if v2.ok:
            last, last_v, verified, fallback, used_provider = res.summary, v2, True, True, "template"
    # Nothing at all came back (e.g. no API key and no fallback): store an error note instead of crashing.
    if last is None:   # provider never answered and no fallback
        last = {"error": "; ".join(errors) or "no summary produced"}
        last_v = Verification(ok=False, problems=errors or ["no summary produced"])
    # ---- Step 4: build the record, keeping an audit trail ----
    # "simulated_slips" lists the deliberate mistakes the practice-dummy writer made (empty for real writers).
    vj = last_v.to_dict()
    if errors:
        vj["provider_errors"] = errors
    if getattr(result, "notes", None):
        vj["simulated_slips"] = result.notes
    rec = {"day": day, "created_at": now_iso(), "created_by": user, "provider": used_provider,
           "model": (result.model if result and not fallback else None), "mode": mode, "summary": last, "verification": vj,
           "verified": int(verified), "attempts": attempts, "fallback_used": int(fallback),
           "n_numbers": last_v.n_numbers, "n_unsupported": last_v.n_unsupported, "metrics_computed_at": facts["computed_at"],
           "input_tokens": in_tok or None, "output_tokens": out_tok or None, "attempt_log": log}
    # ---- Step 5: save it ----
    # 'with conn:' makes the insert one all-or-nothing transaction.  The question marks are placeholders
    # that keep values out of the SQL text (protects against SQL injection).
    if store:
        with conn:
            cur = conn.execute(
                """INSERT INTO summaries(day,created_at,created_by,provider,model,mode,summary_json,verification_json,verified,attempts,
                       fallback_used,n_numbers,n_unsupported,metrics_computed_at,input_tokens,output_tokens)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (day, rec["created_at"], user, used_provider, rec["model"], mode, json.dumps(last, ensure_ascii=False),
                 json.dumps(vj, ensure_ascii=False), rec["verified"], attempts, rec["fallback_used"], rec["n_numbers"],
                 rec["n_unsupported"], rec["metrics_computed_at"], rec["input_tokens"], rec["output_tokens"]))
            rec["id"] = cur.lastrowid
            # The draft history goes in the same transaction: either the summary and all its drafts are saved, or neither.
            for a in log:
                v = a["verification"]
                conn.execute(
                    """INSERT INTO summary_attempts(summary_id,attempt,role,provider,model,prompt_sha,ok,n_numbers,n_unsupported,summary_json,
                           verification_json,error,input_tokens,output_tokens,latency_ms,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (rec["id"], a["attempt"], a["role"], a["provider"], a["model"], a["prompt_sha"], a["ok"],
                     len(v["numbers"]) if v else 0, v["n_unsupported"] if v else 0,
                     json.dumps(a["summary"], ensure_ascii=False) if a["summary"] is not None else None,
                     json.dumps(v, ensure_ascii=False) if v else None, a["error"], a["input_tokens"], a["output_tokens"], a["latency_ms"], rec["created_at"]))
    return rec


# Job: fetch the newest guarded summary for a day (by default only a verified one) for display.
# Gotcha: "stale" is set when the day's figures were recomputed after the summary was written, so the
# page can warn that the text may describe old numbers.
def latest_summary(conn: sqlite3.Connection, day: str, verified_only: bool = True) -> dict | None:
    q = "SELECT * FROM summaries WHERE day=? AND mode='guarded'" + (" AND verified=1" if verified_only else "") + " ORDER BY id DESC LIMIT 1"
    r = conn.execute(q, (day,)).fetchone()
    if r is None:
        return None
    d = dict(r)
    d["summary"] = json.loads(d.pop("summary_json"))
    d["verification"] = json.loads(d.pop("verification_json"))
    d["attempt_rows"] = [dict(x) for x in conn.execute(
        "SELECT attempt, role, provider, model, ok, n_numbers, n_unsupported, error, latency_ms FROM summary_attempts WHERE summary_id=? ORDER BY id", (d["id"],))]
    d["stale"] = False
    cur = conn.execute("SELECT computed_at FROM daily_metrics WHERE day=? AND scope='__BUILDING__'", (day,)).fetchone()
    if cur and d["metrics_computed_at"] and cur["computed_at"] != d["metrics_computed_at"]:
        d["stale"] = True       # figures were recomputed after this summary was written
    return d
