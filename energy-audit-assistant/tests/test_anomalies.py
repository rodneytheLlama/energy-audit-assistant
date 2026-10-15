"""Rule-based anomaly detection: each rule fires at its threshold and not below it."""
from __future__ import annotations

import json

import pytest

from helpers import build_db, day_rows, metrics, rules

WEEKDAYS = ["2026-09-14", "2026-09-15", "2026-09-16", "2026-09-17", "2026-09-18", "2026-09-21", "2026-09-22", "2026-09-23"]   # Mon-Fri, Mon-Wed
TEST_DAY = "2026-09-24"                                                                                                         # a Thursday


def shape(i):
    """A plain office day: 30 kW overnight, 100 kW from 08:00 to 17:00."""
    return (100 if 32 <= i < 68 else 30) + (i % 3) * 0.4          # real meters jitter; a perfectly flat line would (rightly) look stuck


def base_rows(meter="M"):
    rows = []
    for d in WEEKDAYS:
        rows += day_rows(meter, d, shape)
    return rows


def scenario(tmp_path, fn, meter="M", **kw):
    ctx, conn, s = build_db(tmp_path, base_rows(meter) + day_rows(meter, TEST_DAY, fn), **kw)
    return conn, s


def test_normal_day_has_no_flags(tmp_path):
    conn, _ = scenario(tmp_path, shape)
    assert rules(conn, TEST_DAY) == set()


@pytest.mark.parametrize("factor,expected", [(1.24, set()), (1.26, {("daily_energy_high", "warning")}), (1.51, {("daily_energy_high", "critical")})])
def test_daily_high_thresholds(tmp_path, factor, expected):
    conn, _ = scenario(tmp_path, lambda i: shape(i) * factor)
    got = {r for r in rules(conn, TEST_DAY, "M") if r[0] == "daily_energy_high"}
    assert got == expected


@pytest.mark.parametrize("factor,expected", [(0.61, set()), (0.59, {("daily_energy_low", "warning")}), (0.29, {("daily_energy_low", "critical")})])
def test_daily_low_thresholds(tmp_path, factor, expected):
    conn, _ = scenario(tmp_path, lambda i: shape(i) * factor)
    got = {r for r in rules(conn, TEST_DAY, "M") if r[0] == "daily_energy_low"}
    assert got == expected


def test_interval_spike_needs_duration_and_size(tmp_path):
    one = scenario(tmp_path / "a", lambda i: 400 if i == 20 else shape(i))[0]                         # one interval only
    assert not any(r[0] == "interval_spike" for r in rules(one, TEST_DAY))
    small = scenario(tmp_path / "b", lambda i: 40 if 20 <= i < 24 else shape(i))[0]                    # 40 vs 30 kW: ratio 1.33
    assert not any(r[0] == "interval_spike" for r in rules(small, TEST_DAY))
    tiny = scenario(tmp_path / "c", lambda i: 50 if 20 <= i < 24 else shape(i))[0]                     # 1.67x: below the 2x warning
    assert not any(r[0] == "interval_spike" for r in rules(tiny, TEST_DAY))
    warn = scenario(tmp_path / "d", lambda i: 70 if 20 <= i < 24 else shape(i))[0]                     # 2.33x, 40 kW excess
    assert ("interval_spike", "warning") in rules(warn, TEST_DAY)
    crit = scenario(tmp_path / "e", lambda i: 120 if 20 <= i < 24 else shape(i))[0]                    # 4x
    assert ("interval_spike", "critical") in rules(crit, TEST_DAY)
    row = crit.execute("SELECT * FROM anomalies WHERE rule='interval_spike'").fetchone()
    assert row["start_local"] == "05:00" and row["end_local"] == "06:00" and row["duration_hours"] == 1.0 and row["observed"] == 120


def test_min_excess_stops_noise_on_small_loads(tmp_path):
    # 3 kW overnight spiking to 8 kW is 2.7x but only 5 kW excess: ignored
    rows = []
    for d in WEEKDAYS:
        rows += day_rows("M", d, lambda i: 3)
    rows += day_rows("M", TEST_DAY, lambda i: 8 if 4 <= i < 10 else 3)
    _, conn, _ = build_db(tmp_path, rows)
    assert not any(r[0] == "interval_spike" for r in rules(conn, TEST_DAY))


def test_night_baseload_rule(tmp_path):
    ok = scenario(tmp_path / "a", lambda i: 38 if i < 20 else shape(i))[0]                             # 38/30 = 1.27: below the 1.3 warning
    assert not any(r[0] == "night_baseload_high" for r in rules(ok, TEST_DAY))
    warn = scenario(tmp_path / "b", lambda i: 42 if i < 20 else shape(i))[0]                           # 1.4x
    assert ("night_baseload_high", "warning") in rules(warn, TEST_DAY)
    crit = scenario(tmp_path / "c", lambda i: 60 if i < 20 else shape(i))[0]                           # 2x
    assert ("night_baseload_high", "critical") in rules(crit, TEST_DAY)


def test_peak_demand_rule_and_hard_limit(tmp_path):
    conn, _ = scenario(tmp_path / "a", lambda i: 145 if i == 50 else shape(i))                         # 1.45x typical peak, single interval
    assert ("peak_demand_high", "critical") in rules(conn, TEST_DAY)
    conn, _ = scenario(tmp_path / "b", lambda i: 108 if i == 50 else shape(i), **{"anomaly.peak_kw_limit": 105})
    assert ("peak_limit_exceeded", "critical") in rules(conn, TEST_DAY)
    conn, _ = scenario(tmp_path / "c", lambda i: 108 if i == 50 else shape(i), **{"anomaly.peak_kw_limit": 0})
    assert not any(r[0] == "peak_limit_exceeded" for r in rules(conn, TEST_DAY))


def test_flatline_rule(tmp_path):
    def stuck(n, v):
        return lambda i: v if 40 <= i < 40 + n else shape(i) + (i % 3) * 0.7                       # live readings jitter, a stuck meter does not
    rows = []
    for d in WEEKDAYS:
        rows += day_rows("M", d, lambda i: shape(i) + (i % 3) * 0.7)
    for n, v, flagged in ((8, 80, True), (7, 80, False), (20, 0.2, False)):
        _, conn, _ = build_db(tmp_path / f"{n}_{v}", rows + day_rows("M", TEST_DAY, stuck(n, v)))
        assert any(r[0] == "flatline" for r in rules(conn, TEST_DAY)) == flagged, (n, v)


def test_low_coverage_rule(tmp_path):
    conn, _ = scenario(tmp_path, lambda i: None if 30 <= i < 45 else shape(i))                          # 15 of 96 intervals missing = 84% received
    assert ("low_coverage", "warning") in rules(conn, TEST_DAY)
    row = conn.execute("SELECT * FROM anomalies WHERE rule='low_coverage'").fetchone()
    assert "84.4%" in row["message"] and "81 of 96" in row["message"]
    conn, _ = scenario(tmp_path / "half", lambda i: None if i < 60 else shape(i))
    assert ("low_coverage", "critical") in rules(conn, TEST_DAY)


def test_incomplete_days_do_not_raise_energy_flags(tmp_path):
    conn, _ = scenario(tmp_path, lambda i: None if i < 60 else shape(i))                                 # lots missing -> energy looks 'low' but is not judged
    assert not any(r[0].startswith("daily_energy") for r in rules(conn, TEST_DAY))


def test_no_ratio_flags_without_enough_history(tmp_path):
    rows = day_rows("M", "2026-09-22", shape) + day_rows("M", "2026-09-23", shape) + day_rows("M", TEST_DAY, lambda i: shape(i) * 3)
    _, conn, _ = build_db(tmp_path, rows)
    assert metrics(conn, TEST_DAY, "M")["baseline_kwh"] is None
    assert rules(conn, TEST_DAY) == set()


def test_holidays_are_compared_with_weekends(tmp_path):
    rows = base_rows()
    for d in ("2026-09-12", "2026-09-13", "2026-09-19", "2026-09-20", "2026-09-26"):                    # weekends: low, quiet
        rows += day_rows("M", d, lambda i: 30 + (i % 3) * 0.4)
    rows += day_rows("M", TEST_DAY, lambda i: 30 + (i % 3) * 0.4)                                                        # a quiet weekday that is a declared holiday
    _, conn, _ = build_db(tmp_path, rows, **{"analysis.holidays": TEST_DAY})
    m = metrics(conn, TEST_DAY, "M")
    assert m["day_type"] == "weekend" and rules(conn, TEST_DAY) == set()
    # the same quiet day without the declaration is a weekday at about 54% of normal
    _, conn2, _ = build_db(tmp_path / "x", rows)
    assert ("daily_energy_low", "warning") in rules(conn2, TEST_DAY, "M")


def test_building_rules_not_duplicated_when_only_one_meter_counts(tmp_path):
    conn, _ = scenario(tmp_path, lambda i: shape(i) * 1.6)
    scopes = [r["scope"] for r in conn.execute("SELECT scope FROM anomalies WHERE rule='daily_energy_high'")]
    assert scopes == ["M"]                                           # the building total equals this meter, so it is not flagged twice


def test_recompute_is_idempotent_and_keeps_acknowledgements(tmp_path):
    from energyaudit.analysis import analyse_days
    conn, s = scenario(tmp_path, lambda i: shape(i) * 1.6)
    n = conn.execute("SELECT COUNT(*) c FROM anomalies").fetchone()["c"]
    aid = conn.execute("SELECT id FROM anomalies WHERE day=?", (TEST_DAY,)).fetchone()["id"]
    conn.execute("UPDATE anomalies SET status='acknowledged', ack_by='ann', ack_note='known event' WHERE id=?", (aid,))
    conn.commit()
    analyse_days(conn, s, [TEST_DAY])
    analyse_days(conn, s, [TEST_DAY])
    assert conn.execute("SELECT COUNT(*) c FROM anomalies").fetchone()["c"] == n
    row = conn.execute("SELECT status, ack_by, ack_note FROM anomalies WHERE id=?", (aid,)).fetchone()
    assert tuple(row) == ("acknowledged", "ann", "known event")


def test_flag_disappears_when_the_data_is_corrected(tmp_path):
    from energyaudit.analysis import analyse_days
    from energyaudit.ingest import import_csv
    from helpers import csv_bytes
    conn, s = scenario(tmp_path, lambda i: shape(i) * 1.6)
    assert rules(conn, TEST_DAY)
    import_csv(conn, s, csv_bytes(day_rows("M", TEST_DAY, shape)), "fixed.csv", "t")
    analyse_days(conn, s, [TEST_DAY])
    assert rules(conn, TEST_DAY) == set()


def test_thresholds_come_from_settings(tmp_path):
    conn, _ = scenario(tmp_path, lambda i: shape(i) * 1.3, **{"anomaly.daily_high_warn": 1.4, "anomaly.daily_high_critical": 1.8})
    assert not any(r[0] == "daily_energy_high" for r in rules(conn, TEST_DAY))


# ------------------------------------------------------------------------ against the injected faults in the sample data
EXPECT = {"night_baseload": {"night_baseload_high"}, "spike": {"interval_spike", "peak_demand_high"}, "daily_high": {"daily_energy_high"},
          "daily_low": {"daily_energy_low"}, "flatline": {"flatline"}, "gap": {"low_coverage"}}


def test_every_injected_fault_is_found(loaded):
    ctx, info, d = loaded
    truth = json.loads((d / info["ground_truth"]).read_text())["events"]
    conn = ctx.connect()
    missed = []
    for ev in truth:
        found = {r["rule"] for r in conn.execute("SELECT rule FROM anomalies WHERE day=?", (ev["day"],))}
        if not (found & EXPECT[ev["kind"]]):
            missed.append(ev)
    assert not missed, missed
    assert len(truth) >= 10


def test_few_flags_on_days_without_faults(loaded):
    ctx, info, d = loaded
    truth = json.loads((d / info["ground_truth"]).read_text())
    bad_days = {e["day"] for e in truth["events"]}
    conn = ctx.connect()
    days = [r["day"] for r in conn.execute("SELECT DISTINCT day FROM daily_metrics WHERE day>=?", ("2026-07-20",))]
    clean = [x for x in days if x not in bad_days]
    flagged = [x for x in clean if conn.execute("SELECT 1 FROM anomalies WHERE day=? AND severity='critical'", (x,)).fetchone()]
    assert len(flagged) <= 0.03 * len(clean)                         # critical flags on fault-free days stay rare
