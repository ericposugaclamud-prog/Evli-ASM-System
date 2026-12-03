"""PDF generation with ReportLab: asset tags, inspection reports, tabular reports."""
import os
import re
from io import BytesIO

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader, simpleSplit
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas
from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from ..constants import APP_NAME
from ..qr import make_matrix

NAVY = colors.HexColor("#14284b")
GOLD = colors.HexColor("#2563eb")      # accent (blue; the name is historical)
GREY = colors.HexColor("#5b6578")
LIGHT = colors.HexColor("#eef1f6")

_font_cache = {}


def fonts():
    if _font_cache:
        return _font_cache["r"], _font_cache["b"]
    pairs = [("C:/Windows/Fonts/arial.ttf", "C:/Windows/Fonts/arialbd.ttf"),
             ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")]
    for r, b in pairs:
        if os.path.exists(r) and os.path.exists(b):
            try:
                pdfmetrics.registerFont(TTFont("PicSans", r))
                pdfmetrics.registerFont(TTFont("PicSans-Bold", b))
                _font_cache.update(r="PicSans", b="PicSans-Bold")
                return "PicSans", "PicSans-Bold"
            except Exception:
                pass
    _font_cache.update(r="Helvetica", b="Helvetica-Bold")
    return "Helvetica", "Helvetica-Bold"


def tag_fonts(key):
    """ReportLab font names for the asset tags in the system font chosen in Settings (default font when that file is not installed)."""
    from .tags import font_pair
    r, b = font_pair(key)
    if not r:
        return fonts()
    n = "Tag_%s" % re.sub(r"\W", "", key or "default")
    try:
        if n not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont(n, r))
            pdfmetrics.registerFont(TTFont(n + "-Bold", b))
        return n, n + "-Bold"
    except Exception:
        return fonts()


def T(s):
    """Make text safe for the active font."""
    s = "" if s is None else str(s)
    r, _ = fonts()
    if r == "Helvetica":
        return s.encode("latin-1", "replace").decode("latin-1")
    return s


def logo_path(app_root):
    return os.path.join(app_root, "app", "static", "img", "logo.png")


def draw_qr(c, text, x, y, size):
    mat = make_matrix(text)
    n = len(mat)
    quiet = 2
    cell = size / (n + quiet * 2)
    c.setFillColor(colors.white)
    c.rect(x, y, size, size, stroke=0, fill=1)
    c.setFillColor(colors.black)
    for r in range(n):
        row = mat[r]
        cx = 0
        while cx < n:
            if row[cx]:
                s = cx
                while cx < n and row[cx]:
                    cx += 1
                c.rect(x + (s + quiet) * cell, y + size - (r + quiet + 1) * cell, (cx - s) * cell + 0.15, cell + 0.15, stroke=0, fill=1)
            else:
                cx += 1


# ------------------------------------------------------------------ tags
def tags_pdf(assets, base_url, org, root, show_serial=True, show_location=True):
    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    c.setTitle("Asset Tags")
    reg, bold = fonts()
    W, H = A4
    tw, th = 92 * mm, 56 * mm
    cols, rows = 2, 4
    mx = (W - cols * tw) / 2
    my = (H - rows * th) / 2
    logo = ImageReader(logo_path(root))
    per = cols * rows
    for i, a in enumerate(assets):
        if i and i % per == 0:
            c.showPage()
        k = i % per
        x = mx + (k % cols) * tw
        y = H - my - (k // cols + 1) * th
        c.setStrokeColor(GREY)
        c.setLineWidth(0.6)
        c.setDash(2, 2)
        c.rect(x, y, tw, th)  # cut guide
        c.setDash()
        pad = 3 * mm
        c.setFillColor(NAVY)
        c.roundRect(x + pad, y + th - pad - 10 * mm, tw - 2 * pad, 10 * mm, 1.5 * mm, stroke=0, fill=1)
        c.drawImage(logo, x + pad + 1.2 * mm, y + th - pad - 8.8 * mm, 7.6 * mm, 7.6 * mm, mask="auto")
        c.setFillColor(colors.white)
        c.setFont(bold, 8.5)
        c.drawString(x + pad + 10.5 * mm, y + th - pad - 4.4 * mm, T(org)[:34])
        c.setFont(reg, 6.5)
        c.setFillColor(colors.HexColor("#9db8f2"))
        c.drawString(x + pad + 10.5 * mm, y + th - pad - 7.8 * mm, "PROPERTY TAG  |  EVLI Asset Management System")
        qs = 30 * mm
        qx = x + tw - pad - qs
        qy = y + pad + 2.6 * mm
        draw_qr(c, "%s/asset/%s" % (base_url.rstrip("/"), a["asset_id"]), qx, qy, qs)
        c.setFillColor(colors.black)
        lx = x + pad
        ty = y + th - pad - 15.5 * mm
        c.setFont(bold, 11.5)
        c.drawString(lx, ty, T(a["asset_id"]))
        ty -= 4.5 * mm
        c.setFont(reg, 7.5)
        c.setFillColor(GREY)
        c.drawString(lx, ty, T("Property No: %s" % a["property_no"]))
        ty -= 5 * mm
        c.setFillColor(colors.black)
        c.setFont(bold, 8.5)
        for line in simpleSplit(T(a["name"]), bold, 8.5, tw - 2 * pad - qs - 3 * mm)[:2]:
            c.drawString(lx, ty, line)
            ty -= 3.8 * mm
        c.setFont(reg, 7)
        c.setFillColor(GREY)
        if show_serial and a["serial_no"]:
            c.drawString(lx, ty - 0.5 * mm, T("S/N: %s" % a["serial_no"])[:38])
            ty -= 3.4 * mm
        if show_location and a["location"]:
            for line in simpleSplit(T(a["location"]), reg, 7, tw - 2 * pad - qs - 3 * mm)[:2]:
                c.drawString(lx, ty - 0.5 * mm, line)
                ty -= 3.2 * mm
        c.setFont(reg, 5.5)
        c.drawCentredString(qx + qs / 2, y + pad - 0.4 * mm, "Scan to view record")
    if not assets:
        c.setFont(reg, 12)
        c.drawString(40, H - 60, "No assets selected.")
    c.save()
    buf.seek(0)
    return buf


# ------------------------------------------------------------------ inspection report
def _header(c, root, title, subtitle, W, H):
    c.setFillColor(NAVY)
    c.rect(0, H - 28 * mm, W, 28 * mm, stroke=0, fill=1)
    c.drawImage(ImageReader(logo_path(root)), 14 * mm, H - 24 * mm, 17 * mm, 17 * mm, mask="auto")
    reg, bold = fonts()
    c.setFillColor(colors.white)
    c.setFont(bold, 15)
    c.drawString(36 * mm, H - 14 * mm, T(APP_NAME))
    c.setFont(reg, 9)
    c.setFillColor(colors.HexColor("#9db8f2"))
    c.drawString(36 * mm, H - 20 * mm, T(subtitle))
    c.setFillColor(colors.white)
    c.setFont(bold, 12)
    c.drawRightString(W - 14 * mm, H - 14 * mm, T(title))


def inspection_pdf(insp, asset, org, root, attachments=()):
    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    W, H = A4
    reg, bold = fonts()
    c.setTitle("Inspection Report " + insp["report_no"])
    _header(c, root, "INSPECTION REPORT", org, W, H)
    y = H - 36 * mm
    left, right = 14 * mm, W - 14 * mm

    def kv(label, value, x, yy, w):
        c.setFont(reg, 7)
        c.setFillColor(GREY)
        c.drawString(x, yy, T(label))
        c.setFont(bold, 9)
        c.setFillColor(colors.black)
        lines = simpleSplit(T(value or "-"), bold, 9, w)
        c.drawString(x, yy - 4 * mm, lines[0] if lines else "-")

    def section(title):
        nonlocal y
        y -= 4 * mm
        c.setFillColor(LIGHT)
        c.rect(left, y - 1.5 * mm, right - left, 6 * mm, stroke=0, fill=1)
        c.setFillColor(NAVY)
        c.setFont(bold, 9.5)
        c.drawString(left + 2 * mm, y + 0.5 * mm, T(title))
        y -= 8 * mm

    def para(label, text):
        nonlocal y
        c.setFont(bold, 8.5)
        c.setFillColor(colors.black)
        c.drawString(left, y, T(label))
        y -= 4 * mm
        c.setFont(reg, 9)
        lines = simpleSplit(T(text or "-"), reg, 9, right - left)
        for ln in lines[:12]:
            c.drawString(left + 2 * mm, y, ln)
            y -= 4 * mm
        y -= 1.5 * mm

    colw = (right - left) / 3
    kv("Report No.", insp["report_no"], left, y, colw)
    kv("Inspection Date", insp["inspection_date"], left + colw, y, colw)
    kv("Priority", insp["priority"], left + 2 * colw, y, colw)
    y -= 11 * mm
    section("Asset")
    kv("Asset ID", asset["asset_id"], left, y, colw)
    kv("Property No.", asset["property_no"], left + colw, y, colw)
    kv("Asset Name", insp["snap_asset_name"] or asset["name"], left + 2 * colw, y, colw)
    y -= 11 * mm
    kv("Location (at inspection)", insp["snap_location"], left, y, colw * 1.5)
    kv("Accountable Person", insp["snap_accountable"], left + colw * 1.5, y, colw * 1.5)
    y -= 11 * mm
    kv("Serial No.", asset["serial_no"], left, y, colw)
    kv("Category", asset["category"], left + colw, y, colw)
    kv("Brand / Model", ("%s %s" % (asset["brand"] or "", asset["model"] or "")).strip(), left + 2 * colw, y, colw)
    y -= 9 * mm
    section("Inspector")
    kv("Inspector", insp["inspector_name"], left, y, colw)
    kv("Position", insp["inspector_position"], left + colw, y, colw)
    kv("Department / Office", insp["office"], left + 2 * colw, y, colw)
    y -= 9 * mm
    section("Physical verification and condition")
    kv("Verification result", insp["verification"], left, y, colw * 1.5)
    kv("Condition rating", insp["condition"], left + colw * 1.5, y, colw * 1.5)
    y -= 9 * mm
    section("Findings")
    para("Physical condition", insp["physical_condition"])
    para("Functional condition", insp["functional_condition"])
    para("Observed issues", insp["observed_issues"])
    para("Defects", insp["defects"])
    para("Missing parts", insp["missing_parts"])
    para("Recommendations", insp["recommendations"])
    para("Corrective actions required", insp["corrective_actions"])
    if attachments:
        para("Evidence attached", ", ".join(a["filename"] for a in attachments))
    # signatures
    sy = max(y - 10 * mm, 38 * mm)
    c.setStrokeColor(colors.black)
    c.setLineWidth(0.6)
    for i, (lab, nm) in enumerate((("Inspected by", insp["inspector_name"]), ("Accountable person (acknowledged)", insp["snap_accountable"]),
                                    ("Noted / approved by", ""))):
        x0 = left + i * colw
        c.line(x0, sy, x0 + colw - 6 * mm, sy)
        c.setFont(reg, 7.5)
        c.setFillColor(GREY)
        c.drawString(x0, sy - 4 * mm, T(lab))
        c.setFillColor(colors.black)
        c.setFont(bold, 8)
        c.drawString(x0, sy + 2 * mm, T(nm or "")[:34])
        c.setFont(reg, 7.5)
        c.setFillColor(GREY)
        c.drawString(x0, sy - 8 * mm, "Date: ____________")
    c.setFont(reg, 7)
    c.setFillColor(GREY)
    c.drawString(left, 12 * mm, T("%s - %s - generated report, record is immutable once filed" % (APP_NAME, insp["report_no"])))
    c.save()
    buf.seek(0)
    return buf


# ------------------------------------------------------------------ table reports
def table_pdf(title, subtitle, columns, rows, root, totals=None, org="", filters="", footer="", brand=""):
    buf = BytesIO()
    reg, bold = fonts()
    page = landscape(A4)
    doc = SimpleDocTemplate(buf, pagesize=page, leftMargin=12 * mm, rightMargin=12 * mm, topMargin=30 * mm, bottomMargin=14 * mm,
                            title=title)
    st = ParagraphStyle("c", fontName=reg, fontSize=7.2, leading=8.8)
    sth = ParagraphStyle("h", fontName=bold, fontSize=7.4, leading=9, textColor=colors.white)
    data = [[Paragraph(T(c[0]), sth) for c in columns]]
    for r in rows:
        line = []
        for v, c in zip(r, columns):
            if c[2] == "money":
                v = "{:,.2f}".format(float(v or 0))
            line.append(Paragraph(T("" if v is None else v).replace("&", "&amp;").replace("<", "&lt;"), st))
        data.append(line)
    if totals and rows:
        data.append([Paragraph("<b>%s</b>" % T(totals[i] if i < len(totals) and totals[i] is not None else ""), st) for i in range(len(columns))])
    avail = page[0] - 24 * mm
    weights = [{"money": 1.0, "int": 0.7, "date": 0.9}.get(c[2], 1.4) for c in columns]
    cw = [avail * w / sum(weights) for w in weights]
    t = Table(data, colWidths=cw, repeatRows=1)
    style = [("BACKGROUND", (0, 0), (-1, 0), NAVY), ("VALIGN", (0, 0), (-1, -1), "TOP"),
             ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, LIGHT]),
             ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#c9cfda")),
             ("LEFTPADDING", (0, 0), (-1, -1), 3), ("RIGHTPADDING", (0, 0), (-1, -1), 3)]
    if totals and rows:
        style.append(("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#f3e6c8")))
    t.setStyle(TableStyle(style))
    story = [Paragraph(T("Filters applied: %s" % (filters or "none")).replace("&", "&amp;").replace("<", "&lt;"), ParagraphStyle("f", fontName=reg, fontSize=7.5, textColor=GREY, spaceAfter=3))]
    story.append(t if rows else Paragraph(T("No records match this report."), getSampleStyleSheet()["Normal"]))
    sig = Table([[Paragraph(T(x), ParagraphStyle("s", fontName=reg, fontSize=8)) for x in ("Prepared by", "Reviewed / verified by", "Approved by")],
                 ["", "", ""], [Paragraph(T("Name, signature and date"), ParagraphStyle("s2", fontName=reg, fontSize=7, textColor=GREY))] * 3],
                colWidths=[(page[0] - 24 * mm) / 3] * 3, rowHeights=[None, 14 * mm, None])
    sig.setStyle(TableStyle([("LINEBELOW", (0, 1), (-1, 1), 0.6, colors.black), ("LEFTPADDING", (0, 0), (-1, -1), 2), ("RIGHTPADDING", (0, 0), (-1, -1), 18)]))
    story += [Spacer(1, 10 * mm), KeepTogether([sig])]

    def deco(c, d):
        c.saveState()
        W, H = page
        _header(c, root, title.upper()[:60], org or subtitle, W, H)
        c.setFont(reg, 7)
        c.setFillColor(GREY)
        c.drawString(12 * mm, 8 * mm, T("%s | %s%s" % (brand or APP_NAME, subtitle, (" | " + footer) if footer else "")))
        c.drawRightString(W - 12 * mm, 8 * mm, "Page %d" % d.page)
        c.restoreState()
    doc.build(story, onFirstPage=deco, onLaterPages=deco)
    buf.seek(0)
    return buf
