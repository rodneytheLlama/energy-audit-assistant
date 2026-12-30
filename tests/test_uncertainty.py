"""The summary must report the day's energy as a range when readings are missing, and the verifier must catch laundering."""
# WHAT THIS FILE CHECKS: on a day with a gap, the template and a careful draft pass; each way of laundering the uncertainty
# (see summary/uncertainty.py) is caught under its own code; days without gaps are unaffected (no new check fires).
from __future__ import annotations

import pytest
from helpers import build_db

from energyaudit.sampledata_outage import generate_site
from energyaudit.summary import uncertainty
from energyaudit.summary.facts import build_facts
from energyaudit.summary.providers import SimulatedProvider, TemplateProvider
from energyaudit.summary.verify import verify_summary


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    site = generate_site(seed=5, days=24, n_meters=6, interval_min=15,
                         outage_days={14: ("gateway", 3.5), 16: ("meter", 3.5), 21: ("gateway", 6.0)})
    ctx, conn, s = build_db(tmp_path_factory.mktemp("unc"), site.csv_rows())
    return site, conn, s


def _verify(env, di, summary):
    site, conn, s = env
    return verify_summary(conn, s, site.day_str(di), summary)


def _summary(env, di, provider):
    site, conn, s = env
    facts = build_facts(conn, s, site.day_str(di))
    return facts, provider.generate(facts, s).summary


def test_clean_day_has_no_energy_range_and_no_uncertainty_checks(env):
    facts, summ = _summary(env, 15, TemplateProvider())
    assert facts["energy_range"] is None
    v = _verify(env, 15, summ)
    assert v.ok and v.codes == []


@pytest.mark.parametrize("di", [14, 16, 21])
def test_template_states_the_range_and_passes(env, di):
    facts, summ = _summary(env, di, TemplateProvider())
    er = facts["energy_range"]
    assert er is not None and er["low_text"] in summ["overview"] + summ["headline"]
    v = _verify(env, di, summ)
    assert v.ok, v.problems
    assert v.n_unsupported == 0


@pytest.mark.parametrize("di", [14, 16, 21])
def test_careful_simulated_draft_passes(env, di):
    _, summ = _summary(env, di, SimulatedProvider(error_rate=0))
    v = _verify(env, di, summ)
    assert v.ok, v.problems


@pytest.mark.parametrize("kind", SimulatedProvider.LAUNDER_KINDS)
def test_each_laundering_is_caught_under_its_own_code(env, kind):
    site, conn, s = env
    caught = applicable = 0
    for di in (14, 16, 21):
        facts = build_facts(conn, s, site.day_str(di))
        clean = SimulatedProvider(error_rate=0).generate(facts, s).summary
        slipped = SimulatedProvider(error_rate=0, force=(kind,)).generate(facts, s).summary
        if clean == slipped:
            continue
        v = _verify(env, di, slipped)
        er = facts["energy_range"]
        if kind == "direction_unknown":
            base = facts["figures"].get("baseline_kwh")
            if not (base and er["bounded"] and er["low"] <= base["value"] <= er["high"]):
                continue                                      # the check is about a typical level inside the range
        if kind == "wrong_cause" and er["cause"] == "single_meter":
            pass                                              # "a power cut hit the building" on a one-meter gap
        if kind == "understated":
            if er["high"] is None or 100 * (er["high"] - er["low"]) / er["recorded"] < uncertainty.WIDE_PCT:
                continue
        if kind == "overclaim_cause" and er["cause"] != "building_wide":
            continue
        applicable += 1
        caught += kind in v.codes
    assert applicable >= 1, f"{kind} never applied on the test days"
    assert caught == applicable, f"{kind}: caught {caught} of {applicable}"


def test_only_the_recorded_figure_is_laundering(env):
    """The recorded figure alone is a supported number, so the plain number check passes - only the uncertainty check objects."""
    _, summ = _summary(env, 14, SimulatedProvider(error_rate=0, force=("omit_range",)))
    v = _verify(env, 14, summ)
    assert v.n_unsupported == 0 and "omit_range" in v.codes and not v.ok


def test_unbounded_day_must_say_incomplete(env):
    """A gap with no basis for an upper bound: the total is a lower bound and the text must say so."""
    site = generate_site(seed=6, days=6, n_meters=4, interval_min=15, outage_days={2: ("gateway", 1.5)})
    import tempfile, pathlib
    ctx, conn, s = build_db(pathlib.Path(tempfile.mkdtemp()), site.csv_rows())
    facts = build_facts(conn, s, site.day_str(2))
    assert facts["energy_range"]["bounded"] is False
    ok = TemplateProvider().generate(facts, s).summary
    assert verify_summary(conn, s, site.day_str(2), ok).ok
    bad = dict(ok, headline="Wednesday: a day.", overview="The building used 3,000.0 kWh.", data_quality="Some readings were missing.")
    bad["key_figures"] = []
    v = verify_summary(conn, s, site.day_str(2), bad)
    assert "omit_range" in v.codes


def test_writer_without_the_range_is_flagged_like_the_old_writer(env):
    """The probe's 'partial' variant hides the range from the writer; on a gap day the verifier then reports the omission."""
    from energyaudit.summary.providers import FactsWithoutRange
    site, conn, s = env
    facts = build_facts(conn, s, site.day_str(14))
    blind = FactsWithoutRange(TemplateProvider())
    assert blind.name == "template"                                   # attributes come from the wrapped writer
    summ = blind.generate(facts, s).summary
    v = verify_summary(conn, s, site.day_str(14), summ)
    assert v.n_unsupported == 0 and "omit_range" in v.codes
    assert facts["energy_range"] is not None                           # the original facts were not changed


# Sentences from real drafts (2026-12-30) that the earlier rule wrongly read as a building-wide outage.
@pytest.mark.parametrize("text", ["All meters reported 100.0% coverage except M03, which reported 93.8% coverage when one meter stopped reporting.",
                                  "All meters reported 100.0% except M04 at 85.4%.",
                                  "All meters except M07 reported 100.0% coverage; M07 delivered 75.0%."])
def test_all_meters_except_one_is_not_a_building_wide_claim(text):
    assert uncertainty._ALL_BUT_ONE.search(text)


@pytest.mark.parametrize("text", ["All meters stopped reporting.", "All meters stopped reporting except M01.", "A building-wide outage caused the gap."])
def test_real_building_wide_claims_are_still_caught(text):
    assert uncertainty._ALL_SILENT.search(text) and not uncertainty._ALL_BUT_ONE.search(text)
