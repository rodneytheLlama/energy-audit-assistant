# Energy audit assistant

Daily energy reports from smart-meter CSV files, with anomalies flagged and a plain-English summary in which **every number is checked against the database** before it is shown.

Built for **University of Nairobi Towers**: 30 meters, each with its own Kenya Power and Lighting Company (KPLC) account. Facilities staff upload smart-meter exports and KPLC bills, and read one clear page per day.

## What it does

- **Validates** uploads: units, gaps, duplicates, impossible values, bad timestamps. Nothing is silently fixed.
- **Computes** interval energy (kWh), peak demand (kW), load factor, overnight baseload and data coverage, and stores readings in SQLite.
- **Flags anomalies** with editable rule-based thresholds against a typical level for the same kind of day.
- **Summarises** each day in plain English with structured JSON output. An independent checker compares every number with the database. A failing draft is retried, then replaced by a template summary; unverified text is never published.
- **Reads KPLC bills.** Bill files are matched to meters by account number, checked (units per day against the meter's own history, estimated readings, reading arithmetic, comparison with the smart meter) and written to one consolidated CSV (`bills_consolidated.csv`).
- **Add and remove meters in the app** (Meters page), singly or from a CSV list. Removal shows what will be lost and asks you to type the meter ID.
- **Report and summary show the building context:** the largest meters of the day, the newest KPLC bills added up, and each meter's account and latest bill. The summary's new figures go through the same database check.
- **Front page** with an animated block diagram of how the data flows; the button there opens the daily report.
- **Web app with roles.** The administrator controls users, roles, permissions and settings. The user side has fewer privileges, editable by the administrator at any time.

## Quick start

```
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python -m energyaudit demo --users      # UoN Towers sample data (30 meters, 8 months of bills) and three demo accounts
python -m energyaudit serve             # http://127.0.0.1:8080
```

For real use: `python -m energyaudit init --admin yourname`. For AI summaries set `GEMINI_API_KEY` (Google AI Studio) or `ANTHROPIC_API_KEY`; without a key the built-in template is used and everything else works. With both set, 'auto' prefers Claude; choose explicitly with `summary.provider` or `python -m energyaudit summarise --provider gemini`. Keys live only in the environment, never in the settings file or database.

## New in the second round

Home dashboard, faulty-meter detection (`/meters/health`), per-meter details, 660 itemised equipment with power per item, analytics with ranked advice, weekly and monthly reports, a live feed (`/live`, `POST /api/v1/readings`, `serve --simulate`) and an animated front page. Details and limits: `docs/EXTENSIONS.md`. New commands: `faults run`, `telemetry FILE`, `period week|month`, `advice`.

## Documentation

| For | File | Also in the app |
|---|---|---|
| Report readers | `docs/USER_GUIDE.md` | Help |
| Maintainers and the administrator | `docs/ADMIN_GUIDE.md` | Admin > Maintenance guide |
| Every setting | `docs/SETTINGS.md` | Admin > Settings reference |
| How it works and why | `docs/DESIGN.md` | |
| Evidence and its limits | `docs/EVALUATION.md` | |
| Second-round features: request → build → test map | `docs/EXTENSIONS.md` | |
| Two-reader comparison protocol | `docs/READER_STUDY.md` | |

## Layout

```
config/settings.toml   deployment settings
energyaudit/           application code (engine, summary/, web/)
tests/                 automated tests
eval/                  hallucination evaluation and reader-study tools
docs/                  documentation
sample_data/           synthetic data with known injected faults (`uon_towers` = the 30-meter University of Nairobi Towers sample used by the demo and the evaluation)
instance/              database and keys (created at run time; never share)
```

## Tests

```
python -m pytest -q
```

## Honest status

- The number guard is tested against a simulated writer and tampered text. The hallucination rate of the real model is **not yet measured** (needs an API key): `python eval/run_hallucination_eval.py --gemini` (or `--claude`).
- The two-reader comparison needs two real readers: see `docs/READER_STUDY.md`. No results exist yet.
- The guard checks numbers, not explanations. See `docs/DESIGN.md`.
- All sample data is synthetic, including KPLC account numbers, meter numbers and tariff rates. KPLC does not publish a CSV bill format: the headings accepted are inferred from its printed bill and are matched by meaning. Real bills usually arrive as PDF or portal statements and must first be exported or transcribed to CSV (`sample_data/uon_towers/kplc_bills_messy_example.csv` shows the tolerance).
- The evaluation runs on the University of Nairobi Towers sample (30 meters, 60 days of half-hourly readings, the last 30 days held out). The automated unit tests use a separate tiny three-meter fixture (`config/examples/science_building.toml`) purely for speed.


The dashboard has day-by-day navigation (Oldest, Previous, Latest, Next, date picker); see docs/EXTENSIONS.md.


**Snapshot 10** adds a Gemini writer and a full draft log: every draft behind every summary (including failed AI drafts), with the checker's verdict per figure, is kept in the database and in each evaluation run, and exports to CSV (`python -m energyaudit export-summaries`, `python eval/export_log.py`). See docs/EVALUATION.md, "What is recorded".

**Snapshot 11** fixes three things found by the first live Gemini test: (1) the data-quality wording check no longer treats a true "0 missing intervals" as a claim of missing data; (2) `eval/run_hallucination_eval.py --skip-last N` lets a re-run use held-out days that were not seen before the fix; (3) the model time-out in `config/settings.toml` is 180 s (replies took 42-57 s). Tests: 241 passing.

**Snapshot 12** adds *uncertainty-faithful reporting*. When readings are missing (a power cut, a logger fault, one dead meter), the day's energy is no longer the recorded total: `energyaudit/outage.py` classifies each gap (building-wide / several meters / one meter) and stores the lowest and highest energy the day could really have been in the new `daily_bounds` table (schema 5). The daily-energy anomaly rules judge a gap day on that range, the fact sheet carries it, and `summary/uncertainty.py` adds eight checks (omitted or one-sided range, recorded figure passed off as the total, gap called minor, power cut stated as fact, wrong cause, comparison with typical computed from a partial total, direction claimed when typical lies inside the range). `energyaudit/sampledata_outage.py` makes a site with outages whose true energy is known (durations follow the runs of zero readings in the Western Cape schools data, treated as outages); `eval/run_uncertainty_eval.py` measures the effect and `eval/real_coverage.py` checks the ranges on real meter series.

**Snapshot 13** adds the real-model probe and its first result, and removes a duplicate. The same live model is asked about the same gap days with the energy range in its fact sheet (`gemini_range`) and without it (`gemini_partial`, what snapshots 1-11 gave it), first drafts only, so the question "does the model hedge about missing data on its own, and does the range help?" has a measured answer. `eval/run_real_probe.py` is built for a free key with a hard daily budget (the model used allows 20 requests a day per project and 5 a minute; the day resets at midnight Pacific time). A ledger (`eval/results/probe/quota_ledger.json`) counts every request sent, successful or not, and the script stops before the budget is gone (`--daily-limit`, `--reserve`, `--already-used N` for requests made elsewhere with the same project). Only days with an outage are asked, each twice (range, then partial, back to back), the widest outages first, so 20 requests give 10 complete pairs and a later day continues where the last stopped. Every call is saved to `eval/results/probe/probe_rows.jsonl` as it returns; time-outs, quota errors and cut-off replies are availability failures, counted against the budget and left out of every rate; zero events are reported with the rule of three; `--report-only` pools all sessions. The Gemini client waits the time the server asks for on HTTP 429 (capped at 90 s) and stops at once, with the server's message, when the daily quota is spent. `summary.max_tokens` in `config/settings.toml` is 8000 (the maximum) so longer replies are not cut off. The probe uses `gemini-helium` with `summary.gemini_thinking = "low"` (a setting that is sent as the model's thinking level; empty leaves the model's default). Rows record the model and thinking level they were made with; a different model or level is never mixed into a pair, and the quota ledger restarts for a new model (`--all-setups` pools everything in the report). Run (PowerShell, key at a hidden prompt as in the Snapshot 9 notes):

    python eval/run_real_probe.py --dry-run                      # the plan and the budget, nothing sent
    python eval/run_real_probe.py --already-used 0               # spend today's quota
    python eval/run_real_probe.py --report-only

First real-model result (2026-12-28, `gemini-helium`, thinking `low`, 16 first drafts on outage days; rows and summary in `eval/results/probe/`): every figure was supported by the database, yet all 7 drafts written without the energy range failed at least one uncertainty check, against 1 of 9 with it. It shows the failure occurs in a real model, not how often. The draft texts were not kept in that run; the script now stores them.

Also in this snapshot: the probe copies the model, thinking level, time-out and token limit of `config/settings.toml` into its calls (an earlier version sent the example building's values); `summary.gemini_thinking` is a new setting; the probe path in `run_uncertainty_eval.py` that duplicated it was removed, so that script now runs the synthetic experiment only; the draft text is stored with each probe row from now on.

Tests: 285 passing.

### Real data used for validation (not included in this repository)
`eval/real_coverage.py` reads two published data sets that you download yourself: the Western Cape public-schools electricity data (Samuels, Michael-Ahile and Booysen, *Data in Brief* 59:111321, 2025; Mendeley Data doi:10.17632/nm2vc4v2br.1; check the data page for its licence) and a subset of the building data of Khalilnejad et al. (*PLOS ONE* 15(12):e0240461, 2020) from the Open Science Framework archive (ODbL). Cite them if you reuse the results.
