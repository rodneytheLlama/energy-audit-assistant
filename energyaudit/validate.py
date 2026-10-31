"""Telemetry validation: turn a smart-meter CSV into clean, normalised readings.

What is checked (every problem becomes an *issue* that is stored and shown to the user):

* columns exist; delimiter, decimal mark and timestamp format are read as configured
* **units** - W/kW/MW (power) and Wh/kWh/MWh (energy) are recognised and converted;
  unknown units are rejected rather than guessed
* **timestamps** - parsed, converted to UTC, shifted if the meter stamps the interval end,
  checked against the interval grid (small drift is snapped, large drift rejected);
  nonexistent / ambiguous local times around daylight-saving changes are caught
* **values** - numeric, finite, not negative (unless allowed), not implausibly large
* **duplicates** - identical repeats are dropped; conflicting repeats follow the configured policy
* **gaps** - missing intervals inside the file's range are reported per meter and day
"""
from __future__ import annotations

import csv
import io
import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .settings import Settings
from .timeutil import UTC, fmt_utc, local_day
from .units import parse_unit, to_kw_kwh

_DELIMS = {"comma": ",", "semicolon": ";", "tab": "\t", "pipe": "|"}
_THOUSANDS_DOT = re.compile(r"^-?\d{1,3}(,\d{3})+(\.\d+)?$")      # 1,234.5
_THOUSANDS_COMMA = re.compile(r"^-?\d{1,3}(\.\d{3})+(,\d+)?$")    # 1.234,5


@dataclass
class Reading:
    meter_id: str
    ts: datetime          # interval START, UTC
    kwh: float
    kw: float
    row: int


@dataclass
class Issue:
    kind: str
    severity: str         # error (rows rejected) | warning | info
    detail: str
    meter_id: str | None = None
    day: str | None = None
    ts_start: str | None = None
    ts_end: str | None = None
    count: int = 1


@dataclass
class ParseResult:
    readings: list[Reading] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)
    rows_total: int = 0
    rows_rejected: int = 0
    rows_duplicate: int = 0
    fatal: str | None = None
    delimiter: str = ","
    days: set[str] = field(default_factory=set)

    @property
    def first_day(self) -> str | None:
        return min(self.days, default=None)

    @property
    def last_day(self) -> str | None:
        return max(self.days, default=None)


class _Issues:
    """Aggregates repeated problems so a 50,000-row file with one bad habit yields one line."""

    def __init__(self) -> None:
        self._d: dict[tuple, Issue] = {}

    def add(self, kind: str, severity: str, detail: str, meter: str | None = None, day: str | None = None,
            ts: str | None = None, row: int | None = None, count: int = 1, ts_end: str | None = None) -> None:
        key = (kind, meter, day)
        it = self._d.get(key)
        end = ts_end or ts
        if it is None:
            suffix = f" (first on row {row})" if row else ""
            self._d[key] = Issue(kind, severity, detail + suffix, meter, day, ts, end, count)
        else:
            it.count += count
            if ts:
                it.ts_start = min(it.ts_start or ts, ts)
            if end:
                it.ts_end = max(it.ts_end or end, end)

    def values(self) -> list[Issue]:
        return list(self._d.values())


def _decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _detect_delimiter(text: str, choice: str) -> str:
    if choice != "auto":
        return _DELIMS[choice]
    first = next((ln for ln in text.splitlines() if ln.strip()), "")
    counts = {d: first.count(d) for d in (",", ";", "\t", "|")}
    best = max(counts, key=counts.get)
    return best if counts[best] > 0 else ","


def _parse_value(raw: str, decimal: str) -> float:
    s = raw.strip().replace(" ", "").replace(" ", "")
    if s == "":
        raise ValueError("empty")
    if decimal == ".":
        if "," in s:
            if not _THOUSANDS_DOT.match(s):
                raise ValueError("comma in number but decimal mark is '.'")
            s = s.replace(",", "")
    else:
        if "." in s:
            if not _THOUSANDS_COMMA.match(s):
                raise ValueError("dot in number but decimal mark is ','")
            s = s.replace(".", "")
        s = s.replace(",", ".")
    v = float(s)
    if not math.isfinite(v):
        raise ValueError("not finite")
    return v


class _NonExistent(ValueError):
    pass


def _parse_ts(raw: str, fmt: str, tz) -> tuple[datetime, bool]:
    """Return (UTC datetime, ambiguous_local_time)."""
    s = raw.strip()
    if not s:
        raise ValueError("empty")
    if fmt:
        dt = datetime.strptime(s, fmt)
    else:
        dt = datetime.fromisoformat(s[:-1] + "+00:00" if s[-1] in "Zz" else s)
    if dt.tzinfo is not None:
        return dt.astimezone(UTC), False
    aware = dt.replace(tzinfo=tz)
    if aware.astimezone(UTC).astimezone(tz).replace(tzinfo=None) != dt:
        raise _NonExistent("local time does not exist (daylight-saving gap)")
    ambiguous = aware.replace(fold=1).utcoffset() != aware.utcoffset()
    return aware.astimezone(UTC), ambiguous


def parse_csv(data: bytes, settings: Settings) -> ParseResult:
    res = ParseResult()
    iss = _Issues()
    days: set[str] = set()
    tz = settings.tz
    step = settings.interval_seconds
    ih = settings.interval_hours
    tol = settings["data.snap_tolerance_seconds"]

    if not data or not data.strip():
        res.fatal = "The file is empty."
        return res
    text = _decode(data)
    delim = _detect_delimiter(text, settings["csv.delimiter"])
    res.delimiter = delim
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delim)
    try:
        header = next(r for r in reader if any(c.strip() for c in r))
    except StopIteration:
        res.fatal = "The file has no header row."
        return res

    names = [h.strip().lower() for h in header]

    def col(setting: str) -> int | None:
        want = settings[setting].strip().lower()
        return names.index(want) if want and want in names else None

    c_ts, c_meter, c_val, c_unit = (col("csv.col_timestamp"), col("csv.col_meter"),
                                    col("csv.col_value"), col("csv.col_unit"))
    missing = [f"'{settings[s]}'" for s, c in (("csv.col_timestamp", c_ts), ("csv.col_meter", c_meter),
                                               ("csv.col_value", c_val)) if c is None]
    if missing:
        res.fatal = (f"Required column(s) not found: {', '.join(missing)}. The file's columns are: "
                     f"{', '.join(repr(h.strip()) for h in header)}. If the supplier uses different names, "
                     f"map them under [csv] in config/settings.toml.")
        return res
    default_unit_raw = settings["data.default_unit"]
    default_unit = parse_unit(default_unit_raw)
    if c_unit is None:
        iss.add("no_unit_column", "warning",
                f"No unit column; every value is assumed to be in {default_unit_raw} (data.default_unit).")

    seen: dict[tuple[str, datetime], Reading] = {}
    fmt = settings["csv.timestamp_format"]
    decimal = settings["csv.decimal"]
    allow_neg = settings["data.allow_negative"]
    max_kw = settings["data.max_plausible_kw"]
    keep_last = settings["data.duplicate_policy"] == "keep_last"
    width = len(header)

    for row in reader:
        if not any(c.strip() for c in row):
            continue
        res.rows_total += 1
        n = reader.line_num
        if len(row) < width:
            row = row + [""] * (width - len(row))
        meter = row[c_meter].strip()
        raw_ts, raw_val = row[c_ts], row[c_val]
        if not meter:
            iss.add("missing_meter", "error", "Row has no meter identifier.", row=n)
            res.rows_rejected += 1
            continue
        # --- timestamp ---------------------------------------------------
        try:
            ts, ambiguous = _parse_ts(raw_ts, fmt, tz)
        except _NonExistent as exc:
            iss.add("nonexistent_local_time", "error", f"{exc}: '{raw_ts.strip()}'.", meter, row=n)
            res.rows_rejected += 1
            continue
        except (ValueError, OverflowError):
            iss.add("bad_timestamp", "error", f"Cannot read '{raw_ts.strip()}' as a timestamp"
                    + (f" with format {fmt}." if fmt else " (expected ISO 8601 such as 2026-10-10 14:15:00)."),
                    meter, row=n)
            res.rows_rejected += 1
            continue
        if settings["data.timestamp_marks"] == "end":
            ts -= timedelta(seconds=step)
        loc = ts.astimezone(tz)
        secs = loc.hour * 3600 + loc.minute * 60 + loc.second + loc.microsecond / 1e6
        off = secs % step
        if off > 1e-6:
            if off <= tol:
                ts -= timedelta(seconds=off)
                iss.add("timestamp_snapped", "info", f"Timestamp(s) within {tol}s of the interval grid were snapped onto it.", meter)
            elif step - off <= tol:
                ts += timedelta(seconds=step - off)
                iss.add("timestamp_snapped", "info", f"Timestamp(s) within {tol}s of the interval grid were snapped onto it.", meter)
            else:
                iss.add("off_grid", "error",
                        f"Timestamp '{raw_ts.strip()}' is not on the {settings['data.interval_minutes']}-minute grid.",
                        meter, local_day(ts, tz), fmt_utc(ts), row=n)
                res.rows_rejected += 1
                continue
        ts = ts.replace(microsecond=0)
        day = local_day(ts, tz)
        if ambiguous:
            iss.add("ambiguous_local_time", "warning",
                    "Local time occurs twice (clocks go back); the first occurrence was assumed. "
                    "Export in UTC or with offsets to avoid this.", meter, day, fmt_utc(ts), row=n)
        # --- unit --------------------------------------------------------
        unit_raw = row[c_unit].strip() if c_unit is not None else ""
        if unit_raw:
            unit = parse_unit(unit_raw)
            if unit is None:
                iss.add("unknown_unit", "error", f"Unit '{unit_raw}' is not recognised (use W, kW, MW, Wh, kWh or MWh).",
                        meter, day, fmt_utc(ts), row=n)
                res.rows_rejected += 1
                continue
        else:
            unit = default_unit
            unit_raw = default_unit_raw
        # --- value -------------------------------------------------------
        try:
            value = _parse_value(raw_val, decimal)
        except ValueError as exc:
            iss.add("bad_value", "error", f"Cannot read '{raw_val.strip()}' as a number ({exc}).",
                    meter, day, fmt_utc(ts), row=n)
            res.rows_rejected += 1
            continue
        kw, kwh = to_kw_kwh(value, unit, ih)
        if kw < 0 and not allow_neg:
            iss.add("negative_value", "error", "Negative reading rejected (data.allow_negative is off).",
                    meter, day, fmt_utc(ts), row=n)
            res.rows_rejected += 1
            continue
        if abs(kw) > max_kw:
            iss.add("out_of_range", "error",
                    f"Reading equals {kw:,.0f} kW, above the plausible maximum of {max_kw:,.0f} kW (data.max_plausible_kw).",
                    meter, day, fmt_utc(ts), row=n)
            res.rows_rejected += 1
            continue
        if unit_raw.lower() not in ("kw", "kwh"):
            iss.add("unit_converted", "info", f"Values given in {unit_raw} were converted to kW / kWh.", meter, day, fmt_utc(ts))
        # --- duplicates --------------------------------------------------
        key = (meter, ts)
        prev = seen.get(key)
        rd = Reading(meter, ts, kwh, kw, n)
        if prev is not None:
            res.rows_duplicate += 1
            if math.isclose(prev.kw, kw, rel_tol=1e-9, abs_tol=1e-9):
                iss.add("duplicate_exact", "warning", "Identical repeated row(s) dropped.", meter, day, fmt_utc(ts), row=n)
            else:
                kept = "last" if keep_last else "first"
                iss.add("duplicate_conflict", "warning",
                        f"Same meter and time with different values; the {kept} one was kept (data.duplicate_policy).",
                        meter, day, fmt_utc(ts), row=n)
                if keep_last:
                    seen[key] = rd
            continue
        seen[key] = rd
        days.add(day)

    # --- gaps inside the file's range, per meter ---------------------------
    by_meter: dict[str, list[datetime]] = defaultdict(list)
    for (m, ts) in seen:
        by_meter[m].append(ts)
    for m, tss in by_meter.items():
        tss.sort()
        for a, b in zip(tss, tss[1:]):
            n_missing = int(round((b - a).total_seconds() / step)) - 1
            if n_missing > 0:
                first = a + timedelta(seconds=step)
                iss.add("gap", "warning", f"{n_missing} interval(s) missing between readings.", m,
                        local_day(first, tz), fmt_utc(first), count=n_missing, ts_end=fmt_utc(b))

    res.readings = sorted(seen.values(), key=lambda r: (r.meter_id, r.ts))
    res.issues = sorted(iss.values(), key=lambda i: ({"error": 0, "warning": 1, "info": 2}[i.severity], i.kind, i.meter_id or "", i.day or ""))
    res.days = days
    if not res.readings and not res.fatal:
        res.fatal = "No usable readings were found in the file (every row was rejected)."
    return res
