"""KPLC bills, the meter register (add / remove), the consolidated CSV, the UoN Towers sample data, and the new front page."""
# HOW TO READ THIS FILE: five themes. (1) a bill file is READ correctly whatever the headings, dates and amounts look like;
# (2) every kind of bad bill is caught and nothing is silently fixed; (3) bills are stored, re-importing is safe, and the
# consolidated CSV is right; (4) meters can be added and removed, and removing one cleans up after itself; (5) the website:
# the front page is public, 'Get started' leads to the sign-in and then the report, and each role can only do its part.
from __future__ import annotations

import shutil
import sqlite3
from datetime import date

import pytest

from conftest import ROOT, make_project
from helpers import day_rows, build_db
from test_web import Client, PW, as_user, env  # noqa: F401  (env is a fixture used below)
from energyaudit import bills, meterreg, sampledata_uon
from energyaudit.db import Ctx, init_db
from energyaudit.ingest import import_csv

HEAD = "Account No,Meter No,Period From,Period To,Previous Reading,Current Reading,Multiplier,Units (kWh),Total Amount (KES)"


def bill_file(*rows, head=HEAD):
    return (head + "\n" + "\n".join(rows) + "\n").encode()


@pytest.fixture()
def world(tmp_path):
    """An empty project (science settings: day-first dates are the default) with two registered meters, each with its own account."""
    ctx = Ctx.load(make_project(tmp_path))
    conn = ctx.connect()
    s = ctx.settings(conn)
    assert meterreg.add_meter(conn, s, "M1", "Meter one", "1001", "NO-1") == []
    assert meterreg.add_meter(conn, s, "M2", "Meter two", "1002", "NO-2") == []
    return ctx, conn, s


# ------------------------------------------------------------------ reading a bill file
# Headings are matched by meaning, so a file written with different words and brackets still reads the same.
def test_headings_dates_and_amounts_are_understood(world):
    ctx, conn, s = world
    raw = ("A/C NO,METER NUMBER,Billing Period,Prev. Reading,Present Reading,Units Consumed,Amount Due\n"
           '1001,NO-1,01/03/2026 - 31/03/2026,100,600,500,"KES 12,345.60"\n'
           '1002,NO-2,01/03/2026 - 31/03/2026,10,60,50,"(250.00)"\n').encode()
    res = bills.parse_bill_csv(raw, s)
    assert res.fatal is None and len(res.bills) == 2
    b = res.bills[0]
    assert (b.period_start, b.period_end, b.units_kwh) == (date(2026, 3, 1), date(2026, 3, 31), 500.0)
    assert b.charges["total_amount"] == 12345.60
    assert res.bills[1].charges["total_amount"] == -250.0          # brackets mean a credit


# Bills may give the previous and current READ dates instead: the bill then covers the day after the first up to the second.
def test_read_dates_become_a_period(world):
    ctx, conn, s = world
    raw = bill_file("1001,NO-1,", head="Account No,Meter No,Previous Read Date,Current Read Date,Units")
    raw = b"Account No,Previous Read Date,Current Read Date,Units\n1001,05/03/2026,04/04/2026,300\n"
    b = bills.parse_bill_csv(raw, s).bills[0]
    assert (b.period_start, b.period_end, b.days) == (date(2026, 3, 6), date(2026, 4, 4), 30)


# A file that is not a bill file at all is refused with a message naming what is missing, not a crash.
def test_not_a_bill_file_is_refused_in_plain_words(world):
    res = bills.parse_bill_csv(b"timestamp,meter_id,value\n2026-01-01 00:00,M,1\n", world[2])
    assert res.fatal and "account number" in res.fatal


# ------------------------------------------------------------------ checks
# Each bad row is rejected for its own reason; the good row next to it still loads.
@pytest.mark.parametrize("row,kind", [
    ("1001,NO-1,01/03/2026,31/03/2026,0,0,1,-5,10", "negative_units"),
    ("1001,NO-1,31/03/2026,01/03/2026,0,0,1,5,10", "period_order"),
    ("1001,NO-1,45/03/2026,31/03/2026,0,0,1,5,10", "bad_period"),
    ("1001,NO-1,01/03/2026,31/03/2026,0,0,1,abc,10", "bad_number"),
    ("1001,NO-1,01/03/2026,31/03/2026,0,0,1,99999999999,10", "implausible_units"),
    (",NO-1,01/03/2026,31/03/2026,0,0,1,5,10", "missing_account"),
])
def test_bad_rows_are_rejected_and_good_rows_survive(world, row, kind):
    ctx, conn, s = world
    rep = bills.import_bills(conn, s, bill_file(row, "1002,NO-2,01/03/2026,31/03/2026,0,100,1,100,50"), "b.csv", "t")
    assert rep.rows_loaded == 1 and rep.rows_rejected == 1
    assert kind in {i.kind for i in rep.issues if i.severity == "error"}


# Billed units that disagree with the readings are WARNED about, and the billed figure (what KPLC charges) is the one kept.
def test_units_that_do_not_match_readings_warn_but_keep_the_bill(world):
    ctx, conn, s = world
    rep = bills.import_bills(conn, s, bill_file("1001,NO-1,01/03/2026,31/03/2026,100,300,1,500,10"), "b.csv", "t")
    assert rep.rows_loaded == 1 and "readings_mismatch" in {i.kind for i in rep.issues}
    assert conn.execute("SELECT units_kwh FROM bills").fetchone()[0] == 500


# A dial that wrapped round (current below previous) is a note, not a rejection; the multiplier is applied when units are missing.
def test_rollover_and_multiplier(world):
    ctx, conn, s = world
    rep = bills.import_bills(conn, s, bill_file("1001,NO-1,01/03/2026,31/03/2026,99900,200,1,300,10"), "b.csv", "t")
    assert rep.rows_loaded == 1 and "meter_rollover" in {i.kind for i in rep.issues}
    raw = b"Account No,Period From,Period To,Previous Reading,Current Reading,Multiplier\n1002,01/04/2026,30/04/2026,10,15,40\n"
    bills.import_bills(conn, s, raw, "c.csv", "t")
    assert conn.execute("SELECT units_kwh FROM bills WHERE account_no='1002'").fetchone()[0] == 200


# Rule: one account = one meter. An unknown account is refused unless the user ticked the box, which then creates the meter.
def test_unknown_account_refused_or_registered(world):
    ctx, conn, s = world
    row = "7777,NO-9,01/03/2026,31/03/2026,0,10,1,10,5"
    rep = bills.import_bills(conn, s, bill_file(row), "b.csv", "t")
    assert rep.rows_loaded == 0 and "unknown_account" in {i.kind for i in rep.issues}
    rep = bills.import_bills(conn, s, bill_file(row), "b2.csv", "t", register_unknown=True)
    assert rep.rows_loaded == 1 and rep.new_meters == ["NO-9"]
    assert conn.execute("SELECT kplc_account FROM meters WHERE meter_id='NO-9'").fetchone()[0] == "7777"


# A meter number printed on the bill links to a registered meter that has no account yet.
def test_meter_number_links_an_account_to_a_meter_without_one(world):
    ctx, conn, s = world
    meterreg.add_meter(conn, s, "M3", "Third", "", "NO-3")
    rep = bills.import_bills(conn, s, bill_file("5555,NO-3,01/03/2026,31/03/2026,0,10,1,10,5"), "b.csv", "t")
    assert rep.rows_loaded == 1
    assert conn.execute("SELECT kplc_account FROM meters WHERE meter_id='M3'").fetchone()[0] == "5555"


# The same bill twice in a file is kept once.
def test_duplicate_rows_in_a_file(world):
    ctx, conn, s = world
    row = "1001,NO-1,01/03/2026,31/03/2026,0,10,1,10,5"
    rep = bills.import_bills(conn, s, bill_file(row, row), "b.csv", "t")
    assert rep.rows_loaded == 1 and rep.rows_duplicate == 1


# ------------------------------------------------------------------ storing and the CSV
# The same file again is refused; a corrected file replaces the old figures; an identical bill in a new file is 'unchanged'.
def test_reimport_is_safe_and_corrections_replace(world):
    ctx, conn, s = world
    raw = bill_file("1001,NO-1,01/03/2026,31/03/2026,0,10,1,10,5")
    assert bills.import_bills(conn, s, raw, "b.csv", "t").status in ("ok", "warnings")
    assert bills.import_bills(conn, s, raw, "b.csv", "t").status == "duplicate_file"
    same = bills.import_bills(conn, s, raw + b"\n", "c.csv", "t")
    assert same.rows_unchanged == 1
    fixed = bills.import_bills(conn, s, bill_file("1001,NO-1,01/03/2026,31/03/2026,0,20,1,20,9"), "d.csv", "t")
    assert fixed.rows_replaced == 1 and conn.execute("SELECT units_kwh FROM bills").fetchone()[0] == 20
    assert conn.execute("SELECT COUNT(*) FROM bills").fetchone()[0] == 1


# 'Check only' stores nothing.
def test_dry_run_changes_nothing(world):
    ctx, conn, s = world
    rep = bills.import_bills(conn, s, bill_file("1001,NO-1,01/03/2026,31/03/2026,0,10,1,10,5"), "b.csv", "t", dry_run=True)
    assert rep.rows_loaded == 1 and conn.execute("SELECT COUNT(*) FROM bills").fetchone()[0] == 0


# The consolidated CSV has the fixed columns, one row per bill, correct derived figures, and is also written to disk.
def test_consolidated_csv(world):
    import csv, io
    ctx, conn, s = world
    bills.import_bills(conn, s, bill_file("1001,NO-1,01/03/2026,31/03/2026,0,310,1,310,1550", "1002,NO-2,01/03/2026,31/03/2026,0,62,1,62,310"), "b.csv", "t")
    rows = list(csv.DictReader(io.StringIO(bills.consolidated_csv(conn, s))))
    assert list(rows[0]) == bills.CONSOLIDATED_COLUMNS and len(rows) == 2
    r = next(x for x in rows if x["kplc_account"] == "1001")
    assert (r["days"], r["kwh_per_day"], r["cost_per_kwh"], r["period_start"]) == ("31", "10.0", "5.0", "2026-03-01")
    disk = s.path("paths.exports") / "bills_consolidated.csv"
    assert disk.exists() and disk.read_text().count("\n") == 3


# A name that starts with = could run as a formula when the CSV is opened in Excel; it is defused.
def test_csv_injection_is_defused(world):
    ctx, conn, s = world
    conn.execute("UPDATE meters SET label='=HYPERLINK(\"x\")' WHERE meter_id='M1'")
    bills.import_bills(conn, s, bill_file("1001,NO-1,01/03/2026,31/03/2026,0,10,1,10,5"), "b.csv", "t")
    assert "'=HYPERLINK" in bills.consolidated_csv(conn, s)


# A month far above the meter's own earlier bills is flagged; the 'vs usual' figure needs enough history first.
def test_bill_flags_against_the_meters_own_history(world):
    ctx, conn, s = world
    rows = [f"1001,NO-1,01/{m:02d}/2026,28/{m:02d}/2026,0,{u},1,{u},1" for m, u in ((1, 280), (2, 280), (3, 280), (4, 280), (5, 700))]
    bills.import_bills(conn, s, bill_file(*rows), "b.csv", "t")
    out = {r["period_end"][:7]: r for r in bills.bill_rows(conn, s)}
    assert out["2026-05"]["severity"] == "warning" and out["2026-04"]["flags"] == []
    assert out["2026-02"]["vs_history_pct"] is None                              # not enough history yet


# When smart-meter readings cover the whole billing period, a bill that disagrees with them is flagged.
def test_bill_versus_smart_meter(tmp_path):
    rows = []
    for d in range(1, 8):
        rows += day_rows("M1", f"2026-03-{d:02d}", lambda i: 4.0)               # 4 kW all day = 96 kWh a day
    ctx, conn, s = build_db(tmp_path, rows)
    meterreg.problems(conn, "M1", "x", "", "")
    conn.execute("UPDATE meters SET kplc_account='1001' WHERE meter_id='M1'")
    bills.import_bills(conn, s, bill_file("1001,,01/03/2026,07/03/2026,0,800,1,800,1"), "b.csv", "t")        # metered: 672 kWh
    r = bills.bill_rows(conn, s, "2026-03")[0]
    assert r["metered_kwh"] == pytest.approx(672) and r["metered_diff_pct"] > 15
    assert any("smart meter" in f[1] for f in r["flags"])


# ------------------------------------------------------------------ the meter register
def test_add_meter_checks(world):
    ctx, conn, s = world
    assert "already exists" in meterreg.add_meter(conn, s, "M1", "again")[0]
    assert "KPLC account 1001 already belongs to meter M1" in meterreg.add_meter(conn, s, "M9", "x", "1001")[0]
    assert "already belongs to meter M1" in meterreg.add_meter(conn, s, "M9", "x", " 10-01 ")[0]            # spacing/dashes do not hide a clash
    assert meterreg.add_meter(conn, s, "bad id!", "x") and meterreg.add_meter(conn, s, "M9", "")
    assert meterreg.add_meter(conn, s, "M9", "ok", "2002") == []


def test_meter_list_import(world):
    ctx, conn, s = world
    raw = b"meter_id,label,kplc_account,meter_no\nA1,One,3001,X-1\nA2,Two,3001,X-2\nA3,Three,3003,X-3\n"
    n, errs = meterreg.import_meter_list(conn, s, raw)
    assert n == 2 and len(errs) == 1 and "Row 3" in errs[0]


# Removing a meter deletes its readings, bills and flags, leaves the other meter alone, and the building total is re-measured.
def test_remove_meter_cleans_up(tmp_path):
    from energyaudit.analysis import analyse_days, days_to_refresh
    rows = []
    for d in range(1, 12):
        rows += day_rows("M1", f"2026-03-{d:02d}", lambda i: 4.0) + day_rows("M2", f"2026-03-{d:02d}", lambda i: 6.0)
    ctx, conn, s = build_db(tmp_path, rows)
    conn.execute("UPDATE meters SET kplc_account='1001' WHERE meter_id='M1'")
    bills.import_bills(conn, s, bill_file("1001,,01/03/2026,07/03/2026,0,100,1,100,1"), "b.csv", "t")
    before = conn.execute("SELECT total_kwh FROM daily_metrics WHERE scope='__BUILDING__' AND day='2026-03-05'").fetchone()[0]
    fp = meterreg.footprint(conn, "M1")
    assert fp.readings > 0 and fp.bills == 1
    days = meterreg.remove_meter(conn, s, "M1")
    analyse_days(conn, s, days_to_refresh(conn, s, days))
    assert conn.execute("SELECT COUNT(*) FROM readings WHERE meter_id='M1'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM bills").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM daily_metrics WHERE scope='M1'").fetchone()[0] == 0
    after = conn.execute("SELECT total_kwh FROM daily_metrics WHERE scope='__BUILDING__' AND day='2026-03-05'").fetchone()[0]
    assert after == pytest.approx(before * 6 / 10, rel=0.01)                                   # only M2's 6 kW of 10 kW remains
    assert conn.execute("SELECT COUNT(*) FROM readings WHERE meter_id='M2'").fetchone()[0] > 0


# A database made by the older version gains the new columns and tables without losing its data.
def test_old_database_is_upgraded(tmp_path):
    p = tmp_path / "old.db"
    c = sqlite3.connect(p)
    c.row_factory = sqlite3.Row
    c.executescript("""CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE meters(meter_id TEXT PRIMARY KEY, label TEXT NOT NULL, include_in_total INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL);
        CREATE TABLE imports(id INTEGER PRIMARY KEY AUTOINCREMENT, filename TEXT NOT NULL, sha256 TEXT NOT NULL, size_bytes INTEGER NOT NULL, uploaded_by TEXT NOT NULL,
          uploaded_at TEXT NOT NULL, rows_total INTEGER NOT NULL, rows_loaded INTEGER NOT NULL, rows_rejected INTEGER NOT NULL, rows_replaced INTEGER NOT NULL,
          rows_unchanged INTEGER NOT NULL, issues_count INTEGER NOT NULL, first_day TEXT, last_day TEXT, status TEXT NOT NULL);
        INSERT INTO meta VALUES('schema_version','1'); INSERT INTO meters VALUES('OLD','Old meter',1,'2025-01-01T00:00:00Z');""")
    init_db(c)
    cols = {r["name"] for r in c.execute("PRAGMA table_info(meters)")}
    assert {"kplc_account", "meter_no", "location"} <= cols
    assert c.execute("SELECT label FROM meters").fetchone()[0] == "Old meter"
    assert c.execute("SELECT COUNT(*) FROM bills").fetchone()[0] == 0 and c.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "2"


# ------------------------------------------------------------------ the University of Nairobi Towers sample
# 100 meters, each with a different KPLC account; every planted bill fault is found by the reader and the flags.
@pytest.fixture(scope="module")
def uon(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("uon")
    (tmp / "config").mkdir()
    shutil.copyfile(ROOT / "config" / "settings.toml", tmp / "config" / "settings.toml")
    ctx = Ctx.load(tmp / "config" / "settings.toml")
    conn = ctx.connect()
    s = ctx.settings(conn)
    info = sampledata_uon.generate(tmp / "data", window_days=40)
    n, errs = meterreg.import_meter_list(conn, s, (tmp / "data" / info["register"]).read_bytes())
    assert (n, errs) == (100, [])
    for f in info["bill_files"]:
        rep = bills.import_bills(conn, s, (tmp / "data" / f).read_bytes(), f, "t")
        assert rep.rows_loaded == 100 and rep.rows_rejected == 0, (f, rep.fatal)
    return ctx, conn, s, info, tmp / "data"


def test_uon_has_100_meters_with_100_distinct_accounts(uon):
    conn = uon[1]
    assert conn.execute("SELECT COUNT(DISTINCT kplc_account) FROM meters").fetchone()[0] == 100
    assert conn.execute("SELECT COUNT(*) FROM bills").fetchone()[0] == 800


def test_uon_planted_bill_faults_are_flagged(uon):
    import json
    ctx, conn, s, info, data = uon
    truth = [e for e in json.loads((data / "ground_truth_uon.json").read_text())["events"] if e["layer"] == "bills"]
    by_month = {m: {r["meter_id"]: r for r in bills.bill_rows(conn, s, m)} for m in {e["month"] for e in truth}}
    found = {"high_bill": 0, "low_bill": 0, "bill_vs_smart_meter": 0, "readings_mismatch": 0, "estimated": 0}
    for e in truth:
        if e["kind"] not in found:
            continue
        flags = " ".join(f[1] for f in by_month[e["month"]][e["meter"]]["flags"])
        ok = {"high_bill": "per day", "low_bill": "per day", "bill_vs_smart_meter": None, "readings_mismatch": "Readings give", "estimated": "Estimated"}[e["kind"]]
        if ok is None:
            continue                                                                # needs readings; covered by test_bill_versus_smart_meter
        assert ok in flags, e
        found[e["kind"]] += 1
    assert found["high_bill"] == 3 and found["low_bill"] == 1 and found["estimated"] == 5 and found["readings_mismatch"] == 2


def test_uon_messy_example_reports_every_kind_of_problem(uon):
    ctx, conn, s, info, data = uon
    rep = bills.import_bills(conn, s, (data / info["messy"]).read_bytes(), "messy.csv", "t", dry_run=True)
    kinds = {i.kind for i in rep.issues}
    assert {"bad_period", "negative_units", "period_order", "unknown_account", "readings_mismatch", "duplicate_rows", "estimated_reading"} <= kinds
    assert rep.rows_loaded == 3 and rep.rows_rejected == 4


# ------------------------------------------------------------------ the website
def test_front_page_is_public_and_leads_to_the_report(env):
    cl = Client(env[0])
    r = cl.get("/")
    html = r.get_data(as_text=True)
    assert r.status_code == 200
    for text in ("RODNEY BOSSA", "FACULTY OF ENGINEERING", "FEE 6101 SOFTWARE ENGINEERING", "How the data flows", "Get started"):
        assert text in html
    assert 'href="/report"' in html and "landing.js" in html
    r2 = cl.get("/report")
    assert r2.status_code == 302 and "/login" in r2.headers["Location"]                         # signed-out people sign in first
    assert cl.get("/static/landing.js").status_code == 200


def test_modern_front_page_is_public_and_has_the_required_content(env):
    cl = Client(env[0])
    r = cl.get("/welcome")
    html = r.get_data(as_text=True)
    assert r.status_code == 200
    for text in ("RODNEY BOSSA", "FACULTY OF ENGINEERING", "FEE 6101 SOFTWARE ENGINEERING", "Get started"):
        assert text in html
    assert 'href="/report"' in html and "<style" not in html and "onclick" not in html and "id=\"dg\"" in html      # strict CSP: no inline styles or handlers
    assert cl.get("/static/welcome.css").status_code == 200


def test_bills_page_permissions_and_upload(env):
    viewer, analyst = as_user(env, "viewer"), as_user(env, "analyst")
    assert viewer.get("/bills").status_code == 403
    assert analyst.get("/bills").status_code == 200
    assert viewer.post("/bills/upload", data={}).status_code == 403
    import io
    # register the meter first, then upload a bill file through the real form
    assert analyst.post("/meters/add", data={"meter_id": "W1", "label": "Web meter", "kplc_account": "424242", "include": "1"}).status_code == 302
    raw = bill_file("424242,,01/03/2026,31/03/2026,0,310,1,310,1550")
    r = analyst.post("/bills/upload", data={"files": (io.BytesIO(raw), "bill.csv")}, content_type="multipart/form-data")
    assert r.status_code == 200 and "New bills stored" in r.get_data(as_text=True)
    page = analyst.get("/bills").get_data(as_text=True)
    assert "424242" in page and "310" in page
    csv_text = analyst.get("/bills/export.csv").get_data(as_text=True)
    assert csv_text.startswith("building,meter_id") and "424242" in csv_text


def test_add_and_remove_meter_in_the_app(env):
    analyst, admin = as_user(env, "analyst"), as_user(env, "admin")
    conn = env[1].connect()
    assert analyst.post("/meters/add", data={"meter_id": "Z1", "label": "Zed", "kplc_account": "90001"}).status_code == 302
    assert conn.execute("SELECT kplc_account FROM meters WHERE meter_id='Z1'").fetchone()[0] == "90001"
    analyst.post("/meters/add", data={"meter_id": "Z2", "label": "Zed 2", "kplc_account": "90001"})       # same account: refused
    assert conn.execute("SELECT COUNT(*) FROM meters WHERE meter_id='Z2'").fetchone()[0] == 0
    assert analyst.get("/meters/Z1/remove").status_code == 403                                            # analysts cannot remove
    assert admin.get("/meters/Z1/remove").status_code == 200
    admin.post("/meters/Z1/remove", data={"confirm": "wrong"})
    assert conn.execute("SELECT COUNT(*) FROM meters WHERE meter_id='Z1'").fetchone()[0] == 1             # wrong confirmation: nothing happens
    admin.post("/meters/Z1/remove", data={"confirm": "Z1"})
    assert conn.execute("SELECT COUNT(*) FROM meters WHERE meter_id='Z1'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM audit_log WHERE action IN ('meter_added','meter_removed')").fetchone()[0] >= 2


def test_every_page_still_renders_with_the_new_screens(env):
    cl = as_user(env, "admin")
    for p in ("/", "/report", "/bills", "/meters", "/meters?q=MAIN", "/data", "/history"):
        assert cl.get(p).status_code == 200, p
