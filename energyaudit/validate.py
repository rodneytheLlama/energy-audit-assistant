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
# WHERE THIS FITS: this is the INSPECTOR at the kitchen door (station 2). A raw CSV file arrives as bytes;
# parse_csv() turns it into clean Reading objects plus a list of Issues describing everything that was wrong.
# WHAT GOES IN: the file's bytes and the Settings (column names, time zone, interval length, limits).
# WHAT COMES OUT: a ParseResult. Nothing is saved here; ingest.py does the saving.
# GUIDING RULE: never silently fix anything. A bad row is rejected and written down; a harmless oddity is
# recorded as a warning/info so the user can see exactly what happened.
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

# ---- Small building blocks ----
# Names for the delimiter choices in settings.toml (csv.delimiter).
_DELIMS = {"comma": ",", "semicolon": ";", "tab": "\t", "pipe": "|"}
# Two patterns that recognise numbers written WITH thousands separators, so '1,234.5' (dot decimal) and
# '1.234,5' (comma decimal) are accepted but a stray '12,5' in a dot-decimal file is rejected as ambiguous.
_THOUSANDS_DOT = re.compile(r"^-?\d{1,3}(,\d{3})+(\.\d+)?$")      # 1,234.5
_THOUSANDS_COMMA = re.compile(r"^-?\d{1,3}(\.\d{3})+(,\d+)?$")    # 1.234,5


# ---- The three data shapes this module hands back ----
# One good, fully converted reading: which meter, when, and BOTH forms of the value (kWh = energy used in
# the interval, kW = average power). 'row' is the CSV line number, kept so messages can point at it.
@dataclass
class Reading:
    meter_id: str
    ts: datetime          # interval START, UTC
    kwh: float
    kw: float
    row: int


# One thing the inspector noticed. 'kind' is a short code (e.g. 'gap'), 'severity' says how serious it is,
# and 'count' says how many rows it covers (repeated problems are merged, see _Issues below).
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


# Everything parse_csv() returns. If 'fatal' is set the whole file is unusable (e.g. a missing column) and
# no readings should be stored.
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


# ---- Collecting problems without drowning the user ----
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


# ---- Reading the raw file ----
# Excel on Windows often saves CSVs as cp1252 or with a hidden 'BOM' marker at the start. Try the common
# encodings in order so that accents in meter names don't turn into garbage.
def _decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


# Guess the separator by counting candidates in the header line (the most frequent wins). If the setting
# is anything other than 'auto', trust the setting instead.
def _detect_delimiter(text: str, choice: str) -> str:
    if choice != "auto":
        return _DELIMS[choice]
    first = next((ln for ln in text.splitlines() if ln.strip()), "")
    counts = {d: first.count(d) for d in (",", ";", "\t", "|")}
    best = max(counts, key=counts.get)
    return best if counts[best] > 0 else ","


# Turn text like '1,234.5' or '1.234,5' into a float. The decimal mark comes from settings, because
# '1,5' means one-and-a-half in much of Europe but fifteen hundred elsewhere. NaN/infinity are refused.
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


# Raised for a local time that never happened (the hour skipped when clocks go FORWARD).
class _NonExistent(ValueError):
    pass


# ---- Reading times ----
# Convert the timestamp text to UTC. Two daylight-saving traps are handled here:
#   * clocks go forward: some local times do not exist -> raise _NonExistent (row rejected)
#   * clocks go back: some local times happen twice -> flagged 'ambiguous'; the first one is assumed
# If the text already carries an offset (or 'Z') it is converted directly and cannot be ambiguous.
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


# ---- The main routine: one pass over the file, row by row ----
# Think of it as the inspector opening each crate: check the label (meter), the date (timestamp), the
# unit, the amount (value), then look for duplicates. At the end, look for missing deliveries (gaps).
def parse_csv(data: bytes, settings: Settings) -> ParseResult:
    res = ParseResult()
    iss = _Issues()
    days: set[str] = set()
    tz = settings.tz
    step = settings.interval_seconds
    ih = settings.interval_hours
    # Step 0: set up. 'step' is the interval length in seconds (900 for 15-minute meters).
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

    # Step 1: find the columns we need by (case-insensitive) header name. If the supplier uses other names, the
    # user maps them under [csv] in settings.toml; otherwise we stop with a message listing what we did find.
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
    # Some files have no unit column; then every value is assumed to be in data.default_unit (and we say so).
    default_unit_raw = settings["data.default_unit"]
    default_unit = parse_unit(default_unit_raw)
    if c_unit is None:
        iss.add("no_unit_column", "warning",
                f"No unit column; every value is assumed to be in {default_unit_raw} (data.default_unit).")

    # Step 2: the row loop. 'seen' remembers each (meter, time) already stored so we can spot duplicates.
    seen: dict[tuple[str, datetime], Reading] = {}
    fmt = settings["csv.timestamp_format"]
    decimal = settings["csv.decimal"]
    allow_neg = settings["data.allow_negative"]
    max_kw = settings["data.max_plausible_kw"]
    keep_last = settings["data.duplicate_policy"] == "keep_last"
    width = len(header)

    # Each pass of this loop handles one CSV line. Every failed check ends with 'continue' (skip the row) after
    # recording an Issue; rows that pass every check are stored in 'seen'.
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
        # Some meters stamp the END of an interval rather than the start. We always store the START, so shift back
        # one interval if the file says it marks the end.
        if settings["data.timestamp_marks"] == "end":
            ts -= timedelta(seconds=step)
        loc = ts.astimezone(tz)
        # Check the time sits on the interval grid (:00, :15, :30, :45 for 15-minute data). A tiny wobble (within
        # data.snap_tolerance_seconds) is nudged onto the grid and noted as 'info'; a big one means the row can't be
        # trusted and is rejected.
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
        # Convert to both kW and kWh using the unit and interval length (see units.py), then apply the sanity checks:
        # no negatives (unless allowed) and nothing absurdly large (a typo like an extra zero).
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
        # Duplicates: the same meter and time twice. Identical repeats are harmless and dropped. If the values
        # DIFFER, the policy in settings decides which one wins ('keep_first' or 'keep_last'), and a warning is raised.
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
    # Step 3: look for gaps. Sort each meter's times and check that neighbours are exactly one interval apart.
    # If not, the difference tells us how many readings are missing. Only gaps INSIDE the file's own range are
    # found here; a whole missing day at the edge cannot be detected from this file alone.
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

    # Step 4: tidy the output. Readings sorted by meter then time; issues sorted most serious first.
    res.readings = sorted(seen.values(), key=lambda r: (r.meter_id, r.ts))
    res.issues = sorted(iss.values(), key=lambda i: ({"error": 0, "warning": 1, "info": 2}[i.severity], i.kind, i.meter_id or "", i.day or ""))
    res.days = days
    if not res.readings and not res.fatal:
        res.fatal = "No usable readings were found in the file (every row was rejected)."
    return res
