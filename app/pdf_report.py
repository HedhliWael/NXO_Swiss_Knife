"""One-page A4 PDF reports for the Audit Firewall per-item "Generate report".

Clicked on a vulnerability of the audit results list, the "Generate report"
form (report contents only — which sections to include) asks
``POST /api/quick/reports/generate`` for a **one-page A4 PDF** of the item:
the adequate CVE(s) up front, then only the selected sections (key facts /
description / affected releases / remediation / all useful information).

Built with PyMuPDF (``pymupdf`` — already in the venv): a full manual layout
(navy hero band with the severity-accented title, six stat cards, CVE chips,
tinted safe/affected release cards, a remediation card, an "all useful
information" details table and a footer) on a single A4 page. The one-page
constraint is enforced by a measure-then-draw pass — when the selected
sections overflow the page, the description is truncated (never a second page).
"""
import io
import os
import re
from datetime import datetime, timezone

import pymupdf

from .feeds import parse_version

# ── Page metrics ──────────────────────────────────────────────────────────
_A4 = pymupdf.paper_rect("a4")
_PAGE_W, _PAGE_H = _A4.width, _A4.height  # 595.28 x 841.89 pt
_MARGIN = 34.0
_CONTENT_W = _PAGE_W - 2 * _MARGIN
_BAND_H = 150.0
_BOTTOM_MARGIN = 24.0
_FOOTER_ZONE = 40.0  # rule + two footer lines
_BLOCK_GAP = 11.0
_TOP = _BAND_H + 13.0
_AVAIL = _PAGE_H - _TOP - (_BOTTOM_MARGIN + _FOOTER_ZONE)

# ── Fonts ──────────────────────────────────────────────────────────────────
# Manrope (body / semibold / extra bold) + Cascadia Mono (chips) — modern,
# professional system fonts, embedded into the PDF. Falls back to the base-14
# Helvetica/Courier when the font files are not available (non-Windows hosts).
_FONT_DIR = os.environ.get("NXO_PDF_FONT_DIR", "C:/Windows/Fonts")
_SYSTEM_FONTS = {
    "body": "Manrope-Regular.ttf",
    "medium": "Manrope-Medium.ttf",
    "semibold": "Manrope-SemiBold.ttf",
    "bold": "Manrope-Bold.ttf",
    "extrabold": "Manrope-ExtraBold.ttf",
    "mono": "CascadiaMono.ttf",
}

_FONT_PATHS = {key: os.path.join(_FONT_DIR, fname) for key, fname in _SYSTEM_FONTS.items()}
_FONT_PATHS = {key: path for key, path in _FONT_PATHS.items() if os.path.isfile(path)}

_FONT = "body"
_FONT_MEDIUM = "medium"
_FONT_BOLD = "semibold"
_FONT_EXTRA = "extrabold"
_FONT_MONO = "mono"

_FONTS = {}


def _font(name):
    if name not in _FONTS:
        path = _FONT_PATHS.get(name)
        if path:
            _FONTS[name] = pymupdf.Font(fontfile=path)
        else:
            _FONTS[name] = pymupdf.Font("cour" if name == "mono" else "helv")
    return _FONTS[name]


def _insert_text(page, x, y, s, size, fontname, color):
    path = _FONT_PATHS.get(fontname)
    if path:
        page.insert_text((x, y), s, fontsize=size, fontname="t", fontfile=path, color=color)
    else:
        page.insert_text((x, y), s, fontsize=size, fontname="cour" if fontname == "mono" else "helv", color=color)


def _tw(text, size, fontname=_FONT):
    """Width of ``text`` in points at ``size``."""
    return _font(fontname).text_length(text or "", size)


# ── Palette ────────────────────────────────────────────────────────────────
_NAVY = (0.063, 0.110, 0.192)           # #101c31
_KICKER = (0.616, 0.722, 0.910)         # #9db8e8
_SUB = (0.859, 0.902, 0.980)            # #dbe6fa
_WHITE = (1.0, 1.0, 1.0)
_INK = (0.102, 0.122, 0.180)            # #1a1f2e
_BODY = (0.165, 0.200, 0.314)           # #2a3350
_MUTED = (0.353, 0.396, 0.471)          # #5a6578
_FAINT = (0.545, 0.584, 0.647)          # #8b95a5
_CARD_BG = (0.957, 0.965, 0.980)        # #f4f6fb
_CARD_BORDER = (0.886, 0.910, 0.941)    # #e2e8f0
_BLUE = (0.114, 0.302, 0.847)           # #1d4ed8
_SAFE_BG = (0.941, 0.992, 0.969)        # #f0fdf7
_SAFE_BORDER = (0.733, 0.902, 0.816)    # #bbe6d0
_SAFE_HEAD = (0.027, 0.471, 0.278)      # #047857
_HIT_BG = (0.992, 0.965, 0.965)         # #fef6f6
_HIT_BORDER = (0.953, 0.788, 0.788)     # #f3c9c9
_HIT_HEAD = (0.725, 0.106, 0.106)       # #b91c1c
_REM_BG = (0.925, 0.992, 0.961)         # #ecfdf5
_REM_BORDER = (0.655, 0.953, 0.816)     # #a7f3d0
_REM_TEXT = (0.024, 0.373, 0.275)       # #065f46
_CHIP_BG = (0.933, 0.949, 0.969)        # #eef2f7
_CHIP_BORDER = (0.839, 0.863, 0.902)    # #d6dce6
_CHIP_TEXT = (0.118, 0.161, 0.231)      # #1e293b
_ROW_BG = (0.973, 0.980, 0.992)         # #f8fafc
_ROW_BORDER = (0.894, 0.914, 0.945)     # #e4e9f1

_SEVERITY_COLORS = {
    "critical": (0.725, 0.106, 0.106),   # #b91c1c
    "high": (0.761, 0.255, 0.047),       # #c2410c
    "medium": (0.114, 0.302, 0.847),     # #1d4ed8
    "low": (0.294, 0.325, 0.365),        # #4b5563
    "info": (0.294, 0.325, 0.365),       # #4b5563
}

_VERDICT_LABELS = {
    "vulnerable": "VULNERABLE",
    "may_be_affected": "MAY BE AFFECTED",
    "review": "REVIEW",
    "patched": "PATCHED",
    "info": "INFO",
}

_VERDICT_COLORS = {
    "vulnerable": (0.725, 0.106, 0.106),   # #b91c1c
    "may_be_affected": (0.702, 0.325, 0.035),  # #b45309
    "review": (0.114, 0.302, 0.847),       # #1d4ed8
    "patched": (0.027, 0.471, 0.278),      # #047857
    "info": (0.294, 0.325, 0.365),         # #4b5563
}

_VALID_SECTIONS = ("facts", "description", "releases", "remediation", "details")
_DESCRIPTION_CAPS = (None, 700, 420, 240, 130, 60)

# ── Small helpers ──────────────────────────────────────────────────────────


def _wrap(text, size, max_width, fontname=_FONT):
    """Word-wrap ``text`` into lines that fit ``max_width``."""
    lines = []
    for raw in (text or "").split("\n"):
        words = raw.split()
        if not words:
            lines.append("")
            continue
        cur = ""
        for w in words:
            trial = w if not cur else f"{cur} {w}"
            if _tw(trial, size, fontname) <= max_width:
                cur = trial
            else:
                if cur:
                    lines.append(cur)
                cur = w
        if cur:
            lines.append(cur)
    return lines


def _draw_text(page, x, y, s, size, fontname=_FONT, color=_INK):
    """Draw ``s`` at ``(x, y)`` — ``y`` is the baseline."""
    if not s:
        return
    _insert_text(page, x, y, s, size, fontname, color)


def _draw_text_centered(page, center_x, y, s, size, fontname=_FONT, color=_FAINT):
    _draw_text(page, center_x - _tw(s, size, fontname) / 2.0, y, s, size, fontname, color)


def _rounded_rect(page, rect, fill=None, border=None, radius=0.0, border_width=1.0):
    page.draw_rect(rect, color=border, fill=fill, radius=radius, width=border_width)


def _chip_rows(chips, size, max_width, fontname=_FONT_MONO, pad_x=7.0, gap=6.0):
    """Lay chips out as rows; returns ``[(text, w), ...]`` per row."""
    rows = []
    cur = []
    cur_w = 0.0
    for chip in chips:
        w = _tw(chip, size, fontname) + 2 * pad_x
        if cur and cur_w + gap + w > max_width:
            rows.append(cur)
            cur = []
            cur_w = 0.0
        cur.append((chip, w))
        cur_w += w + (gap if len(cur) > 1 else 0.0)
    if cur:
        rows.append(cur)
    return rows


def _sorted_versions(versions):
    """Version strings sorted by their parsed (major, minor, patch…) tuple."""

    def key(value):
        parsed = parse_version(str(value))
        return tuple(list(parsed) + [0] * (4 - len(parsed))) if parsed else (0,)

    return sorted((str(v) for v in (versions or [])), key=key)


def _clean_description(text):
    """Strip the redundant declared-CVSS prefix (e.g. 'CVSSv3 Score: 9.0 …')
    — the score is already shown as a fact."""
    text = (text or "").strip()
    return re.sub(r"^\s*CVSS\s*(?:v3|v2|3\.0|2\.0)?\s*score[^:]*:\s*[\d.]+\s*", "", text, flags=re.I).strip()


def _stat_card(page, rect, label, value, sub, color, mono=False):
    """Draw one stat card."""
    card_h = rect.height
    _rounded_rect(page, rect, fill=_CARD_BG, border=_CARD_BORDER, radius=0.08)
    x, y = rect.x0, rect.y0
    _draw_text(page, x + 9, y + 15, label, 7.0, _FONT_BOLD, _MUTED)
    value_lines = _wrap(value, 9.5, rect.width - 18, _FONT_MONO if mono else _FONT_BOLD)
    vy = y + 15 + 14.0
    for line in value_lines:
        _draw_text(page, x + 9, vy, line, 9.5, _FONT_MONO if mono else _FONT_BOLD, color)
        vy += 13.5
    _draw_text(page, x + 9, y + card_h - 9, sub, 6.5, _FONT, _MUTED)


def _facts_block(item, firmware, product_label, vendor_label):
    """Key-facts section: kicker + six stat cards + the verdict detail line."""
    sev = (item.get("severity") or "info").lower()
    verdict = (item.get("verdict") or "info").lower()
    cves = [str(c) for c in (item.get("cves") or [])]
    cvss = item.get("cvss")
    cards = [
        ("FIRMWARE", firmware or "n/a", f"{product_label}" if firmware else "Not set", _INK, True),
        ("SEVERITY", sev.upper(), f"CVSS {cvss}" if cvss is not None else "Not scored", _SEVERITY_COLORS.get(sev, _INK), False),
        ("VERDICT", _VERDICT_LABELS.get(verdict, verdict.upper()), "Audit verdict", _VERDICT_COLORS.get(verdict, _INK), False),
        ("CVSS", str(cvss) if cvss is not None else "n/a", "Declared score", _INK, False),
        ("EXPLOITED", "YES" if item.get("exploited") else "No",
         "CISA KEV listed" if item.get("kev") else ("In-the-wild activity" if item.get("exploited") else "Not listed"),
         _SEVERITY_COLORS["critical"] if item.get("exploited") else _INK, False),
        ("CVE", str(len(cves)), cves[0] if cves else "No CVE listed", _INK, False),
    ]
    gap = 6.0
    card_w = (_CONTENT_W - 5 * gap) / 6.0
    card_h = 62.0
    verdict_detail = item.get("verdict_detail")
    kicker_h = 15.0
    total = kicker_h + card_h + (13.0 if verdict_detail else 0.0)

    def draw(page, y):
        _draw_text(page, _MARGIN, y + 9, "KEY FACTS", 7.0, _FONT_BOLD, _BLUE)
        for i, (label, value, sub, color, mono) in enumerate(cards):
            x = _MARGIN + i * (card_w + gap)
            _stat_card(page, pymupdf.Rect(x, y + kicker_h, x + card_w, y + kicker_h + card_h), label, value, sub, color, mono)
        if verdict_detail:
            _draw_text(page, _MARGIN + 2, y + kicker_h + card_h + 11, verdict_detail, 7.5, _FONT, _MUTED)

    return total, draw


def _chips_block(cves):
    """The CVE chips row."""
    rows = _chip_rows(cves, 8.5, _CONTENT_W, _FONT_MONO, pad_x=7.0, gap=6.0)
    chip_h = 19.0
    gap = 5.0
    total = 4.0 + len(rows) * chip_h + (len(rows) - 1) * gap + 1.0

    def draw(page, y):
        cy = y + 9.5
        for row in rows:
            x = _MARGIN
            for chip, w in row:
                _rounded_rect(page, pymupdf.Rect(x, cy - 13.0, x + w, cy + 5.0), fill=_CHIP_BG, border=_CHIP_BORDER, radius=0.5, border_width=0.75)
                _draw_text(page, x + 7, cy, chip, 8.5, _FONT_MONO, _CHIP_TEXT)
                x += w + 6.0
            cy += chip_h + gap

    return total, draw


def _description_block(description, item):
    """Description section: kicker + title + paragraph + source/date line."""
    lines = _wrap(description, 9.5, _CONTENT_W, _FONT)
    if not lines:
        lines = ["No description published in the source."]
    kicker_h = 15.0
    title_h = 15.0
    para_h = len(lines) * 14.0
    source_h = 12.0
    total = kicker_h + title_h + 4.0 + para_h + 3.0 + source_h

    def draw(page, y):
        _draw_text(page, _MARGIN, y + 9, "DESCRIPTION", 7.0, _FONT_BOLD, _BLUE)
        _draw_text(page, _MARGIN, y + kicker_h + 11, "What is the vulnerability?", 12.0, _FONT_BOLD, _INK)
        py = y + kicker_h + title_h + 10.5
        for line in lines:
            _draw_text(page, _MARGIN, py, line, 9.5, _FONT, _BODY)
            py += 14.0
        source = item.get("source") or ""
        date = str(item.get("date") or "")[:10]
        meta = "Source: " + (source or "not provided") + ("  ·  Published: " + date if date else "")
        _draw_text(page, _MARGIN, y + total - 2, meta, 7.5, _FONT, _MUTED)

    return total, draw


def _release_card(page, rect, head, head_color, bg, border, versions, note):
    """Draw one tinted release card."""
    chip_rows = _chip_rows(versions, 8.5, rect.width - 20.0, _FONT_MONO, pad_x=6.5, gap=5.0) if versions else []
    chip_h = 18.0
    _rounded_rect(page, rect, fill=bg, border=border, radius=0.09, border_width=1.0)
    hy = rect.y0 + 12.0
    page.draw_circle(pymupdf.Point(rect.x0 + 12.5, hy - 2.5), 2.75, color=None, fill=head_color)
    _draw_text(page, rect.x0 + 20.5, hy, head, 8.0, _FONT_BOLD, head_color)
    cy = hy + 11.0
    for row in chip_rows:
        x = rect.x0 + 10
        for chip, w in row:
            _rounded_rect(page, pymupdf.Rect(x, cy - 11.5, x + w, cy + 5.0), fill=(1.0, 1.0, 1.0), border=_CHIP_BORDER, radius=0.5, border_width=0.75)
            _draw_text(page, x + 6.5, cy, chip, 8.5, _FONT_MONO, _CHIP_TEXT)
            x += w + 5.0
        cy += chip_h + 5.0
    if not versions:
        pass
    _draw_text(page, rect.x0 + 10, rect.y0 + rect.height - 8.0, note, 7.5, _FONT, _MUTED)


def _releases_block(item):
    fixed = _sorted_versions(item.get("fixed_versions"))
    below = _sorted_versions(item.get("affected_below"))
    card_w = (_CONTENT_W - 8.0) / 2.0
    kicker_h = 15.0
    title_h = 15.0

    def card_height(versions):
        chip_rows = _chip_rows(versions, 8.5, card_w - 20.0, _FONT_MONO, pad_x=6.5, gap=5.0) if versions else []
        content = 11.0 + 4.0 + (len(chip_rows) * 18.0 + (len(chip_rows) - 1) * 5.0 if chip_rows else 0.0) + 5.0 + 11.0
        return 12.0 + content + 8.0

    card_h = max(card_height(fixed), card_height(below))
    total = kicker_h + title_h + 4.0 + card_h

    def draw(page, y):
        _draw_text(page, _MARGIN, y + 9, "AFFECTED RELEASES", 7.0, _FONT_BOLD, _BLUE)
        _draw_text(page, _MARGIN, y + kicker_h + 10, "Versions to watch", 12.0, _FONT_BOLD, _INK)
        card_y = y + kicker_h + title_h + 4.0
        left_rect = pymupdf.Rect(_MARGIN, card_y, _MARGIN + card_w, card_y + card_h)
        right_rect = pymupdf.Rect(_MARGIN + card_w + 8.0, card_y, _MARGIN + card_w + 8.0 + card_w, card_y + card_h)
        _release_card(page, left_rect, "SAFE FROM", _SAFE_HEAD, _SAFE_BG, _SAFE_BORDER, fixed,
                      "These releases contain the fix." if fixed else "No safe version was extracted from the feed.")
        _release_card(page, right_rect, "AFFECTED BELOW", _HIT_HEAD, _HIT_BG, _HIT_BORDER, below,
                      "These releases are vulnerable." if below else "No affected range was extracted from the feed.")

    return total, draw


def _remediation_block(item, product_label, vendor_label):
    fixed = _sorted_versions(item.get("fixed_versions"))
    safe_from = max(fixed, key=lambda v: parse_version(v) or (0,)) if fixed else None
    if safe_from:
        main = f"Upgrade {product_label} to {safe_from} or later: the first release reported safe for this vulnerability ({vendor_label} advisory)."
    else:
        main = f"Apply the fix published in the {vendor_label} advisory for this item: no safe version was extracted from the feed, so the exact target release must be taken from the advisory."
    note = "Restrict exposure of the affected service in the meantime, enable the vendor's recommended mitigations and re-run the Audit Firewall after the upgrade."
    main_lines = _wrap(main, 10.0, _CONTENT_W - 34.0, _FONT_BOLD)
    note_lines = _wrap(note, 7.5, _CONTENT_W - 34.0, _FONT)
    kicker_h = 15.0
    card_h = 11.0 + len(main_lines) * 14.5 + 5.0 + len(note_lines) * 11.5 + 10.0
    total = kicker_h + 4.0 + card_h

    def draw(page, y):
        _draw_text(page, _MARGIN, y + 9, "REMEDIATION", 7.0, _FONT_BOLD, _BLUE)
        card_y = y + kicker_h + 4.0
        rect = pymupdf.Rect(_MARGIN, card_y, _MARGIN + _CONTENT_W, card_y + card_h)
        _rounded_rect(page, rect, fill=_REM_BG, border=_REM_BORDER, radius=0.09, border_width=1.0)
        page.draw_rect(pymupdf.Rect(_MARGIN + 1.0, card_y + 6, _MARGIN + 5.0, card_y + card_h - 6), color=None, fill=_SAFE_HEAD)
        ty = card_y + 11.0 + 9.0
        for line in main_lines:
            _draw_text(page, _MARGIN + 18, ty, line, 10.0, _FONT_BOLD, _REM_TEXT)
            ty += 14.5
        ty += 4.0
        for line in note_lines:
            _draw_text(page, _MARGIN + 18, ty, line, 7.5, _FONT, _SAFE_HEAD)
            ty += 11.5

    return total, draw


def _details_block(item):
    cves = [str(c) for c in (item.get("cves") or [])]
    rows = []
    if item.get("title"):
        rows.append(("Advisory", str(item.get("title")), _FONT, 8.5))
    rows.append(("CVEs", ", ".join(cves) if cves else "none", _FONT_MONO, 7.5))
    if item.get("source"):
        rows.append(("Source", str(item.get("source")), _FONT, 8.5))
    if item.get("link"):
        rows.append(("Reference", str(item.get("link")), _FONT_MONO, 7.5))
    date = str(item.get("date") or "")[:10]
    if date:
        rows.append(("Published", date, _FONT, 8.5))
    if item.get("id"):
        rows.append(("Item ID", str(item.get("id")), _FONT_MONO, 7.5))

    label_w = 112.0
    value_w = _CONTENT_W - label_w - 12.0
    kicker_h = 15.0
    title_h = 15.0

    row_data = []
    for label, value, fontname, size in rows:
        lines = _wrap(value, size, value_w, fontname)
        row_h = max(9.0, len(lines) * 12.0) + 9.0
        row_data.append((label, lines, fontname, size, row_h))
    total = kicker_h + title_h + 4.0 + sum(h for *_, h in row_data)

    def draw(page, y):
        _draw_text(page, _MARGIN, y + 9, "USEFUL INFORMATION", 7.0, _FONT_BOLD, _BLUE)
        _draw_text(page, _MARGIN, y + kicker_h + 10, "All useful information", 12.0, _FONT_BOLD, _INK)
        ry = y + kicker_h + title_h + 4.0
        for i, (label, lines, fontname, size, row_h) in enumerate(row_data):
            if i % 2 == 0:
                page.draw_rect(pymupdf.Rect(_MARGIN, ry, _MARGIN + _CONTENT_W, ry + row_h), color=None, fill=_ROW_BG)
            _draw_text(page, _MARGIN + 8, ry + 12.5, label, 7.0, _FONT_BOLD, _MUTED)
            vy = ry + 13.5
            for line in lines:
                _draw_text(page, _MARGIN + 8 + label_w, vy, line, size, fontname, _CHIP_TEXT if fontname == _FONT_MONO else _INK)
                vy += 12.0
            page.draw_line(pymupdf.Point(_MARGIN, ry + row_h), pymupdf.Point(_MARGIN + _CONTENT_W, ry + row_h), color=_ROW_BORDER, width=0.5)
            ry += row_h

    return total, draw


def _draw_band(page, cves, item, firmware, vendor_label, product_label, generated_at, severity):
    """The navy hero band — title, context line and severity pill."""
    page.draw_rect(pymupdf.Rect(0, 0, _PAGE_W, _BAND_H), color=None, fill=_NAVY)
    page.draw_rect(pymupdf.Rect(0, _BAND_H - 4.0, _PAGE_W, _BAND_H), color=None, fill=_SEVERITY_COLORS.get(severity, _MUTED))

    _draw_text(page, _MARGIN, 30, "NXO SWISS KNIFE · SECURITY REPORT", 7.5, _FONT_BOLD, _KICKER)

    pill = severity.upper()
    pill_w = _tw(pill, 8.5, _FONT_BOLD) + 22.0
    _rounded_rect(page, pymupdf.Rect(_PAGE_W - _MARGIN - pill_w, 21, _PAGE_W - _MARGIN, 41), fill=_SEVERITY_COLORS.get(severity, _MUTED), radius=0.5, border_width=0.0)
    _draw_text(page, _PAGE_W - _MARGIN - pill_w + 11, 35.5, pill, 8.5, _FONT_BOLD, _WHITE)

    if cves:
        title = " · ".join(cves[:4])
    else:
        title = item.get("title") or "Advisory without CVE"
    pill_x = _PAGE_W - _MARGIN - pill_w
    title_lines = _wrap(title, 17.0, pill_x - 8.0 - _MARGIN, _FONT_EXTRA)[:2]
    ty = 57.0
    for line in title_lines:
        _draw_text(page, _MARGIN, ty, line, 17.0, _FONT_EXTRA, _WHITE)
        ty += 22.0

    if cves:
        sub1 = item.get("title") or ""
    else:
        sub1 = f"{vendor_label} · {product_label}"
    sub1_lines = _wrap(sub1, 11.0, _CONTENT_W, _FONT_BOLD)[:2] if sub1 else []
    for line in sub1_lines:
        _draw_text(page, _MARGIN, ty + 9, line, 11.0, _FONT_BOLD, _SUB)
        ty += 15.0
    sub2 = f"{vendor_label} {product_label}"
    if firmware:
        sub2 += f" · firmware {firmware}"
    sub2 += f" · generated {generated_at} UTC"
    _draw_text(page, _MARGIN, ty + 9, sub2, 9.0, _FONT, _SUB)


def _draw_footer(page, generated_at):
    page.draw_line(
        pymupdf.Point(_MARGIN, _PAGE_H - _BOTTOM_MARGIN - 31.0),
        pymupdf.Point(_PAGE_W - _MARGIN, _PAGE_H - _BOTTOM_MARGIN - 31.0),
        color=_ROW_BORDER, width=0.75,
    )
    line1 = f"Generated by NXO Swiss Knife · Audit Firewall · one-page A4 report · {generated_at} UTC"
    _draw_text_centered(page, _PAGE_W / 2.0, _PAGE_H - _BOTTOM_MARGIN - 15.0, line1, 7.0, _FONT, _FAINT)
    _draw_text_centered(page, _PAGE_W / 2.0, _PAGE_H - _BOTTOM_MARGIN - 5.0, "Not a substitute for the vendor advisory", 7.0, _FONT, _FAINT)


def build_vulnerability_pdf(vendor, vendor_label, product_label, firmware, item, sections):
    """Render the one-page A4 PDF of one audited vulnerability.

    ``sections`` — subset of facts / description / releases / remediation /
    details (the form's "report content" selection). Returns the PDF bytes.
    """
    item = item or {}
    sections = [s for s in (sections or []) if s in _VALID_SECTIONS]
    if not sections:
        sections = ["facts"]

    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
    cves = [str(c) for c in (item.get("cves") or [])]
    severity = (item.get("severity") or "info").lower()
    full_description = _clean_description(item.get("short_desc") or item.get("title") or "")

    def blocks_for(description, section_list):
        blocks = []
        if "facts" in section_list:
            blocks.append(_facts_block(item, firmware, product_label, vendor_label))
        if cves and ("facts" in section_list or "description" in section_list):
            blocks.append(_chips_block(cves))
        if description is not None and "description" in section_list:
            blocks.append(_description_block(description, item))
        if "releases" in section_list:
            blocks.append(_releases_block(item))
        if "remediation" in section_list:
            blocks.append(_remediation_block(item, product_label, vendor_label))
        if "details" in section_list:
            blocks.append(_details_block(item))
        return blocks

    def total_height(description, section_list):
        blocks = blocks_for(description, section_list)
        if not blocks:
            return 0.0
        return sum(h for h, _ in blocks) + _BLOCK_GAP * (len(blocks) - 1)

    candidates = []
    for cap in _DESCRIPTION_CAPS:
        candidates.append((full_description if cap is None else full_description[:cap], sections))
    candidates.append((None, sections))  # description dropped entirely
    if "details" in sections:
        candidates.append((full_description[:130], [s for s in sections if s != "details"]))
        candidates.append((full_description[:60], [s for s in sections if s != "details"]))
        candidates.append((None, [s for s in sections if s != "details"]))

    chosen_desc, chosen_sections = candidates[-1]
    for desc, section_list in candidates:
        if total_height(desc, section_list) <= _AVAIL:
            chosen_desc, chosen_sections = desc, section_list
            break

    # ── Render ────────────────────────────────────────────────────────────
    doc = pymupdf.Document()
    page = doc.new_page(width=_PAGE_W, height=_PAGE_H)

    _draw_band(page, cves, item, firmware, vendor_label, product_label, generated_at, severity)

    y = _TOP
    for height, draw in blocks_for(chosen_desc, chosen_sections):
        draw(page, y)
        y += height + _BLOCK_GAP

    _draw_footer(page, generated_at)

    buffer = io.BytesIO()
    doc.save(buffer)
    doc.close()
    return buffer.getvalue()
