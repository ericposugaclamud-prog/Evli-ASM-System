"""Report definitions. Each report returns (columns, rows, totals) built from live database data.
columns: list of (label, key, kind) where kind in text|int|money|date."""
from . import assets as asvc
from . import disposal as dsvc

REGISTER_COLS = [("Asset ID", "asset_id", "text"), ("Property No.", "property_no", "text"), ("Asset name", "name", "text"),
                 ("Category", "category", "text"), ("Brand / model", "bm", "text"), ("Serial no.", "serial_no", "text"),
                 ("Accountable person", "accountable", "text"), ("Department", "department", "text"), ("Location", "location", "text"),
                 ("Condition", "condition", "text"), ("Status", "status", "text"), ("Acquired", "acquisition_date", "date"),
                 ("Cost (PHP)", "value", "money")]


def _asset_rows(d, args, order="a.asset_id", extra="", cols=REGISTER_COLS, params_extra=()):
    where, params = asvc.build_filter(args)
    if extra:
        where = (where + " AND " if where else " WHERE ") + extra
    rows = d.all(asvc.BASE + where + " ORDER BY " + order + ", a.asset_id", list(params) + list(params_extra))
    out = []
    for r in rows:
        rec = dict(r)
        rec["bm"] = " ".join(x for x in (r["brand"], r["model"]) if x)
        out.append([rec.get(k) for _l, k, _t in cols])
    return cols, out, _tot(cols, out)


def _tot(cols, rows, label="TOTAL"):
    if not rows:
        return None
    t = [None] * len(cols)
    t[0] = "%s (%d)" % (label, len(rows))
    any_sum = False
    for i, (_l, _k, kind) in enumerate(cols):
        if kind == "money":
            t[i] = "{:,.2f}".format(sum((r[i] or 0) for r in rows))
            any_sum = True
    return t if any_sum or True else None


def _grouped(d, sql, label, args=None):
    cols = [(label, "g", "text"), ("Assets", "n", "int"), ("Total value (PHP)", "v", "money")]
    rows = [[r[0] or "Unspecified", r[1], r[2]] for r in d.all(sql.replace("{SCOPE}", _scope_sql()))]
    t = ["TOTAL", str(sum(r[1] for r in rows)), "{:,.2f}".format(sum(r[2] or 0 for r in rows))] if rows else None
    return cols, rows, t


VAL = "COALESCE(a.acquisition_cost, a.purchase_cost, 0)"


COMPUTER_COLS = [("Asset ID", "asset_id", "text"), ("Property No.", "property_no", "text"), ("Category", "category", "text"), ("Brand", "brand", "text"),
                 ("Model", "model", "text"), ("Serial no.", "serial_no", "text"), ("OS version", "os_version", "text"), ("CPU", "cpu", "text"),
                 ("RAM", "ram", "text"), ("ROM", "rom", "text"), ("ROM type", "rom_type", "text"), ("Accountable person", "accountable", "text"),
                 ("Department", "department", "text"), ("Condition", "condition", "text"), ("Status", "status", "text"), ("Acquired", "acquisition_date", "date")]


def r_computers(d, a):
    return _asset_rows(d, a, "c.name, a.asset_id", "c.name COLLATE NOCASE IN ('Laptop','Desktop')", COMPUTER_COLS)


def r_register(d, a): return _asset_rows(d, a)
def r_by_category(d, a): return _asset_rows(d, a, "c.name")
def r_by_location(d, a): return _asset_rows(d, a, "l.label")
def r_by_department(d, a): return _asset_rows(d, a, "d.name")
def r_by_status(d, a): return _asset_rows(d, a, "a.status")
def r_by_condition(d, a): return _asset_rows(d, a, "a.condition")
def r_by_person(d, a): return _asset_rows(d, a, "e.full_name", "a.employee_id IS NOT NULL")
def r_unassigned(d, a): return _asset_rows(d, a, "a.asset_id", "a.employee_id IS NULL AND a.status NOT IN ('Retired','Disposed','Lost')")
def r_pending(d, a): return _asset_rows(d, a, "a.last_inspection_date", asvc.pending_sql())
def r_missing(d, a): return _asset_rows(d, a, "a.asset_id", "a.status IN ('Missing','Lost')")
def r_damaged(d, a): return _asset_rows(d, a, "a.asset_id", "(a.condition IN ('Damaged','Unserviceable') OR a.status='For Repair')")


def r_assign_hist(d, a):
    cols = [("Date", "dt", "date"), ("Asset ID", "c", "text"), ("Asset", "n", "text"), ("Action", "ac", "text"), ("From", "pe", "text"),
            ("To", "ne", "text"), ("Department", "dp", "text"), ("Location", "lc", "text"), ("By", "by", "text"), ("Remarks", "rm", "text")]
    rows = d.all("""SELECT s.assigned_date, a.asset_id, a.name, s.action, pe.full_name, ne.full_name, dp.name, l.label, s.assigned_by, s.remarks
        FROM assignments s JOIN assets a ON a.id=s.asset_id LEFT JOIN employees pe ON pe.id=s.prev_employee_id LEFT JOIN employees ne ON ne.id=s.new_employee_id
        LEFT JOIN departments dp ON dp.id=s.department_id LEFT JOIN locations l ON l.id=s.location_id WHERE 1=1 """ + _scope_sql() + " ORDER BY s.id DESC")
    rows = [list(r) for r in rows]
    return cols, rows, ["TOTAL (%d)" % len(rows)] + [None] * 9 if rows else None


INSP_COLS = [("Report no.", "n", "text"), ("Date", "dt", "date"), ("Asset ID", "c", "text"), ("Asset", "a", "text"), ("Location", "l", "text"),
             ("Accountable", "e", "text"), ("Inspector", "i", "text"), ("Result", "v", "text"), ("Condition", "cd", "text"), ("Priority", "p", "text")]
INSP_SQL = """SELECT i.report_no, i.inspection_date, a.asset_id, a.name, i.snap_location, i.snap_accountable, i.inspector_name, i.verification, i.condition, i.priority
    FROM inspections i JOIN assets a ON a.id=i.asset_id %s ORDER BY i.id DESC"""


def r_insp_hist(d, a):
    rows = [list(r) for r in d.all(INSP_SQL % ("WHERE 1=1" + _scope_sql()))]
    return INSP_COLS, rows, ["TOTAL (%d)" % len(rows)] + [None] * 9 if rows else None


def r_insp_failed(d, a):
    rows = [list(r) for r in d.all(INSP_SQL % ("WHERE (i.verification<>'Asset Found' OR i.condition IN ('Poor','Damaged','Unserviceable'))" + _scope_sql()))]
    return INSP_COLS, rows, ["TOTAL (%d)" % len(rows)] + [None] * 9 if rows else None


MAINT_COLS = [("Maint. no.", "n", "text"), ("Asset ID", "c", "text"), ("Asset", "a", "text"), ("Type", "t", "text"), ("Problem", "p", "text"),
              ("Provider", "pr", "text"), ("Technician", "te", "text"), ("Date", "d", "date"), ("Completed", "cd", "date"),
              ("Status", "s", "text"), ("Cost (PHP)", "co", "money")]
MAINT_SQL = """SELECT m.maint_no, a.asset_id, a.name, m.maint_type, m.problem, m.provider, m.technician, m.maint_date, m.completion_date, m.status, m.cost
    FROM maintenance m JOIN assets a ON a.id=m.asset_id %s ORDER BY m.id DESC"""


def r_maint_hist(d, a):
    rows = [list(r) for r in d.all(MAINT_SQL % ("WHERE 1=1" + _scope_sql()))]
    return MAINT_COLS, rows, _tot(MAINT_COLS, rows)


def r_maint_open(d, a):
    rows = [list(r) for r in d.all(MAINT_SQL % ("WHERE m.status IN ('Scheduled','In Progress')" + _scope_sql()))]
    return MAINT_COLS, rows, _tot(MAINT_COLS, rows)


def r_maint_cost(d, a):
    cols = [("Asset ID", "c", "text"), ("Asset", "a", "text"), ("Category", "k", "text"), ("Jobs completed", "n", "int"), ("Total cost (PHP)", "t", "money")]
    rows = [list(r) for r in d.all("""SELECT a.asset_id, a.name, c.name, COUNT(*), COALESCE(SUM(m.cost),0) FROM maintenance m JOIN assets a ON a.id=m.asset_id
        LEFT JOIN categories c ON c.id=a.category_id WHERE m.status='Completed' """ + _scope_sql() + " GROUP BY a.id ORDER BY 5 DESC")]
    t = ["TOTAL (%d assets)" % len(rows), None, None, str(sum(r[3] for r in rows)), "{:,.2f}".format(sum(r[4] for r in rows))] if rows else None
    return cols, rows, t


def r_val_year(d, a):
    return _grouped(d, "SELECT COALESCE(substr(a.acquisition_date,1,4),'No date'), COUNT(*), SUM(%s) FROM assets a WHERE a.archived=0{SCOPE} GROUP BY 1 ORDER BY 1" % VAL, "Acquisition year")


def r_val_cat(d, a):
    return _grouped(d, "SELECT c.name, COUNT(*), SUM(%s) FROM assets a LEFT JOIN categories c ON c.id=a.category_id WHERE a.archived=0{SCOPE} GROUP BY c.name ORDER BY 3 DESC" % VAL, "Category")


def r_val_dept(d, a):
    return _grouped(d, "SELECT d.name, COUNT(*), SUM(%s) FROM assets a LEFT JOIN departments d ON d.id=a.department_id WHERE a.archived=0{SCOPE} GROUP BY d.name ORDER BY 3 DESC" % VAL, "Department")


def r_val_loc(d, a):
    return _grouped(d, "SELECT l.label, COUNT(*), SUM(%s) FROM assets a LEFT JOIN locations l ON l.id=a.location_id WHERE a.archived=0{SCOPE} GROUP BY l.label ORDER BY 3 DESC" % VAL, "Location")


REPORTS = {
    "register": ("Asset", "Complete asset register", r_register, True),
    "computers": ("Asset", "Laptops and desktops (specifications)", r_computers, True),
    "by-category": ("Asset", "Assets by category", r_by_category, True),
    "by-location": ("Asset", "Assets by location", r_by_location, True),
    "by-department": ("Asset", "Assets by department", r_by_department, True),
    "by-status": ("Asset", "Assets by status", r_by_status, True),
    "by-condition": ("Asset", "Assets by condition", r_by_condition, True),
    "by-person": ("Accountability", "Assets by accountable person", r_by_person, True),
    "assignment-history": ("Accountability", "Assignment history", r_assign_hist, False),
    "unassigned": ("Accountability", "Unassigned assets", r_unassigned, True),
    "inspection-history": ("Inspection", "Inspection history", r_insp_hist, False),
    "failed-inspections": ("Inspection", "Failed inspections", r_insp_failed, False),
    "missing": ("Inspection", "Missing assets", r_missing, True),
    "damaged": ("Inspection", "Damaged assets", r_damaged, True),
    "pending-inspection": ("Inspection", "Assets pending inspection", r_pending, True),
    "maintenance-history": ("Maintenance", "Maintenance history", r_maint_hist, False),
    "under-maintenance": ("Maintenance", "Open maintenance (scheduled / in progress)", r_maint_open, False),
    "maintenance-costs": ("Maintenance", "Maintenance costs by asset", r_maint_cost, False),
    "value-acquisition": ("Financial", "Asset acquisition value by year", r_val_year, False),
    "value-category": ("Financial", "Asset value by category", r_val_cat, False),
    "value-department": ("Financial", "Asset value by department", r_val_dept, False),
    "value-location": ("Financial", "Asset value by location", r_val_loc, False),
}


def _scope_sql(alias="a", action="view"):
    from ..security import scope_clause
    sql, p = scope_clause(alias, action)
    if not sql:
        return ""
    for v in p:
        sql = sql.replace("?", str(int(v)), 1)
    return " AND " + sql


def r_disp_candidates(d, a):
    cols = [("Asset ID", "a", "text"), ("Asset", "n", "text"), ("Category", "c", "text"), ("Serial no.", "s", "text"), ("Condition", "k", "text"),
            ("Acquired", "ad", "date"), ("Cost (PHP)", "v", "money"), ("Location", "l", "text"), ("Assigned to", "e", "text"), ("Department", "dp", "text"),
            ("Last inspection", "li", "date"), ("Findings", "f", "text"), ("Request", "rq", "text")]
    rows = []
    for r in d.all(dsvc.CANDIDATE_SQL + _scope_sql() + " ORDER BY a.condition, a.asset_id"):
        rows.append([r["asset_id"], r["name"], r["category"], r["serial_no"], r["condition"], r["acquisition_date"], r["value"], r["location"],
                     r["accountable"], r["department"], r["insp_date"], (r["insp_findings"] or "")[:120],
                     ("%s (%s)" % (r["req_no"], r["req_status"])) if r["req_id"] else "No request yet"])
    return cols, rows, _tot(cols, rows)


DREQ_COLS = [("Request", "no", "text"), ("Asset ID", "a", "text"), ("Asset", "n", "text"), ("Reason", "r", "text"), ("Method", "m", "text"),
             ("Est. value (PHP)", "ev", "money"), ("Requested by", "rb", "text"), ("Requested", "rd", "date"), ("Decided by", "db", "text"),
             ("Decided", "dd", "date"), ("Status", "st", "text")]


def _dreq(d, extra=""):
    rows = []
    for r in d.all("SELECT r.*, a.asset_id AS code, a.name AS aname FROM disposal_requests r JOIN assets a ON a.id=r.asset_id WHERE 1=1 " + extra + _scope_sql() + " ORDER BY r.id"):
        rows.append([r["request_no"], r["code"], r["aname"], r["reason"], r["method"], r["est_value"], r["requested_by"], (r["requested_at"] or "")[:10],
                     (r["decided_by"] + " (self-decided)") if r["decided_by"] and r["decided_by"] == r["requested_by"] else r["decided_by"], (r["decided_at"] or "")[:10], r["status"]])
    return DREQ_COLS, rows, _tot(DREQ_COLS, rows)


def r_disp_requests(d, a): return _dreq(d)


def r_disp_completed(d, a):
    cols = [("Request", "no", "text"), ("Asset ID", "a", "text"), ("Asset", "n", "text"), ("Reason", "r", "text"), ("Method", "m", "text"),
            ("Approved by", "ab", "text"), ("Disposal date", "dd", "date"), ("Recorded value (PHP)", "fv", "money"), ("Completed by", "cb", "text")]
    rows = [[r["request_no"], r["code"], r["aname"], r["reason"], r["method"], r["decided_by"], r["disposal_date"], r["final_value"], r["completed_by"]]
            for r in d.all("SELECT r.*, a.asset_id AS code, a.name AS aname FROM disposal_requests r JOIN assets a ON a.id=r.asset_id WHERE r.status='Completed'"
                           + _scope_sql() + " ORDER BY r.disposal_date, r.id")]
    return cols, rows, _tot(cols, rows)


def r_transfers(d, a):
    cols = [("Date", "d", "date"), ("Asset ID", "a", "text"), ("Asset", "n", "text"), ("From location", "fl", "text"), ("To location", "tl", "text"),
            ("From person", "fp", "text"), ("To person", "tp", "text"), ("Authorized by", "ab", "text"), ("Reason", "r", "text")]
    L = "(SELECT label FROM locations WHERE id=%s)"
    E = "(SELECT full_name FROM employees WHERE id=%s)"
    rows = [list(r) for r in d.all("""SELECT t.transfer_date, a.asset_id, a.name, %s, %s, %s, %s, t.authorized_by, t.reason FROM transfers t JOIN assets a ON a.id=t.asset_id
        WHERE 1=1 %s ORDER BY t.transfer_date, t.id""" % (L % "t.prev_location_id", L % "t.new_location_id", E % "t.prev_employee_id", E % "t.new_employee_id", _scope_sql()))]
    return cols, rows, None


def r_movement(d, a):
    cols = [("Date", "d", "date"), ("Type", "t", "text"), ("Asset ID", "a", "text"), ("Asset", "n", "text"), ("From", "f", "text"), ("To", "to", "text"),
            ("Details", "x", "text"), ("By", "b", "text")]
    sql = """SELECT x.d, x.t, a.asset_id, a.name, x.f, x.tt, x.x, x.b FROM (
      SELECT s.assigned_date d, 'Assignment' t, s.asset_id aid, '' f, '' tt, s.action || ' ' || COALESCE(s.remarks,'') x, s.assigned_by b, s.id i FROM assignments s
      UNION ALL SELECT t.transfer_date, 'Transfer', t.asset_id, COALESCE((SELECT label FROM locations WHERE id=t.prev_location_id),''),
                COALESCE((SELECT label FROM locations WHERE id=t.new_location_id),''), COALESCE(t.reason,''), t.created_by, t.id FROM transfers t
      UNION ALL SELECT substr(m.moved_at,1,10), 'Room ' || lower(m.kind), m.asset_id, COALESCE(m.from_text,''), COALESCE(m.to_text,''),
                COALESCE(m.reason,'') || ' ' || COALESCE(m.remarks,''), m.created_by, m.id FROM room_movements m
      UNION ALL SELECT p.disposal_date, 'Disposal', p.asset_id, '', '', p.reason || ' / ' || COALESCE(p.method,''), p.created_by, p.id FROM disposals p
    ) x JOIN assets a ON a.id=x.aid WHERE 1=1 """ + _scope_sql() + " ORDER BY x.d, x.t, x.i"
    return cols, [list(r) for r in d.all(sql)], None


def r_reconcile(d, a):
    cols = [("Session", "n", "text"), ("Status", "s", "text"), ("Created", "c", "date"), ("Expected", "e", "int"), ("Found", "f", "int"),
            ("Not found", "nf", "int"), ("Unexpected", "u", "int"), ("Condition differences", "cd", "int")]
    rows = [list(r) for r in d.all("""SELECT s.name, s.status, substr(s.created_at,1,10),
        SUM(CASE WHEN i.expected=1 THEN 1 ELSE 0 END), SUM(CASE WHEN i.found=1 AND i.expected=1 THEN 1 ELSE 0 END),
        SUM(CASE WHEN i.expected=1 AND i.found=0 THEN 1 ELSE 0 END), SUM(CASE WHEN i.expected=0 AND i.found=1 THEN 1 ELSE 0 END),
        SUM(CASE WHEN i.found=1 AND i.expected=1 AND i.found_condition IS NOT NULL AND i.found_condition<>COALESCE(i.exp_condition,'') THEN 1 ELSE 0 END)
        FROM inv_sessions s LEFT JOIN inv_items i ON i.session_id=s.id GROUP BY s.id ORDER BY s.id DESC""")]
    return cols, rows, None


REPORTS.update({
    "disposal-candidates": ("Disposal", "Disposal candidates (Poor / Damaged)", r_disp_candidates, False),
    "disposal-requests": ("Disposal", "Disposal approval report (all requests)", r_disp_requests, False),
    "disposal-completed": ("Disposal", "Completed disposals", r_disp_completed, False),
    "transfer-history": ("Accountability", "Asset transfer report", r_transfers, False),
    "asset-movement": ("Accountability", "Asset movement history", r_movement, False),
    "inventory-reconciliation": ("Inventory", "Inventory reconciliation (stocktake results)", r_reconcile, False),
})


# ======================================================================= hotel edition: room and department reports
LIVE = "a.archived=0 AND a.status NOT IN ('Retired','Disposed','Lost')"


def _dept_arg(a, col="a.department_id"):
    v = (a.get("department_id") or "").strip() if a else ""
    return (" AND %s=%d" % (col, int(v))) if v.isdigit() else ""


def _room_arg(a):
    out = ""
    if a:
        if (a.get("floor") or "").strip():
            out += " AND rm.floor='%s'" % a["floor"].replace("'", "''")
        if (a.get("room_id") or "").strip().isdigit():
            out += " AND rm.id=%d" % int(a["room_id"])
    return out


def r_room_equipment(d, a):
    cols = [("Floor", "f", "text"), ("Room", "r", "text"), ("Room type", "rt", "text"), ("Asset ID", "a", "text"), ("Equipment", "n", "text"),
            ("Serial no.", "s", "text"), ("Condition", "c", "text"), ("Status", "st", "text"), ("Department", "d", "text")]
    rows = [list(r) for r in d.all("""SELECT rm.floor, rm.room_no, rt.name, a.asset_id, a.name, a.serial_no, a.condition, a.status, dp.name
        FROM assets a JOIN rooms rm ON rm.id=a.room_id LEFT JOIN room_types rt ON rt.id=rm.room_type_id LEFT JOIN departments dp ON dp.id=a.department_id
        WHERE a.archived=0 AND a.status NOT IN ('Retired','Disposed')""" + _scope_sql() + _dept_arg(a) + _room_arg(a) + " ORDER BY rm.floor, rm.room_no, a.name")]
    return cols, rows, ["TOTAL (%d)" % len(rows)] + [None] * 8 if rows else None


def r_floor_inventory(d, a):
    cols = [("Floor", "f", "text"), ("Rooms with equipment", "rn", "int"), ("Assets", "n", "int"), ("Total value (PHP)", "v", "money")]
    rows = [[r[0], r[1], r[2], r[3]] for r in d.all("""SELECT rm.floor, COUNT(DISTINCT rm.id), COUNT(*), COALESCE(SUM(COALESCE(a.acquisition_cost,a.purchase_cost,0)),0)
        FROM assets a JOIN rooms rm ON rm.id=a.room_id WHERE a.archived=0 AND a.status NOT IN ('Retired','Disposed')""" + _scope_sql() + _dept_arg(a) + " GROUP BY rm.floor ORDER BY rm.floor")]
    t = ["TOTAL", None, str(sum(r[2] for r in rows)), "{:,.2f}".format(sum(r[3] or 0 for r in rows))] if rows else None
    return cols, rows, t


def r_room_transfers(d, a):
    cols = [("Date/time", "d", "date"), ("Type", "k", "text"), ("Asset ID", "a", "text"), ("Equipment", "n", "text"), ("From", "f", "text"), ("To", "t", "text"),
            ("User", "u", "text"), ("Reason", "r", "text"), ("Remarks", "x", "text")]
    rows = [list(r) for r in d.all("""SELECT substr(m.moved_at,1,16), m.kind, a.asset_id, a.name, m.from_text, m.to_text, m.created_by, m.reason, m.remarks
        FROM room_movements m JOIN assets a ON a.id=m.asset_id WHERE 1=1""" + _scope_sql() + " ORDER BY m.id DESC")]
    return cols, rows, ["TOTAL (%d)" % len(rows)] + [None] * 8 if rows else None


def r_room_missing(d, a):
    cols = [("Floor", "f", "text"), ("Room", "r", "text"), ("Asset ID", "a", "text"), ("Equipment", "n", "text"), ("Status", "s", "text"),
            ("Currently recorded in", "cr", "text"), ("Last room inspection", "li", "text"), ("Result", "res", "text")]
    rows = [list(r) for r in d.all("""SELECT rm.floor, rm.room_no, a.asset_id, a.name, a.status, COALESCE('Room ' || cur.room_no, 'not in a room'),
        (SELECT i.inspection_date FROM room_inspection_items t JOIN room_inspections i ON i.id=t.room_insp_id WHERE t.asset_id=a.id AND i.room_id=rm.id ORDER BY t.id DESC LIMIT 1),
        (SELECT t.result FROM room_inspection_items t JOIN room_inspections i ON i.id=t.room_insp_id WHERE t.asset_id=a.id AND i.room_id=rm.id ORDER BY t.id DESC LIMIT 1)
        FROM room_expected x JOIN rooms rm ON rm.id=x.room_id JOIN assets a ON a.id=x.asset_id LEFT JOIN rooms cur ON cur.id=a.room_id
        WHERE a.archived=0 AND a.status NOT IN ('Retired','Disposed') AND (a.room_id IS NOT x.room_id OR a.status IN ('Missing','Lost'))"""
        + _scope_sql() + _dept_arg(a) + _room_arg(a) + " ORDER BY rm.floor, rm.room_no, a.name")]
    return cols, rows, ["TOTAL (%d)" % len(rows)] + [None] * 7 if rows else None


def r_room_status(d, a):
    cols = [("Floor", "f", "text"), ("Room", "r", "text"), ("Good", "g", "int"), ("Damaged", "d", "int"), ("Missing", "m", "int"),
            ("Maintenance", "mt", "int"), ("Replacement", "rp", "int"), ("Disposed", "x", "int")]
    sc = _scope_sql()
    rows = [list(r) for r in d.all("""SELECT rm.floor, rm.room_no,
        SUM(CASE WHEN a.status NOT IN ('Disposed','Retired','Missing','Lost','Under Maintenance','For Repair') AND a.condition IN ('New','Excellent','Good','Fair') THEN 1 ELSE 0 END),
        SUM(CASE WHEN a.status NOT IN ('Disposed','Retired') AND a.condition IN ('Poor','Damaged','Unserviceable') THEN 1 ELSE 0 END),
        SUM(CASE WHEN a.status IN ('Missing','Lost') THEN 1 ELSE 0 END),
        SUM(CASE WHEN a.status IN ('Under Maintenance','For Repair') THEN 1 ELSE 0 END),
        SUM(CASE WHEN a.status NOT IN ('Disposed','Retired') AND (SELECT t.result FROM room_inspection_items t WHERE t.asset_id=a.id ORDER BY t.id DESC LIMIT 1)='Requires Replacement' THEN 1 ELSE 0 END),
        SUM(CASE WHEN a.status IN ('Disposed','Retired') THEN 1 ELSE 0 END)
        FROM assets a JOIN rooms rm ON rm.id=a.room_id WHERE a.archived=0""" + sc + _dept_arg(a) + _room_arg(a) + " GROUP BY rm.id ORDER BY rm.floor, rm.room_no")]
    t = ["TOTAL (%d rooms)" % len(rows), None] + [str(sum(r[i] or 0 for r in rows)) for i in range(2, 8)] if rows else None
    return cols, rows, t


def r_room_comparison(d, a):
    cols = [("Floor", "f", "text"), ("Room", "r", "text"), ("Expected", "e", "int"), ("Present", "p", "int"), ("Missing / elsewhere", "m", "int"), ("Extra", "x", "int")]
    sc = _scope_sql() + _dept_arg(a)
    exp = {r[0]: (r[1], r[2] or 0) for r in d.all(
        """SELECT x.room_id, COUNT(*), SUM(CASE WHEN a.room_id=x.room_id AND a.status NOT IN ('Missing','Lost') THEN 1 ELSE 0 END)
           FROM room_expected x JOIN assets a ON a.id=x.asset_id WHERE a.archived=0 AND a.status NOT IN ('Retired','Disposed')""" + sc + " GROUP BY x.room_id")}
    extra = {r[0]: r[1] for r in d.all(
        """SELECT a.room_id, COUNT(*) FROM assets a WHERE a.room_id IS NOT NULL AND a.archived=0 AND a.status NOT IN ('Retired','Disposed','Lost')
           AND NOT EXISTS (SELECT 1 FROM room_expected y WHERE y.room_id=a.room_id AND y.asset_id=a.id)""" + sc + " GROUP BY a.room_id")}
    rows = []
    for rm in d.all("SELECT * FROM rooms rm WHERE rm.active=1" + _room_arg(a) + " ORDER BY rm.floor, rm.room_no"):
        n, p_ = exp.get(rm["id"], (0, 0))
        x = extra.get(rm["id"], 0)
        if n or x:
            rows.append([rm["floor"], rm["room_no"], n, p_, n - p_, x])
    t = ["TOTAL (%d rooms)" % len(rows), None] + [str(sum(r[i] for r in rows)) for i in range(2, 6)] if rows else None
    return cols, rows, t


def r_dept_summary(d, a):
    cols = [("Department", "d", "text"), ("Assets", "n", "int"), ("Active", "ac", "int"), ("Value (PHP)", "v", "money"), ("Damaged / poor", "dm", "int"),
            ("Missing", "ms", "int"), ("Open maintenance", "om", "int"), ("Disposed", "ds", "int")]
    sc = _scope_sql()
    rows = [list(r) for r in d.all("""SELECT COALESCE(dp.name,'Unassigned'), COUNT(*), SUM(CASE WHEN a.status NOT IN ('Retired','Disposed','Lost') THEN 1 ELSE 0 END),
        COALESCE(SUM(COALESCE(a.acquisition_cost,a.purchase_cost,0)),0),
        SUM(CASE WHEN a.condition IN ('Poor','Damaged','Unserviceable') AND a.status NOT IN ('Retired','Disposed') THEN 1 ELSE 0 END),
        SUM(CASE WHEN a.status IN ('Missing','Lost') THEN 1 ELSE 0 END),
        (SELECT COUNT(*) FROM maintenance m JOIN assets b ON b.id=m.asset_id WHERE m.status IN ('Scheduled','In Progress') AND COALESCE(b.department_id,0)=COALESCE(a.department_id,0)),
        SUM(CASE WHEN a.status='Disposed' THEN 1 ELSE 0 END)
        FROM assets a LEFT JOIN departments dp ON dp.id=a.department_id WHERE a.archived=0""" + sc + _dept_arg(a) + " GROUP BY a.department_id ORDER BY 1")]
    t = ["TOTAL", str(sum(r[1] for r in rows)), str(sum(r[2] for r in rows)), "{:,.2f}".format(sum(r[3] or 0 for r in rows))] + [str(sum(r[i] or 0 for r in rows)) for i in range(4, 8)] if rows else None
    return cols, rows, t


def r_dept_transfers(d, a):
    cols = [("Date", "d", "date"), ("Type", "k", "text"), ("Asset ID", "a", "text"), ("Equipment", "n", "text"), ("From department", "fd", "text"),
            ("To department", "td", "text"), ("From", "f", "text"), ("To", "t", "text"), ("By", "b", "text"), ("Reason", "r", "text")]
    D = "(SELECT name FROM departments WHERE id=%s)"
    sql = """SELECT x.d, x.k, a.asset_id, a.name, x.fd, x.td, x.f, x.t, x.b, x.r FROM (
        SELECT t.transfer_date d, 'Transfer' k, t.asset_id aid, %s fd, %s td, COALESCE((SELECT label FROM locations WHERE id=t.prev_location_id),'') f,
               COALESCE((SELECT label FROM locations WHERE id=t.new_location_id),'') t, t.created_by b, COALESCE(t.reason,'') r, t.id i,
               t.prev_department_id pd, t.new_department_id nd FROM transfers t
        UNION ALL SELECT substr(m.moved_at,1,10), 'Room ' || lower(m.kind), m.asset_id, %s, %s, COALESCE(m.from_text,''), COALESCE(m.to_text,''), m.created_by, COALESCE(m.reason,''), m.id,
               m.from_dept_id, m.to_dept_id FROM room_movements m) x JOIN assets a ON a.id=x.aid WHERE 1=1 """ % (D % "t.prev_department_id", D % "t.new_department_id", D % "m.from_dept_id", D % "m.to_dept_id")
    v = (a.get("department_id") or "").strip() if a else ""
    if v.isdigit():
        sql += " AND (x.pd=%d OR x.nd=%d)" % (int(v), int(v))
    rows = [list(r) for r in d.all(sql + _scope_sql() + " ORDER BY x.d DESC, x.i DESC")]
    return cols, rows, ["TOTAL (%d)" % len(rows)] + [None] * 9 if rows else None


def r_dept_maintenance(d, a):
    cols = [("Department", "d", "text"), ("Jobs", "n", "int"), ("Open", "o", "int"), ("Completed", "c", "int"), ("Cost completed (PHP)", "t", "money")]
    rows = [list(r) for r in d.all("""SELECT COALESCE(dp.name,'Unassigned'), COUNT(*), SUM(CASE WHEN m.status IN ('Scheduled','In Progress') THEN 1 ELSE 0 END),
        SUM(CASE WHEN m.status='Completed' THEN 1 ELSE 0 END), COALESCE(SUM(CASE WHEN m.status='Completed' THEN m.cost END),0)
        FROM maintenance m JOIN assets a ON a.id=m.asset_id LEFT JOIN departments dp ON dp.id=a.department_id WHERE 1=1""" + _scope_sql() + _dept_arg(a) + " GROUP BY a.department_id ORDER BY 1")]
    t = ["TOTAL"] + [str(sum(r[i] or 0 for r in rows)) for i in (1, 2, 3)] + ["{:,.2f}".format(sum(r[4] or 0 for r in rows))] if rows else None
    return cols, rows, t


def r_dept_disposal(d, a):
    cols = [("Department", "d", "text"), ("Candidates", "c", "int"), ("Pending approval", "p", "int"), ("Approved", "ap", "int"), ("Completed", "cp", "int"), ("Recorded value (PHP)", "v", "money")]
    sc = _scope_sql()
    rows = []
    for dp in d.all("SELECT id, name FROM departments ORDER BY name"):
        if (a.get("department_id") or "").strip().isdigit() and int(a["department_id"]) != dp["id"]:
            continue
        x = lambda sql: d.val(sql + sc + " AND a.department_id=?", (dp["id"],))
        c = x("SELECT COUNT(*) FROM disposal_candidates dc JOIN assets a ON a.id=dc.asset_id WHERE dc.resolved_at IS NULL")
        p_ = x("SELECT COUNT(*) FROM disposal_requests r JOIN assets a ON a.id=r.asset_id WHERE r.status='Pending Approval'")
        ap = x("SELECT COUNT(*) FROM disposal_requests r JOIN assets a ON a.id=r.asset_id WHERE r.status='Approved'")
        cp = x("SELECT COUNT(*) FROM disposal_requests r JOIN assets a ON a.id=r.asset_id WHERE r.status='Completed'")
        v = x("SELECT COALESCE(SUM(p.est_value),0) FROM disposals p JOIN assets a ON a.id=p.asset_id WHERE 1=1")
        if c or p_ or ap or cp or v:
            rows.append([dp["name"], c, p_, ap, cp, v])
    t = ["TOTAL"] + [str(sum(r[i] for r in rows)) for i in (1, 2, 3, 4)] + ["{:,.2f}".format(sum(r[5] or 0 for r in rows))] if rows else None
    return cols, rows, t


def r_dept_missing(d, a):
    cols = [("Department", "d", "text"), ("Asset ID", "a", "text"), ("Asset", "n", "text"), ("Status", "s", "text"), ("Room", "r", "text"), ("Last inspection", "l", "date")]
    rows = [list(r) for r in d.all("""SELECT COALESCE(dp.name,'Unassigned'), a.asset_id, a.name, a.status, COALESCE(rm.room_no,''), a.last_inspection_date
        FROM assets a LEFT JOIN departments dp ON dp.id=a.department_id LEFT JOIN rooms rm ON rm.id=a.room_id WHERE a.archived=0 AND a.status IN ('Missing','Lost')"""
        + _scope_sql() + _dept_arg(a) + " ORDER BY 1, a.asset_id")]
    return cols, rows, ["TOTAL (%d)" % len(rows)] + [None] * 5 if rows else None


def r_dept_inspection(d, a):
    cols = [("Department", "d", "text"), ("Inspections", "n", "int"), ("Found", "f", "int"), ("Missing", "m", "int"), ("Damaged / not serviceable", "x", "int"), ("Rated poor or worse", "p", "int")]
    rows = [list(r) for r in d.all("""SELECT COALESCE(dp.name,'Unassigned'), COUNT(*), SUM(CASE WHEN i.verification='Asset Found' THEN 1 ELSE 0 END),
        SUM(CASE WHEN i.verification='Asset Missing' THEN 1 ELSE 0 END), SUM(CASE WHEN i.verification IN ('Asset Damaged','Asset Not Serviceable') THEN 1 ELSE 0 END),
        SUM(CASE WHEN i.condition IN ('Poor','Damaged','Unserviceable') THEN 1 ELSE 0 END)
        FROM inspections i JOIN assets a ON a.id=i.asset_id LEFT JOIN departments dp ON dp.id=a.department_id WHERE 1=1""" + _scope_sql() + _dept_arg(a) + " GROUP BY a.department_id ORDER BY 1")]
    t = ["TOTAL"] + [str(sum(r[i] or 0 for r in rows)) for i in range(1, 6)] if rows else None
    return cols, rows, t


REPORTS.update({
    "room-equipment": ("Rooms", "Room equipment inventory", r_room_equipment, True),
    "floor-inventory": ("Rooms", "Floor inventory", r_floor_inventory, True),
    "room-transfers": ("Rooms", "Room transfer report", r_room_transfers, False),
    "room-missing": ("Rooms", "Missing room equipment", r_room_missing, True),
    "room-status": ("Rooms", "Room equipment status", r_room_status, True),
    "room-comparison": ("Rooms", "Room inventory comparison (expected vs actual)", r_room_comparison, True),
    "dept-summary": ("Departments", "Department inventory, asset count and value", r_dept_summary, True),
    "dept-transfers": ("Departments", "Department transfers", r_dept_transfers, True),
    "dept-maintenance": ("Departments", "Department maintenance", r_dept_maintenance, True),
    "dept-disposal": ("Departments", "Department disposal", r_dept_disposal, True),
    "dept-missing": ("Departments", "Department missing assets", r_dept_missing, True),
    "dept-inspection": ("Departments", "Department inspection results", r_dept_inspection, True),
})


# ---------------------------------------------------------------- purchasing (property-wide users only)
def _purchase_guard():
    from flask import abort
    from ..security import purchase_scope
    if not purchase_scope()[0]:
        abort(403)


def _purchase_filter(a):
    from ..security import purchase_scope
    w, p = ["p.status='Recorded'"], []
    dept = purchase_scope()[1]
    if dept is not None:            # department-limited users: only purchases made for their own department
        w.append("p.department_id=?"); p.append(dept)
    if (a.get("supplier") or "").strip():
        w.append("p.supplier=? COLLATE NOCASE"); p.append(a["supplier"].strip())
    if (a.get("date_from") or "").strip():
        w.append("p.purchase_date>=?"); p.append(a["date_from"])
    if (a.get("date_to") or "").strip():
        w.append("p.purchase_date<=?"); p.append(a["date_to"])
    return " AND ".join(w), p


def r_purchase_register(d, a):
    _purchase_guard()
    W, p = _purchase_filter(a)
    cols = [("Purchase no.", "n", "text"), ("Date", "d", "date"), ("Department", "dp", "text"), ("Supplier", "s", "text"), ("PO no.", "po", "text"), ("Invoice / DR", "inv", "text"),
            ("Items", "l", "int"), ("Assets", "u", "int"), ("Total (PHP)", "t", "money"), ("Entered by", "by", "text")]
    rows = [[r["purchase_no"], r["purchase_date"], r["department"], r["supplier"], r["po_no"], r["invoice_no"], r["line_count"], r["unit_count"], r["total_cost"], r["created_by"]]
            for r in d.all("SELECT p.*, dp.name AS department FROM purchases p LEFT JOIN departments dp ON dp.id=p.department_id WHERE " + W + " ORDER BY p.purchase_date DESC, p.id DESC", p)]
    return cols, rows, _tot(cols, rows)


def r_purchases_by_supplier(d, a):
    _purchase_guard()
    W, p = _purchase_filter(a)
    cols = [("Supplier", "s", "text"), ("Purchases", "n", "int"), ("Assets", "u", "int"), ("Total (PHP)", "t", "money")]
    rows = [[r[0], r[1], r[2], r[3]] for r in d.all("SELECT supplier, COUNT(*), SUM(unit_count), SUM(total_cost) FROM purchases p WHERE " + W + " GROUP BY supplier COLLATE NOCASE ORDER BY 4 DESC", p)]
    return cols, rows, _tot(cols, rows)


def r_purchased_items(d, a):
    _purchase_guard()
    W, p = _purchase_filter(a)
    cols = [("Purchase no.", "n", "text"), ("Date", "d", "date"), ("Supplier", "s", "text"), ("Item", "i", "text"), ("Category", "c", "text"), ("Qty", "q", "int"),
            ("Unit cost", "u", "money"), ("Line total (PHP)", "t", "money")]
    rows = [[r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7]] for r in d.all(
        "SELECT p.purchase_no, p.purchase_date, p.supplier, l.item_name, c.name, l.quantity, l.unit_cost, l.quantity*l.unit_cost FROM purchase_lines l "
        "JOIN purchases p ON p.id=l.purchase_id LEFT JOIN categories c ON c.id=l.category_id WHERE " + W + " ORDER BY p.purchase_date DESC, p.id DESC, l.line_no", p)]
    return cols, rows, _tot(cols, rows)


REPORTS.update({
    "purchase-register": ("Purchasing", "Purchase register", r_purchase_register, True),
    "purchases-by-supplier": ("Purchasing", "Purchases by supplier", r_purchases_by_supplier, True),
    "purchased-items": ("Purchasing", "Purchased items (every line)", r_purchased_items, True),
})


# ---------------------------------------------------------------- QR scanning and room verification audit reports
def r_qr_activity(d, args):
    from ..security import scope_clause
    scope, sp = scope_clause("a", "view")
    where = ["1=1"]
    params = []
    if scope:
        where.append(scope); params.extend(sp)
    if (args.get("date_from") or "").strip():
        where.append("q.created_at>=?"); params.append(args["date_from"])
    if (args.get("date_to") or "").strip():
        where.append("q.created_at<?"); params.append(args["date_to"] + "T23:59:59")
    cols = [("Date / time", "dt", "text"), ("User", "u", "text"), ("Asset ID", "id", "text"),
            ("Action", "ac", "text"), ("Location", "loc", "text"), ("Department", "dep", "text"),
            ("Previous values", "pv", "text"), ("New values", "nv", "text"), ("Remarks", "rm", "text")]
    rows = [[r["created_at"], r["username"], r["asset_id"], r["action"], r["location"], r["department"],
             r["previous_values"], r["new_values"], r["remarks"]] for r in d.all(
        "SELECT q.* FROM qr_activity q JOIN assets a ON a.id=q.asset_row_id WHERE " + " AND ".join(where) +
        " ORDER BY q.id DESC LIMIT 10000", params)]
    return cols, rows, _tot(cols, rows)


def r_room_qr_verification(d, args):
    from ..security import scope_clause
    scope, sp = scope_clause("a", "inspect")
    filt = (" AND " + scope) if scope else ""
    cols = [("Session", "s", "text"), ("Room", "r", "text"), ("Floor", "f", "text"),
            ("Inspector", "i", "text"), ("Started", "st", "text"), ("Completed", "co", "text"),
            ("Expected", "e", "int"), ("Verified", "v", "int"), ("Incorrectly located", "w", "int"),
            ("Unexpected", "u", "int"), ("Missing", "m", "int"), ("Status", "ss", "text")]
    rows = []
    sessions = d.all("SELECT s.*,r.room_no,r.floor FROM room_qr_sessions s JOIN rooms r ON r.id=s.room_id ORDER BY s.id DESC LIMIT 2000")
    for s in sessions:
        expected = d.val("SELECT COUNT(*) FROM room_qr_expected x JOIN assets a ON a.id=x.asset_id WHERE x.session_id=? AND a.archived=0" + filt, [s["id"]] + sp)
        counts = {r["result"]: r["n"] for r in d.all(
            "SELECT q.result,COUNT(*) n FROM room_qr_scans q JOIN assets a ON a.id=q.asset_id WHERE q.session_id=?" + filt + " GROUP BY q.result",
            [s["id"]] + sp)}
        # Hide sessions with no visible inventory from a department-scoped user.
        if not expected and not sum(counts.values()):
            continue
        verified = counts.get("Verified", 0)
        wrong = counts.get("Incorrectly located", 0)
        unexpected = counts.get("Unexpected", 0)
        missing = max(0, expected - verified - wrong)
        rows.append([s["id"], s["room_no"], s["floor"], s["inspector_name"], s["created_at"], s["closed_at"],
                     expected, verified, wrong, unexpected, missing, s["status"]])
    return cols, rows, _tot(cols, rows)


REPORTS.update({
    "qr-activity": ("Inventory control", "QR scanning activity", r_qr_activity, True),
    "room-qr-verification": ("Inventory control", "Room QR verification sessions", r_room_qr_verification, True),
})


def r_department_qr_verification(d, args):
    from ..security import unrestricted
    cols = [("Session", "s", "text"), ("Department", "d", "text"), ("Inspector", "i", "text"),
            ("Started", "st", "text"), ("Completed", "co", "text"), ("Expected", "e", "int"),
            ("Verified", "v", "int"), ("Unexpected", "u", "int"), ("Missing", "m", "int"), ("Status", "ss", "text")]
    rows = []
    sql = """SELECT s.*,dp.name AS department FROM department_qr_sessions s
             JOIN departments dp ON dp.id=s.department_id"""
    params = []
    if not unrestricted():
        sql += " WHERE s.department_id=?"
        from flask import g
        params.append(g.user["department_id"])
    sql += " ORDER BY s.id DESC LIMIT 2000"
    for s in d.all(sql, params):
        expected = d.val("SELECT COUNT(*) FROM department_qr_expected WHERE session_id=?", (s["id"],))
        counts = {r["result"]: r["n"] for r in d.all(
            "SELECT result,COUNT(*) n FROM department_qr_scans WHERE session_id=? GROUP BY result", (s["id"],))}
        verified, unexpected = counts.get("Verified", 0), counts.get("Unexpected", 0)
        rows.append([s["id"], s["department"], s["inspector_name"], s["created_at"], s["closed_at"],
                     expected, verified, unexpected, max(0, expected - verified), s["status"]])
    return cols, rows, _tot(cols, rows)


REPORTS.update({
    "department-qr-verification": ("Inventory control", "Department QR verification sessions", r_department_qr_verification, True),
})


# ---------------------------------------------------------------- administration reports (permission-gated INSIDE the report as well as in the menu)
REPORT_PERMS = {"user-activity": "audit", "login-history": "security", "permission-changes": "security", "approvals-history": "approvals"}


def _date_range(args, col, params, where):
    if (args.get("date_from") or "").strip():
        where.append("%s>=?" % col); params.append(args["date_from"])
    if (args.get("date_to") or "").strip():
        where.append("%s<?" % col); params.append(args["date_to"] + " 23:59:59")


def r_user_activity(d, args):
    """Who did what, from the tamper-evident audit trail: one row per user and action type, with first/last time."""
    where, params = ["1=1"], []
    _date_range(args, "ts", params, where)
    if (args.get("user") or "").strip():
        where.append("user LIKE ?"); params.append("%" + args["user"].strip() + "%")
    rows = d.all("SELECT user, module, action, COUNT(*) AS n, MIN(ts) AS first, MAX(ts) AS last FROM audit_log WHERE %s GROUP BY user, module, action ORDER BY user, n DESC" % " AND ".join(where), params)
    cols = [("User", "u", "text"), ("Module", "m", "text"), ("Action", "a", "text"), ("Times", "n", "int"), ("First", "f", "text"), ("Last", "l", "text")]
    return cols, [[r["user"], r["module"], r["action"], r["n"], r["first"], r["last"]] for r in rows], (["TOTAL", None, None, sum(r["n"] for r in rows), None, None] if rows else None)


def r_login_history(d, args):
    where, params = ["event_type IN ('login_success','login_failure','login_locked','login_blocked','mfa_failure','mfa_success','logout','session_revoked','new_device')"], []
    _date_range(args, "ts", params, where)
    if (args.get("user") or "").strip():
        where.append("username LIKE ?"); params.append("%" + args["user"].strip() + "%")
    rows = d.all("SELECT ts, username, event_type, severity, ip, detail FROM security_events WHERE %s ORDER BY id DESC LIMIT 5000" % " AND ".join(where), params)
    cols = [("When", "t", "text"), ("Account", "u", "text"), ("Event", "e", "text"), ("Severity", "s", "text"), ("Address", "i", "text"), ("Detail", "d", "text")]
    return cols, [[r["ts"], r["username"], r["event_type"].replace("_", " "), r["severity"], r["ip"], r["detail"]] for r in rows], None


def r_permission_changes(d, args):
    where, params = ["1=1"], []
    _date_range(args, "ts", params, where)
    rows = d.all("SELECT ts, actor, change_type, target_name, detail FROM permission_changes WHERE %s ORDER BY id DESC LIMIT 5000" % " AND ".join(where), params)
    cols = [("When", "t", "text"), ("Changed by", "a", "text"), ("Change", "c", "text"), ("Subject", "s", "text"), ("Detail", "d", "text")]
    return cols, [[r["ts"], r["actor"], r["change_type"], r["target_name"], r["detail"]] for r in rows], None


def r_approvals_history(d, args):
    from ..routes.approvals import _visible_clause
    vis, vp = _visible_clause()
    where, params = [vis], list(vp)
    _date_range(args, "requested_at", params, where)
    rows = d.all("SELECT ref_no, kind, title, requested_by, requested_at, status, decided_by, decided_at, decision_note FROM approvals WHERE %s ORDER BY id DESC LIMIT 5000" % " AND ".join(where), params)
    cols = [("Ref", "r", "text"), ("Type", "k", "text"), ("Request", "t", "text"), ("Requested by", "b", "text"), ("Requested", "q", "text"), ("Status", "s", "text"), ("Decided by", "d", "text"), ("Decided", "x", "text"), ("Note", "n", "text")]
    return cols, [[r["ref_no"], r["kind"].replace("_", " "), r["title"], r["requested_by"], r["requested_at"], r["status"], r["decided_by"], r["decided_at"], r["decision_note"]] for r in rows], None


REPORTS.update({
    "user-activity": ("Audit and security", "User activity (from the audit trail)", r_user_activity, True),
    "login-history": ("Audit and security", "Sign-in history", r_login_history, True),
    "permission-changes": ("Audit and security", "Role and permission changes", r_permission_changes, True),
    "approvals-history": ("Audit and security", "Two-person approvals", r_approvals_history, True),
})
