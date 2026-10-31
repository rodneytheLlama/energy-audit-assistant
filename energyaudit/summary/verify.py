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
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field

from ..analysis import BUILDING
from ..settings import Settings
from .facts import FIGURES
from .schema import check_shape

_MONTHS = "January|February|March|April|May|June|July|August|September|October|November|December"
_TIME = re.compile(r"(?<![\d:.])([01]?\d|2[0-3]):([0-5]\d)(?![\d:])")
_DATE_LONG = re.compile(rf"\b(\d{{1,2}})\s+({_MONTHS})\s+(\d{{4}})\b")
_DATE_ISO = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_NUM = re.compile(r"(?<![\w.,])(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?")
_WORDS = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen "
    "eighteen nineteen twenty".split())}
_WORDS.update({"thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90, "hundred": 100})
_WORD_RE = re.compile(r"\b(" + "|".join(w for w in _WORDS if w not in ("zero", "one")) + r")\b", re.I)
_RATIO_RE = re.compile(r"\b(double|doubled|doubling|twice|triple|tripled|treble|half|halved|quarter|third)\b", re.I)
_UNIT_AFTER = re.compile(r"^\s?(kwh|kw|mwh|mw|wh|w|%|percent|per cent)(?![a-z])", re.I)
_RATIO_PCT = re.compile(r"\d[\d,.]*\s?(?:%|percent|per cent)\s+of\s+(?:the\s+|its\s+|a\s+|an\s+)?(?:\w+\s+){0,2}?(?:baseline|typical|usual|normal)\b(?!\s+readings)", re.I)
_UNIT_CAT = {"kwh": "kwh", "kw": "kw", "%": "pct", "percent": "pct", "per cent": "pct"}
_PCT_COLS = ("coverage_pct", "load_factor_pct", "vs_baseline_pct", "peak_vs_baseline_pct", "baseload_vs_baseline_pct")
_KWH_COLS = ("total_kwh", "delta_kwh")
_KW_COLS = ("avg_kw", "min_kw", "peak_kw", "night_baseload_kw")
_MONTH_NUM = {m: i + 1 for i, m in enumerate(_MONTHS.split("|"))}


@dataclass
class NumberHit:
    text: str
    field: str
    kind: str                 # number | time | date | word | ratio
    supported: bool
    detail: str = ""


@dataclass
class Verification:
    ok: bool = True
    problems: list[str] = field(default_factory=list)
    numbers: list[NumberHit] = field(default_factory=list)

    @property
    def n_numbers(self) -> int:
        return len(self.numbers)

    @property
    def n_unsupported(self) -> int:
        return sum(1 for n in self.numbers if not n.supported)

    def to_dict(self) -> dict:
        return {"ok": self.ok, "problems": self.problems, "n_numbers": self.n_numbers, "n_unsupported": self.n_unsupported,
                "numbers": [n.__dict__ for n in self.numbers]}


# --------------------------------------------------------------------------- permitted numbers
TYPICAL_COLS = ("baseline_kwh", "baseline_peak_kw", "baseline_baseload_kw")
_TYPICAL_CUE = re.compile(r"\b(typical|typically|usual|usually|normal|normally|baseline|expected|comparable|similar|ordinary)\b", re.I)


def _add(bag: set[float], *vals) -> None:
    for v in vals:
        if v is not None:
            bag.add(abs(float(v)))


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
    for g in conn.execute("SELECT intervals FROM data_gaps WHERE day=?", (day,)):
        _add(base, g["intervals"], g["intervals"] * settings.interval_hours)
    n_crit = sum(1 for a in anomalies.values() if a["severity"] == "critical")
    n_warn = sum(1 for a in anomalies.values() if a["severity"] == "warning")
    _add(base, len(anomalies), n_crit, n_warn, settings["analysis.baseline_days"], settings["analysis.min_baseline_days"],
         settings["data.min_coverage_pct"], settings["data.interval_minutes"])
    _add(cat["pct"], settings["data.min_coverage_pct"])
    # the anomaly-level numbers are not global: a note may quote only its own flag (plus the building figures above)
    return {"base": base, "typ": typ, "cat": cat, "cat_typ": cat_typ, "times": times, "anomalies": anomalies, "row": dict(row), "gaps": dict(gaps),
            "meters": len(meter_rows), "meter_rows": [dict(r) for r in meter_rows]}


def _supported(value: float, decimals: int, bag: set[float]) -> bool:
    """A figure is supported when it equals a database figure *as written*.

    Whole numbers (no decimal point) must match a database figure that really is whole (counts, intervals, hours);
    anything else must be copied to its decimal places.  Rounding 2,529.7 to 2,530 is rejected: with hundreds of
    figures in play, a rounded number would match something by coincidence and hide an invented figure."""
    v = abs(value)
    if decimals == 0:
        return any(float(a).is_integer() and a == v for a in bag)
    return any(round(a, decimals) == round(v, decimals) for a in bag)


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


def _sentences(text: str) -> list[str]:
    return [x for x in re.split(r"(?<=[.!?])\s+", text) if x.strip()]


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


_DIR_UP = re.compile(r"\b(above|higher|more than|over|exceed\w*|up on|increase\w*)\b", re.I)
_DIR_DOWN = re.compile(r"\b(below|lower|less than|under|down on|decrease\w*|reduced?)\b", re.I)
_NO_GAPS = re.compile(r"\b(no (data )?gaps?|no missing|complete|fully complete|full coverage|all (expected )?readings (were )?(received|present)|nothing (was )?missing)\b", re.I)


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

    # ---- status -----------------------------------------------------------
    n_crit = sum(1 for a in p["anomalies"].values() if a["severity"] == "critical")
    n_warn = len(p["anomalies"]) - n_crit
    want = "alert" if n_crit else "attention" if n_warn else "normal"
    if summary["status"] != want:
        v.problems.append(f"status is '{summary['status']}' but the database shows {n_crit} critical and {n_warn} warning flag(s), "
                          f"so it must be '{want}'.")

    # ---- prose fields -----------------------------------------------------
    texts = {"headline": summary["headline"], "overview": summary["overview"], "data_quality": summary["data_quality"]}
    for i, a in enumerate(summary["actions"]):
        texts[f"actions[{i}]"] = a
    for name, t in texts.items():
        v.numbers.extend(check_text(t, name, day, p["base"], p["times"], p["typ"], p["cat"], p["cat_typ"]))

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
        v.numbers.extend(check_text(n["note"], f"anomaly_notes[{i}] (flag #{aid})", day,
                                    p["base"] | info["nums"], p["peak_time_set"] | info["times"], p["typ"] | info["typ"],
                                    {c: p["cat"][c] | info["cat"][c] for c in p["cat"]}, {c: p["cat_typ"][c] | info["cat_typ"][c] for c in p["cat"]}))
    missing = [aid for aid, a in p["anomalies"].items() if a["severity"] == "critical" and aid not in covered]
    if missing:
        v.problems.append("Critical flag(s) not described: " + ", ".join(f"#{m}" for m in missing) + ".")

    # ---- claims -----------------------------------------------------------
    gaps_exist = p["gaps"]["n"] > 0 or row["coverage_pct"] < 99.95
    if gaps_exist and _NO_GAPS.search(summary["data_quality"]):
        v.problems.append("data_quality says the data is complete, but the database records missing readings.")
    if not gaps_exist and re.search(r"\b(missing|gap|incomplete)\b", summary["data_quality"], re.I) \
            and not re.search(r"\b(no|not|without)\b", summary["data_quality"], re.I):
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

    bad = [n for n in v.numbers if not n.supported]
    for n in bad:
        v.problems.append(f"Unsupported {n.kind} in {n.field}: {n.detail}.")
    v.ok = not v.problems
    return v


def feedback_text(v: Verification) -> str:
    return "Your previous summary failed verification against the database:\n- " + "\n- ".join(v.problems[:12]) + \
        "\nRewrite it using ONLY numbers copied from the fact sheet. Do not compute, estimate or round new numbers."
