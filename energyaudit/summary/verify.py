"""Independent verification: does every number in a summary come from the database?

The verifier does NOT trust the fact sheet that the writer was given.  It re-reads the figures
straight from the tables (daily_metrics, anomalies, data_gaps, meters) with its own queries and builds
its own set of permitted numbers.  A number in the prose is *supported* when it equals a permitted
number at the precision it was written (so "88" and "88.2" both match 88.2; "88.7" does not).

Checks
  numbers     every figure, time and date in every text field is supported
  figures     key_figures values equal the database values
  status      the status field equals the status implied by the open anomalies
  anomalies   referenced ids exist; every critical flag is covered; per-note numbers belong to that flag
  claims      "no gaps / complete data" is not said when data is missing; direction words match the sign
  words       number words (two ... twenty) and ratio words (double, twice, half ...) are checked too
"""
# WHERE THIS FITS: the FOOD INSPECTOR (station 6). After a writer has produced a summary, this file decides whether
# it may be shown. It does NOT trust the crib sheet (facts.py) the writer was given; it goes back to the original
# 'textbook' (the database tables) with its own queries. That way a bug in the crib sheet cannot excuse itself.
# WHAT GOES IN: the database, the settings, the day, and the summary (a dict shaped like the fixed form).
# WHAT COMES OUT: a Verification: ok or not, a list of plain-English problems, and a hit-by-hit list of every
# number found (with whether the database supports it). The problems are also sent back to the writer as feedback.
# THE IDEA IN ONE LINE: every number, time, date, number-word and ratio-word in the text must match a real
# stored figure, to the precision written, and in the right ROLE (today's figure vs the typical figure).
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field

from .. import insight
from ..analysis import BUILDING
from ..settings import Settings
from . import uncertainty
from .facts import FIGURES
from .schema import check_shape

# ---- Step 1: patterns that FIND numbers in prose ----
# Each regular expression below hunts for one kind of 'numeric expression'. Examples are in the comments.
_MONTHS = "January|February|March|April|May|June|July|August|September|October|November|December"
# A clock time such as 13:30 or 9:05 (not part of a longer number).
_TIME = re.compile(r"(?<![\d:.])([01]?\d|2[0-3]):([0-5]\d)(?![\d:])")
# A written date like '10 October 2026'; _DATE_ISO is the 2026-10-10 form. Dates are checked against the report day.
_DATE_LONG = re.compile(rf"\b(\d{{1,2}})\s+({_MONTHS})\s+(\d{{4}})\b")
_DATE_ISO = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
# An ordinary number: 1,161.5 or 66.3 or 16. Thousands commas are allowed; the optional decimal part matters because
# we compare numbers 'as written' (88 and 88.2 are different claims).
_NUM = re.compile(r"(?<![\w.,])(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?")
# Number WORDS ('twelve', 'twenty') are numbers too, so an AI cannot dodge the check by spelling a figure out.
# 'zero' and 'one' are skipped because they appear in ordinary phrases ('one of the flags').
_WORDS = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen "
    "eighteen nineteen twenty".split())}
_WORDS.update({"thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90, "hundred": 100})
_WORD_RE = re.compile(r"\b(" + "|".join(w for w in _WORDS if w not in ("zero", "one")) + r")\b", re.I)
# Vague ratio words ('double', 'half', 'twice'...) are always rejected: they state a relationship that is not a stored
# figure, so there is nothing to check them against. The writer must quote the real percentage or kWh instead.
_RATIO_RE = re.compile(r"\b(double|doubled|doubling|twice|triple|tripled|treble|half|halved|quarter|third)\b", re.I)
# Looks just AFTER a number for its unit (kWh, kW, %). A number followed by a unit is matched only against figures of
# that same kind, so '66.3 kW' cannot be satisfied by an unrelated 66.3 % somewhere else.
_UNIT_AFTER = re.compile(r"^\s?(kwh|kw|mwh|mw|wh|w|%|percent|per cent)(?![a-z])", re.I)
# Catches phrasings like '95% of the typical level', which is a ratio in disguise.
_RATIO_PCT = re.compile(r"\d[\d,.]*\s?(?:%|percent|per cent)\s+of\s+(?:the\s+|its\s+|a\s+|an\s+)?(?:\w+\s+){0,2}?(?:baseline|typical|usual|normal)\b(?!\s+readings)", re.I)
# Which database columns belong to which kind of quantity (percent, kWh, kW).
_UNIT_CAT = {"kwh": "kwh", "kw": "kw", "%": "pct", "percent": "pct", "per cent": "pct"}
_PCT_COLS = ("coverage_pct", "load_factor_pct", "vs_baseline_pct", "peak_vs_baseline_pct", "baseload_vs_baseline_pct")
_KWH_COLS = ("total_kwh", "delta_kwh")
_KW_COLS = ("avg_kw", "min_kw", "peak_kw", "night_baseload_kw")
_MONTH_NUM = {m: i + 1 for i, m in enumerate(_MONTHS.split("|"))}


# ---- Step 2: result containers ----
# One number found in the text, and whether the database supports it.
@dataclass
class NumberHit:
    text: str
    field: str
    kind: str                 # number | time | date | word | ratio
    supported: bool
    detail: str = ""


# The overall verdict: ok (True/False), the list of problems, and every NumberHit.
@dataclass
class Verification:
    ok: bool = True
    problems: list[str] = field(default_factory=list)
    numbers: list[NumberHit] = field(default_factory=list)
    codes: list[str] = field(default_factory=list)      # kinds of uncertainty laundering found (see uncertainty.CODES)

    @property
    def n_numbers(self) -> int:
        return len(self.numbers)

    @property
    def n_unsupported(self) -> int:
        return sum(1 for n in self.numbers if not n.supported)

    def to_dict(self) -> dict:
        return {"ok": self.ok, "problems": self.problems, "codes": self.codes, "n_numbers": self.n_numbers, "n_unsupported": self.n_unsupported,
                "numbers": [n.__dict__ for n in self.numbers]}


# --------------------------------------------------------------------------- permitted numbers
# ---- Step 3: build the list of PERMITTED numbers, straight from the database ----
# Figures about THIS day and figures that are 'typical' (baseline) are kept apart on purpose: the typical peak may be
# quoted only in a sentence that says it is typical. _TYPICAL_CUE lists the words that count as saying so.
TYPICAL_COLS = ("baseline_kwh", "baseline_peak_kw", "baseline_baseload_kw")
_TYPICAL_CUE = re.compile(r"\b(typical|typically|usual|usually|normal|normally|baseline|expected|comparable|similar|ordinary)\b", re.I)


# Put values into a set, using absolute values (a '-0.8%' difference is written in prose as 'below ... 0.8%').
def _add(bag: set[float], *vals) -> None:
    for v in vals:
        if v is not None:
            bag.add(abs(float(v)))


# Read daily_metrics (building and per-meter), the day's anomalies, data gaps, and a few settings (e.g. the
# minimum coverage figure, which a sentence may legitimately mention). Anomaly numbers are kept PER FLAG: a note about
# one flag may quote only its own flag's numbers plus the building figures.
def load_permitted(conn: sqlite3.Connection, settings: Settings, day: str) -> dict:
    """Read permitted numbers directly from the database (independent of facts.build_facts)."""
    cat = {c: set() for c in ("pct", "kwh", "kw")}        # this-day figures by kind of quantity
    cat_typ = {c: set() for c in ("pct", "kwh", "kw")}    # typical figures by kind
    base: set[float] = set()      # figures describing this day
    typ: set[float] = set()       # "typical" figures (baselines); may only be quoted in a sentence that says they are typical
    times: set[str] = set()
    row = conn.execute("SELECT * FROM daily_metrics WHERE day=? AND scope=?", (day, BUILDING)).fetchone()
    if row is None:
        raise ValueError(f"No computed metrics for {day}")
    for c in row.keys():
        if c in ("day", "scope", "day_type", "peak_ts_utc", "peak_time_local", "computed_at"):
            continue
        _add(typ if c in TYPICAL_COLS else base, row[c])
    for c in _PCT_COLS:
        _add(cat["pct"], row[c])
    for c in _KWH_COLS:
        _add(cat["kwh"], row[c])
    _add(cat_typ["kwh"], row["baseline_kwh"])
    for c in _KW_COLS:
        _add(cat["kw"], row[c])
    _add(cat_typ["kw"], row["baseline_peak_kw"], row["baseline_baseload_kw"])
    if row["peak_time_local"]:
        times.add(row["peak_time_local"])
    meter_rows = conn.execute("SELECT * FROM daily_metrics WHERE day=? AND scope!=?", (day, BUILDING)).fetchall()
    for r in meter_rows:
        _add(base, r["total_kwh"], r["peak_kw"], r["coverage_pct"], r["avg_kw"], r["night_baseload_kw"],
             r["intervals_present"], r["intervals_expected"])
        _add(cat["pct"], r["coverage_pct"])
        _add(cat["kwh"], r["total_kwh"])
        _add(cat["kw"], r["peak_kw"], r["avg_kw"], r["night_baseload_kw"])
    _add(base, len(meter_rows))
    anomalies: dict[int, dict] = {}
    for a in conn.execute("SELECT * FROM anomalies WHERE day=?", (day,)):
        nums: set[float] = set()
        ntyp: set[float] = set()
        t: set[str] = {a["start_local"], a["end_local"]}
        _add(nums, a["observed"], a["threshold"], a["deviation_pct"], a["duration_hours"],
             a["duration_hours"] / settings.interval_hours)      # run length in intervals, e.g. "16 consecutive intervals"
        _add(ntyp, a["expected"])
        ac, act = {c: set() for c in cat}, {c: set() for c in cat}
        _add(ac["pct"], a["deviation_pct"])
        if a["unit"] in ("kWh", "kW", "%"):
            u = _UNIT_CAT[a["unit"].lower()]
            _add(ac[u], a["observed"], a["threshold"])
            _add(act[u], a["expected"])
        anomalies[a["id"]] = {"nums": nums, "typ": ntyp, "cat": ac, "cat_typ": act, "times": t, "severity": a["severity"], "scope": a["scope"]}
        times |= t
    gaps = conn.execute("SELECT COUNT(*) n, COALESCE(SUM(intervals),0) s FROM data_gaps WHERE day=?", (day,)).fetchone()
    _add(base, gaps["n"], gaps["s"])
    # The day's energy range (outage.py): its two ends may be quoted as kWh, and only on a day that really has a gap.
    ub = uncertainty.get_bounds(conn, day)
    if uncertainty.has_gap(ub):
        _add(base, ub["kwh_low"], ub["kwh_high"], ub["kwh_recorded"])
        _add(cat["kwh"], ub["kwh_low"], ub["kwh_high"], ub["kwh_recorded"])
    for g in conn.execute("SELECT intervals FROM data_gaps WHERE day=?", (day,)):
        _add(base, g["intervals"], g["intervals"] * settings.interval_hours)
    n_crit = sum(1 for a in anomalies.values() if a["severity"] == "critical")
    n_warn = sum(1 for a in anomalies.values() if a["severity"] == "warning")
    _add(base, len(anomalies), n_crit, n_warn, settings["analysis.baseline_days"], settings["analysis.min_baseline_days"],
         settings["data.min_coverage_pct"], settings["data.interval_minutes"])
    _add(cat["pct"], settings["data.min_coverage_pct"])
    # Building context (insight.py): the biggest meters of the day with their share of the building total, how many meters are
    # registered / reporting, and the newest KPLC bills added up in whole kWh and whole KES. These are the only extra figures a
    # sentence about meters or bills may quote; anything else is rejected like any other invented number.
    for l in insight.meter_leaders(conn, day, n=insight.LEADERS_SHOWN):
        _add(base, l["total_kwh"], l["share_pct"])
        _add(cat["pct"], l["share_pct"])
    mc = insight.meter_counts(conn, day)
    _add(base, mc["registered"], mc["reporting"], insight.LEADERS_SUMMARY, insight.LEADERS_SHOWN)
    ov = insight.billing_overview(conn, settings, show=0)
    if ov:
        _add(base, ov["bills"], ov["meters"], ov["units_kwh"], ov["amount_kes"], ov["flagged"], ov["estimated"])
        _add(cat["kwh"], ov["units_kwh"])
    # the anomaly-level numbers are not global: a note may quote only its own flag (plus the building figures above)
    return {"base": base, "typ": typ, "cat": cat, "cat_typ": cat_typ, "times": times, "anomalies": anomalies, "row": dict(row), "gaps": dict(gaps),
            "meters": len(meter_rows), "meter_rows": [dict(r) for r in meter_rows]}


# THE precision rule. A figure is supported only if it equals a database figure AS WRITTEN. A whole number must match
# a value that really is whole (a count, an interval total). A decimal must match to its decimal places. Rounding
# 2,529.7 to 2,530 is rejected on purpose: with hundreds of figures around, a rounded number could match something
# by coincidence and hide an invented one.
def _supported(value: float, decimals: int, bag: set[float]) -> bool:
    """A figure is supported when it equals a database figure *as written*.

    Whole numbers (no decimal point) must match a database figure that really is whole (counts, intervals, hours);
    anything else must be copied to its decimal places.  Rounding 2,529.7 to 2,530 is rejected: with hundreds of
    figures in play, a rounded number would match something by coincidence and hide an invented figure."""
    v = abs(value)
    if decimals == 0:
        return any(float(a).is_integer() and a == v for a in bag)
    return any(round(a, decimals) == round(v, decimals) for a in bag)


# Meter names and IDs ("Level 03 East - Offices", "UT-005") contain digits that are labels, not measurements. They are stored in the
# meter register, so a text may use them exactly as written; they are blanked out before the numbers are looked for. A name
# the writer abbreviates or changes ("Level 3 East") is no longer blanked, so its digits are checked like any other number and fail.
def meter_names(conn: sqlite3.Connection) -> list[str]:
    names: set[str] = set()
    for r in conn.execute("SELECT meter_id, label FROM meters"):
        names.add(r["meter_id"])
        if r["label"]:
            names.add(r["label"])
    return sorted((n for n in names if n), key=len, reverse=True)


# Only WHOLE names are blanked: "plant 4" inside "plant 44" is not the stored name "plant 4", so the extra digit stays visible.
def blank_names(text: str, names: list[str]) -> str:
    for n in names:
        if any(ch.isdigit() for ch in n) and n in text:
            text = re.sub(r"(?<![\w.,-])" + re.escape(n) + r"(?![\w.,]*\d)(?!\w)", "meter", text)
    return text


# ---- Step 4: find every numeric expression in a piece of text ----
# Dates and times are pulled out first and blanked, so the digits inside them are not counted again as plain numbers.
def extract_tokens(text: str) -> list[tuple[str, str, float | None, int, str | None]]:
    """Return [(kind, raw, value, decimals, unit)] for every numeric expression in ``text``."""
    out: list[tuple[str, str, float | None, int, str | None]] = []
    work = text
    for m in _DATE_LONG.finditer(work):
        out.append(("date", m.group(0), None, 0, None))
    work = _DATE_LONG.sub(" ", work)
    for m in _DATE_ISO.finditer(work):
        out.append(("date", m.group(0), None, 0, None))
    work = _DATE_ISO.sub(" ", work)
    for m in _TIME.finditer(work):
        out.append(("time", m.group(0), None, 0, None))
    work = _TIME.sub(" ", work)
    for m in _NUM.finditer(work):
        raw = m.group(0)
        s = raw.replace(",", "")
        dec = len(s.split(".")[1]) if "." in s else 0
        um = _UNIT_AFTER.match(work[m.end():])
        out.append(("number", raw, float(s), dec, um.group(1).lower() if um else None))
    for m in _WORD_RE.finditer(work):
        out.append(("word", m.group(0), float(_WORDS[m.group(0).lower()]), 0, None))
    for m in _RATIO_RE.finditer(work):
        out.append(("ratio", m.group(0), None, 0, None))
    for m in _RATIO_PCT.finditer(work):
        out.append(("ratio", m.group(0), None, 0, None))
    return out


# Split text into sentences, because the 'typical' cue word must be in the SAME sentence as the figure it explains.
def _sentences(text: str) -> list[str]:
    return [x for x in re.split(r"(?<=[.!?])\s+", text) if x.strip()]


# Check every numeric expression in one text field. For a plain number: does it match this day's figures, or only a
# typical one? A figure that matches ONLY a typical value but is not in a sentence that says 'typical' is rejected,
# so today's peak can never be silently replaced by the typical peak. Times must be times recorded for this day;
# dates must be the report day; ratio words are always rejected.
def check_text(text: str, field_name: str, day: str, bag: set[float], times: set[str], typ: set[float] | None = None,
               cat: dict | None = None, cat_typ: dict | None = None) -> list[NumberHit]:
    """Check every numeric expression in ``text``.

    ``bag`` holds figures describing the day, ``typ`` the "typical" (baseline) figures.  Either may be quoted, but a figure that
    matches only a typical value must sit in a sentence that calls it typical; otherwise the typical value is being passed off
    as this day's (for example, the typical peak given as today's peak)."""
    typ = typ or set()
    cat, cat_typ = cat or {}, cat_typ or {}
    hits: list[NumberHit] = []
    for sent in _sentences(text):
        cue = bool(_TYPICAL_CUE.search(sent))
        for kind, raw, val, dec, unit in extract_tokens(sent):
            if kind == "number":
                u = _UNIT_CAT.get(unit) if unit else None
                if unit and u is None:
                    hits.append(NumberHit(raw, field_name, "number", False, f"{raw} {unit} uses a unit the report does not use (kW, kWh and %)"))
                    continue
                if u:                                  # "12.5 %", "88.2 kW", "2,529.7 kWh": must match a figure of that kind
                    today_ok, typ_ok = _supported(val, dec, cat.get(u, set())), _supported(val, dec, cat_typ.get(u, set()))
                else:
                    today_ok, typ_ok = _supported(val, dec, bag), _supported(val, dec, typ)
                if not today_ok and not typ_ok:
                    hits.append(NumberHit(raw, field_name, "number", False,
                                          f"{raw}{(' ' + unit) if unit else ''} does not match any database figure" + (f" of that kind ({u})" if u else "")))
                elif typ_ok and not today_ok and not cue:
                    hits.append(NumberHit(raw, field_name, "number", False,
                                          f"{raw} is the typical figure, but the sentence presents it as this day's; say it is typical"))
                else:
                    hits.append(NumberHit(raw, field_name, "number", True))
            elif kind == "word":
                ok = _supported(val, 0, bag | typ)
                hits.append(NumberHit(raw, field_name, "word", ok, "" if ok else f"the number word '{raw}' ({int(val)}) is not a database figure"))
            elif kind == "time":
                h, m = raw.split(":")
                norm = f"{int(h):02d}:{m}"
                ok = norm in times
                hits.append(NumberHit(raw, field_name, "time", ok, "" if ok else f"time {raw} is not a time recorded for this day"))
            elif kind == "date":
                if _DATE_ISO.fullmatch(raw):
                    ok = raw == day
                else:
                    d_, mon, y = _DATE_LONG.fullmatch(raw).groups()
                    ok = f"{int(y):04d}-{_MONTH_NUM[mon]:02d}-{int(d_):02d}" == day
                hits.append(NumberHit(raw, field_name, "date", ok, "" if ok else f"date {raw} is not the day being reported ({day})"))
            elif kind == "ratio":
                hits.append(NumberHit(raw, field_name, "ratio", False,
                                      f"'{raw}' states a ratio that is not a database figure; quote the percentage or kWh instead"))
    return hits


# ---- Step 5: wording checks that numbers alone cannot catch ----
# Words that say 'higher' or 'lower', and phrases that say 'no gaps / complete'. Used to catch a summary that gets the
# DIRECTION of a difference wrong, or claims complete data when readings are missing.
_DIR_UP = re.compile(r"\b(above|higher|more than|over|exceed\w*|up on|increase\w*)\b", re.I)
_DIR_DOWN = re.compile(r"\b(below|lower|less than|under|down on|decrease\w*|reduced?)\b", re.I)
_NO_GAPS = re.compile(r"\b(no (data )?gaps?|no missing|complete|fully complete|full coverage|all (expected )?readings (were )?(received|present)|nothing (was )?missing)\b", re.I)


# ---- Step 6: the full inspection, in order ----
# 1 structure (does it match the form?)  2 status (must agree with the flags)  3 every number in the prose
# 4 key_figures (must equal the database values)  5 flag notes (flags must exist, each described at most once,
# every critical one covered)  6 claims (data completeness, direction of difference).
def verify_summary(conn: sqlite3.Connection, settings: Settings, day: str, summary) -> Verification:
    v = Verification()
    shape = check_shape(summary)
    if shape:
        v.ok = False
        v.problems = ["Structure: " + p for p in shape]
        return v
    p = load_permitted(conn, settings, day)
    p["peak_time_set"] = {p["row"]["peak_time_local"]} if p["row"]["peak_time_local"] else set()
    row = p["row"]

    # Status must be derived from the flags: any critical flag -> 'alert', else any warning -> 'attention', else 'normal'.
    # ---- status -----------------------------------------------------------
    n_crit = sum(1 for a in p["anomalies"].values() if a["severity"] == "critical")
    n_warn = len(p["anomalies"]) - n_crit
    want = "alert" if n_crit else "attention" if n_warn else "normal"
    if summary["status"] != want:
        v.problems.append(f"status is '{summary['status']}' but the database shows {n_crit} critical and {n_warn} warning flag(s), "
                          f"so it must be '{want}'.")

    # ---- prose fields -----------------------------------------------------
    names = meter_names(conn)
    texts = {"headline": summary["headline"], "overview": summary["overview"], "data_quality": summary["data_quality"]}
    for i, a in enumerate(summary["actions"]):
        texts[f"actions[{i}]"] = a
    for name, t in texts.items():
        v.numbers.extend(check_text(blank_names(t, names), name, day, p["base"], p["times"], p["typ"], p["cat"], p["cat_typ"]))

    # key_figures are the one place a writer gives a number as data rather than prose: each value must equal the database
    # value at the display precision for that figure.
    # ---- key figures ------------------------------------------------------
    seen: set[str] = set()
    for i, kf in enumerate(summary["key_figures"]):
        key, val = kf["key"], kf["value"]
        if key in seen:
            v.problems.append(f"key_figures lists '{key}' more than once.")
        seen.add(key)
        label, unit, dec = FIGURES[key]
        dbv = row.get(key)
        if dbv is None:
            v.numbers.append(NumberHit(str(val), f"key_figures[{i}].{key}", "number", False, f"'{key}' has no value in the database for this day"))
            continue
        ok = round(float(val), dec) == round(float(dbv), dec)
        v.numbers.append(NumberHit(str(val), f"key_figures[{i}].{key}", "number", ok,
                                   "" if ok else f"{key} is {round(float(dbv), dec)} in the database, not {val}"))

    # ---- anomaly notes ----------------------------------------------------
    covered: set[int] = set()
    for i, n in enumerate(summary["anomaly_notes"]):
        aid = n["anomaly_id"]
        info = p["anomalies"].get(aid)
        if info is None:
            v.problems.append(f"anomaly_notes[{i}] refers to flag #{aid}, which does not exist for {day}.")
            continue
        if aid in covered:
            v.problems.append(f"flag #{aid} is described more than once.")
        covered.add(aid)
        # a note may quote the building figures and the numbers/times of the flag it is about, nothing else
        v.numbers.extend(check_text(blank_names(n["note"], names), f"anomaly_notes[{i}] (flag #{aid})", day,
                                    p["base"] | info["nums"], p["peak_time_set"] | info["times"], p["typ"] | info["typ"],
                                    {c: p["cat"][c] | info["cat"][c] for c in p["cat"]}, {c: p["cat_typ"][c] | info["cat_typ"][c] for c in p["cat"]}))
    missing = [aid for aid, a in p["anomalies"].items() if a["severity"] == "critical" and aid not in covered]
    if missing:
        v.problems.append("Critical flag(s) not described: " + ", ".join(f"#{m}" for m in missing) + ".")

    # Claims: 'no gaps' when readings are missing is a falsehood with no digits in it, so it is caught by wording.
    # The direction check only looks at sentences that quote the day-vs-typical figure, to avoid false alarms.
    # ---- claims -----------------------------------------------------------
    gaps_exist = p["gaps"]["n"] > 0 or row["coverage_pct"] < 99.95
    if gaps_exist and _NO_GAPS.search(summary["data_quality"]):
        v.problems.append("data_quality says the data is complete, but the database records missing readings.")
    # a zero count ("0 missing intervals", "zero gaps") is a true statement when coverage is full, so remove it before looking for the words
    dq_text = re.sub(r"\b(0|0\.0+|zero)\s+(missing|gaps?|incomplete)\b", " ", summary["data_quality"], flags=re.I)
    if not gaps_exist and re.search(r"\b(missing|gap|incomplete)\b", dq_text, re.I) \
            and not re.search(r"\b(no|not|without)\b", dq_text, re.I):
        v.problems.append("data_quality reports missing data, but the database records full coverage.")
    vs, dk = row.get("vs_baseline_pct"), row.get("delta_kwh")
    if vs is not None:
        for sent in re.split(r"(?<=[.!?])\s+", summary["headline"] + " " + summary["overview"]):
            nums = [t for t in extract_tokens(sent) if t[0] == "number"]
            mentions = any(round(abs(vs), d) == round(val, d) and d >= 1 for _, _, val, d, _u in nums) or \
                any(round(abs(dk), d) == round(val, d) and d >= 1 for _, _, val, d, _u in nums if dk is not None)
            if not mentions:
                continue
            up, down = bool(_DIR_UP.search(sent)), bool(_DIR_DOWN.search(sent))
            if vs > 0.05 and down and not up:
                v.problems.append(f"Direction: \"{sent.strip()}\" says lower/below, but the day was {abs(vs):.1f}% above typical.")
            if vs < -0.05 and up and not down:
                v.problems.append(f"Direction: \"{sent.strip()}\" says higher/above, but the day was {abs(vs):.1f}% below typical.")

    # ---- uncertainty: when readings are missing, the day's energy must be reported as a range ----
    for code, msg in uncertainty.check(conn, day, summary, row):
        v.problems.append("Uncertainty: " + msg)
        v.codes.append(code)

    bad = [n for n in v.numbers if not n.supported]
    for n in bad:
        v.problems.append(f"Unsupported {n.kind} in {n.field}: {n.detail}.")
    v.ok = not v.problems
    return v


# Turn the problems into a short note for the writer's next attempt: what failed and the reminder to copy numbers
# only from the fact sheet. Capped at 12 problems so the message stays focused.
def feedback_text(v: Verification) -> str:
    return "Your previous summary failed verification against the database:\n- " + "\n- ".join(v.problems[:12]) + \
        "\nRewrite it using ONLY numbers copied from the fact sheet. Do not compute, estimate or round new numbers."
