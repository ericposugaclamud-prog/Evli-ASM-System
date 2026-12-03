"""Purchasing: every piece of equipment enters the system through a purchase record.

A purchase has one or more lines (item, quantity, unit cost ...). Saving a purchase creates ONE asset per unit, each with an
automatically generated, never-reused inventory number (the Asset ID, e.g. EVLI-2026-000123, which is also what the QR tag
carries). Purchases can be typed in one by one or bulk-imported from Excel/CSV (preview -> confirm, all in one transaction).
"""
import csv
import io
import json
import re
from collections import OrderedDict
from datetime import date, datetime

from openpyxl import Workbook, load_workbook
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

from ..db import audit, get_setting, next_asset_id, next_doc_no, now, today

MAX_QTY_PER_LINE = 1000
MAX_UNITS = 5000           # per purchase / per import file
MAX_ROWS = 5000
MAX_BYTES = 8 * 1024 * 1024

# key, header, required, hint
COLUMNS = [
    ("po_no", "PO Number", False, "Purchase order number. Rows with the same PO no., invoice no., supplier and date form ONE purchase"),
    ("invoice_no", "Invoice / DR Number", False, "Supplier invoice or delivery receipt number"),
    ("supplier", "Supplier", True, "Required"),
    ("purchase_date", "Purchase Date", True, "Required. YYYY-MM-DD, not in the future"),
    ("item_name", "Item Name", True, "Required. This becomes the asset name"),
    ("category", "Category", True, "Required. Must match an existing category"),
    ("brand", "Brand", False, ""),
    ("model", "Model", False, ""),
    ("quantity", "Quantity", True, "Required. Whole number 1-%d. One asset with its own inventory number is created per unit" % MAX_QTY_PER_LINE),
    ("unit_cost", "Unit Cost", True, "Required. Number, no currency sign (0 is allowed for free items)"),
    ("serials", "Serial Numbers", False, "Optional. If given, exactly one per unit, separated by ; or a new line"),
    ("warranty_expiry", "Warranty Expiry", False, "YYYY-MM-DD"),
    ("department", "Department", False, "The department whose inventory receives the items. Purchasing Officers: leave empty (your own department is used) or type it exactly"),
    ("description", "Description", False, ""),
    ("remarks", "Remarks", False, ""),
]
KEYS = [c[0] for c in COLUMNS]
HEADER_TO_KEY = {re.sub(r"[^a-z]", "", h.lower()): k for k, h, _r, _t in COLUMNS}
HEADER_TO_KEY.update({"ponumber": "po_no", "pono": "po_no", "po": "po_no", "invoice": "invoice_no", "invoiceno": "invoice_no", "drnumber": "invoice_no",
                      "invoicedrnumber": "invoice_no", "vendor": "supplier", "date": "purchase_date", "item": "item_name", "itemname": "item_name",
                      "assetname": "item_name", "name": "item_name", "qty": "quantity", "cost": "unit_cost", "unitprice": "unit_cost", "price": "unit_cost",
                      "serialnumber": "serials", "serialnumbers": "serials", "serialno": "serials", "serial": "serials", "warranty": "warranty_expiry"})


class PurchaseError(ValueError):
    pass


def split_serials(text):
    return [s.strip() for s in re.split(r"[;\n\r]+", text or "") if s.strip()]


# ------------------------------------------------------------------ lookups and validation
def lookups(d, fixed=None):
    """fixed = (department id, name) for a Purchasing Officer: everything is bought for that one department."""
    low = lambda rows, col: {str(r[col]).strip().lower(): r["id"] for r in rows}
    return dict(fixed_dept=fixed, cat=low(d.all("SELECT id,name FROM categories WHERE active=1"), "name"),
                dept=low(d.all("SELECT id,name FROM departments WHERE active=1"), "name"),
                serials={r[0].lower(): r[1] for r in d.all("SELECT serial_no, asset_id FROM assets WHERE serial_no IS NOT NULL AND serial_no<>'' AND archived=0")})


def _num(v, label, errs, integer=False, lo=0, hi=None):
    s = str(v if v is not None else "").strip().replace(",", "")
    if s == "":
        errs.append("%s is missing" % label)
        return None
    try:
        x = float(s)
    except ValueError:
        errs.append("%s '%s' is not a number" % (label, v))
        return None
    if x != x or x in (float("inf"), float("-inf")):          # 'nan' / 'inf' / '1e999' parse as numbers but are not amounts
        errs.append("%s '%s' is not a number" % (label, v))
        return None
    if integer:
        if x != int(x):
            errs.append("%s must be a whole number" % label)
            return None
        x = int(x)
    if x < lo:
        errs.append("%s cannot be less than %s" % (label, lo))
        return None
    if hi is not None and x > hi:
        errs.append("%s cannot be more than %s" % (label, hi))
        return None
    return x


def _date(v, label, errs, required=False, not_future=False):
    s = (v or "").strip()
    if not s:
        if required:
            errs.append("%s is missing" % label)
        return None
    try:
        dt = datetime.strptime(s, "%Y-%m-%d")
    except ValueError:
        errs.append("%s '%s' is not a valid YYYY-MM-DD date" % (label, s))
        return None
    if not_future and dt.date() > date.today():
        errs.append("%s cannot be in the future" % label)
        return None
    return s


def check_record(L, rec, seen_serials=None, own_row=None):
    """Validate one purchase line (all values are strings). Returns (errors, clean) where clean holds the parsed values."""
    e = []
    c = {}
    c["supplier"] = (rec.get("supplier") or "").strip()
    if not c["supplier"]:
        e.append("Supplier is missing")
    elif len(c["supplier"]) > 200:
        e.append("Supplier is longer than 200 characters")
    c["purchase_date"] = _date(rec.get("purchase_date"), "Purchase Date", e, required=True, not_future=True)
    c["po_no"] = (rec.get("po_no") or "").strip()[:60] or None
    c["invoice_no"] = (rec.get("invoice_no") or "").strip()[:60] or None
    c["item_name"] = (rec.get("item_name") or "").strip()
    if not c["item_name"]:
        e.append("Item Name is missing")
    elif len(c["item_name"]) > 200:
        e.append("Item Name is longer than 200 characters")
    cat = (rec.get("category") or "").strip()
    c["category_id"] = None
    if not cat:
        e.append("Category is missing")
    elif cat.lower() not in L["cat"]:
        e.append("Category '%s' does not exist" % cat)
    else:
        c["category_id"] = L["cat"][cat.lower()]
    dep = (rec.get("department") or "").strip()
    c["department_id"] = None
    fx = L.get("fixed_dept")
    if fx:
        if dep and dep.lower() != fx[1].lower():
            e.append("You can only record purchases for your own department (%s), not '%s'" % (fx[1], dep))
        else:
            c["department_id"] = fx[0]
    elif not dep:
        e.append("Department is missing")
    elif dep.lower() not in L["dept"]:
        e.append("Department '%s' does not exist" % dep)
    else:
        c["department_id"] = L["dept"][dep.lower()]
    c["quantity"] = _num(rec.get("quantity"), "Quantity", e, integer=True, lo=1, hi=MAX_QTY_PER_LINE)
    c["unit_cost"] = _num(rec.get("unit_cost"), "Unit Cost", e, lo=0)
    c["warranty_expiry"] = _date(rec.get("warranty_expiry"), "Warranty Expiry", e)
    for k, n in (("brand", 200), ("model", 200), ("description", 2000), ("remarks", 1000)):
        c[k] = (rec.get(k) or "").strip()[:n] or None
    sers = split_serials(rec.get("serials"))
    c["serial_list"] = sers
    if sers:
        if c["quantity"] and len(sers) != c["quantity"]:
            e.append("%d serial number(s) given for quantity %d - give exactly one per unit or leave empty" % (len(sers), c["quantity"]))
        low = [s.lower() for s in sers]
        if len(set(low)) != len(low):
            e.append("The same serial number appears more than once in this line")
        for s in sers:
            sl = s.lower()
            if sl in L["serials"]:
                e.append("Duplicate serial number '%s': already used by %s" % (s, L["serials"][sl]))
            elif seen_serials is not None and sl in seen_serials and seen_serials[sl] != own_row:
                e.append("Duplicate serial number '%s': also on row %s of this file" % (s, seen_serials[sl]))
        if seen_serials is not None:
            for s in sers:
                seen_serials.setdefault(s.lower(), own_row)
    return e, c


# ------------------------------------------------------------------ creating a purchase
def create_purchase(d, header, lines, user, source="Manual", batch_id=None):
    """Insert the purchase, its lines and one asset per unit. MUST be called inside `with d.tx():`.
    header: supplier, purchase_date, po_no, invoice_no, remarks.  lines: dicts as returned by check_record (already validated).
    Returns (purchase_id, purchase_no, [asset_id, ...])."""
    units = sum(l["quantity"] for l in lines)
    if not lines:
        raise PurchaseError("Add at least one item.")
    if units > MAX_UNITS:
        raise PurchaseError("A purchase can create at most %d assets at once (this one would create %d)." % (MAX_UNITS, units))
    total = round(sum(l["quantity"] * l["unit_cost"] for l in lines), 2)
    dept = header.get("department_id")
    if not dept or not d.val("SELECT 1 FROM departments WHERE id=? AND active=1", (dept,)):
        raise PurchaseError("Choose the department that receives these items.")
    no = next_doc_no(d, "purchases", "purchase_no", get_setting("purchase_prefix", "PUR") or "PUR")
    pid = d.run("""INSERT INTO purchases(purchase_no,po_no,supplier,invoice_no,purchase_date,remarks,source,batch_id,line_count,unit_count,total_cost,created_by,created_at,department_id)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (no, header.get("po_no"), header["supplier"], header.get("invoice_no"), header["purchase_date"], header.get("remarks"), source, batch_id,
                 len(lines), units, total, user, now(), dept)).lastrowid
    made = []
    inv_ref = header.get("invoice_no") or header.get("po_no")
    for n, l in enumerate(lines, 1):
        lid = d.run("""INSERT INTO purchase_lines(purchase_id,line_no,item_name,description,category_id,brand,model,quantity,unit_cost,warranty_expiry,department_id,remarks)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (pid, n, l["item_name"], l.get("description"), l["category_id"], l.get("brand"), l.get("model"), l["quantity"], l["unit_cost"],
                     l.get("warranty_expiry"), dept, l.get("remarks"))).lastrowid
        sers = l.get("serial_list") or []
        for i in range(l["quantity"]):
            aid = next_asset_id(d)
            remark = "Purchase %s" % no + ((" - " + l["remarks"]) if l.get("remarks") else "")
            cur = d.run("""INSERT INTO assets(asset_id,property_no,name,description,category_id,brand,model,serial_no,acquisition_date,purchase_date,supplier,
                           purchase_cost,acquisition_cost,invoice_no,warranty_expiry,department_id,condition,status,remarks,purchase_id,purchase_line_id,
                           created_at,created_by,updated_at,updated_by)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (aid, aid, l["item_name"], l.get("description"), l["category_id"], l.get("brand"), l.get("model"), sers[i] if sers else None,
                         header["purchase_date"], header["purchase_date"], header["supplier"], l["unit_cost"], l["unit_cost"], inv_ref, l.get("warranty_expiry"),
                         dept, "New", "Available", remark, pid, lid, now(), user, now(), user))
            d.run("INSERT INTO assignments(asset_id,action,department_id,assigned_date,assigned_by,remarks,created_at) VALUES(?,?,?,?,?,?,?)",
                  (cur.lastrowid, "Initial assignment", dept, today(), user, "Purchase " + no, now()))
            made.append(aid)
    first, last = (made[0], made[-1]) if made else ("", "")
    audit("Purchase recorded", "Purchases", no, "%s for %s%s: %d line(s), %d asset(s) %s..%s, total %.2f (%s)" % (
        header["supplier"], d.val("SELECT name FROM departments WHERE id=?", (dept,)), (" PO " + header["po_no"]) if header.get("po_no") else "", len(lines), units, first, last, total, source), user=user, db=d)
    return pid, no, made


def parse_header(form, d=None, fixed=None, need_dept=True):
    """Header fields from a request form; raises PurchaseError with a readable message.
    fixed = (id, name) of a Purchasing Officer's own department; otherwise the form's department_id is used."""
    e = []
    h = {"supplier": (form.get("supplier") or "").strip()[:200], "po_no": (form.get("po_no") or "").strip()[:60] or None,
         "invoice_no": (form.get("invoice_no") or "").strip()[:60] or None, "remarks": (form.get("remarks") or "").strip()[:1000] or None}
    if not h["supplier"]:
        e.append("Supplier is missing")
    h["purchase_date"] = _date(form.get("purchase_date"), "Purchase date", e, required=True, not_future=True)
    if not need_dept:
        pass
    elif fixed:
        h["department_id"], h["department"] = fixed[0], fixed[1]
    else:
        row = d.one("SELECT id, name FROM departments WHERE id=? AND active=1", (form.get("department_id") or 0,)) if d is not None and str(form.get("department_id") or "").isdigit() else None
        if not row:
            e.append("Choose the department that receives these items")
        else:
            h["department_id"], h["department"] = row["id"], row["name"]
    if e:
        raise PurchaseError("; ".join(e))
    return h


def parse_form_lines(d, form, header):
    """Lines from the purchase form (parallel arrays). Blank rows are ignored. Returns (lines, errors)."""
    L = lookups(d)
    g = lambda k: form.getlist(k)
    names = g("item_name")
    lines, errors, seen = [], [], {}
    for i, name in enumerate(names):
        rec = {k: (g(k)[i] if i < len(g(k)) else "") for k in ("item_name", "category", "brand", "model", "quantity", "unit_cost", "serials", "warranty_expiry",
                                                                "description")}
        rec["department"] = header["department"]
        rec["remarks"] = g("line_remarks")[i] if i < len(g("line_remarks")) else ""      # (header 'remarks' has its own field)
        if not any((v or "").strip() for k, v in rec.items() if k not in ("quantity", "department")):
            continue          # an untouched blank row (quantity defaults to 1) is ignored
        rec.update(supplier="x", purchase_date=today())      # header fields are validated separately
        e, c = check_record(L, rec, seen_serials=seen, own_row="line %d" % (i + 1))
        e = [x for x in e if not x.startswith("Supplier") and not x.startswith("Purchase Date")]
        if e:
            errors.append("Line %d: %s" % (i + 1, "; ".join(e)))
        else:
            lines.append(c)
    return lines, errors


# ------------------------------------------------------------------ editing / voiding
def untouched_reason(d, pid):
    """None if every asset of the purchase is still in its original state (so the purchase may be voided), else why not."""
    ids = [r[0] for r in d.all("SELECT id FROM assets WHERE purchase_id=?", (pid,))]
    if not ids:
        return None
    q = ",".join("?" * len(ids))
    checks = (("transfers", "asset_id"), ("inspections", "asset_id"), ("maintenance", "asset_id"), ("disposals", "asset_id"), ("disposal_requests", "asset_id"),
              ("room_movements", "asset_id"), ("room_expected", "asset_id"), ("inv_items", "asset_id"))
    for t, c in checks:
        if d.val("SELECT 1 FROM %s WHERE %s IN (%s) LIMIT 1" % (t, c, q), ids):
            return "some of its equipment already has activity (%s). Archive or dispose of those assets through the normal workflow instead" % t.replace("_", " ")
    if d.val("SELECT 1 FROM assets WHERE id IN (%s) AND (employee_id IS NOT NULL OR room_id IS NOT NULL OR status<>'Available' OR archived=1) LIMIT 1" % q, ids):
        return "some of its equipment has been assigned, placed in a room, or changed status"
    if d.val("SELECT COUNT(*) FROM assignments WHERE asset_id IN (%s) AND action<>'Initial assignment'" % q, ids):
        return "some of its equipment has been assigned to someone"
    return None


def void_purchase(d, p, reason, user):
    """Inside d.tx(). Archives the purchase's untouched assets (kept for history) and marks the purchase voided."""
    why = untouched_reason(d, p["id"])
    if why:
        raise PurchaseError("This purchase cannot be voided: " + why + ".")
    if not reason:
        raise PurchaseError("Give a reason for voiding the purchase.")
    d.run("UPDATE assets SET archived=1, updated_at=?, updated_by=?, remarks=COALESCE(remarks,'') || ' [Purchase voided]' WHERE purchase_id=?", (now(), user, p["id"]))
    d.run("UPDATE purchases SET status='Voided', void_reason=?, voided_by=?, voided_at=?, updated_by=?, updated_at=? WHERE id=?", (reason, user, now(), user, now(), p["id"]))
    audit("Purchase voided", "Purchases", p["purchase_no"], reason, user=user, db=d)


def update_header(d, p, h, user):
    """Inside d.tx(). Saves the header and carries the change to its assets - but only where an asset still holds the old value."""
    ch = []
    for k in ("supplier", "po_no", "invoice_no", "purchase_date", "remarks"):
        if (p[k] or "") != (h.get(k) or ""):
            ch.append("%s: %r -> %r" % (k, p[k], h.get(k)))
    d.run("UPDATE purchases SET supplier=?, po_no=?, invoice_no=?, purchase_date=?, remarks=?, updated_by=?, updated_at=? WHERE id=?",
          (h["supplier"], h.get("po_no"), h.get("invoice_no"), h["purchase_date"], h.get("remarks"), user, now(), p["id"]))
    old_ref, new_ref = (p["invoice_no"] or p["po_no"]), (h.get("invoice_no") or h.get("po_no"))
    for col, old, new in (("supplier", p["supplier"], h["supplier"]), ("invoice_no", old_ref, new_ref), ("purchase_date", p["purchase_date"], h["purchase_date"]),
                          ("acquisition_date", p["purchase_date"], h["purchase_date"])):
        if (old or "") != (new or ""):
            d.run("UPDATE assets SET %s=?, updated_at=?, updated_by=? WHERE purchase_id=? AND COALESCE(%s,'')=?" % (col, col), (new, now(), user, p["id"], old or ""))
    audit("Purchase updated", "Purchases", p["purchase_no"], "; ".join(ch) or "No field changes", user=user, db=d)


def update_line(d, p, line, c, user):
    """Inside d.tx(). c = check_record() output. Quantity cannot change (void and re-enter instead). Asset fields follow only where still unchanged."""
    ch = []
    for k in ("item_name", "description", "category_id", "brand", "model", "unit_cost", "warranty_expiry", "department_id", "remarks"):
        if (line[k] if line[k] is not None else "") != (c[k] if c[k] is not None else ""):
            ch.append("%s: %r -> %r" % (k, line[k], c[k]))
    d.run("""UPDATE purchase_lines SET item_name=?,description=?,category_id=?,brand=?,model=?,unit_cost=?,warranty_expiry=?,remarks=? WHERE id=?""",
          (c["item_name"], c["description"], c["category_id"], c["brand"], c["model"], c["unit_cost"], c["warranty_expiry"], c["remarks"], line["id"]))
    pairs = (("name", line["item_name"], c["item_name"]), ("description", line["description"], c["description"]), ("category_id", line["category_id"], c["category_id"]),
             ("brand", line["brand"], c["brand"]), ("model", line["model"], c["model"]), ("purchase_cost", line["unit_cost"], c["unit_cost"]),
             ("acquisition_cost", line["unit_cost"], c["unit_cost"]), ("warranty_expiry", line["warranty_expiry"], c["warranty_expiry"]))
    for col, old, new in pairs:
        if (old if old is not None else "") != (new if new is not None else ""):
            d.run("UPDATE assets SET %s=?, updated_at=?, updated_by=? WHERE purchase_line_id=? AND COALESCE(%s,'')=?" % (col, col), (new, now(), user, line["id"], old if old is not None else ""))
    tot = d.val("SELECT COALESCE(SUM(quantity*unit_cost),0) FROM purchase_lines WHERE purchase_id=?", (p["id"],))
    d.run("UPDATE purchases SET total_cost=?, updated_by=?, updated_at=? WHERE id=?", (round(tot, 2), user, now(), p["id"]))
    audit("Purchase line updated", "Purchases", p["purchase_no"], "line %d: %s" % (line["line_no"], "; ".join(ch) or "No field changes"), user=user, db=d)


# ------------------------------------------------------------------ bulk import
def template_xlsx(d):
    L = lookups(d)
    wb = Workbook()
    ws = wb.active
    ws.title = "Purchases"
    ws.append([h for _k, h, _r, _t in COLUMNS])
    ws.append(["PO-2026-0123", "INV-88231", "ABC Supplier Inc. (EXAMPLE - delete this row)", "2026-11-02", "Dell Latitude 5440 laptop", "IT Equipment", "Dell",
               "Latitude 5440", 3, 45000, "SN-A1;SN-A2;SN-A3", "2029-11-02", "", "14-inch laptop", ""])
    ws.append(["PO-2026-0123", "INV-88231", "ABC Supplier Inc. (EXAMPLE - delete this row)", "2026-11-02", "Laptop bag (EXAMPLE - delete this row)", "IT Equipment", "", "", 3, 1200, "", "", "", "", ""])
    for i in range(1, len(COLUMNS) + 1):
        ws.column_dimensions[get_column_letter(i)].width = 24
        ws.cell(1, i).font = ws.cell(1, i).font.copy(bold=True)
    lists = wb.create_sheet("Lists")
    cols = [("Category", [r["name"] for r in d.all("SELECT name FROM categories WHERE active=1 ORDER BY name")]),
            ("Department", [r["name"] for r in d.all("SELECT name FROM departments WHERE active=1 ORDER BY name")])]
    target = {"Category": KEYS.index("category") + 1, "Department": KEYS.index("department") + 1}
    for ci, (h, vals) in enumerate(cols, 1):
        lists.cell(1, ci, h).font = lists.cell(1, ci).font.copy(bold=True)
        for ri, v in enumerate(vals, 2):
            lists.cell(ri, ci, v)
        lists.column_dimensions[get_column_letter(ci)].width = 34
        if vals:
            dv = DataValidation(type="list", formula1="=Lists!$%s$2:$%s$%d" % (get_column_letter(ci), get_column_letter(ci), len(vals) + 1), allow_blank=True)
            ws.add_data_validation(dv)
            col = get_column_letter(target[h])
            dv.add("%s2:%s%d" % (col, col, MAX_ROWS + 1))
    ins = wb.create_sheet("Instructions")
    for line in ["EVLI Asset Management System - purchase import template",
                 "1. Fill the 'Purchases' sheet: one row per item line. Delete the two example rows.",
                 "2. Rows with the same PO Number, Invoice Number, Supplier and Purchase Date are saved as ONE purchase.",
                 "3. Department is the department whose inventory receives the items (Purchasing Officers can leave it empty: their own department is used).",
                 "4. Quantity N creates N assets, each with its own automatically generated inventory number. You cannot type inventory numbers.",
                 "5. Serial Numbers are optional; if you give them, give exactly one per unit separated by ; (semicolon).",
                 "6. Supplier, Purchase Date, Item Name, Category, Quantity and Unit Cost are required. Category and Department must already exist (see 'Lists').",
                 "7. Dates use YYYY-MM-DD and cannot be in the future. Costs are plain numbers.",
                 "8. Upload the file in Purchases > Bulk import. You will see a preview with any errors before anything is saved."]:
        ins.append([line])
    ins.column_dimensions["A"].width = 130
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


def parse_file(filename, raw):
    if len(raw) > MAX_BYTES:
        raise PurchaseError("The file is larger than %d MB." % (MAX_BYTES // 1048576))
    ext = (filename or "").rsplit(".", 1)[-1].lower()
    if ext == "xlsx":
        if not raw.startswith(b"PK"):
            raise PurchaseError("This does not look like a valid .xlsx file.")
        try:
            wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        except Exception:
            raise PurchaseError("The Excel file could not be read. Re-save it as .xlsx and try again.")
        ws = wb["Purchases"] if "Purchases" in wb.sheetnames else wb.worksheets[0]
        it = ws.iter_rows(values_only=True)
        head = next(it, None)
        raw_rows = list(it)
    elif ext == "csv":
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("cp1252", errors="replace")
        rd = list(csv.reader(io.StringIO(text)))
        head, raw_rows = (rd[0] if rd else None), rd[1:]
    else:
        raise PurchaseError("Upload an .xlsx or .csv file.")
    if not head:
        raise PurchaseError("The file is empty.")
    keys = [HEADER_TO_KEY.get(re.sub(r"[^a-z]", "", str(h or "").lower())) for h in head]
    missing = [h for k, h, req, _t in COLUMNS if req and k not in keys]
    if missing:
        raise PurchaseError("The header row is missing required column(s): %s. Download the template to see the expected columns." % ", ".join(missing))
    rows = []
    for n, r in enumerate(raw_rows, start=2):
        rec = {}
        for k, v in zip(keys, r):
            if k:
                if isinstance(v, (datetime, date)):
                    v = v.strftime("%Y-%m-%d")
                elif isinstance(v, float) and v == int(v) and k in ("quantity",):
                    v = int(v)
                rec[k] = "" if v is None else str(v).strip()
        if any(rec.values()):
            rec = {k: rec.get(k, "") for k in KEYS}
            if "(EXAMPLE - delete this row)" in (rec["supplier"] + rec["item_name"]):
                continue
            rows.append((n, rec))
        if len(rows) > MAX_ROWS:
            raise PurchaseError("Too many rows (limit %d per import). Split the file." % MAX_ROWS)
    if not rows:
        raise PurchaseError("No data rows found below the header.")
    return rows


def _group_key(rec, fixed=None):
    dep = fixed[1] if fixed else (rec.get("department") or "")
    return tuple((rec.get(k) or "").strip().lower() for k in ("po_no", "invoice_no", "supplier", "purchase_date")) + (dep.strip().lower(),)


def validate_rows(d, rows, fixed=None):
    """rows: [(row_no, rec)] -> [(row_no, rec, errors)]. Also enforces the per-purchase unit cap."""
    L = lookups(d, fixed)
    seen, out, units = {}, [], {}
    for n, rec in rows:
        e, c = check_record(L, rec, seen_serials=seen, own_row=n)
        if c.get("quantity"):
            k = _group_key(rec, fixed)
            units[k] = units.get(k, 0) + c["quantity"]
            if units[k] > MAX_UNITS:
                e.append("This purchase would create more than %d assets" % MAX_UNITS)
        out.append((n, rec, e))
    return out


def stage(d, filename, raw, user, fixed=None):
    rows = parse_file(filename, raw)
    res = validate_rows(d, rows, fixed)
    ext = filename.rsplit(".", 1)[-1].lower()
    with d.tx():
        no = next_doc_no(d, "import_batches", "batch_no", "PIM")
        bid = d.run("INSERT INTO import_batches(batch_no,filename,file_type,uploaded_by,uploaded_at,total_rows,kind) VALUES(?,?,?,?,?,?,?)",
                    (no, filename[:200], ext, user, now(), len(res), "purchases")).lastrowid
        for n, rec, e in res:
            d.run("INSERT INTO import_rows(batch_id,row_no,data,errors,status) VALUES(?,?,?,?,?)", (bid, n, json.dumps(rec), json.dumps(e), "Error" if e else "Valid"))
        audit("Purchase import staged", "Import", no, "%s: %d rows, %d with errors" % (filename, len(res), sum(1 for r in res if r[2])), user=user, db=d)
    return bid


def revalidate_batch(d, bid, fixed=None):
    rows = d.all("SELECT * FROM import_rows WHERE batch_id=? AND status IN ('Valid','Error') ORDER BY row_no", (bid,))
    res = validate_rows(d, [(r["row_no"], json.loads(r["data"])) for r in rows], fixed)
    with d.tx():
        for (n, rec, e), r in zip(res, rows):
            d.run("UPDATE import_rows SET errors=?, status=? WHERE id=?", (json.dumps(e), "Error" if e else "Valid", r["id"]))


def confirm(d, bid, user, strict=False, fixed=None):
    """Create every purchase whose rows are all valid, in ONE transaction. A group with any bad row is rejected as a whole
    (a half-recorded purchase would be worse than none). strict=True imports nothing unless every row is valid."""
    b = d.one("SELECT * FROM import_batches WHERE id=? AND kind='purchases'", (bid,))
    if not b or b["status"] != "Staged":
        raise PurchaseError("This import was already processed or cancelled.")
    revalidate_batch(d, bid, fixed)
    if strict:
        n_bad = d.val("SELECT COUNT(*) FROM import_rows WHERE batch_id=? AND status='Error'", (bid,))
        if n_bad:
            raise PurchaseError("All-or-nothing import refused: %d row(s) still have errors. Correct or skip them first, or import only the valid purchases." % n_bad)
    L = lookups(d, fixed)
    rows = d.all("SELECT * FROM import_rows WHERE batch_id=? ORDER BY row_no", (bid,))
    groups = OrderedDict()
    for r in rows:
        rec = json.loads(r["data"])
        groups.setdefault(_group_key(rec, fixed), []).append((r, rec))
    purchases = assets = rejected = 0
    with d.tx():
        for key, items in groups.items():
            live = [(r, rec) for r, rec in items if r["status"] in ("Valid", "Error")]
            if not live:
                continue
            if any(r["status"] == "Error" for r, _ in live):     # keep purchases whole: a bad row rejects its group
                for r, _ in live:
                    note = json.loads(r["errors"] or "[]") if r["status"] == "Error" else ["Not imported because another row of the same purchase has an error"]
                    d.run("UPDATE import_rows SET status='Rejected', errors=? WHERE id=?", (json.dumps(note), r["id"]))
                    rejected += 1
                continue
            first = live[0][1]
            lines0 = check_record(L, first)[1]
            header = dict(department_id=lines0["department_id"], supplier=first["supplier"].strip(), purchase_date=first["purchase_date"].strip(), po_no=(first["po_no"] or None), invoice_no=(first["invoice_no"] or None),
                          remarks="Bulk import %s" % b["batch_no"])
            lines = []
            for r, rec in live:
                e, c = check_record(L, rec)
                lines.append(c)
            pid, pno, made = create_purchase(d, header, lines, user, source="Import", batch_id=bid)
            purchases += 1
            assets += len(made)
            for r, rec in live:
                d.run("UPDATE import_rows SET status='Imported', asset_id=? WHERE id=?", (pno, r["id"]))
        d.run("UPDATE import_rows SET status='Rejected' WHERE batch_id=? AND status='Error'", (bid,))
        rejected = d.val("SELECT COUNT(*) FROM import_rows WHERE batch_id=? AND status='Rejected'", (bid,))
        imported_rows = d.val("SELECT COUNT(*) FROM import_rows WHERE batch_id=? AND status='Imported'", (bid,))
        summary = "%d purchase(s), %d asset(s) created from %d row(s); %d row(s) rejected" % (purchases, assets, imported_rows, rejected)
        d.run("UPDATE import_batches SET status='Confirmed', imported_rows=?, rejected_rows=?, confirmed_at=?, confirmed_by=?, summary=? WHERE id=?",
              (imported_rows, rejected, now(), user, summary, bid))
        audit("Purchase import completed", "Import", b["batch_no"], "%s (%s)" % (summary, b["filename"]), user=user, db=d)
    return purchases, assets, rejected


def error_report_rows(d, bid):
    out = []
    for r in d.all("SELECT * FROM import_rows WHERE batch_id=? AND status IN ('Error','Rejected') ORDER BY row_no", (bid,)):
        x = json.loads(r["data"])
        out.append([r["row_no"], "; ".join(json.loads(r["errors"] or "[]")), x.get("supplier", ""), x.get("item_name", ""), x.get("category", ""), x.get("quantity", "")])
    return out
