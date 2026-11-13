"""Tiny Markdown renderer for the project's own docs (headings, lists, tables, code, bold, inline code, links).
Only trusted files shipped in docs/ are rendered with it; text is HTML-escaped first."""
# WHERE THIS FITS: a tiny translator for the Help pages. The written guides in docs/ are Markdown (plain text with
# # headings, - bullets and | tables |). This file turns them into HTML. It is deliberately small instead of pulling in
# a big library, and it ESCAPES all text first, so even if a doc contained '<script>' it would show as harmless text.
# WHAT GOES IN: Markdown text. WHAT COMES OUT: ready-to-insert HTML plus a table of contents (level, anchor id, title).
from __future__ import annotations

import re
from html import escape

from markupsafe import Markup


# Handle formatting INSIDE a line, after escaping: `code`, **bold**, *italic*, and links (only http(s) or
# #anchor links are allowed, so nobody can slip in a 'javascript:' link).
def _inline(t: str) -> str:
    t = escape(t)
    t = re.sub(r"`([^`]+)`", r"<code>\1</code>", t)
    t = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", t)
    t = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"<em>\1</em>", t)
    t = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+|#[\w-]+)\)", r'<a href="\2">\1</a>', t)
    return t


# Turn a heading into a URL-friendly anchor id: 'Energy maths' -> 'energy-maths'. Used so the contents list can link to it.
def slug(t: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", re.sub(r"<[^>]+>", "", t).lower()).strip("-")


# Read the document line by line and decide what each line starts. In order of checking: a ``` fence starts a code
# block; # starts a heading (levels 2-3 also go into the table of contents); a |table| needs a divider row beneath;
# - or 1. starts a list; > starts a quote; a blank line is skipped; anything else is a paragraph that continues until
# the next special line.
def render(text: str) -> tuple[Markup, list[tuple[int, str, str]]]:
    lines = text.splitlines()
    out: list[str] = []
    toc: list[tuple[int, str, str]] = []
    i = 0
    while i < len(lines):
        ln = lines[i]
        if ln.startswith("```"):
            buf = []
            i += 1
            while i < len(lines) and not lines[i].startswith("```"):
                buf.append(lines[i])
                i += 1
            out.append("<pre><code>" + escape("\n".join(buf)) + "</code></pre>")
            i += 1
            continue
        m = re.match(r"^(#{1,4})\s+(.*)$", ln)
        if m:
            lvl, title = len(m.group(1)), m.group(2).strip()
            sid = slug(title)
            if lvl in (2, 3):
                toc.append((lvl, sid, title))
            out.append(f'<h{lvl} id="{sid}">{_inline(title)}</h{lvl}>')
            i += 1
            continue
        if ln.strip().startswith("|") and i + 1 < len(lines) and re.match(r"^\s*\|[\s:|-]+\|\s*$", lines[i + 1]):
            head = [c.strip() for c in ln.strip().strip("|").split("|")]
            i += 2
            rows = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append([c.strip() for c in lines[i].strip().strip("|").split("|")])
                i += 1
            out.append('<div class="table-wrap"><table><thead><tr>' + "".join(f"<th>{_inline(h)}</th>" for h in head) + "</tr></thead><tbody>" +
                       "".join("<tr>" + "".join(f"<td>{_inline(c)}</td>" for c in r) + "</tr>" for r in rows) + "</tbody></table></div>")
            continue
        if re.match(r"^\s*([-*]|\d+\.)\s+", ln):
            ordered = bool(re.match(r"^\s*\d+\.", ln))
            items = []
            while i < len(lines) and re.match(r"^\s*([-*]|\d+\.)\s+", lines[i]):
                items.append(_inline(re.sub(r"^\s*([-*]|\d+\.)\s+", "", lines[i])))
                i += 1
                while i < len(lines) and lines[i].startswith("   ") and lines[i].strip() and not re.match(r"^\s*([-*]|\d+\.)\s+", lines[i]):
                    items[-1] += " " + _inline(lines[i].strip())
                    i += 1
            tag = "ol" if ordered else "ul"
            out.append(f"<{tag}>" + "".join(f"<li>{x}</li>" for x in items) + f"</{tag}>")
            continue
        if ln.startswith(">"):
            buf = []
            while i < len(lines) and lines[i].startswith(">"):
                buf.append(lines[i].lstrip("> "))
                i += 1
            out.append('<blockquote>' + _inline(" ".join(buf)) + "</blockquote>")
            continue
        if not ln.strip():
            i += 1
            continue
        buf = [ln]
        i += 1
        while i < len(lines) and lines[i].strip() and not re.match(r"^(#{1,4}\s|```|\s*([-*]|\d+\.)\s|\||>)", lines[i]):
            buf.append(lines[i])
            i += 1
        out.append("<p>" + _inline(" ".join(buf)) + "</p>")
    return Markup("\n".join(out)), toc
