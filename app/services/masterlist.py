"""Import of the PBSR "Masterlist Asset Inventory" workbook (hardware, workstations, servers, network, printers, ONUs, Digiboxes, CCTV).

This is an opening-balance load of equipment that already exists, so it is not a purchase and is not blocked by the purchase-only rule.
It is staged first (nothing is saved until the preview is confirmed), runs in ONE transaction, is audited, and can be re-run safely:
every record carries a stable `source_ref`, and a record already in the system is skipped, never duplicated or overwritten.
"""
import ast
import calendar
import io
import json
import re
from datetime import date, datetime

from openpyxl import load_workbook

from ..db import audit, next_asset_id, next_doc_no, now, today
from . import specs as spx

MAX_BYTES = 8 * 1024 * 1024
KIND = "masterlist"
PREFIX = "PBSR"

# sheet -> label shown in the preview
SHEETS = {"WORKSTATIONS": "Workstations (laptops and desktops)", "SERVERS": "Servers", "PRINTER": "Printers", "NETWORK EQUIPMENT": "Network equipment",
          "MODEM": "ONU / modems (tagged list)", "Digibox": "Digiboxes (vision boxes)", "CCTV": "CCTV",
          "Sheet1": "Legacy hardware list (Sheet1)", "Sheet1 phones": "Company phones (Sheet1)"}
ORDER = list(SHEETS)          # processing order = precedence when two sheets list the same serial number

CAT = dict(laptop="Laptop", desktop="Desktop", server="Server", network="Network Equipment", printer="Printer", phone="Mobile Phone",
           onu="ONU / Modem", digibox="Digibox (Vision Box)", cctv="CCTV")
IT_DEPT = "Information Technology"
FIELDS = ("ref", "sheet", "row", "name", "category", "brand", "model", "serial_no", "property_no", "department", "person", "custodian", "acquisition_date",
          "acquisition_cost", "assigned_date", "status", "description", "remarks", "room", "current_location", "os_version", "cpu", "ram", "rom", "rom_type")


class MasterlistError(ValueError):
    pass


# ---------------------------------------------------------------- small helpers
def txt(v):
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return re.sub(r"\s+", " ", str(v).replace("\xa0", " ")).strip()


def _arith(expr):
    """Evaluate a plain arithmetic formula such as =20814.6+2497.752 (no cell references, no functions)."""
    def ev(n):
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)):
            return n.value
        if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.USub):
            return -ev(n.operand)
        if isinstance(n, ast.BinOp) and isinstance(n.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)):
            a, b = ev(n.left), ev(n.right)
            return a + b if isinstance(n.op, ast.Add) else a - b if isinstance(n.op, ast.Sub) else a * b if isinstance(n.op, ast.Mult) else a / b
        raise ValueError
    try:
        return ev(ast.parse(expr.lstrip("="), mode="eval").body)
    except Exception:
        return None


def money(v):
    if v is None or v == "":
        return None
    if isinstance(v, str):
        v = v.strip()
        if v.startswith("="):
            v = _arith(v)
        else:
            try:
                v = float(v.replace(",", ""))
            except ValueError:
                return None
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return round(v, 2) if v >= 0 else None


MONTHS = {m.lower(): i for i, m in enumerate(calendar.month_name) if m}
MONTHS.update({m.lower(): i for i, m in enumerate(calendar.month_abbr) if m})


def when(v):
    """-> (iso 'YYYY-MM-DD' or None, exact?, text as recorded). A year or month/year is stored as the first day of that period."""
    if v is None or v == "":
        return None, False, ""
    if isinstance(v, datetime):
        v = v.date()
    if isinstance(v, date):
        return v.isoformat(), True, v.isoformat()
    raw = txt(v)
    if isinstance(v, (int, float)) and 1950 <= int(v) <= 2100:
        return "%04d-01-01" % int(v), False, str(int(v))
    m = re.fullmatch(r"([A-Za-z]+)\.?,?\s+(\d{4})", raw)
    if m and m.group(1).lower() in MONTHS:
        return "%s-%02d-01" % (m.group(2), MONTHS[m.group(1).lower()]), False, raw
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{2}|\d{4})", raw)
    if m:
        y = int(m.group(3))
        y += 2000 if y < 100 else 0
        try:
            return date(y, int(m.group(1)), int(m.group(2))).isoformat(), True, raw
        except ValueError:
            return None, False, raw
    if re.fullmatch(r"\d{4}", raw) and 1950 <= int(raw) <= 2100:
        return raw + "-01-01", False, raw
    return None, False, raw


def pretty_dept(name):
    n = txt(name)
    if not n:
        return ""
    if n.upper() in ("IT", "IT DEPARTMENT", "IT DEPT", "INFORMATION TECHNOLOGY"):
        return IT_DEPT
    words = []
    for w in n.split(" "):
        words.append(w.upper() if w.upper() in ("RESA", "HR") else w.capitalize() if w.isalpha() else w)
    return " ".join(words)


def is_person(name):
    """'Rowell Tan' is a person; 'FO1', 'Engg', 'Linen', 'HK Coordinator', 'HK Supervisor / Linen' are stations or roles (kept as custodian text)."""
    toks = name.split()
    if len(toks) < 2 or re.search(r"[\d/]", name):
        return False
    return not any(len(t) >= 2 and t.isupper() for t in toks)


def mac(v):
    h = re.sub(r"[^0-9A-Fa-f]", "", txt(v))
    return ":".join(h[i:i + 2] for i in range(0, 12, 2)).upper() if len(h) == 12 else txt(v)


def classify(*parts, tag=""):
    t = " ".join(parts).lower()
    if any(w in t for w in ("laptop", "macbook", "mackbook", "probook", "latitude", "travelmate", "thinkpad", "ultrabook", "vaio", "nitro", "loq", "notebook")):
        return CAT["laptop"]
    if any(w in t for w in ("desktop", "optiplex", "veriton", "pro sff", "proone", "pavilion p6", "clone")):
        return CAT["desktop"]
    return CAT["laptop"] if "LT" in tag.upper() else CAT["desktop"]


BRAND_FIX = {"emachines": "eMachines", "hp": "HP", "mackbook air": "Apple", "macbook air": "Apple", "sony vaio": "Sony"}


def split_brand(brand_text, model_text):
    """'Acer - Laptop ' -> ('Acer', model); 'Mackbook Air' + 'A2337 EMC 3598' -> ('Apple', 'MacBook Air A2337 EMC 3598')."""
    b = re.sub(r"[-\s]*\b(laptop|desktop)\b[-\s]*", " ", txt(brand_text), flags=re.I).strip(" -")
    m = txt(model_text)
    low = b.lower()
    if low in ("mackbook air", "macbook air"):
        return "Apple", ("MacBook Air " + m).strip()
    if low == "sony vaio":
        return "Sony", ("Vaio " + m).strip()
    return BRAND_FIX.get(low, b), m


def nice_name(brand, model, fallback):
    brand, model = txt(brand), txt(model)
    if not model:
        return fallback[:200]
    if brand and model.lower().startswith(brand.lower()):
        return model[:200]
    return (" ".join(x for x in (brand, model) if x))[:200]


def new_rec(sheet, row, ref, **kw):
    r = {k: "" for k in FIELDS}
    r.update(sheet=sheet, row=row, ref=ref, notes=[])
    r.update(kw)
    return r


def note_dates(r, bought, issued):
    """Keep approximate dates visible, and flag an issuance that is earlier than the purchase."""
    parts = []
    for label, (iso, exact, raw) in (("Purchased", bought), ("Issued", issued)):
        if raw and not exact:
            parts.append("%s (as recorded): %s" % (label, raw))
    if bought[0] and issued[0] and issued[0] < bought[0] and (issued[1] or bought[1] or issued[0][:4] < bought[0][:4]):
        r["notes"].append("Issuance date (%s) is earlier than the purchase date (%s) - please check" % (issued[2], bought[2]))
    return parts


def email_note(r, email):
    e = txt(email).lower()
    if not e:
        return
    r["remarks"] = (r["remarks"] + "; " if r["remarks"] else "") + "E-mail: " + e
    if not e.endswith("@picassomakati.com"):
        r["notes"].append("E-mail '%s' does not end with @picassomakati.com - check for a typing error" % e)


def who(r, name):
    name = txt(name)
    if not name or name.upper() in ("N/A", "NA", "-"):
        return
    if is_person(name):
        r["person"] = name
        r["status"] = "Assigned"
    else:
        r["custodian"] = name
        r["status"] = "In Use"


# ---------------------------------------------------------------- the workbook
class Book:
    def __init__(self, raw):
        if not raw.startswith(b"PK"):
            raise MasterlistError("This does not look like a valid .xlsx file.")
        try:
            self.v = load_workbook(io.BytesIO(raw), data_only=True)
            self.f = load_workbook(io.BytesIO(raw), data_only=False)
        except Exception:
            raise MasterlistError("The Excel file could not be read. Re-save it as .xlsx and try again.")
        self.names = {n.upper(): n for n in self.v.sheetnames}

    def has(self, name):
        return name.upper() in self.names

    def rows(self, name, first_col_header, ncols=None):
        """(header_map, [(excel_row, [cell values])]) for the table whose header row has `first_col_header` in any column. Formulas without a cached
        value are evaluated when they are plain arithmetic."""
        n = self.names.get(name.upper())
        if not n:
            return {}, []
        wv, wf = self.v[n], self.f[n]
        head, hrow = {}, None
        for r in range(1, min(wv.max_row, 12) + 1):
            vals = [txt(wv.cell(r, c).value).lower() for c in range(1, wv.max_column + 1)]
            if first_col_header.lower() in vals:
                head = {re.sub(r"[^a-z0-9#]", "", v): i for i, v in enumerate(vals) if v}
                hrow = r
                break
        if hrow is None:
            return {}, []
        out = []
        for r in range(hrow + 1, wv.max_row + 1):
            row = []
            for c in range(1, (ncols or wv.max_column) + 1):
                v = wv.cell(r, c).value
                if v is None:
                    f = wf.cell(r, c).value
                    if isinstance(f, str) and f.startswith("="):
                        v = _arith(f)
                row.append(v)
            if any(x is not None and txt(x) != "" for x in row):
                out.append((r, row))
        return head, out


def col(head, row, *names):
    for n in names:
        i = head.get(re.sub(r"[^a-z0-9#]", "", n.lower()))
        if i is not None and i < len(row):
            return row[i]
    return None


# ---------------------------------------------------------------- one parser per sheet
def p_workstations(bk, out):
    head, rows = bk.rows("WORKSTATIONS", "Asset Tag")
    for rn, row in rows:
        tag = txt(col(head, row, "Asset Tag"))
        if not tag:
            continue
        brand, model = split_brand(col(head, row, "Brand"), col(head, row, "Model"))
        cat = classify(txt(col(head, row, "Brand")), txt(col(head, row, "Model")), tag=tag)
        bought, issued = when(col(head, row, "Date Purchased")), when(col(head, row, "Issuance Date"))
        r = new_rec("WORKSTATIONS", rn, "%s:%s" % (PREFIX, tag), property_no=tag, category=cat, brand=brand, model=model,
                    name=nice_name(brand, model, "%s %s" % (brand or "Computer", cat)), serial_no=txt(col(head, row, "Serial Number")),
                    department=pretty_dept(col(head, row, "Department")), acquisition_date=bought[0], assigned_date=issued[0] or "",
                    acquisition_cost=money(col(head, row, "Price")))
        who(r, col(head, row, "Assigned to"))
        host = txt(col(head, row, "Computer Name"))
        if host:
            r["description"] = "Computer name: " + host
        parts = note_dates(r, bought, issued)
        r["remarks"] = "; ".join(parts)
        email_note(r, col(head, row, "Email Addresses"))
        if model.lower().startswith("intel core"):
            r["cpu"] = model            # the masterlist records the processor in the model column for this clone
        if not r["serial_no"]:
            r["notes"].append("No serial number recorded")
        out.append(r)


def p_servers(bk, out):
    head, rows = bk.rows("SERVERS", "Asset Tag")
    for rn, row in rows:
        desc, brand, model = txt(col(head, row, "Description")), txt(col(head, row, "Brand")), txt(col(head, row, "Model"))
        tag = txt(col(head, row, "Asset Tag"))
        if not (tag or desc or model):
            continue
        # the three unlabelled columns of this sheet hold the computer name (B) and the software/hardware notes (G)
        vals = list(row)
        host = txt(vals[1]) if len(vals) > 1 else ""
        specs_txt = "; ".join(x.strip() for x in str(vals[6]).replace("\r", "").split("\n") if x.strip()) if len(vals) > 6 and vals[6] else ""
        bought = when(col(head, row, "Date Purchased"))
        r = new_rec("SERVERS", rn, "%s:%s" % (PREFIX, tag) if tag else "%s:SERVER:%s:%s" % (PREFIX, desc.lower(), model.lower()), property_no=tag, category=CAT["server"],
                    name=desc or nice_name(brand, model, "Server"), brand=brand, model=model, serial_no=txt(col(head, row, "Serial Number")),
                    department=IT_DEPT, acquisition_date=bought[0], acquisition_cost=money(col(head, row, "Price")), status="In Use")
        r["description"] = "; ".join(x for x in (("Computer name: " + host) if host else "", specs_txt) if x)
        if bought[2] and not bought[1]:
            r["remarks"] = "Purchased (as recorded): " + bought[2]
        low = (desc + " " + txt(col(head, row, "Status"))).lower()
        if low.startswith("old ") or " old " in low:
            r["status"] = "Available"
            r["remarks"] = (r["remarks"] + "; " if r["remarks"] else "") + "Marked 'Old' in the masterlist - confirm whether it is still in service, retired or for disposal"
            r["notes"].append("Marked 'Old' in the masterlist: imported as Available - confirm its real status")
        out.append(r)


def p_printers(bk, out):
    head, rows = bk.rows("PRINTER", "Asset Tag")
    for rn, row in rows:
        tag = txt(col(head, row, "Asset Tag"))
        if not tag:
            continue
        brand, model = txt(col(head, row, "Brand")).capitalize(), txt(col(head, row, "Model"))
        inst, issued = when(col(head, row, "Date Installed")), when(col(head, row, "Issuance Date"))
        r = new_rec("PRINTER", rn, "%s:%s" % (PREFIX, tag), property_no=tag, category=CAT["printer"], brand=brand, model=model,
                    name=("%s %s Printer" % (brand, model)).strip()[:200], serial_no=txt(col(head, row, "Serial Number")),
                    department=pretty_dept(col(head, row, "Department")), acquisition_cost=money(col(head, row, "Price")), status="In Use")
        parts = []
        if inst[2]:
            parts.append("Installed (as recorded): " + inst[2])
        if issued[2]:
            parts.append("Issued (as recorded): " + issued[2])
        r["remarks"] = "; ".join(parts)
        out.append(r)


def p_network(bk, out):
    head, rows = bk.rows("NETWORK EQUIPMENT", "QTY")
    seen = {}
    for rn, row in rows:
        try:
            qty = int(float(col(head, row, "QTY")))
        except (TypeError, ValueError):
            continue
        desc = txt(col(head, row, "Description")).replace("Swirtch", "Switch")
        brand, model = txt(col(head, row, "Unit-Brand/Generic/Clone")), txt(col(head, row, "Model"))
        single = re.sub(r"\bPoints\b", "Point", re.sub(r"\bSwitches\b", "Switch", desc))
        stat = txt(col(head, row, "Status"))
        cost = money(col(head, row, "Amount of Issued Equipment"))
        bought, issued = when(col(head, row, "Date Purchased")), when(col(head, row, "Issuance Date"))
        base = "%s:NET:%s|%s|%s|%s" % (PREFIX, desc.lower(), brand.lower(), model.lower(), bought[2])
        seen[base] = seen.get(base, 0)
        for i in range(qty):
            seen[base] += 1
            r = new_rec("NETWORK EQUIPMENT", rn, "%s#%d" % (base, seen[base]), category=CAT["network"], brand=brand, model=model,
                        name=("%s %s" % (single, model)).strip()[:200], department=IT_DEPT, acquisition_date=bought[0], acquisition_cost=cost,
                        assigned_date=issued[0] or "", status="Available" if stat.lower() == "spare" else "In Use")
            if stat and stat.lower() not in ("working", "spare"):
                r["remarks"] = "Status in masterlist: " + stat
            if qty > 1 and cost is not None:
                r["notes"].append("Line has %d units; the amount is taken as the cost of EACH unit (same column as the single-unit lines) - check" % qty)
            out.append(r)


def _room_floor(room):
    m = re.match(r"\d+", room)
    return str(int(m.group()) // 100) if m and len(m.group()) >= 3 else ""


def p_onu(bk, out):
    head, rows = bk.rows("MODEM", "Asset Tag")
    macs = {}                                   # fall back on the MAC addresses of the "ONU|MODEM" overview sheet
    n = bk.names.get("ONU|MODEM")
    if n:
        ws = bk.v[n]
        for r in range(1, ws.max_row + 1):
            for c in (1, 5, 9, 13):
                room, sn, m_ = ws.cell(r, c + 1).value, ws.cell(r, c + 2).value, ws.cell(r, c + 3).value
                if room is not None and m_:
                    macs[txt(room)] = mac(m_)
    for rn, row in rows:
        tag = txt(col(head, row, "Asset Tag"))
        if not tag.upper().startswith("PBSR"):
            continue
        room = txt(col(head, row, "RM NO"))
        m_ = mac(col(head, row, "MAC ADDRESS")) if col(head, row, "MAC ADDRESS") else macs.get(room, "")
        insp = when(col(head, row, "Date Inspected"))
        model = txt(col(head, row, "MODEL"))
        r = new_rec("MODEM", rn, "%s:%s" % (PREFIX, tag), property_no=tag, category=CAT["onu"], model=model, name=("ONU / Modem %s" % model).strip(),
                    serial_no=txt(col(head, row, "SERIAL NUMBER")), department=IT_DEPT, status="In Use", room=room,
                    description=("MAC address: " + m_) if m_ else "")
        if insp[0]:
            r["remarks"] = "Date inspected: " + insp[2]
        if not r["serial_no"]:
            r["notes"].append("No serial number recorded")
        out.append(r)


def p_digibox(bk, out):
    n = bk.names.get("DIGIBOX")
    if not n:
        return
    ws = bk.v[n]
    hdr = next((r for r in range(1, 8) if txt(ws.cell(r, 1).value).lower() == "floor"), None)
    if hdr is None:
        return
    seq = {}
    for r in range(hdr + 1, ws.max_row + 1):
        for c in (1, 5, 9, 13):
            floor, room, sn = txt(ws.cell(r, c).value), txt(ws.cell(r, c + 1).value), txt(ws.cell(r, c + 2).value)
            if not (floor or room or sn):
                continue
            fl = floor[:-1] if re.fullmatch(r"\d+F", floor, re.I) else floor
            key = "%s:DIGI:%s" % (PREFIX, sn or room.lower())
            seq[key] = seq.get(key, 0) + 1
            rec = new_rec("Digibox", r, key if seq[key] == 1 else "%s#%d" % (key, seq[key]), category=CAT["digibox"], name="Digibox (Vision Box)", serial_no=sn,
                          department=IT_DEPT, status="In Use", room=room, description="Floor %s, room %s" % (floor or "-", room or "-"))
            rec["floor"] = fl
            if not sn:
                rec["notes"].append("Room %s is listed without a serial number" % room)
            out.append(rec)


def p_cctv(bk, out):
    n = bk.names.get("CCTV")
    if not n:
        return
    ws = bk.v[n]
    items, areas = {}, []
    in_areas = False
    for r in range(1, ws.max_row + 1):
        a = txt(ws.cell(r, 1).value)
        if not a:
            continue
        if a.upper() == "AREA":
            in_areas = True
            continue
        if not in_areas:
            if a.lower() == "item" or a.upper() == "CCTV":
                continue
            items[a] = dict(model=txt(ws.cell(r, 2).value), status=txt(ws.cell(r, 3).value), total=ws.cell(r, 6).value, bought=when(ws.cell(r, 7).value), row=r)
        elif a.upper().startswith("TOTAL"):
            break
        else:
            areas.append((a, int(ws.cell(r, 2).value or 0), int(ws.cell(r, 3).value or 0), r))
    for item, it in items.items():
        try:
            total = int(it["total"])
        except (TypeError, ValueError):
            continue
        low = item.lower()
        place = []                                       # the area of each unit, where the area table gives it
        if "dome" in low:
            for a, dome, _b, _r in areas:
                place += [a] * dome
        elif "bullet" in low:
            for a, _d, bullet, _r in areas:
                place += [a] * bullet
        for i in range(total):
            area = place[i] if i < len(place) else ""
            r = new_rec("CCTV", it["row"], "%s:CCTV:%s:%d" % (PREFIX, item.lower(), i + 1), category=CAT["cctv"], model=it["model"], name=("%s %s" % (item, it["model"])).strip(),
                        department=IT_DEPT, acquisition_date=it["bought"][0], status="In Use" if (area or not place) else "Available")
            if area:
                r["current_location"] = "CCTV area: " + area.capitalize()
            elif place:
                r["remarks"] = "Counted in the CCTV total but not allocated to an area in the masterlist (spare)"
            if it["status"] and it["status"].lower() != "working":
                r["remarks"] = (r["remarks"] + "; " if r["remarks"] else "") + "Status in masterlist: " + it["status"]
            out.append(r)


def p_sheet1(bk, out):
    head, rows = bk.rows("Sheet1", "Property Name")
    dept, seq = "", {}
    for rn, row in rows:
        d_ = txt(col(head, row, "Department"))
        dept = pretty_dept(d_) or dept                     # the department is written once per group
        name = txt(col(head, row, "Assigned to"))
        brand_raw, model_raw = col(head, row, "Unit-Brand/Generic/Clone"), col(head, row, "Model")
        email = col(head, row, "Email Addresses")
        bought, issued = when(col(head, row, "Date Purchased")), when(col(head, row, "Issuance Date"))
        if txt(brand_raw):
            brand, model = split_brand(brand_raw, model_raw)
            cat = classify(txt(brand_raw), txt(model_raw))
            sn = txt(col(head, row, "SERIAL NUMber"))
            key = "%s:S1:%s" % (PREFIX, sn.lower() if sn else "%s|%s|%s" % (name.lower(), brand.lower(), model.lower()))
            seq[key] = seq.get(key, 0) + 1
            r = new_rec("Sheet1", rn, key if seq[key] == 1 else "%s#%d" % (key, seq[key]), category=cat, brand=brand, model=model,
                        name=nice_name(brand, model, "%s %s" % (brand or "Computer", cat)), serial_no=sn, department=dept, acquisition_date=bought[0],
                        assigned_date=issued[0] or "", acquisition_cost=money(col(head, row, "Amount of Issued Equipment")))
            who(r, name)
            parts = note_dates(r, bought, issued)
            r["remarks"] = "; ".join(parts + ["Listed on the legacy hardware sheet only - verify it is still in service"])
            email_note(r, email)
            out.append(r)
        phone = txt(col(head, row, "Cellphone Issued"))
        if phone and phone.upper() not in ("N/A", "NA"):
            number = txt(col(head, row, "Contact No (Company Provided)"))
            key = "%s:PH:%s|%s" % (PREFIX, name.lower(), phone.lower())
            seq[key] = seq.get(key, 0) + 1
            r = new_rec("Sheet1 phones", rn, key if seq[key] == 1 else "%s#%d" % (key, seq[key]), category=CAT["phone"], name=phone[:200], department=dept,
                        description=("Company contact no.: " + number) if number and number.upper() != "N/A" else "")
            who(r, name)
            if re.search(r"\b(with|and)\b", phone, re.I):
                r["notes"].append("Several devices are written in one cell; recorded as one item - split it if each device needs its own record")
            out.append(r)


def parse(raw, filename=""):
    if len(raw) > MAX_BYTES:
        raise MasterlistError("The file is larger than %d MB." % (MAX_BYTES // 1048576))
    if not (filename or "").lower().endswith(".xlsx"):
        raise MasterlistError("Upload the masterlist as an .xlsx file.")
    bk = Book(raw)
    if not (bk.has("WORKSTATIONS") or bk.has("SERVERS") or bk.has("MODEM")):
        raise MasterlistError("This does not look like the PBSR masterlist: none of the sheets WORKSTATIONS, SERVERS or MODEM was found.")
    out = []
    for fn in (p_workstations, p_servers, p_printers, p_network, p_onu, p_digibox, p_cctv, p_sheet1):
        fn(bk, out)
    out.sort(key=lambda r: ORDER.index(r["sheet"]))      # stable: keeps the sheet's own order
    if not out:
        raise MasterlistError("No equipment rows were found in the workbook.")
    return out


# ---------------------------------------------------------------- plan: what is new, what is already there, what needs a note
def plan(d, recs):
    """-> list of (rec, status 'Valid'|'Skipped', reasons[]). rec['notes'] is extended with adjustments. Used at preview and again at confirm."""
    db_refs = {r[0] for r in d.all("SELECT source_ref FROM assets WHERE source_ref IS NOT NULL")}
    db_props = {r[0].lower() for r in d.all("SELECT property_no FROM assets UNION SELECT asset_id FROM assets")}
    db_serials = {r[0].lower(): r[1] for r in d.all("SELECT serial_no, asset_id FROM assets WHERE serial_no IS NOT NULL AND serial_no<>'' AND archived=0")}
    seen_prop, seen_serial, seen_ref, out = {}, {}, set(), []
    for rec in recs:
        rec = dict(rec, notes=[n for n in rec.get("notes", []) if not n.startswith("\u2192")])
        why = []
        if rec["ref"] in db_refs:
            out.append((rec, "Skipped", ["Already in the system (loaded from this masterlist before)"]))
            continue
        base, n = rec["ref"], 1
        while rec["ref"] in seen_ref:            # two entries with the same tag/serial key in one file: keep both, keys stay unique
            n += 1
            rec["ref"] = "%s#%d" % (base, n)
        seen_ref.add(rec["ref"])
        if rec["ref"] in db_refs:
            out.append((rec, "Skipped", ["Already in the system (loaded from this masterlist before)"]))
            continue
        prop = rec["property_no"]
        if prop:
            if prop.lower() in db_props:
                out.append((rec, "Skipped", ["Property number %s already exists in the system" % prop]))
                continue
            if prop.lower() in seen_prop:
                first = seen_prop[prop.lower()]
                rec["notes"].append("\u2192 Tag %s is also used by %s (row %s); this item gets a system number instead - give it its own tag" % (prop, first["name"], first["row"]))
                rec["remarks"] = (rec["remarks"] + "; " if rec["remarks"] else "") + "Masterlist tag %s was already used by another item" % prop
                rec["property_no"] = ""
            else:
                seen_prop[prop.lower()] = rec
        sn = rec["serial_no"].lower()
        if sn:
            if sn in db_serials:
                out.append((rec, "Skipped", ["Serial number is already registered as %s" % db_serials[sn]]))
                continue
            if sn in seen_serial:
                first = seen_serial[sn]
                if first["sheet"] != rec["sheet"]:
                    out.append((rec, "Skipped", ["Same serial number as %s on the %s sheet (row %s) - that entry is used" % (first["property_no"] or first["name"], first["sheet"], first["row"])]))
                    continue
                rec["notes"].append("\u2192 Serial %s is repeated (also row %s); recorded without a serial number on this item" % (rec["serial_no"], first["row"]))
                rec["remarks"] = (rec["remarks"] + "; " if rec["remarks"] else "") + "Serial number in the masterlist (duplicate, not unique): " + rec["serial_no"]
                rec["serial_no"] = ""
            else:
                seen_serial[sn] = rec
        out.append((rec, "Valid", why))
    return out


# ---------------------------------------------------------------- staging
def stage(d, filename, raw, user):
    recs = parse(raw, filename)
    res = plan(d, recs)
    with d.tx():
        no = next_doc_no(d, "import_batches", "batch_no", "IMP")
        bid = d.run("INSERT INTO import_batches(batch_no,filename,file_type,uploaded_by,uploaded_at,total_rows,kind) VALUES(?,?,?,?,?,?,?)",
                    (no, filename[:200], "xlsx", user, now(), len(res), KIND)).lastrowid
        for i, (rec, st, why) in enumerate(res, 1):
            d.run("INSERT INTO import_rows(batch_id,row_no,data,errors,status) VALUES(?,?,?,?,?)", (bid, i, json.dumps(rec), json.dumps(why), st))
        n_new = sum(1 for r in res if r[1] == "Valid")
        audit("Masterlist staged", "Import", no, "%s: %d records, %d new, %d already present or duplicate" % (filename, len(res), n_new, len(res) - n_new), user=user, db=d)
    return bid


def batch_rows(d, bid):
    return [(r, json.loads(r["data"]), json.loads(r["errors"] or "[]")) for r in d.all("SELECT * FROM import_rows WHERE batch_id=? ORDER BY row_no", (bid,))]


def sheet_summary(rows):
    """{sheet: dict(total, new, skipped, noted)} from batch_rows()."""
    s = {k: dict(total=0, new=0, skipped=0, noted=0) for k in ORDER}
    for r, rec, why in rows:
        x = s.setdefault(rec["sheet"], dict(total=0, new=0, skipped=0, noted=0))
        x["total"] += 1
        if r["status"] in ("Valid", "Imported"):
            x["new"] += 1
            x["noted"] += 1 if rec.get("notes") else 0
        else:
            x["skipped"] += 1
    return {k: v for k, v in s.items() if v["total"]}


# ---------------------------------------------------------------- confirm
class Lookups:
    """Departments, categories, employees and rooms created on first use (each creation is counted for the audit line)."""
    def __init__(self, d, user):
        self.d, self.user, self.created = d, user, {"departments": [], "categories": [], "employees": 0, "rooms": 0}
        self.dept = {r["name"].strip().lower(): r["id"] for r in d.all("SELECT id,name FROM departments")}
        self.cat = {r["name"].strip().lower(): r["id"] for r in d.all("SELECT id,name FROM categories")}
        self.emp = {r["full_name"].strip().lower(): r["id"] for r in d.all("SELECT id,full_name FROM employees")}
        self.rooms = {}
        for r in d.all("SELECT id,room_no FROM rooms WHERE active=1"):
            self.rooms.setdefault(r["room_no"].strip().lower(), []).append(r["id"])

    def department(self, name):
        if not name:
            return None
        k = name.lower()
        if k not in self.dept:
            self.dept[k] = self.d.run("INSERT INTO departments(name,active) VALUES(?,1)", (name,)).lastrowid
            self.created["departments"].append(name)
        return self.dept[k]

    def category(self, name):
        k = name.lower()
        if k not in self.cat:
            self.cat[k] = self.d.run("INSERT INTO categories(name,active) VALUES(?,1)", (name,)).lastrowid
            self.created["categories"].append(name)
        else:
            self.d.run("UPDATE categories SET active=1 WHERE id=? AND active=0", (self.cat[k],))
        return self.cat[k]

    def employee(self, name, dept_id):
        k = name.lower()
        if k not in self.emp:
            self.emp[k] = self.d.run("INSERT INTO employees(full_name,department_id,active) VALUES(?,?,1)", (name, dept_id)).lastrowid
            self.created["employees"] += 1
        return self.emp[k]

    def room(self, room_no, floor):
        k = room_no.lower()
        ids = self.rooms.get(k, [])
        if len(ids) == 1:
            return ids[0]
        if len(ids) > 1:
            return None                       # the number exists in several buildings: do not guess
        rid = self.d.run("INSERT INTO rooms(room_no,floor,active,created_at,created_by) VALUES(?,?,1,?,?)", (room_no, floor or "?", now(), self.user)).lastrowid
        self.rooms[k] = [rid]
        self.created["rooms"] += 1
        return rid


def confirm(d, bid, user, sheets=None):
    """Insert every new record of the chosen sheets in ONE transaction. Returns (imported, skipped)."""
    from . import rooms as rsvc
    b = d.one("SELECT * FROM import_batches WHERE id=? AND kind=?", (bid, KIND))
    if not b or b["status"] != "Staged":
        raise MasterlistError("This import was already processed or cancelled.")
    rows = batch_rows(d, bid)
    chosen = set(sheets) if sheets is not None else {rec["sheet"] for _r, rec, _w in rows}
    if not chosen:
        raise MasterlistError("Tick at least one sheet to import.")
    # re-check against the database as it is NOW (something may have been added since the preview)
    todo = [(r, rec) for r, rec, _w in rows if r["status"] == "Valid" and rec["sheet"] in chosen]
    planned = plan(d, [rec for _r, rec in todo])
    imported = 0
    with d.tx():
        L = Lookups(d, user)
        for (r, _old), (rec, st, why) in zip(todo, planned):
            if st != "Valid":
                d.run("UPDATE import_rows SET status='Skipped', errors=? WHERE id=?", (json.dumps(why), r["id"]))
                continue
            dept = L.department(rec["department"])
            cat = L.category(rec["category"])
            emp = L.employee(rec["person"], dept) if rec["person"] else None
            if emp and not dept:
                dept = d.val("SELECT department_id FROM employees WHERE id=?", (emp,))
            aid = next_asset_id(d)
            specs = spx.for_category(d, cat, {k: rec[k] or None for k in spx.KEYS})
            remarks = "; ".join(x for x in (rec["remarks"], "Loaded from the PBSR masterlist (%s, row %s)" % (rec["sheet"], rec["row"])) if x)
            cur = d.run("""INSERT INTO assets(asset_id,property_no,name,description,category_id,brand,model,serial_no,acquisition_date,purchase_date,acquisition_cost,
                           employee_id,custodian,department_id,assigned_date,current_location,condition,status,remarks,created_at,created_by,updated_at,updated_by,
                           os_version,cpu,ram,rom,rom_type,source_ref)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (aid, rec["property_no"] or aid, rec["name"] or "Unnamed equipment", rec["description"] or None, cat, rec["brand"] or None, rec["model"] or None,
                         rec["serial_no"] or None, rec["acquisition_date"] or None, rec["acquisition_date"] or None, rec["acquisition_cost"], emp, rec["custodian"] or None,
                         dept, rec["assigned_date"] or None, rec["current_location"] or None, "Good", rec["status"] or "Available", remarks, now(), user, now(), user,
                         specs["os_version"], specs["cpu"], specs["ram"], specs["rom"], specs["rom_type"], rec["ref"]))
            rid = cur.lastrowid
            if emp or dept:
                d.run("INSERT INTO assignments(asset_id,action,new_employee_id,department_id,assigned_date,assigned_by,remarks,created_at) VALUES(?,?,?,?,?,?,?,?)",
                      (rid, "Initial assignment", emp, dept, rec["assigned_date"] or today(), user, "Masterlist import " + b["batch_no"], now()))
            if rec["room"]:
                room_id = L.room(rec["room"], rec.get("floor") or _room_floor(rec["room"]))
                if room_id:
                    rsvc.move_asset(d, d.one("SELECT * FROM assets WHERE id=?", (rid,)), room_id, None, None, "Installation", "Masterlist import " + b["batch_no"],
                                    rec["assigned_date"] or None, user={"username": user, "department_id": None})
                else:
                    d.run("UPDATE assets SET current_location=? WHERE id=?", ("Room " + rec["room"], rid))
            d.run("UPDATE import_rows SET status='Imported', asset_id=?, errors='[]' WHERE id=?", (aid, r["id"]))
            imported += 1
        # sheets that were not ticked, and rows that were already skipped
        d.run("UPDATE import_rows SET status='Skipped', errors=? WHERE batch_id=? AND status='Valid'", (json.dumps(["Sheet not selected for this import"]), bid))
        skipped = len(rows) - imported
        c = L.created
        summary = "%d imported, %d skipped of %d records" % (imported, skipped, len(rows))
        d.run("UPDATE import_batches SET status='Confirmed', imported_rows=?, rejected_rows=?, confirmed_at=?, confirmed_by=?, summary=? WHERE id=?",
              (imported, skipped, now(), user, summary, bid))
        audit("Masterlist import completed", "Import", b["batch_no"],
              "%s (%s); created %d department(s) %s, %d category(ies) %s, %d employee(s), %d room(s)" % (
                  summary, b["filename"], len(c["departments"]), c["departments"], len(c["categories"]), c["categories"], c["employees"], c["rooms"]), user=user, db=d)
    return imported, skipped


def will_create(d, rows):
    """What the import will add besides the equipment itself (departments, categories, employees, rooms that do not exist yet)."""
    L = Lookups(d, "")
    depts, cats, emps, rooms = set(), set(), set(), set()
    for r, rec, _w in rows:
        if r["status"] != "Valid":
            continue
        if rec["department"] and rec["department"].lower() not in L.dept:
            depts.add(rec["department"])
        if rec["category"].lower() not in L.cat:
            cats.add(rec["category"])
        if rec["person"] and rec["person"].lower() not in L.emp:
            emps.add(rec["person"].lower())
        if rec["room"] and rec["room"].lower() not in L.rooms:
            rooms.add(rec["room"].lower())
    return dict(departments=sorted(depts), categories=sorted(cats), employees=len(emps), rooms=len(rooms))
