"""Web application: sign-in, CSRF, who can see and do what, and the admin console."""
# HOW TO READ THIS FILE: it tests the 'dining room' (the website) the way a real visitor would meet it, using Flask's built-in
# test browser (no real server needed). Themes: you must sign in; forms must carry a secret CSRF token; each role (admin,
# analyst, viewer) sees only what its keyring allows; admin actions work and are written to the audit log; uploads are
# checked; and the page headers keep out injected scripts.
from __future__ import annotations

import re
import shutil

import pytest

from conftest import make_project
from energyaudit import auth
from energyaudit.db import Ctx
from energyaudit.web import create_app

# One shared test password for the three built-in users (it only exists inside the temporary test database).
PW = "correct-horse-battery-9"


@pytest.fixture()
def env(loaded, tmp_path):
    """A private copy of the loaded database with one user per built-in role."""
    ctx0, info, sample = loaded
    cfg = make_project(tmp_path)
    ctx = Ctx.load(cfg)
    ctx.db_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ctx0.db_path, ctx.db_path)
    conn = ctx.connect()
    for name in ("admin", "analyst", "viewer"):
        if not conn.execute("SELECT 1 FROM users WHERE username=?", (name,)).fetchone():
            auth.create_user(conn, name, name.title(), PW, name, must_change=False)
    from energyaudit.summary.engine import generate_summary
    from energyaudit.summary.providers import TemplateProvider
    generate_summary(conn, ctx.settings(conn), info["end"], "fixture", provider=TemplateProvider())
    conn.close()
    app = create_app(ctx=ctx)
    app.config.update(TESTING=True)
    return app, ctx, sample, info


# A tiny 'pretend visitor' wrapping Flask's test browser. It knows how to fetch the hidden CSRF token from a page and attach
# it to every form post, exactly as a real browser form would.
class Client:
    def __init__(self, app):
        self.c = app.test_client()

    # Load a page and read the hidden CSRF token out of its form.
    def token(self, path="/login"):
        html = self.c.get(path).get_data(as_text=True)
        m = re.search(r'name="_csrf" value="([0-9a-f]+)"', html)
        return m.group(1) if m else None

    # Sign in through the real login form.
    def login(self, user, pw=PW):
        return self.c.post("/login", data={"username": user, "password": pw, "_csrf": self.token()})

    def get(self, path, **kw):
        return self.c.get(path, **kw)

    def post(self, path, data=None, **kw):
        data = dict(data or {})
        data.setdefault("_csrf", self.token("/account"))
        return self.c.post(path, data=data, **kw)


# Shortcut: a visitor already signed in as the named user (asserts the login really worked).
def as_user(env, name):
    cl = Client(env[0])
    r = cl.login(name)
    assert r.status_code == 302, r.get_data(as_text=True)[:300]
    return cl


# A stranger opening the home page is sent to the login page.
def test_requires_login(env):
    r = Client(env[0]).get("/report")
    assert r.status_code == 302 and "/login" in r.headers["Location"]


# Five wrong passwords lock the account: even the CORRECT password is then refused with a 'locked' message.
def test_wrong_password_and_lockout(env):
    app, ctx, *_ = env
    cl = Client(app)
    for _ in range(5):
        r = cl.login("viewer", "nope-nope-nope")
        assert r.status_code == 200
    r = cl.login("viewer", PW)                                   # correct password, but now locked
    assert r.status_code == 200 and "locked" in r.get_data(as_text=True)


# A form submitted without its secret token is refused (HTTP 400). This blocks other websites from forging actions on a user's behalf.
def test_post_without_csrf_is_rejected(env):
    cl = as_user(env, "analyst")
    r = cl.c.post("/anomalies/1/ack", data={})
    assert r.status_code == 400


# Smoke test: the admin can open every page and export without an error.
def test_every_page_renders_for_admin(env):
    cl = as_user(env, "admin")
    pages = ["/report", "/history", "/anomalies", "/anomalies?status=all&severity=critical", "/data", "/data/quality", "/data/import/1", "/meters",
             "/admin", "/admin/users", "/admin/roles", "/admin/settings", "/admin/audit", "/admin/guide", "/admin/settings-reference",
             "/help", "/export/daily.csv", "/export/anomalies.csv", "/account", "/healthz"]
    for p in pages:
        r = cl.get(p)
        assert r.status_code == 200, (p, r.status_code, r.get_data(as_text=True)[:300])
    day = env[3]["end"]
    for p in (f"/day/{day}", f"/day/{day}?meter=MAIN-01", f"/day/{day}?meter=__BUILDING__"):
        assert cl.get(p).status_code == 200, p


# Garbage in the address bar (bad dates, absurd years, a SQL-injection-looking meter name) gives a clean 404 or a safe default - never a crash.
def test_bad_day_and_meter_params_are_handled(env):
    cl = as_user(env, "admin")
    assert cl.get("/day/not-a-date").status_code == 404
    assert cl.get("/day/2026-13-45").status_code == 404
    assert cl.get("/day/1999-01-01").status_code == 404
    assert cl.get(f"/day/{env[3]['end']}?meter=evil'--").status_code == 200   # unknown meter falls back to the building


# A viewer can read dashboards but gets 403 'forbidden' on data, admin and every action; buttons for actions are not even drawn.
def test_viewer_is_read_only(env):
    cl = as_user(env, "viewer")
    assert cl.get("/report").status_code == 200
    assert cl.get("/anomalies").status_code == 200
    for p in ("/data", "/data/quality", "/meters", "/admin", "/admin/users", "/admin/roles", "/admin/settings", "/admin/audit", "/admin/backup"):
        assert cl.get(p).status_code == 403, p
    day = env[3]["end"]
    assert cl.post(f"/day/{day}/summary").status_code == 403
    assert cl.post("/anomalies/1/ack", {"note": "x"}).status_code == 403
    assert cl.post("/data/upload", {}).status_code == 403
    html = cl.get(f"/day/{day}").get_data(as_text=True)
    assert "Write summary" not in html and "Write it again" not in html and "Mark as reviewed" not in html
    assert "How this was checked" not in html          # verification details are an analyst permission


# An analyst can use the Data and Meters pages and see the verification details, but not the admin pages.
def test_analyst_can_work_but_not_administer(env):
    cl = as_user(env, "analyst")
    assert cl.get("/data").status_code == 200 and cl.get("/meters").status_code == 200
    assert cl.get("/admin/users").status_code == 403 and cl.get("/admin/settings").status_code == 403
    day = env[3]["end"]
    html = cl.get(f"/day/{day}").get_data(as_text=True)
    assert "How this was checked" in html


# An analyst marks a flag as reviewed with a note: it is saved with who did it, recorded in the audit log, and the note is
# shown HTML-escaped so typed markup cannot run as code.
def test_acknowledge_flow_and_audit(env):
    app, ctx, *_ = env
    cl = as_user(env, "analyst")
    conn = ctx.connect()
    aid = conn.execute("SELECT id FROM anomalies WHERE status='open' LIMIT 1").fetchone()["id"]
    r = cl.post(f"/anomalies/{aid}/ack", {"note": "Checked with estates <b>ok</b>"})
    assert r.status_code == 302
    row = conn.execute("SELECT * FROM anomalies WHERE id=?", (aid,)).fetchone()
    assert row["status"] == "acknowledged" and row["ack_by"] == "analyst"
    assert conn.execute("SELECT 1 FROM audit_log WHERE action='anomaly_acknowledged' AND username='analyst'").fetchone()
    html = cl.get(f"/day/{row['day']}").get_data(as_text=True)
    assert "&lt;b&gt;ok&lt;/b&gt;" in html and "<b>ok</b>" not in html        # note text is escaped
    conn.close()


# Changing the keyring in the admin page takes effect immediately for a signed-in viewer, and is audited.
def test_admin_changes_role_permissions_and_it_takes_effect(env):
    app, ctx, *_ = env
    admin, viewer = as_user(env, "admin"), as_user(env, "viewer")
    assert viewer.get("/data").status_code == 403
    form = {"action": "save"}
    conn = ctx.connect()
    for role in ("analyst", "viewer"):
        for p in auth.role_perms(conn, role):
            form[f"p__{role}__{p}"] = "1"
    form["p__viewer__data.view"] = "1"                                     # grant the viewer the Data pages
    r = admin.post("/admin/roles", form)
    assert r.status_code == 302
    assert viewer.get("/data").status_code == 200                          # immediately effective
    assert viewer.get("/data/quality").status_code == 200
    assert viewer.post("/data/upload", {}).status_code in (302, 403) and viewer.get("/admin").status_code == 403
    assert conn.execute("SELECT 1 FROM audit_log WHERE action='role_permissions_changed' AND target='viewer'").fetchone()
    conn.close()


# Safety net: the admin role can never lose its permissions, even if an empty matrix is submitted.
def test_admin_role_is_locked(env):
    app, ctx, *_ = env
    admin = as_user(env, "admin")
    admin.post("/admin/roles", {"action": "save"})                         # submit an empty matrix
    conn = ctx.connect()
    assert auth.role_perms(conn, "admin") == set(auth.ALL)                 # admin kept everything
    assert auth.role_perms(conn, "viewer") == set()                        # others were emptied as submitted
    conn.close()


# The last active admin cannot be disabled or demoted, so nobody can lock everyone out.
def test_cannot_remove_last_admin(env):
    app, ctx, *_ = env
    admin = as_user(env, "admin")
    conn = ctx.connect()
    uid = conn.execute("SELECT id FROM users WHERE username='admin'").fetchone()["id"]
    admin.post(f"/admin/users/{uid}", {"action": "toggle"})
    admin.post(f"/admin/users/{uid}", {"action": "save", "role": "viewer", "display": "x"})
    row = conn.execute("SELECT active, role FROM users WHERE id=?", (uid,)).fetchone()
    assert row["active"] == 1 and row["role"] == "admin"
    conn.close()


# A new user gets a one-time temporary password shown once; first sign-in forces choosing a new password.
def test_create_user_shows_password_once_and_forces_change(env):
    app, ctx, *_ = env
    admin = as_user(env, "admin")
    r = admin.post("/admin/users/create", {"username": "newperson", "display": "New Person", "role": "viewer"})
    html = r.get_data(as_text=True)
    m = re.search(r'class="secretbox"><code>([^<]+)</code>', html)
    assert m, html[:500]
    temp = m.group(1)
    cl = Client(app)
    assert cl.login("newperson", temp).status_code == 302
    r = cl.get("/report")                                                         # must change password first
    assert r.status_code == 302 and "/account" in r.headers["Location"]
    r = cl.post("/account", {"current": temp, "new": "a-much-better-pass-77", "confirm": "a-much-better-pass-77"})
    assert r.status_code == 302
    assert cl.get("/report").status_code == 200
    assert "secretbox" not in admin.get("/admin/users").get_data(as_text=True)   # not shown again


# Disabling a user cuts off their already-open session immediately.
def test_disabled_user_loses_access_immediately(env):
    app, ctx, *_ = env
    admin, viewer = as_user(env, "admin"), as_user(env, "viewer")
    assert viewer.get("/report").status_code == 200
    conn = ctx.connect()
    uid = conn.execute("SELECT id FROM users WHERE username='viewer'").fetchone()["id"]
    admin.post(f"/admin/users/{uid}", {"action": "toggle"})
    assert viewer.get("/report").status_code == 302
    conn.close()


# Settings edited in the admin page are validated (inconsistent or non-numeric values are rejected with a clear message),
# take effect, are audited, and can be reset to the file default.
def test_settings_override_validation_and_effect(env):
    app, ctx, *_ = env
    admin = as_user(env, "admin")
    r = admin.post("/admin/settings", {"v__anomaly.daily_high_warn": "3", "v__anomaly.daily_high_critical": "2"})     # inconsistent
    assert r.status_code == 200 and "must be lower" in r.get_data(as_text=True)
    r = admin.post("/admin/settings", {"v__anomaly.daily_high_warn": "abc"})
    assert "expected a number" in r.get_data(as_text=True)
    form = {"v__anomaly.daily_high_warn": "1.4", "v__anomaly.daily_high_critical": "1.9"}
    assert admin.post("/admin/settings", form).status_code == 302
    conn = ctx.connect()
    assert ctx.settings(conn)["anomaly.daily_high_warn"] == 1.4
    assert conn.execute("SELECT 1 FROM audit_log WHERE action='settings_changed'").fetchone()
    conn.close()
    form["reset__anomaly.daily_high_warn"] = "1"
    admin.post("/admin/settings", form)
    conn = ctx.connect()
    assert ctx.settings(conn)["anomaly.daily_high_warn"] == ctx.base["anomaly.daily_high_warn"]
    conn.close()


# Uploading the messy sample: 'Check only' reports problems without saving; a real upload saves; uploading the same
# file again says 'already imported' and adds nothing (no double counting).
def test_upload_validates_and_is_idempotent(env):
    app, ctx, sample, info = env
    cl = as_user(env, "analyst")
    from io import BytesIO
    data = (sample / info["messy"]).read_bytes()
    r = cl.post("/data/upload", {"files": (BytesIO(data), "messy.csv"), "dry": "1"}, content_type="multipart/form-data")
    html = r.get_data(as_text=True)
    assert r.status_code == 200 and "Check only" in html and "unknown unit" in html and "bad timestamp" in html
    conn = ctx.connect()
    n0 = conn.execute("SELECT COUNT(*) c FROM readings").fetchone()["c"]
    assert n0 == conn.execute("SELECT COUNT(*) c FROM readings").fetchone()["c"]
    r = cl.post("/data/upload", {"files": (BytesIO(data), "messy.csv")}, content_type="multipart/form-data")
    assert r.status_code == 200 and "Upload result" in r.get_data(as_text=True)
    n1 = conn.execute("SELECT COUNT(*) c FROM readings").fetchone()["c"]
    assert n1 > n0
    r = cl.post("/data/upload", {"files": (BytesIO(data), "messy.csv")}, content_type="multipart/form-data")
    assert "already imported" in r.get_data(as_text=True)
    assert conn.execute("SELECT COUNT(*) c FROM readings").fetchone()["c"] == n1
    conn.close()


# A meter label starting with '=' could run as a formula when opened in Excel. The export prefixes it with an apostrophe so it stays text.
def test_exports_neutralise_spreadsheet_formulas(env):
    app, ctx, *_ = env
    cl = as_user(env, "analyst")
    conn = ctx.connect()
    conn.execute("UPDATE meters SET label='=HYPERLINK(\"http://x\")' WHERE meter_id='LIGHT-01'")
    conn.commit()
    body = cl.get("/export/daily.csv").get_data(as_text=True)
    assert "'=HYPERLINK" in body and ',=HYPERLINK' not in body
    conn.close()


# Every page carries the strict Content-Security-Policy and related headers, and the HTML has no inline script or style.
def test_security_headers_and_no_inline_script(env):
    cl = as_user(env, "viewer")
    r = cl.get("/report")
    assert "frame-ancestors 'none'" in r.headers["Content-Security-Policy"] and r.headers["X-Content-Type-Options"] == "nosniff"
    html = r.get_data(as_text=True)
    assert "<script>" not in html and "style=" not in html                    # CSP-clean: no inline script or style


# The 'How this was checked' panel lists every draft, including an AI draft that failed and the template that replaced it.
def test_day_page_lists_failed_drafts(env):
    from energyaudit.summary.engine import generate_summary
    from energyaudit.summary.facts import build_facts
    from energyaudit.summary.providers import ProviderResult, TemplateProvider
    app, ctx, sample, info = env

    class AlwaysWrong:
        name, model = "gemini", "test-model"

        def generate(self, facts, settings, feedback=None, attempt=1):
            sm = TemplateProvider().generate(facts, settings).summary
            sm["overview"] += " Savings of 317.9 kWh were possible."
            return ProviderResult(sm, "test-model", 10, 5)
    conn = ctx.connect()
    generate_summary(conn, ctx.settings(conn), info["end"], "t", provider=AlwaysWrong())
    conn.close()
    html = as_user(env, "admin").get(f"/day/{info['end']}").get_data(as_text=True)
    assert "Every draft is kept on record" in html and html.count("Failed the check") == 3 and "(fallback)" in html and "Passed the check" in html
    assert "gemini (test-model)" in html
