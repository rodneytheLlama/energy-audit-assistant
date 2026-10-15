"""Number formatting shared by reports, messages and the summary writer.

Using one set of formatters everywhere is what makes verification possible: a number
shown to a person has exactly the precision the verifier later accepts.
"""
from __future__ import annotations

from datetime import date

KWH_DECIMALS = 1
KW_DECIMALS = 1
PCT_DECIMALS = 1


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


def r1(x: float | None) -> float | None:
    """Round to the display precision (1 decimal) for facts and key figures."""
    return None if x is None else round(float(x), 1)


def long_date(d: date) -> str:
    return f"{d.strftime('%A')} {d.day} {d.strftime('%B %Y')}"


def hours_text(h: float) -> str:
    s = f"{h:.1f}"
    return s[:-2] if s.endswith(".0") else s
