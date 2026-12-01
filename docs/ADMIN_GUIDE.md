# Maintenance guide

For the person who installs, runs and tunes the system. Everything here is also reachable from **Admin > Maintenance guide** in the web app. The complete list of settings is in the **Settings reference** (`docs/SETTINGS.md`).

## 1. What you are running

A small Python web application with one SQLite file. There is no separate database server or background worker.

| Part | Where |
|---|---|
| Deployment settings | `config/settings.toml` |
| Database (readings, metrics, flags, summaries, users, roles, audit log) | `instance/audit.db` |
| Uploaded originals | `instance/uploads/` |
| Session signing key | `instance/secret_key` (created on first start) |
| Command line | `python -m energyaudit ...` |

Requirements: Python 3.11 or newer (3.13 tested) and Flask. No other services. The AI writer needs an Anthropic API key, but the system works fully without one (template summaries).

## 2. Install

```
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python -m energyaudit init --admin yourname
```

`init` creates the database and the first administrator and prints a random password once. Sign in, then change it under **Account**.

To try the system with synthetic data first:

```
python -m energyaudit demo --users
```

This writes the University of Nairobi Towers sample (100 meters, 8 monthly KPLC bill files, 60 days of half-hourly readings, planted faults listed in `ground_truth_uon.json`) to `sample_data/uon_towers/`. For the small three-meter set used by tests, run `python -m energyaudit demo --scenario science`. It writes the data, imports it and creates `admin`, `analyst` and `viewer` accounts with random passwords printed once. **Delete the demo users and the demo database before real use.**

## 3. Run

Development or a small office:

```
python -m energyaudit serve            # http://127.0.0.1:8080
python -m energyaudit serve --host 0.0.0.0 --port 8080
```

Production: install `waitress` (`pip install waitress`) and `serve` uses it automatically. Put an HTTPS reverse proxy (nginx, Caddy, IIS) in front, then in `settings.toml` set `web.secure_cookies = true`. Without HTTPS, passwords cross the network in clear text.

A minimal systemd unit:

```
[Service]
WorkingDirectory=/opt/energy-audit-assistant
Environment=ANTHROPIC_API_KEY=sk-ant-...
ExecStart=/opt/energy-audit-assistant/.venv/bin/python -m energyaudit serve
Restart=on-failure
User=energyaudit
```

Health check for monitoring: `GET /healthz`.

## 4. Two places to tweak things

| Layer | Use it for | How |
|---|---|---|
| `config/settings.toml` | Anything about the site: time zone, CSV column names, units, paths, ports, security | Edit the file, then restart. Check with `python -m energyaudit check`. |
| **Admin > Settings** (web) | Day-to-day tuning: thresholds, baseline, summary options | Edit in the browser; takes effect at once and is recorded in the audit log. |

Order of precedence: built-in default, then the file, then values set in the web console. A value changed in the console wins over the file; tick **use file value** beside it to go back to the file's value. Settings marked "file only" in the reference cannot be changed from the browser, deliberately, because they affect security or how data is read.

After you change a threshold, press **Re-run analysis for every day** on the Admin page so earlier days are re-evaluated. Anomaly acknowledgements are kept.

### Choosing thresholds

Each anomaly rule has a warning and a critical level, expressed as a multiple of the typical value.

| Symptom | Adjust |
|---|---|
| Too many "daily high" warnings | Raise `anomaly.daily_high_warn` (for example 1.25 to 1.35) |
| Missed an outage | Raise `anomaly.daily_low_warn` toward 1, or lower the critical level |
| Spikes on tiny loads | Raise `anomaly.spike_min_excess_kw` |
| One-interval blips | Raise `anomaly.spike_min_intervals` |
| Night flags in summer only | Review `analysis.night_start` and `analysis.night_end` |
| Flatline flags on a meter that is simply off | Raise `anomaly.flatline_ignore_below_kw` |
| Flatline flags on a coarse-resolution meter | Raise `anomaly.flatline_intervals` |
| Public holidays treated as workdays | Add dates to `analysis.holidays` |
| Supply capacity or tariff limit | Set `anomaly.peak_kw_limit` (0 switches off) |

Make one change at a time, re-run analysis and look at the Anomalies page.

## 5. Meters

List known meters in `settings.toml` under `[meters.ID]` with a label and `include_in_total`. These values apply the first time a meter appears. Afterwards use **Meters** in the web app.

Sub-meters (HVAC, lighting) that are already inside the main meter's reading must have **Include in building total** switched off, or energy is double counted. Meters not listed anywhere follow `meters.default_include`.

Changing the inclusion of a meter re-evaluates the building totals.

Meters are added and removed on the **Meters** page (permissions `meters.add`, `meters.remove`) or with `python -m energyaudit meters`. Removing a meter deletes its readings, bills and flags and re-measures the affected days; it is written to the audit log. The database upgrades itself from schema 1 to 2 on first start.

## 6. Users, roles and permissions

### Roles

| Role | Intended for | Holds |
|---|---|---|
| Administrator | You | Everything. Locked: cannot lose permissions. |
| Facilities analyst | Staff who upload and review | Reports, summaries and details, generate summaries, anomalies and acknowledging, CSV, data, uploads, meters |
| Viewer | Read-only users | Report, summaries, anomalies, CSV |

### Permissions

There are 16 fixed permissions. Which role holds which is stored in the database and editable at **Admin > Roles**.

| Group | Permission | Grants |
|---|---|---|
| Reports | `dashboard.view` | Daily report, trends, history |
| | `summaries.view` | Read summaries |
| | `summaries.details` | See verification details |
| | `summaries.generate` | Create or regenerate summaries |
| Anomalies | `anomalies.view` | See flags |
| | `anomalies.acknowledge` | Mark reviewed, with a note |
| Export | `export.csv` | Download CSV |
| Data | `data.view` | Imports and data quality |
| | `data.upload` | Upload meter files |
| | `meters.view` | See meters |
| | `meters.edit` | Rename meters, change totals |
| Administration | `admin.settings` | Edit settings |
| | `admin.users` | Manage users |
| | `admin.roles` | Manage roles |
| | `admin.audit` | Audit log |
| | `admin.system` | Re-run analysis, backup, this guide |

To make the user side more or less capable: open **Admin > Roles**, tick or untick permissions for Analyst or Viewer, and save. It applies to everyone in that role at their next page load. To create a new role, give it a name and tick what it should do, then assign it to users.

Safeguards: the administrator role cannot be edited; the last active administrator cannot be disabled or demoted; a role in use cannot be deleted. `python -m energyaudit roles reset` restores the three built-in roles to their defaults.

### Users

**Admin > Users**: create a user (a one-time random password is shown; the user must change it at first sign-in), change role, disable, reset password, unlock. From the command line:

```
python -m energyaudit users list
python -m energyaudit users add jsmith --role analyst --name "J Smith"
python -m energyaudit users reset jsmith
python -m energyaudit users unlock jsmith
```

Disable rather than delete people who leave, so the audit trail stays intact.

## 7. Importing data

Normally users upload in the browser. From the command line (for scheduled loads):

```
python -m energyaudit import --dry-run export.csv     # check only
python -m energyaudit import export.csv -v
```

Import is transactional: a file either loads completely or not at all. Re-loading the same file is detected by its checksum. Re-loading a corrected file replaces earlier values (`data.on_db_conflict = "replace"`); set `keep_existing` if the first load should always win.

To match your vendor's format, change the `[csv]` section: column names, `timestamp_format` (for example `%d/%m/%Y %H:%M`), `delimiter`, `decimal` (use `,` for 12,5), and `[data]`: `default_unit`, `interval_minutes`, `timestamp_marks` (whether the stamp is the start or the end of the interval). Test with `--dry-run` until the report shows no rejects.

### KPLC bills

Upload on the **Bills** page (`bills.view`, `bills.upload`) or from the command line: `python -m energyaudit bills import --dry-run FILE.csv`, then without `--dry-run`. The consolidated CSV is rewritten to the folder set by `paths.exports`. Tolerances and the smart-meter reconciliation (`bills.reconcile_min_coverage_pct`, default 98) are in `docs/SETTINGS.md` under `[bills]`.

### Time zone

`building.timezone` decides where each day begins and ends. Days when clocks change have 92 or 100 quarter-hour intervals; this is handled. If you change the time zone, run:

```
python -m energyaudit rebuild
```

## 8. AI summaries

Set the API key in the server environment (never in `settings.toml`, never in the repository):

```
export ANTHROPIC_API_KEY=sk-ant-...
```

`summary.provider = "auto"` uses Claude when a key exists and the built-in template otherwise. Other values: `claude`, `template`, `simulated` (testing only; clearly labelled).

How a summary is made, in short: the numbers are computed first and put in a fact sheet; the model must reply in a fixed JSON format; an independent checker reads every number, time, date and ratio word in the reply and compares it with the database tables; a failure is sent back for up to `summary.max_attempts` retries; if it still fails, the template summary is stored. Unverified text is never published. Details are in `docs/DESIGN.md`.

Cost control: `summary.auto_generate_max_days` limits automatic summaries per upload. Summaries are generated during the upload request, so a slow model slows the upload page; set `summary.auto_generate = false` and generate on demand or with a scheduled command if that matters:

```
python -m energyaudit summarise --missing --limit 7
python -m energyaudit summarise --day 2026-10-10 --show
```

`summary.style_notes` adds tone guidance (for example "Keep it under 80 words."). It cannot relax the number rules.

## 9. Everyday operations

| Task | How |
|---|---|
| Check the settings file | `python -m energyaudit check` |
| Recompute everything | **Re-run analysis for every day** on the Admin page, or `python -m energyaudit analyse` |
| Print a day | `python -m energyaudit report --day 2026-10-10` |
| See who did what | **Admin > Audit log** (uploads, setting changes, role changes, sign-ins, acknowledgements; append-only) |
| Regenerate the settings reference | `python -m energyaudit docs` |
| Run the tests | `python -m pytest -q` |

### Backup

The database is one file. **Download a database backup** on the Admin page gives a consistent snapshot while the system is running; or copy `instance/` (with the service stopped, or using `sqlite3 audit.db ".backup out.db"`). Keep `instance/uploads/` too if you need the original files. Restore by putting the file back and restarting. Treat backups as sensitive: they contain password hashes.

### Upgrading

Stop the service, back up `instance/`, replace the code, `pip install -r requirements.txt`, run `python -m pytest -q`, start. The schema is created if missing and never dropped.

## 10. Security notes

- Passwords are hashed with scrypt; accounts lock after repeated failures (`web.lockout_attempts`, `web.lockout_minutes`).
- Every form carries a CSRF token. Pages send a strict content-security policy and refuse framing.
- Sessions expire after `web.session_hours`. Turn on `web.secure_cookies` behind HTTPS.
- CSV exports neutralise spreadsheet formulas.
- Keep `instance/` out of version control and out of zip files you share.

## 11. Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| Upload rejects every row | Column names or timestamp format differ: adjust `[csv]`, use `--dry-run`. |
| "Unknown setting" at start | A typo; the message suggests the right key. Run `check`. |
| Report says there is not enough history | Fewer than `analysis.min_baseline_days` comparable days. Load more history. |
| Day boundaries look an hour off | Wrong `building.timezone`, or `data.timestamp_marks` should be `end`. Fix, then `rebuild`. |
| Building total too high | A sub-meter is included. Untick it under **Meters**. |
| Summary shows "template" | No API key, provider set to `template`, or the model failed verification three times. Check the audit log and `summary.provider`. |
| Locked out | `python -m energyaudit users unlock NAME`; lost admin password: `users reset NAME`. |
| "database is locked" | Another process holds a long write; retry. Run one server process. |

## 12. Known limits

- The checker verifies numbers, not reasoning. Causal or qualitative wording in a summary is unchecked.
- A model could place a real figure in the wrong sentence (for example today's peak given as the typical peak); this is partly caught, not fully.
- One server process and SQLite suit a single building and a few users, not a large fleet.
- Authentication is local accounts only; there is no single sign-on.
