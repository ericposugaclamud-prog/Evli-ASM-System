"""Bulk asset import: template, parsing (xlsx/csv), validation, staging and the final all-or-nothing insert."""
import csv
import io
import json
import re
from datetime import date, datetime

from openpyxl import Workbook, load_workbook
from openpyxl.worksheet.datavalidation import DataValidation

from ..constants import CONDITIONS, INACTIVE_STATUSES, STATUSES
from ..db import audit, get_setting, next_asset_id, next_doc_no, now, today
from . import specs as spx

MAX_ROWS = 5000
MAX_BYTES = 8 * 1024 * 1024

COLUMNS = [  # key, header, required, hint
    ("name", "Asset Name", True, "Required"),
    ("description", "Description", False, ""),
    ("category", "Category", True, "Required. Must match an existing category"),
    ("brand", "Brand", False, ""), ("model", "Model", False, ""),
    ("serial_no", "Serial Number", False, "Must be unique"),
    ("acquisition_date", "Acquisition Date", False, "YYYY-MM-DD"),
    ("acquisition_cost", "Acquisition Cost", False, "Number, no currency sign"),
    ("supplier", "Supplier", False, ""),
    ("property_no", "Property Number", False, "Leave empty to use the generated asset ID"),
    ("department", "Department", False, "Must match an existing department"),
    ("location", "Location", False, "Must match an existing location label"),
    ("room", "Room Number", False, "Must match an active room (use 'Building - 1205' if a number exists in several buildings)"),
    ("employee", "Assigned Employee", False, "Must match an existing employee name or ID"),
    ("condition", "Condition", False, "Default Good"),
    ("status", "Status", False, "Default Available"),
    ("remarks", "Remarks", False, ""),
    ("os_version", "OS Version", False, "Laptop / Desktop categories only"),
    ("cpu", "CPU", False, "Laptop / Desktop categories only"),
    ("ram", "RAM", False, "Laptop / Desktop categories only, e.g. 16 GB"),
    ("rom", "ROM", False, "Laptop / Desktop categories only: storage size, e.g. 512 GB"),
    ("rom_type", "ROM Type", False, "Laptop / Desktop categories only: SSD, SSD (NVMe), HDD, SSHD (hybrid), eMMC or Other"),
]
HEADER_TO_KEY = {re.sub(r"[^a-z]", "", h.lower()): k for k, h, _r, _t in COLUMNS}
HEADER_TO_KEY.update({"room": "room", "roomno": "room", "roomnumber": "room", "serialno": "serial_no", "acquisitioncost": "acquisition_cost", "cost": "acquisition_cost", "assetname": "name",
                      "propertyno": "property_no", "assignedto": "employee", "employeename": "employee"})


class ImportError_(ValueError):
    pass


def template_xlsx(d):
    wb = Workbook()
    ws = wb.active
    ws.title = "Assets"
    ws.append([h for _k, h, _r, _t in COLUMNS])
    ws.append(["Dell Latitude 5440 (EXAMPLE - delete this row)", "14-inch laptop", "Laptop", "Dell", "Latitude 5440", "SN-EXAMPLE-001", "2026-01-15",
               45000, "ABC Supplier", "", "Information Technology", "", "", "", "Good", "Available", "", "Windows 11 Pro", "Intel Core i5-1335U", "16 GB", "512 GB", "SSD (NVMe)"])
    for i, (_k, _h, req, _t) in enumerate(COLUMNS, 1):
        ws.column_dimensions[chr(64 + i)].width = 22
        ws.cell(1, i).font = ws.cell(1, i).font.copy(bold=True)
    lists = wb.create_sheet("Lists")
    cols = [("Category", [r["name"] for r in d.all("SELECT name FROM categories WHERE active=1 ORDER BY name")]),
            ("Department", [r["name"] for r in d.all("SELECT name FROM departments WHERE active=1 ORDER BY name")]),
            ("Location", [r["label"] for r in d.all("SELECT label FROM locations WHERE active=1 ORDER BY label")]),
            ("Condition", list(CONDITIONS)), ("Status", list(STATUSES))]
    lists_rooms = [r["room_no"] for r in d.all("SELECT room_no FROM rooms WHERE active=1 ORDER BY floor, room_no")]
    for ci, (h, vals) in enumerate(cols, 1):
        lists.cell(1, ci, h).font = lists.cell(1, ci).font.copy(bold=True)
        for ri, v in enumerate(vals, 2):
            lists.cell(ri, ci, v)
        lists.column_dimensions[chr(64 + ci)].width = 34
    colmap = {"Category": "C", "Department": "K", "Location": "L", "Condition": "O", "Status": "P"}
    for ci, (h, vals) in enumerate(cols, 1):
        if vals:
            dv = DataValidation(type="list", formula1="=Lists!$%s$2:$%s$%d" % (chr(64 + ci), chr(64 + ci), len(vals) + 1), allow_blank=True)
            ws.add_data_validation(dv)
            dv.add("%s2:%s%d" % (colmap[h], colmap[h], MAX_ROWS + 1))
    ins = wb.create_sheet("Instructions")
    for line in ["EVLI Asset Management System - asset import template",
                 "1. Fill the 'Assets' sheet, one asset per row. Delete the example row.",
                 "2. Asset Name and Category are required. Category, Department, Location and Employee must already exist (see 'Lists').",
                 "3. Dates use YYYY-MM-DD. Costs are plain numbers. OS Version, CPU, RAM, ROM and ROM Type are for the Laptop and Desktop categories only (ROM Type: SSD, SSD (NVMe), HDD, SSHD (hybrid), eMMC, Other).",
                 "4. Serial numbers and property numbers must not already exist in the system or repeat in the file.",
                 "5. Upload the file in Assets > Bulk import. You will see a preview with any errors before anything is saved.",
                 "Asset IDs are generated by the system; they cannot be set in the file."]:
        ins.append([line])
    ins.column_dimensions["A"].width = 120
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


def parse_file(filename, raw):
    """Return list of dicts keyed by internal field names. Raises ImportError_ for unreadable files."""
    if len(raw) > MAX_BYTES:
        raise ImportError_("The file is larger than %d MB." % (MAX_BYTES // 1048576))
    ext = (filename or "").rsplit(".", 1)[-1].lower()
    rows = []
    if ext == "xlsx":
        if not raw.startswith(b"PK"):
            raise ImportError_("This does not look like a valid .xlsx file.")
        try:
            wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        except Exception:
            raise ImportError_("The Excel file could not be read. Re-save it as .xlsx and try again.")
        ws = wb["Assets"] if "Assets" in wb.sheetnames else wb.worksheets[0]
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
        raise ImportError_("Upload an .xlsx or .csv file.")
    if not head:
        raise ImportError_("The file is empty.")
    keys = [HEADER_TO_KEY.get(re.sub(r"[^a-z]", "", str(h or "").lower())) for h in head]
    if "name" not in keys or "category" not in keys:
        raise ImportError_("The header row must contain at least 'Asset Name' and 'Category'. Download the template to see the expected columns.")
    for n, r in enumerate(raw_rows, start=2):
        rec = {}
        for k, v in zip(keys, r):
            if k:
                if isinstance(v, (datetime, date)):
                    v = v.strftime("%Y-%m-%d")
                rec[k] = "" if v is None else str(v).strip()
        if any(rec.values()):
            rec = {k: rec.get(k, "") for k, *_ in COLUMNS}
            if rec["name"].endswith("(EXAMPLE - delete this row)"):
                continue
            rows.append((n, rec))
        if len(rows) > MAX_ROWS:
            raise ImportError_("Too many rows (limit %d per import). Split the file." % MAX_ROWS)
    if not rows:
        raise ImportError_("No data rows found below the header.")
    return rows


def _lookup(d):
    low = lambda rows, col: {str(r[col]).strip().lower(): r["id"] for r in rows}
    emp = {}
    for r in d.all("SELECT id, full_name, employee_no FROM employees WHERE active=1"):
        emp[r["full_name"].strip().lower()] = r["id"]
        if r["employee_no"]:
            emp[str(r["employee_no"]).strip().lower()] = r["id"]
    rooms = {}
    for r in d.all("SELECT id, room_no, building FROM rooms WHERE active=1"):
        rooms.setdefault(r["room_no"].strip().lower(), []).append(r["id"])
        if r["building"]:
            rooms.setdefault((r["building"].strip() + " - " + r["room_no"].strip()).lower(), []).append(r["id"])
    return dict(rooms=rooms, cat=low(d.all("SELECT id,name FROM categories WHERE active=1"), "name"), computer_cats=set(spx.computer_category_ids(d)),
                dept=low(d.all("SELECT id,name FROM departments WHERE active=1"), "name"),
                loc=low(d.all("SELECT id,label FROM locations WHERE active=1"), "label"), emp=emp,
                serials={r[0].lower(): r[1] for r in d.all("SELECT serial_no, asset_id FROM assets WHERE serial_no IS NOT NULL AND serial_no<>'' AND archived=0")},
                props={r[0].lower() for r in d.all("SELECT property_no FROM assets UNION SELECT asset_id FROM assets")})


def _unrestricted():
    from ..security import unrestricted
    try:
        return unrestricted()
    except RuntimeError:
        return True


def _own_dept():
    from flask import g
    return g.user["department_id"]


def _full(rec):
    """Rows staged by an older version lack the newer columns; fill them with blanks."""
    return {**{k: "" for k, *_ in COLUMNS}, **rec}


def validate_rows(d, rows, ignore_row_ids=()):
    """rows: list of (row_no, rec). Returns list of (row_no, rec, errors[list])."""
    rows = [(n, _full(rec)) for n, rec in rows]
    L = _lookup(d)
    seen_serial, seen_prop, out = {}, {}, []
    for n, rec in rows:
        e = []
        if not rec["name"]:
            e.append("Asset Name is missing")
        if len(rec["name"]) > 200:
            e.append("Asset Name is longer than 200 characters")
        if not rec["category"]:
            e.append("Category is missing")
        elif rec["category"].lower() not in L["cat"]:
            e.append("Category '%s' does not exist" % rec["category"])
        if rec["department"] and rec["department"].lower() not in L["dept"]:
            e.append("Department '%s' does not exist" % rec["department"])
        if not _unrestricted():
            from ..security import allowed_for_new
            dep = L["dept"].get(rec["department"].lower()) if rec["department"] else None
            if dep is None and not rec["department"]:
                dep = _own_dept()
            if rec["department"] or dep:
                if not allowed_for_new(dep, None, None, None, "import"):
                    e.append("You are not authorised to import into department '%s'" % (rec["department"] or "(your own)"))
        if rec["room"]:
            ids = L["rooms"].get(rec["room"].lower(), [])
            if not ids:
                e.append("Room '%s' does not exist or is inactive" % rec["room"])
            elif len(ids) > 1:
                e.append("Room '%s' exists in several buildings; write it as 'Building - Room'" % rec["room"])
        if rec["location"] and rec["location"].lower() not in L["loc"]:
            e.append("Location '%s' does not exist" % rec["location"])
        if rec["employee"] and rec["employee"].lower() not in L["emp"]:
            e.append("Employee '%s' does not exist" % rec["employee"])
        if rec["condition"] and rec["condition"] not in CONDITIONS:
            e.append("Condition '%s' is invalid (use: %s)" % (rec["condition"], ", ".join(CONDITIONS)))
        if rec["status"] and rec["status"] not in STATUSES:
            e.append("Status '%s' is invalid" % rec["status"])
        if rec["status"] in INACTIVE_STATUSES:
            e.append("Status '%s' cannot be imported; use the disposal workflow" % rec["status"])
        if any(rec[k] for k in spx.KEYS):
            if rec["category"] and rec["category"].lower() in L["cat"] and L["cat"][rec["category"].lower()] not in L["computer_cats"]:
                e.append("OS Version / CPU / RAM / ROM / ROM Type can only be filled in for the Laptop and Desktop categories")
            if rec["rom_type"] and spx.norm_rom_type(rec["rom_type"]) is None:
                e.append("ROM Type '%s' is not valid (use: %s)" % (rec["rom_type"], ", ".join(__import__("app.constants", fromlist=["x"]).ROM_TYPES)))
        if rec["acquisition_date"]:
            try:
                datetime.strptime(rec["acquisition_date"], "%Y-%m-%d")
            except ValueError:
                e.append("Acquisition Date '%s' is not a valid YYYY-MM-DD date" % rec["acquisition_date"])
        if rec["acquisition_cost"]:
            try:
                if float(rec["acquisition_cost"].replace(",", "")) < 0:
                    e.append("Acquisition Cost cannot be negative")
            except ValueError:
                e.append("Acquisition Cost '%s' is not a number" % rec["acquisition_cost"])
        sn = rec["serial_no"].lower()
        if sn:
            if sn in L["serials"]:
                e.append("Duplicate serial number: already used by %s" % L["serials"][sn])
            elif sn in seen_serial:
                e.append("Duplicate serial number: also on row %d of this file" % seen_serial[sn])
            else:
                seen_serial[sn] = n
        pn = rec["property_no"].lower()
        if pn:
            if pn in L["props"]:
                e.append("Duplicate property number / asset ID: '%s' already exists" % rec["property_no"])
            elif pn in seen_prop:
                e.append("Duplicate property number: also on row %d of this file" % seen_prop[pn])
            else:
                seen_prop[pn] = n
        out.append((n, rec, e))
    return out


EXISTING_TAG = "Existing property items (opening load)"      # marks a batch of equipment the property already owns: not a purchase


def stage(d, filename, raw, user, source=""):
    rows = parse_file(filename, raw)
    res = validate_rows(d, rows)
    ext = filename.rsplit(".", 1)[-1].lower()
    with d.tx():
        no = next_doc_no(d, "import_batches", "batch_no", "IMP")
        bid = d.run("INSERT INTO import_batches(batch_no,filename,file_type,uploaded_by,uploaded_at,total_rows,summary) VALUES(?,?,?,?,?,?,?)",
                    (no, filename[:200], ext, user, now(), len(res), EXISTING_TAG if source == "existing" else None)).lastrowid
        for n, rec, e in res:
            d.run("INSERT INTO import_rows(batch_id,row_no,data,errors,status) VALUES(?,?,?,?,?)",
                  (bid, n, json.dumps(rec), json.dumps(e), "Error" if e else "Valid"))
        audit("Import staged", "Import", no, "%s: %d rows, %d with errors" % (filename, len(res), sum(1 for r in res if r[2])), user=user, db=d)
    return bid


def revalidate_batch(d, bid):
    """Re-run validation over every not-yet-imported row (after a correction or master-data change)."""
    rows = d.all("SELECT * FROM import_rows WHERE batch_id=? AND status IN ('Valid','Error') ORDER BY row_no", (bid,))
    res = validate_rows(d, [(r["row_no"], json.loads(r["data"])) for r in rows])
    with d.tx():
        for (n, rec, e), r in zip(res, rows):
            d.run("UPDATE import_rows SET errors=?, status=? WHERE id=?", (json.dumps(e), "Error" if e else "Valid", r["id"]))


def confirm(d, bid, user, strict=False):
    """Insert every valid row in ONE transaction. Rows with errors are rejected (kept for the error report)."""
    b = d.one("SELECT * FROM import_batches WHERE id=?", (bid,))
    if not b or b["status"] != "Staged":
        raise ImportError_("This import was already processed or cancelled.")
    revalidate_batch(d, bid)   # guards against changes since the preview (e.g. a serial added meanwhile)
    if strict:
        n_bad = d.val("SELECT COUNT(*) FROM import_rows WHERE batch_id=? AND status='Error'", (bid,))
        if n_bad:
            raise ImportError_("All-or-nothing import refused: %d row(s) still have errors. Correct or skip them first, or import only the valid rows." % n_bad)
    L = _lookup(d)
    rows = d.all("SELECT * FROM import_rows WHERE batch_id=? ORDER BY row_no", (bid,))
    imported = rejected = 0
    with d.tx():
        for r in rows:
            if r["status"] != "Valid":
                if r["status"] == "Error":
                    d.run("UPDATE import_rows SET status='Rejected' WHERE id=?", (r["id"],))
                    rejected += 1
                continue
            x = _full(json.loads(r["data"]))
            emp = L["emp"].get(x["employee"].lower()) if x["employee"] else None
            dept = L["dept"].get(x["department"].lower()) if x["department"] else None
            if emp and not dept:
                dept = d.val("SELECT department_id FROM employees WHERE id=?", (emp,))
            if not dept and not _unrestricted():
                dept = _own_dept()
            loc = L["loc"].get(x["location"].lower()) if x["location"] else None
            status = x["status"] or ("Assigned" if emp else "Available")
            cost = float(x["acquisition_cost"].replace(",", "")) if x["acquisition_cost"] else None
            aid = next_asset_id(d)
            cur = d.run("""INSERT INTO assets(asset_id,property_no,name,description,category_id,brand,model,serial_no,acquisition_date,acquisition_cost,supplier,
                           employee_id,department_id,location_id,assigned_date,condition,status,remarks,created_at,created_by,updated_at,updated_by,
                           os_version,cpu,ram,rom,rom_type)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (aid, x["property_no"] or aid, x["name"], x["description"] or None, L["cat"][x["category"].lower()], x["brand"] or None, x["model"] or None,
                         x["serial_no"] or None, x["acquisition_date"] or None, cost, x["supplier"] or None, emp, dept, loc, today() if emp else None,
                         x["condition"] or "Good", status, x["remarks"] or None, now(), user, now(), user,
                         x["os_version"] or None, x["cpu"] or None, x["ram"] or None, x["rom"] or None, spx.norm_rom_type(x["rom_type"]) or None))
            if emp or dept or loc:
                d.run("INSERT INTO assignments(asset_id,action,new_employee_id,department_id,location_id,assigned_date,assigned_by,remarks,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                      (cur.lastrowid, "Initial assignment", emp, dept, loc, today(), user, "Bulk import " + b["batch_no"], now()))
            if x["room"]:
                rid_ = L["rooms"][x["room"].lower()][0]
                room = d.one("SELECT * FROM rooms WHERE id=?", (rid_,))
                rdept = room["department_id"] if (room["department_id"] and get_setting("room_updates_department", "1") == "1") else dept
                rloc = room["location_id"] or loc
                d.run("UPDATE assets SET room_id=?, department_id=?, location_id=? WHERE id=?", (rid_, rdept, rloc, cur.lastrowid))
                d.run("INSERT INTO room_movements(asset_id,kind,to_room_id,from_text,to_text,to_dept_id,to_location_id,moved_at,reason,remarks,created_by,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                      (cur.lastrowid, "Assign", rid_, "Bulk import", "%sRoom %s (Floor %s)" % ((room["building"] + " - ") if room["building"] else "", room["room_no"], room["floor"]),
                       rdept, rloc, now(), "Installation", "Bulk import " + b["batch_no"], user, now()))
                d.run("INSERT OR IGNORE INTO room_expected(room_id,asset_id,added_at,added_by) VALUES(?,?,?,?)", (rid_, cur.lastrowid, now(), user))
            d.run("UPDATE import_rows SET status='Imported', asset_id=? WHERE id=?", (aid, r["id"]))
            imported += 1
        summary = "%d imported, %d rejected of %d rows" % (imported, rejected, len(rows))
        if (b["summary"] or "") == EXISTING_TAG:
            summary = "%s: %s" % (EXISTING_TAG, summary)
        d.run("UPDATE import_batches SET status='Confirmed', imported_rows=?, rejected_rows=?, confirmed_at=?, confirmed_by=?, summary=? WHERE id=?",
              (imported, rejected, now(), user, summary, bid))
        audit("Bulk import completed", "Import", b["batch_no"], "%s (%s)" % (summary, b["filename"]), user=user, db=d)
    return imported, rejected


def error_report_rows(d, bid):
    out = []
    for r in d.all("SELECT * FROM import_rows WHERE batch_id=? AND status IN ('Error','Rejected') ORDER BY row_no", (bid,)):
        x = json.loads(r["data"])
        out.append([r["row_no"], "; ".join(json.loads(r["errors"] or "[]")), x.get("name", ""), x.get("category", ""), x.get("serial_no", ""), x.get("property_no", "")])
    return out
