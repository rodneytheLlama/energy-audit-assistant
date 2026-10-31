"""Unit parsing and conversion for smart-meter values.

A value is either a *power* (average demand over the interval: W, kW, MW) or an
*energy* (consumed during the interval: Wh, kWh, MWh).  Both are normalised to
kW and kWh using the interval length:   kWh = kW x hours   and   kW = kWh / hours.
"""
from __future__ import annotations

import re

_POWER = {"w": 1e-3, "kw": 1.0, "mw": 1e3}
_ENERGY = {"wh": 1e-3, "kwh": 1.0, "mwh": 1e3}
_ALIASES = {
    "watt": "w", "watts": "w", "kilowatt": "kw", "kilowatts": "kw", "megawatt": "mw", "megawatts": "mw",
    "watthour": "wh", "watthours": "wh", "kilowatthour": "kwh", "kilowatthours": "kwh",
    "megawatthour": "mwh", "megawatthours": "mwh",
}


def parse_unit(raw: str) -> tuple[str, float] | None:
    """Return ('power'|'energy', factor-to-kW-or-kWh) or None when the unit is not recognised."""
    if raw is None:
        return None
    s = re.sub(r"[\s_\-·.]", "", str(raw).strip().lower())
    s = _ALIASES.get(s, s)
    if s in _POWER:
        return "power", _POWER[s]
    if s in _ENERGY:
        return "energy", _ENERGY[s]
    return None


def to_kw_kwh(value: float, unit: tuple[str, float], interval_hours: float) -> tuple[float, float]:
    """Normalise one reading to (kW, kWh)."""
    kind, factor = unit
    if kind == "power":
        kw = value * factor
        return kw, kw * interval_hours
    kwh = value * factor
    return kwh / interval_hours, kwh
