"""Pages added for the second round: welcome dashboard, meter details and health, equipment, analytics, reports, live readings, device keys."""
# WHERE THIS FITS: app.py holds the original pages. These routes are registered into the same app by register(), with the same
# permission decorator (need) and audit log (log), so every page here follows the same rules: signed in, holds the key, CSRF ticket on
# every form. Only /api/v1/readings is different: devices cannot hold a browser session, so it takes a device key instead.
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

from flask import Response, abort, flash, g, jsonify, redirect, render_template, request, url_for

from .. import advice, auth, charts, dashboard as dash, equipment as eqm, faults, fmt, meterreg, periodic, telemetry
from ..analysis import BUILDING, analyse_all, analyse_days
from ..db import now_iso
from ..timeutil import day_bounds, fmt_utc, parse_utc


def register(app, ctx, need, log, valid_day) -> None:

    # ---------------------------------------------------------------- welcome dashboard
    @app.get("/home")
    @need("dashboard.view")
    def dashboard():
        d = dash.build(g.conn, g.s, day=request.args.get("day"))
        name = (g.user["display_name"] or g.user["username"]).split(" ")[0]
        return render_template("dashboard.html", d=d, first=name, charts=charts)

    @app.get("/home/data")
    @need("dashboard.view")
    def dashboard_data():
        """The figures behind the dashboard for one day, as JSON. The date controls fetch this and animate the page into it.
        An unknown or badly written date shows the nearest available day (or the newest), never an error."""
        d = dash.build(g.conn, g.s, day=request.args.get("day"))
        if not d["has_data"]:
            return jsonify({"has_data": False}), 200
        resp = jsonify(dash.payload(d))
        resp.headers["Cache-Control"] = "no-store"
        return resp

    # ---------------------------------------------------------------- meter details
    def _meter_or_404(mid: str):
        m = g.conn.execute("SELECT * FROM meters WHERE meter_id=?", (mid,)).fetchone()
        if m is None:
            abort(404)
        return m

    @app.route("/meters/<mid>", methods=["GET", "POST"])
    @need("meters.view")
    def meter_detail(mid):
        m = _meter_or_404(mid)
        if request.method == "POST":
            if "meters.edit" not in g.perms:
                abort(403)
            f = request.form
            label = f.get("label", "").strip()[:80] or m["label"]
            account, meter_no, location = f.get("kplc_account", "").strip(), f.get("meter_no", "").strip(), f.get("location", "").strip()[:80]
            inc = 1 if f.get("include") == "1" else 0
            errs = meterreg.problems(g.conn, mid, label, account, meter_no, current_id=mid)
            ex, e2 = meterreg.clean_extra({k: f.get(k, "") for k in meterreg.EXTRA_FIELDS if k in f})
            errs += e2
            if errs:
                for e in errs:
                    flash(e, "warn")
                return redirect(url_for("meter_detail", mid=mid))
            g.conn.execute("UPDATE meters SET label=?, include_in_total=?, kplc_account=?, meter_no=?, location=? WHERE meter_id=?",
                           (label, inc, account or None, meter_no or None, location or None, mid))
            meterreg.update_details(g.conn, mid, {k: f.get(k, "") for k in meterreg.EXTRA_FIELDS if k in f})
            log("meter_edited", mid, {"label": [m["label"], label], "details": sorted(ex)})
            g.conn.commit()
            if inc != m["include_in_total"]:
                analyse_all(g.conn, g.s)
                flash("Meter saved. Building totals were recalculated for every day.", "ok")
            else:
                flash("Meter saved.", "ok")
            return redirect(url_for("meter_detail", mid=mid))
        h = faults.health(g.conn).get(mid, {"state": "ok", "faults": []})
        items = eqm.all_items(g.conn, meter=mid)
        params = telemetry.parameters(g.conn)
        latest = telemetry.latest_values(g.conn, mid)
        end = telemetry.chart_end(g.conn, mid)
        figs = []
        if end:
            lo = end - timedelta(hours=48)
            for key, tol in (("voltage_v", None), ("current_a", None), ("power_factor", None)):
                if key in params:
                    pts = telemetry.series(g.conn, mid, key, lo, end + timedelta(minutes=1))
                    nominal = float(m["rated_voltage_v"] or (g.s["faults.nominal_voltage_3ph"] if (m["phases"] or 3) == 3 else g.s["faults.nominal_voltage_1ph"]))
                    guide = (nominal * (1 - float(g.s["faults.voltage_tolerance_pct"]) / 100), nominal * (1 + float(g.s["faults.voltage_tolerance_pct"]) / 100)) if key == "voltage_v" else None
                    figs.append({"key": key, "label": params[key]["label"], "chart": charts.line_chart(pts, lo, end + timedelta(minutes=1), g.s.tz, params[key]["unit"] or "", f"{params[key]['label']} for {mid}, last 48 hours", guide, 2 if key == "power_factor" else 1, 6)})
        days = [dict(r, n_critical=0, n_warning=0) for r in g.conn.execute("SELECT day, day_type, total_kwh, baseline_kwh, peak_kw, coverage_pct FROM daily_metrics WHERE scope=? ORDER BY day DESC LIMIT 30", (mid,))][::-1]
        last_checked = g.conn.execute("SELECT value FROM meta WHERE key='faults_checked_at'").fetchone()
        return render_template("meter_detail.html", m=m, h=h, items=items, params=params, latest=latest, figs=figs, cov=eqm.inventory_coverage(g.conn, mid),
                               trend=charts.trend_chart(days, None) if days else None, types=meterreg.METER_TYPES, statuses=meterreg.STATUSES,
                               checks=faults.CHECKS, checked=last_checked["value"] if last_checked else None, total_kw=sum(i["wk_kwh"] for i in items))

    # ---------------------------------------------------------------- meter health (faulty-meter detection)
    @app.get("/meters/health")
    @need("faults.view")
    def meter_health():
        h = faults.health(g.conn)
        state = request.args.get("state", "")
        labels = {r["meter_id"]: (r["label"], r["location"]) for r in g.conn.execute("SELECT meter_id, label, location FROM meters")}
        rows = [dict(meter_id=k, label=labels[k][0], location=labels[k][1], **v) for k, v in h.items() if v["state"] in ("faulty", "suspect", "maintenance")]
        rows.sort(key=lambda r: ({"faulty": 0, "suspect": 1, "maintenance": 2}[r["state"]], r["meter_id"]))
        if state in ("faulty", "suspect", "maintenance"):
            rows = [r for r in rows if r["state"] == state]
        checked = g.conn.execute("SELECT value FROM meta WHERE key='faults_checked_at'").fetchone()
        return render_template("meter_health.html", rows=rows, counts=faults.counts(g.conn), checks=faults.CHECKS, state=state, checked=checked["value"] if checked else None)

    @app.post("/meters/health/run")
    @need("faults.manage")
    def meter_health_run():
        res = faults.run(g.conn, g.s)
        log("faults_checked", None, res)
        g.conn.commit()
        flash(f"Checked every meter: {res['found']} finding{'' if res['found'] == 1 else 's'} ({res['new']} new, {res['cleared']} cleared).", "ok")
        return redirect(url_for("meter_health"))

    @app.post("/meters/faults/<int:fid>/ack")
    @need("faults.manage")
    def fault_ack(fid):
        f = g.conn.execute("SELECT * FROM meter_faults WHERE id=?", (fid,)).fetchone()
        if f is None:
            abort(404)
        note = request.form.get("note", "").strip()[:300]
        g.conn.execute("UPDATE meter_faults SET status='acknowledged', ack_by=?, ack_at=?, ack_note=? WHERE id=?", (g.user["username"], now_iso(), note or None, fid))
        log("fault_acknowledged", f["meter_id"], {"check": f["check_id"], "note": note})
        g.conn.commit()
        flash("Marked as reviewed. It stays on the list until the meter checks out again.", "ok")
        return redirect(request.form.get("back") if (request.form.get("back") or "").startswith("/") and not (request.form.get("back") or "").startswith("//") else url_for("meter_health"))

    @app.post("/meters/<mid>/status")
    @need("faults.manage")
    def meter_status(mid):
        m = _meter_or_404(mid)
        st = request.form.get("status", "")
        if st not in meterreg.STATUSES:
            abort(400, "Unknown status.")
        g.conn.execute("UPDATE meters SET status=? WHERE meter_id=?", (st, mid))
        log("meter_status", mid, {"from": m["status"], "to": st})
        g.conn.commit()
        flash(f"{mid} is now marked {st}.", "ok")
        return redirect(url_for("meter_detail", mid=mid))

    # ---------------------------------------------------------------- equipment
    def _eq_or_404(eid: str):
        e = g.conn.execute("SELECT e.*, m.label meter_label FROM equipment e LEFT JOIN meters m ON m.meter_id=e.meter_id WHERE equipment_id=?", (eid,)).fetchone()
        if e is None:
            abort(404)
        return dict(e)

    @app.get("/equipment")
    @need("equipment.view")
    def equipment_page():
        cat, meter, q = request.args.get("category", ""), request.args.get("meter", ""), request.args.get("q", "").strip()[:60]
        allitems = eqm.all_items(g.conn)
        items = eqm.all_items(g.conn, category=cat or None, meter=meter or None, q=q or None)
        cats = eqm.category_totals(allitems)
        shown = items[:300]
        meters = g.conn.execute("SELECT meter_id, label FROM meters ORDER BY meter_id").fetchall()
        return render_template("equipment.html", items=shown, n_items=len(items), cats=cats, cat=cat, meter=meter, q=q, categories=eqm.CATEGORIES, profiles=eqm.PROFILES, meters=meters,
                               totals={"items": len(allitems), "units": sum(i["qty"] for i in allitems), "kw": sum(i["installed_kw"] for i in allitems),
                                       "kwh": sum(i["wk_kwh"] for i in allitems), "monitored": sum(1 for i in allitems if i["monitored"])},
                               bars=charts.hbars([{"label": c["category"], "value": c["wk_kwh"], "pct": c["share_pct"]} for c in cats]))

    @app.post("/equipment/add")
    @need("equipment.edit")
    def equipment_add():
        errs = eqm.save(g.conn, request.form.to_dict())
        if errs:
            for e in errs:
                flash(e, "warn")
            return redirect(url_for("equipment_page") + "#add")
        eid = request.form["equipment_id"].strip()
        log("equipment_added", eid, {"name": request.form.get("name")})
        g.conn.commit()
        flash(f"Added {eid}.", "ok")
        return redirect(url_for("equipment_detail", eid=eid))

    @app.post("/equipment/import")
    @need("equipment.edit")
    def equipment_import():
        f = request.files.get("file")
        if not f or not f.filename:
            flash("Choose a CSV file.", "warn")
            return redirect(url_for("equipment_page") + "#add")
        a, u, errs = eqm.import_list(g.conn, f.read(3_000_000))
        log("equipment_imported", f.filename[:120], {"added": a, "updated": u, "problems": len(errs)})
        g.conn.commit()
        flash(f"Equipment list read: {a} added, {u} updated" + (f", {len(errs)} row(s) skipped." if errs else "."), "ok" if (a or u) else "warn")
        for e in errs[:12]:
            flash(e, "warn")
        return redirect(url_for("equipment_page"))

    @app.get("/equipment/<eid>")
    @need("equipment.view")
    def equipment_detail(eid):
        e = _eq_or_404(eid)
        rate = advice.energy_rate(g.conn, g.s)["kes_per_kwh"]
        ref = g.conn.execute("SELECT MAX(day) d FROM daily_metrics WHERE scope=?", (BUILDING,)).fetchone()["d"]
        d0 = date.fromisoformat(ref) if ref else datetime.now(g.s.tz).date()
        lo, hi = day_bounds(d0, g.s.tz)
        est_wk = [(lo + timedelta(minutes=30 * i), v) for i, v in enumerate(eqm.est_curve(e, True))]
        est_we = [(lo + timedelta(minutes=30 * i), v) for i, v in enumerate(eqm.est_curve(e, False))]
        daily = {"wk": eqm.est_daily_kwh(e, True), "we": eqm.est_daily_kwh(e, False), "standby_wk": eqm.est_standby_kwh(e, True)}
        month = eqm.month_kwh(e, d0.year, d0.month)
        params = telemetry.parameters(g.conn)
        latest = telemetry.latest_values(g.conn, eid) if e["monitored"] else {}
        figs, measured_day = [], None
        if e["monitored"] and latest:
            end = telemetry.chart_end(g.conn, eid)
            lo2 = end - timedelta(hours=24)
            for key in ("kw", "voltage_v", "current_a", "power_factor"):
                if key in params:
                    figs.append({"key": key, "label": params[key]["label"], "unit": params[key]["unit"],
                                 "chart": charts.line_chart(telemetry.series(g.conn, eid, key, lo2, end + timedelta(minutes=1)), lo2, end + timedelta(minutes=1), g.s.tz, params[key]["unit"] or "", f"{params[key]['label']}, last 24 hours", None, 2 if key == "power_factor" else 1, 3)})
            kw = telemetry.series(g.conn, eid, "kw", lo2, end + timedelta(minutes=1))
            measured_day = sum(v for _, v in kw) * 0.5 if kw else None
        sib = eqm.all_items(g.conn, meter=e["meter_id"]) if e["meter_id"] else []
        meter_total = sum(i["wk_kwh"] for i in sib) or 0
        return render_template("equipment_detail.html", e=e, est_chart=charts.line_chart(est_wk, lo, hi, g.s.tz, "kW", f"Estimated power through a weekday: {e['name']}", None, 2, 3),
                               est_chart_we=charts.line_chart(est_we, lo, hi, g.s.tz, "kW", "Estimated power through a weekend day", None, 2, 3), daily=daily, month=month, rate=rate,
                               installed=e["qty"] * e["rated_w"] / 1000, figs=figs, latest=latest, params=params, measured_day=measured_day,
                               sib_share=(daily["wk"] / meter_total * 100) if meter_total else None, categories=eqm.CATEGORIES, profiles=eqm.PROFILES,
                               meters=g.conn.execute("SELECT meter_id, label FROM meters ORDER BY meter_id").fetchall(), siblings=[i for i in sib if i["equipment_id"] != eid][:12])

    @app.post("/equipment/<eid>/save")
    @need("equipment.edit")
    def equipment_save(eid):
        _eq_or_404(eid)
        f = request.form.to_dict()
        f["equipment_id"] = eid
        f["monitored"] = "1" if request.form.get("monitored") == "1" else "0"
        errs = eqm.save(g.conn, f, current_id=eid)
        if errs:
            for e in errs:
                flash(e, "warn")
        else:
            log("equipment_edited", eid, {"name": f.get("name")})
            g.conn.commit()
            flash("Equipment saved.", "ok")
        return redirect(url_for("equipment_detail", eid=eid))

    @app.post("/equipment/<eid>/delete")
    @need("equipment.edit")
    def equipment_delete(eid):
        _eq_or_404(eid)
        if request.form.get("confirm", "").strip() != eid:
            flash("Type the equipment ID exactly to delete it.", "warn")
            return redirect(url_for("equipment_detail", eid=eid))
        g.conn.execute("DELETE FROM equipment WHERE equipment_id=?", (eid,))
        g.conn.execute("DELETE FROM measurements WHERE source=?", (eid,))
        g.conn.execute("DELETE FROM live_samples WHERE source=?", (eid,))
        log("equipment_deleted", eid)
        g.conn.commit()
        flash(f"{eid} deleted.", "ok")
        return redirect(url_for("equipment_page"))

    # ---------------------------------------------------------------- analytics and advice
    @app.get("/analytics")
    @need("analytics.view")
    def analytics():
        ov = advice.overview(g.conn, g.s)
        hm = ov["heatmap"]
        rows = [{"label": r["name"], "sub": f"{r['meter_label'] or r['area'] or ''} · peaks {r['peak_time']}", "value": r["month_kwh"], "pct": r["share_pct"]} for r in ov["top"]]
        cats = [{"label": c["category"], "value": c["wk_kwh"] * 30.4, "pct": c["share_pct"]} for c in ov["categories"]]
        days = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
        when = None
        if hm:
            when = {"chart": charts.heatmap(hm["grid"], hm["max"]), "peak": f"{days[hm['peak']['weekday']]} around {hm['peak']['hour']:02d}:00 ({fmt.num(hm['peak']['kw'], 0)} kW)",
                    "night": hm["night_kw"], "day": hm["day_kw"], "range": f"{fmt.long_date(date.fromisoformat(hm['from']))} to {fmt.long_date(date.fromisoformat(hm['to']))}"}
        return render_template("analytics.html", ov=ov, top_bars=charts.hbars(rows), cat_bars=charts.hbars(cats), when=when)

    # ---------------------------------------------------------------- weekly and monthly reports
    @app.get("/reports")
    @need("reports.view")
    def reports_page():
        kind = "month" if request.args.get("kind") == "month" else "week"
        avail = periodic.periods(g.conn, kind)
        if not avail:
            return render_template("empty.html")
        s = request.args.get("start", "")
        try:
            start = date.fromisoformat(s) if s else avail[0]
        except ValueError:
            abort(404)
        rep = periodic.build(g.conn, g.s, kind, start)
        if rep is None:
            abort(404)
        trend = charts.trend_chart([dict(d) for d in rep["days"]], None)
        return render_template("reports.html", r=rep, kind=kind, avail=avail[:12], trend=trend, bars=charts.hbars([{"label": c["category"], "value": c["wk_kwh"], "pct": c["share_pct"]} for c in rep["categories"]]),
                               leaders=charts.hbars([{"label": l["label"], "sub": l["location"] or "", "value": l["kwh"], "pct": l["share_pct"]} for l in rep["leaders"]]))

    @app.get("/reports.csv")
    @need("reports.view", "export.csv")
    def reports_csv():
        kind = "month" if request.args.get("kind") == "month" else "week"
        try:
            start = date.fromisoformat(request.args.get("start", ""))
        except ValueError:
            abort(404)
        rep = periodic.build(g.conn, g.s, kind, start)
        if rep is None:
            abort(404)
        log("report_exported", f"{kind} {rep['start']}")
        g.conn.commit()
        return Response(periodic.csv_text(rep), mimetype="text/csv", headers={"Content-Disposition": f'attachment; filename="energy-{kind}-{rep["start"]}.csv"'})

    # ---------------------------------------------------------------- live readings
    def _live_sources():
        rows = [dict(r) for r in g.conn.execute("SELECT meter_id id, label name, 'Meter' kind FROM meters WHERE COALESCE(status,'active')!='decommissioned' ORDER BY meter_id")]
        rows += [dict(r) for r in g.conn.execute("SELECT equipment_id id, name, 'Equipment' kind FROM equipment WHERE monitored=1 ORDER BY equipment_id")]
        return rows

    def _live_charts(source: str):
        params = telemetry.parameters(g.conn)
        latest = telemetry.latest_values(g.conn, source)
        if not latest:
            return [], None
        end = max(parse_utc(v["ts_utc"]) for v in latest.values())
        span = timedelta(minutes=int(request.args.get("minutes", 90)) if request.args.get("minutes", "90").isdigit() else 90)
        lo = end - span
        figs = []
        for key in ("kw", "voltage_v", "current_a", "power_factor"):
            if key in params:
                figs.append({"key": key, "label": params[key]["label"], "chart": charts.line_chart(telemetry.series(g.conn, source, key, lo, end + timedelta(seconds=30)), lo, end + timedelta(seconds=30), g.s.tz, params[key]["unit"] or "",
                                                                                                    f"{params[key]['label']}, last {int(span.total_seconds() // 60)} minutes", None, 2 if key == "power_factor" else 1, 1)})
        return figs, end

    @app.get("/live")
    @need("live.view")
    def live_page():
        sources = _live_sources()
        source = request.args.get("source") or (sources[0]["id"] if sources else "")
        if source and source not in {s_["id"] for s_ in sources}:
            abort(404)
        figs, end = _live_charts(source) if source else ([], None)
        stats = g.conn.execute("SELECT COUNT(*) n, MAX(ts_utc) last, MAX(origin) origin FROM live_samples").fetchone()
        return render_template("live.html", sources=sources, source=source, params=telemetry.parameters(g.conn), figs=figs, end=end, stats=stats, bl=telemetry.building_live(g.conn, g.s))

    @app.get("/live/charts")
    @need("live.view")
    def live_charts():
        source = request.args.get("source", "")
        figs, _ = _live_charts(source)
        return render_template("_live_charts.html", figs=figs)

    @app.get("/api/live/snapshot")
    @need("live.view")
    def live_snapshot():
        source = request.args.get("source", "")
        now = datetime.now(timezone.utc)
        params = telemetry.parameters(g.conn)
        lv = telemetry.latest_values(g.conn, source)
        out = {}
        for k, p in params.items():
            if k in lv:
                age = (now - parse_utc(lv[k]["ts_utc"])).total_seconds()
                out[k] = {"value": round(lv[k]["value"], p["decimals"]), "age_s": int(age), "live": lv[k]["live"]}
        bl = telemetry.building_live(g.conn, g.s, now)
        return jsonify({"source": source, "values": out, "building": bl, "server_time": fmt_utc(now)})

    # ---------------------------------------------------------------- device intake (no browser session: a device key instead)
    @app.post("/api/v1/readings")
    def api_readings():
        tok = request.headers.get("Authorization", "")
        tok = tok[7:].strip() if tok.lower().startswith("bearer ") else request.headers.get("X-Api-Key", "")
        row = telemetry.check_token(g.conn, tok)
        if row is None:
            return jsonify({"error": "A valid device key is needed (Authorization: Bearer <key>)."}), 401
        try:
            payload = request.get_json(force=True, silent=False)
        except Exception:
            return jsonify({"error": "The body must be JSON: one object or a list of {source, ts, values}."}), 400
        rep = telemetry.ingest_live(g.conn, g.s, payload, origin="device")
        last = g.conn.execute("SELECT value FROM meta WHERE key='live_last_rollup'").fetchone()
        now = datetime.now(timezone.utc)
        if not last or (now - parse_utc(last["value"])).total_seconds() >= 60:
            g.conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('live_last_rollup',?)", (fmt_utc(now),))
            res = telemetry.rollup_live(g.conn, g.s, now)
            done = telemetry.finished_days(res["days"], g.s, now)
            if done:
                analyse_days(g.conn, g.s, done)
        g.conn.commit()
        return jsonify({"accepted": rep.accepted, "rejected": rep.rejected, "problems": rep.problems, "examples": rep.examples}), (200 if rep.accepted else 422)

    # ---------------------------------------------------------------- measurement files
    @app.post("/data/telemetry")
    @need("data.upload")
    def telemetry_upload():
        files = [f for f in request.files.getlist("files") if f and f.filename]
        if not files:
            flash("Choose at least one CSV file of measurements.", "warn")
            return redirect(url_for("data"))
        dry = request.form.get("dry") == "1"
        for f in files[:10]:
            raw = f.read(int(g.s["csv.max_upload_mb"]) * 1024 * 1024 + 1)
            if len(raw) > int(g.s["csv.max_upload_mb"]) * 1024 * 1024:
                flash(f"{f.filename}: too large.", "warn")
                continue
            r = telemetry.import_telemetry_csv(g.conn, g.s, raw, f.filename.rsplit("/", 1)[-1][:120], g.user["username"], dry_run=dry)
            if r.fatal:
                flash(f"{f.filename}: {r.fatal}", "warn")
                continue
            msg = f"{f.filename}: {'checked' if dry else 'stored'} {r.rep.accepted:,} measurements from {len(r.rep.sources):,} sources" if not dry else f"{f.filename}: {r.rep.accepted:,} measurements are valid"
            if r.rep.rejected:
                msg += f"; {r.rep.rejected:,} rejected (" + "; ".join(f"{k}: {r.rep.examples[k]}" for k in list(r.rep.examples)[:2]) + ")"
            if r.ignored_columns:
                msg += f"; ignored columns: {', '.join(r.ignored_columns[:5])}"
            flash(msg + ".", "warn" if (r.rep.rejected or r.ignored_columns) else "ok")
            if not dry:
                log("telemetry_imported", f.filename[:120], {"accepted": r.rep.accepted, "rejected": r.rep.rejected})
        g.conn.commit()
        return redirect(url_for("data"))

    # ---------------------------------------------------------------- admin: device keys and recorded quantities
    @app.get("/admin/live")
    @need("admin.live")
    def admin_live():
        toks = g.conn.execute("SELECT * FROM api_tokens ORDER BY id DESC").fetchall()
        stats = g.conn.execute("SELECT COUNT(*) n, MAX(ts_utc) last FROM live_samples").fetchone()
        new = request.args.get("new")
        return render_template("admin_live.html", toks=toks, params=telemetry.parameters(g.conn, enabled_only=False), stats=stats, base=request.host_url.rstrip("/"))

    @app.post("/admin/live/token")
    @need("admin.live")
    def admin_live_token():
        name = request.form.get("name", "").strip()
        if not name:
            flash("Give the key a name, such as 'Level 5 gateway'.", "warn")
            return redirect(url_for("admin_live"))
        tok = telemetry.make_token(g.conn, name, g.user["username"])
        log("device_key_created", name[:60])
        g.conn.commit()
        flash("Key created. Copy it now: it is shown only once.", "ok")
        flash(f"KEY:{tok}", "key")
        return redirect(url_for("admin_live"))

    @app.post("/admin/live/token/<int:tid>/revoke")
    @need("admin.live")
    def admin_live_revoke(tid):
        g.conn.execute("UPDATE api_tokens SET active=0 WHERE id=?", (tid,))
        log("device_key_revoked", str(tid))
        g.conn.commit()
        flash("Key revoked. Devices using it will be refused.", "ok")
        return redirect(url_for("admin_live"))

    @app.post("/admin/live/param")
    @need("admin.live")
    def admin_live_param():
        f = request.form
        key = f.get("key", "").strip().lower()
        if not telemetry.KEY_RE.match(key):
            flash("The key must be lower-case letters, digits and underscore, starting with a letter (for example thd_pct).", "warn")
            return redirect(url_for("admin_live"))
        if g.conn.execute("SELECT 1 FROM parameters WHERE key=?", (key,)).fetchone():
            flash(f"{key} already exists.", "warn")
            return redirect(url_for("admin_live"))

        def num(name):
            v = f.get(name, "").strip()
            try:
                return float(v) if v else None
            except ValueError:
                return None
        label = f.get("label", "").strip()[:40]
        if not label:
            flash("Give it a label such as 'Total harmonic distortion'.", "warn")
            return redirect(url_for("admin_live"))
        g.conn.execute("INSERT INTO parameters(key,label,unit,decimals,min_value,max_value,enabled,builtin,sort,description) VALUES(?,?,?,?,?,?,1,0,100,?)",
                       (key, label, f.get("unit", "").strip()[:12], int(num("decimals") or 1), num("min_value"), num("max_value"), f.get("description", "").strip()[:200]))
        log("parameter_added", key, {"label": label})
        g.conn.commit()
        flash(f"{label} is now recorded. Files and the live feed can include a column or value called {key}.", "ok")
        return redirect(url_for("admin_live"))

    @app.post("/admin/live/param/<key>/toggle")
    @need("admin.live")
    def admin_live_param_toggle(key):
        p = g.conn.execute("SELECT * FROM parameters WHERE key=?", (key,)).fetchone()
        if p is None:
            abort(404)
        g.conn.execute("UPDATE parameters SET enabled=? WHERE key=?", (0 if p["enabled"] else 1, key))
        log("parameter_toggled", key, {"enabled": not p["enabled"]})
        g.conn.commit()
        return redirect(url_for("admin_live"))
