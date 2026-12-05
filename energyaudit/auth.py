"""Users, roles and permissions.

The permission *names* are fixed in code (``PERMISSIONS``).  Which role holds which permission is
data, stored in the database and editable by an administrator in Admin > Roles & permissions.
The built-in ``admin`` role is locked: it always holds every permission, so an administrator can
never lock themselves out.
"""
# WHERE THIS FITS: the DOORMAN of the dining room. It answers three questions: who are you (passwords),
# what may you do (roles and permissions), and have you been trying too many wrong passwords (lock-out).
# THE KEYRING IDEA: a PERMISSION is one key (e.g. 'data.upload'). A ROLE is a keyring holding several keys. Every
# user has one role. The key names are fixed here in code; which role holds which key is stored in the database,
# so an administrator can re-cut the keyrings without touching code.
from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone

from .db import audit, now_iso
from .settings import Settings

# key -> (group, label, description)
# Every key that exists: name -> (group on the admin page, label, plain-English description).
# The code asks 'can this user do X?' using these names (e.g. can('anomalies.acknowledge') in a template).
PERMISSIONS: dict[str, tuple[str, str, str]] = {
    "dashboard.view":      ("Reports", "View daily report", "See the daily report, trends and history."),
    "summaries.view":      ("Reports", "Read AI summaries", "See the plain-English summary on each daily report."),
    "summaries.details":   ("Reports", "See verification details", "See which figures were checked and how the summary was produced."),
    "summaries.generate":  ("Reports", "Generate summaries", "Create or regenerate a day's summary (uses the AI provider)."),
    "anomalies.view":      ("Anomalies", "View anomalies", "See flagged anomalies."),
    "anomalies.acknowledge": ("Anomalies", "Acknowledge anomalies", "Mark an anomaly as reviewed, with a note."),
    "export.csv":          ("Export", "Download CSV", "Export daily figures and anomalies."),
    "data.view":           ("Data", "View imports and data quality", "See upload history, validation results and gaps."),
    "data.upload":         ("Data", "Upload meter files", "Upload smart-meter CSV files."),
    "meters.view":         ("Data", "View meters", "See the meter list."),
    "meters.edit":         ("Data", "Edit meters", "Rename meters, change their KPLC account, meter number and location, and choose which count towards the building total."),
    "meters.add":          ("Data", "Add meters", "Register a new meter (with its KPLC account), one at a time or from a CSV list."),
    "meters.remove":       ("Data", "Remove meters", "Delete a meter and everything stored for it: readings, bills and flags. Cannot be undone."),
    "bills.view":          ("Data", "View KPLC bills", "See the Bills page: each meter's monthly KPLC bill, its cost, and bills that look wrong."),
    "bills.upload":        ("Data", "Upload KPLC bills", "Upload KPLC bill files. They are checked, stored and added to the consolidated CSV."),
    "faults.view":         ("Meter health", "View faulty-meter checks", "See which meters look faulty and the evidence."),
    "faults.manage":       ("Meter health", "Manage meter faults", "Re-run the checks, acknowledge a fault with a note and mark a meter as under maintenance."),
    "equipment.view":      ("Equipment", "View equipment", "See the itemised equipment and how much power each item uses."),
    "equipment.edit":      ("Equipment", "Edit equipment", "Add, change, import and remove equipment items."),
    "analytics.view":      ("Equipment", "View analytics and advice", "See the biggest consumers, when they use power and the recommendations."),
    "reports.view":        ("Reports", "View weekly and monthly reports", "Open and download weekly and monthly reports."),
    "live.view":           ("Live", "View live readings", "See live voltage, current, power factor and power."),
    "admin.live":          ("Administration", "Manage live feed and parameters", "Create device keys for the live feed and choose which electrical quantities are recorded."),
    "admin.settings":      ("Administration", "Change settings", "Edit thresholds and options in Admin > Settings."),
    "admin.users":         ("Administration", "Manage users", "Create, disable and reset users."),
    "admin.roles":         ("Administration", "Manage roles", "Edit what each role can do."),
    "admin.audit":         ("Administration", "View audit log", "See who did what and when."),
    "admin.system":        ("Administration", "System tools", "Re-run analysis, view system status, read the maintenance guide."),
}
# The full list of key names, used to give the administrator everything.
ALL = list(PERMISSIONS)

# The three keyrings created on first start: admin (everything, locked so it can never lose a key),
# analyst (day-to-day work: upload, review flags, write summaries) and viewer (read-only).
DEFAULT_ROLES: dict[str, dict] = {
    "admin": {"label": "Administrator", "description": "Full control, including users, roles and settings.", "locked": 1, "perms": ALL},
    "analyst": {"label": "Facilities analyst", "description": "Uploads data, reviews and acknowledges anomalies, generates summaries.",
                "locked": 0, "perms": ["dashboard.view", "summaries.view", "summaries.details", "summaries.generate", "anomalies.view",
                                       "anomalies.acknowledge", "export.csv", "data.view", "data.upload", "meters.view", "meters.edit", "meters.add",
                                       "bills.view", "bills.upload", "faults.view", "faults.manage", "equipment.view", "equipment.edit",
                                       "analytics.view", "reports.view", "live.view"]},
    "viewer": {"label": "Viewer", "description": "Read-only: daily reports, summaries and anomalies.", "locked": 0,
               "perms": ["dashboard.view", "summaries.view", "anomalies.view", "export.csv", "faults.view", "equipment.view", "analytics.view",
                                                                                                                  "reports.view", "live.view"]},
}


# Create the built-in roles if they are missing. reset=True restores their default keys. The admin role is always
# re-set to hold everything, so an administrator can never lock themselves out.
def seed_roles(conn: sqlite3.Connection, reset: bool = False) -> None:
    """Create the built-in roles if absent.  ``reset=True`` restores their default permissions."""
    with conn:
        for name, r in DEFAULT_ROLES.items():
            exists = conn.execute("SELECT 1 FROM roles WHERE name=?", (name,)).fetchone()
            if not exists:
                conn.execute("INSERT INTO roles(name,label,description,builtin,locked) VALUES(?,?,?,1,?)",
                             (name, r["label"], r["description"], r["locked"]))
            if not exists or reset or r["locked"]:
                conn.execute("DELETE FROM role_permissions WHERE role=?", (name,))
                conn.executemany("INSERT INTO role_permissions(role,permission) VALUES(?,?)", [(name, p) for p in r["perms"]])


# When a database made by an older version is upgraded, the NEW keys are handed to the built-in roles that hold them by default,
# so the analyst does not silently lose the new pages. Existing choices the administrator made are left alone: only keys the
# role has never had are added (and only if the role's default includes them).
def grant_new_defaults(conn: sqlite3.Connection, new_keys: list[str]) -> None:
    with conn:
        for name, r in DEFAULT_ROLES.items():
            if conn.execute("SELECT 1 FROM roles WHERE name=?", (name,)).fetchone():
                conn.executemany("INSERT OR IGNORE INTO role_permissions(role,permission) VALUES(?,?)", [(name, k) for k in new_keys if k in r["perms"]])


# Which keys does this role hold right now? (Intersected with ALL so an old, removed permission name is ignored.)
def role_perms(conn: sqlite3.Connection, role: str) -> set[str]:
    perms = {r["permission"] for r in conn.execute("SELECT permission FROM role_permissions WHERE role=?", (role,))}
    return perms & set(ALL)


# --------------------------------------------------------------------------- passwords
# ---- Passwords ----
# Passwords are NEVER stored. We store a one-way 'scramble' made with scrypt: deliberately slow and memory-hungry,
# so guessing millions of passwords is expensive for an attacker. These three numbers are its cost settings.
_N, _R, _P = 2 ** 14, 8, 1


# Scramble a password with a fresh random 'salt' (so two users with the same password get different scrambles).
# The stored text records the settings and salt so the check can repeat the same recipe later.
def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    return f"scrypt${_N}${_R}${_P}${salt.hex()}${h.hex()}"


# Scramble the typed password the same way and compare. compare_digest takes the same time however many
# characters match, so an attacker cannot learn the answer from response timing.
def check_password(pw: str, stored: str) -> bool:
    try:
        _, n, r, p, salt, h = stored.split("$")
        calc = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p), dklen=32)
        return hmac.compare_digest(calc.hex(), h)
    except (ValueError, TypeError):
        return False


# House rules for new passwords: minimum length (a setting), must not contain the username, and not an
# obviously easy one. Returns a list of reasons, empty if the password is fine.
def password_problems(pw: str, s: Settings, username: str = "") -> list[str]:
    out = []
    n = s["web.min_password_length"]
    if len(pw) < n:
        out.append(f"Use at least {n} characters.")
    if username and username.lower() in pw.lower():
        out.append("The password must not contain the username.")
    if pw.lower() in {"password", "password123", "admin", "letmein", "qwerty"} or len(set(pw)) < 5:
        out.append("That password is too easy to guess.")
    return out


# Make a random password for demo or reset use. The alphabet leaves out look-alike characters (0/O, 1/l/I).
def generate_password() -> str:
    alphabet = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alphabet) for _ in range(16))


# --------------------------------------------------------------------------- users
# ---- Users ----
# Add a user. The username is lower-cased so 'Admin' and 'admin' are the same person. must_change=True forces a
# new password at first sign-in.
def create_user(conn: sqlite3.Connection, username: str, display: str, password: str, role: str,
                must_change: bool = True) -> int:
    username = username.strip().lower()
    cur = conn.execute("INSERT INTO users(username,display_name,password_hash,role,must_change,created_at) VALUES(?,?,?,?,?,?)",
                       (username, display.strip() or username, hash_password(password), role, int(must_change), now_iso()))
    conn.commit()
    return cur.lastrowid


# Check a sign-in attempt. Returns (user, None) on success or (None, message) on failure.
# Safeguards: the same vague message for 'unknown user' and 'wrong password' (so attackers cannot discover which
# usernames exist); a dummy password-scramble for unknown names to keep timing similar; lock-out for a few
# minutes after too many failures; disabled accounts are refused; and EVERY outcome is written to the audit log.
def authenticate(conn: sqlite3.Connection, s: Settings, username: str, password: str, ip: str | None = None):
    """Return (user_row, error).  Counts failures and locks the account after too many."""
    u = conn.execute("SELECT * FROM users WHERE username=?", (username.strip().lower(),)).fetchone()
    if u is None:
        hash_password("x")          # keep timing similar for unknown names
        audit(conn, username[:60] or "-", "login_failed", detail="unknown user", ip=ip)
        conn.commit()
        return None, "Incorrect username or password."
    now = datetime.now(timezone.utc)
    if u["locked_until"] and datetime.strptime(u["locked_until"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc) > now:
        audit(conn, u["username"], "login_blocked", detail="account locked", ip=ip)
        conn.commit()
        return None, "This account is temporarily locked after repeated failed sign-ins. Try again later or ask an administrator."
    if not u["active"]:
        audit(conn, u["username"], "login_blocked", detail="account disabled", ip=ip)
        conn.commit()
        return None, "This account is disabled. Ask an administrator."
    if not check_password(password, u["password_hash"]):
        n = u["failed_count"] + 1
        locked = None
        if n >= s["web.lockout_attempts"]:
            locked = (now + timedelta(minutes=s["web.lockout_minutes"])).strftime("%Y-%m-%dT%H:%M:%SZ")
            n = 0
        conn.execute("UPDATE users SET failed_count=?, locked_until=? WHERE id=?", (n, locked, u["id"]))
        audit(conn, u["username"], "login_failed", detail="bad password" + ("; account locked" if locked else ""), ip=ip)
        conn.commit()
        return None, "Incorrect username or password."
    conn.execute("UPDATE users SET failed_count=0, locked_until=NULL, last_login=? WHERE id=?", (now_iso(), u["id"]))
    audit(conn, u["username"], "login", ip=ip)
    conn.commit()
    return u, None


# How many active administrators exist (optionally excluding one). Used to refuse disabling or demoting the
# last administrator, so the system can never be left with nobody in charge.
def active_admin_count(conn: sqlite3.Connection, excluding: int | None = None) -> int:
    q = "SELECT COUNT(*) c FROM users WHERE role='admin' AND active=1" + (" AND id!=?" if excluding else "")
    return conn.execute(q, (excluding,) if excluding else ()).fetchone()["c"]
