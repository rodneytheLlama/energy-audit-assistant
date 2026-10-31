"""Small builders so each test states its data in one or two lines."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from conftest import ROOT, make_project
from energyaudit.analysis import analyse_all
from energyaudit.db import Ctx
from energyaudit.ingest import import_csv
from energyaudit.settings import load_settings


def default_settings(**over):
    s = load_settings(ROOT / "config" / "settings.toml")
    return s.replace(over) if over else s


def csv_bytes(rows, header="timestamp,meter_id,value,unit"):
    return (header + "\n" + "\n".join(rows) + "\n").encode()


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


def metrics(conn, day, scope="__BUILDING__"):
    r = conn.execute("SELECT * FROM daily_metrics WHERE day=? AND scope=?", (day, scope)).fetchone()
    return dict(r) if r else None


def rules(conn, day, scope=None):
    q, a = "SELECT rule, severity, scope FROM anomalies WHERE day=?", [day]
    if scope:
        q += " AND scope=?"
        a.append(scope)
    return {(r["rule"], r["severity"]) for r in conn.execute(q, a)}
