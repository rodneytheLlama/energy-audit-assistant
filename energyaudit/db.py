"""SQLite schema and connection helpers."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .settings import SPEC_BY_KEY, SettingError, Settings, coerce, load_settings

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS meters(
  meter_id TEXT PRIMARY KEY,
  label TEXT NOT NULL,
  include_in_total INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL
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
  status TEXT NOT NULL            -- ok | warnings | failed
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


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_precise() -> str:
    """UTC timestamp with microseconds; used where two events in the same second must still compare as different."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def connect(path: str | Path) -> sqlite3.Connection:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.execute("INSERT OR IGNORE INTO meta(key,value) VALUES('schema_version',?)", (str(SCHEMA_VERSION),))
    conn.commit()
    from .auth import seed_roles
    if conn.execute("SELECT COUNT(*) c FROM roles").fetchone()["c"] == 0:
        seed_roles(conn)


def audit(conn: sqlite3.Connection, username: str, action: str, target: str | None = None,
          detail: Any = None, ip: str | None = None) -> None:
    """Append to the audit log (accountability: who did what, when)."""
    if detail is not None and not isinstance(detail, str):
        detail = json.dumps(detail, ensure_ascii=False, default=str)
    conn.execute("INSERT INTO audit_log(ts,username,action,target,detail,ip) VALUES(?,?,?,?,?,?)",
                 (now_iso(), username, action, target, detail, ip))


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
