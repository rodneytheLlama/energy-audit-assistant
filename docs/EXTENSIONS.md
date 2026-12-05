# Second-round extensions (University of Nairobi Towers)

This file maps each request from the lecturer's feedback to what was built, where it lives, and how it is tested. It also states what is estimated, what is measured, and what is not yet done.

| Request | What was built | Where | Test |
|---|---|---|---|
| Faulty-meter detection | Eight rule-based checks: silent, dead, stuck, voltage range, frequency range, power factor, power balance (kW against √3·V·I·PF), bill mismatch. Each finding keeps its evidence and a "what to do" line. Findings are stored apart from the verified-summary path, so they can never change a number in a daily summary. | `faults.py`, `/meters/health`, `/meters/<id>` | `test_v3.py`: all 8 planted faults found, every extra finding traced to another planted event |
| Meter management | One page per meter: ID, KPLC account, meter no., serial, type, floor, location, area or equipment monitored, manufacturer, model, phases, rated V and A, CT ratio, accuracy class, comms, install and calibration dates, notes, service status. List filters by type, floor, health. | `meterreg.py`, `meters.html`, `meter_detail.html` | `test_meter_details_save_and_report_csv` |
| Analytics and advice | Biggest consumers, energy by kind of equipment, a weekday-by-hour heat map, and five ranked recommendations (cooling schedule, LED, computing, power factor, fix meters). Every recommendation states its assumption. | `advice.py`, `/analytics` | `test_advice_is_ranked…` |
| Equipment level, more parameters | itemised items (about 200 for the 30 sample meters) (lighting, computers, printers, lifts, chillers…). Selecting one shows power when running, kWh per weekday and weekend, kWh per month, KES, share of its meter, a 24-hour curve, and for monitored items measured kW, voltage, current and power factor. Quantities are a registry (`parameters`): six to start, more can be added on `/admin/live` with no code change. | `equipment.py`, `telemetry.py`, `/equipment` | `test_equipment_energy_by_hand` and others |
| Real-time data | JSON `POST /api/v1/readings` with a hashed device key, plus an optional simulator (`serve --simulate`). Raw samples are averaged into 30-minute intervals only when the interval is complete enough, never fill gaps, and never overwrite file data. The live page polls every 5 s. | `telemetry.py`, `livesim.py`, `/live` | `test_live_samples_become_an_interval_average…`, `test_device_api_needs_a_key…` |
| Weekly and monthly reports | Computed only from stored daily results; fixed-template wording (no AI); printable; CSV download. | `periodic.py`, `/reports` | `test_weekly_report_total_equals_sum_of_stored_days` |
| Front-page animation | Standalone page with a narrated pipeline animation explaining each step as it runs. | `welcome.html`, `landing.js` | `test_front_page_is_public…` |
| UI from the inspiration image | Orange frosted-glass dashboard after the front page: dark status card, orange load card with stick bars, light numerals, gauge, fill boxes, tick progress. Light and dark themes. | `dashboard.py`, `dashboard.html`, `ui.css` | page tests for CSP (no inline script or style) |

## What is estimated and what is measured

* **Measured:** building and meter kWh and kW from the smart-meter files; any value on a monitored channel (voltage, current, power factor, frequency).
* **Estimated:** the power of an item without its own channel. It is nameplate watts × quantity × a stated pattern of use. The screens label these "estimate". The inventory explains a share of each meter, shown as coverage, so a gap is visible.
* **Advice:** deterministic rules with assumptions printed under each recommendation. The saving figures are what the assumption would give, not a promise. The price per kWh comes from the KPLC bills (energy-related charges only), with a setting as a fallback.

## Limits (be honest in the write-up)

* All sample data is synthetic, including the planted faults. Detection results on it show the rules work as designed; they are **not** evidence of accuracy on real meters. Thresholds are in `faults.*` settings and should be tuned on real data.
* The faulty-meter detector is rule-based; it does not learn. Day-type baselines need a few weeks of history.
* One building only. The equipment inventory is sample data until the facilities team supplies the real list (the CSV import is ready).
* The simulator is clearly marked "simulator" in the database and on screen.
* Weekly and monthly narrative uses a fixed template, so the "every number comes from the data" rule holds without a model.

## Round 3 changes

* **Gauge:** fixed a drawing bug (the arc used the SVG large-arc flag above 50%, which bent it the wrong way). The number now sits below the hub so the needle never crosses it. Test: `test_gauge_arc_never_uses_the_large_arc_flag`.
* **Navigation:** `web/navmap.py` is the one map of the site. Top bar: Home, Reports, Meters, Equipment, Bills, Data, Admin. Each section has its own tabs under it (Reports: Daily, Weekly, Monthly, History, Anomalies; Meters: All meters, Meter health, Live readings; Equipment: Equipment list, Analytics and advice; Data: Uploads, Data quality). Every page except Home has a Back button that returns to the page you came from, or to a sensible parent if there is none, with a trail beside it.
* **Front page:** the controls are now a single Pause/Play icon. "What is happening now" is one short line and sits beside the animation (it moves above it on narrow screens).
* **Sample size:** the sample building now has 30 meters (was 100) so the data, tests and screens are easier to read. The generator accepts any list of kinds, so 100 can be restored by editing `KINDS` in `sampledata_uon.py` and the plant positions in `sampledata_equipment.py`.
* **Type scale:** one scale for the whole app (page title, section heading, card heading, body, small, label; hero and stat figures), defined at the end of `ui.css`.

## Dashboard day-by-day navigation

The dashboard (`/home`) can show any day that has a daily figure. A glass bar under the greeting has **Oldest**, **Previous**, a central **Latest**, **Next**, a date picker and a strip of every day's total energy that can be dragged.
Arrow keys step a day; Home and End jump to the oldest and newest.

- `/home?day=YYYY-MM-DD` draws the whole page for that day on the server (works without JavaScript; the buttons are ordinary links).
- `/home/data?day=...` returns the same figures as JSON (`dashboard.payload`). A date outside the data snaps to the nearest day; bad input shows the newest.
- `static/dashboard.js` fetches that JSON and animates the bars, gauge, numbers, equipment boxes and month progress ticks into the new values. It calculates nothing: sentences and numbers are formatted once in `dashboard.build`, so page and JSON cannot disagree. Reduced-motion users get the change instantly.
- Date-dependent: energy, peak, coverage, flags, load curve, month so far (and its pace and target share), comparison with the day before, weekday or weekend equipment shares. "Meter health now" and "Best next step" describe the present, not the chosen day.
