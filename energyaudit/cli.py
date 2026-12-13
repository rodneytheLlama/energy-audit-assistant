"""Command-line interface:  python -m energyaudit <command>.   Run with --help for the list."""
# WHERE THIS FITS: the KEYBOARD entrance. Everything the website can do (and a few admin chores) can also be done
# by typing 'python -m energyaudit <command>'. Each command below is a small function named cmd_<name>.
# HOW IT IS ORGANISED: main() at the bottom lists the commands and their options; the matching cmd_ function
# does the work by calling the same modules the website uses (db, ingest, analysis, summary, auth).
# RETURN VALUES: every command returns 0 for success and non-zero for a problem, which scripts can test.
from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

from . import advice, auth, bills as billing, equipment as eqm, faults, meterreg, periodic, reports, sampledata, sampledata_uon, telemetry
from .analysis import BUILDING, analyse_all, analyse_days, days_to_refresh
from .db import Ctx, audit
from .ingest import import_csv, rebuild_days
from .settings import SPECS, SettingError, load_settings
from .summary.engine import generate_summary
from .summary.providers import make_provider

# The project folder (two levels above this file), used to locate docs/SETTINGS.md.
ROOT = Path(__file__).resolve().parent.parent


# Open the project 'context': where the settings file is and where the database lives.
def _ctx(a) -> Ctx:
    return Ctx.load(getattr(a, "config", None))


# init: build an empty database and, if --admin is given, create the first administrator with a temporary
# password (the person must choose a new one at first sign-in). Safe to run twice.
def cmd_init(a) -> int:
    ctx = _ctx(a)
    conn = ctx.connect()
    print(f"Database ready: {ctx.db_path}")
    if a.admin:
        if conn.execute("SELECT 1 FROM users WHERE username=?", (a.admin.lower(),)).fetchone():
            print(f"User '{a.admin}' already exists; nothing changed.")
        else:
            pw = a.password or auth.generate_password()
            auth.create_user(conn, a.admin, a.admin, pw, "admin", must_change=not a.password)
            print(f"Administrator '{a.admin}' created.\n  Temporary password: {pw}\n  You will be asked to choose a new one at first sign-in.")
    else:
        print("Next: python -m energyaudit init --admin <username>   to create the first administrator.")
    return 0


# import: check and file one or more meter CSV files, then re-measure only the days that changed.
# --dry-run checks without saving. A copy of each accepted file is kept in the uploads folder for audit.
def cmd_import(a) -> int:
    ctx = _ctx(a)
    conn = ctx.connect()
    s = ctx.settings(conn)
    changed: set[str] = set()
    rc = 0
    for f in a.files:
        p = Path(f)
        if not p.exists():
            print(f"{f}: file not found")
            rc = 1
            continue
        rep = import_csv(conn, s, p.read_bytes(), p.name, a.user, dry_run=a.dry_run)
        tag = "CHECK" if a.dry_run else rep.status.upper()
        print(f"[{tag}] {p.name}: {rep.rows_total} rows, {rep.rows_loaded} new, {rep.rows_replaced} replaced, "
              f"{rep.rows_unchanged} unchanged, {rep.rows_rejected} rejected")
        if rep.fatal:
            print(f"    {rep.fatal}")
            rc = 1 if rep.status != "duplicate_file" else rc
        for i in rep.issues:
            if i.severity != "info" or a.verbose:
                print(f"    - {i.severity:7} {i.kind} ×{i.count}  {i.meter_id or ''} {i.day or ''}  {i.detail}")
        if rep.ok and not a.dry_run:
            changed.update(rep.days_affected)
            dest = s.path("paths.uploads")
            dest.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(p, dest / f"{rep.import_id:05d}_{p.name}")
            audit(conn, a.user, "upload", p.name, {"cli": True, "import_id": rep.import_id})
            conn.commit()
    if changed and not a.no_analyse:
        todo = days_to_refresh(conn, s, changed)
        analyse_days(conn, s, todo)
        print(f"Analysed {len(todo)} day(s).")
    return rc


# analyse: throw away and re-do every day's measurements and flags (e.g. after changing a threshold).
def cmd_analyse(a) -> int:
    ctx = _ctx(a)
    conn = ctx.connect()
    s = ctx.settings(conn)
    done = analyse_all(conn, s)
    print(f"Analysed {len(done)} day(s).")
    return 0


# summarise: write verified daily summaries - for one day, for every day that lacks one (--missing), or for the
# latest day. Prints whether each was published and how many figures were checked.
def cmd_summarise(a) -> int:
    ctx = _ctx(a)
    conn = ctx.connect()
    s = ctx.settings(conn)
    prov = make_provider(s, a.provider)
    if a.day:
        days = [a.day]
    elif a.missing:
        days = [r["day"] for r in conn.execute(
            """SELECT d.day FROM daily_metrics d WHERE d.scope=? AND NOT EXISTS
               (SELECT 1 FROM summaries x WHERE x.day=d.day AND x.verified=1 AND x.mode='guarded') ORDER BY d.day""", (BUILDING,))]
        if a.limit:
            days = days[-a.limit:]
    else:
        d = reports.latest_day(conn)
        days = [d] if d else []
    for d in days:
        rec = generate_summary(conn, s, d, a.user, provider=prov, mode="guarded")
        if rec is None:
            print(f"{d}: no metrics")
            continue
        print(f"{d}: {'published' if rec['verified'] else 'NOT published'} · writer {rec['provider']} · attempts {rec['attempts']} · "
              f"{rec['n_numbers']} figures checked · {rec['n_unsupported']} unsupported" + (" · fell back to template" if rec["fallback_used"] else ""))
        for err in rec["verification"].get("provider_errors", []):
            print(f"    writer error: {err}")
        if a.show and rec["verified"]:
            sm = rec["summary"]
            print(f"\n  {sm['headline']}\n  {sm['overview']}\n  Data: {sm['data_quality']}\n")
    return 0


# report: print one day's headline figures and flags in the terminal; handy for a quick look without a browser.
def cmd_report(a) -> int:
    ctx = _ctx(a)
    conn = ctx.connect()
    s = ctx.settings(conn)
    day = a.day or reports.latest_day(conn)
    r = reports.day_report(conn, s, day) if day else None
    if r is None:
        print("No data for that day.")
        return 1
    m = r["m"]
    print(f"{r['date'].strftime('%A %d %B %Y')} · {s['building.name']}")
    print(f"  Energy {m['total_kwh']:,.1f} kWh" + (f"  (typical {m['baseline_kwh']:,.1f}, {m['vs_baseline_pct']:+.1f}%)" if m["baseline_kwh"] else "  (no baseline yet)"))
    print(f"  Peak   {m['peak_kw']:,.1f} kW at {m['peak_time_local']}   Coverage {m['coverage_pct']:.1f}%")
    for an in r["anomalies"]:
        print(f"  [{an['severity'].upper():8}] {an['message']}")
    if r["summary"]:
        print("\n" + r["summary"]["summary"]["overview"])
    return 0


# serve: start the website. Uses the 'waitress' production server if installed, otherwise Flask's built-in
# server (fine for trying things out, not for a busy deployment).
def cmd_serve(a) -> int:
    from .web import create_app
    ctx = _ctx(a)
    app = create_app(ctx=ctx)
    s = ctx.base
    host, port = a.host or s["web.host"], a.port or s["web.port"]
    print(f"Serving on http://{host}:{port}  (development server; see docs/ADMIN_GUIDE.md for production)")
    if getattr(a, "simulate", False):
        import threading
        from . import livesim
        stop = threading.Event()
        threading.Thread(target=livesim.run, args=(ctx, float(a.tick), stop), daemon=True).start()
        print(f"Live simulator running: one reading per meter every {a.tick:g} s (marked 'simulator' everywhere it appears).")
    try:
        from waitress import serve  # type: ignore
        serve(app, host=host, port=port)
    except ImportError:
        app.run(host=host, port=port, debug=False, threaded=True)
    return 0


# users: list, add, reset or unlock accounts. 'reset' sets a new random temporary password and clears any lock-out.
def cmd_users(a) -> int:
    ctx = _ctx(a)
    conn = ctx.connect()
    s = ctx.settings(conn)
    if a.action == "list":
        for u in conn.execute("SELECT username, display_name, role, active, last_login FROM users ORDER BY username"):
            print(f"{u['username']:20} {u['role']:10} {'active' if u['active'] else 'disabled':9} last sign-in: {u['last_login'] or 'never'}")
    elif a.action == "add":
        pw = a.password or auth.generate_password()
        probs = auth.password_problems(pw, s, a.username) if a.password else []
        if probs:
            print("; ".join(probs))
            return 1
        auth.create_user(conn, a.username, a.name or a.username, pw, a.role, must_change=not a.password)
        print(f"Created '{a.username}' ({a.role}). Temporary password: {pw}")
    elif a.action == "reset":
        pw = auth.generate_password()
        n = conn.execute("UPDATE users SET password_hash=?, must_change=1, failed_count=0, locked_until=NULL WHERE username=?", (auth.hash_password(pw), a.username)).rowcount
        conn.commit()
        print(f"New temporary password for '{a.username}': {pw}" if n else "No such user.")
    elif a.action == "unlock":
        conn.execute("UPDATE users SET failed_count=0, locked_until=NULL WHERE username=?", (a.username,))
        conn.commit()
        print("Unlocked.")
    return 0


# roles: list each role's permissions, or 'reset' to restore the three built-in roles to their defaults.
def cmd_roles(a) -> int:
    ctx = _ctx(a)
    conn = ctx.connect()
    if a.action == "reset":
        auth.seed_roles(conn, reset=True)
        print("Built-in roles restored to their default permissions.")
    else:
        for r in conn.execute("SELECT name, label FROM roles ORDER BY builtin DESC, name"):
            print(f"{r['name']:12} {r['label']}\n    " + ", ".join(sorted(auth.role_perms(conn, r["name"]))))
    return 0


# rebuild: run this after changing the building time zone. Every reading is re-labelled with its correct
# local day, then everything is re-measured.
def cmd_rebuild(a) -> int:
    ctx = _ctx(a)
    conn = ctx.connect()
    s = ctx.settings(conn)
    n = rebuild_days(conn, s)
    done = analyse_all(conn, s)
    print(f"Reassigned {n} reading(s) to their local day and re-analysed {len(done)} day(s).")
    return 0


# check: read settings.toml and report any mistake (typo, out-of-range value) without starting anything.
def cmd_check(a) -> int:
    try:
        s = load_settings(a.config)
    except SettingError as e:
        print(f"PROBLEM: {e}")
        return 1
    print(f"Settings OK ({s.source or 'built-in defaults'}).  Building: {s['building.name']} · time zone {s['building.timezone']} · "
          f"{s['data.interval_minutes']}-minute readings · {len(s.meter_seeds)} meter(s) described.")
    return 0


# bills: work with KPLC bill files from the keyboard. 'import' checks and files them (then rewrites the consolidated CSV),
# 'export' writes the consolidated CSV wherever you like, 'list' prints one month in the terminal.
def cmd_bills(a) -> int:
    ctx = _ctx(a)
    conn = ctx.connect()
    s = ctx.settings(conn)
    if a.action == "import":
        if not a.files:
            print("Give at least one bill file.")
            return 1
        rc = 0
        for f in a.files:
            p = Path(f)
            if not p.exists():
                print(f"{f}: file not found")
                rc = 1
                continue
            rep = billing.import_bills(conn, s, p.read_bytes(), p.name, a.user, dry_run=a.dry_run, register_unknown=a.register_unknown)
            tag = "CHECK" if a.dry_run else rep.status.upper()
            print(f"[{tag}] {p.name}: {rep.rows_total} bills, {rep.rows_loaded} new, {rep.rows_replaced} replaced, {rep.rows_unchanged} unchanged, {rep.rows_rejected} rejected")
            if rep.fatal:
                print(f"    {rep.fatal}")
                rc = 1 if rep.status != "duplicate_file" else rc
            for i in rep.issues:
                if i.severity != "info" or a.verbose:
                    print(f"    - {i.severity:7} {i.kind} ×{i.count}  {i.detail}")
            if rep.ok and not a.dry_run:
                dest = s.path("paths.uploads")
                dest.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(p, dest / f"{rep.import_id:05d}_{p.name}")
                audit(conn, a.user, "bills_upload", p.name, {"cli": True, "import_id": rep.import_id})
                conn.commit()
        if not a.dry_run:
            print(f"Consolidated CSV: {billing.export_consolidated(conn, s)}")
        return rc
    if a.action == "export":
        text = billing.consolidated_csv(conn, s, a.date_from, a.date_to)
        out = Path(a.out) if a.out else s.path("paths.exports") / "bills_consolidated.csv"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8", newline="")
        print(f"Wrote {out} ({text.count(chr(10)) - 1} bills)")
        return 0
    months = billing.bill_months(conn)
    month = a.month or (months[0] if months else None)
    for r in billing.bill_rows(conn, s, month) if month else []:
        flags = "; ".join(f[1] for f in r["flags"])
        print(f"{r['meter_id']:8} {r['account_no']:10} {r['period_start']}..{r['period_end']} {r['units_kwh']:>10,.0f} kWh  KES {r['total_amount'] or 0:>12,.0f}  {flags}")
    if not month:
        print("No bills stored yet.")
    return 0


# meters: the meter register from the keyboard: list, add one, remove one (asks you to repeat with --yes), or add many from a CSV.
def cmd_meters(a) -> int:
    ctx = _ctx(a)
    conn = ctx.connect()
    s = ctx.settings(conn)
    if a.action == "list":
        for m in conn.execute("SELECT * FROM meters ORDER BY meter_id"):
            print(f"{m['meter_id']:10} {m['kplc_account'] or '-':12} {m['meter_no'] or '-':14} {'total' if m['include_in_total'] else 'sub  '}  {m['label']}")
        return 0
    if a.action == "import":
        if not a.target or not Path(a.target).exists():
            print("Give the path of a meter list CSV (columns: meter_id, label, kplc_account, meter_no, location, include_in_total).")
            return 1
        n, errs = meterreg.import_meter_list(conn, s, Path(a.target).read_bytes())
        audit(conn, a.user, "meters_imported", Path(a.target).name, {"added": n, "problems": len(errs), "cli": True})
        conn.commit()
        print(f"Added {n} meter(s).")
        for e in errs:
            print(f"  ! {e}")
        return 0 if not errs else 1
    if not a.target:
        print("Give the meter ID.")
        return 1
    if a.action == "add":
        errs = meterreg.add_meter(conn, s, a.target, a.label or a.target, a.account or "", a.meter_no or "", a.location or "", not a.sub_meter)
        if errs:
            print("\n".join(errs))
            return 1
        audit(conn, a.user, "meter_added", a.target, {"account": a.account, "cli": True})
        conn.commit()
        print(f"Added meter {a.target}.")
        return 0
    if a.action == "remove":
        if conn.execute("SELECT 1 FROM meters WHERE meter_id=?", (a.target,)).fetchone() is None:
            print("No such meter.")
            return 1
        fp = meterreg.footprint(conn, a.target)
        print(f"{a.target}: {fp.readings:,} readings, {fp.bills} bills and {fp.flags} flags would be deleted.")
        if not a.yes:
            print("Nothing was removed. Repeat the command with --yes to remove it.")
            return 1
        days = meterreg.remove_meter(conn, s, a.target)
        audit(conn, a.user, "meter_removed", a.target, {"readings": fp.readings, "bills": fp.bills, "cli": True})
        conn.commit()
        analyse_days(conn, s, days_to_refresh(conn, s, days))
        print("Removed, and building totals re-measured.")
    return 0


# demo: the quickest way to try the system. Manufactures pretend files, imports them, analyses them, writes summaries for the
# latest days and (with --users) creates admin/analyst/viewer accounts with random passwords that are printed once.
# Two scenarios: 'uon' (default) = University of Nairobi Towers, 30 meters each with a KPLC account, KPLC-style bills plus
# recent smart-meter readings; 'science' = a tiny three-meter fixture kept only for quick experiments (the tests build their own copy).
def cmd_demo(a) -> int:
    ctx = _ctx(a)
    scenario = a.scenario
    out = Path(a.out or ("sample_data/uon_towers" if scenario == "uon" else "sample_data/science_building"))
    conn = ctx.connect()
    s = ctx.settings(conn)
    if scenario == "uon":
        info = sampledata_uon.generate(out)
        print(f"Generated {info['meters']} meters, {len(info['bill_files'])} months of KPLC bills and {len(info['meter_files'])} smart-meter files in {out}/.")
        if conn.execute("SELECT COUNT(*) c FROM meters").fetchone()["c"] == 0:
            n, errs = meterreg.import_meter_list(conn, s, (out / info["register"]).read_bytes())
            print(f"  registered {n} meters, each with its KPLC account")
        for f in info["bill_files"]:
            rep = billing.import_bills(conn, s, (out / f).read_bytes(), f, "demo")
            print(f"  imported bills {f}: {rep.rows_loaded} bills ({rep.status})")
        print(f"  consolidated CSV: {billing.export_consolidated(conn, s)}")
        files = info["meter_files"]
        if info.get("equipment") and conn.execute("SELECT COUNT(*) c FROM equipment").fetchone()["c"] == 0:
            added, upd, errs = eqm.import_list(conn, (out / info["equipment"]).read_bytes())
            print(f"  itemised equipment: {added} items" + (f" ({len(errs)} rows skipped)" if errs else ""))
    else:
        info = sampledata.generate(out, days=a.days)
        print(f"Generated {len(info['files'])} sample files in {out}/ ({info['start']} to {info['end']}, {info['events']} injected faults).")
        files = info["files"]
    for f in files:
        rep = import_csv(conn, s, (out / f).read_bytes(), f, "demo")
        print(f"  imported {f}: {rep.rows_loaded} readings ({rep.status})")
    done = analyse_all(conn, s)
    print(f"Analysed {len(done)} days.")
    if scenario == "uon":
        for f in info.get("telemetry_files", []):
            r = telemetry.import_telemetry_csv(conn, s, (out / f).read_bytes(), f, "demo")
            print(f"  imported measurements {f}: {r.rep.accepted} values" + (f", {r.rep.rejected} rejected" if r.rep.rejected else ""))
        res = faults.run(conn, s)
        print(f"Meter health check: {res['found']} finding(s) across {faults.counts(conn)['total']} meters.")
    last = reports.latest_day(conn)
    if last:
        prov = make_provider(s, "template" if not a.ai else None)
        for d in [r["day"] for r in conn.execute("SELECT day FROM daily_metrics WHERE scope=? ORDER BY day DESC LIMIT ?", (BUILDING, a.summaries))][::-1]:
            generate_summary(conn, s, d, "demo", provider=prov)
        print(f"Wrote summaries for the latest {a.summaries} days using the {prov.name} writer.")
    if a.users:
        for name, role in (("admin", "admin"), ("analyst", "analyst"), ("viewer", "viewer")):
            if conn.execute("SELECT 1 FROM users WHERE username=?", (name,)).fetchone():
                continue
            pw = auth.generate_password()
            auth.create_user(conn, name, name.capitalize(), pw, role, must_change=False)
            print(f"  demo user '{name}' ({role})  password: {pw}")
        print("Demo passwords are random and shown once. Delete demo users before real use.")
    return 0


# faults: run the faulty-meter checks now, or list what they found.
def cmd_faults(a) -> int:
    ctx = _ctx(a)
    conn = ctx.connect()
    s = ctx.settings(conn)
    if a.action == "run":
        res = faults.run(conn, s)
        print(f"{res['found']} finding(s): {res['new']} new, {res['reopened']} reopened, {res['cleared']} cleared.")
    h = faults.health(conn)
    c = faults.counts(conn)
    print(f"{c['faulty']} faulty, {c['suspect']} to check, {c['maintenance']} in maintenance, {c['ok']} healthy of {c['total']}.")
    for mid, v in sorted(h.items()):
        for f in v["faults"]:
            print(f"  {mid}  {f['severity']:<8} {f['title']}: {f['message']}")
    return 0


# telemetry: load measurement files (voltage, current, power factor ...).
def cmd_telemetry(a) -> int:
    ctx = _ctx(a)
    conn = ctx.connect()
    s = ctx.settings(conn)
    rc = 0
    for f in a.files:
        r = telemetry.import_telemetry_csv(conn, s, Path(f).read_bytes(), Path(f).name, a.user, dry_run=a.dry)
        if r.fatal:
            print(f"{f}: {r.fatal}")
            rc = 1
            continue
        print(f"{f}: {r.rep.accepted} valid, {r.rep.rejected} rejected" + (f" {r.rep.problems}" if r.rep.problems else "") + (" (check only)" if a.dry else ""))
    return rc


# period: print the weekly or monthly report.
def cmd_period(a) -> int:
    from datetime import date
    ctx = _ctx(a)
    conn = ctx.connect()
    s = ctx.settings(conn)
    avail = periodic.periods(conn, a.kind)
    if not avail:
        print("No analysed days yet.")
        return 1
    start = date.fromisoformat(a.start) if a.start else avail[0]
    rep = periodic.build(conn, s, a.kind, start)
    if rep is None:
        print("No data for that period.")
        return 1
    print(rep["label"])
    for p in rep["narrative"]:
        print(" ", p)
    if a.csv:
        Path(a.csv).write_text(periodic.csv_text(rep))
        print(f"CSV written to {a.csv}")
    return 0


# advice: print the ranked recommendations.
def cmd_advice(a) -> int:
    ctx = _ctx(a)
    conn = ctx.connect()
    s = ctx.settings(conn)
    for i, r in enumerate(advice.recommendations(conn, s), 1):
        print(f"{i}. {r['title']}: about {r['kwh_month']:.0f} kWh a month (KES {r['kes_month']:.0f}). {r['finding']}")
    return 0


# export-summaries: write every stored summary, every draft behind it and every checked figure to CSV files (for the write-up).
def cmd_export_summaries(a) -> int:
    from .summary.export import export_many
    ctx = _ctx(a)
    ctx.connect().close()           # opening applies any pending schema upgrade, so an older database can be exported too
    counts = export_many([("app", ctx.db_path)], a.out, label_like=a.label, days=(a.from_day, a.to_day) if a.from_day and a.to_day else None)
    print(f"Wrote to {a.out}: " + ", ".join(f"{k}.csv ({n} rows)" for k, n in counts.items()))
    return 0


# docs: regenerate docs/SETTINGS.md from the master settings list so the written reference can never drift
# from the code.
def cmd_docs(a) -> int:
    """Regenerate docs/SETTINGS.md from the settings table so the reference never drifts from the code."""
    lines = ["# Settings reference", "",
             "This file is generated from `energyaudit/settings.py` by `python -m energyaudit docs`. Do not edit it by hand; change the "
             "`Spec` entries in the code and regenerate.", "",
             "Settings live in `config/settings.toml`, in a table named for the first part of the key (`building.name` is `name` under `[building]`). "
             "Rows marked **console** can also be changed in Admin > Settings; a value changed there overrides the file.", ""]
    group = None
    for s in sorted(SPECS, key=lambda x: (list(dict.fromkeys(sp.group for sp in SPECS)).index(x.group))):
        if s.group != group:
            group = s.group
            lines += ["", f"## {group}", "", "| Setting | Default | Allowed | Where | What it does |", "|---|---|---|---|---|"]
        allowed = (", ".join(str(c) for c in s.choices) if s.choices else
                   f"{s.min:g} to {s.max:g}" if s.min is not None and s.max is not None else
                   {"bool": "true / false", "time": "HH:MM", "tz": "IANA zone name", "datelist": "ISO dates, comma-separated",
                    "weekdays": "0–6, comma-separated", "str": "text"}.get(s.type, s.type))
        default = s.default if s.default != "" else "(empty)"
        unit = f" {s.unit}" if s.unit else ""
        lines.append(f"| `{s.key}` | `{default}`{unit} | {allowed} | {'console + file' if s.ui else 'file only'} | {s.help} |")
    lines += ["", "## Meters", "", "Describe meters in `config/settings.toml` so they get friendly names and the right treatment from their first upload:", "",
              "```toml", "[meters.MAIN-01]", 'label = "Main incomer"', "include_in_total = true", "", "[meters.HVAC-01]", 'label = "HVAC plant"',
              "include_in_total = false   # a sub-meter: already inside the main meter's total", "```", "",
              "These values are used only when a meter is first seen. After that, rename meters and change what counts towards the total under Meters in the web app."]
    Path(a.out).write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Wrote {a.out}")
    return 0


# ---- The command menu ----
# Each add_parser() below declares one command, its --options, and which cmd_ function runs it.
def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="energyaudit", description="Energy audit assistant: smart-meter reports with verified summaries.")
    p.add_argument("--config", help="path to settings.toml (default: ./config/settings.toml or $ENERGYAUDIT_CONFIG)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init", help="create the database; optionally the first administrator")
    s.add_argument("--admin", metavar="USERNAME"); s.add_argument("--password", help="omit to generate a temporary one"); s.set_defaults(fn=cmd_init)
    s = sub.add_parser("import", help="validate and store meter CSV file(s), then analyse affected days")
    s.add_argument("files", nargs="+"); s.add_argument("--dry-run", action="store_true", help="check only; store nothing")
    s.add_argument("--no-analyse", action="store_true"); s.add_argument("--user", default="cli"); s.add_argument("-v", "--verbose", action="store_true"); s.set_defaults(fn=cmd_import)
    s = sub.add_parser("analyse", help="recompute metrics and anomalies for every day"); s.set_defaults(fn=cmd_analyse)
    s = sub.add_parser("summarise", help="write verified summaries")
    s.add_argument("--day"); s.add_argument("--missing", action="store_true", help="every day without a verified summary"); s.add_argument("--limit", type=int, help="with --missing: only the newest N")
    s.add_argument("--provider", choices=["auto", "claude", "gemini", "template", "simulated"]); s.add_argument("--show", action="store_true"); s.add_argument("--user", default="cli"); s.set_defaults(fn=cmd_summarise)
    s = sub.add_parser("report", help="print a day's figures and flags"); s.add_argument("--day"); s.set_defaults(fn=cmd_report)
    s = sub.add_parser("serve", help="start the web application"); s.add_argument("--host"); s.add_argument("--port", type=int)
    s.add_argument("--simulate", action="store_true", help="also run the built-in live-data simulator"); s.add_argument("--tick", type=float, default=5.0, help="seconds between simulated readings"); s.set_defaults(fn=cmd_serve)
    s = sub.add_parser("faults", help="faulty-meter checks: run them, or list findings"); s.add_argument("action", choices=["run", "list"], nargs="?", default="list"); s.set_defaults(fn=cmd_faults)
    s = sub.add_parser("telemetry", help="load measurement files (voltage, current, power factor ...)"); s.add_argument("files", nargs="+"); s.add_argument("--dry", action="store_true"); s.add_argument("--user", default="cli"); s.set_defaults(fn=cmd_telemetry)
    s = sub.add_parser("period", help="print a weekly or monthly report"); s.add_argument("kind", choices=["week", "month"]); s.add_argument("--start"); s.add_argument("--csv"); s.set_defaults(fn=cmd_period)
    s = sub.add_parser("advice", help="print the ranked energy-saving recommendations"); s.set_defaults(fn=cmd_advice)
    s = sub.add_parser("users", help="manage users"); s.add_argument("action", choices=["list", "add", "reset", "unlock"]); s.add_argument("username", nargs="?")
    s.add_argument("--role", default="viewer"); s.add_argument("--name"); s.add_argument("--password"); s.set_defaults(fn=cmd_users)
    s = sub.add_parser("roles", help="list roles, or reset the built-in ones"); s.add_argument("action", choices=["list", "reset"], nargs="?", default="list"); s.set_defaults(fn=cmd_roles)
    s = sub.add_parser("rebuild", help="after a time-zone change: reassign days and re-analyse"); s.set_defaults(fn=cmd_rebuild)
    s = sub.add_parser("check", help="validate the settings file"); s.set_defaults(fn=cmd_check)
    s = sub.add_parser("bills", help="KPLC bills: import files, export the consolidated CSV, or list a month")
    s.add_argument("action", choices=["import", "export", "list"]); s.add_argument("files", nargs="*")
    s.add_argument("--dry-run", action="store_true", help="check only; store nothing"); s.add_argument("--register-unknown", action="store_true", help="create a meter for any unknown account")
    s.add_argument("--user", default="cli"); s.add_argument("-v", "--verbose", action="store_true")
    s.add_argument("--out", help="export: where to write the CSV"); s.add_argument("--from", dest="date_from"); s.add_argument("--to", dest="date_to"); s.add_argument("--month", help="list: YYYY-MM")
    s.set_defaults(fn=cmd_bills)
    s = sub.add_parser("meters", help="the meter register: list, add, remove, or import a list")
    s.add_argument("action", choices=["list", "add", "remove", "import"]); s.add_argument("target", nargs="?", help="meter ID (add/remove) or CSV path (import)")
    s.add_argument("--label"); s.add_argument("--account", help="KPLC account number"); s.add_argument("--meter-no"); s.add_argument("--location")
    s.add_argument("--sub-meter", action="store_true", help="add: does not count towards the building total"); s.add_argument("--yes", action="store_true", help="remove: confirm")
    s.add_argument("--user", default="cli"); s.set_defaults(fn=cmd_meters)
    s = sub.add_parser("demo", help="generate sample data, import it and analyse it")
    s.add_argument("--scenario", choices=["uon", "science"], default="uon", help="uon = University of Nairobi Towers (default); science = tiny three-meter test fixture")
    s.add_argument("--out", help="folder for the generated files"); s.add_argument("--days", type=int, default=120, help="science scenario only"); s.add_argument("--summaries", type=int, default=30)
    s.add_argument("--users", action="store_true", help="also create demo admin/analyst/viewer accounts"); s.add_argument("--ai", action="store_true", help="use the configured writer instead of the template")
    s.set_defaults(fn=cmd_demo)
    s = sub.add_parser("export-summaries", help="write stored summaries, drafts and checked figures to CSV files")
    s.add_argument("--out", default="summary_export"); s.add_argument("--label", help="only summaries whose created_by matches (SQL LIKE)")
    s.add_argument("--from-day", dest="from_day"); s.add_argument("--to-day", dest="to_day"); s.set_defaults(fn=cmd_export_summaries)
    s = sub.add_parser("docs", help="regenerate docs/SETTINGS.md from the code"); s.add_argument("--out", default=str(ROOT / "docs" / "SETTINGS.md")); s.set_defaults(fn=cmd_docs)

    # Run the chosen command. Settings errors become a friendly message (exit code 2); Ctrl+C exits quietly.
    a = p.parse_args(argv)
    if a.cmd == "users" and a.action in ("add", "reset", "unlock") and not a.username:
        p.error("username required")
    try:
        return a.fn(a)
    except SettingError as e:
        print(f"Settings problem: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
