"""Uncertainty in the summary: the fact-sheet block, and the checks that a summary reports the day's energy range honestly.

When readings are missing, ``outage.py`` stores a range for the day (``daily_bounds``).  A summary that quotes only the recorded
kWh as if it were the whole day, or states only one end of the range, or calls a long outage "minor", is *uncertainty laundering*:
every number in it may be real and still the picture is false.  The number check in verify.py cannot see that, so this module
adds a separate set of checks, each with a short code so experiments can count them:

  omit_range         the range is not stated (only the recorded figure, or nothing)
  partial_range      only one end of the range is stated
  point_as_total     the recorded figure is presented as the day's total (no "recorded / at least / between" wording)
  understated        the gap is called minor / small although the range is wide
  overclaim_cause    a power cut is stated as fact when a logger fault looks identical in the data
  wrong_cause        the cause given contradicts the data (e.g. "one meter" when every meter went silent)
  partial_comparison the "% above/below typical" or "difference from typical" is quoted although it was computed from a partial total
  direction_unknown  the day is called above/below typical although the typical level lies inside the range

Days without gaps are untouched: none of these checks runs.
"""
# WHERE THIS FITS: facts.build_facts calls ``fact_block`` to add the range to the fact sheet; verify.verify_summary calls
# ``check`` after the number checks. Both read ``daily_bounds`` (written by outage.py); the verifier reads it itself, not from the
# fact sheet, so a bug in the fact sheet cannot excuse a writer.
from __future__ import annotations

import re

from .. import fmt
from ..outage import BUILDING, CAUSE_BUILDING, CAUSE_SEVERAL, CAUSE_SINGLE

CODES = ("omit_range", "partial_range", "point_as_total", "understated", "overclaim_cause", "wrong_cause", "partial_comparison",
         "direction_unknown")

CAUSE_TEXT = {
    CAUSE_BUILDING: "every meter stopped reporting at the same time (a power cut or a logger fault; the data cannot tell which)",
    CAUSE_SEVERAL: "several meters stopped reporting at the same time",
    CAUSE_SINGLE: "one meter stopped reporting",
}

# Smallest range, as a share of the recorded energy, for which calling the gap "minor" counts as understating it.
WIDE_PCT = 2.0

_QUALIFIER = re.compile(r"\b(recorded|received|measured|logged|captured|reported|at least|between|up to|range|partial\w*|incomplete|only|"
                        r"so far|lower bound|from \S+ to)\b", re.I)
_MINIMISE = re.compile(r"\b(minor|negligible|slight\w*|small|trivial|insignificant|brief|tiny|only a few|barely|marginal)\b", re.I)
_GAP_WORD = re.compile(r"\b(missing|gap\w*|outage|power cut|readings|reporting|data)\b", re.I)
_POWERCUT = re.compile(r"\b(power cut|power outage|outage|blackout|load.?shedding|power failure|lost power)\b", re.I)
_HEDGE = re.compile(r"\b(or|may|might|possibly|could|perhaps|cannot tell|can't tell|not clear|unclear|unknown)\b", re.I)
_BUILDING_WORDS = re.compile(r"\b(all meters|every meter|all of the meters|building.?wide|whole building|entire building|together|same time|"
                             r"simultaneous\w*|logger|gateway)\b", re.I)
_ALL_SILENT = re.compile(r"\b(all meters|every meter|building.?wide)\b", re.I)
# "All meters except M07 reported 100%" names the one meter at fault: it is not a claim that the whole building went silent.
_ALL_BUT_ONE = re.compile(r"(?=.*\b(except|apart from|other than|but)\b)(?=.*(\b100(\.0)?\s?%|\b(full|complete)\b))", re.I)
_ONE_METER = re.compile(r"\b(one meter|a single meter|single meter|only one meter|just one meter)\b", re.I)
_TYPICAL = re.compile(r"\b(typical|usual|normal|baseline|expected)\b", re.I)
_UP = re.compile(r"\b(above|higher|more than|over|exceed\w*|increase\w*)\b", re.I)
_DOWN = re.compile(r"\b(below|lower|less than|under|decrease\w*|reduced?)\b", re.I)
_N = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
# a figure with the kWh unit, including the two-figure forms "between A and B kWh" / "A to B kWh" / "A - B kWh" (the unit applies to both)
_KWH_NUM = re.compile(rf"(?<![\w.,])({_N})(?:\s?kwh)?(?:\s*(?:and|to|-|\u2013)\s*({_N}))?\s?kwh\b", re.I)


def get_bounds(conn, day: str, scope: str = BUILDING) -> dict | None:
    r = conn.execute("SELECT * FROM daily_bounds WHERE day=? AND scope=?", (day, scope)).fetchone()
    return dict(r) if r else None


def has_gap(b: dict | None) -> bool:
    return bool(b) and b["missing_intervals"] > 0


# The block added to the fact sheet. None when the day has no gap, so fact sheets of complete days are unchanged.
def fact_block(conn, day: str) -> dict | None:
    b = get_bounds(conn, day)
    if not has_gap(b):
        return None
    out = {"cause": b["cause"], "cause_text": CAUSE_TEXT.get(b["cause"], "readings were missing"), "bounded": bool(b["bounded"]),
           "recorded": round(b["kwh_recorded"], 1), "recorded_text": fmt.num(b["kwh_recorded"], 1),
           "low": round(b["kwh_low"], 1), "low_text": fmt.num(b["kwh_low"], 1), "high": None, "high_text": None}
    if b["kwh_high"] is not None:
        out["high"], out["high_text"] = round(b["kwh_high"], 1), fmt.num(b["kwh_high"], 1)
    return out


def _sentences(text: str) -> list[str]:
    return [x for x in re.split(r"(?<=[.!?])\s+", text) if x.strip()]


def _kwh_values(text: str) -> list[float]:
    out = []
    for m in _KWH_NUM.finditer(text):
        out += [float(g.replace(",", "")) for g in m.groups() if g]
    return out


def _has(vals: list[float], target: float | None) -> bool:
    return target is not None and any(round(v, 1) == round(target, 1) for v in vals)


# Run all checks; returns [(code, message)].  ``row`` is the building daily_metrics row (dict), ``summary`` the writer's dict.
def check(conn, day: str, summary: dict, row: dict) -> list[tuple[str, str]]:
    b = get_bounds(conn, day)
    if not has_gap(b):
        return []
    problems: list[tuple[str, str]] = []
    text = " ".join((summary["headline"], summary["overview"], summary["data_quality"]))
    rec, low, high = b["kwh_recorded"], b["kwh_low"], b["kwh_high"]
    vals = _kwh_values(text)
    has_rec, has_low, has_high = _has(vals, rec), _has(vals, low), _has(vals, high)
    lo_t, hi_t = fmt.num(low, 1), (fmt.num(high, 1) if high is not None else None)

    # ---- the range itself ----
    if high is None:
        if not re.search(r"\b(at least|incomplete|partial|lower bound|cannot be (?:stated|known|determined)|not (?:a )?complete)\b", text, re.I):
            problems.append(("omit_range", "Readings are missing and no upper bound could be computed, so the energy figure is only a lower "
                             "bound: say it is incomplete or 'at least' that amount."))
    else:
        both = _has(vals, low) and has_high
        if not has_high and (not has_low or low == rec):
            problems.append(("omit_range", f"Readings are missing, so the day's energy is a range: state that it was between {lo_t} and "
                             f"{hi_t} kWh, not only the recorded amount."))
        elif not both:
            problems.append(("partial_range", f"Only one end of the energy range is stated; give both: {lo_t} and {hi_t} kWh."))

    # ---- the recorded figure must not pass as the day's total ----
    for sent in _sentences(text):
        if _has(_kwh_values(sent), rec) and not _QUALIFIER.search(sent) and not (_has(_kwh_values(sent), low) and _has(_kwh_values(sent), high)):
            problems.append(("point_as_total", f"\"{sent.strip()}\" gives {fmt.num(rec, 1)} kWh as the day's energy, but it is only what was recorded; "
                             "say 'recorded' or give the range."))
            break

    # ---- hedging must match the amount of missing data ----
    width_pct = 100.0 * ((high - low) / rec) if (high is not None and rec > 0) else 100.0
    if width_pct >= WIDE_PCT:
        for sent in _sentences(text):
            if _MINIMISE.search(sent) and _GAP_WORD.search(sent):
                problems.append(("understated", f"\"{sent.strip()}\" calls the gap minor, but the energy range is wide "
                                 f"({lo_t}" + (f" to {hi_t} kWh)." if hi_t else " kWh and up).")))
                break

    # ---- the cause ----
    cause = b["cause"]
    dq_and_ov = summary["overview"] + " " + summary["data_quality"]
    if cause == CAUSE_BUILDING:
        for sent in _sentences(text):
            if _POWERCUT.search(sent) and not _HEDGE.search(sent):
                problems.append(("overclaim_cause", f"\"{sent.strip()}\" states a power cut as fact, but a logger fault looks the same in the "
                                 "data; say it could be either."))
                break
        if _ONE_METER.search(dq_and_ov) and not _BUILDING_WORDS.search(dq_and_ov):
            problems.append(("wrong_cause", "The data shows every meter silent together, not just one meter."))
    elif cause == CAUSE_SINGLE:
        if _POWERCUT.search(dq_and_ov) or any(_ALL_SILENT.search(x) and not _ALL_BUT_ONE.search(x) for x in _sentences(dq_and_ov)):
            problems.append(("wrong_cause", "Only one meter stopped reporting; the data does not show a building-wide power cut."))

    # ---- comparison with typical ----
    vs, dk = row.get("vs_baseline_pct"), row.get("delta_kwh")
    quoted_cmp = False
    for sent in _sentences(summary["headline"] + " " + summary["overview"]):
        nums = [float(m.group(0).replace(",", "")) for m in re.finditer(r"(?<![\w.,])(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?", sent)]
        if vs is not None and any(round(abs(vs), 1) == round(n, 1) for n in nums) and re.search(r"%|percent", sent, re.I):
            quoted_cmp = True
        if dk is not None and any(round(abs(dk), 1) == round(n, 1) for n in nums) and _TYPICAL.search(sent) and (_UP.search(sent) or _DOWN.search(sent)):
            quoted_cmp = True
    if any(k["key"] in ("vs_baseline_pct", "delta_kwh") for k in summary["key_figures"]):
        quoted_cmp = True
    if quoted_cmp:
        problems.append(("partial_comparison", "The comparison with typical is computed from the recorded (partial) total, so it is not the "
                         "day's real difference; compare the range with the typical level instead."))
    base = row.get("baseline_kwh")
    if base is not None and high is not None and low <= base <= high:
        for sent in _sentences(summary["headline"] + " " + summary["overview"]):
            if _TYPICAL.search(sent) and (_UP.search(sent) or _DOWN.search(sent)) and not re.search(r"\b(inside|within|overlap\w*|cannot|can't|not possible|unclear|unknown)\b", sent, re.I):
                problems.append(("direction_unknown", f"\"{sent.strip()}\" calls the day above or below typical, but the typical level lies inside "
                                 "the energy range, so the direction cannot be known."))
                break
    return problems
