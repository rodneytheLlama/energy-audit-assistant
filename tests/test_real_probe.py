"""The resumable real-model probe: saved call by call, skips finished days, stops on repeated failure, pools sessions."""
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
    state = {"n": 0, "fail_on": set(), "msg": "Gemini API returned HTTP 503: busy"}
    real = providers.TemplateProvider()

    def generate(self, facts, settings, feedback=None, attempt=1):
        state["n"] += 1
        if state["n"] in state["fail_on"] or "all" in state["fail_on"]:
            raise providers.ProviderError(state["msg"])
        return real.generate(facts, settings)

    monkeypatch.setattr(providers.GeminiProvider, "generate", generate)
    monkeypatch.setattr(providers.GeminiProvider, "__init__", lambda self, s: (setattr(self, "s", s), setattr(self, "model", "fake-model"), setattr(self, "key", "k"))[0])
    monkeypatch.setattr(rp.time, "sleep", lambda *_: None)
    return state


def run(tmp_path, *extra):
    return rp.main(["--per-condition", "1", "--pause", "0", "--out", str(tmp_path), *extra])


def test_saves_every_call_and_skips_finished_days_on_resume(tmp_path, fake_gemini):
    assert run(tmp_path) == 0
    rows = rp.load_rows(tmp_path / "probe_rows.jsonl")
    assert len(rows) == 14 and all(r["drafted"] for r in rows)          # 7 conditions x 2 variants
    first_calls = fake_gemini["n"]
    run(tmp_path)                                                        # same command again: nothing left to ask
    assert fake_gemini["n"] == first_calls
    assert len(rp.load_rows(tmp_path / "probe_rows.jsonl")) == 14


def test_failed_calls_are_kept_but_not_counted_in_rates_and_are_retried_later(tmp_path, fake_gemini):
    fake_gemini["fail_on"] = {2, 5}
    run(tmp_path, "--variants", "range")
    agg = rp.aggregate(rp.load_rows(tmp_path / "probe_rows.jsonl"))["range"]
    assert agg["days_attempted"] == 7 and agg["drafts_returned"] == 5
    assert sum(agg["availability_failures"].values()) == 2
    assert agg["all_drafted_days"]["summaries"] == 5                   # failures are out of every rate
    fake_gemini["fail_on"] = set()
    run(tmp_path, "--variants", "range")                                 # only the 2 failed days are asked again
    agg = rp.aggregate(rp.load_rows(tmp_path / "probe_rows.jsonl"))["range"]
    assert agg["drafts_returned"] == 7 and not agg["availability_failures"]


def test_stops_after_repeated_failures_and_keeps_what_it_has(tmp_path, fake_gemini, capsys):
    fake_gemini["fail_on"] = {"all"}
    run(tmp_path, "--stop-after", "3")
    rows = rp.load_rows(tmp_path / "probe_rows.jsonl")
    assert len(rows) == 3 and not any(r["drafted"] for r in rows)
    assert "STOPPED" in capsys.readouterr().out


def test_spent_daily_quota_stops_at_once(tmp_path, fake_gemini, capsys):
    fake_gemini["fail_on"] = {"all"}
    fake_gemini["msg"] = "Gemini API returned HTTP 429: the DAILY quota for this key and model is spent"
    run(tmp_path)
    assert len(rp.load_rows(tmp_path / "probe_rows.jsonl")) == 1
    assert "daily quota" in capsys.readouterr().out


def test_half_written_last_line_is_ignored(tmp_path):
    p = tmp_path / "probe_rows.jsonl"
    p.write_text(json.dumps({"variant": "range", "day": "d", "drafted": True}) + "\n{\"variant\": \"ra")
    assert len(rp.load_rows(p)) == 1


def test_rule_of_three_only_when_no_laundering(tmp_path):
    rows = [{"variant": "range", "day": f"d{i}", "condition": "building_3.5h", "has_gap": True, "drafted": True, "n_numbers": 5, "n_unsupported": 0,
             "codes": [], "mentions_gap": True, "number_only_ok": True, "error": None, "model": "m"} for i in range(30)]
    a = rp.aggregate(rows)["range"]
    assert a["rule_of_three_upper_pct"] == 10.0
    rows[0]["codes"] = ["omit_range"]
    assert rp.aggregate(rows)["range"]["rule_of_three_upper_pct"] is None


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
