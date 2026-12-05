# Energy Audit Assistant — v3

Daily energy reports for **University of Nairobi Towers** from smart-meter CSV files. Readings are validated, energy and peak demand are computed and stored in SQLite, anomalies are flagged by rules, and a plain-English summary is written in which **every number is checked against the database** before it is shown.

## What is in v3
- Dashboard (`/home`) with an orange load chart, power gauge, month-to-date progress and equipment shares
- Faulty-meter detection (8 checks), meter management, and itemised equipment with power per item
- Analytics with ranked, costed advice; weekly and monthly reports
- Live feed (`POST /api/v1/readings`, `serve --simulate`)
- Animated front page (pause control only)
- Consistent navigation: top bar, section tabs, breadcrumbs and a Back button
- 30-meter sample dataset, one type scale across the app
- Fixed gauge arc above 50%

## Quick start
```
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python -m energyaudit demo --users     # sample data and three demo accounts
python -m energyaudit serve            # http://127.0.0.1:8080
```
Set `ANTHROPIC_API_KEY` for AI summaries; without it a template summary is used.

## Tests
`python -m pytest -q` — 219 passing.

## Docs
`docs/USER_GUIDE.md`, `docs/ADMIN_GUIDE.md`, `docs/SETTINGS.md`, `docs/DESIGN.md`, `docs/EVALUATION.md`, `docs/EXTENSIONS.md`.

Stack: Python, Flask, SQLite. Sample data is synthetic.
