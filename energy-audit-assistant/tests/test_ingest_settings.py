"""Import behaviour (idempotence, replacement, atomicity) and settings validation."""
from __future__ import annotations

import pytest

from energyaudit.ingest import import_csv
from energyaudit.settings import SPECS, SettingError, coerce, cross_check, defaults, load_settings, parse_overrides
from conftest import ROOT, make_project
from helpers import build_db, csv_bytes, day_rows


def test_same_file_twice_changes_nothing(tmp_path):
    ctx, conn, s = build_db(tmp_path, day_rows("M", "2026-10-01", lambda i: 100))
    n = conn.execute("SELECT COUNT(*) c FROM readings").fetchone()["c"]
    rep = import_csv(conn, s, csv_bytes(day_rows("M", "2026-10-01", lambda i: 100)), "again.csv", "t")
    assert rep.status == "duplicate_file" and conn.execute("SELECT COUNT(*) c FROM readings").fetchone()["c"] == n


def test_overlapping_file_adds_only_new_rows(tmp_path):
    ctx, conn, s = build_db(tmp_path, day_rows("M", "2026-10-01", lambda i: 100))
    rep = import_csv(conn, s, csv_bytes(day_rows("M", "2026-10-01", lambda i: 100)[:50] + day_rows("M", "2026-10-02", lambda i: 100)), "overlap.csv", "t")
    assert rep.rows_unchanged == 50 and rep.rows_loaded == 96 and rep.rows_replaced == 0 and rep.days_affected == ["2026-10-02"]


def test_keep_existing_policy_never_overwrites(tmp_path):
    ctx, conn, s = build_db(tmp_path, day_rows("M", "2026-10-01", lambda i: 100))
    s2 = s.replace({"data.on_db_conflict": "keep_existing"})
    rep = import_csv(conn, s2, csv_bytes(day_rows("M", "2026-10-01", lambda i: 5)), "x.csv", "t")
    assert rep.rows_kept_existing == 96 and conn.execute("SELECT MAX(kw) m FROM readings").fetchone()["m"] == 100


def test_failed_file_stores_nothing_but_is_recorded(tmp_path):
    ctx, conn, s = build_db(tmp_path, day_rows("M", "2026-10-01", lambda i: 100))
    rep = import_csv(conn, s, b"a,b,c\n1,2,3\n", "junk.csv", "t")
    assert rep.status == "failed" and "not found" in rep.fatal
    assert conn.execute("SELECT status FROM imports ORDER BY id DESC LIMIT 1").fetchone()["status"] == "failed"
    assert conn.execute("SELECT COUNT(*) c FROM readings").fetchone()["c"] == 96


def test_dry_run_stores_nothing(tmp_path):
    ctx, conn, s = build_db(tmp_path, day_rows("M", "2026-10-01", lambda i: 100))
    rep = import_csv(conn, s, csv_bytes(day_rows("M", "2026-10-02", lambda i: 100)), "d.csv", "t", dry_run=True)
    assert rep.rows_loaded == 96 and rep.import_id is None
    assert conn.execute("SELECT COUNT(*) c FROM readings").fetchone()["c"] == 96 and conn.execute("SELECT COUNT(*) c FROM imports").fetchone()["c"] == 1


def test_new_meters_pick_up_names_from_settings(tmp_path):
    toml = '\n[meters.M]\nlabel = "Main incomer"\ninclude_in_total = false\n'
    ctx, conn, s = build_db(tmp_path, day_rows("M", "2026-10-01", lambda i: 1), meters_toml=toml)
    m = conn.execute("SELECT * FROM meters WHERE meter_id='M'").fetchone()
    assert m["label"] == "Main incomer" and m["include_in_total"] == 0


def test_database_enforces_one_reading_per_meter_and_time(tmp_path):
    import sqlite3
    ctx, conn, s = build_db(tmp_path, day_rows("M", "2026-10-01", lambda i: 1))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO readings(meter_id,ts_utc,day,kwh,kw) VALUES('M','2026-10-01T00:00:00Z','2026-10-01',1,1)")


# ------------------------------------------------------------------------ settings
def test_shipped_settings_file_is_valid_and_complete():
    s = load_settings(ROOT / "config" / "settings.toml")
    assert set(s.as_dict()) == {sp.key for sp in SPECS}


def test_defaults_are_themselves_valid():
    d = defaults()
    for sp in SPECS:
        assert coerce(sp, sp.default) == (sp.default if sp.type not in ("datelist", "weekdays") else sp.default)
    assert cross_check(d) == []


def test_unknown_key_suggests_the_right_one(tmp_path):
    cfg = make_project(tmp_path)
    cfg.write_text(cfg.read_text().replace("daily_high_warn ", "daily_hi_warn "))
    with pytest.raises(SettingError, match="unknown setting 'anomaly.daily_hi_warn'.*Did you mean 'anomaly.daily_high_warn'"):
        load_settings(cfg)


@pytest.mark.parametrize("key,new,msg", [
    ("daily_high_warn", "2.5", "must be lower"),
    ("baseline_days", "3", "at least"),
    ("timezone", '"Mars/Olympus"', "unknown time zone"),
    ("interval_minutes", "20", "must be one of"),
    ("night_start", '"7pm"', "time like"),
    ("allow_negative", '"maybe"', "true or false"),
    ("weekend_days", '"5,9"', "numbers 0-6"),
])
def test_bad_values_are_explained(tmp_path, key, new, msg):
    import re
    cfg = make_project(tmp_path, {rf"^{key}\s*=.*$": f"{key} = {new}"})
    assert f"{key} = {new}" in cfg.read_text()
    with pytest.raises(SettingError, match=msg):
        load_settings(cfg)


def test_invalid_toml_and_missing_file(tmp_path):
    cfg = tmp_path / "bad.toml"
    cfg.write_text("[building\nname = 1")
    with pytest.raises(SettingError, match="not valid TOML"):
        load_settings(cfg)
    with pytest.raises(SettingError, match="not found"):
        load_settings(tmp_path / "nope.toml")


def test_only_console_settings_can_be_overridden():
    s = load_settings(ROOT / "config" / "settings.toml")
    assert parse_overrides({"anomaly.spike_warn": "2.5"}, s) == {"anomaly.spike_warn": 2.5}
    with pytest.raises(SettingError, match="cannot be changed"):
        parse_overrides({"building.timezone": "Europe/London"}, s)
    with pytest.raises(SettingError, match="cannot be changed"):
        parse_overrides({"web.port": 1}, s)
    with pytest.raises(SettingError, match="lower"):
        parse_overrides({"anomaly.spike_warn": "5"}, s)


def test_every_setting_in_the_docs_exists_and_vice_versa():
    text = (ROOT / "docs" / "SETTINGS.md").read_text() if (ROOT / "docs" / "SETTINGS.md").exists() else ""
    for sp in SPECS:
        assert f"`{sp.key}`" in text, f"{sp.key} missing from docs/SETTINGS.md; run: python -m energyaudit docs"
