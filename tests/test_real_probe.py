"""The budgeted, resumable real-model probe: saved call by call, never over the daily quota, pairs, resume, stop rules, pooling."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "eval"))
import run_real_probe as rp                                                  # noqa: E402
from energyaudit.summary import providers                                    # noqa: E402


@pytest.fixture
def fake_gemini(monkeypatch):
    """A 'Gemini' that answers like the template, except on the calls listed in fail_on (1-based), which fail like an overloaded server."""
    state = {"n": 0, "fail_on": set(), "msg": "Gemini API returned HTTP 503: busy", "sent_with": []}
    real = providers.TemplateProvider()

    def generate(self, facts, settings, feedback=None, attempt=1):
        state["n"] += 1
        state["sent_with"].append({k: settings[k] for k in ("summary.gemini_model", "summary.gemini_thinking", "summary.timeout_seconds", "summary.max_tokens")})
        if state["n"] in state["fail_on"] or "all" in state["fail_on"]:
            raise providers.ProviderError(state["msg"])
        return real.generate(facts, settings)

    monkeypatch.setattr(providers.GeminiProvider, "generate", generate)
    monkeypatch.setattr(providers.GeminiProvider, "__init__", lambda self, s: (setattr(self, "s", s), setattr(self, "model", "fake-model"), setattr(self, "key", "k"))[0])
    monkeypatch.setattr(providers.GeminiProvider, "RETRIES", 3)           # main() changes it; monkeypatch puts it back
    monkeypatch.setattr(rp.time, "sleep", lambda *_: None)
    return state


def run(tmp_path, *extra):
    return rp.main(["--out", str(tmp_path), *extra])


def rows(tmp_path):
    return rp.load_rows(tmp_path / "probe_rows.jsonl")


def ledger(tmp_path):
    return json.loads((tmp_path / "quota_ledger.json").read_text())


def test_dry_run_sends_nothing_and_needs_no_key(tmp_path, capsys):
    assert run(tmp_path, "--dry-run") == 0
    out = capsys.readouterr().out
    assert "20 calls may be made now" in out and "range" in out and "partial" in out
    assert not (tmp_path / "probe_rows.jsonl").exists()


def test_a_session_never_exceeds_the_daily_limit_and_a_rerun_the_same_day_does_nothing(tmp_path, fake_gemini):
    assert run(tmp_path, "--daily-limit", "6") == 0
    assert len(rows(tmp_path)) == 6 and fake_gemini["n"] == 6 and ledger(tmp_path)["requests_sent"] == 6
    assert run(tmp_path, "--daily-limit", "6") == 0
    assert fake_gemini["n"] == 6                                          # the budget is spent: no further call


def test_default_budget_is_the_free_tier_20_and_reserve_and_declared_use_reduce_it(tmp_path, fake_gemini):
    run(tmp_path, "--already-used", "5", "--reserve", "3")
    assert len(rows(tmp_path)) == 12                                      # 20 - 5 - 3


def test_pairs_are_adjacent_range_first_and_only_outage_days_are_asked(tmp_path, fake_gemini):
    run(tmp_path, "--max-calls", "8")
    r = rows(tmp_path)
    assert [x["variant"] for x in r] == ["range", "partial"] * 4
    assert all(r[i]["day"] == r[i + 1]["day"] for i in range(0, 8, 2))
    assert all(x["has_gap"] and x["condition"] != "none" for x in r)
    assert r[0]["condition"] == "building_6h"                             # the widest outage first


def test_resume_skips_drafted_days_and_asks_failed_ones_again(tmp_path, fake_gemini):
    fake_gemini["fail_on"] = {2}
    run(tmp_path, "--max-calls", "4", "--stop-after", "9")
    agg = rp.aggregate(rows(tmp_path))
    assert agg["partial"]["drafts_returned"] == 1 and sum(agg["partial"]["availability_failures"].values()) == 1
    fake_gemini["fail_on"] = set()
    run(tmp_path, "--max-calls", "1")                                     # the one failed call is the first thing asked again
    agg = rp.aggregate(rows(tmp_path))
    assert agg["partial"]["drafts_returned"] == 2 and not agg["partial"]["availability_failures"].get("")


def test_failures_count_against_the_budget_and_are_left_out_of_rates(tmp_path, fake_gemini):
    fake_gemini["fail_on"] = {1, 3}
    run(tmp_path, "--max-calls", "4", "--stop-after", "9")
    assert ledger(tmp_path)["requests_sent"] == 4
    a = rp.aggregate(rows(tmp_path))
    assert sum(v["drafts_returned"] for v in a.values()) == 2
    assert a["range"]["all_drafted_days"]["summaries"] == a["range"]["drafts_returned"]


def test_stops_after_repeated_failures_and_keeps_what_it_has(tmp_path, fake_gemini, capsys):
    fake_gemini["fail_on"] = {"all"}
    run(tmp_path, "--stop-after", "3")
    r = rows(tmp_path)
    assert len(r) == 3 and not any(x["drafted"] for x in r)
    assert "STOPPED" in capsys.readouterr().out


def test_spent_daily_quota_stops_at_once_and_marks_the_ledger_spent(tmp_path, fake_gemini, capsys):
    fake_gemini["fail_on"] = {"all"}
    fake_gemini["msg"] = "Gemini API returned HTTP 429: the DAILY quota for this key and model is spent"
    run(tmp_path)
    assert len(rows(tmp_path)) == 1
    assert ledger(tmp_path)["requests_sent"] == 20
    assert "daily quota" in capsys.readouterr().out
    n = fake_gemini["n"]
    run(tmp_path)                                                         # same Pacific day: nothing is sent
    assert fake_gemini["n"] == n


def test_a_new_pacific_day_resets_the_ledger(tmp_path, fake_gemini):
    (tmp_path / "quota_ledger.json").write_text(json.dumps({"pt_date": "2000-01-01", "requests_sent": 20, "declared_elsewhere": 0}))
    run(tmp_path, "--max-calls", "2")
    assert len(rows(tmp_path)) == 2 and ledger(tmp_path)["requests_sent"] == 2


def test_half_written_last_line_is_ignored(tmp_path):
    p = tmp_path / "probe_rows.jsonl"
    p.write_text(json.dumps({"variant": "range", "day": "d", "drafted": True}) + "\n{\"variant\": \"ra")
    assert len(rp.load_rows(p)) == 1


def test_rule_of_three_only_when_no_laundering():
    rs = [{"variant": "range", "day": f"d{i}", "condition": "building_3.5h", "has_gap": True, "drafted": True, "n_numbers": 5, "n_unsupported": 0,
           "codes": [], "mentions_gap": True, "number_only_ok": True, "error": None, "model": "m"} for i in range(30)]
    assert rp.aggregate(rs)["range"]["rule_of_three_upper_pct"] == 10.0
    rs[0]["codes"] = ["omit_range"]
    assert rp.aggregate(rs)["range"]["rule_of_three_upper_pct"] is None


# ---- the Gemini provider's handling of 429 / 503 (no network: urlopen is replaced)
import io
import urllib.error


def _http_error(code, body):
    return urllib.error.HTTPError("u", code, "x", {}, io.BytesIO(body.encode()))


def _provider(monkeypatch, errors):
    seen = {"calls": 0, "sleeps": []}

    def fake_urlopen(req, timeout=0):
        seen["calls"] += 1
        e = errors.pop(0)
        if isinstance(e, Exception):
            raise e
        return io.BytesIO(json.dumps(e).encode())

    monkeypatch.setattr(providers.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(providers.time, "sleep", lambda x: seen["sleeps"].append(x))
    p = providers.GeminiProvider.__new__(providers.GeminiProvider)
    p.key = "k"
    return p, seen


def test_daily_quota_429_fails_at_once_without_retrying(monkeypatch):
    body = '{"error": {"code": 429, "message": "Quota exceeded for metric generate_content_free_tier_requests, limit: 20, PerDay"}}'
    p, seen = _provider(monkeypatch, [_http_error(429, body)] * 5)
    with pytest.raises(providers.ProviderError, match="DAILY quota"):
        p._post("https://example.test/x", {}, 5)
    assert seen["calls"] == 1 and seen["sleeps"] == []


def test_429_waits_the_time_the_server_asks_then_succeeds(monkeypatch):
    body = '{"error": {"code": 429, "details": [{"retryDelay": "23s"}]}}'
    p, seen = _provider(monkeypatch, [_http_error(429, body), {"ok": 1}])
    assert p._post("https://example.test/x", {}, 5) == {"ok": 1}
    assert seen["sleeps"] == [23.0]


def test_503_uses_backoff_and_wait_is_capped(monkeypatch):
    p, seen = _provider(monkeypatch, [_http_error(503, "busy"), {"ok": 1}])
    p._post("https://example.test/x", {}, 5)
    assert seen["sleeps"] == [providers.GeminiProvider.BACKOFF_SECONDS]
    body = '{"retryDelay": "600s"}'
    p, seen = _provider(monkeypatch, [_http_error(429, body), {"ok": 1}])
    p._post("https://example.test/x", {}, 5)
    assert seen["sleeps"] == [providers.GeminiProvider.MAX_WAIT_SECONDS]


def test_every_http_try_is_counted_for_the_quota(monkeypatch):
    monkeypatch.setattr(providers.GeminiProvider, "attempts", 0)
    p, seen = _provider(monkeypatch, [_http_error(503, "busy"), {"ok": 1}])
    p._post("https://example.test/x", {}, 5)
    assert providers.GeminiProvider.attempts == 2


def test_thinking_level_is_sent_only_when_set():
    off = providers.GeminiProvider._formats(100)
    on = providers.GeminiProvider._formats(100, "low")
    assert all("thinkingConfig" not in c for c in off)
    assert all(c["thinkingConfig"] == {"thinkingLevel": "low"} for c in on)


def test_rows_from_another_model_are_kept_but_not_reused_and_the_ledger_resets(tmp_path, fake_gemini):
    run(tmp_path, "--max-calls", "2", "--model", "old-model")
    assert ledger(tmp_path)["requests_sent"] == 2 and ledger(tmp_path)["model"] == "old-model"
    run(tmp_path, "--max-calls", "2", "--model", "new-model")
    r = rows(tmp_path)
    assert len(r) == 4 and [x["config_model"] for x in r] == ["old-model"] * 2 + ["new-model"] * 2
    assert [x["day"] for x in r[:2]] == [x["day"] for x in r[2:]]        # the new model asked the same days again
    assert ledger(tmp_path)["requests_sent"] == 2 and ledger(tmp_path)["model"] == "new-model"


def test_report_uses_only_the_current_setup_unless_asked(tmp_path, fake_gemini, capsys):
    run(tmp_path, "--max-calls", "2", "--model", "old-model")
    run(tmp_path, "--max-calls", "2", "--model", "new-model")
    capsys.readouterr()
    run(tmp_path, "--report-only", "--model", "new-model")
    assert "2 saved calls" in capsys.readouterr().out
    run(tmp_path, "--report-only", "--model", "new-model", "--all-setups")
    assert "4 saved calls" in capsys.readouterr().out


def test_the_call_uses_the_model_thinking_timeout_and_token_settings_of_settings_toml(tmp_path, fake_gemini):
    """Regression: the probe once built its world from the example building's settings and sent calls with the wrong model and time-out."""
    from energyaudit.settings import load_settings
    cfg = load_settings(rp.ROOT / "config" / "settings.toml")
    run(tmp_path, "--max-calls", "1")
    sent = fake_gemini["sent_with"][0]
    assert sent == {k: cfg[k] for k in sent}
    assert sent["summary.timeout_seconds"] >= 180
    run(tmp_path, "--max-calls", "1", "--model", "other-model", "--max-tokens", "1234")
    assert fake_gemini["sent_with"][1]["summary.gemini_model"] == "other-model" and fake_gemini["sent_with"][1]["summary.max_tokens"] == 1234
