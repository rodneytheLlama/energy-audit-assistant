"""Store validated readings in SQLite and keep an auditable import record."""
from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass, field

from .db import now_iso
from .settings import Settings
from .timeutil import fmt_utc, local_day
from .validate import Issue, ParseResult, parse_csv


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


def register_meter(conn: sqlite3.Connection, settings: Settings, meter_id: str) -> bool:
    """Create the meter if unknown, seeding label / include flag from [meters.*] in settings.toml."""
    if conn.execute("SELECT 1 FROM meters WHERE meter_id=?", (meter_id,)).fetchone():
        return False
    seed = settings.meter_seeds.get(meter_id, {})
    label = str(seed.get("label") or meter_id)
    include = bool(seed.get("include_in_total", settings["meters.default_include"]))
    conn.execute("INSERT INTO meters(meter_id,label,include_in_total,created_at) VALUES(?,?,?,?)",
                 (meter_id, label, int(include), now_iso()))
    return True


def import_csv(conn: sqlite3.Connection, settings: Settings, data: bytes, filename: str, user: str,
               dry_run: bool = False, force: bool = False) -> ImportReport:
    """Validate ``data`` and (unless ``dry_run``) store the readings.  Never partially applies."""
    digest = hashlib.sha256(data).hexdigest()
    rep = ImportReport(filename=filename, sha256=digest, dry_run=dry_run)

    prior = conn.execute("SELECT id FROM imports WHERE sha256=? AND status!='failed' ORDER BY id LIMIT 1", (digest,)).fetchone()
    if prior and not force and not dry_run:
        rep.status, rep.duplicate_of = "duplicate_file", prior["id"]
        rep.fatal = f"This exact file was already imported (import #{prior['id']}). Nothing was changed."
        return rep

    res: ParseResult = parse_csv(data, settings)
    rep.rows_total, rep.rows_rejected, rep.rows_duplicate = res.rows_total, res.rows_rejected, res.rows_duplicate
    rep.issues = res.issues
    rep.first_day, rep.last_day = res.first_day, res.last_day
    if res.fatal:
        rep.status, rep.fatal = "failed", res.fatal
        if not dry_run:
            _record(conn, rep, user, len(data))
        return rep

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
    rep.days_affected = sorted(affected)
    unknown = [m for m in by_meter if not conn.execute("SELECT 1 FROM meters WHERE meter_id=?", (m,)).fetchone()]
    rep.new_meters = sorted(unknown)
    rep.status = "warnings" if any(i.severity in ("error", "warning") for i in rep.issues) else "ok"
    if dry_run:
        return rep

    with conn:  # one transaction: all or nothing
        for m in rep.new_meters:
            register_meter(conn, settings, m)
        import_id = _record(conn, rep, user, len(data), commit=False)
        conn.executemany("INSERT INTO readings(meter_id,ts_utc,day,kwh,kw,import_id) VALUES(?,?,?,?,?,?)",
                         [(m, ts, d, e, p, import_id) for (m, ts, d, e, p) in inserts])
        conn.executemany("UPDATE readings SET day=?, kwh=?, kw=?, import_id=? WHERE meter_id=? AND ts_utc=?",
                         [(d, e, p, import_id, m, ts) for (m, ts, d, e, p) in updates])
    return rep


def _record(conn: sqlite3.Connection, rep: ImportReport, user: str, size: int, commit: bool = True) -> int:
    cur = conn.execute(
        """INSERT INTO imports(filename,sha256,size_bytes,uploaded_by,uploaded_at,rows_total,rows_loaded,rows_rejected,
                               rows_replaced,rows_unchanged,issues_count,first_day,last_day,status)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (rep.filename, rep.sha256, size, user, now_iso(), rep.rows_total, rep.rows_loaded, rep.rows_rejected,
         rep.rows_replaced, rep.rows_unchanged, sum(i.count for i in rep.issues if i.severity != "info"),
         rep.first_day, rep.last_day, rep.status))
    iid = cur.lastrowid
    conn.executemany(
        "INSERT INTO import_issues(import_id,kind,severity,meter_id,day,ts_start,ts_end,count,detail) VALUES(?,?,?,?,?,?,?,?,?)",
        [(iid, i.kind, i.severity, i.meter_id, i.day, i.ts_start, i.ts_end, i.count, i.detail) for i in rep.issues])
    rep.import_id = iid
    if commit:
        conn.commit()
    return iid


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
