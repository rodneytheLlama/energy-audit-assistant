# Settings reference

This file is generated from `energyaudit/settings.py` by `python -m energyaudit docs`. Do not edit it by hand; change the `Spec` entries in the code and regenerate.

Settings live in `config/settings.toml`, in a table named for the first part of the key (`building.name` is `name` under `[building]`). Rows marked **console** can also be changed in Admin > Settings; a value changed there overrides the file.


## Building & site

| Setting | Default | Allowed | Where | What it does |
|---|---|---|---|---|
| `building.organisation` | `University of Nairobi` | text | console + file | Name shown in report headers and exports. |
| `building.name` | `University of Nairobi Towers` | text | console + file | Name of the building the meters belong to. |
| `building.timezone` | `UTC` | IANA zone name | file only | IANA name such as Europe/London. Decides where one 'day' starts and ends, and how CSV timestamps without an offset are read. After changing it run `energyaudit rebuild`. |

## Data handling

| Setting | Default | Allowed | Where | What it does |
|---|---|---|---|---|
| `data.interval_minutes` | `15` min | 1, 5, 10, 15, 30, 60 | file only | Length of one meter reading interval. |
| `data.timestamp_marks` | `start` | start, end | file only | Whether the timestamp in the CSV is the start or the end of the interval it describes. |
| `data.default_unit` | `kW` | W, kW, MW, Wh, kWh, MWh | file only | Unit assumed when the CSV has no unit column (or the unit cell is empty). |
| `data.max_plausible_kw` | `10000.0` kW | 1 to 1e+06 | file only | Readings above this (after converting to kW) are rejected as sensor errors. |
| `data.allow_negative` | `False` | true / false | file only | Turn on only if the meter legitimately reports export (e.g. solar). Otherwise negatives are rejected. |
| `data.duplicate_policy` | `keep_first` | keep_first, keep_last | file only | Two rows for the same meter and time with different values: keep the first or the last. |
| `data.on_db_conflict` | `replace` | replace, keep_existing | file only | 'replace' trusts the newer file (normal for corrected exports); 'keep_existing' never overwrites. |
| `data.snap_tolerance_seconds` | `60` s | 0 to 600 | file only | Timestamps this close to the interval grid are snapped onto it; further off is rejected. |
| `data.min_coverage_pct` | `90.0` % | 1 to 100 | console + file | A day with less than this share of expected readings is flagged as a data-quality problem, and is not used as a baseline for other days. |
| `meters.default_include` | `True` | true / false | console + file | Applies to meters that appear in a CSV but are not listed under [meters.*]. Set false if unknown meters are usually sub-meters. |

## CSV format

| Setting | Default | Allowed | Where | What it does |
|---|---|---|---|---|
| `csv.col_timestamp` | `timestamp` | text | file only | Header of the timestamp column (case-insensitive). |
| `csv.col_meter` | `meter_id` | text | file only | Header of the meter identifier column. |
| `csv.col_value` | `value` | text | file only | Header of the reading column. |
| `csv.col_unit` | `unit` | text | file only | Header of the unit column. Leave empty if the file has none (the default unit is then used). |
| `csv.timestamp_format` | `(empty)` | text | file only | Python strptime format, e.g. %d/%m/%Y %H:%M. Leave empty for ISO 8601 (2026-10-10 14:15:00 or 2026-10-10T14:15:00Z). |
| `csv.delimiter` | `auto` | auto, comma, semicolon, tab, pipe | file only | Field separator; 'auto' detects it from the header line. |
| `csv.decimal` | `.` | ., , | file only | Use ',' for files such as 12,5. |
| `csv.max_upload_mb` | `20` MB | 1 to 500 | file only | Larger uploads are refused. |

## KPLC bills

| Setting | Default | Allowed | Where | What it does |
|---|---|---|---|---|
| `bills.dayfirst` | `True` | true / false | file only | Kenyan bills write 03/04/2026 as 3 April. Turn off only if your files use month-first dates. ISO dates (2026-04-03) always work. |
| `bills.high_pct` | `30.0` % | 5 to 500 | console + file | Flag a bill whose units per day are this much above the average of the meter's earlier bills. |
| `bills.low_pct` | `40.0` % | 5 to 99 | console + file | Flag a bill whose units per day are this much below that average (possible estimate, fault or vacated space). |
| `bills.min_history` | `3` bills | 1 to 24 | console + file | A bill is compared only when the meter has at least this many earlier bills. |
| `bills.reconcile_pct` | `5.0` % | 0.5 to 50 | console + file | When a meter also has smart-meter readings for the whole billing period, flag the bill if it differs from the metered energy by more than this. |
| `bills.reconcile_min_coverage_pct` | `98.0` % | 50 to 100 | console + file | A bill is compared with the smart meter only when the readings cover at least this share of the billing period. Lower coverage would make the metered total too small and cause false alarms. |

## Analysis

| Setting | Default | Allowed | Where | What it does |
|---|---|---|---|---|
| `analysis.baseline_days` | `28` days | 7 to 365 | console + file | How many calendar days back to search for comparable days when building the 'typical' level. |
| `analysis.min_baseline_days` | `5` days | 2 to 60 | console + file | Comparisons and baseline-based rules are switched off until this many comparable days exist. |
| `analysis.weekend_days` | `5,6` | 0–6, comma-separated | console + file | Weekday numbers treated as non-working days: 0 = Monday ... 6 = Sunday. |
| `analysis.holidays` | `(empty)` | ISO dates, comma-separated | console + file | Comma-separated ISO dates (e.g. 2026-12-25, 2026-12-28) compared with weekends instead of weekdays. |
| `analysis.night_start` | `00:00` | HH:MM | console + file | Start (local time) of the window used to measure overnight baseload. |
| `analysis.night_end` | `05:00` | HH:MM | console + file | End (local time) of the overnight window. |

## Anomaly rules

| Setting | Default | Allowed | Where | What it does |
|---|---|---|---|---|
| `anomaly.daily_high_warn` | `1.25` × | 1.01 to 10 | console + file | Warn when a day's energy is at least this multiple of the typical day. |
| `anomaly.daily_high_critical` | `1.5` × | 1.02 to 20 | console + file | Critical at this multiple of typical. |
| `anomaly.daily_low_warn` | `0.6` × | 0.01 to 0.99 | console + file | Warn when a day's energy is at most this fraction of typical (possible outage or meter fault). |
| `anomaly.daily_low_critical` | `0.3` × | 0 to 0.98 | console + file | Critical at or below this fraction of typical. |
| `anomaly.peak_high_warn` | `1.2` × | 1.01 to 10 | console + file | Warn when the day's peak demand is at least this multiple of the typical peak. |
| `anomaly.peak_high_critical` | `1.4` × | 1.02 to 20 | console + file | Critical at this multiple of the typical peak. |
| `anomaly.peak_kw_limit` | `0.0` kW | 0 to 1e+06 | console + file | Absolute limit for the building total (e.g. supply capacity or tariff threshold). Exceeding it is always critical. 0 switches the rule off. |
| `anomaly.spike_warn` | `2.0` × | 1.1 to 20 | console + file | Warn when an interval's demand is at least this multiple of the typical demand at the same time of day. |
| `anomaly.spike_critical` | `3.0` × | 1.2 to 50 | console + file | Critical at this multiple. |
| `anomaly.spike_min_excess_kw` | `15.0` kW | 0 to 100000 | console + file | Ignore spikes that exceed typical by less than this many kW (stops noise on small loads). |
| `anomaly.spike_min_intervals` | `2` intervals | 1 to 96 | console + file | A spike must last at least this many consecutive intervals to be reported. |
| `anomaly.baseload_warn` | `1.3` × | 1.01 to 10 | console + file | Warn when overnight average demand is at least this multiple of typical. |
| `anomaly.baseload_critical` | `1.6` × | 1.02 to 20 | console + file | Critical at this multiple. |
| `anomaly.flatline_intervals` | `8` intervals | 3 to 500 | console + file | Flag a meter that reports exactly the same value for at least this many consecutive intervals. |
| `anomaly.flatline_ignore_below_kw` | `0.5` kW | 0 to 10000 | console + file | Constant readings below this level are treated as a normal 'off' state, not a fault. |

## Faulty-meter checks

| Setting | Default | Allowed | Where | What it does |
|---|---|---|---|---|
| `faults.lookback_days` | `14` days | 2 to 90 | console + file | How many days before the newest reading each meter is examined. |
| `faults.silent_hours` | `6.0` h | 1 to 720 | console + file | A meter whose last reading is this much older than the newest reading in the building is reported as silent (communication or power failure). |
| `faults.stuck_intervals` | `8` intervals | 3 to 500 | console + file | Same value for at least this many consecutive intervals while the load is above the 'ignore below' level. |
| `faults.zero_kw` | `0.1` kW | 0 to 10 | console + file | A reading at or below this is treated as zero. |
| `faults.zero_intervals` | `8` intervals | 3 to 500 | console + file | Zero readings for this many consecutive intervals while the meter's own usual level at that time is clearly above zero. |
| `faults.nominal_voltage_3ph` | `400.0` V | 100 to 1000 | console + file | Line-to-line supply voltage for three-phase meters (Kenya: 415 V is also common; set what your meters report). |
| `faults.nominal_voltage_1ph` | `230.0` V | 50 to 500 | console + file | Phase-to-neutral supply voltage for single-phase meters. |
| `faults.voltage_tolerance_pct` | `10.0` % | 1 to 50 | console + file | Voltage further than this from nominal counts as out of range. |
| `faults.frequency_tolerance_hz` | `1.0` Hz | 0.1 to 10 | console + file | Frequency further than this from 50 Hz counts as out of range. |
| `faults.power_balance_pct` | `15.0` % | 2 to 100 | console + file | Reported kW is compared with voltage x current x power factor (x 1.732 for three-phase). A difference larger than this is a mismatch. |
| `faults.min_share_pct` | `30.0` % | 5 to 100 | console + file | Electrical checks report a fault only when at least this share of the window's readings fail, so one noisy reading does not raise an alarm. |

## Live readings

| Setting | Default | Allowed | Where | What it does |
|---|---|---|---|---|
| `live.sample_seconds` | `60` s | 1 to 1800 | console + file | How often devices are expected to send a reading. Used to decide whether an interval has enough samples to be stored. |
| `live.min_samples_pct` | `50.0` % | 10 to 100 | console + file | A live interval is turned into a stored reading only when at least this share of its expected samples arrived. Otherwise it is left as a gap, not guessed. |
| `live.retention_hours` | `6` h | 1 to 168 | console + file | Raw samples are deleted after this long; the interval averages are kept permanently. |
| `live.rollup` | `True` | true / false | console + file | Completed intervals of live meter data are added to the readings that daily reports use. Existing file data is never overwritten. |

## Energy advice and targets

| Setting | Default | Allowed | Where | What it does |
|---|---|---|---|---|
| `energy.tariff_fallback_kes` | `24.0` KES | 1 to 200 | console + file | Used to put a money value on savings only when no KPLC bills are loaded. With bills loaded, the price is worked out from them. |
| `energy.pf_target` | `0.9` | 0.5 to 1 | console + file | Meters below this average power factor are listed with advice. Check your KPLC tariff for the surcharge threshold that applies to you. |
| `energy.monthly_target_kwh` | `0.0` kWh | 0 to 1e+08 | console + file | Shown on the welcome page. 0 means: compare with last month instead. |

## AI summary

| Setting | Default | Allowed | Where | What it does |
|---|---|---|---|---|
| `summary.provider` | `auto` | auto, claude, gemini, template, simulated | console + file | 'auto' uses Claude when ANTHROPIC_API_KEY is set, else Gemini when GEMINI_API_KEY is set, otherwise the built-in template. 'simulated' is for testing only. |
| `summary.model` | `claude-sonnet-5-5` | text | console + file | Model identifier used when the writer is Claude. |
| `summary.gemini_model` | `gemini-flash-latest` | text | console + file | Model identifier used when the writer is Gemini. 'gemini-flash-latest' is an alias that Google moves to newer models; every summary records the exact version that answered (modelVersion). For a publication, pin a specific version. |
| `summary.gemini_thinking` | `(empty)` | , minimal, low, medium, high | file only | How much the Gemini model may think before it answers: minimal, low, medium or high; empty uses the model's own default. A low level answers sooner and cuts fewer replies off. |
| `summary.max_attempts` | `3` | 1 to 6 | console + file | If a summary fails verification the model is asked again (with the problems listed) up to this many times. |
| `summary.fallback_to_template` | `True` | true / false | console + file | If every attempt fails verification, publish the deterministic template summary instead. |
| `summary.auto_generate` | `True` | true / false | console + file | Create summaries automatically for the newest days in an upload. |
| `summary.auto_generate_max_days` | `3` | 1 to 31 | console + file | Limit on automatic summaries per upload (controls API cost). |
| `summary.style_notes` | `(empty)` | text | console + file | Optional extra guidance appended to the instructions, e.g. 'Keep it under 80 words.' (Cannot relax the number rules.) |
| `summary.max_tokens` | `1500` | 300 to 8000 | file only | Upper limit on the model's reply length. |
| `summary.timeout_seconds` | `60` s | 5 to 300 | file only | Give up on a model call after this long. |
| `summary.api_base` | `https://api.anthropic.com` | text | file only | Change only when using a proxy or gateway. |
| `summary.gemini_api_base` | `https://generativelanguage.googleapis.com` | text | file only | Change only when using a proxy or gateway. |

## Web application

| Setting | Default | Allowed | Where | What it does |
|---|---|---|---|---|
| `web.host` | `127.0.0.1` | text | file only | Use 0.0.0.0 to accept connections from other machines (put HTTPS in front). |
| `web.port` | `8080` | 1 to 65535 | file only | TCP port of the web application. |
| `web.session_hours` | `8` h | 1 to 168 | file only | Users are signed out after this long. |
| `web.secure_cookies` | `False` | true / false | file only | Turn on when served over HTTPS so cookies are never sent in clear text. |
| `web.lockout_attempts` | `5` | 3 to 50 | file only | Failed sign-ins before an account is temporarily locked. |
| `web.lockout_minutes` | `10` min | 1 to 1440 | file only | How long a locked account stays locked. |
| `web.min_password_length` | `10` | 8 to 128 | file only | Applies to new and changed passwords. |

## Paths

| Setting | Default | Allowed | Where | What it does |
|---|---|---|---|---|
| `paths.database` | `instance/audit.db` | text | file only | SQLite file. Relative paths are relative to the project folder. |
| `paths.uploads` | `instance/uploads` | text | file only | Original uploaded CSV files are kept here for audit. |
| `paths.exports` | `instance/exports` | text | file only | The consolidated KPLC bills CSV (bills_consolidated.csv) is written here after every bill import. |

## Meters

Describe meters in `config/settings.toml` so they get friendly names and the right treatment from their first upload:

```toml
[meters.MAIN-01]
label = "Main incomer"
include_in_total = true

[meters.HVAC-01]
label = "HVAC plant"
include_in_total = false   # a sub-meter: already inside the main meter's total
```

These values are used only when a meter is first seen. After that, rename meters and change what counts towards the total under Meters in the web app.
