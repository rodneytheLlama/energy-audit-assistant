"""The meter register: add and remove meters from the web app (or the command line)."""
# WHERE THIS FITS: the building's meter list lives in the 'meters' table. Until now a meter only appeared when a file mentioned
# it. This module lets staff register a meter on purpose (with its KPLC account number) and remove one that has been
# decommissioned, without touching the database by hand.
# TWO RULES: (1) one KPLC account belongs to exactly one meter, so a bill can always be matched to its meter; (2) removing a
# meter is destructive (its readings, bills and flags go with it), so the web page shows the size of the loss first and asks.
from __future__ import annotations

import csv
import io
import re
import sqlite3
from dataclasses import dataclass

from .bills import account_key, export_consolidated
from .db import now_iso
from .settings import Settings

# What a meter ID, an account number and a meter number may look like. Kept strict so they are safe in URLs, file names
# and CSV cells, and so a typo is caught at once.
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")
ACCOUNT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{2,19}$")
METER_NO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{2,29}$")


# Check the fields of a new or edited meter and return a list of plain-English problems (empty = fine).
# 'current_id' is the meter being edited, so it does not clash with itself.
def problems(conn: sqlite3.Connection, meter_id: str, label: str, account: str, meter_no: str, current_id: str | None = None) -> list[str]:
    out: list[str] = []
    if not ID_RE.match(meter_id or ""):
        out.append("The meter ID may use letters, digits, dot, dash and underscore (up to 40 characters), and must start with a letter or digit.")
    elif current_id is None and conn.execute("SELECT 1 FROM meters WHERE meter_id=?", (meter_id,)).fetchone():
        out.append(f"A meter with the ID “{meter_id}” already exists.")
    if not label.strip():
        out.append("Give the meter a name people will recognise, such as “6th floor - Faculty offices”.")
    if account and not ACCOUNT_RE.match(account):
        out.append("The KPLC account number may use letters, digits and dashes (3 to 20 characters).")
    if meter_no and not METER_NO_RE.match(meter_no):
        out.append("The meter number may use letters, digits and dashes (3 to 30 characters).")
    if account:
        clash = [r for r in conn.execute("SELECT meter_id, kplc_account FROM meters WHERE kplc_account IS NOT NULL AND kplc_account!=''")
                 if account_key(r["kplc_account"]) == account_key(account) and r["meter_id"] != current_id]
        if clash:
            out.append(f"KPLC account {account} already belongs to meter {clash[0]['meter_id']}. Each meter has its own account.")
    return out


# Register a new meter. Returns the list of problems; if it is empty the meter was created.
def add_meter(conn: sqlite3.Connection, settings: Settings, meter_id: str, label: str, account: str = "", meter_no: str = "",
              location: str = "", include: bool = True) -> list[str]:
    meter_id, label, account, meter_no, location = meter_id.strip(), label.strip()[:80], account.strip(), meter_no.strip(), location.strip()[:80]
    errs = problems(conn, meter_id, label, account, meter_no)
    if errs:
        return errs
    with conn:
        conn.execute("INSERT INTO meters(meter_id,label,include_in_total,created_at,kplc_account,meter_no,location) VALUES(?,?,?,?,?,?,?)",
                     (meter_id, label, int(include), now_iso(), account or None, meter_no or None, location or None))
    return []


# How much would be lost if this meter were removed? Shown on the confirmation page so nobody is surprised.
@dataclass
class Footprint:
    readings: int
    bills: int
    flags: int
    days: list[str]
    first_day: str | None
    last_day: str | None


def footprint(conn: sqlite3.Connection, meter_id: str) -> Footprint:
    n = conn.execute("SELECT COUNT(*) c, MIN(day) a, MAX(day) b FROM readings WHERE meter_id=?", (meter_id,)).fetchone()
    return Footprint(
        readings=n["c"], first_day=n["a"], last_day=n["b"],
        bills=conn.execute("SELECT COUNT(*) c FROM bills WHERE meter_id=?", (meter_id,)).fetchone()["c"],
        flags=conn.execute("SELECT COUNT(*) c FROM anomalies WHERE scope=?", (meter_id,)).fetchone()["c"],
        days=[r["day"] for r in conn.execute("SELECT DISTINCT day FROM readings WHERE meter_id=? ORDER BY day", (meter_id,))])


# Remove a meter and everything stored for it. Returns the days whose building totals must be re-measured (the caller
# runs the analysis, because that is the slow part and may need the user's settings). Order matters: the readings table has
# a foreign key to meters with no cascade, so readings go first. Bills cascade by themselves.
def remove_meter(conn: sqlite3.Connection, settings: Settings, meter_id: str) -> list[str]:
    fp = footprint(conn, meter_id)
    with conn:
        conn.execute("DELETE FROM readings WHERE meter_id=?", (meter_id,))
        conn.execute("DELETE FROM daily_metrics WHERE scope=?", (meter_id,))
        conn.execute("DELETE FROM anomalies WHERE scope=?", (meter_id,))
        conn.execute("DELETE FROM data_gaps WHERE meter_id=?", (meter_id,))
        conn.execute("DELETE FROM bills WHERE meter_id=?", (meter_id,))
        conn.execute("DELETE FROM meters WHERE meter_id=?", (meter_id,))
    try:
        export_consolidated(conn, settings)                    # the CSV on disk must not keep bills of a meter that is gone
    except OSError:
        pass
    return fp.days


# ---- Bulk add: a meter list as CSV ----
# With ~100 meters nobody wants to type them one by one. The file needs the columns meter_id and label; kplc_account,
# meter_no, location and include_in_total are optional. Every row is checked like a single add. Rows that fail are reported
# with their line number and the others are still added (a bad row never blocks a good one).
_LIST_HEADINGS = {"meterid": "meter_id", "id": "meter_id", "meter": "meter_id", "label": "label", "name": "label", "meterlabel": "label",
                  "kplcaccount": "kplc_account", "account": "kplc_account", "accountno": "kplc_account", "accountnumber": "kplc_account",
                  "meterno": "meter_no", "meternumber": "meter_no", "location": "location", "includeintotal": "include_in_total", "include": "include_in_total"}


def import_meter_list(conn: sqlite3.Connection, settings: Settings, data: bytes) -> tuple[int, list[str]]:
    """Add every valid meter in a CSV. Returns (how many were added, plain-English problems)."""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1252")
    rows = list(csv.reader(io.StringIO(text)))
    rows = [r for r in rows if any(c.strip() for c in r)]
    if not rows:
        return 0, ["The file is empty."]
    cols = {}
    for i, h in enumerate(rows[0]):
        f = _LIST_HEADINGS.get(re.sub(r"[^a-z0-9]", "", h.lower()))
        if f and f not in cols:
            cols[f] = i
    if "meter_id" not in cols or "label" not in cols:
        return 0, ["The file needs a header row with at least the columns meter_id and label."]
    added, errs = 0, []
    for n, r in enumerate(rows[1:], start=2):
        def g(k: str) -> str:
            return r[cols[k]].strip() if k in cols and cols[k] < len(r) else ""
        inc = g("include_in_total").lower() not in {"no", "n", "false", "0"}
        e = add_meter(conn, settings, g("meter_id"), g("label"), g("kplc_account"), g("meter_no"), g("location"), inc)
        if e:
            errs.append(f"Row {n} ({g('meter_id') or 'no ID'}): {e[0]}")
        else:
            added += 1
    return added, errs
