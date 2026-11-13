"""Store validated readings in SQLite and keep an auditable import record."""
# WHERE THIS FITS: this is the PANTRY CLERK (station 3). validate.py has already inspected the delivery;
# import_csv() now files the clean readings into the SQLite database and writes a receipt for the file.
# WHAT GOES IN: raw file bytes, the database connection, settings, the uploader's name.
# WHAT COMES OUT: an ImportReport (what was stored, skipped, rejected, and which days need re-measuring).
# TWO SAFETY HABITS: (1) a fingerprint (SHA-256) of every file so the same file is never stored twice;
# (2) all-or-nothing storage in a single transaction, like a bank transfer.
from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass, field

from .db import now_iso
from .settings import Settings
from .timeutil import fmt_utc, local_day
from .validate import Issue, ParseResult, parse_csv


# ---- The receipt handed back to the caller ----
# Counts of what happened to each row. status: ok | warnings | failed | duplicate_file.
@dataclass
class ImportReport:
    filename: str
    sha256: str
    dry_run: bool = False
    status: str = "ok"                  # ok | warnings | failed | duplicate_file
    fatal: str | None = None
    import_id: int | None = None
    duplicate_of: int | None = None
    rows_total: int = 0
    rows_loaded: int = 0                # new readings stored
    rows_replaced: int = 0
    rows_unchanged: int = 0
    rows_kept_existing: int = 0
    rows_rejected: int = 0
    rows_duplicate: int = 0
    first_day: str | None = None
    last_day: str | None = None
    days_affected: list[str] = field(default_factory=list)
    new_meters: list[str] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status in ("ok", "warnings")


# ---- Meters ----
# The first time a meter ID appears it gets a row in the 'meters' table. Its friendly name and whether it counts
# towards the building total can be pre-set in settings.toml under [meters.<ID>]; otherwise sensible defaults apply.
def register_meter(conn: sqlite3.Connection, settings: Settings, meter_id: str) -> bool:
    """Create the meter if unknown, seeding label / include flag from [meters.*] in settings.toml."""
    if conn.execute("SELECT 1 FROM meters WHERE meter_id=?", (meter_id,)).fetchone():
        return False
    seed = settings.meter_seeds.get(meter_id, {})
    label = str(seed.get("label") or meter_id)
    include = bool(seed.get("include_in_total", settings["meters.default_include"]))
    conn.execute("INSERT INTO meters(meter_id,label,include_in_total,created_at,kplc_account,meter_no,location) VALUES(?,?,?,?,?,?,?)",
                 (meter_id, label, int(include), now_iso(), seed.get("kplc_account") or None, seed.get("meter_no") or None,
                  seed.get("location") or None))
    return True


# ---- The main routine ----
# Steps: 1) fingerprint the file and refuse a repeat; 2) validate it; 3) compare each reading with what is already
# stored (new / identical / changed); 4) unless this is only a 'dry run' (check without saving), write everything
# in one transaction. 'force' lets a repeat file through (used rarely, e.g. after fixing settings).
def import_csv(conn: sqlite3.Connection, settings: Settings, data: bytes, filename: str, user: str,
               dry_run: bool = False, force: bool = False) -> ImportReport:
    """Validate ``data`` and (unless ``dry_run``) store the readings.  Never partially applies."""
    digest = hashlib.sha256(data).hexdigest()
    rep = ImportReport(filename=filename, sha256=digest, dry_run=dry_run)

    # Step 1: have we seen this exact file before? A failed earlier attempt does not count, so a corrected
    # re-upload of the same bytes is still allowed.
    prior = conn.execute("SELECT id FROM imports WHERE sha256=? AND status!='failed' ORDER BY id LIMIT 1", (digest,)).fetchone()
    if prior and not force and not dry_run:
        rep.status, rep.duplicate_of = "duplicate_file", prior["id"]
        rep.fatal = f"This exact file was already imported (import #{prior['id']}). Nothing was changed."
        return rep

    # Step 2: run the inspector (validate.py). If the file is fatally broken we record a 'failed' receipt and stop.
    res: ParseResult = parse_csv(data, settings)
    rep.rows_total, rep.rows_rejected, rep.rows_duplicate = res.rows_total, res.rows_rejected, res.rows_duplicate
    rep.issues = res.issues
    rep.first_day, rep.last_day = res.first_day, res.last_day
    if res.fatal:
        rep.status, rep.fatal = "failed", res.fatal
        if not dry_run:
            _record(conn, rep, user, len(data))
        return rep

    # Step 3: sort readings by meter, then compare each with what the database already holds for that time span.
    #   * not in the database  -> insert (and remember its day: that day must be re-measured)
    #   * same value           -> unchanged, nothing to do
    #   * different value      -> replace or keep the old one, depending on data.on_db_conflict
    tz = settings.tz
    keep_existing = settings["data.on_db_conflict"] == "keep_existing"
    by_meter: dict[str, list] = {}
    for r in res.readings:
        by_meter.setdefault(r.meter_id, []).append(r)

    affected: set[str] = set()
    inserts, updates = [], []
    for meter, rows in by_meter.items():
        lo, hi = fmt_utc(rows[0].ts), fmt_utc(rows[-1].ts)
        existing = {row["ts_utc"]: row["kw"] for row in conn.execute(
            "SELECT ts_utc, kw FROM readings WHERE meter_id=? AND ts_utc BETWEEN ? AND ?", (meter, lo, hi))}
        for r in rows:
            ts = fmt_utc(r.ts)
            day = local_day(r.ts, tz)
            old = existing.get(ts)
            if old is None:
                inserts.append((meter, ts, day, r.kwh, r.kw))
                affected.add(day)
                rep.rows_loaded += 1
            elif abs(old - r.kw) <= 1e-9 + 1e-9 * abs(old):
                rep.rows_unchanged += 1
            elif keep_existing:
                rep.rows_kept_existing += 1
            else:
                updates.append((meter, ts, day, r.kwh, r.kw))
                affected.add(day)
                rep.rows_replaced += 1
    # Only days that really changed are listed, so analysis.py re-calculates just those (plus neighbours).
    rep.days_affected = sorted(affected)
    unknown = [m for m in by_meter if not conn.execute("SELECT 1 FROM meters WHERE meter_id=?", (m,)).fetchone()]
    rep.new_meters = sorted(unknown)
    rep.status = "warnings" if any(i.severity in ("error", "warning") for i in rep.issues) else "ok"
    # A dry run stops here: the user sees exactly what WOULD happen, but nothing is written.
    if dry_run:
        return rep

    # Step 4: save. 'with conn' makes this one transaction: if anything fails part-way, every change is rolled
    # back, so the cabinet never holds half a file.
    with conn:  # one transaction: all or nothing
        for m in rep.new_meters:
            register_meter(conn, settings, m)
        import_id = _record(conn, rep, user, len(data), commit=False)
        conn.executemany("INSERT INTO readings(meter_id,ts_utc,day,kwh,kw,import_id) VALUES(?,?,?,?,?,?)",
                         [(m, ts, d, e, p, import_id) for (m, ts, d, e, p) in inserts])
        conn.executemany("UPDATE readings SET day=?, kwh=?, kw=?, import_id=? WHERE meter_id=? AND ts_utc=?",
                         [(d, e, p, import_id, m, ts) for (m, ts, d, e, p) in updates])
    return rep


# Writes the receipt: one row in 'imports' (who, when, how many rows) and one row per problem in
# 'import_issues'. 'info' notes are not counted as issues, only warnings and errors.
# 'kind' says which door the file came through: 'readings' (smart-meter CSV) or 'bills' (KPLC bills, see bills.py).
def _record(conn: sqlite3.Connection, rep: ImportReport, user: str, size: int, commit: bool = True, kind: str = "readings") -> int:
    cur = conn.execute(
        """INSERT INTO imports(filename,sha256,size_bytes,uploaded_by,uploaded_at,rows_total,rows_loaded,rows_rejected,
                               rows_replaced,rows_unchanged,issues_count,first_day,last_day,status,kind)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (rep.filename, rep.sha256, size, user, now_iso(), rep.rows_total, rep.rows_loaded, rep.rows_rejected,
         rep.rows_replaced, rep.rows_unchanged, sum(i.count for i in rep.issues if i.severity != "info"),
         rep.first_day, rep.last_day, rep.status, kind))
    iid = cur.lastrowid
    conn.executemany(
        "INSERT INTO import_issues(import_id,kind,severity,meter_id,day,ts_start,ts_end,count,detail) VALUES(?,?,?,?,?,?,?,?,?)",
        [(iid, i.kind, i.severity, i.meter_id, i.day, i.ts_start, i.ts_end, i.count, i.detail) for i in rep.issues])
    rep.import_id = iid
    if commit:
        conn.commit()
    return iid


# After a time-zone change the same UTC instant belongs to a different LOCAL day. This re-labels every stored
# reading with its correct local day and returns how many changed. Readings themselves are untouched.
def rebuild_days(conn: sqlite3.Connection, settings: Settings) -> int:
    """Recompute the local-day column for every reading (needed after a time-zone change)."""
    from .timeutil import parse_utc
    tz = settings.tz
    rows = conn.execute("SELECT meter_id, ts_utc, day FROM readings").fetchall()
    changes = []
    for r in rows:
        d = local_day(parse_utc(r["ts_utc"]), tz)
        if d != r["day"]:
            changes.append((d, r["meter_id"], r["ts_utc"]))
    with conn:
        conn.executemany("UPDATE readings SET day=? WHERE meter_id=? AND ts_utc=?", changes)
    return len(changes)
