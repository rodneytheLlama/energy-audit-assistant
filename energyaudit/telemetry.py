"""Electrical parameters (voltage, current, power factor ...), the live feed and file imports of them."""
# WHERE THIS FITS: the interval readings (readings table) carry only kW and kWh. Real meters also measure voltage, current,
# power factor and more, and the lecturer asked for those down to individual equipment. This module is the doorway for them.
# THREE WAYS IN: (1) a CSV file of measurements (wide: one column per quantity; or long: parameter + value columns),
# (2) the live feed: devices POST JSON to /api/v1/readings, stored as raw samples for a few hours, (3) the simulator (livesim.py).
# THE NUMBER OF QUANTITIES IS NOT FIXED: the 'parameters' table lists them. Six are built in; an administrator can add more
# (Admin > Parameters) and the importers, the live feed and the pages pick them up with no code change.
# HOW LIVE DATA JOINS THE REPORTS: raw samples are averaged per reading interval (rollup_live). An interval with too few samples is
# NOT guessed: it is left as a gap, exactly like a missing line in a file. Averages are kept; raw samples are deleted after a few hours.
from __future__ import annotations

import csv
import hashlib
import io
import math
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from .db import now_iso
from .settings import Settings
from .timeutil import fmt_utc, local_day, parse_utc

SQRT3 = math.sqrt(3)

# key, label, unit, decimals, min, max, sort, description. The limits are hard sanity limits (a value outside is a sensor or
# unit error and is rejected), not the 'normal range' that the fault checks use.
BUILTIN_PARAMETERS = [
    ("kw", "Active power", "kW", 2, 0, 100000, 10, "Real power doing useful work."),
    ("voltage_v", "Voltage", "V", 1, 0, 1000, 20, "Line-to-line for three-phase meters, phase-to-neutral for single-phase."),
    ("current_a", "Current", "A", 1, 0, 100000, 30, "Current drawn, average of the phases."),
    ("power_factor", "Power factor", "", 2, 0, 1, 40, "Real power divided by apparent power. Low values waste capacity and may be charged extra."),
    ("kva", "Apparent power", "kVA", 2, 0, 100000, 50, "Voltage times current. What the supply and wiring must carry."),
    ("frequency_hz", "Frequency", "Hz", 2, 40, 70, 60, "Supply frequency; Kenya's grid runs at 50 Hz."),
]

# Other spellings of a column name that files and devices commonly use (after lower-casing and removing everything except letters and digits).
ALIASES = {"kw": "kw", "power": "kw", "activepower": "kw", "demand": "kw", "value": "kw", "kilowatts": "kw",
           "v": "voltage_v", "volts": "voltage_v", "voltage": "voltage_v", "voltagev": "voltage_v",
           "a": "current_a", "amps": "current_a", "current": "current_a", "currenta": "current_a",
           "pf": "power_factor", "powerfactor": "power_factor",
           "kva": "kva", "apparentpower": "kva",
           "hz": "frequency_hz", "frequency": "frequency_hz", "frequencyhz": "frequency_hz", "freq": "frequency_hz"}
_TS_NAMES = {"timestamp", "time", "datetime", "ts", "date"}
_SRC_NAMES = {"source", "meterid", "meter", "equipmentid", "equipment", "channel", "id"}
_NORM = re.compile(r"[^a-z0-9]")
KEY_RE = re.compile(r"^[a-z][a-z0-9_]{1,30}$")


def seed_parameters(conn: sqlite3.Connection) -> None:
    """Create the six built-in quantities if missing. Never touches ones an administrator added or switched off."""
    for key, label, unit, dec, lo, hi, sort, desc in BUILTIN_PARAMETERS:
        conn.execute("INSERT OR IGNORE INTO parameters(key,label,unit,decimals,min_value,max_value,enabled,builtin,sort,description) VALUES(?,?,?,?,?,?,1,1,?,?)",
                     (key, label, unit, dec, lo, hi, sort, desc))
    conn.commit()


def parameters(conn: sqlite3.Connection, enabled_only: bool = True) -> dict[str, dict]:
    q = "SELECT * FROM parameters" + (" WHERE enabled=1" if enabled_only else "") + " ORDER BY sort, key"
    return {r["key"]: dict(r) for r in conn.execute(q)}


def _column_map(conn: sqlite3.Connection) -> dict[str, str]:
    """normalised column name -> parameter key, for registered quantities (keys, labels and the common aliases)."""
    m = dict(ALIASES)
    for p in parameters(conn, enabled_only=False).values():
        m[_NORM.sub("", p["key"])] = p["key"]
        m[_NORM.sub("", p["label"].lower())] = p["key"]
    return m


# ---- one value ----
def value_problem(par: dict, value: float) -> str | None:
    if value != value or value in (float("inf"), float("-inf")):
        return f"{par['label']}: not a number"
    if par["min_value"] is not None and value < par["min_value"]:
        return f"{par['label']}: {value:g} is below the lowest believable value ({par['min_value']:g} {par['unit']})"
    if par["max_value"] is not None and value > par["max_value"]:
        return f"{par['label']}: {value:g} is above the highest believable value ({par['max_value']:g} {par['unit']})"
    return None


def parse_ts(text: str, s: Settings) -> datetime | None:
    """ISO 8601 text -> aware UTC time. A time without an offset is read as building local time. None if unreadable."""
    t = (text or "").strip().replace("Z", "+00:00")
    if not t:
        return None
    try:
        dt = datetime.fromisoformat(t)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=s.tz)
    return dt.astimezone(timezone.utc)


def expected_kw(voltage: float, current: float, pf: float, phases: int) -> float:
    """What the power SHOULD be from the other three readings: sqrt(3) x V x I x PF for three-phase, V x I x PF for single-phase."""
    return (SQRT3 if phases == 3 else 1.0) * voltage * current * pf / 1000.0


# ---- the receipt ----
@dataclass
class Report:
    accepted: int = 0
    rejected: int = 0
    problems: dict[str, int] = field(default_factory=dict)
    examples: dict[str, str] = field(default_factory=dict)
    sources: set = field(default_factory=set)
    first_ts: str | None = None
    last_ts: str | None = None

    def reject(self, kind: str, example: str, n: int = 1) -> None:
        self.rejected += n
        self.problems[kind] = self.problems.get(kind, 0) + n
        self.examples.setdefault(kind, example)

    @property
    def ok(self) -> bool:
        return self.accepted > 0


def known_sources(conn: sqlite3.Connection) -> set[str]:
    return ({r[0] for r in conn.execute("SELECT meter_id FROM meters")} | {r[0] for r in conn.execute("SELECT equipment_id FROM equipment")})


def store_rows(conn: sqlite3.Connection, s: Settings, rows: list[tuple[str, str, datetime, float]], table: str = "measurements",
               origin: str = "device") -> Report:
    """rows = (source, param, time, value). Every row is checked; bad ones are counted by reason, never silently fixed."""
    assert table in ("measurements", "live_samples")
    rep = Report()
    pars = parameters(conn)
    known = known_sources(conn)
    out = []
    for source, param, ts, val in rows:
        if source not in known:
            rep.reject("unknown_source", f"{source!r} is not a registered meter or equipment ID")
            continue
        par = pars.get(param)
        if par is None:
            rep.reject("unknown_parameter", f"{param!r} is not a recorded quantity (see Admin > Parameters)")
            continue
        bad = value_problem(par, val)
        if bad:
            rep.reject("out_of_range", f"{source}: {bad}")
            continue
        out.append((source, param, fmt_utc(ts), float(val), origin) if table == "live_samples" else (source, param, fmt_utc(ts), float(val)))
        rep.sources.add(source)
        iso = fmt_utc(ts)
        rep.first_ts = iso if rep.first_ts is None or iso < rep.first_ts else rep.first_ts
        rep.last_ts = iso if rep.last_ts is None or iso > rep.last_ts else rep.last_ts
    rep.accepted = len(out)
    if out:
        if table == "live_samples":
            conn.executemany("INSERT OR REPLACE INTO live_samples(source,param,ts_utc,value,origin) VALUES(?,?,?,?,?)", out)
        else:
            conn.executemany("INSERT OR REPLACE INTO measurements(source,param,ts_utc,value) VALUES(?,?,?,?)", out)
    return rep


# ---- file import (wide or long) ----
@dataclass
class FileReport:
    filename: str
    status: str = "ok"
    fatal: str | None = None
    import_id: int | None = None
    rep: Report = field(default_factory=Report)
    ignored_columns: list[str] = field(default_factory=list)
    rows_total: int = 0

    @property
    def ok(self) -> bool:
        return self.fatal is None


def import_telemetry_csv(conn: sqlite3.Connection, s: Settings, raw: bytes, filename: str, user: str, dry_run: bool = False) -> FileReport:
    fr = FileReport(filename)
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252")
    rows = list(csv.reader(io.StringIO(text)))
    rows = [r for r in rows if any(c.strip() for c in r)]
    if len(rows) < 2:
        fr.fatal, fr.status = "The file has no data rows.", "failed"
        return fr
    head = [_NORM.sub("", h.lower()) for h in rows[0]]
    ts_i = next((i for i, h in enumerate(head) if h in _TS_NAMES), None)
    src_i = next((i for i, h in enumerate(head) if h in _SRC_NAMES), None)
    if ts_i is None or src_i is None:
        fr.fatal, fr.status = "Needs a timestamp column and a source column (meter_id or equipment_id).", "failed"
        return fr
    cmap = _column_map(conn)
    long_form = "parameter" in head and "value" in head
    cols: dict[int, str] = {}
    if not long_form:
        for i, h in enumerate(head):
            if i in (ts_i, src_i) or h in ("unit", "units"):
                continue
            if h in cmap:
                cols[i] = cmap[h]
            else:
                fr.ignored_columns.append(rows[0][i])
        if not cols:
            fr.fatal, fr.status = "No column matches a recorded quantity (voltage, current, power factor, kW ...).", "failed"
            return fr
    items: list[tuple[str, str, datetime, float]] = []
    rep = Report()
    for n, r in enumerate(rows[1:], start=2):
        fr.rows_total += 1
        ts = parse_ts(r[ts_i] if ts_i < len(r) else "", s)
        if ts is None:
            rep.reject("bad_timestamp", f"row {n}: {(r[ts_i] if ts_i < len(r) else '')!r}")
            continue
        src = r[src_i].strip() if src_i < len(r) else ""
        pairs = ([(cmap.get(_NORM.sub("", r[head.index('parameter')].lower()), r[head.index('parameter')].strip()), r[head.index('value')])]
                 if long_form else [(k, r[i]) for i, k in cols.items() if i < len(r)])
        for key, cell in pairs:
            cell = (cell or "").strip()
            if cell == "":
                continue                                    # an empty cell is simply 'not measured', not an error
            try:
                items.append((src, key, ts, float(cell)))
            except ValueError:
                rep.reject("not_a_number", f"row {n}: {cell!r}")
    if dry_run:
        # Check only: run the same tests without writing.
        pars, known = parameters(conn), known_sources(conn)
        for src, key, ts, v in items:
            if src not in known:
                rep.reject("unknown_source", f"{src!r} is not a registered meter or equipment ID")
            elif key not in pars:
                rep.reject("unknown_parameter", f"{key!r} is not a recorded quantity")
            elif (b := value_problem(pars[key], v)):
                rep.reject("out_of_range", f"{src}: {b}")
            else:
                rep.accepted += 1
        fr.rep = rep
    else:
        stored = store_rows(conn, s, items, "measurements")
        stored.rejected += rep.rejected
        for k, v in rep.problems.items():
            stored.problems[k] = stored.problems.get(k, 0) + v
        for k, v in rep.examples.items():
            stored.examples.setdefault(k, v)
        fr.rep = stored
        sha = hashlib.sha256(raw).hexdigest()
        cur = conn.execute("INSERT INTO imports(filename,sha256,size_bytes,uploaded_by,uploaded_at,rows_total,rows_loaded,rows_rejected,issues_count,first_day,last_day,status,kind) "
                           "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'telemetry')",
                           (filename, sha, len(raw), user, now_iso(), fr.rows_total, stored.accepted, stored.rejected, len(stored.problems),
                            local_day(parse_utc(stored.first_ts), s.tz) if stored.first_ts else None,
                            local_day(parse_utc(stored.last_ts), s.tz) if stored.last_ts else None,
                            "warnings" if stored.rejected else "ok"))
        fr.import_id = cur.lastrowid
        conn.commit()
    fr.status = "ok" if fr.rep.rejected == 0 and not fr.ignored_columns else "warnings"
    if fr.rep.accepted == 0:
        fr.status, fr.fatal = "failed", "No measurement could be stored."
    return fr


# ---- live feed (JSON) ----
MAX_BATCH = 5000


def ingest_live(conn: sqlite3.Connection, s: Settings, payload, origin: str = "device", now: datetime | None = None) -> Report:
    """payload: one object or a list of {source, ts (optional: now), values: {param: number}}."""
    now = now or datetime.now(timezone.utc)
    items = payload if isinstance(payload, list) else [payload]
    rep0 = Report()
    if len(items) > MAX_BATCH:
        rep0.reject("batch_too_large", f"{len(items)} items; send at most {MAX_BATCH} per request")
        return rep0
    rows: list[tuple[str, str, datetime, float]] = []
    cm = _column_map(conn)
    for n, it in enumerate(items):
        if not isinstance(it, dict) or not isinstance(it.get("source"), str) or not isinstance(it.get("values"), dict):
            rep0.reject("bad_item", f"item {n}: needs 'source' (text) and 'values' (object)")
            continue
        ts = parse_ts(str(it["ts"]), s) if it.get("ts") else now
        if ts is None:
            rep0.reject("bad_timestamp", f"item {n}: {it.get('ts')!r}")
            continue
        if ts > now + timedelta(minutes=5):
            rep0.reject("future_timestamp", f"item {n}: {it.get('ts')!r} is in the future")
            continue
        for k, v in it["values"].items():
            key = cm.get(_NORM.sub("", str(k).lower()), str(k))
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                rep0.reject("not_a_number", f"item {n}: {k}={v!r}")
                continue
            rows.append((it["source"].strip(), key, ts, float(v)))
    rep = store_rows(conn, s, rows, "live_samples", origin)
    rep.rejected += rep0.rejected
    for k, v in rep0.problems.items():
        rep.problems[k] = rep.problems.get(k, 0) + v
    for k, v in rep0.examples.items():
        rep.examples.setdefault(k, v)
    conn.commit()
    return rep


# ---- from raw samples to stored intervals ----
def rollup_live(conn: sqlite3.Connection, s: Settings, now: datetime | None = None) -> dict:
    """Average every COMPLETE reading interval of raw samples; keep the averages; delete old raw samples.

    An interval counts only if at least live.min_samples_pct of its expected samples arrived. Meters' kW also becomes a reading
    (kWh = mean kW x interval hours), but never over a reading that already exists from a file.
    """
    now = now or datetime.now(timezone.utc)
    iv = s.interval_seconds
    boundary = int(now.timestamp()) // iv * iv
    start_row = conn.execute("SELECT value FROM meta WHERE key='live_rolled_until'").fetchone()
    lo_ts = int(start_row["value"]) if start_row else 0
    if lo_ts == 0:
        first = conn.execute("SELECT MIN(ts_utc) m FROM live_samples").fetchone()["m"]
        if first is None:
            return {"intervals": 0, "readings": 0, "days": []}
        lo_ts = int(parse_utc(first).timestamp()) // iv * iv
    expected = max(1, iv // int(s["live.sample_seconds"]))
    need = max(1, math.ceil(expected * float(s["live.min_samples_pct"]) / 100.0))
    meters = {r["meter_id"] for r in conn.execute("SELECT meter_id FROM meters")}
    lo_iso = fmt_utc(datetime.fromtimestamp(lo_ts, timezone.utc))
    hi_iso = fmt_utc(datetime.fromtimestamp(boundary, timezone.utc))
    agg = conn.execute("""SELECT source, param, (CAST(strftime('%s', ts_utc) AS INTEGER) / ?) * ? AS b, AVG(value) v, COUNT(*) n
                          FROM live_samples WHERE ts_utc >= ? AND ts_utc < ? GROUP BY source, param, b""", (iv, iv, lo_iso, hi_iso)).fetchall()
    n_meas, n_read, days = 0, 0, set()
    for r in agg:
        if r["n"] < need:
            continue
        start = datetime.fromtimestamp(r["b"], timezone.utc)
        conn.execute("INSERT OR REPLACE INTO measurements(source,param,ts_utc,value) VALUES(?,?,?,?)", (r["source"], r["param"], fmt_utc(start), r["v"]))
        n_meas += 1
        if r["param"] == "kw" and r["source"] in meters and s["live.rollup"]:
            day = local_day(start, s.tz)
            cur = conn.execute("INSERT OR IGNORE INTO readings(meter_id,ts_utc,day,kwh,kw,import_id) VALUES(?,?,?,?,?,NULL)",
                               (r["source"], fmt_utc(start), day, r["v"] * iv / 3600.0, r["v"]))
            if cur.rowcount:
                n_read += 1
                days.add(day)
    conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('live_rolled_until',?)", (str(boundary),))
    cutoff = fmt_utc(now - timedelta(hours=int(s["live.retention_hours"])))
    conn.execute("DELETE FROM live_samples WHERE ts_utc < ?", (cutoff,))
    conn.commit()
    return {"intervals": n_meas, "readings": n_read, "days": sorted(days)}


def finished_days(days: list[str], s: Settings, now: datetime | None = None) -> list[str]:
    """Only days that are over (local time) should be analysed; today's partial day would look like a data-quality problem."""
    today = local_day(now or datetime.now(timezone.utc), s.tz)
    return [d for d in days if d < today]


# ---- reading values back ----
def latest_values(conn: sqlite3.Connection, source: str, max_age_s: int | None = None, now: datetime | None = None) -> dict[str, dict]:
    """Newest value of each quantity for a source: live samples first, then stored measurements."""
    out: dict[str, dict] = {}
    for tbl in ("live_samples", "measurements"):
        for r in conn.execute(f"""SELECT param, value, ts_utc FROM {tbl} t WHERE source=? AND ts_utc=(SELECT MAX(ts_utc) FROM {tbl} WHERE source=t.source AND param=t.param)""", (source,)):
            if r["param"] not in out or r["ts_utc"] > out[r["param"]]["ts_utc"]:
                out[r["param"]] = {"value": r["value"], "ts_utc": r["ts_utc"], "live": tbl == "live_samples"}
    if max_age_s is not None:
        limit = fmt_utc((now or datetime.now(timezone.utc)) - timedelta(seconds=max_age_s))
        out = {k: v for k, v in out.items() if v["ts_utc"] >= limit}
    return out


def chart_end(conn: sqlite3.Connection, source: str) -> datetime | None:
    """Where a history chart should end: the newest STORED measurement (file or interval average), else the newest live sample.
    Using stored data first keeps a chart full when only a few live samples have arrived since the last file."""
    for tbl in ("measurements", "live_samples"):
        r = conn.execute(f"SELECT MAX(ts_utc) m FROM {tbl} WHERE source=?", (source,)).fetchone()
        if r and r["m"]:
            return parse_utc(r["m"])
    return None


def series(conn: sqlite3.Connection, source: str, param: str, lo: datetime, hi: datetime) -> list[tuple[datetime, float]]:
    """Stored interval values plus raw live samples between two instants, oldest first (a live sample wins over an average at the same time)."""
    d: dict[str, float] = {}
    for tbl in ("measurements", "live_samples"):
        for r in conn.execute(f"SELECT ts_utc, value FROM {tbl} WHERE source=? AND param=? AND ts_utc>=? AND ts_utc<? ORDER BY ts_utc", (source, param, fmt_utc(lo), fmt_utc(hi))):
            d[r["ts_utc"]] = r["value"]
    return [(parse_utc(k), d[k]) for k in sorted(d)]


def building_live(conn: sqlite3.Connection, s: Settings, now: datetime | None = None, max_age_s: int = 300) -> dict | None:
    """The building's power right now: the sum of the newest kW of every counted meter, if enough meters sent one recently."""
    now = now or datetime.now(timezone.utc)
    limit = fmt_utc(now - timedelta(seconds=max_age_s))
    rows = conn.execute("""SELECT l.source, l.value, l.ts_utc, l.origin FROM live_samples l JOIN meters m ON m.meter_id=l.source
                           WHERE l.param='kw' AND m.include_in_total=1 AND l.ts_utc>=? AND l.ts_utc=(SELECT MAX(ts_utc) FROM live_samples WHERE source=l.source AND param='kw')""", (limit,)).fetchall()
    if not rows:
        return None
    total = conn.execute("SELECT COUNT(*) c FROM meters WHERE include_in_total=1").fetchone()["c"]
    return {"kw": round(sum(r["value"] for r in rows), 1), "reporting": len(rows), "meters": total, "as_of": max(r["ts_utc"] for r in rows),
            "simulated": any(r["origin"] == "simulator" for r in rows)}


# ---- device keys ----
def make_token(conn: sqlite3.Connection, name: str, user: str) -> str:
    import secrets
    tok = "ea_" + secrets.token_urlsafe(30)
    conn.execute("INSERT INTO api_tokens(name,token_hash,prefix,created_by,created_at) VALUES(?,?,?,?,?)",
                 (name.strip()[:60] or "device", hashlib.sha256(tok.encode()).hexdigest(), tok[:9], user, now_iso()))
    conn.commit()
    return tok


def check_token(conn: sqlite3.Connection, tok: str) -> sqlite3.Row | None:
    h = hashlib.sha256((tok or "").encode()).hexdigest()
    row = conn.execute("SELECT * FROM api_tokens WHERE token_hash=? AND active=1", (h,)).fetchone()
    if row:
        conn.execute("UPDATE api_tokens SET last_used=? WHERE id=?", (now_iso(), row["id"]))
        conn.commit()
    return row
