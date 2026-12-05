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


# =========================================================================================================
# Charts for the welcome dashboard, live page, analytics and reports.  Same rules as above: server-drawn SVG, colours from CSS
# classes (no inline styles, the CSP forbids them), a <title> tooltip on every mark, numbers also available as text beside them.
# =========================================================================================================

# ---- Gauge: a half-circle dial with an orange arc, ticks and the value in the middle ----
def gauge(value: float | None, vmax: float, unit: str = "kW", label: str = "") -> Markup:
    W, H, cx, cy, r = 260, 206, 130, 128, 104
    if value is None or vmax <= 0:
        return Markup(f'<svg class="gauge" viewBox="0 0 {W} {H}" role="img" aria-label="{escape(label)}: no value"><text class="g-val" x="{cx}" y="{cy + 44}" text-anchor="middle">–</text></svg>')
    frac = max(0.0, min(1.0, value / vmax))

    def pt(f: float, rad: float) -> tuple[float, float]:
        a = math.pi * (1 - f)
        return cx + rad * math.cos(a), cy - rad * math.sin(a)
    x0, y0 = pt(0, r)
    x1, y1 = pt(1, r)
    xe, ye = pt(frac, r)
    track = f'M{x0:.1f},{y0:.1f} A{r},{r} 0 0 1 {x1:.1f},{y1:.1f}'
    arc = f'M{x0:.1f},{y0:.1f} A{r},{r} 0 0 1 {xe:.1f},{ye:.1f}' if frac > 0.003 else f'M{x0:.1f},{y0:.1f} L{x0:.1f},{y0:.1f}'   # a half-circle never needs the large-arc flag; the arc path always exists so the dashboard script can animate it
    ticks = "".join(f'<line class="g-tick" x1="{pt(i / 10, r + 6)[0]:.1f}" y1="{pt(i / 10, r + 6)[1]:.1f}" x2="{pt(i / 10, r + 13)[0]:.1f}" y2="{pt(i / 10, r + 13)[1]:.1f}"/>' for i in range(11))
    nx, ny = pt(frac, r - 14)
    arc_svg = f'<path class="g-arc" d="{arc}"/>'
    return Markup(f'<svg class="gauge" viewBox="0 0 {W} {H}" role="img" aria-label="{escape(label)}: {fmt.num(value, 0)} {unit} of a scale to {fmt.num(vmax, 0)}"><title>{escape(label)}: {fmt.num(value, 0)} {unit}</title>'
                  f'<path class="g-track" d="{track}"/>{arc_svg}{ticks}'
                  f'<line class="g-needle" x1="{cx}" y1="{cy}" x2="{nx:.1f}" y2="{ny:.1f}"/><circle class="g-hub" cx="{cx}" cy="{cy}" r="5"/>'
                  f'<text class="g-val" x="{cx}" y="{cy + 44}" text-anchor="middle" data-g="val">{fmt.num(value, 0)}</text><text class="g-unit" x="{cx}" y="{cy + 64}" text-anchor="middle">{escape(unit)}</text>'
                  f'<text class="g-end" x="{x0:.0f}" y="{cy + 18}" text-anchor="middle">0</text><text class="g-end" x="{x1:.0f}" y="{cy + 18}" text-anchor="middle" data-g="max">{fmt.num(vmax, 0)}</text></svg>')


# ---- Stick bars: many thin white bars on the orange card (the load through one day) ----
def stick_bars(values: list[float | None], labels: list[str], unit: str = "kW", title: str = "") -> Markup:
    n = len(values)
    W, H, pad = 640, 270, 8
    vmax = max([v for v in values if v is not None] + [1.0])
    step = (W - 2 * pad) / max(n, 1)
    parts = [f'<svg class="sticks" viewBox="0 0 {W} {H}" role="img" aria-label="{escape(title)}"><title>{escape(title)}</title>']
    for i, (v, lab) in enumerate(zip(values, labels)):
        x = pad + step * (i + 0.5)
        if v is None:
            parts.append(f'<line class="stick gap" x1="{x:.1f}" x2="{x:.1f}" y1="{H - 6}" y2="{H - 12}"><title>{escape(lab)}: no reading</title></line>')
            continue
        h = max(3.0, (H - 18) * v / vmax)
        parts.append(f'<line class="stick" x1="{x:.1f}" x2="{x:.1f}" y1="{H - 6}" y2="{H - 6 - h:.1f}"><title>{escape(lab)}: {fmt.num(v, 0)} {unit}</title></line>')
    parts.append("</svg>")
    return Markup("".join(parts))


# ---- Fill boxes: a tall box per item filled to its share (the 'temperatures' card in the inspiration) ----
def fill_boxes(items: list[dict]) -> Markup:
    """items: [{label, pct, value_text}]. The fill height is pct of the tallest possible share (100)."""
    n = len(items)
    W, H, bw, gap = 100 * n, 150, 84, 16
    parts = [f'<svg class="fillbox" data-h="{H}" viewBox="0 0 {max(W, 1)} {H + 34}" role="img" aria-label="Share of itemised energy by category">']
    for i, it in enumerate(items):
        x = i * 100 + 8
        fh = max(4.0, H * min(100.0, it["pct"]) / 100.0)
        cls = "f0" if i % 2 == 0 else "f1"
        parts.append(f'<g><title>{escape(it["label"])}: {escape(it["value_text"])}</title><rect class="fb-back" x="{x}" y="0" width="{bw}" height="{H}" rx="8"/>'
                     f'<rect class="fb-fill {cls}" x="{x}" y="{H - fh:.1f}" width="{bw}" height="{fh:.1f}" rx="8"/>'
                     f'<text class="fb-val" x="{x + bw / 2}" y="{H - fh / 2 + 5:.1f}" text-anchor="middle">{escape(it["value_text"])}</text>'
                     f'<text class="fb-lab" x="{x + bw / 2}" y="{H + 20}" text-anchor="middle">{escape(it["label"][:14])}</text></g>')
    parts.append("</svg>")
    return Markup("".join(parts))


# ---- Tick progress: a row of fine ticks, the first pct% in orange ----
def tick_progress(pct: float, n: int = 60) -> Markup:
    on = int(round(max(0.0, min(100.0, pct)) / 100 * n))
    W, H = 600, 22
    step = W / n
    ticks = "".join(f'<line class="tp {"on" if i < on else "off"}" x1="{i * step + step / 2:.1f}" x2="{i * step + step / 2:.1f}" y1="2" y2="{H - 2}"/>' for i in range(n))
    return Markup(f'<svg class="tickbar" viewBox="0 0 {W} {H}" role="img" aria-label="{pct:.0f} percent">{ticks}</svg>')


# ---- Heat map: weekday (rows) by hour (columns), darker = more power ----
DAYS3 = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def heatmap(grid: list[list[float | None]], vmax: float, unit: str = "kW") -> Markup:
    cw, ch, L, T = 26, 26, 40, 22
    W, H = L + 24 * cw + 4, T + 7 * ch + 6
    parts = [f'<svg class="heat" viewBox="0 0 {W} {H}" role="img" aria-label="Average building demand by weekday and hour"><title>Average building demand by weekday and hour</title>']
    for h in range(0, 24, 3):
        parts.append(f'<text class="axis" x="{L + h * cw + cw / 2}" y="{T - 7}" text-anchor="middle">{h:02d}</text>')
    for d in range(7):
        parts.append(f'<text class="axis" x="{L - 8}" y="{T + d * ch + ch / 2 + 4}" text-anchor="end">{DAYS3[d]}</text>')
        for h in range(24):
            v = grid[d][h]
            if v is None:
                parts.append(f'<rect class="cell none" x="{L + h * cw}" y="{T + d * ch}" width="{cw - 2}" height="{ch - 2}" rx="4"><title>{DAYS3[d]} {h:02d}:00: no data</title></rect>')
                continue
            lv = min(8, int(v / vmax * 9)) if vmax else 0
            parts.append(f'<rect class="cell lv{lv}" x="{L + h * cw}" y="{T + d * ch}" width="{cw - 2}" height="{ch - 2}" rx="4"><title>{DAYS3[d]} {h:02d}:00-{h + 1:02d}:00: {fmt.num(v, 0)} {unit}</title></rect>')
    parts.append("</svg>")
    leg = "".join(f'<i class="lg lv{i}"></i>' for i in range(9))
    return Markup("".join(parts) + f'<div class="heat-legend"><span>0 {unit}</span>{leg}<span>{fmt.num(vmax, 0)} {unit}</span></div>')


# ---- Generic line chart for any quantity (voltage, current, kW ...) over a time span ----
def line_chart(points: list[tuple[datetime, float]], lo: datetime, hi: datetime, tz, unit: str, title: str, guide: tuple[float, float] | None = None,
               decimals: int = 1, tick_hours: int = 3) -> Markup:
    """Line of (time, value). `guide` = (low, high) draws a shaded normal band (e.g. voltage tolerance). The y-axis fits the data, not zero."""
    W, H = 760, 230
    L, R, T, B = 56, 16, 20, 34
    if not points:
        return Markup(f'<svg class="chart" viewBox="0 0 {W} {H}" role="img" aria-label="{escape(title)}"><text class="axis" x="{W / 2}" y="{H / 2}" text-anchor="middle">No readings in this period</text></svg>')
    vals = [v for _, v in points] + (list(guide) if guide else [])
    vmin, vmax = min(vals), max(vals)
    pad = (vmax - vmin) * 0.12 or max(abs(vmax) * 0.05, 0.5)
    vmin, vmax = vmin - pad, vmax + pad
    total = (hi - lo).total_seconds()

    def X(t):
        return L + (W - L - R) * (t - lo).total_seconds() / total

    def Y(v):
        return H - B - (H - B - T) * (v - vmin) / (vmax - vmin)
    parts = [f'<svg class="chart" viewBox="0 0 {W} {H}" role="img" aria-label="{escape(title)}"><title>{escape(title)}</title>']
    for i in range(5):
        v = vmin + (vmax - vmin) * i / 4
        parts.append(f'<line class="grid" x1="{L}" x2="{W - R}" y1="{Y(v):.1f}" y2="{Y(v):.1f}"/><text class="axis" x="{L - 8}" y="{Y(v) + 4:.1f}" text-anchor="end">{v:,.{decimals}f}</text>')
    parts.append(f'<text class="axis unit" x="{L - 8}" y="{T - 6}" text-anchor="end">{escape(unit)}</text>')
    if guide:
        parts.append(f'<rect class="band normal" x="{L}" y="{Y(guide[1]):.1f}" width="{W - L - R}" height="{Y(guide[0]) - Y(guide[1]):.1f}"><title>Normal range {guide[0]:g} to {guide[1]:g} {escape(unit)}</title></rect>')
    seen = set()
    n = int(total // 1800) + 1
    for i in range(n + 1):
        tt = lo + timedelta(minutes=30 * i)
        loc = tt.astimezone(tz)
        if tt <= hi and loc.minute == 0 and loc.hour % tick_hours == 0 and (loc.day, loc.hour) not in seen:
            seen.add((loc.day, loc.hour))
            parts.append(f'<line class="tick" x1="{X(tt):.1f}" x2="{X(tt):.1f}" y1="{H - B}" y2="{H - B + 4}"/><text class="axis" x="{X(tt):.1f}" y="{H - B + 17}" text-anchor="middle">{loc.strftime("%H:%M" if total <= 172800 else "%d %b")}</text>')
    segs, cur, last = [], [], None
    gap = max(total / 80, 3600)
    for t, v in points:
        if last is not None and (t - last).total_seconds() > gap:
            segs.append(cur)
            cur = []
        cur.append((X(t), Y(v)))
        last = t
    segs.append(cur)
    parts.append(f'<path class="line actual" d="{" ".join("M" + " L".join(f"{x:.1f},{y:.1f}" for x, y in seg) for seg in segs if seg)}"/>')
    t_, v_ = points[-1]
    parts.append(f'<circle class="peak" cx="{X(t_):.1f}" cy="{Y(v_):.1f}" r="4"><title>{fmt.num(v_, decimals)} {escape(unit)} at {t_.astimezone(tz).strftime("%H:%M")}</title></circle></svg>')
    return Markup("".join(parts))


# ---- Horizontal bars: ranked values with the label at the left and the value at the right ----
def hbars(rows: list[dict], unit: str = "kWh") -> Markup:
    """rows: [{label, sub, value, pct}] sorted as wanted. Bar length = pct of the longest."""
    if not rows:
        return Markup('<p class="muted">Nothing to rank yet.</p>')
    mx = max(r["value"] for r in rows) or 1
    out = ['<ul class="hbars">']
    for r in rows:
        w = max(0.5, r["value"] / mx * 100)
        sub = f'<small>{escape(r["sub"])}</small>' if r.get("sub") else ""
        share = f' · {r["pct"]:.1f}%' if r.get("pct") is not None else ""
        out.append(f'<li><div class="hb-top"><span class="hb-name">{escape(r["label"])}{sub}</span><span class="hb-val num">{fmt.num(r["value"], 0)} {unit}{share}</span></div>'
                   f'<svg class="hb-svg" viewBox="0 0 100 4" preserveAspectRatio="none" aria-hidden="true"><rect class="hb-back" x="0" y="0" width="100" height="4" rx="2"/>'
                   f'<rect class="hb-bar" x="0" y="0" width="{w:.1f}" height="4" rx="2"/></svg></li>')
    out.append("</ul>")
    return Markup("".join(out))
