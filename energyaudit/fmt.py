"""Number formatting shared by reports, messages and the summary writer.

Using one set of formatters everywhere is what makes verification possible: a number
shown to a person has exactly the precision the verifier later accepts.
"""
# WHERE THIS FITS: the menu printer. Reports, web pages and the AI writer all print numbers through
# these functions, and the food inspector (the verifier) checks the AI's numbers using the same
# rounding. If two places rounded differently, a correct number could look "wrong".
# WHAT GOES IN, WHAT COMES OUT: a float (or None) goes in; a display string such as "1,234.5" comes out.
from __future__ import annotations

from datetime import date

# ---- Step 1: how many decimals each kind of number gets (change here to change everywhere) ----
KWH_DECIMALS = 1
KW_DECIMALS = 1
PCT_DECIMALS = 1


# ---- Step 2: formatters ----
# Adds thousands commas and fixed decimals: 1234.56 -> "1,234.6". Missing data shows "n/a"
# rather than a misleading 0.
def num(x: float | None, decimals: int = 1) -> str:
    if x is None:
        return "n/a"
    return f"{x:,.{decimals}f}"


def kwh(x: float | None) -> str:
    return num(x, KWH_DECIMALS)


def kw(x: float | None) -> str:
    return num(x, KW_DECIMALS)


def pct(x: float | None) -> str:
    return num(x, PCT_DECIMALS)


# Same 1-decimal precision as above, but returns a number (not text), for facts handed to the writer/verifier.
def r1(x: float | None) -> float | None:
    """Round to the display precision (1 decimal) for facts and key figures."""
    return None if x is None else round(float(x), 1)


# ---- Step 3: dates and durations as words ----
# Example: 2026-10-10 -> "Saturday 10 October 2026" (day number has no leading zero).
def long_date(d: date) -> str:
    return f"{d.strftime('%A')} {d.day} {d.strftime('%B %Y')}"


# Example: 2.0 -> "2", 2.5 -> "2.5" (drops a pointless ".0").
def hours_text(h: float) -> str:
    s = f"{h:.1f}"
    return s[:-2] if s.endswith(".0") else s
