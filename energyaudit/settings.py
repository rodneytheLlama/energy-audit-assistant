"""Settings: the single place that defines every tunable value.

Every setting has a type, default, valid range and help text.  The same table
drives (1) validation of ``config/settings.toml``, (2) the Admin > Settings page,
(3) the generated ``docs/SETTINGS.md``.  Add a setting here and it appears in all three.

Layering (later wins):  built-in default  <  config/settings.toml  <  admin overrides
stored in the database (only for settings flagged ``ui=True``).
"""
# WHERE THIS FITS: the CONTROL PANEL of the whole application. Instead of burying numbers like '1.25' or '15
# minutes' inside the code, every tunable value is described ONCE, in the SPECS list below. Think of one recipe
# card that is photocopied three times: it checks settings.toml, builds the Admin > Settings web page, and writes
# docs/SETTINGS.md. Add a setting here and it shows up in all three places.
# HOW A VALUE IS CHOSEN (later wins): built-in default < config/settings.toml < admin overrides saved in the
# database (only for settings marked ui=True).
from __future__ import annotations

import difflib
import os
import re
import tomllib
from dataclasses import dataclass
from datetime import date, timezone, tzinfo
from functools import cached_property
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


# The one kind of error this module raises, so callers can show a friendly message instead of a crash.
class SettingError(ValueError):
    """Raised when a setting value or the settings file is invalid."""


# A Spec is the 'recipe card' for one dial: its key (section.name), type, default, allowed range or choices,
# label and help text for humans, which group it belongs to on the admin page, and whether an administrator may
# change it from the browser (ui=True) or only by editing the file.
@dataclass(frozen=True)
class Spec:
    key: str
    type: str  # int | float | bool | str | choice | time | tz | datelist | weekdays
    default: Any
    label: str
    help: str
    group: str
    min: float | None = None
    max: float | None = None
    choices: tuple = ()
    ui: bool = False  # editable from Admin > Settings
    unit: str = ""


# --------------------------------------------------------------------------- #
# The settings table
# --------------------------------------------------------------------------- #
# Group names, used to organise the Admin > Settings page and the generated reference.
G_SITE, G_DATA, G_CSV, G_BILL, G_ANA, G_ANOM, G_SUM, G_WEB, G_PATH = (
    "Building & site", "Data handling", "CSV format", "KPLC bills", "Analysis",
    "Anomaly rules", "AI summary", "Web application", "Paths",
)
G_FAULT, G_LIVE, G_ENERGY = "Faulty-meter checks", "Live readings", "Energy advice and targets"

# The master list. Each Spec(...) below is one dial. Reading it top to bottom is a quick tour of everything
# the system can be told.
SPECS: list[Spec] = [
    # ---- site -------------------------------------------------------------
    Spec("building.organisation", "str", "University of Nairobi", "Organisation",
         "Name shown in report headers and exports.", G_SITE, ui=True),
    Spec("building.name", "str", "University of Nairobi Towers", "Building name",
         "Name of the building the meters belong to.", G_SITE, ui=True),
    Spec("building.timezone", "tz", "UTC", "Time zone",
         "IANA name such as Europe/London. Decides where one 'day' starts and ends, and how "
         "CSV timestamps without an offset are read. After changing it run `energyaudit rebuild`.",
         G_SITE),
    # ---- data -------------------------------------------------------------
    Spec("data.interval_minutes", "choice", 15, "Reading interval",
         "Length of one meter reading interval.", G_DATA, choices=(1, 5, 10, 15, 30, 60), unit="min"),
    Spec("data.timestamp_marks", "choice", "start", "Timestamp marks the interval's",
         "Whether the timestamp in the CSV is the start or the end of the interval it describes.",
         G_DATA, choices=("start", "end")),
    Spec("data.default_unit", "choice", "kW", "Default unit",
         "Unit assumed when the CSV has no unit column (or the unit cell is empty).",
         G_DATA, choices=("W", "kW", "MW", "Wh", "kWh", "MWh")),
    Spec("data.max_plausible_kw", "float", 10000.0, "Maximum plausible demand",
         "Readings above this (after converting to kW) are rejected as sensor errors.",
         G_DATA, min=1, max=1_000_000, unit="kW"),
    Spec("data.allow_negative", "bool", False, "Accept negative readings",
         "Turn on only if the meter legitimately reports export (e.g. solar). Otherwise negatives are rejected.",
         G_DATA),
    Spec("data.duplicate_policy", "choice", "keep_first", "Conflicting duplicates in one file",
         "Two rows for the same meter and time with different values: keep the first or the last.",
         G_DATA, choices=("keep_first", "keep_last")),
    Spec("data.on_db_conflict", "choice", "replace", "Re-sent readings that differ from stored ones",
         "'replace' trusts the newer file (normal for corrected exports); 'keep_existing' never overwrites.",
         G_DATA, choices=("replace", "keep_existing")),
    Spec("data.snap_tolerance_seconds", "int", 60, "Timestamp snap tolerance",
         "Timestamps this close to the interval grid are snapped onto it; further off is rejected.",
         G_DATA, min=0, max=600, unit="s"),
    Spec("data.min_coverage_pct", "float", 90.0, "Minimum daily coverage",
         "A day with less than this share of expected readings is flagged as a data-quality problem, "
         "and is not used as a baseline for other days.", G_DATA, min=1, max=100, ui=True, unit="%"),
    # ---- csv --------------------------------------------------------------
    Spec("csv.col_timestamp", "str", "timestamp", "Timestamp column", "Header of the timestamp column (case-insensitive).", G_CSV),
    Spec("csv.col_meter", "str", "meter_id", "Meter column", "Header of the meter identifier column.", G_CSV),
    Spec("csv.col_value", "str", "value", "Value column", "Header of the reading column.", G_CSV),
    Spec("csv.col_unit", "str", "unit", "Unit column",
         "Header of the unit column. Leave empty if the file has none (the default unit is then used).", G_CSV),
    Spec("csv.timestamp_format", "str", "", "Timestamp format",
         "Python strptime format, e.g. %d/%m/%Y %H:%M. Leave empty for ISO 8601 (2026-10-10 14:15:00 or 2026-10-10T14:15:00Z).", G_CSV),
    Spec("csv.delimiter", "choice", "auto", "Delimiter", "Field separator; 'auto' detects it from the header line.",
         G_CSV, choices=("auto", "comma", "semicolon", "tab", "pipe")),
    Spec("csv.decimal", "choice", ".", "Decimal mark", "Use ',' for files such as 12,5.", G_CSV, choices=(".", ",")),
    Spec("csv.max_upload_mb", "int", 20, "Maximum upload size", "Larger uploads are refused.", G_CSV, min=1, max=500, unit="MB"),
    # ---- KPLC bills -------------------------------------------------------
    # How the bill reader understands Kenya Power and Lighting Company (KPLC) bill files, and when a bill is flagged.
    # Bills are monthly, so these rules compare a bill with the same meter's own earlier bills (per day, so a 28-day
    # and a 33-day bill compare fairly).
    Spec("bills.dayfirst", "bool", True, "Dates are day-first",
         "Kenyan bills write 03/04/2026 as 3 April. Turn off only if your files use month-first dates. ISO dates (2026-04-03) always work.", G_BILL),
    Spec("bills.high_pct", "float", 30.0, "Bill high: flag above", "Flag a bill whose units per day are this much above the average of the meter's earlier bills.",
         G_BILL, min=5, max=500, ui=True, unit="%"),
    Spec("bills.low_pct", "float", 40.0, "Bill low: flag below", "Flag a bill whose units per day are this much below that average (possible estimate, fault or vacated space).",
         G_BILL, min=5, max=99, ui=True, unit="%"),
    Spec("bills.min_history", "int", 3, "Earlier bills needed", "A bill is compared only when the meter has at least this many earlier bills.",
         G_BILL, min=1, max=24, ui=True, unit="bills"),
    Spec("bills.reconcile_pct", "float", 5.0, "Bill vs smart meter: tolerance",
         "When a meter also has smart-meter readings for the whole billing period, flag the bill if it differs from the metered energy by more than this.",
         G_BILL, min=0.5, max=50, ui=True, unit="%"),
    Spec("bills.reconcile_min_coverage_pct", "float", 98.0, "Bill vs smart meter: readings needed",
         "A bill is compared with the smart meter only when the readings cover at least this share of the billing period. Lower coverage would "
         "make the metered total too small and cause false alarms.", G_BILL, min=50, max=100, ui=True, unit="%"),
    # ---- analysis ---------------------------------------------------------
    Spec("analysis.baseline_days", "int", 28, "Baseline look-back",
         "How many calendar days back to search for comparable days when building the 'typical' level.",
         G_ANA, min=7, max=365, ui=True, unit="days"),
    Spec("analysis.min_baseline_days", "int", 5, "Minimum comparable days",
         "Comparisons and baseline-based rules are switched off until this many comparable days exist.",
         G_ANA, min=2, max=60, ui=True, unit="days"),
    Spec("analysis.weekend_days", "weekdays", "5,6", "Weekend days",
         "Weekday numbers treated as non-working days: 0 = Monday ... 6 = Sunday.", G_ANA, ui=True),
    Spec("analysis.holidays", "datelist", "", "Holidays / closure days",
         "Comma-separated ISO dates (e.g. 2026-12-25, 2026-12-28) compared with weekends instead of weekdays.",
         G_ANA, ui=True),
    Spec("analysis.night_start", "time", "00:00", "Overnight window starts", "Start (local time) of the window used to measure overnight baseload.", G_ANA, ui=True),
    Spec("analysis.night_end", "time", "05:00", "Overnight window ends", "End (local time) of the overnight window.", G_ANA, ui=True),
    # ---- anomaly rules ----------------------------------------------------
    # Anomaly thresholds are MULTIPLES of 'typical'. Example: with typical = 2,200 kWh and a warn level of 1.25,
    # a day is flagged at 2,750 kWh or more. 'Low' rules work the other way round (fractions of typical).
    # A pair of warn/critical values must be in the right order; cross_check() below enforces that.
    Spec("anomaly.daily_high_warn", "float", 1.25, "Daily energy high: warning", "Warn when a day's energy is at least this multiple of the typical day.", G_ANOM, min=1.01, max=10, ui=True, unit="×"),
    Spec("anomaly.daily_high_critical", "float", 1.50, "Daily energy high: critical", "Critical at this multiple of typical.", G_ANOM, min=1.02, max=20, ui=True, unit="×"),
    Spec("anomaly.daily_low_warn", "float", 0.60, "Daily energy low: warning", "Warn when a day's energy is at most this fraction of typical (possible outage or meter fault).", G_ANOM, min=0.01, max=0.99, ui=True, unit="×"),
    Spec("anomaly.daily_low_critical", "float", 0.30, "Daily energy low: critical", "Critical at or below this fraction of typical.", G_ANOM, min=0.0, max=0.98, ui=True, unit="×"),
    Spec("anomaly.peak_high_warn", "float", 1.20, "Peak demand high: warning", "Warn when the day's peak demand is at least this multiple of the typical peak.", G_ANOM, min=1.01, max=10, ui=True, unit="×"),
    Spec("anomaly.peak_high_critical", "float", 1.40, "Peak demand high: critical", "Critical at this multiple of the typical peak.", G_ANOM, min=1.02, max=20, ui=True, unit="×"),
    Spec("anomaly.peak_kw_limit", "float", 0.0, "Peak demand hard limit",
         "Absolute limit for the building total (e.g. supply capacity or tariff threshold). Exceeding it is always critical. 0 switches the rule off.",
         G_ANOM, min=0, max=1_000_000, ui=True, unit="kW"),
    Spec("anomaly.spike_warn", "float", 2.0, "Demand spike: warning", "Warn when an interval's demand is at least this multiple of the typical demand at the same time of day.", G_ANOM, min=1.1, max=20, ui=True, unit="×"),
    Spec("anomaly.spike_critical", "float", 3.0, "Demand spike: critical", "Critical at this multiple.", G_ANOM, min=1.2, max=50, ui=True, unit="×"),
    Spec("anomaly.spike_min_excess_kw", "float", 15.0, "Demand spike: minimum excess",
         "Ignore spikes that exceed typical by less than this many kW (stops noise on small loads).", G_ANOM, min=0, max=100000, ui=True, unit="kW"),
    Spec("anomaly.spike_min_intervals", "int", 2, "Demand spike: minimum duration",
         "A spike must last at least this many consecutive intervals to be reported.", G_ANOM, min=1, max=96, ui=True, unit="intervals"),
    Spec("anomaly.baseload_warn", "float", 1.30, "Overnight baseload high: warning", "Warn when overnight average demand is at least this multiple of typical.", G_ANOM, min=1.01, max=10, ui=True, unit="×"),
    Spec("anomaly.baseload_critical", "float", 1.60, "Overnight baseload high: critical", "Critical at this multiple.", G_ANOM, min=1.02, max=20, ui=True, unit="×"),
    Spec("anomaly.flatline_intervals", "int", 8, "Stuck meter: run length",
         "Flag a meter that reports exactly the same value for at least this many consecutive intervals.", G_ANOM, min=3, max=500, ui=True, unit="intervals"),
    Spec("anomaly.flatline_ignore_below_kw", "float", 0.5, "Stuck meter: ignore below",
         "Constant readings below this level are treated as a normal 'off' state, not a fault.", G_ANOM, min=0, max=10000, ui=True, unit="kW"),
    # ---- faulty-meter checks ----------------------------------------------
    # A faulty meter produces numbers that look plausible but are wrong, so every figure built on it is wrong too. These checks look
    # at the last few days of each meter for tell-tale signs: silent, stuck, dead, impossible voltage or frequency, and power that
    # does not agree with voltage x current x power factor.
    Spec("faults.lookback_days", "int", 14, "Look-back window", "How many days before the newest reading each meter is examined.", G_FAULT, min=2, max=90, ui=True, unit="days"),
    Spec("faults.silent_hours", "float", 6.0, "Silent meter: hours without data", "A meter whose last reading is this much older than the newest reading in the building is reported as silent (communication or power failure).", G_FAULT, min=1, max=720, ui=True, unit="h"),
    Spec("faults.stuck_intervals", "int", 8, "Stuck meter: run length", "Same value for at least this many consecutive intervals while the load is above the 'ignore below' level.", G_FAULT, min=3, max=500, ui=True, unit="intervals"),
    Spec("faults.zero_kw", "float", 0.1, "Dead meter: reads at or below", "A reading at or below this is treated as zero.", G_FAULT, min=0, max=10, ui=True, unit="kW"),
    Spec("faults.zero_intervals", "int", 8, "Dead meter: run length", "Zero readings for this many consecutive intervals while the meter's own usual level at that time is clearly above zero.", G_FAULT, min=3, max=500, ui=True, unit="intervals"),
    Spec("faults.nominal_voltage_3ph", "float", 400.0, "Nominal voltage, three-phase", "Line-to-line supply voltage for three-phase meters (Kenya: 415 V is also common; set what your meters report).", G_FAULT, min=100, max=1000, ui=True, unit="V"),
    Spec("faults.nominal_voltage_1ph", "float", 230.0, "Nominal voltage, single-phase", "Phase-to-neutral supply voltage for single-phase meters.", G_FAULT, min=50, max=500, ui=True, unit="V"),
    Spec("faults.voltage_tolerance_pct", "float", 10.0, "Voltage tolerance", "Voltage further than this from nominal counts as out of range.", G_FAULT, min=1, max=50, ui=True, unit="%"),
    Spec("faults.frequency_tolerance_hz", "float", 1.0, "Frequency tolerance", "Frequency further than this from 50 Hz counts as out of range.", G_FAULT, min=0.1, max=10, ui=True, unit="Hz"),
    Spec("faults.power_balance_pct", "float", 15.0, "Power balance tolerance", "Reported kW is compared with voltage x current x power factor (x 1.732 for three-phase). A difference larger than this is a mismatch.", G_FAULT, min=2, max=100, ui=True, unit="%"),
    Spec("faults.min_share_pct", "float", 30.0, "Share of readings that must be bad", "Electrical checks report a fault only when at least this share of the window's readings fail, so one noisy reading does not raise an alarm.", G_FAULT, min=5, max=100, ui=True, unit="%"),
    # ---- live readings ------------------------------------------------------
    Spec("live.sample_seconds", "int", 60, "Expected live sample spacing", "How often devices are expected to send a reading. Used to decide whether an interval has enough samples to be stored.", G_LIVE, min=1, max=1800, ui=True, unit="s"),
    Spec("live.min_samples_pct", "float", 50.0, "Samples needed per interval", "A live interval is turned into a stored reading only when at least this share of its expected samples arrived. Otherwise it is left as a gap, not guessed.", G_LIVE, min=10, max=100, ui=True, unit="%"),
    Spec("live.retention_hours", "int", 6, "Keep raw live samples", "Raw samples are deleted after this long; the interval averages are kept permanently.", G_LIVE, min=1, max=168, ui=True, unit="h"),
    Spec("live.rollup", "bool", True, "Store live intervals as readings", "Completed intervals of live meter data are added to the readings that daily reports use. Existing file data is never overwritten.", G_LIVE, ui=True),
    # ---- energy advice --------------------------------------------------------
    Spec("energy.tariff_fallback_kes", "float", 24.0, "Fallback price per kWh", "Used to put a money value on savings only when no KPLC bills are loaded. With bills loaded, the price is worked out from them.", G_ENERGY, min=1, max=200, ui=True, unit="KES"),
    Spec("energy.pf_target", "float", 0.90, "Power factor target", "Meters below this average power factor are listed with advice. Check your KPLC tariff for the surcharge threshold that applies to you.", G_ENERGY, min=0.5, max=1.0, ui=True),
    Spec("energy.monthly_target_kwh", "float", 0.0, "Monthly energy target", "Shown on the welcome page. 0 means: compare with last month instead.", G_ENERGY, min=0, max=100_000_000, ui=True, unit="kWh"),
    # ---- AI summary -------------------------------------------------------
    # AI summary dials. 'auto' means: use Claude if an API key is present, otherwise the safe template writer.
    Spec("summary.provider", "choice", "auto", "Summary writer",
         "'auto' uses Claude when ANTHROPIC_API_KEY is set, else Gemini when GEMINI_API_KEY is set, otherwise the built-in template. "
         "'simulated' is for testing only.", G_SUM, choices=("auto", "claude", "gemini", "template", "simulated"), ui=True),
    Spec("summary.model", "str", "claude-sonnet-5-5", "Claude model", "Model identifier used when the writer is Claude.", G_SUM, ui=True),
    Spec("summary.gemini_model", "str", "gemini-flash-latest", "Gemini model", "Model identifier used when the writer is Gemini. 'gemini-flash-latest' is an alias that Google moves to newer models; every summary records the exact version that answered (modelVersion). For a publication, pin a specific version.", G_SUM, ui=True),
    Spec("summary.gemini_thinking", "str", "", "Gemini thinking level", "How much the Gemini model may think before it answers: minimal, low, medium or high; empty uses the model's own default. A low level answers sooner and cuts fewer replies off.", G_SUM, choices=("", "minimal", "low", "medium", "high")),
    Spec("summary.max_attempts", "int", 3, "Attempts before fallback",
         "If a summary fails verification the model is asked again (with the problems listed) up to this many times.", G_SUM, min=1, max=6, ui=True),
    Spec("summary.fallback_to_template", "bool", True, "Fall back to template",
         "If every attempt fails verification, publish the deterministic template summary instead.", G_SUM, ui=True),
    Spec("summary.auto_generate", "bool", True, "Generate on upload", "Create summaries automatically for the newest days in an upload.", G_SUM, ui=True),
    Spec("summary.auto_generate_max_days", "int", 3, "Auto-generate: newest days", "Limit on automatic summaries per upload (controls API cost).", G_SUM, min=1, max=31, ui=True),
    Spec("summary.style_notes", "str", "", "Style notes for the writer",
         "Optional extra guidance appended to the instructions, e.g. 'Keep it under 80 words.' (Cannot relax the number rules.)",
         G_SUM, ui=True),
    Spec("summary.max_tokens", "int", 1500, "Maximum output tokens", "Upper limit on the model's reply length.", G_SUM, min=300, max=8000),
    Spec("summary.timeout_seconds", "int", 60, "API timeout", "Give up on a model call after this long.", G_SUM, min=5, max=300, unit="s"),
    Spec("summary.api_base", "str", "https://api.anthropic.com", "API base URL", "Change only when using a proxy or gateway.", G_SUM),
    Spec("summary.gemini_api_base", "str", "https://generativelanguage.googleapis.com", "Gemini API base URL", "Change only when using a proxy or gateway.", G_SUM),
    # ---- web --------------------------------------------------------------
    # Web server and security dials (sessions, lock-out after repeated wrong passwords, password length).
    Spec("web.host", "str", "127.0.0.1", "Listen address", "Use 0.0.0.0 to accept connections from other machines (put HTTPS in front).", G_WEB),
    Spec("web.port", "int", 8080, "Port", "TCP port of the web application.", G_WEB, min=1, max=65535),
    Spec("web.session_hours", "int", 8, "Session length", "Users are signed out after this long.", G_WEB, min=1, max=168, unit="h"),
    Spec("web.secure_cookies", "bool", False, "Secure cookies", "Turn on when served over HTTPS so cookies are never sent in clear text.", G_WEB),
    Spec("web.lockout_attempts", "int", 5, "Lock-out threshold", "Failed sign-ins before an account is temporarily locked.", G_WEB, min=3, max=50),
    Spec("web.lockout_minutes", "int", 10, "Lock-out duration", "How long a locked account stays locked.", G_WEB, min=1, max=1440, unit="min"),
    Spec("web.min_password_length", "int", 10, "Minimum password length", "Applies to new and changed passwords.", G_WEB, min=8, max=128),
    # ---- paths ------------------------------------------------------------
    Spec("paths.database", "str", "instance/audit.db", "Database file", "SQLite file. Relative paths are relative to the project folder.", G_PATH),
    Spec("paths.uploads", "str", "instance/uploads", "Upload archive", "Original uploaded CSV files are kept here for audit.", G_PATH),
    Spec("paths.exports", "str", "instance/exports", "Exports folder", "The consolidated KPLC bills CSV (bills_consolidated.csv) is written here after every bill import.", G_PATH),
    # ---- meters (defaults for meters not listed in [meters.*]) -------------
    Spec("meters.default_include", "bool", True, "New meters count towards building total",
         "Applies to meters that appear in a CSV but are not listed under [meters.*]. Set false if unknown meters are usually sub-meters.", G_DATA, ui=True),
]

# Quick lookup (key -> Spec) and the list of top-level sections found in settings.toml.
SPEC_BY_KEY: dict[str, Spec] = {s.key: s for s in SPECS}
SECTIONS = sorted({s.key.split(".")[0] for s in SPECS} | {"meters"})

# Accepts clock times like 05:00 or 23:59 (24-hour, two digits each).
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


# --------------------------------------------------------------------------- #
# Coercion / validation
# --------------------------------------------------------------------------- #
# Turn a time-zone name such as 'Europe/London' into a time-zone object. The time zone matters a lot: it
# decides where each 'day' begins and ends. 'UTC' is handled specially so it works even where tz data is missing.
def get_tz(name: str) -> tzinfo:
    if name.strip().upper() == "UTC":
        return timezone.utc
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise SettingError(f"building.timezone: unknown time zone '{name}'") from exc


# Take a raw value (text from a form, a number from TOML) and turn it into the exact type the Spec wants,
# checking range and allowed choices on the way. Anything unacceptable raises SettingError with a plain message
# such as "expected a whole number, got 'abc'". This is the gatekeeper for every value in the system.
def coerce(spec: Spec, raw: Any) -> Any:
    """Convert ``raw`` (from TOML, a form or JSON) to the spec's type or raise SettingError."""
    k = spec.key
    t = spec.type
    try:
        if t == "bool":
            if isinstance(raw, bool):
                return raw
            s = str(raw).strip().lower()
            if s in ("1", "true", "yes", "on"):
                return True
            if s in ("0", "false", "no", "off", ""):
                return False
            raise ValueError
        if t in ("int", "float"):
            if isinstance(raw, bool):
                raise ValueError
            if t == "int":
                f = float(raw)
                if not f.is_integer():
                    raise ValueError
                v: Any = int(f)
            else:
                v = float(raw)
                if v != v or v in (float("inf"), float("-inf")):
                    raise ValueError
            if spec.min is not None and v < spec.min:
                raise SettingError(f"{k}: must be at least {spec.min:g}")
            if spec.max is not None and v > spec.max:
                raise SettingError(f"{k}: must be at most {spec.max:g}")
            return v
        if t == "choice":
            for c in spec.choices:
                if str(c).lower() == str(raw).strip().lower():
                    return c
            raise SettingError(f"{k}: must be one of {', '.join(str(c) for c in spec.choices)}")
        if t == "str":
            s = str(raw).strip()
            if len(s) > 500:
                raise SettingError(f"{k}: too long (max 500 characters)")
            return s
        if t == "time":
            s = str(raw).strip()
            if not _TIME_RE.match(s):
                raise ValueError
            return s
        if t == "tz":
            s = str(raw).strip()
            get_tz(s)
            return s
        if t == "datelist":
            parts = [p for p in re.split(r"[,\s;]+", str(raw).strip()) if p]
            return ",".join(sorted({date.fromisoformat(p).isoformat() for p in parts}))
        if t == "weekdays":
            parts = [p for p in re.split(r"[,\s;]+", str(raw).strip()) if p]
            nums = sorted({int(p) for p in parts})
            if any(n < 0 or n > 6 for n in nums):
                raise ValueError
            return ",".join(str(n) for n in nums)
    except SettingError:
        raise
    except (ValueError, TypeError):
        hint = {"bool": "true or false", "int": "a whole number", "float": "a number",
                "time": "a time like 05:00", "datelist": "ISO dates like 2026-12-25",
                "weekdays": "numbers 0-6 separated by commas"}.get(t, "a valid value")
        raise SettingError(f"{k}: expected {hint}, got {raw!r}") from None
    raise SettingError(f"{k}: unsupported type {t}")


# Rules about how settings relate to EACH OTHER, which single-value checks cannot see: for example a 'warning'
# level must be lower than its 'critical' level, and the overnight window must start before it ends.
def cross_check(values: dict[str, Any]) -> list[str]:
    """Relationships between settings that single-value validation can't see."""
    errs: list[str] = []
    g = values.get

    def need(a: str, b: str, op: str) -> None:
        va, vb = g(a), g(b)
        if va is None or vb is None:
            return
        ok = va < vb if op == "<" else va > vb
        if not ok:
            errs.append(f"{a} ({va:g}) must be {'lower' if op == '<' else 'higher'} than {b} ({vb:g})")

    need("anomaly.daily_high_warn", "anomaly.daily_high_critical", "<")
    need("anomaly.peak_high_warn", "anomaly.peak_high_critical", "<")
    need("anomaly.spike_warn", "anomaly.spike_critical", "<")
    need("anomaly.baseload_warn", "anomaly.baseload_critical", "<")
    need("anomaly.daily_low_warn", "anomaly.daily_low_critical", ">")
    if g("analysis.night_start") and g("analysis.night_end") and g("analysis.night_start") >= g("analysis.night_end"):
        errs.append("analysis.night_start must be earlier than analysis.night_end")
    if g("analysis.min_baseline_days") and g("analysis.baseline_days") and g("analysis.min_baseline_days") > g("analysis.baseline_days"):
        errs.append("analysis.min_baseline_days cannot exceed analysis.baseline_days")
    return errs


# --------------------------------------------------------------------------- #
# Settings object
# --------------------------------------------------------------------------- #
# ---- The settings object everyone else uses ----
# A small read-only bag of values. Use settings['analysis.baseline_days'] to read one. It also offers handy
# derived values (the time-zone object, interval length in seconds/hours, weekend days, holidays).
class Settings:
    def __init__(self, values: dict[str, Any], meter_seeds: dict[str, dict] | None = None,
                 base_dir: Path | None = None, source: Path | None = None):
        self._v = dict(values)
        self.meter_seeds = meter_seeds or {}
        self.base_dir = Path(base_dir) if base_dir else Path.cwd()
        self.source = source

    def __getitem__(self, key: str) -> Any:
        return self._v[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self._v.get(key, default)

    def as_dict(self) -> dict[str, Any]:
        return dict(self._v)

    # Make a COPY with some values changed (used when applying admin overrides) without altering the original.
    def replace(self, overrides: dict[str, Any]) -> "Settings":
        merged = dict(self._v)
        merged.update(overrides)
        return Settings(merged, self.meter_seeds, self.base_dir, self.source)

    # Turn a path setting into a real file path; relative paths are measured from the project folder.
    def path(self, key: str) -> Path:
        p = Path(self._v[key])
        return p if p.is_absolute() else (self.base_dir / p)

    # The next few properties are calculated once on first use and then remembered (cached).
    @cached_property
    def tz(self) -> tzinfo:
        return get_tz(self._v["building.timezone"])

    @cached_property
    def interval_seconds(self) -> int:
        return int(self._v["data.interval_minutes"]) * 60

    @cached_property
    def interval_hours(self) -> float:
        return int(self._v["data.interval_minutes"]) / 60.0

    @cached_property
    def weekend_days(self) -> set[int]:
        raw = self._v["analysis.weekend_days"]
        return {int(x) for x in raw.split(",") if x != ""}

    @cached_property
    def holidays(self) -> set[date]:
        raw = self._v["analysis.holidays"]
        return {date.fromisoformat(x) for x in raw.split(",") if x}

    # Is this date a 'weekday' or a 'weekend'? Holidays and closure days count as weekends, because a closed
    # building behaves like a weekend. This is how days get compared with days of their own kind.
    def day_type(self, d: date) -> str:
        return "weekend" if (d.weekday() in self.weekend_days or d in self.holidays) else "weekday"


# ---- Loading ----
# The built-in default for every setting, taken straight from the SPECS list.
def defaults() -> dict[str, Any]:
    return {s.key: s.default for s in SPECS}


# settings.toml is written in sections ([anomaly] daily_high_warn = 1.25). This flattens it into the same
# 'section.name' keys that SPECS uses, and separately collects the per-meter tables ([meters.MAIN-01]).
def _flatten(doc: dict, source: str) -> tuple[dict[str, Any], dict[str, dict]]:
    flat: dict[str, Any] = {}
    meters: dict[str, dict] = {}
    for section, body in doc.items():
        if section == "meters":
            if not isinstance(body, dict):
                raise SettingError(f"{source}: [meters] must be a table")
            for k, v in body.items():
                if k == "default_include":
                    flat["meters.default_include"] = v
                elif isinstance(v, dict):
                    bad = set(v) - {"label", "include_in_total", "kplc_account", "meter_no", "location"}
                    if bad:
                        raise SettingError(f"{source}: [meters.{k}] unknown key(s): {', '.join(sorted(bad))}. Allowed: label, include_in_total, kplc_account, meter_no, location")
                    meters[str(k)] = v
                else:
                    raise SettingError(f"{source}: meters.{k} must be a table like [meters.{k}]")
            continue
        if not isinstance(body, dict):
            raise SettingError(f"{source}: top-level key '{section}' must be a [table]. Valid tables: {', '.join(SECTIONS)}")
        for k, v in body.items():
            flat[f"{section}.{k}"] = v
    return flat, meters


# Read and check everything: defaults first, then the file on top, rejecting unknown keys (with a 'did you
# mean...?' suggestion for typos), converting every value, then running cross_check(). Failing loudly at
# start-up is deliberate: a wrong dial should stop the app, not silently change results.
def load_settings(path: str | Path | None = None) -> Settings:
    """Load settings.  Search order: explicit path, $ENERGYAUDIT_CONFIG, ./config/settings.toml."""
    explicit = path or os.environ.get("ENERGYAUDIT_CONFIG")
    cfg: Path | None = None
    if explicit:
        cfg = Path(explicit)
        if not cfg.exists():
            raise SettingError(f"Settings file not found: {cfg}")
    elif Path("config/settings.toml").exists():
        cfg = Path("config/settings.toml")

    values = defaults()
    meters: dict[str, dict] = {}
    base_dir = Path.cwd()
    if cfg is not None:
        cfg = cfg.resolve()
        base_dir = cfg.parent.parent if cfg.parent.name == "config" else cfg.parent
        try:
            doc = tomllib.loads(cfg.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as exc:
            raise SettingError(f"{cfg}: not valid TOML: {exc}") from exc
        flat, meters = _flatten(doc, cfg.name)
        for key, raw in flat.items():
            spec = SPEC_BY_KEY.get(key)
            if spec is None:
                close = difflib.get_close_matches(key, SPEC_BY_KEY, n=1)
                hint = f" Did you mean '{close[0]}'?" if close else ""
                raise SettingError(f"{cfg.name}: unknown setting '{key}'.{hint}")
            values[key] = coerce(spec, raw)
    errs = cross_check(values)
    if errs:
        raise SettingError("Inconsistent settings: " + "; ".join(errs))
    if os.environ.get("ENERGYAUDIT_DB"):
        values["paths.database"] = os.environ["ENERGYAUDIT_DB"]
    return Settings(values, meters, base_dir, cfg)


# Validate a batch of changes made on the Admin > Settings page. Only settings marked ui=True may be changed
# there; the rest are file-only. Returns the cleaned values or raises SettingError.
def parse_overrides(raw: dict[str, Any], base: Settings) -> dict[str, Any]:
    """Validate a dict of UI-editable overrides; returns coerced values or raises SettingError."""
    out: dict[str, Any] = {}
    for key, val in raw.items():
        spec = SPEC_BY_KEY.get(key)
        if spec is None or not spec.ui:
            raise SettingError(f"'{key}' cannot be changed from the admin console")
        out[key] = coerce(spec, val)
    errs = cross_check(base.replace(out).as_dict())
    if errs:
        raise SettingError("; ".join(errs))
    return out
