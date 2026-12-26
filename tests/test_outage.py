"""Energy ranges when readings are missing: the truth must lie inside, and the cause must be told apart."""
# WHAT THIS FILE CHECKS: with a synthetic site whose true energy is known, (1) days without gaps get a zero-width range,
# (2) every day that gets an upper bound contains the true energy, (3) building-wide silence is told apart from a single
# meter's silence, (4) a day with too little history is marked unbounded instead of guessed, (5) the "profile" method is
# tighter than the "global" one.
from __future__ import annotations

import pytest
from helpers import build_db

from energyaudit import outage
from energyaudit.analysis import analyse_all
from energyaudit.sampledata_outage import generate_site

DAYS = 40


def _db(tmp_path, site, patch=None):
    ctx, conn, s = build_db(tmp_path, site.csv_rows())
    return ctx, conn, s


def _truth_check(conn, site):
    """(gap days with an upper bound, how many of them contain the truth, gap days left unbounded) for the building."""
    n = ok = unb = 0
    for di in range(site.days):
        b = outage.get_bounds(conn, site.day_str(di))
        if b is None or b["missing_intervals"] == 0:
            continue
        if b["kwh_high"] is None:
            unb += 1
            continue
        n += 1
        ok += b["kwh_low"] - 1e-6 <= site.building_true_kwh(di) <= b["kwh_high"] + 1e-6
    return n, ok, unb


def test_no_gaps_means_zero_width_range(tmp_path):
    site = generate_site(seed=3, days=12, n_meters=4, interval_min=15)
    _, conn, _ = _db(tmp_path, site)
    for di in range(site.days):
        b = outage.get_bounds(conn, site.day_str(di))
        assert b["cause"] == "none" and b["missing_intervals"] == 0
        assert b["kwh_low"] == pytest.approx(b["kwh_recorded"]) and b["kwh_high"] == pytest.approx(b["kwh_recorded"])
        assert b["kwh_recorded"] == pytest.approx(site.building_true_kwh(di), rel=1e-3)


def test_true_energy_is_inside_the_range(tmp_path):
    """Coverage is empirical, not a theorem (a day can be busier than anything seen before), so it is measured and must be >= 97%."""
    n = ok = unb = 0
    for seed in (1, 2, 3, 4, 5, 6):
        site = generate_site(seed=seed, days=DAYS, n_meters=6, interval_min=15, outage_rate=0.35)
        assert site.events, "the site should contain outages"
        _, conn, _ = _db(tmp_path / f"s{seed}", site)
        a, b, c = _truth_check(conn, site)
        n, ok, unb = n + a, ok + b, unb + c
    assert n >= 60, f"too few bounded gap days ({n}) to judge coverage"
    assert ok / n >= 0.97, f"truth inside the range on only {ok}/{n} gap days"
    assert unb <= n // 2                # only the first weeks (weekends need ~3 weeks) lack five comparable days


def test_building_wide_silence_is_told_apart_from_one_meter(tmp_path):
    site = generate_site(seed=5, days=22, n_meters=6, interval_min=15, outage_days={14: ("grid", 3.0), 16: ("meter", 3.0)})
    _, conn, _ = _db(tmp_path, site)
    grid, one = outage.get_bounds(conn, site.day_str(14)), outage.get_bounds(conn, site.day_str(16))
    assert grid["cause"] == "building_wide" and one["cause"] == "single_meter"
    assert grid["kwh_low"] == pytest.approx(grid["kwh_recorded"])     # the power may have been off: nothing is added to the low end
    assert one["kwh_low"] > one["kwh_recorded"]                       # one meter silent: the building was powered, so at least its minimum
    assert grid["kwh_high"] > grid["kwh_low"] and one["kwh_high"] > one["kwh_low"]
    # the silent meter's own row carries the range, the others stay exact
    ev = site.events[1]
    m = ev.meters[0]
    assert outage.get_bounds(conn, site.day_str(16), m)["kwh_high"] > outage.get_bounds(conn, site.day_str(16), m)["kwh_recorded"]
    other = [x for x in site.meters if x != m][0]
    assert outage.get_bounds(conn, site.day_str(16), other)["missing_intervals"] == 0


def test_two_meters_cannot_show_building_wide(tmp_path):
    """With fewer than min_meters meters a shared gap cannot be called building-wide."""
    p = outage.OutageParams()
    assert outage.classify_slot(2, 2, p) == "several_meters" and outage.classify_slot(1, 2, p) == "single_meter"
    assert outage.classify_slot(4, 6, p) == "building_wide" and outage.classify_slot(2, 6, p) == "several_meters"
    assert outage.classify_slot(0, 6, p) == "none"


def test_too_little_history_is_unbounded_not_guessed(tmp_path):
    site = generate_site(seed=6, days=6, n_meters=4, interval_min=15, outage_days={2: ("gateway", 1.5)})
    _, conn, _ = _db(tmp_path, site)
    b = outage.get_bounds(conn, site.day_str(2))
    assert b["kwh_high"] is None and b["bounded"] == 0 and b["missing_intervals"] > 0


def test_profile_method_is_tighter_than_global(tmp_path):
    site = generate_site(seed=7, days=30, n_meters=6, interval_min=15, outage_days={20: ("gateway", 3.5), 25: ("meter", 3.5)})
    ctx, conn, s = _db(tmp_path, site)
    from energyaudit.analysis import Analyzer
    az = Analyzer(conn, s)
    got = {}
    for method in ("profile", "global"):
        az.outage_params = outage.OutageParams(method=method)
        for d in range(site.days):
            az.compute_day(site.day_str(d))
        got[method] = [outage.get_bounds(conn, site.day_str(d)) for d in (20, 25)]
    prof, glob = got["profile"], got["global"]
    for p, g in zip(prof, glob):
        assert (p["kwh_high"] - p["kwh_low"]) < (g["kwh_high"] - g["kwh_low"])
        assert g["kwh_low"] - 1e-6 <= site.building_true_kwh(20 if p is prof[0] else 25) <= g["kwh_high"] + 1e-6


def test_energy_flags_use_the_range_not_the_partial_total(tmp_path):
    """Missing readings must neither raise a false 'low' alarm nor hide a day that is certainly high."""
    from helpers import rules
    # day 14: a 6 h logger failure on an ordinary day -> the range contains the typical level -> no energy flag
    site = generate_site(seed=8, days=22, n_meters=6, interval_min=15, outage_days={14: ("gateway", 6.0)})
    _, conn, _ = _db(tmp_path / "a", site)
    assert not {r for r, _ in rules(conn, site.day_str(14))} & {"daily_energy_low", "daily_energy_high"}
    # same outage, but the building really used 2.5x its normal load: even the lowest possible total is far above typical
    site2 = generate_site(seed=8, days=22, n_meters=6, interval_min=15, outage_days={14: ("gateway", 6.0)})
    n = site2.slots_per_day
    for m in site2.meters:
        for i in range(14 * n, 15 * n):
            if site2.observed[m][i] is not None:
                site2.observed[m][i] = round(site2.observed[m][i] * 2.5, 4)
                site2.true_kw[m][i] = site2.observed[m][i]
    _, conn2, _ = _db(tmp_path / "b", site2)
    found = {r: sev for r, sev in rules(conn2, site2.day_str(14))}
    assert "daily_energy_high" in found
    msg = conn2.execute("SELECT message FROM anomalies WHERE day=? AND rule='daily_energy_high' AND scope='__BUILDING__'", (site2.day_str(14),)).fetchone()[0]
    assert "at least" in msg and "readings were missing" in msg
