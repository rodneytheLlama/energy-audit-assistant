# Energy Audit Assistant — snapshot 9

Daily energy reports for **University of Nairobi Towers** from smart-meter CSV files. Readings are validated, energy and peak demand are computed and stored in SQLite, anomalies are flagged by rules, and a plain-English summary is written in which **every number is checked against the database** before it is shown.

## New in snapshot 9: day-by-day dashboard
The dashboard (`/home`) now moves through the historical data one day at a time, starting at the newest.
- **Oldest · Previous · Latest · Next** buttons, a date picker, and a draggable strip of every day's total energy
- Arrow keys step a day; Home and End jump to the oldest and newest
- The whole page follows the date: load bars, gauge, KPIs, month-to-date, comparison with the day before, flags and equipment shares animate into the new values
- Shareable links: `/home?day=YYYY-MM-DD`; works without JavaScript; respects reduced-motion settings
- JSON behind it: `GET /home/data?day=YYYY-MM-DD`

Everything from v3 is included: faulty-meter detection, meter management, equipment detail, analytics and advice, weekly and monthly reports, live feed, animated front page, consistent navigation.

## Quick start
```
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python -m energyaudit demo --users     # sample data and three demo accounts
python -m energyaudit serve            # http://127.0.0.1:8080
```
Set `ANTHROPIC_API_KEY` for AI summaries; without it a template summary is used.

## Tests
`python -m pytest -q` — 224 passing.

## Docs
`docs/EXTENSIONS.md` (includes the day navigation notes), plus the user, admin, settings, design and evaluation guides in `docs/`.

Stack: Python, Flask, SQLite. Sample data is synthetic.
