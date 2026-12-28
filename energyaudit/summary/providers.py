"""Summary writers.  Each takes the fact sheet and returns a dict with the fixed summary fields.

template   deterministic, no network; the control condition and the safe fallback
claude     Anthropic Messages API, structured output via a forced tool call (schema in schema.py)
gemini     Google Gemini API (generateContent), structured output via a response schema (same schema.py)
simulated  a stand-in that writes fluent prose and makes *seeded, realistic* numeric mistakes.
           It exists so the verifier and the retry loop can be tested without an API key or cost.
           It is NOT evidence about any real model.
"""
# WHERE THIS FITS: the WAITERS (station 6). A 'provider' is anything that can write the daily summary. All three
# below do the same job: take the FACT SHEET (facts.py) and return a dict shaped like the fixed form (schema.py).
# Because they all return the same shape, the rest of the system does not care which one wrote the text.
# IMPORTANT: no writer is trusted. Whatever it returns is checked by verify.py before anyone sees it.
from __future__ import annotations

import hashlib
import json
import os
import random
import re
import time
import urllib.error
import urllib.request
import zlib
from dataclasses import dataclass, field

from ..anomalies import RULES
from ..settings import Settings
from .schema import MAX_ACTIONS, SUMMARY_SCHEMA


@dataclass
class ProviderResult:
    summary: dict
    model: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    notes: list[str] = field(default_factory=list)


class ProviderError(RuntimeError):
    pass


# Fetch one figure from the fact sheet (value + ready-made text), or None if that figure does not exist today.
def _fig(facts: dict, key: str) -> dict | None:
    return facts["figures"].get(key)


# '1 warning' vs '2 warnings': a tiny helper so sentences read naturally.
def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


# The day's energy when readings are missing: "recorded X kWh, total between L and H kWh". Used by the template and the simulated writer.
def _range_phrase(er: dict, short: bool = False) -> str:
    if er["bounded"]:
        return f"between {er['low_text']} and {er['high_text']} kWh"
    return f"at least {er['low_text']} kWh (incomplete)" if short else f"at least {er['low_text']} kWh (incomplete: no upper bound could be computed)"


# How the day compares with typical when the energy is a range: the typical level inside the range means no direction can be given.
def _range_vs_typical(er: dict, f: dict, base: dict | None) -> str | None:
    if not base:
        return None
    b = base["value"]
    if not er["bounded"]:
        return f"The typical {f['day_type']} level is {base['text']} kWh, but the total is incomplete, so no comparison is made."
    if er["low"] <= b <= er["high"]:
        return (f"The typical {f['day_type']} level of {base['text']} kWh lies inside that range, so the day cannot be called above or "
                "below typical.")
    return f"The typical {f['day_type']} level is {base['text']} kWh, which is {'above' if b > er['high'] else 'below'} that whole range."


# A writer given the SAME fact sheet but without the day's energy range: what snapshots 1-11 gave their writers. Used by the real-model
# probe (eval/run_uncertainty_eval.py) to ask "does the model hedge about missing data when it is not handed the range?"
class FactsWithoutRange:
    def __init__(self, inner):
        self._inner = inner

    def __getattr__(self, name):                    # name, model, ... come from the wrapped writer
        return getattr(self._inner, name)

    def generate(self, facts, settings, feedback=None, attempt=1):
        return self._inner.generate({**facts, "energy_range": None}, settings, feedback, attempt)


# =========================================================================== template
# The FORM LETTER: fixed sentences with blanks filled from the fact sheet ('The building used [X] kWh...').
# It cannot invent a number because it only pastes in numbers it was given, so it is both the safe fallback when
# the AI fails and the 'control' we compare the AI against in the reader study.
class TemplateProvider:
    name = "template"
    model = None

    # Build each box of the form in turn: headline (depends on whether there are critical/warning flags),
    # overview (energy, comparison with typical, peak, overnight baseload), key figures, a note per flag,
    # data-quality sentence, and a de-duplicated list of suggested actions.
    def generate(self, facts: dict, settings: Settings, feedback: str | None = None, attempt: int = 1) -> ProviderResult:
        f = facts
        tot, pct, base = _fig(f, "total_kwh"), _fig(f, "vs_baseline_pct"), _fig(f, "baseline_kwh")
        c = f["counts"]
        er = f.get("energy_range")
        used = f"the building used {tot['text']} kWh" if not er else f"recorded {tot['text']} kWh; day total {_range_phrase(er, short=True)}"
        if c["critical"]:
            head = f"{f['date_text']}: {_plural(c['critical'], 'critical alert')} to review; {used}."
        elif c["warning"]:
            head = f"{f['date_text']}: {_plural(c['warning'], 'warning')} to review; {used}."
        elif pct and base and not er:
            head = f"{f['date_text']}: a normal {f['day_type']}, using {tot['text']} kWh."
        else:
            head = f"{f['date_text']}: {used}."
        parts = []
        if er:
            parts.append(f"The building recorded {tot['text']} kWh, but {er['cause_text']}, so the day's total was {_range_phrase(er)}.")
            s = _range_vs_typical(er, f, base)
            if s:
                parts.append(s)
        elif pct and base:
            dirw = {"above": "above", "below": "below", "level": "in line with"}[pct["direction"]]
            if pct["direction"] == "level":
                parts.append(f"The building used {tot['text']} kWh, in line with the typical {f['day_type']} level of {base['text']} kWh.")
            else:
                parts.append(f"The building used {tot['text']} kWh, {pct['text']}% {dirw} the typical {f['day_type']} level of {base['text']} kWh.")
        else:
            parts.append(f"The building used {tot['text']} kWh. There is not yet enough history to compare this with a typical "
                         f"{f['day_type']} ({f['baseline_days_used']} comparable days so far, at least "
                         f"{settings['analysis.min_baseline_days']} needed).")
        pk, bp = _fig(f, "peak_kw"), _fig(f, "baseline_peak_kw")
        if pk:
            s = f"Peak demand was {pk['text']} kW at {f['peak_time']}"
            s += f", against a typical peak of {bp['text']} kW." if bp else "."
            parts.append(s)
        nb, bb = _fig(f, "night_baseload_kw"), _fig(f, "baseline_baseload_kw")
        if nb:
            parts.append(f"Overnight demand averaged {nb['text']} kW" + (f" (typically {bb['text']} kW)." if bb else "."))
        # Building context, when there is any (see insight.py): the largest meter of the day, then the newest KPLC bills. Each is one
        # sentence built only from fact-sheet text; both are left out if they would push the overview past its length limit.
        extra = []
        if f.get("top_meters"):
            t1 = f["top_meters"][0]
            extra.append(f"The largest consumer was {t1['meter']} ({t1['meter_id']}), using {t1['total_kwh_text']} kWh, {t1['share_text']}% of the building total.")
        bl = f.get("billing")
        if bl:
            fl = f"{bl['flagged']} flagged for review" if bl["flagged"] else "none flagged for review"
            extra.append(f"The latest KPLC bills on file cover {bl['meters']} meters: {bl['units_text']} kWh billed, KES {bl['amount_text']}, {fl}.")
        for s in extra:
            if len(" ".join(parts + [s])) <= 700:
                parts.append(s)
        figs = [{"key": k, "value": f["figures"][k]["value"]} for k in
                ("total_kwh", "baseline_kwh", "peak_kw", "baseline_peak_kw", "night_baseload_kw", "coverage_pct") if k in f["figures"]]
        notes = [{"anomaly_id": a["id"], "note": a["message"]} for a in f["anomalies"] if a["severity"] == "critical" or c["anomalies"] <= 6]
        notes = notes[:12]
        cov = _fig(f, "coverage_pct")
        if c["missing_intervals"] or (cov and cov["value"] < 99.95):
            dq = f"{cov['text']}% of the expected readings were received"
            if c["missing_intervals"]:
                dq += f"; {c['missing_intervals']} readings are missing across {_plural(c['gap_periods'], 'period')}"
            dq += "."
            if er:
                dq += f" Cause: {er['cause_text']}."
        else:
            dq = "All expected readings were received."
        acts: list[str] = []
        for a in f["anomalies"]:
            adv = RULES[a["rule"]]["advice"]
            if adv not in acts:
                acts.append(adv)
        if not acts:
            acts = ["No action needed."]
        return ProviderResult({"headline": head, "status": f["status"], "overview": " ".join(parts), "key_figures": figs,
                               "anomaly_notes": notes, "data_quality": dq, "actions": acts[:MAX_ACTIONS]})


# =========================================================================== claude
# The instructions given to the real AI. The numbered rules are the heart of the 'no invented numbers' promise:
# copy every number exactly, no calculating or rounding differently, no vague ratio words like 'double', cover
# every critical flag, respect the direction of a difference. Even so, the AI is only ASKED to obey; verify.py
# is what actually ENFORCES it.
SYSTEM_PROMPT = """You write the daily energy report for the facilities team of a university building.

You receive a FACT SHEET (JSON) computed from smart-meter data. Write the report by calling the submit_summary tool.

Rules that cannot be relaxed:
1. Every number you write (energy, demand, percentages, counts, hours, times) must be copied exactly from the fact sheet. Never calculate, estimate, round differently, convert units, or infer a new number. If a number you want is not in the fact sheet, describe it in words without a number.
2. Do not mention any date other than the report date. Do not use words such as double, twice, half or triple.
3. Copy `status` exactly. Describe every critical flag by its id in anomaly_notes (warnings are optional). Use only ids that exist.
4. `vs_baseline_pct` and `delta_kwh` are magnitudes; their `direction` field says above or below typical. Respect it.
5. Describe data quality honestly: mention gaps when counts.missing_intervals > 0 or coverage is below 100%.
6. The fact sheet may also contain `top_meters` (the largest meters of the day) and `billing` (the newest KPLC bills added up). You may add at most one short sentence about each to the overview, only when it helps. Copy meter names and IDs exactly as written and use the `*_text` values for numbers; never shorten or reformat a meter name. Do not mention account numbers or any bill figure that is not in `billing`.
7. If the fact sheet has an `energy_range` (readings were missing), the day's energy is NOT the recorded figure: state that it was between `low_text` and `high_text` kWh (or "at least" `low_text` kWh when `high_text` is null), say the recorded amount is only what was received, and give the cause in `cause_text` without turning it into a certainty (when it says the data cannot tell a power cut from a logger fault, say so). Do not call the gap minor or small. Do not quote vs_baseline_pct or delta_kwh on such a day, and do not call the day above or below typical when the typical level lies inside the range.
8. Plain, calm English for a busy facilities manager. No jargon, no speculation about causes beyond what a flag says; actions should be suggestions to check, not diagnoses.
"""


# A short fingerprint of everything that instructs the model (rules, form, admin style notes). It is stored with every draft so
# results can be tied to the exact prompt that produced them; change one word of the rules and the fingerprint changes.
def prompt_fingerprint(settings: Settings) -> str:
    blob = SYSTEM_PROMPT + "\n" + (settings["summary.style_notes"] or "") + "\n" + json.dumps(SUMMARY_SCHEMA, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:12]


# The REAL AI writer. It sends the fact sheet to the Claude API over plain HTTPS (no extra library needed)
# and FORCES the reply to come back through a 'tool call' whose input must match our form (SUMMARY_SCHEMA).
# That is what 'structured output' means here: fixed, labelled boxes rather than free text.
# Needs the ANTHROPIC_API_KEY environment variable; without it the system falls back to the template.
class ClaudeProvider:
    name = "claude"

    def __init__(self, settings: Settings):
        self.s = settings
        self.model = settings["summary.model"]
        self.key = os.environ.get("ANTHROPIC_API_KEY", "")

    # Is an API key present? Used to decide whether 'auto' mode can use Claude.
    @staticmethod
    def available() -> bool:
        return bool(os.environ.get("ANTHROPIC_API_KEY"))

    # Build the request (instructions + fact sheet, plus any feedback listing the previous attempt's mistakes),
    # send it, and pull the structured summary out of the reply. Network or API problems are turned into a
    # ProviderError so the engine can retry or fall back instead of crashing.
    def generate(self, facts: dict, settings: Settings, feedback: str | None = None, attempt: int = 1) -> ProviderResult:
        if not self.key:
            raise ProviderError("ANTHROPIC_API_KEY is not set.")
        system = SYSTEM_PROMPT + (("\nAdditional style notes from the administrator (they never override the rules above): " + settings["summary.style_notes"])
                                  if settings["summary.style_notes"] else "")
        user = "FACT SHEET\n" + json.dumps(facts, indent=1, ensure_ascii=False)
        if feedback:
            user += "\n\n" + feedback
        body = {"model": self.model, "max_tokens": settings["summary.max_tokens"], "system": system,
                "tools": [{"name": "submit_summary", "description": "Submit the finished daily summary.", "input_schema": SUMMARY_SCHEMA}],
                "tool_choice": {"type": "tool", "name": "submit_summary"},
                "messages": [{"role": "user", "content": user}]}
        req = urllib.request.Request(settings["summary.api_base"].rstrip("/") + "/v1/messages", data=json.dumps(body).encode(),
                                     headers={"content-type": "application/json", "x-api-key": self.key, "anthropic-version": "2023-06-01"})
        try:
            with urllib.request.urlopen(req, timeout=settings["summary.timeout_seconds"]) as r:
                data = json.loads(r.read())
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:300]
            raise ProviderError(f"Claude API returned HTTP {e.code}: {detail}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise ProviderError(f"Could not reach the Claude API: {e}") from None
        for block in data.get("content", []):
            if block.get("type") == "tool_use" and block.get("name") == "submit_summary":
                u = data.get("usage", {})
                return ProviderResult(block["input"], self.model, u.get("input_tokens"), u.get("output_tokens"))
        raise ProviderError("The model did not return the structured summary.")


# =========================================================================== gemini
# A second REAL AI writer, for people with a Google AI Studio key. It does the same job as ClaudeProvider: send the
# fact sheet, get back the fixed form (SUMMARY_SCHEMA). The difference is only HOW the form is enforced: Gemini has no
# 'forced tool call'; instead the request carries the schema and asks for a JSON reply that matches it.
# The key is read from GEMINI_API_KEY (or GOOGLE_API_KEY) and travels only in a header, never in the URL or body.
# Whatever comes back is still untrusted: the engine runs check_shape + verify_summary exactly as for any other writer.
GEMINI_KEY_VARS = ("GEMINI_API_KEY", "GOOGLE_API_KEY")


def _gemini_key() -> str:
    for v in GEMINI_KEY_VARS:
        if os.environ.get(v):
            return os.environ[v]
    return ""


class GeminiProvider:
    name = "gemini"

    def __init__(self, settings: Settings):
        self.s = settings
        self.model = settings["summary.gemini_model"]
        self.key = _gemini_key()

    @staticmethod
    def available() -> bool:
        return bool(_gemini_key())

    # Two spellings of 'reply as JSON matching this schema'. Google's current docs use responseFormat.text; the older
    # responseMimeType/responseJsonSchema pair is kept as a fallback in case the server rejects the first.
    # summary.gemini_thinking ('' = the model's default, else minimal/low/medium/high) is sent as generationConfig.thinkingConfig.thinkingLevel.
    # A low level shortens the wait and keeps the reply inside the token limit, which matters on a busy free tier.
    @staticmethod
    def _formats(max_tokens: int, thinking: str = "") -> list[dict]:
        cfgs = [{"maxOutputTokens": max_tokens, "temperature": 0.2,
                 "responseFormat": {"text": {"mimeType": "APPLICATION_JSON", "schema": SUMMARY_SCHEMA}}},
                {"maxOutputTokens": max_tokens, "temperature": 0.2,
                 "responseMimeType": "application/json", "responseJsonSchema": SUMMARY_SCHEMA}]
        if thinking:
            for c in cfgs:
                c["thinkingConfig"] = {"thinkingLevel": thinking}
        return cfgs

    # Free keys are rate limited (HTTP 429) and busy servers answer 503. Wait and try again a few times before giving up, so a
    # rate limit does not get recorded as a failed summary. Two refinements (snapshot 13): when the server says how long to wait
    # (retryDelay in the 429 body) that is the wait used, and when the body says the DAILY quota is spent, waiting minutes cannot
    # help, so the call fails at once with the server's own message instead of burning more requests. Set RETRIES = 0 to turn this off.
    RETRIES = 3
    BACKOFF_SECONDS = 8
    MAX_WAIT_SECONDS = 90

    @staticmethod
    def _daily_quota_spent(body: str) -> bool:
        b = body.lower()
        return "perday" in b or "per day" in b or "daily" in b

    @staticmethod
    def _retry_delay(body: str) -> float | None:
        m = re.search(r'"retryDelay"\s*:\s*"([0-9.]+)s"', body)
        return float(m.group(1)) if m else None

    attempts = 0     # HTTP requests sent by this process (every try, successful or not): a free key's daily quota is counted in requests

    def _post(self, url: str, body: dict, timeout: int) -> dict:
        req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                     headers={"content-type": "application/json", "x-goog-api-key": self.key})
        for k in range(self.RETRIES + 1):
            GeminiProvider.attempts += 1
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    return json.loads(r.read())
            except urllib.error.HTTPError as e:
                if e.code not in (429, 503):
                    raise
                text = e.read().decode(errors="replace")
                if e.code == 429 and self._daily_quota_spent(text):
                    raise ProviderError("Gemini API returned HTTP 429: the DAILY quota for this key and model is spent "
                                        "(it resets once a day; another model name has its own quota). Server said: "
                                        + " ".join(text.split())[:300]) from None
                if k >= self.RETRIES:
                    raise ProviderError(f"Gemini API returned HTTP {e.code}: " + " ".join(text.split())[:300]) from None
                wait = self._retry_delay(text)
                time.sleep(min(self.MAX_WAIT_SECONDS, wait if wait is not None else self.BACKOFF_SECONDS * (2 ** k)))

    def generate(self, facts: dict, settings: Settings, feedback: str | None = None, attempt: int = 1) -> ProviderResult:
        if not self.key:
            raise ProviderError("GEMINI_API_KEY is not set.")
        system = SYSTEM_PROMPT + "\nThere is no tool to call here: reply with one JSON object that matches the required schema."
        if settings["summary.style_notes"]:
            system += "\nAdditional style notes from the administrator (they never override the rules above): " + settings["summary.style_notes"]
        user = "FACT SHEET\n" + json.dumps(facts, indent=1, ensure_ascii=False)
        if feedback:
            user += "\n\n" + feedback
        url = f"{settings['summary.gemini_api_base'].rstrip('/')}/v1beta/models/{self.model}:generateContent"
        data = None
        for i, cfg in enumerate(self._formats(settings["summary.max_tokens"], settings["summary.gemini_thinking"])):
            body = {"systemInstruction": {"parts": [{"text": system}]},
                    "contents": [{"role": "user", "parts": [{"text": user}]}], "generationConfig": cfg}
            try:
                data = self._post(url, body, settings["summary.timeout_seconds"])
                break
            except urllib.error.HTTPError as e:
                detail = e.read().decode(errors="replace")[:300]
                if e.code == 400 and i == 0:        # maybe the server does not know the newer field names: try the older ones once
                    continue
                raise ProviderError(f"Gemini API returned HTTP {e.code}: {detail}") from None
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                raise ProviderError(f"Could not reach the Gemini API: {e}") from None
        cands = (data or {}).get("candidates") or []
        if not cands:
            why = ((data or {}).get("promptFeedback") or {}).get("blockReason", "no candidates returned")
            raise ProviderError(f"Gemini returned no answer ({why}).")
        c = cands[0]
        text = "".join(p.get("text", "") for p in (c.get("content") or {}).get("parts", []) if not p.get("thought"))
        if not text.strip():
            raise ProviderError(f"Gemini returned no text (finish reason: {c.get('finishReason', 'unknown')}).")
        try:
            summary = json.loads(text)
        except json.JSONDecodeError:
            why = " The reply was cut off: raise summary.max_tokens." if c.get("finishReason") == "MAX_TOKENS" else ""
            raise ProviderError("Gemini did not return valid JSON." + why) from None
        u = data.get("usageMetadata", {})
        # 'gemini-flash-latest' is an alias, so record the version that actually answered (modelVersion) when the server says.
        return ProviderResult(summary, data.get("modelVersion") or self.model, u.get("promptTokenCount"), u.get("candidatesTokenCount"))


# =========================================================================== simulated
# The PRACTICE DUMMY. It writes fluent sentences but deliberately makes realistic number mistakes (a drifted
# figure, an invented saving, a swapped peak, a wrong status, a made-up flag...). Its purpose is to exercise
# verify.py and the retry loop without an API key or cost. It tells us how good the CHECKER is; it says nothing
# about how any real AI behaves. The mistakes are seeded, so results are repeatable.
class SimulatedProvider:
    """Fluent but fallible.  ``error_rate`` is the chance that a first draft contains each kind of slip."""
    name = "simulated"
    model = "simulated-writer"
    # The nine kinds of slip it can make, one per thing the verifier is supposed to catch.
    NUMBER_KINDS = ("drift", "derived", "invented", "swap", "wrong_status", "skip_critical", "ghost_flag", "false_complete", "direction")
    # The eight ways to launder uncertainty (see summary/uncertainty.py); they only change the text on a day that has a gap.
    # They are appended AFTER the older kinds, so every older kind keeps exactly the same random draws as in snapshots 7-11.
    LAUNDER_KINDS = ("omit_range", "partial_range", "point_as_total", "understated", "overclaim_cause", "wrong_cause",
                     "partial_comparison", "direction_unknown")
    KINDS = NUMBER_KINDS + LAUNDER_KINDS

    # error_rate = chance of each slip on a first draft; fix_rate = chance it repairs a slip after seeing feedback;
    # 'force' makes chosen slips happen every time (to measure the verifier slip by slip).
    def __init__(self, error_rate: float = 0.35, seed: int = 0, fix_rate: float = 0.85, force: tuple[str, ...] = ()):
        """``force`` makes the named slips happen every time on first drafts (used to measure the verifier slip by slip)."""
        self.error_rate, self.seed, self.fix_rate, self.force = error_rate, seed, fix_rate, tuple(force)

    def generate(self, facts: dict, settings: Settings, feedback: str | None = None, attempt: int = 1) -> ProviderResult:
        # Randomness is derived from the day + seed, so the same day always tempts the writer the same way, and a
        # retry sees the same temptations but may 'read the feedback' and fix them.
        rng = random.Random(zlib.crc32(f"{facts['day']}|{self.seed}".encode()))
        draws = {k: rng.random() for k in self.KINDS}           # fixed per day, so retries see the same temptations
        fixes = random.Random(zlib.crc32(f"{facts['day']}|{self.seed}|{attempt}".encode()))
        active = set()
        for k in self.KINDS:
            wants = k in self.force or draws[k] < self.error_rate / 2.5     # per-kind probability: a few kinds, not all, per day
            if wants and attempt > 1 and feedback and fixes.random() < self.fix_rate:
                wants = False                                    # the model reads the feedback and repairs it
            if wants:
                active.add(k)
        f = facts
        tot, pct, base = _fig(f, "total_kwh"), _fig(f, "vs_baseline_pct"), _fig(f, "baseline_kwh")
        pk, bp = _fig(f, "peak_kw"), _fig(f, "baseline_peak_kw")
        c = f["counts"]
        er = f.get("energy_range")
        tot_t = tot["text"]
        if "drift" in active:
            tot_t = f"{tot['value'] + 3.4:,.1f}"
        if er and not (active & set(self.LAUNDER_KINDS)):
            # a careful draft: the range, the cause, and a comparison with typical that respects the range
            ov = f"Energy use was recorded as {tot_t} kWh, but {er['cause_text']}, so the day's total was {_range_phrase(er)}."
            s = _range_vs_typical(er, f, base)
            ov += (" " + s) if s else ""
        elif er:
            L, H = er["low_text"], er["high_text"]
            cause = er["cause_text"]
            if "overclaim_cause" in active:
                cause = "a power cut hit the building"
            if "wrong_cause" in active:
                cause = "one meter stopped reporting" if er["cause"] == "building_wide" else "a power cut hit the building"
            if "omit_range" in active:
                ov = f"Energy use totalled {tot_t} kWh."
            elif "partial_range" in active:
                ov = f"Energy use could have been as high as {H or L} kWh, because {cause}."
            elif "point_as_total" in active:
                ov = f"Energy use totalled {tot_t} kWh."
            else:
                ov = f"Energy use was recorded as {tot_t} kWh, but {cause}, so the day's total was {_range_phrase(er)}."
            if "partial_comparison" in active and pct and base:
                ov += f" The recorded total is {pct['text']}% {pct['direction']} the typical level of {base['text']} kWh."
            elif "direction_unknown" in active and base:
                ov += " The day was below the typical level."
            elif base:
                ov += " " + (_range_vs_typical(er, f, base) or "")
        elif pct and base:
            direction = pct["direction"]
            if "direction" in active and direction != "level":
                direction = "below" if direction == "above" else "above"
            ov = (f"Energy use totalled {tot_t} kWh, which is {pct['text']}% {direction} what we usually see on a {f['day_type']} "
                  f"({base['text']} kWh).")
        else:
            ov = f"Energy use totalled {tot_t} kWh. There is not enough history yet for a like-for-like comparison."
        if pk:
            peak_v = bp["text"] if ("swap" in active and bp) else pk["text"]
            ov += f" Demand peaked at {peak_v} kW around {f['peak_time']}."
        if "derived" in active and base:
            ov += f" That is roughly {round(100 * tot['value'] / base['value'])}% of the baseline."
        if "invented" in active:
            ov += " Switching off idle plant could have saved about 85 kWh."
        status = f["status"]
        if "wrong_status" in active:
            status = "normal" if status != "normal" else "alert"
        if c["critical"]:
            head = f"{_plural(c['critical'], 'critical issue')} flagged on {f['date_text']}."
        elif c["warning"]:
            head = f"A few things to look at on {f['date_text']}."
        else:
            head = f"A steady day on {f['date_text']}."
        notes = [{"anomaly_id": a["id"], "note": a["message"]} for a in f["anomalies"] if a["severity"] == "critical" or c["anomalies"] <= 6]
        if "skip_critical" in active:
            notes = [n for n in notes if not any(a["id"] == n["anomaly_id"] and a["severity"] == "critical" for a in f["anomalies"])][:]
        if "ghost_flag" in active:
            notes.append({"anomaly_id": 99999, "note": "A further spike was seen late in the evening."})
        cov = _fig(f, "coverage_pct")
        if c["missing_intervals"] or (cov and cov["value"] < 99.95):
            dq = f"Some readings were missing ({cov['text']}% coverage)."
            if er and not (active & set(self.LAUNDER_KINDS)):
                dq += f" Cause: {er['cause_text']}."
            elif er and "point_as_total" in active:
                dq += f" The day's total was {_range_phrase(er)}."
            elif er and "understated" in active:
                dq = f"Only a minor gap: a few readings were missing ({cov['text']}% coverage), so the total was {_range_phrase(er)}."
            if "false_complete" in active:
                dq = "The data was complete with no gaps."
        else:
            dq = "The meter data was complete for the day."
        acts = []
        for a in f["anomalies"]:
            adv = RULES[a["rule"]]["advice"]
            if adv not in acts:
                acts.append(adv)
        figs = [{"key": k, "value": f["figures"][k]["value"]} for k in ("total_kwh", "peak_kw") if k in f["figures"]]
        if "drift" in active and figs:
            figs[0]["value"] = round(figs[0]["value"] + 3.4, 1)
        return ProviderResult({"headline": head, "status": status, "overview": ov, "key_figures": figs,
                               "anomaly_notes": notes, "data_quality": dq, "actions": (acts or ["No action needed."])[:MAX_ACTIONS]},
                              self.model, notes=sorted(active))


# Pick the writer: 'auto' means Claude if its key exists, else Gemini if its key exists, else the template.
# A named provider always wins. 'simulated' is for tests only.
def make_provider(settings: Settings, name: str | None = None):
    name = name or settings["summary.provider"]
    if name == "auto":
        name = "claude" if ClaudeProvider.available() else "gemini" if GeminiProvider.available() else "template"
    if name == "claude":
        return ClaudeProvider(settings)
    if name == "gemini":
        return GeminiProvider(settings)
    if name == "simulated":
        return SimulatedProvider(error_rate=float(os.environ.get("ENERGYAUDIT_SIM_RATE", "0.35")))
    return TemplateProvider()
