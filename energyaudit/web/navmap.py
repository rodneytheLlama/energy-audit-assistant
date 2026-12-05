"""One place that says how the website is organised: the top bar, the tabs under it, and where "Back" goes.
WHERE THIS FITS: app.py's context processor calls build() on every page. Templates only draw what it returns, so adding a page means adding
one line here. Each tab is shown only if the signed-in user holds the key (permission) for it."""
from __future__ import annotations

# Top bar: (key, label, landing endpoint, permission that shows it, endpoints that belong to it)
SECTIONS = [
    ("home", "Home", "dashboard", "dashboard.view", {"dashboard", "account", "help_page"}),
    ("reports", "Reports", "home", "dashboard.view", {"home", "day_view", "history", "anomalies", "reports_page", "reports_csv"}),
    ("meters", "Meters", "meters", "meters.view", {"meters", "meter_detail", "meter_remove", "meter_health", "live_page"}),
    ("equipment", "Equipment", "equipment_page", "equipment.view", {"equipment_page", "equipment_detail", "analytics"}),
    ("bills", "Bills", "bills_page", "bills.view", {"bills_page"}),
    ("data", "Data", "data", "data.view", {"data", "import_detail", "quality"}),
    ("admin", "Admin", "admin_home", "admin.any", {"admin_home", "admin_users", "admin_roles", "admin_settings", "admin_audit", "admin_guide", "settings_reference", "admin_live"}),
]

# Tabs under the top bar: section -> [(label, endpoint, url arguments, permission, endpoints that count as "on this tab")]
TABS = {
    "reports": [("Daily report", "home", {}, "dashboard.view", {"home", "day_view"}),
                ("Weekly", "reports_page", {"kind": "week"}, "reports.view", {"reports_page:week"}),
                ("Monthly", "reports_page", {"kind": "month"}, "reports.view", {"reports_page:month"}),
                ("History", "history", {}, "dashboard.view", {"history"}),
                ("Anomalies", "anomalies", {}, "anomalies.view", {"anomalies"})],
    "meters": [("All meters", "meters", {}, "meters.view", {"meters", "meter_detail", "meter_remove"}),
               ("Meter health", "meter_health", {}, "faults.view", {"meter_health"}),
               ("Live readings", "live_page", {}, "live.view", {"live_page"})],
    "equipment": [("Equipment list", "equipment_page", {}, "equipment.view", {"equipment_page", "equipment_detail"}),
                  ("Analytics and advice", "analytics", {}, "analytics.view", {"analytics"})],
    "data": [("Uploads", "data", {}, "data.view", {"data", "import_detail"}),
             ("Data quality", "quality", {}, "data.view", {"quality"})],
}

# Drill-down pages: where "Back" goes if there is no earlier page in the browser, and the trail shown beside it.
DETAIL = {
    "day_view": ("history", [("Reports", "home"), ("History", "history")]),
    "meter_detail": ("meters", [("Meters", "meters")]),
    "meter_remove": ("meters", [("Meters", "meters")]),
    "equipment_detail": ("equipment_page", [("Equipment", "equipment_page")]),
    "import_detail": ("data", [("Data", "data")]),
}
PAGE_NAME = {"day_view": "day", "meter_detail": "mid", "meter_remove": "mid", "equipment_detail": "eid", "import_detail": "iid"}
TITLES = {"dashboard": "Home", "home": "Daily report", "history": "History", "anomalies": "Anomalies", "reports_page": "Report", "meters": "All meters",
          "meter_health": "Meter health", "live_page": "Live readings", "equipment_page": "Equipment list", "analytics": "Analytics and advice",
          "bills_page": "Bills", "data": "Uploads", "quality": "Data quality", "account": "Your account", "help_page": "Help", "admin_home": "System",
          "admin_users": "Users", "admin_roles": "Roles and permissions", "admin_settings": "Settings", "admin_audit": "Audit log", "admin_guide": "Maintenance guide",
          "settings_reference": "Settings reference", "admin_live": "Live feed"}


def build(endpoint: str | None, view_args: dict, query: dict, perms: set[str], url_for) -> dict:
    """Return {'top': [...], 'tabs': [...], 'back': {...} or None} for the page being shown."""
    def allowed(p: str) -> bool:
        if p == "admin.any":
            return any(x in perms for x in ("admin.system", "admin.users", "admin.roles", "admin.settings", "admin.audit"))
        return p in perms

    section = next((k for k, _l, _e, _p, eps in SECTIONS if endpoint in eps), None)
    top = [{"label": label, "url": url_for(landing), "current": key == section} for key, label, landing, perm, _eps in SECTIONS if allowed(perm)]
    tabs = []
    kind = query.get("kind", "week")
    for label, ep, args, perm, on in TABS.get(section or "", []):
        if not allowed(perm):
            continue
        here = endpoint in on or (f"{endpoint}:{kind}" in on)
        tabs.append({"label": label, "url": url_for(ep, **args), "current": here})
    if len(tabs) < 2:
        tabs = []
    back = None
    if endpoint and endpoint != "dashboard":
        if endpoint in DETAIL:
            parent, trail = DETAIL[endpoint]
            what = str(view_args.get(PAGE_NAME[endpoint], ""))
            crumbs = [{"label": l, "url": url_for(e)} for l, e in trail] + [{"label": what, "url": None}]
            back = {"url": url_for(parent), "crumbs": crumbs}
        else:
            name = TITLES.get(endpoint, "")
            if endpoint == "reports_page":
                name = "Monthly report" if kind == "month" else "Weekly report"
            sect = next((l for k, l, _e, _p, _x in SECTIONS if k == section), "")
            crumbs = ([{"label": sect, "url": url_for(next(e for k, _l, e, _p, _x in SECTIONS if k == section))}] if section and section != "home" else []) + ([{"label": name, "url": None}] if name else [])
            back = {"url": url_for("dashboard") if allowed("dashboard.view") else url_for("landing"), "crumbs": crumbs}
    return {"top": top, "tabs": tabs, "back": back}
