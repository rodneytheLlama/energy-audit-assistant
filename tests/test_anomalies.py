"""Rule-based anomaly detection: each rule fires at its threshold and not below it."""
# WHAT THIS FILE PROVES: each smoke alarm (anomaly rule in anomalies.py) goes off at its threshold and stays quiet just
# below it. The pattern: eight normal weekdays build up a 'typical' level, then a ninth day is made slightly worse
# and we check which flags appear. Default dials: daily energy warn 1.25x / critical 1.5x of typical; low warn 0.6x /
# critical 0.3x; spike 2x / 3x (and at least 15 kW extra for 2 intervals); overnight baseload 1.3x / 1.6x; peak 1.2x / 1.4x.
from __future__ import annotations

import json

import pytest

from helpers import build_db, day_rows, metrics, rules

# Eight earlier weekdays (the 'history' used to work out typical), and the day under test (a Thursday).
WEEKDAYS = ["2026-09-14", "2026-09-15", "2026-09-16", "2026-09-17", "2026-09-18", "2026-09-21", "2026-09-22", "2026-09-23"]   # Mon-Fri, Mon-Wed
TEST_DAY = "2026-09-24"                                                                                                         # a Thursday


# The typical pretend office day: about 30 kW overnight, about 100 kW from 08:00 to 17:00 (slots 32-67).
# The tiny jitter matters: a perfectly flat line would, correctly, look like a stuck meter.
def shape(i):
    """A plain office day: 30 kW overnight, 100 kW from 08:00 to 17:00."""
    return (100 if 32 <= i < 68 else 30) + (i % 3) * 0.4          # real meters jitter; a perfectly flat line would (rightly) look stuck


# Rows for the eight history days.
def base_rows(meter="M"):
    rows = []
    for d in WEEKDAYS:
        rows += day_rows(meter, d, shape)
    return rows


# Build a database from the history days plus a test day shaped by fn, and hand back its connection and settings.
def scenario(tmp_path, fn, meter="M", **kw):
    ctx, conn, s = build_db(tmp_path, base_rows(meter) + day_rows(meter, TEST_DAY, fn), **kw)
    return conn, s


# SCENARIO: an ordinary day identical to the history. EXPECTED: no flags at all (no false alarms).
def test_normal_day_has_no_flags(tmp_path):
    conn, _ = scenario(tmp_path, shape)
    assert rules(conn, TEST_DAY) == set()


# SCENARIO: the test day is multiplied by 1.24, 1.26 and 1.51.
# EXPECTED: just under 1.25x = nothing; 1.26x = warning; 1.51x = critical. Proves the lines sit where the settings say.
@pytest.mark.parametrize("factor,expected", [(1.24, set()), (1.26, {("daily_energy_high", "warning")}), (1.51, {("daily_energy_high", "critical")})])
def test_daily_high_thresholds(tmp_path, factor, expected):
    conn, _ = scenario(tmp_path, lambda i: shape(i) * factor)
    got = {r for r in rules(conn, TEST_DAY, "M") if r[0] == "daily_energy_high"}
    assert got == expected


# The mirror image for unusually LOW days: 0.61x = nothing; 0.59x = warning (under 0.6); 0.29x = critical (under 0.3).
@pytest.mark.parametrize("factor,expected", [(0.61, set()), (0.59, {("daily_energy_low", "warning")}), (0.29, {("daily_energy_low", "critical")})])
def test_daily_low_thresholds(tmp_path, factor, expected):
    conn, _ = scenario(tmp_path, lambda i: shape(i) * factor)
    got = {r for r in rules(conn, TEST_DAY, "M") if r[0] == "daily_energy_low"}
    assert got == expected


# A spike must be BIG enough and LONG enough. Cases: one reading only (too short); 40 vs 30 kW (1.33x, too small);
# 50 vs 30 (1.67x, under the 2x warning); 70 (2.33x, 40 kW extra) = warning; 120 (4x) = critical. The critical spike is
# reported as 05:00-06:00 (slots 20-23 = 4 readings = 1 hour) with the observed 120 kW.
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


# SCENARIO: a tiny load of 3 kW briefly reaches 8 kW. That is 2.7x typical - but only 5 kW extra, below the 15 kW floor.
# EXPECTED: ignored; the floor stops noise on small loads from crying wolf.
def test_min_excess_stops_noise_on_small_loads(tmp_path):
    # 3 kW overnight spiking to 8 kW is 2.7x but only 5 kW excess: ignored
    rows = []
    for d in WEEKDAYS:
        rows += day_rows("M", d, lambda i: 3)
    rows += day_rows("M", TEST_DAY, lambda i: 8 if 4 <= i < 10 else 3)
    _, conn, _ = build_db(tmp_path, rows)
    assert not any(r[0] == "interval_spike" for r in rules(conn, TEST_DAY))


# Overnight (00:00-05:00, slots 0-19) normally 30 kW. 38 kW = 1.27x (under 1.3, quiet); 42 kW = 1.4x warning; 60 kW = 2x critical.
def test_night_baseload_rule(tmp_path):
    ok = scenario(tmp_path / "a", lambda i: 38 if i < 20 else shape(i))[0]                             # 38/30 = 1.27: below the 1.3 warning
    assert not any(r[0] == "night_baseload_high" for r in rules(ok, TEST_DAY))
    warn = scenario(tmp_path / "b", lambda i: 42 if i < 20 else shape(i))[0]                           # 1.4x
    assert ("night_baseload_high", "warning") in rules(warn, TEST_DAY)
    crit = scenario(tmp_path / "c", lambda i: 60 if i < 20 else shape(i))[0]                           # 2x
    assert ("night_baseload_high", "critical") in rules(crit, TEST_DAY)


# A single reading of 145 kW against a typical peak near 100 = 1.45x -> critical. Then the optional absolute ceiling:
# with a limit of 105 kW a 108 kW peak is critical; with the limit set to 0 the rule is switched off.
def test_peak_demand_rule_and_hard_limit(tmp_path):
    conn, _ = scenario(tmp_path / "a", lambda i: 145 if i == 50 else shape(i))                         # 1.45x typical peak, single interval
    assert ("peak_demand_high", "critical") in rules(conn, TEST_DAY)
    conn, _ = scenario(tmp_path / "b", lambda i: 108 if i == 50 else shape(i), **{"anomaly.peak_kw_limit": 105})
    assert ("peak_limit_exceeded", "critical") in rules(conn, TEST_DAY)
    conn, _ = scenario(tmp_path / "c", lambda i: 108 if i == 50 else shape(i), **{"anomaly.peak_kw_limit": 0})
    assert not any(r[0] == "peak_limit_exceeded" for r in rules(conn, TEST_DAY))


# A stuck meter repeats the same number. Eight or more identical readings at a real load = flagged; seven = not yet;
# twenty identical readings at 0.2 kW = not flagged, because a meter reading near zero is just 'off', not broken.
def test_flatline_rule(tmp_path):
    def stuck(n, v):
        return lambda i: v if 40 <= i < 40 + n else shape(i) + (i % 3) * 0.7                       # live readings jitter, a stuck meter does not
    rows = []
    for d in WEEKDAYS:
        rows += day_rows("M", d, lambda i: shape(i) + (i % 3) * 0.7)
    for n, v, flagged in ((8, 80, True), (7, 80, False), (20, 0.2, False)):
        _, conn, _ = build_db(tmp_path / f"{n}_{v}", rows + day_rows("M", TEST_DAY, stuck(n, v)))
        assert any(r[0] == "flatline" for r in rules(conn, TEST_DAY)) == flagged, (n, v)


# 15 of 96 readings missing leaves 81 received = 84.4% -> a data-quality warning (below the 90% minimum). Missing
# over a third of the day escalates to critical.
def test_low_coverage_rule(tmp_path):
    conn, _ = scenario(tmp_path, lambda i: None if 30 <= i < 45 else shape(i))                          # 15 of 96 intervals missing = 84% received
    assert ("low_coverage", "warning") in rules(conn, TEST_DAY)
    row = conn.execute("SELECT * FROM anomalies WHERE rule='low_coverage'").fetchone()
    assert "84.4%" in row["message"] and "81 of 96" in row["message"]
    conn, _ = scenario(tmp_path / "half", lambda i: None if i < 60 else shape(i))
    assert ("low_coverage", "critical") in rules(conn, TEST_DAY)


# SCENARIO: so much data is missing that energy looks 'low'.
# EXPECTED: no daily-energy flag. A day with holes cannot be fairly judged on its total, so only the data-quality flag speaks.
def test_incomplete_days_do_not_raise_energy_flags(tmp_path):
    conn, _ = scenario(tmp_path, lambda i: None if i < 60 else shape(i))                                 # lots missing -> energy looks 'low' but is not judged
    assert not any(r[0].startswith("daily_energy") for r in rules(conn, TEST_DAY))


# SCENARIO: only two earlier days exist and today is 3x normal.
# EXPECTED: no flags, because there is no baseline yet (the system declines to compare rather than guess).
def test_no_ratio_flags_without_enough_history(tmp_path):
    rows = day_rows("M", "2026-09-22", shape) + day_rows("M", "2026-09-23", shape) + day_rows("M", TEST_DAY, lambda i: shape(i) * 3)
    _, conn, _ = build_db(tmp_path, rows)
    assert metrics(conn, TEST_DAY, "M")["baseline_kwh"] is None
    assert rules(conn, TEST_DAY) == set()


# SCENARIO: a quiet weekday declared a holiday. EXPECTED: it is treated as a weekend and compared with weekends -
# no flag. Without the declaration the same quiet day is a weekday at roughly half of normal -> 'daily energy low'.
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


# With only one meter counted, the building total equals that meter. EXPECTED: the same fault is reported once (for the
# meter), not twice.
def test_building_rules_not_duplicated_when_only_one_meter_counts(tmp_path):
    conn, _ = scenario(tmp_path, lambda i: shape(i) * 1.6)
    scopes = [r["scope"] for r in conn.execute("SELECT scope FROM anomalies WHERE rule='daily_energy_high'")]
    assert scopes == ["M"]                                           # the building total equals this meter, so it is not flagged twice


# Re-running the analysis must not duplicate flags, and must not erase a person's review (who reviewed it and their note).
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


# If a corrected file fixes the data and the day is re-analysed, the flag is removed rather than left behind.
def test_flag_disappears_when_the_data_is_corrected(tmp_path):
    from energyaudit.analysis import analyse_days
    from energyaudit.ingest import import_csv
    from helpers import csv_bytes
    conn, s = scenario(tmp_path, lambda i: shape(i) * 1.6)
    assert rules(conn, TEST_DAY)
    import_csv(conn, s, csv_bytes(day_rows("M", TEST_DAY, shape)), "fixed.csv", "t")
    analyse_days(conn, s, [TEST_DAY])
    assert rules(conn, TEST_DAY) == set()


# Proof the dials really work: raise the warning level to 1.4x and a 1.3x day is no longer flagged.
def test_thresholds_come_from_settings(tmp_path):
    conn, _ = scenario(tmp_path, lambda i: shape(i) * 1.3, **{"anomaly.daily_high_warn": 1.4, "anomaly.daily_high_critical": 1.8})
    assert not any(r[0] == "daily_energy_high" for r in rules(conn, TEST_DAY))


# ------------------------------------------------------------------------ against the injected faults in the sample data
# ---- Scoring against the planted faults ----
# The sample data has faults planted on purpose (answer key: ground_truth.json). EXPECT says which rule should catch
# each kind of fault.
EXPECT = {"night_baseload": {"night_baseload_high"}, "spike": {"interval_spike", "peak_demand_high"}, "daily_high": {"daily_energy_high"},
          "daily_low": {"daily_energy_low"}, "flatline": {"flatline"}, "gap": {"low_coverage"}}


# Every planted fault must be caught by at least one matching rule (recall = 100%).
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


# And the reverse: on days with no planted fault, critical flags must be rare (at most 3% of days), so the system
# does not cry wolf.
def test_few_flags_on_days_without_faults(loaded):
    ctx, info, d = loaded
    truth = json.loads((d / info["ground_truth"]).read_text())
    bad_days = {e["day"] for e in truth["events"]}
    conn = ctx.connect()
    days = [r["day"] for r in conn.execute("SELECT DISTINCT day FROM daily_metrics WHERE day>=?", ("2026-07-20",))]
    clean = [x for x in days if x not in bad_days]
    flagged = [x for x in clean if conn.execute("SELECT 1 FROM anomalies WHERE day=? AND severity='critical'", (x,)).fetchone()]
    assert len(flagged) <= 0.03 * len(clean)                         # critical flags on fault-free days stay rare
