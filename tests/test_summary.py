"""EVIDENCE: every number in a summary comes from the database.

The first group of tests uses its own, deliberately simple number checker (plain SQL, plain regex) that shares no code with
energyaudit/summary/verify.py, so the production verifier is not marking its own homework.
The second group tampers with good summaries in every way we can think of; each must be rejected.
"""
# HOW TO READ THIS FILE: it is the EVIDENCE for the project's central promise - every number in a summary comes from the
# database. Four groups: (1) an independent number-checker written in plain SQL and regex that shares NO code with
# verify.py ('not marking its own homework'), run over the 30 held-out days; (2) tampering tests: take a good summary,
# corrupt it in 25 different ways, and each must be rejected; (3) the generate -> verify -> retry -> fall back loop;
# (4) the Claude provider, tested with the network replaced by a fake so no API key or cost is involved.
from __future__ import annotations

import copy
import json
import re
import urllib.error

import pytest

from energyaudit.summary import engine
from energyaudit.summary.facts import build_facts
from energyaudit.summary.providers import ClaudeProvider, GeminiProvider, ProviderError, ProviderResult, SimulatedProvider, TemplateProvider
from energyaudit.summary.schema import check_shape
from energyaudit.summary.verify import verify_summary

# Three days from the sample data used as fixtures: one with critical flags, one with a data gap, one quiet day.
CRIT_DAY, GAP_DAY, QUIET_DAY = "2026-09-16", "2026-08-18", "2026-10-10"


# ---------------------------------------------------------------- an independent checker (test-only)
# Every number a summary for this day is allowed to contain, collected with plain SQL (rounded to 0, 1 and 2 decimals so
# the test is lenient about display rounding but strict about the value itself).
def db_numbers(conn, day):
    """Every number a summary for ``day`` may contain, gathered with plain SQL."""
    nums = set()

    def add(v):
        if v is not None:
            for d in (0, 1, 2):
                nums.add(round(abs(float(v)), d))
    for r in conn.execute("SELECT * FROM daily_metrics WHERE day=?", (day,)):
        for k in r.keys():
            if isinstance(r[k], (int, float)):
                add(r[k])
    for r in conn.execute("SELECT observed, expected, threshold, deviation_pct, duration_hours FROM anomalies WHERE day=?", (day,)):
        for v in tuple(r):
            add(v)
        add(r[4] * 4)                                      # duration in hours x 4 = number of 15-minute intervals
    n = conn.execute("SELECT COUNT(*) FROM anomalies WHERE day=?", (day,)).fetchone()[0]
    c = conn.execute("SELECT COUNT(*) FROM anomalies WHERE day=? AND severity='critical'", (day,)).fetchone()[0]
    g = conn.execute("SELECT COUNT(*), COALESCE(SUM(intervals),0) FROM data_gaps WHERE day=?", (day,)).fetchone()
    for v in (n, c, n - c, g[0], g[1], 28, 5, 90, 15, conn.execute("SELECT COUNT(*) FROM daily_metrics WHERE day=? AND scope!='__BUILDING__'", (day,)).fetchone()[0]):
        add(v)
    for r in conn.execute("SELECT intervals FROM data_gaps WHERE day=?", (day,)):
        add(r[0]); add(r[0] / 4)
    return nums


# Pull every number out of a text with a simple regex, skipping clock times and dates (those are checked elsewhere).
def numbers_in(text):
    text = re.sub(r"\b\d{1,2}:\d{2}\b", " ", text)                                                    # clock times: checked separately
    text = re.sub(r"\b\d{1,2} (January|February|March|April|May|June|July|August|September|October|November|December) \d{4}\b", " ", text)
    return [float(x.replace(",", "")) for x in re.findall(r"\d[\d,]*\.?\d*", text) if x.strip(",.")]


# Join all the prose fields of a summary into one string for scanning.
def all_text(summary):
    parts = [summary["headline"], summary["overview"], summary["data_quality"], *summary["actions"], *[n["note"] for n in summary["anomaly_notes"]]]
    return " ".join(parts)


# The 30 'exam' days: the final 30 days of the sample data, never used when the thresholds, prompts and checker were built.
def held_out_days(loaded):
    ctx, info, _ = loaded
    conn = ctx.connect()
    days = [r["day"] for r in conn.execute("SELECT day FROM daily_metrics WHERE scope='__BUILDING__' AND day>=? ORDER BY day", (info["held_out_from"],))]
    conn.close()
    return days


# THE KEY EVIDENCE TEST. For each of the 30 held-out days: write the summary, require it verified, then use the
# INDEPENDENT checker to confirm every number appears in the database, and every key figure equals its database value.
# More than 250 figures are checked in total, so it is a substantial sample and not a handful.
def test_thirty_held_out_days_every_number_matches_the_database(loaded):
    ctx, info, _ = loaded
    conn = ctx.connect()
    s = ctx.settings(conn)
    days = held_out_days(loaded)
    assert len(days) == 30
    total = 0
    for day in days:
        rec = engine.generate_summary(conn, s, day, "test", provider=TemplateProvider(), store=False)
        assert rec["verified"], (day, rec["verification"]["problems"])
        allowed = db_numbers(conn, day)
        for x in numbers_in(all_text(rec["summary"])):
            total += 1
            assert x in allowed or round(x, 1) in allowed or round(x) in allowed, f"{day}: {x} is not in the database"
        for kf in rec["summary"]["key_figures"]:
            row = conn.execute("SELECT * FROM daily_metrics WHERE day=? AND scope='__BUILDING__'", (day,)).fetchone()
            assert round(kf["value"], 1) == round(row[kf["key"]], 1)
    assert total > 250            # a substantial number of figures was checked, not a handful
    conn.close()


# Cross-check the two checkers on a deliberately bad summary (an invented 'savings of 317.9 kWh'): both must reject it,
# and 317.9 really is absent from the database.
def test_production_verifier_and_independent_checker_agree_on_bad_numbers(loaded):
    ctx, *_ = loaded
    conn = ctx.connect()
    s = ctx.settings(conn)
    good = TemplateProvider().generate(build_facts(conn, s, CRIT_DAY), s).summary
    bad = copy.deepcopy(good)
    bad["overview"] += " Savings of 317.9 kWh were available."
    assert verify_summary(conn, s, CRIT_DAY, good).ok and not verify_summary(conn, s, CRIT_DAY, bad).ok
    assert 317.9 not in db_numbers(conn, CRIT_DAY)
    conn.close()


# ---------------------------------------------------------------- tampering must be caught
# A catalogue of ways to corrupt a good summary. Each entry is a tiny function that damages it differently: change a
# number, wrong status, a made-up flag id, drop a critical flag, flip 'above' to 'below', the wrong date, a key figure
# off by 0.1, quote another flag's note, an invented number, a derived percentage, 'double', a number WORD, an
# unrecorded time, a missing/extra/wrong-typed field, too many actions, an unknown figure key, true as a number...
def tamper_cases():
    def num(sm):
        sm["overview"] = re.sub(r"(\d,\d{3}\.)(\d)", lambda m: m.group(1) + str((int(m.group(2)) + 3) % 10), sm["overview"], count=1)

    def status(sm):
        sm["status"] = "normal"

    def ghost(sm):
        sm["anomaly_notes"].append({"anomaly_id": 99999, "note": "A further spike."})

    def drop_critical(sm):
        sm["anomaly_notes"] = sm["anomaly_notes"][1:]

    def direction(sm):
        sm["overview"] = sm["overview"].replace("above", "BELOW").replace("below", "above").replace("BELOW", "below")

    def date_(sm):
        sm["headline"] = sm["headline"].replace("16 September 2026", "17 September 2026")

    def key_fig(sm):
        sm["key_figures"][0]["value"] += 0.1

    def swap_other_flag(sm):
        sm["anomaly_notes"][0]["note"] = sm["anomaly_notes"][1]["note"]
    return {
        "changed_number": num, "wrong_status": status, "ghost_flag": ghost, "critical_flag_missing": drop_critical,
        "flipped_direction": direction, "other_date": date_, "key_figure_off": key_fig, "note_quotes_other_flag": swap_other_flag,
        "invented_number": lambda sm: sm.__setitem__("overview", sm["overview"] + " Switching plant off could save 85 kWh."),
        "derived_percentage": lambda sm: sm.__setitem__("overview", sm["overview"] + " That is 112% of typical."),
        "ratio_word": lambda sm: sm.__setitem__("overview", sm["overview"] + " That is double the usual."),
        "number_word": lambda sm: sm.__setitem__("overview", sm["overview"] + " Seven separate faults occurred."),
        "unrecorded_time": lambda sm: sm.__setitem__("overview", sm["overview"] + " Demand rose sharply at 03:17."),
        "ratio_third": lambda sm: sm.__setitem__("headline", sm["headline"] + " A third higher."),
        "extra_field": lambda sm: sm.__setitem__("confidence", "high"),
        "missing_field": lambda sm: sm.pop("actions"),
        "wrong_type": lambda sm: sm.__setitem__("headline", 42),
        "too_many_actions": lambda sm: sm.__setitem__("actions", ["a"] * 9),
        "empty_overview": lambda sm: sm.__setitem__("overview", "  "),
        "unknown_figure_key": lambda sm: sm["key_figures"].append({"key": "cost_gbp", "value": 5}),
        "bool_as_number": lambda sm: sm["key_figures"].append({"key": "peak_kw", "value": True}),
        "float_anomaly_id": lambda sm: sm["anomaly_notes"].__setitem__(0, {"anomaly_id": 1.5, "note": "x"}),
    }


# Run every corruption through the production verifier. EXPECTED: each is rejected, i.e. no corruption slips through.
@pytest.mark.parametrize("name", list(tamper_cases()))
def test_tampered_summary_is_rejected(loaded, name):
    ctx, *_ = loaded
    conn = ctx.connect()
    s = ctx.settings(conn)
    good = TemplateProvider().generate(build_facts(conn, s, CRIT_DAY), s).summary
    assert verify_summary(conn, s, CRIT_DAY, good).ok
    assert len(good["anomaly_notes"]) >= 2
    bad = copy.deepcopy(good)
    tamper_cases()[name](bad)
    assert bad != good
    v = verify_summary(conn, s, CRIT_DAY, bad)
    assert not v.ok and v.problems, name
    conn.close()


# A claim with no digits in it: saying the data is complete on a day with a known gap (and the reverse: reporting missing
# data on a perfect day). The verifier must catch wording-only falsehoods too.
def test_false_claim_of_complete_data_is_rejected(loaded):
    ctx, *_ = loaded
    conn = ctx.connect()
    s = ctx.settings(conn)
    good = TemplateProvider().generate(build_facts(conn, s, GAP_DAY), s).summary
    assert verify_summary(conn, s, GAP_DAY, good).ok
    bad = copy.deepcopy(good)
    bad["data_quality"] = "All expected readings were received."
    assert any("missing readings" in p for p in verify_summary(conn, s, GAP_DAY, bad).problems)
    quiet = TemplateProvider().generate(build_facts(conn, s, QUIET_DAY), s).summary
    quiet["data_quality"] = "Several readings were missing."
    assert not verify_summary(conn, s, QUIET_DAY, quiet).ok
    conn.close()


# The 'as written' rule: the exact total or the same total without a thousands comma passes; a ROUNDED total (2,530
# instead of 2,529.7), or a total off by even 0.1, is rejected.
def test_precision_rules(loaded):
    ctx, *_ = loaded
    conn = ctx.connect()
    s = ctx.settings(conn)
    facts = build_facts(conn, s, CRIT_DAY)
    tot = facts["figures"]["total_kwh"]["value"]
    base = TemplateProvider().generate(facts, s).summary

    def with_total(txt):
        sm = copy.deepcopy(base)
        sm["overview"] = f"The building used {txt} kWh."
        return verify_summary(conn, s, CRIT_DAY, sm).ok
    assert with_total(f"{tot:,.1f}") and with_total(f"{tot:.1f}")          # thousands separator optional
    assert not with_total(f"{round(tot):,}")                                # rounding is rejected: copy figures exactly (rounded figures match by coincidence)
    assert not with_total(f"{tot + 0.1:,.1f}") and not with_total(f"{tot + 1:,.0f}")
    conn.close()


# A day that was BELOW typical must not be described as 'above'. Swapping the word makes the verifier raise a Direction problem.
def test_direction_is_checked_against_the_sign(loaded):
    ctx, *_ = loaded
    conn = ctx.connect()
    s = ctx.settings(conn)
    row = conn.execute("SELECT vs_baseline_pct FROM daily_metrics WHERE day='2026-08-24' AND scope='__BUILDING__'").fetchone()
    assert row["vs_baseline_pct"] < 0
    good = TemplateProvider().generate(build_facts(conn, s, "2026-08-24"), s).summary
    assert "below" in good["overview"] and verify_summary(conn, s, "2026-08-24", good).ok
    bad = copy.deepcopy(good)
    bad["overview"] = bad["overview"].replace("below", "above")
    assert any("Direction" in p for p in verify_summary(conn, s, "2026-08-24", bad).problems)
    conn.close()


# ---------------------------------------------------------------- the generate / verify / retry / fall back loop
# A scripted fake writer: each call returns the next prepared answer (or raises a prepared error). It records how many times
# it was called and what feedback it received, so tests can watch the retry loop.
class Script:
    name = "scripted"
    model = "script"

    def __init__(self, *steps):
        self.steps, self.calls, self.feedback = list(steps), 0, []

    def generate(self, facts, settings, feedback=None, attempt=1):
        self.calls += 1
        self.feedback.append(feedback)
        step = self.steps[min(self.calls - 1, len(self.steps) - 1)]
        if isinstance(step, Exception):
            raise step
        return ProviderResult(step(facts, settings) if callable(step) else copy.deepcopy(step), "script", 10, 5)


# A correct summary (from the template writer).
def good_of(facts, s):
    return TemplateProvider().generate(facts, s).summary


# A summary with one invented number appended ('savings of 317.9 kWh'), guaranteed to fail verification.
def bad_of(facts, s):
    sm = good_of(facts, s)
    sm["overview"] += " Savings of 317.9 kWh were possible."
    return sm


# SCENARIO: first draft bad, second good. EXPECTED: published after 2 attempts, no fallback; the first call had no feedback,
# the second received feedback naming the bad number (317.9) and the reminder 'ONLY numbers copied'.
def test_retry_gets_specific_feedback_and_then_publishes(loaded):
    ctx, *_ = loaded
    conn = ctx.connect()
    s = ctx.settings(conn)
    p = Script(bad_of, good_of)
    rec = engine.generate_summary(conn, s, CRIT_DAY, "t", provider=p, store=False)
    assert rec["verified"] and rec["attempts"] == 2 and not rec["fallback_used"] and rec["provider"] == "scripted"
    assert p.feedback[0] is None and "317.9" in p.feedback[1] and "ONLY numbers copied" in p.feedback[1]
    assert rec["input_tokens"] == 20
    conn.close()


# SCENARIO: the writer fails every time. EXPECTED: after 3 attempts the template summary is published instead (verified, fallback used).
def test_persistent_failure_falls_back_to_the_template(loaded):
    ctx, *_ = loaded
    conn = ctx.connect()
    s = ctx.settings(conn)
    rec = engine.generate_summary(conn, s, CRIT_DAY, "t", provider=Script(bad_of), store=False)
    assert rec["verified"] and rec["fallback_used"] and rec["provider"] == "template" and rec["attempts"] == 3
    conn.close()


# With fallback switched off, a failing summary is stored as NOT verified and is never offered as the current one.
def test_without_fallback_nothing_unverified_is_published(loaded):
    ctx, *_ = loaded
    conn = ctx.connect()
    s = ctx.settings(conn).replace({"summary.fallback_to_template": False})
    rec = engine.generate_summary(conn, s, CRIT_DAY, "t", provider=Script(bad_of), store=True)
    assert not rec["verified"]
    assert engine.latest_summary(conn, CRIT_DAY, verified_only=True) is None or engine.latest_summary(conn, CRIT_DAY)["id"] != rec["id"]
    conn.execute("DELETE FROM summaries WHERE id=?", (rec["id"],))
    conn.commit()
    conn.close()


# A network/API failure (HTTP 529 overloaded) does not crash anything: the error is recorded and the template takes over.
def test_provider_errors_are_survivable(loaded):
    ctx, *_ = loaded
    conn = ctx.connect()
    s = ctx.settings(conn)
    rec = engine.generate_summary(conn, s, CRIT_DAY, "t", provider=Script(ProviderError("HTTP 529 overloaded")), store=False)
    assert rec["verified"] and rec["fallback_used"] and "529" in json.dumps(rec["verification"].get("provider_errors"))
    conn.close()


# 'raw' mode (used by the evaluation) makes exactly ONE unchecked attempt: it shows what a user would get with no guard.
def test_raw_mode_makes_one_unchecked_attempt(loaded):
    ctx, *_ = loaded
    conn = ctx.connect()
    s = ctx.settings(conn)
    p = Script(bad_of, good_of)
    rec = engine.generate_summary(conn, s, CRIT_DAY, "t", provider=p, mode="raw", store=False)
    assert p.calls == 1 and not rec["verified"] and not rec["fallback_used"] and rec["n_unsupported"] >= 1
    conn.close()


# The practice dummy with a 90% slip rate makes most raw drafts bad (at least 20 of 30), yet the guarded loop still publishes
# all 30, each fully verified with 0 unsupported figures.
def test_simulated_writer_is_caught_and_repaired(loaded):
    ctx, *_ = loaded
    conn = ctx.connect()
    s = ctx.settings(conn)
    sim = SimulatedProvider(error_rate=0.9, seed=3)
    bad_raw = published = 0
    for day in held_out_days(loaded):
        raw = engine.generate_summary(conn, s, day, "t", provider=sim, mode="raw", store=False)
        g = engine.generate_summary(conn, s, day, "t", provider=sim, mode="guarded", store=False)
        bad_raw += not raw["verified"]
        assert g["verified"]                                    # whatever the writer did, only verified text is ever published
        assert g["n_unsupported"] == 0
        published += 1
    assert bad_raw >= 20 and published == 30                    # the writer really was error-prone; the guard still published all 30
    conn.close()


# After a day is re-measured, its old summary is marked 'stale' (out of date) so old text cannot describe new figures.
def test_stored_summary_goes_stale_when_figures_change(loaded, tmp_path):
    import shutil
    from energyaudit.analysis import analyse_days
    from energyaudit.db import Ctx
    from conftest import make_project
    ctx0, *_ = loaded
    ctx = Ctx.load(make_project(tmp_path))
    ctx.db_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ctx0.db_path, ctx.db_path)
    conn = ctx.connect()
    s = ctx.settings(conn)
    engine.generate_summary(conn, s, QUIET_DAY, "t", provider=TemplateProvider())
    assert engine.latest_summary(conn, QUIET_DAY)["stale"] is False
    analyse_days(conn, s, [QUIET_DAY])
    assert engine.latest_summary(conn, QUIET_DAY)["stale"] is True
    conn.close()


# Asking for a summary of a day with no data returns nothing instead of inventing something.
def test_no_summary_for_a_day_without_metrics(loaded):
    ctx, *_ = loaded
    conn = ctx.connect()
    assert engine.generate_summary(conn, ctx.settings(conn), "1999-01-01", "t", provider=TemplateProvider()) is None
    conn.close()


# ---------------------------------------------------------------- the Claude provider (no network: urlopen is replaced)
# A stand-in for the web response from the AI service, so tests run with no network.
class FakeResp:
    def __init__(self, payload):
        self.payload = payload

    def read(self):
        return json.dumps(self.payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


# Inspect what we WOULD send to the AI: the reply is forced through the 'submit_summary' tool; its schema forbids extra
# fields; the rules and the admin's style note are in the instructions; feedback is passed along; the API key travels only
# in a header (never in the body); the URL and timeout come from settings.
def test_claude_request_is_structured_and_forced(loaded, monkeypatch):
    import urllib.request
    ctx, *_ = loaded
    conn = ctx.connect()
    s = ctx.settings(conn).replace({"summary.style_notes": "Keep it brief."})
    facts = build_facts(conn, s, CRIT_DAY)
    seen = {}

    def fake(req, timeout=None):
        seen["req"], seen["timeout"] = req, timeout
        return FakeResp({"content": [{"type": "tool_use", "name": "submit_summary", "input": good_of(facts, s)}], "usage": {"input_tokens": 900, "output_tokens": 300}})
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-123")
    res = ClaudeProvider(s).generate(facts, s, feedback="Previous draft failed: ...")
    body = json.loads(seen["req"].data)
    assert body["tool_choice"] == {"type": "tool", "name": "submit_summary"} and body["model"] == s["summary.model"]
    assert body["tools"][0]["input_schema"]["additionalProperties"] is False and "headline" in body["tools"][0]["input_schema"]["required"]
    assert "copied exactly from the fact sheet" in body["system"] and "Keep it brief." in body["system"]
    user = body["messages"][0]["content"]
    assert "Previous draft failed" in user and f'"day": "{CRIT_DAY}"' in user
    assert seen["req"].get_header("X-api-key") == "sk-test-123" and "sk-test-123" not in json.dumps(body)       # key only in the header
    assert seen["req"].full_url.endswith("/v1/messages") and seen["timeout"] == s["summary.timeout_seconds"]
    assert res.input_tokens == 900 and res.output_tokens == 300 and not check_shape(res.summary)
    conn.close()


# Every kind of failure (HTTP 429, no route to the server, a reply without the structured part, no API key) becomes a clean
# ProviderError instead of an unhandled crash.
def test_claude_failures_become_provider_errors(loaded, monkeypatch):
    import io
    import urllib.request
    ctx, *_ = loaded
    conn = ctx.connect()
    s = ctx.settings(conn)
    facts = build_facts(conn, s, QUIET_DAY)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")

    def http_error(req, timeout=None):
        raise urllib.error.HTTPError("u", 429, "rate", {}, io.BytesIO(b'{"error":"slow down"}'))
    monkeypatch.setattr(urllib.request, "urlopen", http_error)
    with pytest.raises(ProviderError, match="429"):
        ClaudeProvider(s).generate(facts, s)
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: (_ for _ in ()).throw(urllib.error.URLError("no route")))
    with pytest.raises(ProviderError, match="Could not reach"):
        ClaudeProvider(s).generate(facts, s)
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: FakeResp({"content": [{"type": "text", "text": "hello"}]}))
    with pytest.raises(ProviderError, match="structured"):
        ClaudeProvider(s).generate(facts, s)
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    with pytest.raises(ProviderError, match="ANTHROPIC_API_KEY"):
        ClaudeProvider(s).generate(facts, s)
    conn.close()


# ---------------------------------------------------------------- the Gemini provider (network faked, no key or cost)
# What we WOULD send: the schema rides in generationConfig, the key only in the x-goog-api-key header (not URL, not body),
# the rules and style note are in systemInstruction, feedback is passed along; the reply text is parsed as the summary.
def test_gemini_request_and_parse(loaded, monkeypatch):
    import urllib.request
    ctx, *_ = loaded
    conn = ctx.connect()
    s = ctx.settings(conn).replace({"summary.style_notes": "Keep it brief."})
    facts = build_facts(conn, s, CRIT_DAY)
    seen = {}

    def fake(req, timeout=None):
        seen["req"], seen["timeout"] = req, timeout
        return FakeResp({"candidates": [{"content": {"parts": [{"text": "thinking...", "thought": True}, {"text": json.dumps(good_of(facts, s))}]}, "finishReason": "STOP"}],
                         "usageMetadata": {"promptTokenCount": 800, "candidatesTokenCount": 250}, "modelVersion": "gemini-test-001"})
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    monkeypatch.setenv("GEMINI_API_KEY", "gm-test-123")
    res = GeminiProvider(s).generate(facts, s, feedback="Previous draft failed: ...")
    body = json.loads(seen["req"].data)
    assert seen["req"].get_header("X-goog-api-key") == "gm-test-123" and "gm-test-123" not in json.dumps(body) and "gm-test-123" not in seen["req"].full_url
    assert seen["req"].full_url.endswith(f"/v1beta/models/{s['summary.gemini_model']}:generateContent") and seen["timeout"] == s["summary.timeout_seconds"]
    fmt = body["generationConfig"]["responseFormat"]["text"]
    assert fmt["mimeType"] == "APPLICATION_JSON" and fmt["schema"]["additionalProperties"] is False and "headline" in fmt["schema"]["required"]
    sysm = body["systemInstruction"]["parts"][0]["text"]
    assert "copied exactly from the fact sheet" in sysm and "Keep it brief." in sysm
    assert "Previous draft failed" in body["contents"][0]["parts"][0]["text"]
    assert res.model == "gemini-test-001" and res.input_tokens == 800 and res.output_tokens == 250 and not check_shape(res.summary)
    conn.close()


# If the server rejects the newer field names (HTTP 400) the older spelling is tried once; other errors are not retried.
def test_gemini_falls_back_to_older_field_names_once(loaded, monkeypatch):
    import io
    import urllib.error
    import urllib.request
    ctx, *_ = loaded
    conn = ctx.connect()
    s = ctx.settings(conn)
    facts = build_facts(conn, s, CRIT_DAY)
    bodies = []

    def fake(req, timeout=None):
        bodies.append(json.loads(req.data))
        if len(bodies) == 1:
            raise urllib.error.HTTPError(req.full_url, 400, "bad", {}, io.BytesIO(b"unknown field responseFormat"))
        return FakeResp({"candidates": [{"content": {"parts": [{"text": json.dumps(good_of(facts, s))}]}}]})
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    res = GeminiProvider(s).generate(facts, s)
    assert len(bodies) == 2 and "responseFormat" in bodies[0]["generationConfig"] and bodies[1]["generationConfig"]["responseMimeType"] == "application/json"
    assert not check_shape(res.summary)
    conn.close()


# Every kind of failure becomes a clean ProviderError: rate limit, no route, blocked prompt, empty/cut-off/invalid JSON, no key.
def test_gemini_failures_become_provider_errors(loaded, monkeypatch):
    import io
    import urllib.error
    import urllib.request
    ctx, *_ = loaded
    conn = ctx.connect()
    s = ctx.settings(conn)
    facts = build_facts(conn, s, CRIT_DAY)
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setattr(GeminiProvider, "RETRIES", 0)

    def reply(payload):
        monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: FakeResp(payload))

    def boom(exc):
        def f(req, timeout=None):
            raise exc
        monkeypatch.setattr(urllib.request, "urlopen", f)
    boom(urllib.error.HTTPError("u", 429, "rate", {}, io.BytesIO(b"quota")))
    with pytest.raises(ProviderError, match="HTTP 429"):
        GeminiProvider(s).generate(facts, s)
    boom(urllib.error.URLError("no route"))
    with pytest.raises(ProviderError, match="Could not reach"):
        GeminiProvider(s).generate(facts, s)
    reply({"promptFeedback": {"blockReason": "SAFETY"}})
    with pytest.raises(ProviderError, match="SAFETY"):
        GeminiProvider(s).generate(facts, s)
    reply({"candidates": [{"content": {"parts": []}, "finishReason": "MAX_TOKENS"}]})
    with pytest.raises(ProviderError, match="MAX_TOKENS"):
        GeminiProvider(s).generate(facts, s)
    reply({"candidates": [{"content": {"parts": [{"text": '{"headline": "cut off'}]}, "finishReason": "MAX_TOKENS"}]})
    with pytest.raises(ProviderError, match="max_tokens"):
        GeminiProvider(s).generate(facts, s)
    reply({"candidates": [{"content": {"parts": [{"text": "not json"}]}}]})
    with pytest.raises(ProviderError, match="valid JSON"):
        GeminiProvider(s).generate(facts, s)
    monkeypatch.delenv("GEMINI_API_KEY")
    with pytest.raises(ProviderError, match="GEMINI_API_KEY"):
        GeminiProvider(s).generate(facts, s)
    conn.close()


# A Gemini reply is as untrusted as any other: one wrong number is caught by the engine, retried with feedback, and what is
# stored records the writer and model.
def test_gemini_wrong_number_is_caught_and_record_names_the_writer(loaded, monkeypatch):
    import urllib.request
    ctx, *_ = loaded
    conn = ctx.connect()
    s = ctx.settings(conn)
    facts = build_facts(conn, s, CRIT_DAY)
    bad = good_of(facts, s)
    bad["overview"] += " That is 1234.5 kWh more than usual."
    replies = [bad, good_of(facts, s)]
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: FakeResp(
        {"candidates": [{"content": {"parts": [{"text": json.dumps(replies.pop(0))}]}}]}))
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    rec = engine.generate_summary(conn, s, CRIT_DAY, "t", provider=GeminiProvider(s))
    assert rec["verified"] and rec["attempts"] == 2 and rec["provider"] == "gemini" and rec["model"] == s["summary.gemini_model"]
    row = conn.execute("SELECT provider, model FROM summaries WHERE id=?", (rec["id"],)).fetchone()
    assert (row["provider"], row["model"]) == ("gemini", s["summary.gemini_model"])
    conn.close()


# 'auto' picks the template without an API key and Claude with one; a named provider always wins.
def test_provider_selection(loaded, monkeypatch):
    from energyaudit.summary.providers import make_provider
    ctx, *_ = loaded
    s = ctx.base
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert make_provider(s).name == "template"
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    assert make_provider(s).name == "claude" and make_provider(s, "template").name == "template"
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    assert make_provider(s).name == "template"
    monkeypatch.setenv("GEMINI_API_KEY", "g")
    assert make_provider(s).name == "gemini" and make_provider(s, "gemini").name == "gemini"


# The 'swap' blind spot: today's peak and the typical peak are BOTH real numbers, but quoting the typical one AS today's must
# fail. Quoting it as 'a typical peak' passes.
def test_typical_figure_passed_off_as_this_days_is_rejected(loaded):
    """The 'swap' blind spot: both numbers are real, but the role is wrong."""
    ctx, *_ = loaded
    conn = ctx.connect()
    s = ctx.settings(conn)
    facts = build_facts(conn, s, CRIT_DAY)
    base = TemplateProvider().generate(facts, s).summary
    pk, bp = facts["figures"]["peak_kw"]["text"], facts["figures"]["baseline_peak_kw"]["text"]
    assert pk != bp

    def ok(sentence):
        sm = copy.deepcopy(base)
        sm["overview"] = sentence
        return verify_summary(conn, s, CRIT_DAY, sm).ok
    assert ok(f"Peak demand was {pk} kW at 11:15, against a typical peak of {bp} kW.")
    assert not ok(f"Peak demand was {bp} kW at 11:15.")                                     # the typical figure presented as today's
    assert ok(f"The typical peak is {bp} kW.")
    base_kwh = facts["figures"]["baseline_kwh"]["text"]
    assert not ok(f"The building used {base_kwh} kWh.")
    assert any("typical figure" in p for p in verify_summary(conn, s, CRIT_DAY, {**base, "overview": f"Peak demand was {bp} kW."}).problems)
    conn.close()


# Whole numbers must match values that really are whole (e.g. a flag count). '97 critical flags' fails; ratio phrases like
# '112% of typical' and '98 percent of the usual level' are rejected.
def test_whole_numbers_must_be_whole_in_the_database(loaded):
    ctx, *_ = loaded
    conn = ctx.connect()
    s = ctx.settings(conn)
    facts = build_facts(conn, s, CRIT_DAY)
    base = TemplateProvider().generate(facts, s).summary

    def ok(sentence):
        sm = copy.deepcopy(base)
        sm["overview"] = sentence
        return verify_summary(conn, s, CRIT_DAY, sm).ok
    assert ok(f"There were {facts['counts']['critical']} critical flags.")
    assert not ok("There were 97 critical flags.")
    assert not ok("That is 112% of typical.") and not ok("About 98 percent of the usual level.")
    conn.close()


# A rate limit (429) is waited out and retried, then succeeds; the pause is faked so the test is instant.
def test_gemini_retries_rate_limits(loaded, monkeypatch):
    import io
    import urllib.request
    from energyaudit.summary import providers
    ctx, *_ = loaded
    conn = ctx.connect()
    s = ctx.settings(conn)
    facts = build_facts(conn, s, CRIT_DAY)
    calls, naps = [], []

    def fake(req, timeout=None):
        calls.append(1)
        if len(calls) < 3:
            raise urllib.error.HTTPError(req.full_url, 429, "slow down", {}, io.BytesIO(b"quota"))
        return FakeResp({"candidates": [{"content": {"parts": [{"text": json.dumps(good_of(facts, s))}]}}]})
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    monkeypatch.setattr(providers.time, "sleep", naps.append)
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    res = GeminiProvider(s).generate(facts, s)
    assert len(calls) == 3 and naps == [8, 16] and not check_shape(res.summary)
    conn.close()


# ---------------------------------------------------------------- the draft log (every attempt is kept, for the write-up)
# Remove a stored test summary again; its draft rows go with it (ON DELETE CASCADE), so the shared fixture database stays clean.
def _forget(conn, rec):
    conn.execute("DELETE FROM summaries WHERE id=?", (rec["id"],))
    conn.commit()


def _attempts(conn, rec):
    return [dict(r) for r in conn.execute("SELECT * FROM summary_attempts WHERE summary_id=? ORDER BY id", (rec["id"],))]


# SCENARIO: bad draft, then a good one. EXPECTED: both drafts are saved, in order; the failed one keeps its text, its unsupported
# figure count and the verifier's reason; the good one is marked ok. Tokens and timing are recorded per draft.
def test_every_draft_is_logged_including_the_failed_one(loaded):
    ctx, *_ = loaded
    conn = ctx.connect()
    s = ctx.settings(conn)
    rec = engine.generate_summary(conn, s, CRIT_DAY, "t", provider=Script(bad_of, good_of), store=True)
    a = _attempts(conn, rec)
    assert [(x["attempt"], x["role"], x["ok"]) for x in a] == [(1, "draft", 0), (2, "draft", 1)]
    assert a[0]["n_unsupported"] >= 1 and "317.9" in a[0]["summary_json"] and "317.9" in a[0]["verification_json"]
    assert a[1]["n_unsupported"] == 0 and a[0]["model"] == "script" and a[0]["input_tokens"] == 10 and a[0]["latency_ms"] >= 0
    assert "317.9" not in conn.execute("SELECT summary_json FROM summaries WHERE id=?", (rec["id"],)).fetchone()[0]       # the stored summary is the clean one
    assert len(rec["attempt_log"]) == 2
    _forget(conn, rec)
    conn.close()


# SCENARIO: every draft fails and the template takes over. EXPECTED: the AI drafts are still on record (this used to be lost), plus one
# 'fallback' row for the template text that was actually published.
def test_failed_ai_drafts_survive_a_template_fallback(loaded):
    ctx, *_ = loaded
    conn = ctx.connect()
    s = ctx.settings(conn)
    rec = engine.generate_summary(conn, s, CRIT_DAY, "t", provider=Script(bad_of), store=True)
    a = _attempts(conn, rec)
    assert [(x["role"], x["provider"], x["ok"]) for x in a] == [("draft", "scripted", 0)] * 3 + [("fallback", "template", 1)]
    assert all("317.9" in x["summary_json"] for x in a[:3]) and "317.9" not in a[3]["summary_json"]
    assert conn.execute("SELECT provider FROM summaries WHERE id=?", (rec["id"],)).fetchone()[0] == "template"
    _forget(conn, rec)
    conn.close()


# A failed API call is logged as a draft with the error text and no summary, then the next attempt carries on.
def test_provider_error_is_logged_as_an_attempt(loaded):
    ctx, *_ = loaded
    conn = ctx.connect()
    s = ctx.settings(conn)
    rec = engine.generate_summary(conn, s, CRIT_DAY, "t", provider=Script(ProviderError("HTTP 529 overloaded"), good_of), store=True)
    a = _attempts(conn, rec)
    assert a[0]["ok"] == 0 and "529" in a[0]["error"] and a[0]["summary_json"] is None and a[0]["n_numbers"] == 0
    assert a[1]["ok"] == 1 and a[1]["error"] is None
    _forget(conn, rec)
    conn.close()


# store=False (dry runs) writes nothing, but still hands back the attempt log so a caller can keep it somewhere else.
def test_dry_run_writes_no_rows_but_returns_the_log(loaded):
    ctx, *_ = loaded
    conn = ctx.connect()
    s = ctx.settings(conn)
    before = conn.execute("SELECT COUNT(*) FROM summary_attempts").fetchone()[0]
    rec = engine.generate_summary(conn, s, CRIT_DAY, "t", provider=Script(bad_of, good_of), store=False)
    assert len(rec["attempt_log"]) == 2 and conn.execute("SELECT COUNT(*) FROM summary_attempts").fetchone()[0] == before
    conn.close()


# Real model drafts carry a fingerprint of the exact instructions used. Same instructions, same fingerprint; any change to the rules,
# style notes or form changes it. The template and test writers have no prompt, so they get none.
def test_prompt_fingerprint_ties_drafts_to_the_instructions(loaded):
    from energyaudit.summary.providers import prompt_fingerprint
    ctx, *_ = loaded
    conn = ctx.connect()
    s = ctx.settings(conn)
    assert prompt_fingerprint(s) == prompt_fingerprint(s) and len(prompt_fingerprint(s)) == 12
    assert prompt_fingerprint(s) != prompt_fingerprint(s.replace({"summary.style_notes": "Keep it brief."}))
    p = Script(good_of)
    p.name = "gemini"
    rec = engine.generate_summary(conn, s, CRIT_DAY, "t", provider=p, store=True)
    assert _attempts(conn, rec)[0]["prompt_sha"] == prompt_fingerprint(s)
    _forget(conn, rec)
    rec = engine.generate_summary(conn, s, CRIT_DAY, "t", provider=Script(good_of), store=True)
    assert _attempts(conn, rec)[0]["prompt_sha"] is None
    _forget(conn, rec)
    conn.close()


# The page's data source (latest_summary) carries a compact attempt list for the 'How this was checked' panel.
def test_latest_summary_lists_its_attempts(loaded):
    ctx, *_ = loaded
    conn = ctx.connect()
    s = ctx.settings(conn)
    rec = engine.generate_summary(conn, s, CRIT_DAY, "t", provider=Script(bad_of, good_of), store=True)
    d = engine.latest_summary(conn, CRIT_DAY)
    assert d["id"] == rec["id"] and [(r["attempt"], r["ok"]) for r in d["attempt_rows"]] == [(1, 0), (2, 1)]
    _forget(conn, rec)
    conn.close()


# SCENARIO: one summary with a bad first draft and a template fallback, exported to CSV. EXPECTED: the four files exist; the failed
# figure appears in figures.csv marked unsupported with the checker's reason; conditions.csv reports the first-draft rate.
def test_csv_export_matches_the_database(loaded, tmp_path):
    import csv
    from energyaudit.summary.export import export_many
    ctx, *_ = loaded
    conn = ctx.connect()
    s = ctx.settings(conn)
    rec = engine.generate_summary(conn, s, CRIT_DAY, "exporttest", provider=Script(bad_of), store=True)
    counts = export_many([("r1", ctx.db_path)], tmp_path, label_like="exporttest")
    assert counts["summaries"] == 1 and counts["attempts"] == 4
    rd = lambda n: list(csv.DictReader((tmp_path / f"{n}.csv").open(encoding="utf-8")))       # noqa: E731
    summ, att, fig, cond = rd("summaries"), rd("attempts"), rd("figures"), rd("conditions")
    assert summ[0]["provider"] == "template" and summ[0]["fallback_used"] == "1" and summ[0]["condition"] == "exporttest"
    assert [a["role"] for a in att] == ["draft", "draft", "draft", "fallback"] and att[0]["ok"] == "0" and "317.9" in att[0]["problems"]
    bad = [f for f in fig if f["supported"] == "0"]
    assert bad and all(f["role"] == "draft" and "317.9" in f["text"] for f in bad) and "does not match" in bad[0]["reason"]
    c = cond[0]
    assert c["summaries"] == "1" and c["fell_back_to_template"] == "1" and int(c["first_draft_unsupported"]) >= 1
    assert float(c["first_draft_figure_rate_pct"]) > 0 and c["first_draft_pass_pct"] == "0.0" and c["final_unsupported"] == "0"
    _forget(conn, rec)
    conn.close()


# Found in the first live Gemini test: "0 missing intervals" is TRUE on a full-coverage day and must not be rejected,
# while a non-zero count on that day must still be caught.
def test_zero_missing_is_not_a_claim_of_missing_data(loaded):
    ctx, *_ = loaded
    conn = ctx.connect()
    s = ctx.settings(conn)
    quiet = TemplateProvider().generate(build_facts(conn, s, QUIET_DAY), s).summary
    for ok_text in ("Data coverage was complete, with 0 missing intervals.", "Coverage was 100.0% with zero gaps.",
                    "Data was complete with 0.0 missing readings."):
        t = copy.deepcopy(quiet)
        t["data_quality"] = ok_text
        assert not any("reports missing data" in p for p in verify_summary(conn, s, QUIET_DAY, t).problems), ok_text
    for bad_text in ("Data had 3 missing intervals.", "Several readings were missing.", "There was a gap in the data."):
        t = copy.deepcopy(quiet)
        t["data_quality"] = bad_text
        assert any("reports missing data" in p for p in verify_summary(conn, s, QUIET_DAY, t).problems), bad_text
    conn.close()


def test_skip_last_picks_earlier_held_out_days():
    import importlib.util, sys
    from pathlib import Path as _P
    spec = importlib.util.spec_from_file_location("hallu_eval", _P(__file__).resolve().parents[1] / "eval" / "run_hallucination_eval.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("hallu_eval", mod)
    spec.loader.exec_module(mod)
    days = [f"d{i:02d}" for i in range(60)]
    assert mod.select_held_out_days(days, 30) == days[30:]
    assert mod.select_held_out_days(days, 27, 3) == days[30:57]
    with pytest.raises(ValueError):
        mod.select_held_out_days(days, 30, 40)
