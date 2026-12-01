"""Server-side SVG charts.  Colours come from CSS variables (see static/app.css) so they follow light/dark mode.

Design rules (from the data-viz guidance): thin marks, one axis, recessive grid, a legend for >1 series,
status never by colour alone (shape + label), a native tooltip (<title>) on every point, and a table view
elsewhere on the page for the same figures.
"""
# WHERE THIS FITS: part of the DINING ROOM (station 7). The web pages ask this file for pictures.
# Instead of using a charting library, we write the chart directly as SVG, which is just text describing
# lines, rectangles and labels. Browsers draw it sharply at any size, and no extra software is needed.
# WHAT GOES IN: lists of numbers (readings, daily totals) and flag information.
# WHAT COMES OUT: a block of safe HTML/SVG (Markup) that the templates paste into the page.
# HOW THE COLOURS WORK: shapes carry CSS class names (e.g. 'line actual'); static/app.css decides the actual
# colours, so the charts follow light/dark mode automatically.
from __future__ import annotations

import math
from datetime import date, datetime, timedelta
from html import escape

from markupsafe import Markup

from . import fmt


# ---- Axis helpers ----
# Pick a tidy top value for the y-axis (like 80 or 4,000 rather than 77.3) and a step size, so the grid
# lines land on round numbers. Returns (top, step); there are always 4 steps.
def _nice_max(v: float) -> tuple[float, float]:
    if v <= 0:
        return 1.0, 0.25
    raw = v * 1.08 / 4
    mag = 10 ** math.floor(math.log10(raw))
    for m in (1, 2, 2.5, 5, 10):
        if raw <= m * mag:
            step = m * mag
            break
    return step * 4, step


# Draw the horizontal grid lines and their number labels down the left edge, plus the unit label (kW / kWh)
# above the axis.
def _yaxis(top: float, step: float, x0: float, x1: float, y0: float, y1: float, unit: str) -> str:
    out = []
    n = int(round(top / step))
    for i in range(n + 1):
        v = i * step
        y = y1 - (y1 - y0) * v / top
        out.append(f'<line class="grid" x1="{x0}" x2="{x1}" y1="{y:.1f}" y2="{y:.1f}"/>')
        lab = f"{v:,.0f}" if step >= 1 else f"{v:,.1f}"
        out.append(f'<text class="axis" x="{x0 - 8}" y="{y + 4:.1f}" text-anchor="end">{lab}</text>')
    out.append(f'<text class="axis unit" x="{x0 - 8}" y="{y0 - 10}" text-anchor="end">{escape(unit)}</text>')
    return "".join(out)


# ---- Chart 1: demand through one day ----
# A line of kW against time of day, with the 'typical' line dashed behind it, shaded bands where a flag
# applies, and a ring marking the peak. Every point also has an invisible hover area with a tooltip.
def profile_chart(points: list[tuple[datetime, float]], typical: dict[str, float] | None, bands: list[dict],
                  day_start: datetime, day_end: datetime, tz, interval_s: int, title: str, unit: str = "kW") -> Markup:
    """Demand across one day.  ``bands`` = [{start, end, severity, label}] shaded under the line."""
    # Canvas size and margins (Left, Right, Top, Bottom) in SVG units; the chart scales to fit the page.
    W, H = 760, 280
    L, R, T, B = 52, 16, 28, 36
    total_s = (day_end - day_start).total_seconds()
    typ_pts: list[tuple[datetime, float]] = []
    if typical:
        for t in [day_start + timedelta(seconds=i * interval_s) for i in range(int(total_s // interval_s))]:
            k = typical.get(t.astimezone(tz).strftime("%H:%M"))
            if k is not None:
                typ_pts.append((t, k))
    vmax = max([k for _, k in points] + [k for _, k in typ_pts] + [1.0])
    top, step = _nice_max(vmax)

    # X() and Y() convert a real value (a time, a kW figure) into a position on the canvas. Y is flipped because
    # SVG counts downwards from the top.
    def X(t: datetime) -> float:
        return L + (W - L - R) * (t - day_start).total_seconds() / total_s

    def Y(v: float) -> float:
        return H - B - (H - B - T) * v / top

    parts = [f'<svg class="chart" viewBox="0 0 {W} {H}" role="img" aria-label="{escape(title)}">',
             f"<title>{escape(title)}</title>", _yaxis(top, step, L, W - R, T, H - B, unit)]
    # The time labels along the bottom: one every 3 local hours (00:00, 03:00 ...). Using LOCAL time keeps
    # clock-change days correct.
    # x ticks every 3 local hours
    t = day_start
    shown = set()
    for i in range(int(total_s // 1800) + 1):
        tt = day_start + timedelta(minutes=30 * i)
        loc = tt.astimezone(tz)
        if loc.minute == 0 and loc.hour % 3 == 0 and (loc.hour, loc.day) not in shown and tt <= day_end:
            shown.add((loc.hour, loc.day))
            x = X(tt)
            parts.append(f'<line class="tick" x1="{x:.1f}" x2="{x:.1f}" y1="{H - B}" y2="{H - B + 4}"/>'
                         f'<text class="axis" x="{x:.1f}" y="{H - B + 17}" text-anchor="middle">{loc.strftime("%H:%M")}</text>')
    for b in bands:
        x0, x1 = X(b["start"]), max(X(b["end"]), X(b["start"]) + 2.5)
        parts.append(f'<rect class="band {b["severity"]}" x="{x0:.1f}" y="{T}" width="{x1 - x0:.1f}" height="{H - B - T}">'
                     f'<title>{escape(b["label"])}</title></rect>')

    # Build the line's path. If two readings are more than 1.5 intervals apart there is a GAP in the data, so the
    # line is broken there instead of drawing a misleading straight line across the missing time.
    def path(pts):
        segs, cur, last = [], [], None
        for t_, k in pts:
            if last is not None and (t_ - last).total_seconds() > interval_s * 1.5:
                segs.append(cur)
                cur = []
            cur.append((X(t_), Y(k)))
            last = t_
        if cur:
            segs.append(cur)
        return " ".join(("M" if i == 0 else "L") + f"{x:.1f},{y:.1f}" for seg in segs for i, (x, y) in enumerate(seg)) if len(segs) == 1 else \
            " ".join("M" + " L".join(f"{x:.1f},{y:.1f}" for x, y in seg) for seg in segs)

    if typ_pts:
        parts.append(f'<path class="line typical" d="{path(typ_pts)}"/>')
    if points:
        parts.append(f'<path class="line actual" d="{path(points)}"/>')
        pk_t, pk_k = max(points, key=lambda p: p[1])
        parts.append(f'<circle class="peak" cx="{X(pk_t):.1f}" cy="{Y(pk_k):.1f}" r="4"/>'
                     f'<text class="label" x="{X(pk_t):.1f}" y="{Y(pk_k) - 9:.1f}" text-anchor="middle">peak {fmt.kw(pk_k)} {unit}</text>')
        w = max(2.0, (W - L - R) * interval_s / total_s)
        for t_, k in points:
            tip = f"{t_.astimezone(tz).strftime('%H:%M')}: {fmt.kw(k)} {unit}"
            parts.append(f'<rect class="hit" x="{X(t_) - w / 2 + w / 2:.1f}" y="{T}" width="{w:.1f}" height="{H - B - T}"><title>{escape(tip)}</title></rect>')
    else:
        parts.append(f'<text class="axis" x="{W / 2}" y="{H / 2}" text-anchor="middle">No readings for this day</text>')
    parts.append("</svg>")
    legend = ('<ul class="legend"><li><i class="sw actual"></i>This day</li>' +
              ('<li><i class="sw typical"></i>Typical for this kind of day</li>' if typ_pts else "") +
              ('<li><i class="sw band-warning"></i>Warning period</li><li><i class="sw band-critical"></i>Critical period</li>' if bands else "") +
              "</ul>")
    return Markup("".join(parts) + legend)


# ---- Chart 2: the last N days at a glance ----
# One bar per day (weekends lighter), the typical level as a dashed line, and a marker above any day with flags:
# diamond = critical, triangle = warning. Shapes as well as colours, so it still reads for colour-blind users.
# Each bar links to that day's page.
def trend_chart(rows: list[dict], selected: str | None, unit: str = "kWh") -> Markup:
    """Daily energy for the building: bars (weekday solid, weekend lighter), typical level as a line,
    status markers above bars (critical = diamond, warning = triangle)."""
    if not rows:
        return Markup('<p class="muted">No daily figures yet.</p>')
    W, H = 760, 260
    L, R, T, B = 56, 12, 30, 34
    vmax = max([r["total_kwh"] or 0 for r in rows] + [r["baseline_kwh"] or 0 for r in rows] + [1])
    top, step = _nice_max(vmax)
    n = len(rows)
    slot = (W - L - R) / n
    bw = max(2.0, min(18.0, slot * 0.62))

    def Y(v):
        return H - B - (H - B - T) * v / top

    parts = [f'<svg class="chart" viewBox="0 0 {W} {H}" role="img" aria-label="Daily energy use, last {n} days"><title>Daily energy use, last {n} days</title>',
             _yaxis(top, step, L, W - R, T, H - B, unit)]
    base_pts = []
    for i, r in enumerate(rows):
        cx = L + slot * (i + 0.5)
        tot = r["total_kwh"] or 0
        cls = "bar weekend" if r["day_type"] == "weekend" else "bar"
        sel = " selected" if r["day"] == selected else ""
        d = date.fromisoformat(r["day"])
        tip = f"{d.strftime('%a')} {d.day} {d.strftime('%b')}: {fmt.kwh(tot)} {unit}"
        if r["baseline_kwh"]:
            tip += f" (typical {fmt.kwh(r['baseline_kwh'])})"
        if r["n_critical"] or r["n_warning"]:
            tip += f" · {r['n_critical']} critical, {r['n_warning']} warning"
        h = max(0.0, (H - B) - Y(tot))
        parts.append(f'<a href="/day/{r["day"]}"><rect class="{cls}{sel}" x="{cx - bw / 2:.1f}" y="{Y(tot):.1f}" width="{bw:.1f}" height="{h:.1f}" rx="2">'
                     f'<title>{escape(tip)}</title></rect>'
                     f'<rect class="hit" x="{cx - slot / 2:.1f}" y="{T}" width="{slot:.1f}" height="{H - B - T}"><title>{escape(tip)}</title></rect></a>')
        if r["baseline_kwh"]:
            base_pts.append((cx, Y(r["baseline_kwh"])))
        my = Y(tot) - 9
        if r["n_critical"]:
            parts.append(f'<path class="mark critical" d="M{cx:.1f},{my - 5:.1f} l5,5 l-5,5 l-5,-5 z"/>')
        elif r["n_warning"]:
            parts.append(f'<path class="mark warning" d="M{cx:.1f},{my - 5:.1f} l5.5,10 l-11,0 z"/>')
        if i % max(1, round(n / 8)) == 0 or i == n - 1:
            parts.append(f'<text class="axis" x="{cx:.1f}" y="{H - B + 17}" text-anchor="middle">{d.day} {d.strftime("%b")}</text>')
    if len(base_pts) > 1:
        parts.append('<path class="line typical" d="' + " ".join(("M" if i == 0 else "L") + f"{x:.1f},{y:.1f}" for i, (x, y) in enumerate(base_pts)) + '"/>')
    parts.append("</svg>")
    legend = ('<ul class="legend"><li><i class="sw bar"></i>Weekday</li><li><i class="sw bar weekend"></i>Weekend / holiday</li>'
              '<li><i class="sw typical"></i>Typical level</li>'
              '<li><svg width="12" height="12" viewBox="-6 -6 12 12" aria-hidden="true"><path class="mark critical" d="M0,-5 l5,5 l-5,5 l-5,-5 z"/></svg>Critical flag</li>'
              '<li><svg width="12" height="12" viewBox="-6 -6 12 12" aria-hidden="true"><path class="mark warning" d="M0,-5 l5.5,10 l-11,0 z"/></svg>Warning flag</li></ul>')
    return Markup("".join(parts) + legend)
