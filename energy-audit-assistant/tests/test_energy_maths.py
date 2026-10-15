"""The energy maths, checked against hand-computed answers."""
from __future__ import annotations

import pytest

from helpers import build_db, day_rows, metrics

MAIN_ONLY = '\n[meters.MAIN]\nlabel = "Main"\ninclude_in_total = true\n[meters.SUB]\nlabel = "Sub"\ninclude_in_total = false\n'


def test_constant_load_known_answers(tmp_path):
    _, conn, _ = build_db(tmp_path, day_rows("M", "2026-10-01", lambda i: 100))
    m = metrics(conn, "2026-10-01", "M")
    assert m["total_kwh"] == pytest.approx(2400.0)        # 100 kW x 24 h
    assert m["peak_kw"] == 100 and m["avg_kw"] == 100 and m["min_kw"] == 100
    assert m["load_factor_pct"] == pytest.approx(100.0)
    assert m["coverage_pct"] == 100 and m["intervals_present"] == 96 == m["intervals_expected"]


def test_shaped_day(tmp_path):
    # 100 kW from 08:00 to 17:00 (36 intervals), 20 kW for the other 60 intervals
    _, conn, _ = build_db(tmp_path, day_rows("M", "2026-10-01", lambda i: 100 if 32 <= i < 68 else 20))
    m = metrics(conn, "2026-10-01", "M")
    assert m["total_kwh"] == pytest.approx(36 * 25 + 60 * 5)          # 900 + 300
    assert m["peak_kw"] == 100 and m["peak_time_local"] == "08:00"     # first interval at the maximum
    assert m["avg_kw"] == pytest.approx((36 * 100 + 60 * 20) / 96)
    assert m["load_factor_pct"] == pytest.approx(100 * m["avg_kw"] / 100)
    assert m["night_baseload_kw"] == pytest.approx(20)                 # 00:00-05:00 average


def test_energy_unit_input_gives_identical_results(tmp_path):
    a = build_db(tmp_path / "a", day_rows("M", "2026-10-01", lambda i: 100))[1]
    b = build_db(tmp_path / "b", day_rows("M", "2026-10-01", lambda i: 25, unit="kWh"))[1]
    ma, mb = metrics(a, "2026-10-01", "M"), metrics(b, "2026-10-01", "M")
    for k in ("total_kwh", "peak_kw", "avg_kw", "load_factor_pct"):
        assert ma[k] == pytest.approx(mb[k])


def test_missing_readings_reduce_coverage_and_are_not_invented(tmp_path):
    _, conn, _ = build_db(tmp_path, day_rows("M", "2026-10-01", lambda i: None if 40 <= i < 44 else 100))     # one hour missing
    m = metrics(conn, "2026-10-01", "M")
    assert m["intervals_present"] == 92 and m["coverage_pct"] == pytest.approx(100 * 92 / 96)
    assert m["total_kwh"] == pytest.approx(92 * 25)                    # not scaled up: missing energy is reported as missing
    g = conn.execute("SELECT * FROM data_gaps WHERE day='2026-10-01'").fetchall()
    assert len(g) == 1 and g[0]["intervals"] == 4 and g[0]["start_ts_utc"] == "2026-10-01T10:00:00Z"


def test_daylight_saving_days_have_23_and_25_hours(tmp_path):
    from datetime import datetime, timezone
    tz = {"building.timezone": 'building.timezone = "Europe/London"'}
    patch = {r'^timezone\s*=.*$': 'timezone = "Europe/London"'}
    # spring forward: local day 2026-03-29 runs from 00:00 GMT to 00:00 BST = 23 hours
    rows = day_rows("M", None or "2026-03-29", lambda i: 100, start=datetime(2026, 3, 29, 0, 0, tzinfo=timezone.utc))
    rows += day_rows("M", "2026-03-30", lambda i: 100, start=datetime(2026, 3, 29, 23, 0, tzinfo=timezone.utc))[:1]   # next local day starts 23:00Z
    _, conn, _ = build_db(tmp_path / "spring", rows, patch=patch)
    m = metrics(conn, "2026-03-29", "M")
    assert m["intervals_expected"] == 92 and m["coverage_pct"] == pytest.approx(100) and m["total_kwh"] == pytest.approx(2300)
    # fall back: local day 2026-10-25 runs from 23:00Z on the 24th to 00:00Z on the 26th = 25 hours
    start = datetime(2026, 10, 24, 23, 0, tzinfo=timezone.utc)
    rows = [r for r in day_rows("M", "2026-10-24", lambda i: 100, start=start)]
    rows += day_rows("M", "2026-10-25", lambda i: 100, start=datetime(2026, 10, 25, 23, 0, tzinfo=timezone.utc))[:0]
    rows += [r for r in day_rows("M", "2026-10-25", lambda i: 100, start=datetime(2026, 10, 25, 23, 0, tzinfo=timezone.utc))][:4]
    # 25 hours = 100 intervals: feed 96 from 23:00Z plus the 4 that follow
    from datetime import timedelta
    rows = [f"{(start + timedelta(minutes=15 * i)):%Y-%m-%dT%H:%M:%SZ},M,100,kW" for i in range(100)]
    _, conn, _ = build_db(tmp_path / "fall", rows, patch=patch)
    m = metrics(conn, "2026-10-25", "M")
    assert m["intervals_expected"] == 100 and m["intervals_present"] == 100 and m["total_kwh"] == pytest.approx(2500)


def test_building_total_excludes_sub_meters(tmp_path):
    rows = day_rows("MAIN", "2026-10-01", lambda i: 100) + day_rows("SUB", "2026-10-01", lambda i: 40)
    _, conn, _ = build_db(tmp_path, rows, meters_toml=MAIN_ONLY)
    assert metrics(conn, "2026-10-01")["total_kwh"] == pytest.approx(2400)            # not 3360: the sub-meter is inside the main meter
    assert metrics(conn, "2026-10-01", "SUB")["total_kwh"] == pytest.approx(960)


def test_building_peak_is_peak_of_the_sum_not_sum_of_peaks(tmp_path):
    a = day_rows("A", "2026-10-01", lambda i: 100 if i == 40 else 10)       # A peaks at 10:00
    b = day_rows("B", "2026-10-01", lambda i: 100 if i == 56 else 10)       # B peaks at 14:00
    _, conn, _ = build_db(tmp_path, a + b)
    m = metrics(conn, "2026-10-01")
    assert m["peak_kw"] == 110 and m["peak_time_local"] in ("10:00", "14:00")        # 100 + 10, not 200
    assert m["total_kwh"] == pytest.approx(2 * (95 * 10 * 0.25 + 100 * 0.25))


def test_building_peak_ignores_intervals_where_a_meter_was_silent(tmp_path):
    a = day_rows("A", "2026-10-01", lambda i: 50)
    b = day_rows("B", "2026-10-01", lambda i: None if i < 48 else 50)       # B silent for the first half
    _, conn, _ = build_db(tmp_path, a + b)
    m = metrics(conn, "2026-10-01")
    assert m["peak_kw"] == 100                                              # only the aligned half counts; no spurious 50 kW "peak" or dip
    assert m["min_kw"] == 100
    assert m["total_kwh"] == pytest.approx(96 * 12.5 + 48 * 12.5)           # energy is whatever was actually received
    assert m["coverage_pct"] == pytest.approx(100 * 144 / 192)


def test_baseline_is_the_median_of_comparable_days_only(tmp_path):
    rows = []
    levels = {"2026-09-21": 90, "2026-09-22": 100, "2026-09-23": 110, "2026-09-24": 120, "2026-09-25": 500}   # Mon-Fri; one extreme day
    for d, kw in levels.items():
        rows += day_rows("M", d, lambda i, kw=kw: kw)
    rows += day_rows("M", "2026-09-26", lambda i: 5) + day_rows("M", "2026-09-27", lambda i: 5)               # a weekend: must not count
    rows += day_rows("M", "2026-09-28", lambda i: None if i < 60 else 100)                                    # a Monday with poor coverage: must not count
    rows += day_rows("M", "2026-09-29", lambda i: 105)                                                        # the day under test (Tuesday)
    _, conn, _ = build_db(tmp_path, rows)
    m = metrics(conn, "2026-09-29", "M")
    assert m["baseline_days_used"] == 5
    assert m["baseline_kwh"] == pytest.approx(110 * 24)            # median of 90,100,110,120,500 -> 110 kW all day; the 500 does not drag it up
    assert m["vs_baseline_pct"] == pytest.approx((105 / 110 - 1) * 100)
    assert m["delta_kwh"] == pytest.approx((105 - 110) * 24)


def test_no_baseline_until_enough_similar_days(tmp_path):
    rows = sum((day_rows("M", f"2026-09-{d}", lambda i: 100) for d in (21, 22, 23, 24)), [])     # 3 comparable days before the 24th
    _, conn, _ = build_db(tmp_path, rows)
    m = metrics(conn, "2026-09-24", "M")
    assert m["baseline_kwh"] is None and m["vs_baseline_pct"] is None and m["baseline_days_used"] == 3


def test_baseline_window_is_limited(tmp_path):
    rows = day_rows("M", "2026-07-01", lambda i: 999) + sum((day_rows("M", f"2026-09-{d:02d}", lambda i: 100) for d in range(14, 26)), [])
    _, conn, _ = build_db(tmp_path, rows, patch={r"^baseline_days\s*=.*$": "baseline_days = 28"})
    m = metrics(conn, "2026-09-25", "M")
    assert m["baseline_kwh"] == pytest.approx(2400)                   # the 1 July reading is older than 28 days


def test_reimport_with_correction_updates_figures(tmp_path):
    ctx, conn, s = build_db(tmp_path, day_rows("M", "2026-10-01", lambda i: 100))
    from energyaudit.analysis import analyse_days
    from energyaudit.ingest import import_csv
    from helpers import csv_bytes
    rep = import_csv(conn, s, csv_bytes(day_rows("M", "2026-10-01", lambda i: 50)), "fix.csv", "t")
    assert rep.rows_replaced == 96 and rep.rows_loaded == 0
    analyse_days(conn, s, ["2026-10-01"])
    assert metrics(conn, "2026-10-01", "M")["total_kwh"] == pytest.approx(1200)
