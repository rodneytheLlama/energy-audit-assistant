"""Units and the telemetry validator: units, gaps, duplicates and the other ways a CSV can be wrong."""
# WHAT THIS FILE PROVES: the border checkpoint is thorough. Two parts: (1) the unit translator (units.py) understands the
# many ways a unit is written and converts correctly; (2) the CSV inspector (validate.py) deals sensibly with every
# kind of bad file we can think of. Pattern: feed in a tiny file with ONE problem, check exactly what comes out.
from __future__ import annotations

import pytest

from energyaudit.units import parse_unit, to_kw_kwh
from energyaudit.validate import parse_csv
from helpers import csv_bytes, default_settings


# ---------------------------------------------------------------- units
# ---- Units ----
# The many spellings of a unit all map to (power or energy, factor to kW/kWh): 'kW', ' KW ', 'Watts', 'k Wh', 'MWh'...
@pytest.mark.parametrize("raw,kind,factor", [("kW", "power", 1), (" KW ", "power", 1), ("W", "power", 0.001), ("Watts", "power", 0.001), ("MW", "power", 1000),
                                             ("kWh", "energy", 1), ("k Wh", "energy", 1), ("Wh", "energy", 0.001), ("MWh", "energy", 1000)])
def test_parse_unit(raw, kind, factor):
    assert parse_unit(raw) == (kind, factor)


# Anything that is not a recognised unit returns None (so the inspector rejects it instead of guessing).
@pytest.mark.parametrize("raw", ["furlongs", "kVA", "%", "", None])
def test_unknown_units(raw):
    assert parse_unit(raw) is None


# THE conversion, by hand (kWh = kW x hours): 100 kW for a quarter-hour = 25 kWh; 25 kWh in a quarter-hour = 100 kW
# average; 1,500 W = 1.5 kW -> 0.375 kWh; 2 MWh in a half-hour = 4,000 kW average = 2,000 kWh.
def test_energy_maths_per_interval():
    assert to_kw_kwh(100, parse_unit("kW"), 0.25) == (100, 25)           # 100 kW for 15 minutes = 25 kWh
    assert to_kw_kwh(25, parse_unit("kWh"), 0.25) == (100, 25)           # 25 kWh in 15 minutes = 100 kW average
    assert to_kw_kwh(1500, parse_unit("W"), 0.25) == (1.5, 0.375)
    kw, kwh = to_kw_kwh(2, parse_unit("MWh"), 0.5)                         # 30-minute meter
    assert (kw, kwh) == (4000, 2000)


# ---------------------------------------------------------------- the parser
# ---- The parser ----
# S holds the project's normal settings; rows() turns a few lines of text into the bytes of a CSV file.
S = default_settings()


def rows(*lines):
    return csv_bytes(list(lines))


# A perfect file: no problems, nothing rejected. 10 kW for a quarter-hour = 2.5 kWh.
def test_clean_file():
    r = parse_csv(rows("2026-10-01 00:00:00,M1,10,kW", "2026-10-01 00:15:00,M1,12,kW"), S)
    assert not r.fatal and len(r.readings) == 2 and r.rows_rejected == 0 and not [i for i in r.issues if i.severity != "info"]
    assert r.readings[0].kw == 10 and r.readings[0].kwh == 2.5


# 10,000 W, 0.01 MW and 2.5 kWh (in a quarter-hour) are all the same load: 10 kW / 2.5 kWh.
def test_mixed_units_are_normalised():
    r = parse_csv(rows("2026-10-01 00:00:00,M1,10000,W", "2026-10-01 00:15:00,M1,0.01,MW", "2026-10-01 00:30:00,M1,2.5,kWh"), S)
    assert [round(x.kw, 6) for x in r.readings] == [10.0, 10.0, 10.0]
    assert [round(x.kwh, 6) for x in r.readings] == [2.5, 2.5, 2.5]


# One reading in 'furlongs': only that row is rejected, the good row is kept.
def test_unknown_unit_rejects_only_that_row():
    r = parse_csv(rows("2026-10-01 00:00:00,M1,10,kW", "2026-10-01 00:15:00,M1,12,furlongs"), S)
    assert len(r.readings) == 1 and r.rows_rejected == 1 and any(i.kind == "unknown_unit" for i in r.issues)


# No unit column at all -> the default unit is assumed AND a note says so. An empty unit cell just uses the default.
def test_missing_unit_cell_uses_default_and_is_reported_when_column_absent():
    r = parse_csv(b"timestamp,meter_id,value\n2026-10-01 00:00:00,M1,10\n", S)
    assert r.readings[0].kw == 10 and any(i.kind == "no_unit_column" for i in r.issues)
    r = parse_csv(rows("2026-10-01 00:00:00,M1,10,"), S)
    assert r.readings[0].kw == 10


# Meter M1 jumps from 00:15 to 01:00, so 00:30 and 00:45 are missing (count = 2). Meter M2 is complete.
def test_gaps_are_counted_per_meter():
    r = parse_csv(rows("2026-10-01 00:00:00,M1,1,kW", "2026-10-01 00:15:00,M1,1,kW", "2026-10-01 01:00:00,M1,1,kW",
                       "2026-10-01 00:00:00,M2,1,kW", "2026-10-01 00:15:00,M2,1,kW"), S)
    gaps = [i for i in r.issues if i.kind == "gap"]
    assert len(gaps) == 1 and gaps[0].meter_id == "M1" and gaps[0].count == 2          # 00:30 and 00:45 are missing


# Identical repeats are dropped quietly; a conflicting repeat follows the policy: 'keep_first' keeps 20, 'keep_last' keeps 99.
def test_exact_duplicates_are_dropped_and_conflicts_follow_policy():
    data = rows("2026-10-01 00:00:00,M1,10,kW", "2026-10-01 00:00:00,M1,10,kW", "2026-10-01 00:15:00,M1,20,kW", "2026-10-01 00:15:00,M1,99,kW")
    r = parse_csv(data, S)
    assert len(r.readings) == 2 and r.rows_duplicate == 2
    assert {i.kind for i in r.issues} >= {"duplicate_exact", "duplicate_conflict"}
    assert [x.kw for x in r.readings] == [10, 20]                                       # keep_first
    r = parse_csv(data, S.replace({"data.duplicate_policy": "keep_last"}))
    assert [x.kw for x in r.readings] == [10, 99]


# A negative reading and 5,000,000 kW are rejected - unless negatives are explicitly allowed (e.g. solar export).
def test_negative_and_implausible_values():
    r = parse_csv(rows("2026-10-01 00:00:00,M1,-5,kW", "2026-10-01 00:15:00,M1,5000000,kW"), S)
    assert not r.readings and {i.kind for i in r.issues} >= {"negative_value", "out_of_range"}
    r = parse_csv(rows("2026-10-01 00:00:00,M1,-5,kW"), S.replace({"data.allow_negative": True}))
    assert r.readings[0].kw == -5


# Junk values (text, blank, nan, inf, a typo, a comma in a dot-decimal file) each reject exactly one row.
@pytest.mark.parametrize("val", ["abc", "", "nan", "inf", "1e999x", "12,5"])
def test_bad_values_are_rejected(val):
    r = parse_csv(rows(f"2026-10-01 00:00:00,M1,{val},kW", "2026-10-01 00:15:00,M1,1,kW"), S)
    assert len(r.readings) == 1 and r.rows_rejected == 1


# 'yesterday', hour 99, and a missing meter name are rejected (3 rows); the one good row survives.
def test_bad_timestamps_and_missing_meter():
    r = parse_csv(rows("yesterday,M1,1,kW", "2026-10-01 99:00:00,M1,1,kW", "2026-10-01 00:00:00,,1,kW", "2026-10-01 00:00:00,M1,1,kW"), S)
    assert len(r.readings) == 1 and r.rows_rejected == 3


# A time 20 seconds off the 15-minute grid is nudged onto it; 7 minutes off is rejected.
def test_off_grid_and_snapping():
    r = parse_csv(rows("2026-10-01 00:07:00,M1,1,kW", "2026-10-01 00:15:20,M1,2,kW"), S)
    assert len(r.readings) == 1 and r.readings[0].ts.minute == 15 and r.rows_rejected == 1       # 20 s off: snapped; 7 min off: rejected


# If the meter stamps the END of each interval, 00:15 means the interval that STARTED at 00:00.
def test_end_stamped_timestamps_shift_back_one_interval():
    r = parse_csv(rows("2026-10-01 00:15:00,M1,1,kW"), S.replace({"data.timestamp_marks": "end"}))
    assert r.readings[0].ts.hour == 0 and r.readings[0].ts.minute == 0


# A European-style file: semicolon separators and decimal commas ('12,5' = 12.5; '1.234,5' = 1,234.5).
def test_semicolon_delimiter_and_decimal_comma():
    data = "timestamp;meter_id;value;unit\n2026-10-01 00:00:00;M1;12,5;kW\n2026-10-01 00:15:00;M1;1.234,5;kW\n".encode()
    r = parse_csv(data, S.replace({"csv.decimal": ","}))
    assert [x.kw for x in r.readings] == [12.5, 1234.5]


# '1,234.5' in quotes is read as one thousand two hundred thirty-four and a half.
def test_thousands_separator_with_dot_decimal():
    r = parse_csv(rows('2026-10-01 00:00:00,M1,"1,234.5",kW'), S)
    assert r.readings[0].kw == 1234.5


# A supplier with different column names and date format works once mapped in settings.
def test_custom_columns_and_format():
    s = S.replace({"csv.col_timestamp": "Time", "csv.col_meter": "Meter", "csv.col_value": "Reading", "csv.col_unit": "", "csv.timestamp_format": "%d/%m/%Y %H:%M"})
    r = parse_csv(b"Time,Meter,Reading\n01/10/2026 00:00,M1,7\n", s)
    assert r.readings[0].kw == 7 and r.readings[0].ts.month == 10 and r.readings[0].ts.day == 1


# If required columns are absent, the message names what was needed AND what the file actually has.
def test_missing_columns_are_named():
    r = parse_csv(b"when,which,what\n1,2,3\n", S)
    assert r.fatal and "'timestamp'" in r.fatal and "'when'" in r.fatal


# Empty files, whitespace-only files and header-only files are all fatal (nothing to import).
@pytest.mark.parametrize("data", [b"", b"   \n\n", b"timestamp,meter_id,value,unit\n"])
def test_empty_files(data):
    assert parse_csv(data, S).fatal


# Excel on Windows quirks: a hidden byte-order mark and the cp1252 encoding must not garble names like 'Zahler-1' with an umlaut.
def test_bom_and_windows_encoding():
    r = parse_csv("﻿timestamp,meter_id,value,unit\n2026-10-01 00:00:00,Zähler-1,1,kW\n".encode("utf-8"), S)
    assert r.readings[0].meter_id == "Zähler-1"
    r = parse_csv("timestamp,meter_id,value,unit\n2026-10-01 00:00:00,Zähler-1,1,kW\n".encode("cp1252"), S)
    assert r.readings[0].meter_id == "Zähler-1"


# Timestamps carrying a time-zone offset (+02:00) or 'Z' are converted correctly to UTC.
def test_offsets_and_z_are_honoured():
    r = parse_csv(rows("2026-10-01T02:00:00+02:00,M1,1,kW", "2026-10-01T00:15:00Z,M1,1,kW"), S)
    assert [x.ts.hour for x in r.readings] == [0, 0] and [x.ts.minute for x in r.readings] == [0, 15]


# Clock-change traps (London): 01:30-02:00 on 29 March does not exist -> rejected; 01:30 on 25 October happens twice -> accepted
# with a warning that the first occurrence was assumed.
def test_dst_nonexistent_and_ambiguous_local_times():
    s = S.replace({"building.timezone": "Europe/London"})
    r = parse_csv(rows("2026-03-29 01:30:00,M1,1,kW", "2026-03-29 02:00:00,M1,1,kW"), s)          # 01:00-02:00 does not exist
    assert len(r.readings) == 1 and any(i.kind == "nonexistent_local_time" for i in r.issues)
    r = parse_csv(rows("2026-10-25 01:30:00,M1,1,kW"), s)                                         # 01:30 happens twice
    assert any(i.kind == "ambiguous_local_time" for i in r.issues) and len(r.readings) == 1


# Eight bad values in a row produce ONE summary line with count = 8, not eight lines. Keeps reports readable.
def test_one_bad_habit_gives_one_summary_line():
    lines = [f"2026-10-01 {h:02d}:{m:02d}:00,M1,abc,kW" for h in range(2) for m in (0, 15, 30, 45)]
    r = parse_csv(rows(*lines, "2026-10-01 03:00:00,M1,1,kW"), S)
    bad = [i for i in r.issues if i.kind == "bad_value"]
    assert len(bad) == 1 and bad[0].count == 8
