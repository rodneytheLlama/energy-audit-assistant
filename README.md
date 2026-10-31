# Energy audit assistant

Daily energy reports from smart-meter CSV files, with anomalies flagged and a plain-English summary in which **every number is checked against the database** before it is shown.

Built for a university building: facilities staff upload meter exports and read one clear page per day.

## What it does

- **Validates** uploads: units, gaps, duplicates, impossible values, bad timestamps. Nothing is silently fixed.
- **Computes** interval energy (kWh), peak demand (kW), load factor, overnight baseload and data coverage, and stores readings in SQLite.
- **Flags anomalies** with editable rule-based thresholds against a typical level for the same kind of day.
- **Summarises** each day in plain English with structured JSON output. An independent checker compares every number with the database. A failing draft is retried, then replaced by a template summary; unverified text is never published.
- **Web app with roles.** The administrator controls users, roles, permissions and settings. The user side has fewer privileges, editable by the administrator at any time.

## Quick start

```
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python -m energyaudit demo --users      # sample data and three demo accounts
python -m energyaudit serve             # http://127.0.0.1:8080
```

For real use: `python -m energyaudit init --admin yourname`. For AI summaries set `ANTHROPIC_API_KEY`; without it the built-in template is used and everything else works.

## Documentation

| For | File | Also in the app |
|---|---|---|
| Report readers | `docs/USER_GUIDE.md` | Help |
| Maintainers and the administrator | `docs/ADMIN_GUIDE.md` | Admin > Maintenance guide |
| Every setting | `docs/SETTINGS.md` | Admin > Settings reference |
| How it works and why | `docs/DESIGN.md` | |
| Evidence and its limits | `docs/EVALUATION.md` | |
| Two-reader comparison protocol | `docs/READER_STUDY.md` | |

## Layout

```
config/settings.toml   deployment settings
energyaudit/           application code (engine, summary/, web/)
tests/                 automated tests
eval/                  hallucination evaluation and reader-study tools
docs/                  documentation
sample_data/           synthetic data with known injected faults
instance/              database and keys (created at run time; never share)
```

## Tests

```
python -m pytest -q
```

## Honest status

- The number guard is tested against a simulated writer and tampered text. The hallucination rate of the real model is **not yet measured** (needs an API key): `python eval/run_hallucination_eval.py --claude`.
- The two-reader comparison needs two real readers: see `docs/READER_STUDY.md`. No results exist yet.
- The guard checks numbers, not explanations. See `docs/DESIGN.md`.
- All sample data is synthetic.
