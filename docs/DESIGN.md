# Design notes

How the system works and why, in the order the data flows. Written for a reviewer or a future maintainer.

## Problem

Facilities staff receive smart-meter CSV files and need a daily energy report with anomalies flagged. An AI-written plain-English summary is wanted, but every number in it must come from the computed data.

## Pipeline

```
CSV -> validate -> store readings (SQLite) -> compute daily metrics -> flag anomalies
                                                         |
                                  fact sheet -> writer -> independent verifier -> store
```

Each stage is a module in `energyaudit/`:

| Stage | Module | Notes |
|---|---|---|
| Parse and validate | `validate.py`, `units.py` | Units, gaps, duplicates, impossible values, bad timestamps. Issues are aggregated per kind, meter and day. |
| Store | `ingest.py`, `db.py` | One transaction per file. Duplicate files recognised by SHA-256. |
| Energy maths | `analysis.py` | Definitions below. |
| Anomaly rules | `anomalies.py` | Rule-based thresholds. |
| Summary | `summary/` | Facts, writer, verifier, engine. |
| Web, CLI | `web/`, `cli.py` | Role-based access. |

## Energy maths

- Everything is normalised to kW and kWh. kWh = kW x interval hours. Energy-unit inputs are converted back to average kW for the interval.
- A **day** is a local calendar day in the building time zone, so clock-change days have 92 or 100 quarter-hour intervals.
- The **building total** sums meters marked "include in total". Sub-meters are excluded to avoid double counting.
- **Peak demand** is the maximum of the aligned building sum, taken only at intervals where every active included meter reported. This avoids a false low peak, or a false drop, from a missing reading.
- **Load factor** = average demand / peak demand.
- **Overnight baseload** = mean kW in the night window.
- **Coverage** = readings received / readings expected.
- **Baseline ("typical")** = median over up to 28 earlier days of the same day type with coverage of at least 90%. It needs at least five such days; otherwise comparisons and baseline rules are off.

## Outage-aware ranges (snapshot 12)

`daily_metrics.total_kwh` is the sum of the readings that arrived, so a day with missing readings reads low. `energyaudit/outage.py` turns each gap into a range and stores it in `daily_bounds` (one row per meter and one for the building).

- **Cause per missing slot**, from how many meters are silent at that moment: *building_wide* (at least 60% of the meters and at least 3 meters), *several_meters*, *single_meter*. A power cut and a logger or gateway failure look identical in the readings, so building-wide silence is never labelled a power cut; the summary says the data cannot tell which.
- **Bound per missing slot** (kW x interval hours): high = the largest kW the meter drew on comparable earlier days (any time of day, "global", or the same time of day, "profile") times 1.10; low = 0 when the building may have been unpowered, or the smallest comparable kW for a single silent meter. Fewer than 5 comparable days means no upper bound: the range is marked unbounded and the total is reported as "at least".
- **Range** = recorded + the gap lows to recorded + the gap highs. The building range sums the meter ranges. A day without gaps has low = high = recorded.
- **Coverage is empirical.** The high bound is a largest-seen value, so a busier day than anything seen can exceed it. `tests/test_outage.py` requires at least 97% of synthetic gap days to contain the true energy; `eval/real_coverage.py` measures it on real series by hiding windows of real readings.
- **Anomaly rules**: on a gap day, `daily_energy_high` fires only if even the lowest possible total is above its threshold, and `daily_energy_low` only if even the highest possible total is below its threshold; otherwise no energy flag is raised and the range is reported.
- **Summary checks** (`summary/uncertainty.py`, codes `omit_range`, `partial_range`, `point_as_total`, `understated`, `overclaim_cause`, `wrong_cause`, `partial_comparison`, `direction_unknown`) run only on gap days. They are wording checks and can miss paraphrases; they do not replace reading the report.

## Anomaly rules

| Rule | Trigger |
|---|---|
| daily_energy_high / low | Day energy at or above / below a multiple of typical |
| peak_demand_high | Peak above a multiple of the typical peak |
| peak_limit_exceeded | Building peak above an absolute limit (off when 0) |
| interval_spike | Demand at least N times typical for that time of day, for a minimum run and excess |
| night_baseload_high | Overnight mean above a multiple of typical |
| flatline | Identical value for many consecutive intervals, above an "off" floor |
| low_coverage | Coverage below the minimum |

All thresholds are settings (see SETTINGS.md). Flags are stored keyed on day, scope, rule and start time, so reviewed flags keep their review when analysis is re-run.

Rules are deliberately simple and explainable. They are not a trained model; their weakness is that a fixed multiple suits some buildings and seasons better than others, which is why thresholds are editable.

## One table of settings, three outputs

`energyaudit/settings.py` holds a single list of setting specifications (key, type, range, default, text, whether it can be edited in the browser). It drives (1) validation of `settings.toml`, with "did you mean" hints for typos, (2) the Admin > Settings page, and (3) the generated `docs/SETTINGS.md`. A test fails if the docs and the specs disagree, so the documentation cannot drift.

## The AI summary and its guard

1. **Fact sheet.** `summary/facts.py` selects the computed figures and flags for the day.
2. **Writer.** Claude is asked, with a forced tool call, for JSON with fixed fields (`status`, `headline`, `overview`, `key_figures`, `anomaly_notes`, `data_quality`, `actions`). Without a key, or as a fallback, a deterministic template writes the same shape.
3. **Structure check.** The reply must match the schema: fields, types, lengths, allowed status values.
4. **Verifier** (`summary/verify.py`). It reads the permitted numbers straight from the database tables, not from the fact sheet, so a bug in fact preparation cannot excuse itself. It extracts times, dates, numbers (with units), number words, and ratio words ("double", "half", "N% of typical"), then requires each to match a stored figure at the precision written. Whole numbers must match values that really are whole; other figures are copied to their decimals with no rounding. Percent, kWh and kW figures must match a figure of that unit. Cue words such as "typical" or "usual" force the typical column, so today's value cannot pose as the typical one. The status must agree with the flags, every critical flag must be mentioned, flag references must exist, and each flag's note may quote only that flag's numbers plus the building figures. "No gaps" is rejected when gaps exist, and direction words ("higher", "lower") must match the sign.
5. **Retry.** Failures are listed back to the writer; up to three attempts.
6. **Fallback.** Still failing: the template summary is stored, and the page says so.
7. **Publish.** Only verified summaries are stored as current. A summary is marked out of date when the day's metrics are recomputed later.

The "Verified against the database" stamp on each summary is that check, made visible.

### Meter and bill figures in the summary

The overview may add one sentence naming the day's largest meter (kWh and share of the building total) and one sentence totalling the newest KPLC bills (meters covered, whole kWh billed, whole KES, bills flagged). `insight.py` answers both questions for the report page, the fact sheet and the verifier alike, so the three cannot disagree; the verifier still recomputes them from the tables at check time. Their figures join the permitted numbers (shares as percentages, billed energy as kWh). Meter names and IDs such as "Chiller / AHU plant 3" or "UT-070" contain digits that are labels, so whole stored names are blanked before numbers are looked for; a name the writer alters ("plant 44") is not blanked and its digits fail. Account numbers are never given to the writer. Below five meters, or with no bills, neither sentence is written.

### What the guard does not do

- A bill total can be quoted correctly yet be unrelated to the day being reported: bills are monthly, and the sentence says only "the latest bills on file".
- It checks numbers, not meaning. "Probably caused by the chiller" passes if it has no numbers.
- A real figure in the wrong place can pass inside a sentence that legitimately mentions both values. It is caught when the cue word and the unit make the role clear.
- It cannot judge whether a summary is useful or well written; that is what the reader study is for.

## Roles and permissions

Permission names are fixed in code; role-to-permission mapping lives in the database and is edited at Admin > Roles. The administrator role is locked and always holds everything; the last active administrator cannot be disabled or demoted. Sensitive actions (sign-ins, uploads, setting and role changes, reviews, backups) are written to an append-only audit log.

Authentication: scrypt hashes, lockout counter, CSRF token on every form, strict security headers, session expiry. No inline scripts or styles, so a strict content-security policy works.

## Interface

Report-like: serif headings, system sans body, cool paper-white and slate with a deep-blue accent, and a dark theme. Status is never colour alone (diamond, triangle, circle). Charts are server-side SVG with native tooltips, so no charting library is loaded.

## Choices and alternatives

| Choice | Why | Alternative |
|---|---|---|
| SQLite | One file, easy backup, enough for one building | Postgres for many buildings |
| Flask, server-rendered | Few moving parts, easy to maintain | A single-page app |
| Rule-based anomalies | Explainable to facilities staff | Statistical or learned models, with more tuning and less transparency |
| No Anthropic SDK; plain HTTPS | No dependency, easy to mock in tests | Official SDK |
| Median baseline, same day type | Robust to a few odd days | Regression on temperature (needs weather data) |

## Known limits

See the last section of the maintenance guide. In addition: heating and cooling demand vary with weather, which the baseline does not model, so seasonal changes can trip daily-energy rules until enough recent days exist.
