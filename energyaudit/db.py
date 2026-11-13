"""SQLite schema and connection helpers."""
# WHERE THIS FITS: the pantry. Every other module reads and writes data through the SQLite file that
# this module creates and opens. It defines the shelves (tables) and the helpers to open the pantry.
# WHAT GOES IN, WHAT COMES OUT: a file path goes in; an open connection with all tables ready comes out.
# The same file also holds users, roles, settings overrides and an audit log, not just readings.
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .settings import SPEC_BY_KEY, SettingError, Settings, coerce, load_settings

# Stored in the meta table so a future version of the program can tell how old a database file is.
SCHEMA_VERSION = 2          # 2 = KPLC accounts on meters, the bills table, and imports.kind (older databases are upgraded automatically)

# ---- Step 1: the schema (the list of shelves in the pantry) ----
# Tables, in the order they appear below:
#   meta, meters         - small facts, and one row per electricity meter (with its KPLC account number)
#   bills                - one row per KPLC bill: account, billing period, units (kWh), demand (kVA) and the charges
#   imports              - one row per uploaded CSV file (what was loaded, by whom, how many rows bad)
#   import_issues        - the inspector's complaints for each import (ON DELETE CASCADE: delete an
#                          import and its issues go too)
#   readings             - the main data: one row per meter per interval; kwh and kw both stored
#                          (PRIMARY KEY on meter+time means the same reading can never appear twice;
#                          WITHOUT ROWID stores the table directly in that key order, which is compact)
#   daily_metrics        - the scales' results: totals, peak demand, baselines per day and per meter
#   data_gaps, anomalies - missing-data stretches, and smoke-alarm alerts (UNIQUE stops duplicates)
#   summaries            - the AI-written summaries, with the verifier's verdict stored as JSON
#   roles, role_permissions, users, settings_overrides, audit_log - who may do what, and a record of it
# CREATE ... IF NOT EXISTS makes this safe to run every start-up. The CREATE INDEX lines are like
# index tabs on a recipe binder: they make look-ups by day or import quick.
# Do not add comments inside the string below; it is sent to SQLite as-is (the -- notes in it are SQL's own).
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS meters(
  meter_id TEXT PRIMARY KEY,
  label TEXT NOT NULL,
  include_in_total INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  kplc_account TEXT,              -- the Kenya Power and Lighting Company account this meter is billed under
  meter_no TEXT,                  -- the number printed on the physical meter (as it appears on the KPLC bill)
  location TEXT                   -- free text: floor, wing or plant room
);

CREATE TABLE IF NOT EXISTS imports(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  filename TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  size_bytes INTEGER NOT NULL,
  uploaded_by TEXT NOT NULL,
  uploaded_at TEXT NOT NULL,
  rows_total INTEGER NOT NULL DEFAULT 0,
  rows_loaded INTEGER NOT NULL DEFAULT 0,
  rows_rejected INTEGER NOT NULL DEFAULT 0,
  rows_replaced INTEGER NOT NULL DEFAULT 0,
  rows_unchanged INTEGER NOT NULL DEFAULT 0,
  issues_count INTEGER NOT NULL DEFAULT 0,
  first_day TEXT, last_day TEXT,
  status TEXT NOT NULL,           -- ok | warnings | failed
  kind TEXT NOT NULL DEFAULT 'readings'   -- readings (smart-meter CSV) | bills (KPLC bills)
);

CREATE TABLE IF NOT EXISTS import_issues(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  import_id INTEGER NOT NULL REFERENCES imports(id) ON DELETE CASCADE,
  kind TEXT NOT NULL,
  severity TEXT NOT NULL,         -- error | warning | info
  meter_id TEXT, day TEXT, ts_start TEXT, ts_end TEXT,
  count INTEGER NOT NULL DEFAULT 1,
  detail TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_issues_import ON import_issues(import_id);
CREATE INDEX IF NOT EXISTS ix_issues_day ON import_issues(day);

-- One row per meter per interval.  ts_utc is the START of the interval.
CREATE TABLE IF NOT EXISTS readings(
  meter_id TEXT NOT NULL REFERENCES meters(meter_id),
  ts_utc TEXT NOT NULL,
  day TEXT NOT NULL,              -- local calendar day in the building time zone
  kwh REAL NOT NULL,              -- energy used during the interval
  kw REAL NOT NULL,               -- average demand during the interval (= kwh / hours)
  import_id INTEGER REFERENCES imports(id),
  PRIMARY KEY(meter_id, ts_utc)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS ix_readings_day ON readings(day, meter_id);

-- One row per KPLC bill (one meter, one billing period).  period_start / period_end are the first and last
-- calendar day the bill covers.  units_kwh is what KPLC billed; the readings are kept so the sum can be re-checked.
CREATE TABLE IF NOT EXISTS bills(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  meter_id TEXT NOT NULL REFERENCES meters(meter_id) ON DELETE CASCADE,
  account_no TEXT NOT NULL,
  meter_no TEXT,
  bill_no TEXT, bill_date TEXT, due_date TEXT,
  period_start TEXT NOT NULL, period_end TEXT NOT NULL,
  tariff TEXT,
  read_type TEXT NOT NULL DEFAULT 'unknown',   -- actual | estimated | unknown
  prev_reading REAL, curr_reading REAL, multiplier REAL,
  units_kwh REAL NOT NULL,
  max_demand_kva REAL,
  energy_charge REAL, demand_charge REAL, fuel_cost_charge REAL, forex_adjustment REAL, inflation_adjustment REAL,
  erc_levy REAL, warma_levy REAL, rep_levy REAL, vat REAL, other_charges REAL,
  total_amount REAL,
  import_id INTEGER REFERENCES imports(id),
  UNIQUE(account_no, period_start, period_end)
);
CREATE INDEX IF NOT EXISTS ix_bills_meter ON bills(meter_id, period_start);
CREATE INDEX IF NOT EXISTS ix_bills_period ON bills(period_end);

CREATE TABLE IF NOT EXISTS daily_metrics(
  day TEXT NOT NULL,
  scope TEXT NOT NULL,            -- a meter_id, or '__BUILDING__'
  day_type TEXT NOT NULL,         -- weekday | weekend
  intervals_expected INTEGER NOT NULL,
  intervals_present INTEGER NOT NULL,
  coverage_pct REAL NOT NULL,
  total_kwh REAL, avg_kw REAL, min_kw REAL,
  peak_kw REAL, peak_ts_utc TEXT, peak_time_local TEXT,
  load_factor_pct REAL,
  night_baseload_kw REAL,
  baseline_kwh REAL, baseline_peak_kw REAL, baseline_baseload_kw REAL,
  baseline_days_used INTEGER NOT NULL DEFAULT 0,
  vs_baseline_pct REAL, delta_kwh REAL,
  peak_vs_baseline_pct REAL, baseload_vs_baseline_pct REAL,
  computed_at TEXT NOT NULL,
  PRIMARY KEY(day, scope)
);

CREATE TABLE IF NOT EXISTS data_gaps(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  day TEXT NOT NULL, meter_id TEXT NOT NULL,
  start_ts_utc TEXT NOT NULL, end_ts_utc TEXT NOT NULL,   -- end is exclusive
  intervals INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_gaps_day ON data_gaps(day);

CREATE TABLE IF NOT EXISTS anomalies(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  day TEXT NOT NULL, scope TEXT NOT NULL,
  rule TEXT NOT NULL, category TEXT NOT NULL, severity TEXT NOT NULL,   -- warning | critical
  start_ts_utc TEXT NOT NULL, end_ts_utc TEXT NOT NULL,                 -- end is exclusive
  start_local TEXT NOT NULL, end_local TEXT NOT NULL,                   -- HH:MM
  all_day INTEGER NOT NULL DEFAULT 0,
  duration_hours REAL NOT NULL,
  observed REAL, expected REAL, threshold REAL, deviation_pct REAL, unit TEXT NOT NULL,
  message TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open',      -- open | acknowledged
  ack_by TEXT, ack_at TEXT, ack_note TEXT,
  detected_at TEXT NOT NULL,
  UNIQUE(day, scope, rule, start_ts_utc)
);
CREATE INDEX IF NOT EXISTS ix_anomalies_day ON anomalies(day);

CREATE TABLE IF NOT EXISTS summaries(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  day TEXT NOT NULL,
  created_at TEXT NOT NULL, created_by TEXT NOT NULL,
  provider TEXT NOT NULL, model TEXT,
  mode TEXT NOT NULL,                       -- guarded | raw
  summary_json TEXT NOT NULL,
  verification_json TEXT NOT NULL,
  verified INTEGER NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 1,
  fallback_used INTEGER NOT NULL DEFAULT 0,
  n_numbers INTEGER NOT NULL DEFAULT 0, n_unsupported INTEGER NOT NULL DEFAULT 0,
  metrics_computed_at TEXT,
  input_tokens INTEGER, output_tokens INTEGER
);
CREATE INDEX IF NOT EXISTS ix_summaries_day ON summaries(day, id);

CREATE TABLE IF NOT EXISTS roles(
  name TEXT PRIMARY KEY,
  label TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  builtin INTEGER NOT NULL DEFAULT 0,
  locked INTEGER NOT NULL DEFAULT 0         -- locked roles (admin) cannot lose permissions
);
CREATE TABLE IF NOT EXISTS role_permissions(
  role TEXT NOT NULL REFERENCES roles(name) ON DELETE CASCADE,
  permission TEXT NOT NULL,
  PRIMARY KEY(role, permission)
);
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT NOT NULL UNIQUE,
  display_name TEXT NOT NULL,
  password_hash TEXT NOT NULL,
  role TEXT NOT NULL REFERENCES roles(name),
  active INTEGER NOT NULL DEFAULT 1,
  must_change INTEGER NOT NULL DEFAULT 0,
  failed_count INTEGER NOT NULL DEFAULT 0,
  locked_until TEXT,
  created_at TEXT NOT NULL, last_login TEXT
);
CREATE TABLE IF NOT EXISTS settings_overrides(
  key TEXT PRIMARY KEY, value_json TEXT NOT NULL, updated_by TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL, username TEXT NOT NULL, action TEXT NOT NULL,
  target TEXT, detail TEXT, ip TEXT
);
CREATE INDEX IF NOT EXISTS ix_audit_ts ON audit_log(ts);
"""


# ---- Step 2: clock helpers ----
# Current UTC time in the same text shape as every other stored timestamp.
def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_precise() -> str:
    """UTC timestamp with microseconds; used where two events in the same second must still compare as different."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


# ---- Step 3: opening the pantry ----
# Creates the folder if needed and opens the file. The settings below are:
#   row_factory       - lets code read columns by name (row["kw"]) instead of by position
#   foreign_keys=ON   - SQLite ignores REFERENCES rules unless you switch this on, per connection
#   journal_mode=WAL  - readers (the website) are not blocked while a writer (an import) works
#   synchronous=NORMAL- a bit faster; still safe against a program crash in WAL mode
# timeout=30 means wait up to 30 seconds if another part of the program has the file locked.
def connect(path: str | Path) -> sqlite3.Connection:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


# Upgrade a database made by an older version of the program: CREATE TABLE IF NOT EXISTS never changes a table that
# already exists, so new columns on old tables are added here, only if they are missing. Existing data is untouched.
def _upgrade(conn: sqlite3.Connection) -> None:
    def cols(table: str) -> set[str]:
        return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
    for col in ("kplc_account", "meter_no", "location"):
        if col not in cols("meters"):
            conn.execute(f"ALTER TABLE meters ADD COLUMN {col} TEXT")
    if "kind" not in cols("imports"):
        conn.execute("ALTER TABLE imports ADD COLUMN kind TEXT NOT NULL DEFAULT 'readings'")
    # One KPLC account belongs to exactly one meter here (the 'each meter has its own account' rule). Created after the
    # column exists, and only counts rows where an account number has actually been entered.
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_meters_account ON meters(kplc_account) "
                 "WHERE kplc_account IS NOT NULL AND kplc_account != ''")


# Builds any missing tables, records the schema version (INSERT OR IGNORE: never overwrite it), and
# seeds the default roles the first time only. Safe to call on every start.
def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    old = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    _upgrade(conn)
    conn.execute("INSERT OR IGNORE INTO meta(key,value) VALUES('schema_version',?)", (str(SCHEMA_VERSION),))
    conn.execute("UPDATE meta SET value=? WHERE key='schema_version' AND CAST(value AS INTEGER) < ?", (str(SCHEMA_VERSION), SCHEMA_VERSION))
    conn.commit()
    # Imported here, not at the top, to avoid a circular import (auth also uses this module).
    from .auth import grant_new_defaults, seed_roles
    if conn.execute("SELECT COUNT(*) c FROM roles").fetchone()["c"] == 0:
        seed_roles(conn)
    elif old is not None and int(old["value"]) < 2:
        # Upgrading from version 1: give the built-in roles the new keys (bills, add/remove meters) they hold by default.
        grant_new_defaults(conn, ["meters.add", "meters.remove", "bills.view", "bills.upload"])


# ---- Step 4: audit trail and shared context ----
# Note it does not commit; the caller decides when the surrounding transaction is saved.
def audit(conn: sqlite3.Connection, username: str, action: str, target: str | None = None,
          detail: Any = None, ip: str | None = None) -> None:
    """Append to the audit log (accountability: who did what, when)."""
    if detail is not None and not isinstance(detail, str):
        detail = json.dumps(detail, ensure_ascii=False, default=str)
    conn.execute("INSERT INTO audit_log(ts,username,action,target,detail,ip) VALUES(?,?,?,?,?,?)",
                 (now_iso(), username, action, target, detail, ip))


# The "where is everything" bundle: file-based settings plus the database path. Handy to pass around
# instead of many separate arguments.
class Ctx:
    """Bundles the file-based settings and the database location."""

    def __init__(self, base: Settings):
        self.base = base
        self.db_path = base.path("paths.database")

    @classmethod
    def load(cls, config: str | Path | None = None) -> "Ctx":
        return cls(load_settings(config))

    def connect(self) -> sqlite3.Connection:
        conn = connect(self.db_path)
        init_db(conn)
        return conn

    def settings(self, conn: sqlite3.Connection) -> Settings:
        """Effective settings = file settings + admin overrides stored in the database."""
        # Admin overrides live in the database and win over the settings file. Unknown keys, keys not allowed
        # to be edited from the UI, and values that no longer validate are quietly skipped so one bad row
        # cannot stop the program starting.
        over: dict[str, Any] = {}
        for row in conn.execute("SELECT key, value_json FROM settings_overrides"):
            spec = SPEC_BY_KEY.get(row["key"])
            if spec is None or not spec.ui:
                continue
            try:
                over[row["key"]] = coerce(spec, json.loads(row["value_json"]))
            except (SettingError, ValueError):
                continue
        return self.base.replace(over) if over else self.base
