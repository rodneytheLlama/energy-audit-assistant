# User guide

This guide is for facilities staff who read the daily energy report. What you can see and do depends on your role; if a page or button described here is missing, your administrator has not enabled it for you.

## Signing in

Open the address your administrator gave you and sign in with your username and password. You are signed out automatically after a few hours. Five wrong passwords in a row lock the account for a short time; ask your administrator to unlock it if you are in a hurry.

Use **Account** (top right) to change your password. Passwords must be at least ten characters.

## The daily report

The **Report** page opens on the latest day with data. Use **Previous**, **Next** or the date box with **Go** to move between days.

From top to bottom it shows:

- **The summary.** A short plain-English account of the day. When the building has enough meters and bills are loaded it also names the largest consumer of the day and sums up the latest KPLC bills. It carries a *Verified against the database* stamp when every number in it was checked against the stored figures. If the stamp is missing, treat the text with caution and rely on the figures below.
- **Key figures.** Energy used (kWh), peak demand (kW) and when it happened, the typical level for this kind of day, load factor, overnight baseload and data coverage. All of them are computed from the meter readings, never typed in by hand.
- **Where the energy went.** The five meters that used the most that day, with their share of the building total and how they compare with their own typical day. Click a meter ID to see that meter's chart. Shown only for buildings with at least five meters.
- **KPLC bills.** The newest billing month on file added up: number of bills, energy billed, amount in KES, how many bills were flagged and why, and how many readings KPLC estimated. Shown to people who may view bills.
- **This meter.** When a single meter is chosen in the chart list, this replaces the two sections above with that meter's location, KPLC account and meter number (for people who may view meters), and its latest bill against its own history.
- **The day's profile.** A chart of demand through the day against the typical profile. Hover over a point to read its value.
- **Flags.** Anything unusual, with a severity and a suggested thing to check.

### What "typical" means

Typical is the *median* of up to 28 earlier days of the same kind (weekdays are compared with weekdays; weekends and listed holidays with each other). Only days with good data are used. Until at least five comparable days exist, comparisons are switched off and the report says so. That is expected for a new installation.

### Reading the flags

Status is never shown by colour alone:

- **Diamond: critical.** Look at it today.
- **Triangle: warning.** Worth a look.
- **Circle: normal.**

| Flag | Meaning | Usual first check |
|---|---|---|
| Daily energy high | The day used much more than typical. | Plant left running, event, heating or cooling fault. |
| Daily energy low | Much less than typical. | Outage, meter fault, building closed. |
| Peak demand high | The highest demand was well above the typical peak. | What started at once? |
| Peak limit exceeded | The building passed the absolute limit set by your administrator. | Tariff or supply-capacity risk. |
| Interval spike | A short burst far above the usual level at that time of day. | Equipment starting, a fault. |
| Night baseload high | Overnight demand above typical. | Equipment left on, schedules. |
| Flatline | A meter reported exactly the same value for many intervals. | Stuck or disconnected meter. |
| Low coverage | Many readings are missing. | The figures for the day may be unreliable. |

## Anomalies

**Anomalies** lists flags across days. Filter by status (not yet reviewed, reviewed, all), severity and date range. If you have permission, use **Mark as reviewed**, adding an optional short note (for example "chiller left on, fixed"). Reviewing does not delete the flag (you can **Reopen** it); it records who reviewed it and when. Acknowledgements survive a recalculation.

## History

**History** shows the trend of daily energy and peak demand. Use it to see whether a flagged day is an outlier or part of a drift.

## Downloading data

Where enabled, the **Download** links on the report and Anomalies pages give the daily figures or the flags for use in a spreadsheet.

## Uploading meter files

If your role allows uploads, go to **Data** and choose a CSV file.

Your file needs a header row with these columns (names are case-insensitive; your administrator can change them):

| Column | Example | Notes |
|---|---|---|
| `timestamp` | `2026-10-10 14:15:00` | ISO 8601. Without a time-zone offset it is read as building local time. |
| `meter_id` | `MAIN-01` | Any meter name. |
| `value` | `182.4` | The reading. |
| `unit` | `kW` | Optional. W, kW, MW, Wh, kWh or MWh. |

After upload you see a **result page**: rows loaded, rejected, replaced and unchanged, plus every problem found. The checks cover:

- **Units.** Everything is converted to kW and kWh. Unknown units are rejected.
- **Gaps.** Missing intervals are listed and reduce that day's coverage.
- **Duplicates.** Repeated rows are resolved by the administrator's rule; identical repeats are harmless.
- **Impossible values.** Negative readings and implausibly large ones are rejected.
- **Timestamps.** Unreadable or off-grid times are rejected.

Rejected rows are never stored, and nothing is silently fixed. A file that is uploaded twice is recognised and does not double count. Re-uploading a corrected export replaces the old values.

**Data quality** shows the same problems across all uploads.

## KPLC bills

**Bills** shows one bill per meter per month, taken from the Kenya Power and Lighting Company account of each meter. If your role allows (`bills.upload`), choose one or more CSV files and press **Upload**.

- Column headings are matched by meaning ("Account No", "A/C NO", "Units (kWh)", "Prev. Reading"...). Dates are read day first. Amounts such as "KES 12,345.60" and bracketed credits are accepted.
- Each bill is joined to its meter by account number (or meter number). **Check only** shows the result without saving. **Register unknown accounts as new meters** creates a meter for an account not seen before.
- Rejected rows are listed with their line number; nothing is changed silently.
- Flags on a bill: units per day far above or below that meter's own history, an estimated (not actual) reading, readings that do not add up to the units billed, and a bill that disagrees with the smart meter's total for the same period.
- **Download consolidated CSV** gives every bill in one file.

## Meters

Open **Meters** to add a meter (ID, name, KPLC account number, meter number, location), edit one, or add many from a CSV list with columns `meter_id` and `label` (optional: `kplc_account`, `meter_no`, `location`, `include_in_total`). Each KPLC account belongs to exactly one meter. **Remove** shows how many readings, bills and flags will be deleted, and asks you to type the meter ID; building totals are then recalculated without it.

## Summaries

If you may generate summaries, **Write summary** (or **Write it again**) on a day creates a new one. A summary is published only if every number in it matches the database; otherwise the system retries and, if needed, falls back to a plain template summary that is always correct but less fluent. The page says which writer produced the text. If the figures change after a new upload, the summary is marked **out of date** until regenerated.

**How this was checked** (if your role allows it) lists each number that was checked.

## What the summary cannot do

The check proves that the *numbers* come from the data. It does not prove that explanations are right. A phrase such as "probably because of the chiller" is a guess, not a finding. Use the flags and your knowledge of the building.

## Theme

The **Appearance** button in the header switches between light and dark.

## Getting help

Contact your administrator for access, password resets and changes to thresholds. Administrators have their own guide under **Admin > Maintenance guide**.
