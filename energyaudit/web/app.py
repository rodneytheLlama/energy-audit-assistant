"""Flask application: role-based web interface.

Every route declares the permission it needs with ``@need(...)``.  Permissions are held by roles and
edited by an administrator in the browser (Admin > Roles & permissions).
"""
# WHERE THIS FITS: the WAITER in the dining room (station 7). A browser sends an order ('show me 10 October');
# a function below receives it, checks the person is allowed, asks the pantry for the facts (reports.py and the
# database), and plates the answer with a template (web/templates/*.html).
# HOW TO READ THIS FILE: everything lives inside create_app(). First comes plumbing that runs on EVERY request (open
# the database, find the logged-in user, check the CSRF ticket, add security headers), then one function per page,
# grouped under banner comments. Each route is decorated with its URL and, usually, @need('permission').
from __future__ import annotations

import json
import re
import secrets
import sqlite3
import tempfile
from datetime import date, datetime, timedelta, timezone
from functools import wraps
from pathlib import Path

from flask import (Flask, Response, abort, flash, g, redirect, render_template, request, send_file, session, url_for)
from markupsafe import Markup

from .. import auth, bills as billing, charts, faults, fmt, meterreg, reports
from ..analysis import BUILDING, analyse_all, analyse_days, days_to_refresh
from ..db import Ctx, audit, now_iso
from ..ingest import import_csv
from ..settings import SECTIONS, SPECS, SPEC_BY_KEY, SettingError, coerce, cross_check
from ..summary.engine import generate_summary
from ..summary.providers import ClaudeProvider, GeminiProvider, make_provider
from . import md, navmap

# Small patterns used to validate text that arrives in the URL or a form, so that odd input is rejected early:
# DAY_RE = a date like 2026-10-10; SLUG_RE = a role name; USER_RE = a username.
ROOT = Path(__file__).resolve().parent.parent.parent
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
SLUG_RE = re.compile(r"^[a-z][a-z0-9_-]{1,30}$")
USER_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,38}$")


# Build the whole website. Called once at start-up (by 'serve') and by the tests. Returns the Flask app object.
def create_app(config: str | Path | None = None, ctx: Ctx | None = None) -> Flask:
    ctx = ctx or Ctx.load(config)
    app = Flask(__name__, static_folder=str(Path(__file__).parent / "static"), template_folder=str(Path(__file__).parent / "templates"))
    app.config["CTX"] = ctx
    base = ctx.base
    inst = ctx.db_path.parent
    inst.mkdir(parents=True, exist_ok=True)
    # The secret key signs the login cookie so it cannot be forged. It is made randomly on first start and kept in
    # instance/secret_key (owner-only permissions where the OS allows). Never share or commit that file.
    key_file = inst / "secret_key"
    if not key_file.exists():
        key_file.write_text(secrets.token_hex(32))
        try:
            key_file.chmod(0o600)
        except OSError:
            pass
    app.secret_key = key_file.read_text().strip()
    # Cookie safety: HttpOnly (scripts cannot read it), SameSite=Lax (not sent on most cross-site requests), Secure when
    # HTTPS is used. The session length comes from settings, and uploads are capped so nobody can flood the server.
    app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_SECURE=bool(base["web.secure_cookies"]),
                      PERMANENT_SESSION_LIFETIME=timedelta(hours=base["web.session_hours"]),
                      MAX_CONTENT_LENGTH=int(base["csv.max_upload_mb"]) * 1024 * 1024 * 6)
    ctx.connect().close()            # create schema + roles on first start

    # ------------------------------------------------------------------ request plumbing
    # Runs BEFORE every request. 1) open a database connection, 2) load settings (file + admin overrides),
    # 3) work out who is logged in and what keys (permissions) they hold, 4) for every POST, check the CSRF ticket:
    # a secret token stored in the session must match the hidden token in the form. That proves the form came from
    # our own page and not from another site tricking the user's browser.
    @app.before_request
    def _open():
        g.conn = ctx.connect()
        g.s = ctx.settings(g.conn)
        g.user, g.perms = None, set()
        uid = session.get("uid")
        if uid:
            u = g.conn.execute("SELECT * FROM users WHERE id=? AND active=1", (uid,)).fetchone()
            if u is not None:
                g.user, g.perms = u, auth.role_perms(g.conn, u["role"])
            else:
                session.clear()
        # Devices cannot hold a browser session, so the device intake is protected by its own key instead of a form ticket.
        if request.method == "POST" and not request.path.startswith("/api/v1/"):
            tok = session.get("csrf")
            sent = request.form.get("_csrf") or request.headers.get("X-CSRF-Token")
            if not tok or not sent or not secrets.compare_digest(tok, sent):
                abort(400, "The form expired. Go back, reload the page and try again.")

    # Runs AFTER every request, even if it failed: close the database connection.
    @app.teardown_request
    def _close(exc):
        conn = g.pop("conn", None)
        if conn is not None:
            conn.close()

    # Adds security headers to every response. The Content-Security-Policy is strict: only our own files may load, and
    # there is NO inline script or style anywhere, which is why styling lives in app.css and scripts in app.js. Pages
    # are marked no-store so private data is not cached by the browser (static files excepted).
    @app.after_request
    def _headers(resp):
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "same-origin"
        resp.headers["Content-Security-Policy"] = ("default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
                                                   "frame-ancestors 'none'; form-action 'self'; base-uri 'none'")
        if request.endpoint != "static":
            resp.headers["Cache-Control"] = "no-store"
        return resp

    # Create (once per session) and return the ticket token that every form includes as a hidden field.
    def csrf_token() -> str:
        if "csrf" not in session:
            session["csrf"] = secrets.token_hex(16)
        return session["csrf"]

    # Variables and helpers made available to EVERY template without passing them in: can('permission'), the current
    # user, settings (S), the number formatter, and the building/organisation names for the page header and footer.
    @app.context_processor
    def _ctx():
        def can(p: str) -> bool:
            return p in g.perms
        nav = navmap.build(request.endpoint, request.view_args or {}, request.args, g.perms, url_for) if g.user else None
        return {"csrf_token": csrf_token, "can": can, "user": g.user, "S": g.s, "fmt": fmt, "navx": nav,
                "brand": g.s["building.name"], "org": g.s["building.organisation"]}

    # Little formatting tools usable inside templates ({{ value|kwh }}): numbers, dates, timestamps converted to the
    # building's local time, and a 'signed' filter that shows +1.8 / -0.8 using a real minus sign.
    app.jinja_env.filters.update({
        "kwh": fmt.kwh, "kw": fmt.kw, "pct": fmt.pct, "num": lambda v, d=1: fmt.num(v, d),
        "longdate": lambda d: fmt.long_date(date.fromisoformat(d) if isinstance(d, str) else d),
        "shortdate": lambda d: (lambda x: f"{x.day} {x.strftime('%b %Y')}")(date.fromisoformat(d) if isinstance(d, str) else d),
        "stamp": lambda ts: (datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).astimezone(g.s.tz).strftime("%d %b %Y, %H:%M")
                             if ts else "never"),
        "fromjson": lambda t: json.loads(t),
        "signed": lambda v, d=1: "" if v is None else f"{'+' if v > 0 else '−' if v < 0 else ''}{abs(v):,.{d}f}",
    })

    # ------------------------------------------------------------------ permission decorator
    # THE KEYRING CHECK. @need('x') above a route means: must be signed in (else go to the login page), must have
    # chosen a new password if forced to, and must hold permission 'x'. A refusal shows a friendly 403 page AND is
    # written to the audit log.
    def need(*perms: str):
        def deco(fn):
            @wraps(fn)
            def wrapper(*a, **k):
                if g.user is None:
                    return redirect(url_for("login", next=request.full_path.rstrip("?")))
                if g.user["must_change"] and request.endpoint not in ("account", "logout"):
                    return redirect(url_for("account"))
                missing = [p for p in perms if p not in g.perms]
                if missing:
                    audit(g.conn, g.user["username"], "access_denied", request.path, ",".join(missing), request.remote_addr)
                    g.conn.commit()
                    labels = ", ".join(auth.PERMISSIONS[p][1] for p in missing)
                    return render_template("error.html", code=403, title="You don't have access to this page",
                                           message=f"This page needs the permission “{labels}”. Ask an administrator if you should have it."), 403
                return fn(*a, **k)
            return wrapper
        return deco

    # Shortcut to write an entry in the audit log (who, what, which thing, from which address).
    def log(action: str, target: str | None = None, detail=None) -> None:
        audit(g.conn, g.user["username"] if g.user else "-", action, target, detail, request.remote_addr)

    # Reject anything that is not a real date like 2026-10-10 before it reaches the database.
    def valid_day(d: str) -> str:
        if not DAY_RE.match(d):
            abort(404)
        try:
            date.fromisoformat(d)
        except ValueError:
            abort(404)
        return d

    # Friendly error pages for bad requests (400), missing pages (404) and too-large uploads (413).
    @app.errorhandler(400)
    def _e400(e):
        return render_template("error.html", code=400, title="That didn't work", message=getattr(e, "description", "Bad request.")), 400

    @app.errorhandler(404)
    def _e404(e):
        return render_template("error.html", code=404, title="Page not found", message="There is nothing at this address."), 404

    @app.errorhandler(413)
    def _e413(e):
        return render_template("error.html", code=413, title="File too large",
                               message=f"Uploads are limited to {g.s['csv.max_upload_mb']} MB per file."), 413

    # ------------------------------------------------------------------ sign in / out / account
    # After login, go back to the page the user wanted, but only if it is a local path. Refusing '//evil.com' style
    # targets prevents 'open redirect' tricks.
    def safe_next(n: str | None) -> str:
        return n if n and n.startswith("/") and not n.startswith("//") else url_for("dashboard")

    # GET: show the sign-in form. POST: check the password via auth.authenticate (which handles lock-out and audit).
    # On success the old session is wiped and a fresh one created, which defeats 'session fixation' attacks.
    @app.route("/login", methods=["GET", "POST"])
    def login():
        if g.user:
            return redirect(url_for("dashboard"))
        err = None
        if request.method == "POST":
            u, err = auth.authenticate(g.conn, g.s, request.form.get("username", ""), request.form.get("password", ""), request.remote_addr)
            if u is not None:
                session.clear()
                session["csrf"] = secrets.token_hex(16)
                session["uid"] = u["id"]
                session.permanent = True
                return redirect(safe_next(request.args.get("next")))
        return render_template("login.html", error=err, next=request.args.get("next", ""))

    # Sign out (POST only, with a CSRF ticket, so a stray link cannot sign people out).
    @app.post("/logout")
    def logout():
        if g.user:
            log("logout")
            g.conn.commit()
        session.clear()
        return redirect(url_for("login"))

    # Change your own password. Needs the current password, a matching confirmation, and must satisfy the house rules.
    # People whose account is flagged 'must_change' are sent here first.
    @app.route("/account", methods=["GET", "POST"])
    def account():
        if g.user is None:
            return redirect(url_for("login"))
        errs: list[str] = []
        if request.method == "POST":
            cur, new, conf = request.form.get("current", ""), request.form.get("new", ""), request.form.get("confirm", "")
            if not auth.check_password(cur, g.user["password_hash"]):
                errs.append("The current password is not correct.")
            if new != conf:
                errs.append("The new passwords do not match.")
            errs += auth.password_problems(new, g.s, g.user["username"])
            if new == cur:
                errs.append("Choose a password you haven't used here before.")
            if not errs:
                g.conn.execute("UPDATE users SET password_hash=?, must_change=0 WHERE id=?", (auth.hash_password(new), g.user["id"]))
                log("password_changed")
                g.conn.commit()
                flash("Password changed.", "ok")
                return redirect(url_for("dashboard"))
        return render_template("account.html", errors=errs, forced=bool(g.user["must_change"]),
                               role=g.conn.execute("SELECT label FROM roles WHERE name=?", (g.user["role"],)).fetchone()["label"])

    # ------------------------------------------------------------------ daily report
    # Shared by '/' and '/day/<date>': gather the day's report, draw the two charts, decide whether this user may see
    # the AI summary, and render day.html.
    def render_day(day: str):
        scope = request.args.get("meter", BUILDING)
        rep = reports.day_report(g.conn, g.s, day, scope)
        if rep is None:
            abort(404)
        trend = reports.trend_rows(g.conn, day, int(request.args.get("span", 45)) if request.args.get("span", "45").isdigit() else 45)
        profile = charts.profile_chart(rep["points"], rep["typical"], rep["bands"], rep["start"], rep["end"], g.s.tz, g.s.interval_seconds,
                                       f"Demand on {fmt.long_date(rep['date'])}: {rep['scope_label']}")
        trend_svg = charts.trend_chart(trend, day)
        summ = rep["summary"] if "summaries.view" in g.perms else None
        ids = {a["id"]: a for a in rep["anomalies"]}
        return render_template("day.html", r=rep, profile=profile, trend=trend_svg, summ=summ, anomaly_by_id=ids,
                               BUILDING=BUILDING, provider={"claude": "Claude", "gemini": "Gemini"}.get(make_provider(g.s).name, "template"))

    # FRONT PAGE: the first thing anyone sees, before signing in. It explains the workflow with an animated block diagram and has the
    # 'Get started' button. It shows no data from the database (it is public), only the building and organisation names.
    @app.get("/")
    def landing():
        return render_template("welcome.html")

    # The daily report for the newest day with data. Anyone with 'dashboard.view'. (The 'Get started' button leads here;
    # someone who is not signed in is sent to the sign-in page first and then returned here.)
    @app.get("/report")
    @need("dashboard.view")
    def home():
        d = reports.latest_day(g.conn)
        if d is None:
            return render_template("empty.html")
        return render_day(d)

    # Jump to a chosen date from the date box.
    @app.get("/go")
    @need("dashboard.view")
    def go():
        d = request.args.get("day", "")
        return redirect(url_for("day_view", day=d) if DAY_RE.match(d) else url_for("home"))

    # The daily report page for one date: summary, figures, charts, flags.
    @app.get("/day/<day>")
    @need("dashboard.view")
    def day_view(day):
        return render_day(valid_day(day))

    # 'Write summary' button. Runs the generate -> verify -> retry -> fallback loop (summary/engine.py) and tells the user
    # whether the result was published. Needs 'summaries.generate' because it may cost money (AI calls).
    @app.post("/day/<day>/summary")
    @need("summaries.generate")
    def make_summary(day):
        valid_day(day)
        rec = generate_summary(g.conn, g.s, day, g.user["username"])
        if rec is None:
            abort(404)
        log("summary_generated", day, {"provider": rec["provider"], "verified": bool(rec["verified"]), "attempts": rec["attempts"],
                                       "fallback": bool(rec["fallback_used"])})
        g.conn.commit()
        if rec["verified"]:
            flash(f"Summary written by {'the template' if rec['provider'] == 'template' else rec['provider']} and verified "
                  f"({rec['n_numbers']} figures checked)." + (" The AI draft failed verification, so the template was used." if rec["fallback_used"] else ""), "ok")
        else:
            flash("The summary could not be verified, so it was not published. See Admin > System for details.", "warn")
        return redirect(url_for("day_view", day=day) + "#summary")

    # A longer view: a bar chart and a table of recent days (30/60/90/180).
    @app.get("/history")
    @need("dashboard.view")
    def history():
        end = reports.latest_day(g.conn)
        if end is None:
            return render_template("empty.html")
        span = request.args.get("span", "60")
        span = int(span) if span.isdigit() and 7 <= int(span) <= 400 else 60
        rows = reports.trend_rows(g.conn, end, span)
        return render_template("history.html", rows=list(reversed(rows)), chart=charts.trend_chart(rows, None), span=span)

    # ------------------------------------------------------------------ anomalies
    # The list of flags, filterable by review status, severity and date range.
    @app.get("/anomalies")
    @need("anomalies.view")
    def anomalies():
        status = request.args.get("status", "open")
        sev = request.args.get("severity", "all")
        end = reports.latest_day(g.conn) or date.today().isoformat()
        lo = request.args.get("from") or (date.fromisoformat(end) - timedelta(days=29)).isoformat()
        hi = request.args.get("to") or end
        if not (DAY_RE.match(lo) and DAY_RE.match(hi)):
            lo, hi = (date.fromisoformat(end) - timedelta(days=29)).isoformat(), end
        q = """SELECT a.*, COALESCE(m.label, CASE a.scope WHEN '__BUILDING__' THEN 'Building total' ELSE a.scope END) AS scope_label
               FROM anomalies a LEFT JOIN meters m ON m.meter_id=a.scope WHERE a.day BETWEEN ? AND ?"""
        args: list = [lo, hi]
        if status in ("open", "acknowledged"):
            q += " AND a.status=?"
            args.append(status)
        if sev in ("critical", "warning"):
            q += " AND a.severity=?"
            args.append(sev)
        q += " ORDER BY a.day DESC, CASE a.severity WHEN 'critical' THEN 0 ELSE 1 END, a.start_ts_utc LIMIT 400"
        rows = g.conn.execute(q, args).fetchall()
        return render_template("anomalies.html", rows=rows, status=status, sev=sev, lo=lo, hi=hi)

    # Mark a flag 'reviewed' with an optional note (or re-open it). Records who and when, and writes to the audit log.
    @app.post("/anomalies/<int:aid>/ack")
    @need("anomalies.acknowledge")
    def ack(aid):
        a = g.conn.execute("SELECT id, day, status FROM anomalies WHERE id=?", (aid,)).fetchone()
        if a is None:
            abort(404)
        if request.form.get("action") == "reopen":
            g.conn.execute("UPDATE anomalies SET status='open', ack_by=NULL, ack_at=NULL, ack_note=NULL WHERE id=?", (aid,))
            log("anomaly_reopened", str(aid))
        else:
            note = request.form.get("note", "").strip()[:400]
            g.conn.execute("UPDATE anomalies SET status='acknowledged', ack_by=?, ack_at=?, ack_note=? WHERE id=?", (g.user["username"], now_iso(), note, aid))
            log("anomaly_acknowledged", str(aid), note)
        g.conn.commit()
        return redirect(request.form.get("back") if (request.form.get("back") or "").startswith("/") else url_for("anomalies"))

    # ------------------------------------------------------------------ data: imports and quality
    # Upload page plus the history of past uploads (each one is a 'receipt' in the imports table).
    @app.get("/data")
    @need("data.view")
    def data():
        imps = g.conn.execute("SELECT * FROM imports WHERE kind='readings' ORDER BY id DESC LIMIT 40").fetchall()
        span = g.conn.execute("SELECT MIN(day) a, MAX(day) b, COUNT(*) n FROM readings").fetchone()
        return render_template("data.html", imports=imps, span=span)

    # Receive CSV files. For each: size check, then ingest.import_csv (validate + store, or just check if 'dry run'),
    # keep an archive copy, log it. Afterwards re-measure ONLY the affected days and, if enabled, auto-write summaries
    # for the newest ones. A summary failure never makes the upload fail.
    @app.post("/data/upload")
    @need("data.upload")
    def upload():
        files = [f for f in request.files.getlist("files") if f and f.filename]
        if not files:
            flash("Choose at least one CSV file.", "warn")
            return redirect(url_for("data"))
        dry = request.form.get("dry") == "1"
        limit = int(g.s["csv.max_upload_mb"]) * 1024 * 1024
        results, changed = [], set()
        up_dir = g.s.path("paths.uploads")
        for f in files:
            raw = f.read(limit + 1)
            name = Path(f.filename).name[:120]
            if len(raw) > limit:
                results.append({"name": name, "rep": None, "error": f"Larger than {g.s['csv.max_upload_mb']} MB; split the export into smaller files."})
                continue
            rep = import_csv(g.conn, g.s, raw, name, g.user["username"], dry_run=dry)
            if rep.ok and not dry:
                up_dir.mkdir(parents=True, exist_ok=True)
                safe = re.sub(r"[^A-Za-z0-9._-]", "_", name)
                (up_dir / f"{rep.import_id:05d}_{safe}").write_bytes(raw)
                changed.update(rep.days_affected)
            log("upload_checked" if dry else "upload", name, {"status": rep.status, "loaded": rep.rows_loaded, "replaced": rep.rows_replaced,
                                                               "rejected": rep.rows_rejected, "import_id": rep.import_id})
            results.append({"name": name, "rep": rep, "error": None})
        g.conn.commit()
        analysed, auto = [], []
        if changed and not dry:
            todo = days_to_refresh(g.conn, g.s, changed)
            analysed = analyse_days(g.conn, g.s, todo)
            if g.s["summary.auto_generate"] and "summaries.generate" in g.perms:
                newest = sorted(changed, reverse=True)[:g.s["summary.auto_generate_max_days"]]
                for d in sorted(newest):
                    if g.conn.execute("SELECT 1 FROM daily_metrics WHERE day=? AND scope=?", (d, BUILDING)).fetchone():
                        try:
                            rec = generate_summary(g.conn, g.s, d, g.user["username"])
                            if rec:
                                auto.append((d, rec["provider"], bool(rec["verified"])))
                        except Exception as exc:                     # never fail an upload because a summary failed
                            log("summary_error", d, str(exc))
                g.conn.commit()
        return render_template("import_result.html", results=results, dry=dry, analysed=analysed, auto=auto, changed=sorted(changed))

    # Details of one upload: counts and every problem the inspector found.
    @app.get("/data/import/<int:iid>")
    @need("data.view")
    def import_detail(iid):
        imp = g.conn.execute("SELECT * FROM imports WHERE id=?", (iid,)).fetchone()
        if imp is None:
            abort(404)
        issues = g.conn.execute("""SELECT * FROM import_issues WHERE import_id=? ORDER BY CASE severity WHEN 'error' THEN 0 WHEN 'warning' THEN 1 ELSE 2 END,
                                   kind, meter_id""", (iid,)).fetchall()
        return render_template("import_detail.html", imp=imp, issues=issues)

    # Data-quality overview: where readings are missing, by day and meter.
    @app.get("/data/quality")
    @need("data.view")
    def quality():
        thr = g.s["data.min_coverage_pct"]
        low = g.conn.execute("""SELECT d.day, d.scope, d.coverage_pct, d.intervals_present, d.intervals_expected, COALESCE(m.label, 'Building total') label
                                FROM daily_metrics d LEFT JOIN meters m ON m.meter_id=d.scope
                                WHERE d.coverage_pct < ? AND d.scope!=? ORDER BY d.day DESC LIMIT 100""", (thr, BUILDING)).fetchall()
        gaps = g.conn.execute("""SELECT g.*, m.label FROM data_gaps g JOIN meters m ON m.meter_id=g.meter_id ORDER BY g.day DESC, g.meter_id LIMIT 100""").fetchall()
        kinds = g.conn.execute("""SELECT kind, severity, SUM(count) n, COUNT(DISTINCT import_id) files FROM import_issues GROUP BY kind, severity
                                  ORDER BY CASE severity WHEN 'error' THEN 0 WHEN 'warning' THEN 1 ELSE 2 END, n DESC""").fetchall()
        return render_template("quality.html", low=low, gaps=gaps, kinds=kinds, thr=thr)

    # ------------------------------------------------------------------ meters
    # The meter register. Each meter has its own KPLC account. Users with 'meters.edit' can change a meter's name, account,
    # meter number, location and whether it counts towards the building total (leave sub-meters out, or energy is counted
    # twice). 'meters.add' adds meters (one by one or from a CSV list); 'meters.remove' deletes one after a confirmation page.
    @app.route("/meters", methods=["GET", "POST"])
    @need("meters.view")
    def meters():
        if request.method == "POST":
            if "meters.edit" not in g.perms:
                abort(403)
            mid = request.form.get("meter_id", "")
            m = g.conn.execute("SELECT * FROM meters WHERE meter_id=?", (mid,)).fetchone()
            if m is None:
                abort(404)
            label = request.form.get("label", "").strip()[:80] or m["label"]
            account = request.form.get("kplc_account", "").strip()
            meter_no = request.form.get("meter_no", "").strip()
            location = request.form.get("location", "").strip()[:80]
            inc = 1 if request.form.get("include") == "1" else 0
            errs = meterreg.problems(g.conn, mid, label, account, meter_no, current_id=mid)
            if errs:
                flash(errs[0], "warn")
                return redirect(url_for("meters", q=request.form.get("q") or None))
            g.conn.execute("UPDATE meters SET label=?, include_in_total=?, kplc_account=?, meter_no=?, location=? WHERE meter_id=?",
                           (label, inc, account or None, meter_no or None, location or None, mid))
            log("meter_edited", mid, {"label": [m["label"], label], "include_in_total": [m["include_in_total"], inc],
                                      "kplc_account": [m["kplc_account"], account or None], "meter_no": [m["meter_no"], meter_no or None]})
            g.conn.commit()
            if inc != m["include_in_total"]:
                analyse_all(g.conn, g.s)
                flash("Meter updated. Building totals were recalculated for every day.", "ok")
            else:
                flash("Meter updated.", "ok")
            return redirect(url_for("meters", q=request.form.get("q") or None))
        q = request.args.get("q", "").strip()[:60]
        mtype, floor, hstate = request.args.get("type", ""), request.args.get("floor", ""), request.args.get("health", "")
        conds, args = [], []
        if q:
            conds.append("(m.meter_id LIKE ? OR m.label LIKE ? OR m.kplc_account LIKE ? OR m.meter_no LIKE ? OR m.location LIKE ? OR m.area_served LIKE ?)")
            args += [f"%{q}%"] * 6
        if mtype:
            conds.append("m.meter_type=?")
            args.append(mtype)
        if floor:
            conds.append("m.floor=?")
            args.append(floor)
        where = ("WHERE " + " AND ".join(conds)) if conds else ""
        rows = g.conn.execute(f"""SELECT m.*, (SELECT MIN(day) FROM readings r WHERE r.meter_id=m.meter_id) first_day,
                                 (SELECT MAX(day) FROM readings r WHERE r.meter_id=m.meter_id) last_day,
                                 (SELECT COUNT(*) FROM readings r WHERE r.meter_id=m.meter_id) n,
                                 (SELECT COUNT(*) FROM bills b WHERE b.meter_id=m.meter_id) n_bills FROM meters m {where} ORDER BY m.meter_id""", args).fetchall()
        total = g.conn.execute("SELECT COUNT(*) n, SUM(include_in_total) inc, SUM(CASE WHEN kplc_account IS NULL OR kplc_account='' THEN 1 ELSE 0 END) no_acct FROM meters").fetchone()
        health = faults.health(g.conn)
        if hstate in ("faulty", "suspect", "ok", "maintenance"):
            rows = [r for r in rows if health.get(r["meter_id"], {}).get("state") == hstate]
        floors = [r["floor"] for r in g.conn.execute("SELECT DISTINCT floor FROM meters WHERE floor IS NOT NULL AND floor!='' ORDER BY floor")]
        return render_template("meters.html", rows=rows, q=q, total=total, health=health, hcounts=faults.counts(g.conn), types=meterreg.METER_TYPES,
                               floors=floors, f_type=mtype, f_floor=floor, f_health=hstate)

    # Add one meter. The checks (unique ID, unique KPLC account, sensible formats) live in meterreg.problems.
    @app.post("/meters/add")
    @need("meters.add")
    def meter_add():
        f = request.form
        errs = meterreg.add_meter(g.conn, g.s, f.get("meter_id", ""), f.get("label", ""), f.get("kplc_account", ""), f.get("meter_no", ""),
                                  f.get("location", ""), f.get("include", "1") == "1")
        if errs:
            for e in errs:
                flash(e, "warn")
            return redirect(url_for("meters") + "#add")
        mid = f["meter_id"].strip()
        log("meter_added", mid, {"label": f.get("label", "").strip(), "kplc_account": f.get("kplc_account", "").strip() or None})
        g.conn.commit()
        flash(f"Meter {mid} added. Upload its KPLC bills on the Bills page and they will be matched to it by account number.", "ok")
        return redirect(url_for("meters", q=mid))

    # Add many meters from a CSV list (meter_id, label, kplc_account, meter_no, location, include_in_total).
    @app.post("/meters/import")
    @need("meters.add")
    def meter_import():
        f = request.files.get("file")
        if not f or not f.filename:
            flash("Choose a CSV file.", "warn")
            return redirect(url_for("meters") + "#add")
        n, errs = meterreg.import_meter_list(g.conn, g.s, f.read(2_000_000))
        log("meters_imported", Path(f.filename).name[:120], {"added": n, "problems": len(errs)})
        g.conn.commit()
        flash(f"Added {n} meter{'' if n == 1 else 's'}." + (f" {len(errs)} row{'' if len(errs) == 1 else 's'} could not be added." if errs else ""), "ok" if n else "warn")
        for e in errs[:15]:
            flash(e, "warn")
        if len(errs) > 15:
            flash(f"…and {len(errs) - 15} more problems.", "warn")
        return redirect(url_for("meters"))

    # Remove a meter. GET shows what would be lost and asks the person to type the meter ID; POST does it (only if the typed
    # ID matches), then re-measures the building totals for the days that meter had readings.
    @app.route("/meters/<mid>/remove", methods=["GET", "POST"])
    @need("meters.remove")
    def meter_remove(mid):
        m = g.conn.execute("SELECT * FROM meters WHERE meter_id=?", (mid,)).fetchone()
        if m is None:
            abort(404)
        fp = meterreg.footprint(g.conn, mid)
        if request.method == "POST":
            if request.form.get("confirm", "").strip() != mid:
                flash("The meter ID you typed did not match, so nothing was removed.", "warn")
                return redirect(url_for("meter_remove", mid=mid))
            days = meterreg.remove_meter(g.conn, g.s, mid)
            log("meter_removed", mid, {"label": m["label"], "kplc_account": m["kplc_account"], "readings": fp.readings, "bills": fp.bills, "flags": fp.flags})
            g.conn.commit()
            done = analyse_days(g.conn, g.s, days_to_refresh(g.conn, g.s, days)) if days else []
            flash(f"Meter {mid} removed with {fp.readings:,} readings and {fp.bills} bills." + (f" Building totals were recalculated for {len(done)} days." if done else ""), "ok")
            return redirect(url_for("meters"))
        return render_template("meter_remove.html", m=m, fp=fp)

    # ------------------------------------------------------------------ KPLC bills
    # The Bills page: one billing month at a time (or one meter's whole history), each bill with its cost and any flags, month totals,
    # the upload form, and the consolidated CSV download.
    @app.get("/bills")
    @need("bills.view")
    def bills_page():
        months = billing.bill_months(g.conn)
        meter = request.args.get("meter", "").strip() or None
        if meter and g.conn.execute("SELECT 1 FROM meters WHERE meter_id=?", (meter,)).fetchone() is None:
            meter = None
        month = request.args.get("month", "")
        if meter and month in ("", "all"):
            month = None
        elif month not in months:
            month = months[0] if months else None
        rows = billing.bill_rows(g.conn, g.s, month, meter) if (month or meter) else []
        only_flagged = request.args.get("flagged") == "1"
        if only_flagged:
            rows = [r for r in rows if r["flags"]]
        sums = {"kwh": sum(r["units_kwh"] for r in rows), "kes": sum(r["total_amount"] or 0 for r in rows),
                "flagged": sum(1 for r in rows if r["flags"]), "warn": sum(1 for r in rows if r["severity"] == "warning")}
        return render_template("bills.html", rows=rows, months=months, month=month, meter=meter, sums=sums, only_flagged=only_flagged,
                               totals=billing.month_totals(g.conn),
                               imps=g.conn.execute("SELECT * FROM imports WHERE kind='bills' ORDER BY id DESC LIMIT 8").fetchall(),
                               meter_label=(g.conn.execute("SELECT label FROM meters WHERE meter_id=?", (meter,)).fetchone()["label"] if meter else None),
                               min_history=g.s["bills.min_history"], n_meters=g.conn.execute("SELECT COUNT(*) n FROM meters").fetchone()["n"],
                               csv_path=str(g.s.path("paths.exports") / "bills_consolidated.csv"))

    # Receive KPLC bill files. Same pattern as the smart-meter upload: size check, billing.import_bills (check + store, or only check),
    # keep an archive copy, log it. 'register' lets bills from accounts nobody has registered create their meters.
    @app.post("/bills/upload")
    @need("bills.upload")
    def bills_upload():
        files = [f for f in request.files.getlist("files") if f and f.filename]
        if not files:
            flash("Choose at least one bill file.", "warn")
            return redirect(url_for("bills_page"))
        dry = request.form.get("dry") == "1"
        register = request.form.get("register") == "1" and "meters.add" in g.perms
        limit = int(g.s["csv.max_upload_mb"]) * 1024 * 1024
        up_dir = g.s.path("paths.uploads")
        results = []
        for f in files:
            raw = f.read(limit + 1)
            name = Path(f.filename).name[:120]
            if len(raw) > limit:
                results.append({"name": name, "rep": None, "error": f"Larger than {g.s['csv.max_upload_mb']} MB; split the export into smaller files."})
                continue
            rep = billing.import_bills(g.conn, g.s, raw, name, g.user["username"], dry_run=dry, register_unknown=register)
            if rep.ok and not dry:
                up_dir.mkdir(parents=True, exist_ok=True)
                (up_dir / f"{rep.import_id:05d}_{re.sub(r'[^A-Za-z0-9._-]', '_', name)}").write_bytes(raw)
            log("bills_checked" if dry else "bills_upload", name, {"status": rep.status, "loaded": rep.rows_loaded, "replaced": rep.rows_replaced,
                                                                   "rejected": rep.rows_rejected, "import_id": rep.import_id})
            results.append({"name": name, "rep": rep, "error": None})
        g.conn.commit()
        return render_template("bills_result.html", results=results, dry=dry)

    # Download the consolidated CSV (every bill, fixed columns). Optional ?from=&to= limit it by billing-period end date.
    @app.get("/bills/export.csv")
    @need("bills.view", "export.csv")
    def bills_export():
        lo, hi = span_args()
        log("export", "bills_consolidated.csv", {"from": lo, "to": hi})
        g.conn.commit()
        return Response(billing.consolidated_csv(g.conn, g.s, lo, hi), mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=bills_consolidated.csv"})

    # ------------------------------------------------------------------ exports
    # ---- Exports ----
    # Read the optional from/to dates from the query string for the CSV downloads.
    def span_args():
        lo, hi = request.args.get("from"), request.args.get("to")
        return (lo if lo and DAY_RE.match(lo) else None), (hi if hi and DAY_RE.match(hi) else None)

    # Download daily figures as CSV (needs 'export.csv').
    @app.get("/export/daily.csv")
    @need("export.csv")
    def export_daily():
        lo, hi = span_args()
        log("export", "daily.csv", {"from": lo, "to": hi})
        g.conn.commit()
        return Response(reports.daily_csv(g.conn, lo, hi), mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=daily_figures.csv"})

    @app.get("/export/anomalies.csv")
    @need("export.csv")
    def export_anomalies():
        lo, hi = span_args()
        log("export", "anomalies.csv", {"from": lo, "to": hi})
        g.conn.commit()
        return Response(reports.anomalies_csv(g.conn, lo, hi), mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=anomalies.csv"})

    # ------------------------------------------------------------------ help
    # ---- Help pages ----
    # Show one of the written guides in docs/ as a web page (converted from Markdown by md.py, with a table of contents).
    def doc_page(fname: str, title: str):
        p = ROOT / "docs" / fname
        if not p.exists():
            abort(404)
        html, toc = md.render(p.read_text(encoding="utf-8"))
        return render_template("doc.html", html=html, toc=toc, title=title)

    # Help for everyone who can see reports; the other two pages below are for administrators.
    @app.get("/help")
    @need("dashboard.view")
    def help_page():
        return doc_page("USER_GUIDE.md", "User guide")

    @app.get("/admin/guide")
    @need("admin.system")
    def admin_guide():
        return doc_page("ADMIN_GUIDE.md", "Maintenance guide")

    @app.get("/admin/settings-reference")
    @need("admin.system")
    def settings_reference():
        return doc_page("SETTINGS.md", "Settings reference")

    # ------------------------------------------------------------------ admin: overview / system
    # Admin home: system status and quick links. Needs 'admin.system'.
    @app.get("/admin")
    @need("admin.system")
    def admin_home():
        c = g.conn
        stats = {
            "readings": c.execute("SELECT COUNT(*) n FROM readings").fetchone()["n"],
            "span": c.execute("SELECT MIN(day) a, MAX(day) b FROM readings").fetchone(),
            "meters": c.execute("SELECT COUNT(*) n FROM meters").fetchone()["n"],
            "imports": c.execute("SELECT COUNT(*) n FROM imports").fetchone()["n"],
            "last_import": c.execute("SELECT * FROM imports ORDER BY id DESC LIMIT 1").fetchone(),
            "users": c.execute("SELECT COUNT(*) n FROM users WHERE active=1").fetchone()["n"],
            "open": c.execute("SELECT COUNT(*) n FROM anomalies WHERE status='open'").fetchone()["n"],
            "db_mb": round(ctx.db_path.stat().st_size / 1e6, 1) if ctx.db_path.exists() else 0,
            "unverified": c.execute("SELECT COUNT(*) n FROM summaries WHERE verified=0 AND mode='guarded'").fetchone()["n"],
            "fallbacks": c.execute("SELECT COUNT(*) n FROM summaries WHERE fallback_used=1").fetchone()["n"],
        }
        prov = make_provider(g.s).name
        overrides = c.execute("SELECT COUNT(*) n FROM settings_overrides").fetchone()["n"]
        recent = c.execute("SELECT * FROM summaries ORDER BY id DESC LIMIT 12").fetchall()
        return render_template("admin_home.html", st=stats, provider=prov, keys={'claude': ClaudeProvider.available(), 'gemini': GeminiProvider.available()}, cfg=str(base.source or "built-in defaults"),
                               overrides=overrides, recent=recent, db=str(ctx.db_path))

    # Re-do all measurements and flags (needed after changing thresholds that are stored in the database).
    @app.post("/admin/reanalyse")
    @need("admin.system")
    def reanalyse():
        done = analyse_all(g.conn, g.s)
        log("reanalyse", None, {"days": len(done)})
        g.conn.commit()
        flash(f"Re-ran the analysis for {len(done)} days. Existing summaries for changed days are marked out of date.", "ok")
        return redirect(url_for("admin_home"))

    # Download a consistent copy of the whole database. SQLite's own backup call is used, so the copy is safe even
    # while the app is running.
    @app.get("/admin/backup")
    @need("admin.system")
    def backup():
        tmp = Path(tempfile.mkdtemp()) / f"energy_audit_backup_{datetime.now().strftime('%Y%m%d_%H%M')}.db"
        dst = sqlite3.connect(str(tmp))
        g.conn.backup(dst)
        dst.close()
        log("backup_downloaded")
        g.conn.commit()
        return send_file(tmp, as_attachment=True, download_name=tmp.name)

    # ------------------------------------------------------------------ admin: users
    # Render the user list; also used to show a new or reset password ONCE, right after it is created.
    def users_page(new_creds=None):
        users = g.conn.execute("SELECT u.*, r.label role_label FROM users u JOIN roles r ON r.name=u.role ORDER BY u.active DESC, u.username").fetchall()
        roles = g.conn.execute("SELECT * FROM roles ORDER BY builtin DESC, name").fetchall()
        return render_template("admin_users.html", users=users, roles=roles, creds=new_creds)

    @app.get("/admin/users")
    @need("admin.users")
    def admin_users():
        return users_page()

    # Create a user with a random temporary password (shown once). The person must choose their own at first sign-in.
    @app.post("/admin/users/create")
    @need("admin.users")
    def user_create():
        username = request.form.get("username", "").strip().lower()
        role = request.form.get("role", "")
        if not USER_RE.match(username):
            flash("Usernames use 2–39 lowercase letters, digits, dots, dashes or underscores.", "warn")
            return redirect(url_for("admin_users"))
        if g.conn.execute("SELECT 1 FROM roles WHERE name=?", (role,)).fetchone() is None:
            abort(400, "Unknown role.")
        if g.conn.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
            flash(f"The username “{username}” is already taken.", "warn")
            return redirect(url_for("admin_users"))
        pw = auth.generate_password()
        auth.create_user(g.conn, username, request.form.get("display", ""), pw, role, must_change=True)
        log("user_created", username, {"role": role})
        g.conn.commit()
        return users_page({"username": username, "password": pw, "what": "created"})

    # Edit a user: reset password, unlock, enable/disable, or change role and display name. Safeguards: you cannot
    # disable yourself, and the last active administrator cannot be disabled or demoted.
    @app.post("/admin/users/<int:uid>")
    @need("admin.users")
    def user_edit(uid):
        u = g.conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        if u is None:
            abort(404)
        act = request.form.get("action")
        if act == "reset":
            pw = auth.generate_password()
            g.conn.execute("UPDATE users SET password_hash=?, must_change=1, failed_count=0, locked_until=NULL WHERE id=?", (auth.hash_password(pw), uid))
            log("password_reset", u["username"])
            g.conn.commit()
            return users_page({"username": u["username"], "password": pw, "what": "reset"})
        if act == "unlock":
            g.conn.execute("UPDATE users SET failed_count=0, locked_until=NULL WHERE id=?", (uid,))
            log("user_unlocked", u["username"])
        elif act == "toggle":
            if u["id"] == g.user["id"]:
                flash("You cannot disable your own account.", "warn")
            elif u["active"] and u["role"] == "admin" and auth.active_admin_count(g.conn, excluding=uid) == 0:
                flash("At least one active administrator is required.", "warn")
            else:
                g.conn.execute("UPDATE users SET active=? WHERE id=?", (0 if u["active"] else 1, uid))
                log("user_disabled" if u["active"] else "user_enabled", u["username"])
        elif act == "save":
            role = request.form.get("role", u["role"])
            if g.conn.execute("SELECT 1 FROM roles WHERE name=?", (role,)).fetchone() is None:
                abort(400, "Unknown role.")
            if u["role"] == "admin" and role != "admin" and auth.active_admin_count(g.conn, excluding=uid) == 0:
                flash("At least one active administrator is required.", "warn")
            else:
                disp = request.form.get("display", "").strip()[:80] or u["display_name"]
                g.conn.execute("UPDATE users SET display_name=?, role=? WHERE id=?", (disp, role, uid))
                log("user_edited", u["username"], {"role": [u["role"], role]})
        g.conn.commit()
        return redirect(url_for("admin_users"))

    # ------------------------------------------------------------------ admin: roles & permissions
    # The keyring editor: a grid of roles against permissions. The admin role is locked (always has every key). Every
    # change in who-can-do-what is written to the audit log.
    @app.route("/admin/roles", methods=["GET", "POST"])
    @need("admin.roles")
    def admin_roles():
        c = g.conn
        if request.method == "POST":
            act = request.form.get("action")
            if act == "save":
                before = {r["name"]: auth.role_perms(c, r["name"]) for r in c.execute("SELECT name FROM roles")}
                with c:
                    for r in c.execute("SELECT name, locked FROM roles").fetchall():
                        if r["locked"]:
                            continue
                        want = {p for p in auth.ALL if request.form.get(f"p__{r['name']}__{p}") == "1"}
                        c.execute("DELETE FROM role_permissions WHERE role=?", (r["name"],))
                        c.executemany("INSERT INTO role_permissions(role,permission) VALUES(?,?)", [(r["name"], p) for p in sorted(want)])
                        if want != before[r["name"]]:
                            audit(c, g.user["username"], "role_permissions_changed", r["name"],
                                  {"added": sorted(want - before[r["name"]]), "removed": sorted(before[r["name"]] - want)}, request.remote_addr)
                flash("Permissions saved. They apply the next time each person loads a page.", "ok")
            elif act == "create":
                name = request.form.get("name", "").strip().lower()
                label = request.form.get("label", "").strip()[:60]
                copy = request.form.get("copy", "viewer")
                if not SLUG_RE.match(name) or not label:
                    flash("Give the role a short lowercase name (letters, digits, dash) and a display label.", "warn")
                elif c.execute("SELECT 1 FROM roles WHERE name=?", (name,)).fetchone():
                    flash("A role with that name already exists.", "warn")
                else:
                    with c:
                        c.execute("INSERT INTO roles(name,label,description,builtin,locked) VALUES(?,?,?,0,0)", (name, label, request.form.get("description", "")[:200]))
                        c.executemany("INSERT INTO role_permissions(role,permission) SELECT ?, permission FROM role_permissions WHERE role=? AND permission=?",
                                      [(name, copy, p) for p in auth.ALL])
                    log("role_created", name, {"copied_from": copy})
                    c.commit()
                    flash(f"Role “{label}” created with the same permissions as “{copy}”. Adjust them below.", "ok")
            elif act == "delete":
                name = request.form.get("name", "")
                r = c.execute("SELECT * FROM roles WHERE name=?", (name,)).fetchone()
                if r is None or r["builtin"]:
                    flash("Built-in roles cannot be deleted.", "warn")
                elif c.execute("SELECT 1 FROM users WHERE role=?", (name,)).fetchone():
                    flash("Move the users in this role to another role first.", "warn")
                else:
                    c.execute("DELETE FROM roles WHERE name=?", (name,))
                    log("role_deleted", name)
                    c.commit()
                    flash("Role deleted.", "ok")
            elif act == "reset":
                auth.seed_roles(c, reset=True)
                log("roles_reset_to_defaults")
                c.commit()
                flash("Built-in roles restored to their default permissions.", "ok")
            return redirect(url_for("admin_roles"))
        roles = c.execute("SELECT r.*, (SELECT COUNT(*) FROM users u WHERE u.role=r.name AND u.active=1) n FROM roles r ORDER BY r.builtin DESC, r.name").fetchall()
        perms = {r["name"]: auth.role_perms(c, r["name"]) for r in roles}
        groups: dict[str, list] = {}
        for k, (grp, label, desc) in auth.PERMISSIONS.items():
            groups.setdefault(grp, []).append((k, label, desc))
        return render_template("admin_roles.html", roles=roles, perms=perms, groups=groups)

    # ------------------------------------------------------------------ admin: settings
    # The dials page. Only settings marked ui=True appear. Every value goes through the same checks as settings.toml
    # (settings.coerce and cross_check) before being saved as a database override, and changes are audited.
    @app.route("/admin/settings", methods=["GET", "POST"])
    @need("admin.settings")
    def admin_settings():
        c = g.conn
        ui_specs = [s for s in SPECS if s.ui]
        errors: list[str] = []
        form_vals: dict[str, str] = {}
        if request.method == "POST":
            new: dict = {}
            resets: set[str] = set()
            for s in ui_specs:
                if request.form.get(f"reset__{s.key}") == "1":
                    resets.add(s.key)
                    continue
                raw = request.form.get(f"v__{s.key}")
                if s.type == "bool":
                    raw = "true" if request.form.get(f"v__{s.key}") == "1" else "false"
                if raw is None:
                    continue
                form_vals[s.key] = raw
                try:
                    new[s.key] = coerce(s, raw)
                except SettingError as e:
                    errors.append(str(e))
            if not errors:
                merged = base.as_dict()
                merged.update({k: v for k, v in new.items() if k not in resets})
                errors += cross_check(merged)
            if not errors:
                cur_over = {r["key"]: json.loads(r["value_json"]) for r in c.execute("SELECT key, value_json FROM settings_overrides")}
                changes = {}
                with c:
                    for s in ui_specs:
                        k = s.key
                        file_val = base[k]
                        if k in resets or (k in new and new[k] == file_val):
                            if k in cur_over:
                                c.execute("DELETE FROM settings_overrides WHERE key=?", (k,))
                                changes[k] = {"from": cur_over[k], "to": f"(file value {file_val})"}
                        elif k in new and new[k] != g.s[k]:
                            c.execute("INSERT INTO settings_overrides(key,value_json,updated_by,updated_at) VALUES(?,?,?,?) "
                                      "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_by=excluded.updated_by, updated_at=excluded.updated_at",
                                      (k, json.dumps(new[k]), g.user["username"], now_iso()))
                            changes[k] = {"from": g.s[k], "to": new[k]}
                    if changes:
                        audit(c, g.user["username"], "settings_changed", None, changes, request.remote_addr)
                if changes:
                    flash(f"Saved {len(changes)} change(s). Use “Re-run analysis” in Admin > System so past days use the new rules.", "ok")
                else:
                    flash("Nothing changed.", "ok")
                return redirect(url_for("admin_settings"))
        over = {r["key"]: dict(r) for r in c.execute("SELECT * FROM settings_overrides")}
        groups: dict[str, list] = {}
        for s in ui_specs:
            groups.setdefault(s.group, []).append(s)
        fixed = [s for s in SPECS if not s.ui]
        return render_template("admin_settings.html", groups=groups, over=over, errors=errors, form_vals=form_vals, base=base, fixed=fixed)

    # ------------------------------------------------------------------ admin: audit
    # The audit log viewer (most recent 300 entries, filterable by person and action): the 'security camera' record.
    @app.get("/admin/audit")
    @need("admin.audit")
    def admin_audit():
        who, act = request.args.get("user", "").strip(), request.args.get("action", "").strip()
        q, args = "SELECT * FROM audit_log WHERE 1=1", []
        if who:
            q += " AND username=?"
            args.append(who)
        if act:
            q += " AND action=?"
            args.append(act)
        rows = g.conn.execute(q + " ORDER BY id DESC LIMIT 300", args).fetchall()
        actions = [r["action"] for r in g.conn.execute("SELECT DISTINCT action FROM audit_log ORDER BY action")]
        return render_template("admin_audit.html", rows=rows, who=who, act=act, actions=actions)

    # A tiny 'are you alive?' page for monitoring tools; needs no login and reveals nothing.
    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    # The second-round pages (dashboard, meter details and health, equipment, analytics, reports, live readings, device keys).
    from . import routes_v3
    routes_v3.register(app, ctx, need, log, valid_day)

    return app
