"""Asset tag rendering: PNG / JPG images, ZIP bundles and multi-tag PDF sheets.

One layout routine (`draw_tag`) drives two back-ends - Pillow for images and ReportLab for PDF - so the exported
images and the printed sheets look the same. QR modules are always drawn on whole pixels (images) or exact vector
squares (PDF) with a 4-module quiet zone, so codes stay sharp and scannable at any print size.
"""
import io
import os
import re
import zipfile
from io import BytesIO

from PIL import Image, ImageDraw, ImageFont

from ..qr import make_matrix

MM = 25.4
QUIET = 4          # modules of white around the code (QR specification)
MIN_MODULE_PX = 3  # below this a printed/exported code is unlikely to scan reliably
MAX_PX = 5000
MAX_TAGS = 1000

LOGO_SIZES = {"s": ("Small", 0.14, 10.0), "m": ("Medium", 0.20, 14.0), "l": ("Large", 0.30, 20.0)}   # label, share of tag height, max mm

PAPERS = {"A4": (210.0, 297.0), "A3": (297.0, 420.0), "A5": (148.0, 210.0), "Letter": (215.9, 279.4), "Legal": (215.9, 355.6)}

# Standard label sheets. Values are the manufacturers' published nominal layouts; printers differ slightly, so use the
# alignment offsets (X/Y) after a test print on plain paper held against a real label sheet.
PRESETS = {
    "default": dict(label="Default - 2 x 4 tags on A4 (92 x 56 mm)", paper="A4", w=92, h=56, cols=2, rows=4, left=None, top=None, gx=0, gy=0),
    "l7160": dict(label="Avery L7160 / J8160 - 3 x 7 (63.5 x 38.1 mm), A4", paper="A4", w=63.5, h=38.1, cols=3, rows=7, left=7.2, top=15.1, gx=2.5, gy=0),
    "l7163": dict(label="Avery L7163 / J8163 - 2 x 7 (99.1 x 38.1 mm), A4", paper="A4", w=99.1, h=38.1, cols=2, rows=7, left=4.65, top=15.1, gx=2.5, gy=0),
    "l7165": dict(label="Avery L7165 / J8165 - 2 x 4 (99.1 x 67.7 mm), A4", paper="A4", w=99.1, h=67.7, cols=2, rows=4, left=4.65, top=13.1, gx=2.5, gy=0),
    "l7161": dict(label="Avery L7161 / J8161 - 3 x 6 (63.5 x 46.6 mm), A4", paper="A4", w=63.5, h=46.6, cols=3, rows=6, left=7.2, top=8.7, gx=2.5, gy=0),
    "5160": dict(label="Avery 5160 - 3 x 10 (66.7 x 25.4 mm), Letter", paper="Letter", w=66.7, h=25.4, cols=3, rows=10, left=4.76, top=12.7, gx=3.2, gy=0),
    "5163": dict(label="Avery 5163 - 2 x 5 (101.6 x 50.8 mm), Letter", paper="Letter", w=101.6, h=50.8, cols=2, rows=5, left=4.2, top=12.7, gx=3.2, gy=0),
    "custom": dict(label="Custom - set size, margins and gaps below", paper="A4", w=92, h=56, cols=None, rows=None, left=10, top=10, gx=2, gy=2),
}


class TagError(ValueError):
    pass


# ------------------------------------------------------------------ details that can be printed on a tag
# (key, label shown in the screens, label printed before the value - "" prints the value alone, lines allowed)
# The Asset ID (and the QR code, header and company logo) are always on the tag; everything below is optional.
FIELD_GROUPS = (
    ("Identification", (("name", "Asset name", "", 2), ("property_no", "Property number", "Property No", 1), ("serial_no", "Serial number", "S/N", 1),
                        ("brand", "Brand", "Brand", 1), ("model", "Model", "Model", 1), ("category", "Category", "Category", 1))),
    ("Where and who", (("accountable", "Assigned to", "Assigned to", 1), ("department", "Department", "", 1), ("location", "Location", "", 2),
                       ("status", "Status", "Status", 1), ("condition", "Condition", "Condition", 1))),
    ("Purchase and warranty", (("acquisition_date", "Date acquired", "Acquired", 1), ("warranty_expiry", "Warranty until", "Warranty until", 1),
                               ("supplier", "Supplier", "Supplier", 1), ("invoice_no", "Invoice no.", "Invoice", 1))),
    ("Computer specifications (Laptop / Desktop)", (("os_version", "OS version", "OS", 1), ("cpu", "CPU", "CPU", 1), ("ram", "RAM", "RAM", 1),
                                                    ("storage", "Storage (ROM and type)", "Storage", 1))),
)
FIELDS = {k: (label, pl, ml) for _g, items in FIELD_GROUPS for k, label, pl, ml in items}
FIELD_KEYS = tuple(k for _g, items in FIELD_GROUPS for k, *_ in items)
NOTE_MAX = 80
_LEGACY = (("serial", "serial_no"), ("location", "location"), ("department", "department"))


def _getlist(args, k):
    gl = getattr(args, "getlist", None)
    if gl:
        return gl(k)
    v = args.get(k)
    return [] if v is None else list(v) if isinstance(v, (list, tuple)) else [v]


def canonical(keys):
    keys = set(keys)
    return [k for k in FIELD_KEYS if k in keys]


def default_fields(settings):
    """Details printed by default: the saved choice (Settings), or - on installations that never chose - the original behaviour."""
    raw = (settings.get("tag_fields") or "").strip()
    if raw == "none":
        return []
    if raw:
        return canonical(raw.split(","))
    return canonical(["name", "property_no"] + [k for flag, k in (("tag_show_serial", "serial_no"), ("tag_show_location", "location"), ("tag_show_department", "department"))
                                                  if settings.get(flag) == "1"])


def fields_from(args, settings):
    if args.get("opts") == "1":
        if args.get("fields_sent") == "1" or _getlist(args, "f"):
            return canonical(_getlist(args, "f"))
        # older-style link (?serial=1&location=1...): name and property number as before plus the three switches
        return canonical(["name", "property_no"] + [k for p, k in _LEGACY if args.get(p) == "1"])
    return default_fields(settings)


def _num(v, default, lo, hi, name):
    if v is None or str(v).strip() == "":
        return default
    try:
        x = float(v)
    except ValueError:
        raise TagError("%s must be a number." % name)
    if not lo <= x <= hi:
        raise TagError("%s must be between %g and %g." % (name, lo, hi))
    return x


def options_from(args, settings):
    """Build a validated options dict from request args + stored defaults."""
    g = lambda k, d=None: (args.get(k) if args.get(k) not in (None, "") else d)
    flag = lambda k, key: (args.get(k) == "1") if (args.get("opts") == "1") else (settings.get(key) == "1")
    o = dict(
        w=_num(g("w"), float(settings.get("tag_width_mm") or 92), 20, 300, "Tag width (mm)"),
        h=_num(g("h"), float(settings.get("tag_height_mm") or 56), 15, 300, "Tag height (mm)"),
        dpi=int(_num(g("dpi"), float(settings.get("tag_dpi") or 300), 72, 1200, "Resolution (DPI)")),
        show_logo=flag("logo", "tag_show_logo"), logo_file=None, logo_size=g("logo_size", settings.get("tag_logo_size") or "m"), font=settings.get("ui_font") or "default",
        paper=g("paper", "A4"), preset=g("preset", "default"),
        cols=g("cols"), rows=g("rows"), left=g("left"), top=g("top"), gx=g("gx"), gy=g("gy"),
        ox=_num(g("ox"), 0, -20, 20, "Horizontal alignment (mm)"), oy=_num(g("oy"), 0, -20, 20, "Vertical alignment (mm)"),
        guides=(args.get("guides") != "0"), quality=int(_num(g("quality"), 95, 60, 100, "JPG quality")),
    )
    o["fields"] = fields_from(args, settings)
    o["note"] = " ".join(((args.get("note") if args.get("opts") == "1" else settings.get("tag_note")) or "").split())[:NOTE_MAX]
    o["show_serial"], o["show_location"], o["show_department"] = ("serial_no" in o["fields"], "location" in o["fields"], "department" in o["fields"])
    if o["paper"] not in PAPERS:
        raise TagError("Unknown paper size.")
    if o["logo_size"] not in LOGO_SIZES:
        raise TagError("Unknown logo size.")
    if o["preset"] not in PRESETS:
        raise TagError("Unknown label layout.")
    return o


# ------------------------------------------------------------------ fonts
_W = "C:/Windows/Fonts/"
_DEFAULT_FONTS = [(_W + "arial.ttf", _W + "arialbd.ttf"),
                  ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
                  ("/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf", "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"),
                  ("/Library/Fonts/Arial.ttf", "/Library/Fonts/Arial Bold.ttf")]
_M = "/System/Library/Fonts/Supplemental/"
# The tag is drawn on the computer that runs the program, so these fonts must be installed THERE (TrueType files only).
FONT_FILES = {
    "segoe": [(_W + "segoeui.ttf", _W + "segoeuib.ttf")],
    "arial": [(_W + "arial.ttf", _W + "arialbd.ttf"), (_M + "Arial.ttf", _M + "Arial Bold.ttf"),
              ("/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf", "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf")],
    "centurygothic": [(_W + "GOTHIC.TTF", _W + "GOTHICB.TTF"), (_M + "Century Gothic.ttf", _M + "Century Gothic Bold.ttf")],
    "calibri": [(_W + "calibri.ttf", _W + "calibrib.ttf"), ("/usr/share/fonts/truetype/crosextra/Carlito-Regular.ttf", "/usr/share/fonts/truetype/crosextra/Carlito-Bold.ttf")],
    "verdana": [(_W + "verdana.ttf", _W + "verdanab.ttf"), (_M + "Verdana.ttf", _M + "Verdana Bold.ttf"),
                ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")],
    "tahoma": [(_W + "tahoma.ttf", _W + "tahomabd.ttf"), (_M + "Tahoma.ttf", _M + "Tahoma Bold.ttf")],
    "trebuchet": [(_W + "trebuc.ttf", _W + "trebucbd.ttf"), (_M + "Trebuchet MS.ttf", _M + "Trebuchet MS Bold.ttf")],
    "georgia": [(_W + "georgia.ttf", _W + "georgiab.ttf"), (_M + "Georgia.ttf", _M + "Georgia Bold.ttf"),
                ("/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf")],
    "times": [(_W + "times.ttf", _W + "timesbd.ttf"), (_M + "Times New Roman.ttf", _M + "Times New Roman Bold.ttf"),
              ("/usr/share/fonts/truetype/liberation/LiberationSerif-Regular.ttf", "/usr/share/fonts/truetype/liberation/LiberationSerif-Bold.ttf")],
    "mono": [(_W + "consola.ttf", _W + "consolab.ttf"), ("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf")],
}


def font_pair(key):
    """(regular, bold) font file paths for the chosen system font, or for the default font when that one is not installed on this computer."""
    for r, b in FONT_FILES.get(key or "", []) + _DEFAULT_FONTS:
        if os.path.exists(r) and os.path.exists(b):
            return r, b
    return None, None


_fcache = {}


def _font(bold, px, key=None):
    k = (bold, round(px, 1), key)
    if k not in _fcache:
        f = None
        r, b = font_pair(key)
        p = b if bold else r
        if p:
            try:
                f = ImageFont.truetype(p, max(6, int(round(px))))
            except OSError:
                f = None
        _fcache[k] = f or ImageFont.load_default(max(6, int(round(px))))
    return _fcache[k]


# ------------------------------------------------------------------ back-ends
class PilCanvas:
    def __init__(self, w_mm, h_mm, dpi, font=None):
        self.dpi, self.font = dpi, font
        self.k = dpi / MM
        self.W, self.H = int(round(w_mm * self.k)), int(round(h_mm * self.k))
        if self.W > MAX_PX or self.H > MAX_PX:
            raise TagError("That size and resolution would create an image larger than %d pixels. Lower the DPI." % MAX_PX)
        self.im = Image.new("RGB", (self.W, self.H), "white")
        self.d = ImageDraw.Draw(self.im)

    def px(self, mm):
        return mm * self.k

    def text_w(self, s, bold, pt):
        """Width in MILLIMETRES (the layout works in mm; Pillow measures in pixels)."""
        return self.d.textlength(s, font=_font(bold, pt / 72 * self.dpi, self.font)) / self.k

    def text(self, x, y_base, s, bold, pt, color):
        f = _font(bold, pt / 72 * self.dpi, self.font)
        self.d.text((self.px(x), self.px(y_base)), s, font=f, fill=color, anchor="ls")

    def rect(self, x, y, w, h, fill=None, outline=None, radius=0, dash=False, width_mm=0.2):
        box = (self.px(x), self.px(y), self.px(x + w) - 1, self.px(y + h) - 1)
        if radius:
            self.d.rounded_rectangle(box, radius=self.px(radius), fill=fill, outline=outline, width=max(1, int(self.px(width_mm))))
        elif dash:
            self._dashed(box, outline)
        else:
            self.d.rectangle(box, fill=fill, outline=outline, width=max(1, int(self.px(width_mm))))

    def _dashed(self, box, color, on=8, off=6):
        x0, y0, x1, y1 = [int(v) for v in box]
        for x in range(x0, x1, on + off):
            self.d.line((x, y0, min(x + on, x1), y0), fill=color)
            self.d.line((x, y1, min(x + on, x1), y1), fill=color)
        for y in range(y0, y1, on + off):
            self.d.line((x0, y, x0, min(y + on, y1)), fill=color)
            self.d.line((x1, y, x1, min(y + on, y1)), fill=color)

    def image(self, im, x, y, w, h):
        im = im.convert("RGBA").resize((max(1, int(self.px(w))), max(1, int(self.px(h)))), Image.LANCZOS)
        self.im.paste(im, (int(self.px(x)), int(self.px(y))), im)

    def qr(self, mat, x, y, size_mm):
        n = len(mat)
        box = int(self.px(size_mm))
        ms = box // (n + 2 * QUIET)
        if ms < MIN_MODULE_PX:
            raise TagError("The tag is too small (or the resolution too low) for a reliably scannable QR code. Use a larger tag or a higher DPI.")
        side = ms * (n + 2 * QUIET)
        qi = Image.new("L", (side, side), 255)
        qd = ImageDraw.Draw(qi)
        for r in range(n):
            row, c = mat[r], 0
            while c < n:
                if row[c]:
                    s = c
                    while c < n and row[c]:
                        c += 1
                    qd.rectangle(((s + QUIET) * ms, (r + QUIET) * ms, (c + QUIET) * ms - 1, (r + QUIET + 1) * ms - 1), fill=0)
                else:
                    c += 1
        off = (box - side) // 2
        self.im.paste(qi.convert("RGB"), (int(self.px(x)) + off, int(self.px(y)) + off))


class PdfCanvas:
    """ReportLab back-end. Coordinates passed in are mm from the top-left of the tag; (ox, oy) is the tag origin on the page."""

    def __init__(self, c, ox_mm, oy_top_mm, page_h_mm, fonts):
        from reportlab.lib.units import mm
        self.c, self.mm, self.ox, self.oy, self.ph, self.fonts = c, mm, ox_mm, oy_top_mm, page_h_mm, fonts

    def _y(self, y):
        return (self.ph - (self.oy + y)) * self.mm

    def text_w(self, s, bold, pt):
        from reportlab.pdfbase.pdfmetrics import stringWidth
        return stringWidth(s, self.fonts[1 if bold else 0], pt) / self.mm

    def text(self, x, y_base, s, bold, pt, color):
        from reportlab.lib import colors
        self.c.setFillColor(colors.HexColor(color) if isinstance(color, str) else colors.Color(*[v / 255 for v in color]))
        self.c.setFont(self.fonts[1 if bold else 0], pt)
        self.c.drawString((self.ox + x) * self.mm, self._y(y_base), s)

    def rect(self, x, y, w, h, fill=None, outline=None, radius=0, dash=False, width_mm=0.2):
        from reportlab.lib import colors
        col = lambda v: colors.HexColor(v) if isinstance(v, str) else colors.Color(*[t / 255 for t in v])
        if fill:
            self.c.setFillColor(col(fill))
        if outline:
            self.c.setStrokeColor(col(outline))
            self.c.setLineWidth(width_mm * self.mm)
        self.c.setDash(2, 2) if dash else self.c.setDash()
        args = ((self.ox + x) * self.mm, self._y(y + h), w * self.mm, h * self.mm)
        if radius:
            self.c.roundRect(*args, radius * self.mm, stroke=1 if outline else 0, fill=1 if fill else 0)
        else:
            self.c.rect(*args, stroke=1 if outline else 0, fill=1 if fill else 0)
        self.c.setDash()

    def image(self, im, x, y, w, h):
        from reportlab.lib.utils import ImageReader
        self.c.drawImage(ImageReader(im), (self.ox + x) * self.mm, self._y(y + h), w * self.mm, h * self.mm, mask="auto")

    def qr(self, mat, x, y, size_mm):
        from reportlab.lib import colors
        n = len(mat)
        cell = size_mm / (n + 2 * QUIET)
        if cell < 0.3:
            raise TagError("The tag is too small for a reliably scannable QR code. Use a larger tag.")
        self.c.setFillColor(colors.white)
        self.c.rect((self.ox + x) * self.mm, self._y(y + size_mm), size_mm * self.mm, size_mm * self.mm, stroke=0, fill=1)
        self.c.setFillColor(colors.black)
        for r in range(n):
            row, cx = mat[r], 0
            while cx < n:
                if row[cx]:
                    s = cx
                    while cx < n and row[cx]:
                        cx += 1
                    self.c.rect((self.ox + x + (s + QUIET) * cell) * self.mm, self._y(y + (r + QUIET + 1) * cell),
                                (cx - s) * cell * self.mm + 0.12, cell * self.mm + 0.12, stroke=0, fill=1)
                else:
                    cx += 1


class MeasureCanvas(PilCanvas):
    """Draws nothing; used to find out whether the chosen details fit on a tag."""
    measure = True

    def text(self, *a, **k):
        pass

    def rect(self, *a, **k):
        pass

    def image(self, *a, **k):
        pass

    def qr(self, *a, **k):
        pass


# ------------------------------------------------------------------ the layout
NAVY, GOLD, GREY, INK = "#0b1f3a", "#9db8f2", "#475569", "#000000"      # navy + light-blue accent (GOLD name is historical)


def _wrap(cv, text, bold, pt, max_w, max_lines):
    words, lines, cur = str(text).split(), [], ""
    for w in words:
        t = (cur + " " + w).strip()
        if cv.text_w(t, bold, pt) <= max_w or not cur:
            cur = t
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    lines = lines[:max_lines]
    out = []
    for ln in lines:      # hard-truncate anything that still does not fit (marked with "...")
        if cv.text_w(ln, bold, pt) > max_w:
            while cv.text_w(ln + "...", bold, pt) > max_w and len(ln) > 1:
                ln = ln[:-1]
            ln = ln.rstrip() + "..."
        out.append(ln)
    return out


def draw_tag(cv, w, h, a, url, org, brand, logo, o, outline=True):
    """Draw one tag onto `cv` (mm coordinates, origin top-left)."""
    s = max(0.55, min(2.2, min(w / 92.0, h / 56.0)))
    pad = max(1.4, 3.0 * s)
    if outline:
        cv.rect(0, 0, w, h, outline="#999999", dash=True) if o.get("guides", True) else None
    head_h = max(5.2, min(11.0, h * 0.19))
    cv.rect(pad, pad, w - 2 * pad, head_h, fill=NAVY, radius=1.2 * s)
    lg = head_h - 2.0
    cv.image(logo, pad + 1.0, pad + 1.0, lg, lg)
    tx = pad + 1.0 + lg + 1.4
    cv.text(tx, pad + head_h * 0.47, cv_trunc(cv, org, True, 8.5 * s, w - tx - pad - 1), True, 8.5 * s, "#ffffff")
    cv.text(tx, pad + head_h * 0.86, cv_trunc(cv, "PROPERTY TAG  |  " + brand, False, 6.2 * s, w - tx - pad - 1), False, 6.2 * s, GOLD)
    qs = min(h - head_h - 3 * pad, w * 0.42)
    qx, qy = w - pad - qs, h - pad - qs
    cv.qr(None if getattr(cv, "measure", False) else make_matrix(url), qx, qy, qs)
    left, right = pad, qx - pad * 0.8
    y = pad + head_h + pad * 1.3 + 3.4 * s
    maxw = right - left
    bottom = h - pad
    if o.get("show_logo"):                       # company logo, bottom-left, left of the QR code; the text above stops before it
        img = _company_logo(o, logo)
        _l, frac, cap = LOGO_SIZES[o.get("logo_size", "m")]
        box_h = max(5.0, min(cap, h * frac))
        box_w = min(maxw, box_h * 4.0)                 # a wide logo may use the full width left of the QR code
        iw, ih = img.size
        k = min(box_w / iw, box_h / ih)
        lw, lh = iw * k, ih * k
        cv.image(img, left, h - pad - lh, lw, lh)
        bottom = h - pad - box_h - pad * 0.6
    clipped = _draw_details(cv, a, o, s, left, y, maxw, bottom)
    return clipped


def _value(a, key):
    """Printable value of one detail, or "" when the asset has none."""
    try:
        if key == "storage":
            v = " ".join(x for x in (str(a["rom"] or "").strip(), str(a["rom_type"] or "").strip()) if x)
        elif key == "accountable":
            v = a["accountable"] or a["custodian"]
        else:
            v = a[key]
    except (KeyError, IndexError, TypeError):
        v = ""
    return " ".join(str(v).split()) if v not in (None, "") else ""


def _wanted(o):
    f = o.get("fields")
    if f is None:     # callers that still pass the three original switches
        f = ["name", "property_no"] + [k for flag, k in (("show_serial", "serial_no"), ("show_department", "department"), ("show_location", "location")) if o.get(flag)]
    return list(f)


def _draw_details(cv, a, o, s, left, y_start, maxw, bottom):
    """Asset ID, then the chosen details, then the free note. Text shrinks (down to 60 %) so that everything chosen fits; returns True if something still had to be left out."""
    fields = set(_wanted(o))
    note = (o.get("note") or "").strip()
    order = [k for k in ("property_no", "name") if k in fields] + [k for k in FIELD_KEYS if k in fields and k not in ("property_no", "name")]

    def entries(ds):
        out = []
        for k in order:
            v = _value(a, k)
            if not v:
                continue
            _label, pl, ml = FIELDS[k]
            if k == "name":
                out.append((v, True, 8.5 * s * ds, INK, 3.7 * s * ds, ml))
            elif k == "property_no":
                out.append(("Property No: %s" % v, False, 7.2 * s * ds, GREY, 3.6 * s * ds, 1))
            else:
                out.append(("%s: %s" % (pl, v) if pl else v, False, 7 * s * ds, GREY, (3.0 if ml > 1 else 3.2) * s * ds, ml))
        if note:
            out.append((note, True, 7.2 * s * ds, NAVY, 3.4 * s * ds, 2))
        return out

    head = _wrap(cv, a["asset_id"], True, 11.5 * s, maxw, 1)
    y = y_start
    lines = []
    for ds in (1.0, 0.92, 0.84, 0.76, 0.68, 0.6):
        lines = [(ln, b, pt, col, lead) for txt, b, pt, col, lead, ml in entries(ds) for ln in _wrap(cv, txt, b, pt, maxw, ml)]
        need = y + 4.6 * s * len(head) + sum(x[4] for x in lines[:-1])      # baseline of the last line
        if need <= bottom:
            break
    clipped = False
    for ln in head:
        if y > bottom:
            clipped = True
            break
        cv.text(left, y, ln, True, 11.5 * s, INK)
        y += 4.6 * s
    for ln, b, pt, col, lead in lines:
        if y > bottom:
            clipped = True
            break
        cv.text(left, y, ln, b, pt, col)
        y += lead
    return clipped


def cv_trunc(cv, text, bold, pt, max_w):
    t = str(text or "")
    while cv.text_w(t, bold, pt) > max_w and len(t) > 1:
        t = t[:-1]
    return t


_lcache = {}


def _company_logo(o, fallback):
    """The uploaded company logo, or the built-in logo when none was uploaded."""
    p = o.get("logo_file")
    if p and os.path.exists(p):
        key = (p, os.path.getmtime(p))
        if key not in _lcache:
            _lcache.clear()
            _lcache[key] = Image.open(p).convert("RGBA")
        return _lcache[key]
    return fallback


def _logo(root):
    return Image.open(os.path.join(root, "app", "static", "img", "logo.png")).convert("RGBA")


def _safe_name(s):
    return re.sub(r"[^A-Za-z0-9._-]", "_", str(s))[:80] or "tag"


# ------------------------------------------------------------------ public API
def tag_image(a, base_url, org, brand, root, o, fmt="png"):
    """Return (bytes, mimetype, extension) for one tag."""
    cv = PilCanvas(o["w"], o["h"], o["dpi"], o.get("font"))
    draw_tag(cv, o["w"], o["h"], a, "%s/asset/%s" % (base_url.rstrip("/"), a["asset_id"]), org, brand, _logo(root), dict(o, guides=False), outline=False)
    # thin solid border so a cut line exists on exported images
    cv.d.rectangle((0, 0, cv.W - 1, cv.H - 1), outline=(153, 153, 153), width=max(1, int(cv.px(0.2))))
    buf = BytesIO()
    if fmt in ("jpg", "jpeg"):
        cv.im.save(buf, "JPEG", quality=o["quality"], subsampling=0, optimize=True, dpi=(o["dpi"], o["dpi"]))
        return buf.getvalue(), "image/jpeg", "jpg"
    cv.im.save(buf, "PNG", dpi=(o["dpi"], o["dpi"]), optimize=True)
    return buf.getvalue(), "image/png", "png"


def tags_zip(assets, base_url, org, brand, root, o, fmt="png"):
    buf = BytesIO()
    used = set()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for a in assets:
            data, _m, ext = tag_image(a, base_url, org, brand, root, o, fmt)
            name = _safe_name(a["asset_id"])
            while name in used:
                name += "_"
            used.add(name)
            z.writestr("%s.%s" % (name, ext), data)
    buf.seek(0)
    return buf


def sheet_geometry(o):
    """Resolve preset/custom options into concrete page geometry (mm). Raises TagError if tags do not fit."""
    pr = PRESETS[o["preset"]]
    custom = o["preset"] == "custom"
    pw, ph = PAPERS[o["paper"] if custom or o["preset"] == "default" and o.get("paper") != "A4" else pr["paper"]]
    if not custom and o["preset"] != "default":
        pw, ph = PAPERS[pr["paper"]]
        w, h, cols, rows, left, top, gx, gy = pr["w"], pr["h"], pr["cols"], pr["rows"], pr["left"], pr["top"], pr["gx"], pr["gy"]
    else:
        w, h = o["w"], o["h"]
        gx = _num(o["gx"], pr["gx"], 0, 50, "Horizontal gap (mm)")
        gy = _num(o["gy"], pr["gy"], 0, 50, "Vertical gap (mm)")
        left = None if o["left"] in (None, "") and o["preset"] == "default" else _num(o["left"], pr["left"] if pr["left"] is not None else 10, 0, 100, "Left margin (mm)")
        top = None if o["top"] in (None, "") and o["preset"] == "default" else _num(o["top"], pr["top"] if pr["top"] is not None else 10, 0, 100, "Top margin (mm)")
        cols = int(_num(o["cols"], 0, 0, 20, "Tags across")) or None
        rows = int(_num(o["rows"], 0, 0, 40, "Tags down")) or None
        mx = (left if left is not None else 8)
        my = (top if top is not None else 8)
        cols = cols or max(1, int((pw - 2 * mx + gx) // (w + gx)))
        rows = rows or max(1, int((ph - 2 * my + gy) // (h + gy)))
        if left is None:
            left = (pw - (cols * w + (cols - 1) * gx)) / 2
        if top is None:
            top = (ph - (rows * h + (rows - 1) * gy)) / 2
    if left + cols * w + (cols - 1) * gx > pw + 0.01 or top + rows * h + (rows - 1) * gy > ph + 0.01:
        raise TagError("%d x %d tags of %g x %g mm do not fit on %s with those margins. Reduce the tag size, count or margins." % (cols, rows, w, h, o["paper"] if custom else pr["paper"]))
    if w < 20 or h < 15:
        raise TagError("Tags must be at least 20 x 15 mm.")
    return dict(pw=pw, ph=ph, w=w, h=h, cols=cols, rows=rows, left=left + o["ox"], top=top + o["oy"], gx=gx, gy=gy)


def tags_pdf(assets, base_url, org, brand, root, o, fonts):
    from reportlab.lib.units import mm
    from reportlab.pdfgen import canvas
    geo = sheet_geometry(o)
    logo = _logo(root)
    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=(geo["pw"] * mm, geo["ph"] * mm))
    c.setTitle("Asset Tags")
    per = geo["cols"] * geo["rows"]
    for i, a in enumerate(assets):
        if i and i % per == 0:
            c.showPage()
        k = i % per
        x = geo["left"] + (k % geo["cols"]) * (geo["w"] + geo["gx"])
        y = geo["top"] + (k // geo["cols"]) * (geo["h"] + geo["gy"])
        cv = PdfCanvas(c, x, y, geo["ph"], fonts)
        draw_tag(cv, geo["w"], geo["h"], a, "%s/asset/%s" % (base_url.rstrip("/"), a["asset_id"]), org, brand, logo, o)
    if not assets:
        c.drawString(20 * mm, (geo["ph"] - 20) * mm, "No tags selected.")
    c.save()
    buf.seek(0)
    return buf, geo, max(1, -(-len(assets) // per))


def check_fit(assets, o, root, geo, limit=300):
    """How many of the (first `limit`) tags cannot show every chosen detail, even at the smallest text size."""
    if not o.get("fields") and not o.get("note"):
        return 0
    logo = _logo(root)
    bad = 0
    for a in assets[:limit]:
        cv = MeasureCanvas(geo["w"], geo["h"], 150, o.get("font"))
        if draw_tag(cv, geo["w"], geo["h"], a, "x", "", "", logo, o, outline=False):
            bad += 1
    return bad
