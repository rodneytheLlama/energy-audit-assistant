"""Second-round features: measurements, live feed, faulty-meter detection, equipment, advice, weekly/monthly reports, new web pages.
One University of Nairobi Towers demo is built once for the whole file (about 30 s); the planted faults in its ground-truth file are the answer key."""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import date, datetime, timedelta, timezone

import pytest

from conftest import make_project
from energyaudit import advice, auth, equipment as eqm, faults, meterreg, periodic, sampledata_uon, telemetry
from energyaudit.analysis import BUILDING, analyse_all
from energyaudit.db import Ctx
from energyaudit.ingest import import_csv
from energyaudit.timeutil import fmt_utc
from energyaudit.web import create_app


@pytest.fixture(scope="module")
def uon(tmp_path_factory):
    out = tmp_path_factory.mktemp("uon")
    info = sampledata_uon.generate(out)
    tmp = tmp_path_factory.mktemp("uonproj")
    cfg = make_project(tmp, {r'^name\s*=.*$': 'name = "University of Nairobi Towers"', r'^timezone\s*=.*$': 'timezone = "Africa/Nairobi"',
                             r'^interval_minutes\s*=.*$': 'interval_minutes = 30'})
    ctx = Ctx.load(cfg)
    conn = ctx.connect()
    s = ctx.settings(conn)
    meterreg.import_meter_list(conn, s, (out / info["register"]).read_bytes())
    for f in info["meter_files"]:
        import_csv(conn, s, (out / f).read_bytes(), f, "test")
    eqm.import_list(conn, (out / info["equipment"]).read_bytes())
    analyse_all(conn, s)
    for f in info["telemetry_files"]:
        telemetry.import_telemetry_csv(conn, s, (out / f).read_bytes(), f, "test")
    faults.run(conn, s)
    truth = json.loads((out / "ground_truth_uon.json").read_text())
    conn.close()
    return ctx, out, truth


@pytest.fixture()
def db(uon):
    c = uon[0].connect()
    yield c
    c.close()


# ---------------------------------------------------------------- faulty-meter detection against the answer key
def test_every_planted_meter_fault_is_found_and_nothing_else_is_critical(uon, db):
    planted = {(e["meter"], e["check"]) for e in uon[2]["events"] if e["layer"] == "meter_fault"}
    assert len(planted) == 8
    found = {(r["meter_id"], r["check_id"]) for r in db.execute("SELECT * FROM meter_faults WHERE status IN ('open','acknowledged')")}
    assert planted <= found, f"missed: {planted - found}"
    # anything beyond the planted faults must be explained by another planted event (a flat-line or a bill difference), never a healthy meter
    other = {e["meter"] if "meter" in e else e["meters"][0] for e in uon[2]["events"] if e["layer"] in ("bills", "readings")}
    for m, c in found - planted:
        assert m in other, f"false positive: {m} {c}"


def test_healthy_meters_have_no_findings(uon, db):
    h = faults.health(db)
    ok = [m for m, v in h.items() if v["state"] == "ok"]
    assert len(ok) >= 17


def test_acknowledging_keeps_the_fault_visible_and_a_rerun_does_not_reopen_it(uon, db):
    s = uon[0].settings(db)
    f = db.execute("SELECT id, meter_id FROM meter_faults WHERE status='open' LIMIT 1").fetchone()
    db.execute("UPDATE meter_faults SET status='acknowledged', ack_by='t' WHERE id=?", (f["id"],))
    db.commit()
    faults.run(db, s)
    assert db.execute("SELECT status FROM meter_faults WHERE id=?", (f["id"],)).fetchone()["status"] == "acknowledged"
    assert any(x["id"] == f["id"] for x in faults.health(db)[f["meter_id"]]["faults"])


# ---------------------------------------------------------------- measurement validation and the live feed
def test_measurements_reject_impossible_values_and_report_why(uon, db):
    s = uon[0].settings(db)
    raw = (b"timestamp,meter_id,voltage_v,power_factor,mystery\n"
           b"2026-11-12T08:00:00Z,UT-002,401,0.95,1\n"
           b"2026-11-12T08:05:00Z,UT-002,9999,0.95,1\n"
           b"2026-11-12T08:10:00Z,UT-002,401,3.5,1\n"
           b"2026-11-12T08:15:00Z,NOPE,401,0.9,1\n")
    before = db.execute("SELECT COUNT(*) FROM measurements").fetchone()[0]
    r = telemetry.import_telemetry_csv(db, s, raw, "t.csv", "t", dry_run=True)
    # each value is judged on its own: 4 good ones (2 on row 1, the power factor of row 2, the voltage of row 3); 2 out of range and 2 from the unknown meter are refused
    assert r.rep.accepted == 4 and r.rep.problems.get("out_of_range") == 2 and r.rep.problems.get("unknown_source") == 2
    assert "mystery" in r.ignored_columns
    assert db.execute("SELECT COUNT(*) FROM measurements").fetchone()[0] == before          # a dry run stores nothing


def test_live_samples_become_an_interval_average_and_never_overwrite_file_data(uon, db):
    s = uon[0].settings(db)
    now = datetime(2027, 1, 5, 10, 31, tzinfo=timezone.utc)
    # a fresh interval nobody has data for: 06:00-06:30 UTC, ten samples at 100 kW and ten at 200 kW -> mean 150
    base = datetime(2027, 1, 5, 6, 0, tzinfo=timezone.utc)
    pay = [{"source": "UT-002", "ts": fmt_utc(base + timedelta(seconds=90 * i)), "values": {"kw": 100.0 if i < 10 else 200.0}} for i in range(20)]
    rep = telemetry.ingest_live(db, s, pay, origin="device", now=now)
    assert rep.accepted == 20 and rep.rejected == 0
    telemetry.rollup_live(db, s, now)
    v = db.execute("SELECT value FROM measurements WHERE source='UT-002' AND param='kw' AND ts_utc=?", (fmt_utc(base),)).fetchone()
    assert v is not None and v["value"] == pytest.approx(150.0)
    # an interval that already has a file reading keeps the file's number
    day = db.execute("SELECT ts_utc, kw FROM readings WHERE meter_id='UT-002' ORDER BY ts_utc DESC LIMIT 1").fetchone()
    t0 = datetime.strptime(day["ts_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    pay = [{"source": "UT-002", "ts": fmt_utc(t0 + timedelta(seconds=90 * i)), "values": {"kw": 999.0}} for i in range(20)]
    telemetry.ingest_live(db, s, pay, origin="device", now=t0 + timedelta(hours=1))
    telemetry.rollup_live(db, s, t0 + timedelta(hours=1))
    assert db.execute("SELECT kw FROM readings WHERE meter_id='UT-002' AND ts_utc=?", (day["ts_utc"],)).fetchone()["kw"] == day["kw"]


def test_live_batch_with_bad_values_keeps_the_good_ones(uon, db):
    s = uon[0].settings(db)
    now = datetime(2027, 2, 1, 9, 0, tzinfo=timezone.utc)
    rep = telemetry.ingest_live(db, s, [{"source": "UT-002", "ts": fmt_utc(now), "values": {"kw": 50, "voltage_v": 5000}},
                                        {"source": "XX", "ts": fmt_utc(now), "values": {"kw": 1}}], now=now)
    assert rep.accepted == 1 and rep.rejected == 2


# ---------------------------------------------------------------- equipment arithmetic (worked by hand)
def test_equipment_energy_by_hand():
    e = {"qty": 10, "rated_w": 100.0, "standby_w": 0.0, "profile": "always"}
    assert eqm.est_daily_kwh(e, True) == pytest.approx(24.0)              # 10 x 100 W x 24 h = 24 kWh
    e2 = dict(e, standby_w=10.0)
    assert eqm.est_daily_kwh(e2, True) == pytest.approx(24.0, abs=2.5)    # always-on items cannot use less than running power
    assert eqm.est_standby_kwh(dict(e, profile="office", standby_w=10.0), True) > 0


def test_equipment_import_rejects_unknown_meter_and_updates_existing(uon, db):
    good = b"equipment_id,name,category,meter_id,qty,rated_w,standby_w,profile\nEQ-TEST-1,Test lamp,Lighting,UT-001,3,9,0,office\n"
    assert eqm.import_list(db, good)[:2] == (1, 0)
    assert eqm.import_list(db, good.replace(b",3,", b",5,"))[:2] == (0, 1)
    bad = b"equipment_id,name,category,meter_id,qty,rated_w,standby_w,profile\nEQ-TEST-2,Lamp,Lighting,NOPE,3,9,0,office\n"
    a, u, errs = eqm.import_list(db, bad)
    assert (a, u) == (0, 0) and errs


# ---------------------------------------------------------------- advice and reports: numbers come from stored data
def test_advice_is_ranked_and_each_saving_is_below_the_item_it_comes_from(uon, db):
    s = uon[0].settings(db)
    recs = advice.recommendations(db, s)
    assert recs and all(r["assumption"] for r in recs if r["kwh_month"] > 0)
    assert [r["kes_month"] for r in recs] == sorted((r["kes_month"] for r in recs), reverse=True)
    month_total = sum(i["wk_kwh"] * 22 + i["we_kwh"] * 8.4 for i in eqm.all_items(db))
    assert sum(r["kwh_month"] for r in recs) < month_total


def test_weekly_report_total_equals_sum_of_stored_days(uon, db):
    s = uon[0].settings(db)
    start = periodic.periods(db, "week")[0]
    rep = periodic.build(db, s, "week", start)
    lo, hi = rep["start"].isoformat(), rep["end"].isoformat()
    want = db.execute("SELECT SUM(total_kwh) t FROM daily_metrics WHERE scope=? AND day BETWEEN ? AND ?", (BUILDING, lo, hi)).fetchone()["t"]
    assert rep["total_kwh"] == pytest.approx(want)
    nums = [float(x.replace(",", "")) for p in rep["narrative"] for x in re.findall(r"\d[\d,]*\.?\d*", p)]
    assert round(rep["total_kwh"]) in {round(n) for n in nums}


def test_monthly_report_covers_whole_calendar_month(uon, db):
    s = uon[0].settings(db)
    rep = periodic.build(db, s, "month", periodic.periods(db, "month")[0])
    assert rep["start"].day == 1 and (rep["end"] + timedelta(days=1)).day == 1


# ---------------------------------------------------------------- the website
@pytest.fixture()
def web(uon):
    ctx = uon[0]
    app = create_app(ctx=ctx)
    c = ctx.connect()
    if not c.execute("SELECT 1 FROM users WHERE username='adm3'").fetchone():
        auth.create_user(c, "adm3", "Admin Three", "Passw0rd!long", "admin", must_change=False)
        auth.create_user(c, "view3", "Viewer Three", "Passw0rd!long", "viewer", must_change=False)
    c.close()
    return app


def _login(app, u):
    cl = app.test_client()
    tok = re.search(r'name="_csrf" value="([^"]+)"', cl.get("/login").get_data(as_text=True)).group(1)
    assert cl.post("/login", data={"username": u, "password": "Passw0rd!long", "_csrf": tok}).status_code == 302
    return cl


def _tok(cl, path):
    return re.search(r'name="_csrf" value="([^"]+)"', cl.get(path).get_data(as_text=True)).group(1)


@pytest.mark.parametrize("path", ["/home", "/reports", "/reports?kind=month", "/analytics", "/equipment", "/meters/UT-001", "/meters/health", "/live", "/admin/live", "/meters?health=faulty"])
def test_new_pages_open_and_follow_the_security_policy(web, path):
    r = _login(web, "adm3").get(path)
    assert r.status_code == 200
    assert "script-src 'self'" in r.headers["Content-Security-Policy"]
    html = r.get_data(as_text=True)
    assert "<script>" not in html and ' style="' not in html          # no inline script or style: the policy would block them


def test_viewer_can_look_but_not_change(web):
    cl = _login(web, "view3")
    assert cl.get("/analytics").status_code == 200 and cl.get("/equipment").status_code == 200
    assert cl.get("/admin/live").status_code == 403
    t = _tok(cl, "/equipment")
    assert cl.post("/equipment/add", data={"_csrf": t, "equipment_id": "X1", "name": "x", "rated_w": "5"}).status_code == 403


def test_device_api_needs_a_key_not_a_browser_session(web, uon):
    dev = web.test_client()
    t_now = datetime.now(timezone.utc) - timedelta(minutes=2)
    body = [{"source": "UT-003", "ts": fmt_utc(t_now), "values": {"kw": 10.0}}]
    assert dev.post("/api/v1/readings", json=body).status_code == 401
    assert dev.post("/api/v1/readings", json=body, headers={"Authorization": "Bearer ea_wrong"}).status_code == 401
    c = uon[0].connect()
    key = telemetry.make_token(c, "test gateway", "t")
    c.close()
    r = dev.post("/api/v1/readings", json=body, headers={"Authorization": "Bearer " + key})
    assert r.status_code == 200 and r.get_json()["accepted"] == 1
    r = dev.post("/api/v1/readings", json=[{"source": "UT-003", "ts": fmt_utc(t_now + timedelta(seconds=30)), "values": {"kw": -5}}], headers={"Authorization": "Bearer " + key})
    assert r.status_code == 422 and r.get_json()["rejected"] == 1


def test_meter_details_save_and_report_csv(web):
    cl = _login(web, "adm3")
    t = _tok(cl, "/meters/UT-004")
    r = cl.post("/meters/UT-004", data={"_csrf": t, "label": "Level 3 West", "floor": "3", "meter_type": "Floor sub-meter", "include": "1", "phases": "3",
                                        "area_served": "Offices and meeting rooms", "ct_ratio": "400/5"})
    assert r.status_code == 302
    page = cl.get("/meters/UT-004").get_data(as_text=True)
    assert "Offices and meeting rooms" in page and "400/5" in page
    start = re.search(r'<option value="([\d-]+)"', cl.get("/reports").get_data(as_text=True)).group(1)
    r = cl.get(f"/reports.csv?kind=week&start={start}")
    assert r.status_code == 200 and r.mimetype == "text/csv"


# ---------------------------------------------------------------- navigation: one map says where every page lives
def test_every_page_sits_in_one_section_and_tabs_follow_permissions(web):
    from energyaudit.web import navmap
    seen = {e for *_x, eps in navmap.SECTIONS for e in eps}
    assert {"dashboard", "meters", "meter_detail", "equipment_page", "analytics", "reports_page", "live_page", "admin_live"} <= seen
    admin, viewer = _login(web, "adm3"), _login(web, "view3")
    html = admin.get("/meters/UT-001").get_data(as_text=True)
    assert 'data-back' in html and "Meter health" in html and "Live readings" in html          # back link, tabs of the Meters section
    top = re.search(r'<nav aria-label="Main">(.*?)</nav>', viewer.get("/analytics").get_data(as_text=True), re.S).group(1)
    assert "Admin" not in top and "Equipment" in top


def test_back_goes_to_a_sensible_parent_when_there_is_no_history(web):
    cl = _login(web, "adm3")
    html = cl.get("/meters/UT-001").get_data(as_text=True)
    assert re.search(r'<a class="backlink" href="/meters"', html)
    html = cl.get("/equipment/" + re.search(r'/equipment/(EQ-[A-Z0-9-]+)', cl.get("/equipment").get_data(as_text=True)).group(1)).get_data(as_text=True)
    assert re.search(r'<a class="backlink" href="/equipment"', html)


def test_gauge_arc_never_uses_the_large_arc_flag():
    from energyaudit import charts
    for v in (10, 50, 90, 99):                                                       # the old code drew a broken shape above 50 %
        svg = str(charts.gauge(v, 100, "kW", "x"))
        arc = re.search(r'class="g-arc" d="M[\d.,]+ A(\d+),\d+ 0 (\d) 1', svg)
        assert arc and arc.group(2) == "0"


# ---------------------------------------------------------------- dashboard day-by-day navigation
def _days(db):
    return [r["day"] for r in db.execute("SELECT day FROM daily_metrics WHERE scope=? ORDER BY day", (BUILDING,))]


def test_dashboard_defaults_to_newest_day_and_json_matches_the_database(uon, web, db):
    from energyaudit import dashboard as dash
    days = _days(db)
    cl = _login(web, "adm3")
    j = cl.get("/home/data").get_json()
    assert j["day"] == days[-1] and j["nav"]["is_latest"] and j["nav"]["next"] is None
    for day in (days[0], days[len(days) // 2], days[-1]):
        j = cl.get(f"/home/data?day={day}").get_json()
        row = db.execute("SELECT * FROM daily_metrics WHERE scope=? AND day=?", (BUILDING, day)).fetchone()
        assert j["day"] == day
        assert j["n"]["total_kwh"] == pytest.approx(row["total_kwh"])
        assert j["n"]["peak_kw"] == pytest.approx(row["peak_kw"])
        assert len(j["load"]) in (46, 47, 48, 49, 50)
        ms = day[:8] + "01"
        used = db.execute("SELECT SUM(total_kwh) FROM daily_metrics WHERE scope=? AND day BETWEEN ? AND ?", (BUILDING, ms, day)).fetchone()[0]
        assert j["n"]["month_used"] == pytest.approx(used)      # month so far follows the chosen day


def test_dashboard_navigation_edges_and_bad_dates(uon, web, db):
    days = _days(db)
    cl = _login(web, "adm3")
    first = cl.get(f"/home/data?day={days[0]}").get_json()["nav"]
    assert first["prev"] is None and first["is_first"] and first["next"] == days[1]
    mid = cl.get(f"/home/data?day={days[5]}").get_json()["nav"]
    assert mid["prev"] == days[4] and mid["next"] == days[6] and not mid["is_latest"]
    assert cl.get("/home/data?day=2000-01-01").get_json()["day"] == days[0]      # before the data: nearest day
    assert cl.get("/home/data?day=2999-01-01").get_json()["day"] == days[-1]     # after the data: newest day
    assert cl.get("/home/data?day=not-a-date").get_json()["day"] == days[-1]
    assert cl.get("/home/data?day=").get_json()["day"] == days[-1]


def test_dashboard_page_renders_the_requested_day_without_javascript(uon, web, db):
    days = _days(db)
    cl = _login(web, "adm3")
    html = cl.get(f"/home?day={days[3]}").get_data(as_text=True)
    assert f'value="{days[3]}"' in html and f"/home?day={days[2]}" in html and f"/home?day={days[4]}" in html
    assert 'id="dn-last"' in html and 'id="dn-first"' in html and "dashboard.js" in html
    latest = cl.get("/home").get_data(as_text=True)
    assert f'value="{days[-1]}"' in latest and 'data-nav="last"' in latest


def test_dashboard_data_needs_the_dashboard_permission_and_a_session(uon, web):
    assert web.test_client().get("/home/data").status_code in (302, 401, 403)
    assert _login(web, "view3").get("/home/data").status_code in (200, 403)


def test_dashboard_page_has_no_inline_script_or_style(uon, web):
    html = _login(web, "adm3").get("/home").get_data(as_text=True)
    assert not re.search(r"<script(?![^>]*\ssrc=)[^>]*>", html)
    assert " style=" not in html and "<style" not in html
