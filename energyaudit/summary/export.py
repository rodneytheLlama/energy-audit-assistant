"""Turn the stored summaries and their drafts into flat CSV files, ready for a spreadsheet, R or a paper's appendix."""
# WHERE THIS FITS: the 'photocopier'. The database holds everything about each summary (the final text, every draft, every figure the
# checker looked at). This module flattens that into four tidy CSV files so findings can be tabulated and quoted without writing SQL.
# WHAT GOES IN, WHAT COMES OUT: in = one or more SQLite database files (the live app's, or an evaluation run's); out = four CSVs.
#   summaries.csv   one row per stored summary (the text that was finally used)
#   attempts.csv    one row per draft, including failed AI drafts and the template fallback
#   figures.csv     one row per number/time/date the checker examined, per draft: was it supported, and why not
#   conditions.csv  one row per (run, condition, mode): counts and rates, ready to paste into a results table
# 'condition' is the label the evaluation scripts put in created_by (e.g. "gemini", "template", "reader|ai"); for the live app it is
# the user name, so filter with --label when exporting a live database.
from __future__ import annotations

import csv
import json
import sqlite3
from pathlib import Path


def _rows(conn: sqlite3.Connection, sql: str, args=()) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, args)]


def _write(path: Path, header: list[str], rows: list[dict]) -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=header, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


S_COLS = ["run", "summary_id", "day", "condition", "mode", "provider", "model", "verified", "fallback_used", "attempts", "n_numbers", "n_unsupported",
          "input_tokens", "output_tokens", "created_at", "headline", "overview", "data_quality", "actions", "anomaly_notes", "summary_json"]
A_COLS = ["run", "summary_id", "day", "condition", "mode", "attempt", "role", "provider", "model", "prompt_sha", "ok", "n_numbers", "n_unsupported",
          "problems", "error", "input_tokens", "output_tokens", "latency_ms", "created_at", "summary_json"]
F_COLS = ["run", "summary_id", "day", "condition", "mode", "attempt", "role", "provider", "model", "field", "text", "kind", "supported", "reason"]
C_COLS = ["run", "condition", "mode", "summaries", "published", "fell_back_to_template", "first_draft_figures", "first_draft_unsupported",
          "first_draft_figure_rate_pct", "first_drafts_with_unsupported", "first_draft_pass_pct", "final_figures", "final_unsupported",
          "mean_attempts", "provider_errors", "mean_latency_ms", "input_tokens", "output_tokens"]


def export_db(db_path: str | Path, run: str, label_like: str | None = None, days: tuple[str, str] | None = None) -> dict[str, list[dict]]:
    """Read one database and return the four tables as lists of dicts. ``label_like`` filters created_by (SQL LIKE)."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    where, args = "1=1", []
    if label_like:
        where += " AND s.created_by LIKE ?"
        args.append(label_like)
    if days:
        where += " AND s.day BETWEEN ? AND ?"
        args += list(days)
    out: dict[str, list[dict]] = {"summaries": [], "attempts": [], "figures": [], "conditions": []}
    srows = _rows(conn, f"SELECT s.* FROM summaries s WHERE {where} ORDER BY s.day, s.id", args)
    for s in srows:
        sm = json.loads(s["summary_json"])
        ok_shape = "headline" in sm
        out["summaries"].append({
            "run": run, "summary_id": s["id"], "day": s["day"], "condition": s["created_by"], "mode": s["mode"], "provider": s["provider"], "model": s["model"],
            "verified": s["verified"], "fallback_used": s["fallback_used"], "attempts": s["attempts"], "n_numbers": s["n_numbers"],
            "n_unsupported": s["n_unsupported"], "input_tokens": s["input_tokens"], "output_tokens": s["output_tokens"], "created_at": s["created_at"],
            "headline": sm.get("headline", "") if ok_shape else "", "overview": sm.get("overview", "") if ok_shape else "",
            "data_quality": sm.get("data_quality", "") if ok_shape else "",
            "actions": " | ".join(sm.get("actions", [])) if ok_shape else "",
            "anomaly_notes": " | ".join(f"[{n.get('anomaly_id')}] {n.get('note')}" for n in sm.get("anomaly_notes", [])) if ok_shape else "",
            "summary_json": s["summary_json"]})
        for a in _rows(conn, "SELECT * FROM summary_attempts WHERE summary_id=? ORDER BY id", (s["id"],)):
            v = json.loads(a["verification_json"]) if a["verification_json"] else None
            base = {"run": run, "summary_id": s["id"], "day": s["day"], "condition": s["created_by"], "mode": s["mode"], "attempt": a["attempt"],
                    "role": a["role"], "provider": a["provider"], "model": a["model"]}
            out["attempts"].append({**base, "prompt_sha": a["prompt_sha"], "ok": a["ok"], "n_numbers": a["n_numbers"], "n_unsupported": a["n_unsupported"],
                                    "problems": " | ".join(v["problems"]) if v else "", "error": a["error"], "input_tokens": a["input_tokens"],
                                    "output_tokens": a["output_tokens"], "latency_ms": a["latency_ms"], "created_at": a["created_at"],
                                    "summary_json": a["summary_json"]})
            for n in (v["numbers"] if v else []):
                out["figures"].append({**base, "field": n["field"], "text": n["text"], "kind": n["kind"],
                                       "supported": int(bool(n["supported"])), "reason": n.get("detail", "")})
    conn.close()
    out["conditions"] = _conditions(out["summaries"], out["attempts"], run)
    return out


# Group by (condition, mode) and work out the headline numbers. 'First draft' = attempt 1: in guarded mode it is exactly what an
# unguarded user would have received, so the guarded runs also yield the raw hallucination rate. Final = what was actually published.
def _conditions(summaries: list[dict], attempts: list[dict], run: str) -> list[dict]:
    groups: dict[tuple, list[dict]] = {}
    for s in summaries:
        groups.setdefault((s["condition"], s["mode"]), []).append(s)
    rows = []
    for (cond, mode), ss in groups.items():
        ids = {s["summary_id"] for s in ss}
        at = [a for a in attempts if a["summary_id"] in ids and a["role"] == "draft"]
        first = [a for a in at if a["attempt"] == 1 and not a["error"]]
        fig1 = sum(a["n_numbers"] for a in first)
        bad1 = sum(a["n_unsupported"] for a in first)
        lat = [a["latency_ms"] for a in at if a["latency_ms"]]
        rows.append({
            "run": run, "condition": cond, "mode": mode, "summaries": len(ss), "published": sum(1 for s in ss if s["verified"]),
            "fell_back_to_template": sum(s["fallback_used"] for s in ss), "first_draft_figures": fig1, "first_draft_unsupported": bad1,
            "first_draft_figure_rate_pct": round(100 * bad1 / fig1, 2) if fig1 else "",
            "first_drafts_with_unsupported": sum(1 for a in first if a["n_unsupported"]),
            "first_draft_pass_pct": round(100 * sum(a["ok"] for a in first) / len(first), 1) if first else "",
            "final_figures": sum(s["n_numbers"] for s in ss), "final_unsupported": sum(s["n_unsupported"] for s in ss),
            "mean_attempts": round(sum(s["attempts"] for s in ss) / len(ss), 2), "provider_errors": sum(1 for a in at if a["error"]),
            "mean_latency_ms": round(sum(lat) / len(lat)) if lat else "",
            "input_tokens": sum(s["input_tokens"] or 0 for s in ss) or "", "output_tokens": sum(s["output_tokens"] or 0 for s in ss) or ""})
    return rows


def export_many(dbs: list[tuple[str, Path]], out_dir: str | Path, label_like: str | None = None, days: tuple[str, str] | None = None) -> dict[str, int]:
    """Export several databases (run name, path) into one set of four CSVs. Returns the row count of each file."""
    merged: dict[str, list[dict]] = {"summaries": [], "attempts": [], "figures": [], "conditions": []}
    for run, path in dbs:
        got = export_db(path, run, label_like, days)
        for k in merged:
            merged[k] += got[k]
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    for name, cols in (("summaries", S_COLS), ("attempts", A_COLS), ("figures", F_COLS), ("conditions", C_COLS)):
        _write(out / f"{name}.csv", cols, merged[name])
    return {k: len(v) for k, v in merged.items()}
