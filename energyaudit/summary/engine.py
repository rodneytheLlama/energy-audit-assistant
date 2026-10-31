"""Generate -> verify -> retry with feedback -> fall back -> store."""
from __future__ import annotations

import json
import sqlite3

from ..db import audit, now_iso
from ..settings import Settings
from .facts import build_facts
from .providers import ProviderError, TemplateProvider, make_provider
from .verify import Verification, feedback_text, verify_summary


def generate_summary(conn: sqlite3.Connection, settings: Settings, day: str, user: str, provider=None,
                     mode: str = "guarded", store: bool = True) -> dict | None:
    """Return the stored summary record (a dict).  ``mode='raw'`` makes one unchecked attempt (for evaluation)."""
    facts = build_facts(conn, settings, day)
    if facts is None:
        return None
    provider = provider or make_provider(settings)
    max_attempts = 1 if mode == "raw" else settings["summary.max_attempts"]
    feedback, last, last_v, attempts, errors = None, None, None, 0, []
    in_tok = out_tok = 0
    result = None
    for attempt in range(1, max_attempts + 1):
        attempts = attempt
        try:
            result = provider.generate(facts, settings, feedback, attempt)
        except ProviderError as e:
            errors.append(str(e))
            continue
        in_tok += result.input_tokens or 0
        out_tok += result.output_tokens or 0
        last = result.summary
        last_v = verify_summary(conn, settings, day, last)
        if last_v.ok:
            break
        feedback = feedback_text(last_v)
    used_provider, fallback = provider.name, False
    verified = bool(last_v and last_v.ok)
    if not verified and mode != "raw" and settings["summary.fallback_to_template"] and provider.name != "template":
        tp = TemplateProvider()
        res = tp.generate(facts, settings)
        v2 = verify_summary(conn, settings, day, res.summary)
        if v2.ok:
            last, last_v, verified, fallback, used_provider = res.summary, v2, True, True, "template"
    if last is None:   # provider never answered and no fallback
        last = {"error": "; ".join(errors) or "no summary produced"}
        last_v = Verification(ok=False, problems=errors or ["no summary produced"])
    vj = last_v.to_dict()
    if errors:
        vj["provider_errors"] = errors
    if getattr(result, "notes", None):
        vj["simulated_slips"] = result.notes
    rec = {"day": day, "created_at": now_iso(), "created_by": user, "provider": used_provider,
           "model": (result.model if result and not fallback else None), "mode": mode, "summary": last, "verification": vj,
           "verified": int(verified), "attempts": attempts, "fallback_used": int(fallback),
           "n_numbers": last_v.n_numbers, "n_unsupported": last_v.n_unsupported, "metrics_computed_at": facts["computed_at"],
           "input_tokens": in_tok or None, "output_tokens": out_tok or None}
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
    return rec


def latest_summary(conn: sqlite3.Connection, day: str, verified_only: bool = True) -> dict | None:
    q = "SELECT * FROM summaries WHERE day=? AND mode='guarded'" + (" AND verified=1" if verified_only else "") + " ORDER BY id DESC LIMIT 1"
    r = conn.execute(q, (day,)).fetchone()
    if r is None:
        return None
    d = dict(r)
    d["summary"] = json.loads(d.pop("summary_json"))
    d["verification"] = json.loads(d.pop("verification_json"))
    d["stale"] = False
    cur = conn.execute("SELECT computed_at FROM daily_metrics WHERE day=? AND scope='__BUILDING__'", (day,)).fetchone()
    if cur and d["metrics_computed_at"] and cur["computed_at"] != d["metrics_computed_at"]:
        d["stale"] = True       # figures were recomputed after this summary was written
    return d
