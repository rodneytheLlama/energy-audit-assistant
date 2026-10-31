"""EVIDENCE: every number in a summary comes from the database.

The first group of tests uses its own, deliberately simple number checker (plain SQL, plain regex) that shares no code with
energyaudit/summary/verify.py, so the production verifier is not marking its own homework.
The second group tampers with good summaries in every way we can think of; each must be rejected.
"""
from __future__ import annotations

import copy
import json
import re
import urllib.error

import pytest

from energyaudit.summary import engine
from energyaudit.summary.facts import build_facts
from energyaudit.summary.providers import ClaudeProvider, ProviderError, ProviderResult, SimulatedProvider, TemplateProvider
from energyaudit.summary.schema import check_shape
from energyaudit.summary.verify import verify_summary

CRIT_DAY, GAP_DAY, QUIET_DAY = "2026-09-16", "2026-08-18", "2026-10-10"


# ---------------------------------------------------------------- an independent checker (test-only)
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


def numbers_in(text):
    text = re.sub(r"\b\d{1,2}:\d{2}\b", " ", text)                                                    # clock times: checked separately
    text = re.sub(r"\b\d{1,2} (January|February|March|April|May|June|July|August|September|October|November|December) \d{4}\b", " ", text)
    return [float(x.replace(",", "")) for x in re.findall(r"\d[\d,]*\.?\d*", text) if x.strip(",.")]


def all_text(summary):
    parts = [summary["headline"], summary["overview"], summary["data_quality"], *summary["actions"], *[n["note"] for n in summary["anomaly_notes"]]]
    return " ".join(parts)


def held_out_days(loaded):
    ctx, info, _ = loaded
    conn = ctx.connect()
    days = [r["day"] for r in conn.execute("SELECT day FROM daily_metrics WHERE scope='__BUILDING__' AND day>=? ORDER BY day", (info["held_out_from"],))]
    conn.close()
    return days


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


def good_of(facts, s):
    return TemplateProvider().generate(facts, s).summary


def bad_of(facts, s):
    sm = good_of(facts, s)
    sm["overview"] += " Savings of 317.9 kWh were possible."
    return sm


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


def test_persistent_failure_falls_back_to_the_template(loaded):
    ctx, *_ = loaded
    conn = ctx.connect()
    s = ctx.settings(conn)
    rec = engine.generate_summary(conn, s, CRIT_DAY, "t", provider=Script(bad_of), store=False)
    assert rec["verified"] and rec["fallback_used"] and rec["provider"] == "template" and rec["attempts"] == 3
    conn.close()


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


def test_provider_errors_are_survivable(loaded):
    ctx, *_ = loaded
    conn = ctx.connect()
    s = ctx.settings(conn)
    rec = engine.generate_summary(conn, s, CRIT_DAY, "t", provider=Script(ProviderError("HTTP 529 overloaded")), store=False)
    assert rec["verified"] and rec["fallback_used"] and "529" in json.dumps(rec["verification"].get("provider_errors"))
    conn.close()


def test_raw_mode_makes_one_unchecked_attempt(loaded):
    ctx, *_ = loaded
    conn = ctx.connect()
    s = ctx.settings(conn)
    p = Script(bad_of, good_of)
    rec = engine.generate_summary(conn, s, CRIT_DAY, "t", provider=p, mode="raw", store=False)
    assert p.calls == 1 and not rec["verified"] and not rec["fallback_used"] and rec["n_unsupported"] >= 1
    conn.close()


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


def test_no_summary_for_a_day_without_metrics(loaded):
    ctx, *_ = loaded
    conn = ctx.connect()
    assert engine.generate_summary(conn, ctx.settings(conn), "1999-01-01", "t", provider=TemplateProvider()) is None
    conn.close()


# ---------------------------------------------------------------- the Claude provider (no network: urlopen is replaced)
class FakeResp:
    def __init__(self, payload):
        self.payload = payload

    def read(self):
        return json.dumps(self.payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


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


def test_provider_selection(loaded, monkeypatch):
    from energyaudit.summary.providers import make_provider
    ctx, *_ = loaded
    s = ctx.base
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert make_provider(s).name == "template"
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    assert make_provider(s).name == "claude" and make_provider(s, "template").name == "template"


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
