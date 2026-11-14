"""The report and the summary show the building context added with the KPLC work: the largest meters of the day and the newest bills."""
# HOW TO READ THIS FILE: (1) the two shared questions (insight.py) give the right answers; (2) the template summary now says
# one sentence about each and still passes the number checker; (3) the checker rejects an invented or altered version of those
# sentences, so the "every number comes from the database" promise covers the new figures too; (4) a building with few meters
# or no bills is left exactly as before; (5) the web report shows the new sections to the roles allowed to see them.
from __future__ import annotations

import shutil

import pytest

from conftest import ROOT
from energyaudit import auth, insight, sampledata_uon, meterreg, bills
from energyaudit.analysis import BUILDING, analyse_all
from energyaudit.db import Ctx
from energyaudit.ingest import import_csv
from energyaudit.summary.engine import generate_summary
from energyaudit.summary.providers import TemplateProvider
from energyaudit.summary.verify import verify_summary
from energyaudit.web.app import create_app

PW = "correct-horse-battery-9"


# The 100-meter University of Nairobi Towers sample (40 days), loaded and analysed once for this file.
@pytest.fixture(scope="module")
def uon(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("ctx")
    (tmp / "config").mkdir()
    shutil.copyfile(ROOT / "config" / "settings.toml", tmp / "config" / "settings.toml")
    ctx = Ctx.load(tmp / "config" / "settings.toml")
    conn = ctx.connect()
    s = ctx.settings(conn)
    info = sampledata_uon.generate(tmp / "data", window_days=40)
    meterreg.import_meter_list(conn, s, (tmp / "data" / info["register"]).read_bytes())
    for f in info["bill_files"]:
        bills.import_bills(conn, s, (tmp / "data" / f).read_bytes(), f, "t")
    for f in info["meter_files"]:
        assert import_csv(conn, s, (tmp / "data" / f).read_bytes(), f, "t").ok
    analyse_all(conn, s)
    for n in ("admin", "viewer"):
        auth.create_user(conn, n, n.title(), PW, n, must_change=False)
    return ctx, conn, s, info["end"]


# ------------------------------------------------------------------ the two shared questions
def test_leaders_are_the_biggest_counted_meters_with_their_share(uon):
    ctx, conn, s, day = uon
    lead = insight.meter_leaders(conn, day)
    assert len(lead) == insight.LEADERS_SHOWN
    kwh = [l["total_kwh"] for l in lead]
    assert kwh == sorted(kwh, reverse=True)
    total = conn.execute("SELECT total_kwh FROM daily_metrics WHERE day=? AND scope=?", (day, BUILDING)).fetchone()[0]
    assert lead[0]["share_pct"] == round(lead[0]["total_kwh"] / total * 100, 1)
    best = conn.execute("""SELECT d.scope FROM daily_metrics d JOIN meters m ON m.meter_id=d.scope
                           WHERE d.day=? AND d.scope!=? AND m.include_in_total=1 ORDER BY d.total_kwh DESC LIMIT 1""", (day, BUILDING)).fetchone()[0]
    assert lead[0]["meter_id"] == best


def test_billing_overview_adds_up_the_newest_month(uon):
    ctx, conn, s, day = uon
    ov = insight.billing_overview(conn, s)
    m = bills.bill_months(conn)[0]
    row = conn.execute("SELECT COUNT(*) n, SUM(units_kwh) k, SUM(total_amount) a FROM bills WHERE substr(period_end,1,7)=?", (m,)).fetchone()
    assert ov["month"] == m and ov["bills"] == row["n"] == 100
    assert ov["units_kwh"] == round(row["k"]) and ov["amount_kes"] == round(row["a"])
    assert ov["flagged"] == len([b for b in bills.bill_rows(conn, s, m) if b["severity"] == "warning"])


# ------------------------------------------------------------------ the summary
def test_summary_names_the_largest_meter_and_the_bills_and_passes_the_checker(uon):
    ctx, conn, s, day = uon
    rec = generate_summary(conn, s, day, "t", provider=TemplateProvider(), store=False)
    assert rec["verified"] and not rec["fallback_used"], rec["verification"]["problems"]
    text = rec["summary"]["overview"]
    top = insight.meter_leaders(conn, day)[0]
    ov = insight.billing_overview(conn, s)
    assert top["label"] in text and f"{top['share_pct']:.1f}%" in text
    assert f"{ov['units_kwh']:,} kWh billed" in text and f"KES {ov['amount_kes']:,}" in text
    assert len(text) <= 700


def _check(conn, s, day, overview):
    rec = generate_summary(conn, s, day, "t", provider=TemplateProvider(), store=False)
    smry = dict(rec["summary"], overview=overview)
    return verify_summary(conn, s, day, smry)


def test_checker_rejects_changed_bill_and_meter_figures(uon):
    ctx, conn, s, day = uon
    good = generate_summary(conn, s, day, "t", provider=TemplateProvider(), store=False)["summary"]["overview"]
    ov = insight.billing_overview(conn, s)
    top = insight.meter_leaders(conn, day)[0]
    assert _check(conn, s, day, good).ok
    for old, new in ((f"KES {ov['amount_kes']:,}", f"KES {ov['amount_kes'] + 1:,}"),                  # an invented amount
                     (f"{ov['units_kwh']:,} kWh", f"{ov['units_kwh'] + 7:,} kWh"),                        # an invented billed total
                     (f"{top['share_pct']:.1f}%", f"{top['share_pct'] + 0.1:.1f}%"),                     # a share that is not the real one
                     (f"{top['total_kwh']:,.1f} kWh", f"{top['total_kwh'] + 0.3:,.1f} kWh")):             # a meter figure that is not the real one
        assert old in good, old
        v = _check(conn, s, day, good.replace(old, new))
        assert not v.ok and v.n_unsupported >= 1, (old, new)


def test_checker_lets_a_meter_name_through_but_not_a_changed_one(uon):
    ctx, conn, s, day = uon
    # find a leader whose name carries digits, as most of the Towers' meter names do
    lead = [l for l in insight.meter_leaders(conn, day) if any(c.isdigit() for c in l["label"])]
    assert lead, "sample meter names are expected to contain a level or plant number"
    l = lead[0]
    sent = f"The largest consumer was {l['label']} ({l['meter_id']}), using {l['total_kwh']:,.1f} kWh, {l['share_pct']:.1f}% of the building total."
    base = generate_summary(conn, s, day, "t", provider=TemplateProvider(), store=False)["summary"]["overview"]
    head = base.split(" The largest consumer")[0]
    assert _check(conn, s, day, head + " " + sent).ok
    digits = "".join(c for c in l["label"] if c.isdigit())
    wrong = l["label"].replace(digits, str(int(digits) + 937), 1)           # same words, a different number: not a stored name
    assert not _check(conn, s, day, head + " " + sent.replace(l["label"], wrong)).ok


# A building with few meters, or none with bills, keeps its old summary: nothing is added and nothing breaks.
def test_few_meters_and_no_bills_leave_the_summary_unchanged(conn, loaded):
    ctx, info, _ = loaded
    s = ctx.settings(conn)
    day = info["end"]
    assert insight.meter_leaders(conn, day) == [] and insight.billing_overview(conn, s) is None
    rec = generate_summary(conn, s, day, "t", provider=TemplateProvider(), store=False)
    assert rec["verified"] and "largest consumer" not in rec["summary"]["overview"] and "KPLC" not in rec["summary"]["overview"]


# ------------------------------------------------------------------ the web report
def test_report_shows_leaders_and_bills_to_those_allowed(uon):
    ctx, conn, s, day = uon
    app = create_app(ctx=ctx)
    app.config.update(TESTING=True)
    from test_web import Client
    top = insight.meter_leaders(conn, day)[0]
    ov = insight.billing_overview(conn, s)
    cl = Client(app)
    assert cl.login("admin").status_code == 302
    html = cl.get(f"/day/{day}").get_data(as_text=True)
    assert "Where the energy went" in html and top["meter_id"] in html and f"{top['share_pct']:.1f}%" in html
    assert "KPLC bills" in html and f"{ov['units_kwh']:,}" in html and f"KES {ov['amount_kes']:,}" in html
    one = cl.get(f"/day/{day}?meter={top['meter_id']}").get_data(as_text=True)
    assert "This meter" in one and top["kplc_account"] in one and "Latest KPLC bill" in one and "Where the energy went" not in one
    viewer = Client(app)                                         # a viewer may read the report but not the bills or the account numbers
    assert viewer.login("viewer").status_code == 302
    v = viewer.get(f"/day/{day}").get_data(as_text=True)
    assert "Where the energy went" in v and "KPLC bills" not in v
    assert top["kplc_account"] not in viewer.get(f"/day/{day}?meter={top['meter_id']}").get_data(as_text=True)
