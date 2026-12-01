"""Unit parsing and conversion for smart-meter values.

A value is either a *power* (average demand over the interval: W, kW, MW) or an
*energy* (consumed during the interval: Wh, kWh, MWh).  Both are normalised to
kW and kWh using the interval length:   kWh = kW x hours   and   kW = kWh / hours.
"""
# WHERE THIS FITS: the inspector (validation) calls these helpers for every CSV row. Suppliers label
# their numbers in all sorts of ways ("kW", "Watts", "kWh"); this file turns them into one standard.
# WHAT GOES IN, WHAT COMES OUT: a unit label and a number go in; a (kW, kWh) pair comes out.
# Think of it as the kitchen converting "a pinch", "a spoonful" and "a cup" into grams before cooking.
from __future__ import annotations

import re

# ---- Step 1: the table of known units ----
# Each number is the multiplier that converts the unit into kW (power) or kWh (energy).
# For example 500 W x 0.001 = 0.5 kW, and 2 MWh x 1000 = 2000 kWh.
_POWER = {"w": 1e-3, "kw": 1.0, "mw": 1e3}
_ENERGY = {"wh": 1e-3, "kwh": 1.0, "mwh": 1e3}
# Spelled-out names that suppliers sometimes use, mapped onto the short codes above.
_ALIASES = {
    "watt": "w", "watts": "w", "kilowatt": "kw", "kilowatts": "kw", "megawatt": "mw", "megawatts": "mw",
    "watthour": "wh", "watthours": "wh", "kilowatthour": "kwh", "kilowatthours": "kwh",
    "megawatthour": "mwh", "megawatthours": "mwh",
}


# ---- Step 2: recognise a unit label ----
# Returns None for anything unknown so the caller can reject the row instead of guessing
# (guessing "W" vs "kW" would be a 1000x mistake).
def parse_unit(raw: str) -> tuple[str, float] | None:
    """Return ('power'|'energy', factor-to-kW-or-kWh) or None when the unit is not recognised."""
    if raw is None:
        return None
    # Lower-case it and strip spaces, underscores, dashes and dots, so "kW h" or "K.W.H" still match.
    s = re.sub(r"[\s_\-·.]", "", str(raw).strip().lower())
    s = _ALIASES.get(s, s)
    if s in _POWER:
        return "power", _POWER[s]
    if s in _ENERGY:
        return "energy", _ENERGY[s]
    return None


# ---- Step 3: convert one reading to (kW, kWh) ----
# Power is a rate and energy is an amount, so we need the interval length to move between them.
# Example with 15-minute intervals (0.25 h): 100 kW -> 25 kWh, and 25 kWh -> 100 kW.
# Always returns kW first, then kWh.
def to_kw_kwh(value: float, unit: tuple[str, float], interval_hours: float) -> tuple[float, float]:
    """Normalise one reading to (kW, kWh)."""
    kind, factor = unit
    if kind == "power":
        kw = value * factor
        return kw, kw * interval_hours
    kwh = value * factor
    return kwh / interval_hours, kwh
