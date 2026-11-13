"""Small builders so each test states its data in one or two lines."""
# WHAT THIS FILE IS: a box of small builders so each test can describe its data in one or two lines, like
# 'a building drawing a steady 100 kW all day'. Tests built from tiny, made-up days are the 'known 1 kg weight
# on the kitchen scales': the right answer can be worked out on paper before the code runs.
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from conftest import ROOT, make_project
from energyaudit.analysis import analyse_all
from energyaudit.db import Ctx
from energyaudit.ingest import import_csv
from energyaudit.settings import load_settings


# Load the project's real settings.toml, optionally with a few values replaced for one test.
def default_settings(**over):
    s = load_settings(ROOT / "config" / "examples" / "science_building.toml")
    return s.replace(over) if over else s


# Wrap rows of text into the bytes of a CSV file, exactly as an uploaded file would arrive.
def csv_bytes(rows, header="timestamp,meter_id,value,unit"):
    return (header + "\n" + "\n".join(rows) + "\n").encode()


# Make one day of CSV rows for one meter. fn(slot) gives the value for each 15-minute slot (0..95), and returning
# None leaves that slot out, which is how tests create a gap in the data. Example: lambda i: 100 = steady 100 kW.
def day_rows(meter, day, fn, unit="kW", step=15, utc=False, start=None):
    """Rows for one UTC day; ``fn(slot_index) -> value`` (None skips the slot)."""
    d = date.fromisoformat(day) if isinstance(day, str) else day
    t0 = start or datetime(d.year, d.month, d.day, tzinfo=timezone.utc)
    out = []
    for i in range(24 * 60 // step):
        v = fn(i)
        if v is None:
            continue
        ts = t0 + timedelta(minutes=i * step)
        out.append(f"{ts:%Y-%m-%dT%H:%M:%SZ},{meter},{v},{unit}")
    return out


# The whole pipeline in one call: make a fresh temporary project, import the rows (validate + store), analyse every
# day, and hand back (context, database connection, settings). 'patch' tweaks settings.toml; 'meters_toml' adds meter
# descriptions.
def build_db(tmp_path, rows, patch=None, meters_toml=None, **over):
    """Fresh database from CSV rows; returns (ctx, conn, settings)."""
    cfg = make_project(tmp_path, patch)
    if meters_toml:
        cfg.write_text(cfg.read_text() + meters_toml)
    ctx = Ctx.load(cfg)
    conn = ctx.connect()
    s = ctx.settings(conn)
    if over:
        s = s.replace(over)
    rep = import_csv(conn, s, csv_bytes(rows), "t.csv", "test")
    assert rep.ok, rep.fatal
    analyse_all(conn, s)
    return ctx, conn, s


# Fetch one day's computed figures (daily_metrics row) for a meter, or for the whole building by default.
def metrics(conn, day, scope="__BUILDING__"):
    r = conn.execute("SELECT * FROM daily_metrics WHERE day=? AND scope=?", (day, scope)).fetchone()
    return dict(r) if r else None


# Which anomaly rules fired on a day, as a set of (rule, severity) pairs, so a test can say exactly what it expects.
def rules(conn, day, scope=None):
    q, a = "SELECT rule, severity, scope FROM anomalies WHERE day=?", [day]
    if scope:
        q += " AND scope=?"
        a.append(scope)
    return {(r["rule"], r["severity"]) for r in conn.execute(q, a)}
