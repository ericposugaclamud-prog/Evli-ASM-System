import csv
import io

from flask import (Blueprint, Response, abort, current_app, flash, g, jsonify, redirect, render_template, request,
                   send_file, url_for)

from ..constants import (CONDITIONS, DISPOSAL_METHODS, DISPOSAL_REASONS, INACTIVE_STATUSES, INSPECTION_CONDITIONS,
                         MAINT_STATUSES, MAINT_TYPES, PRIORITIES, STATUSES, VERIFICATIONS)
from ..db import audit, get_db, get_setting, next_doc_no, now, today
from ..security import perm_required, add_scope, require_asset, scope_sql, unrestricted
from ..services import assets as asvc
from ..services import pdfs
from ..services.common import clean, masters, paginate, to_date, to_float, to_int
from ..services import mail
from ..services.files import attachments_for, save_uploads

bp = Blueprint("workflow", __name__)


@bp.before_request
def _inventory_is_property_wide():
    """Physical-inventory sessions count assets property-wide. Department-limited users use Room inspections instead."""
    if (request.endpoint or "").startswith("workflow.inventory") and getattr(g, "user", None) is not None and not unrestricted():
        from ..security import log_denied
        log_denied("property-wide inventory session refused for a department-limited user")
        abort(403)


def _asset_or_404(d, key, action="view"):
    a = asvc.find_asset(d, asvc.extract_asset_key(key))
    if not a:
        raise ValueError("No asset found for '%s'. Pick one from the list or scan its tag." % (key or ""))
    require_asset(a, action)         # server-side: department / grant + permission level for this exact action
    return a


def _asset_choices(d, limit=2000, action="view"):
    ss, sp = scope_sql("assets", action)
    return d.all("SELECT asset_id, name FROM assets WHERE archived=0" + ss + " ORDER BY asset_id LIMIT ?", sp + [limit])


def _active_only(a):
    if a["status"] in INACTIVE_STATUSES or a["archived"]:
        raise ValueError("%s is %s and can no longer be assigned or moved. An administrator can reinstate it from the asset's edit page." %
                         (a["asset_id"], "archived" if a["archived"] else a["status"].lower()))


def _paged(d, sql_from, params, order, page):
    total = d.val("SELECT COUNT(*) " + sql_from, params)
    page, pages = paginate(total, page, 25)
    return total, page, pages, 25, (page - 1) * 25


# =========================================================== ASSIGNMENTS
@bp.route("/assignments")
def assignments():
    d = get_db()
    where, params = ["1=1"], []
    add_scope(where, params, "a")
    q = (request.args.get("q") or "").strip()
    if q:
        where.append("(a.asset_id LIKE ? OR a.name LIKE ? OR ne.full_name LIKE ? OR pe.full_name LIKE ?)")
        params += ["%" + q + "%"] * 4
    if request.args.get("action"):
        where.append("s.action=?")
        params.append(request.args["action"])
    frm = ("FROM assignments s JOIN assets a ON a.id=s.asset_id LEFT JOIN employees ne ON ne.id=s.new_employee_id "
           "LEFT JOIN employees pe ON pe.id=s.prev_employee_id WHERE " + " AND ".join(where))
    total, page, pages, per, off = _paged(d, frm, params, "", to_int(request.args.get("page")) or 1)
    rows = d.all("SELECT s.*, a.asset_id AS code, a.name AS aname, ne.full_name AS ne, pe.full_name AS pe, "
                 "(SELECT name FROM departments WHERE id=s.department_id) AS dept, (SELECT label FROM locations WHERE id=s.location_id) AS loc " +
                 frm + " ORDER BY s.id DESC LIMIT ? OFFSET ?", params + [per, off])
    return render_template("workflow/assignments.html", rows=rows, total=total, page=page, pages=pages, args=request.args)


@bp.route("/assignments/new", methods=["GET", "POST"])
@perm_required("assign")
def assignment_new():
    d = get_db()
    ctx = dict(m=masters(d), choices=_asset_choices(d, action="transfer"), pre=request.values.get("asset", ""), today=today())
    if request.method == "POST":
        try:
            a = _asset_or_404(d, request.form.get("asset"), "transfer")
            _active_only(a)
            action = request.form.get("action")
            if action not in ("Assign", "Reassign", "Return"):
                raise ValueError("Choose what to do: assign, reassign or return.")
            when = to_date(request.form.get("date"), "Date") or today()
            remarks = clean(request.form.get("remarks"), 1000)
            emp, dept, loc = (to_int(request.form.get(k)) for k in ("employee_id", "department_id", "location_id"))
            status = a["status"]
            if action == "Return":
                emp, custodian = None, None
                dept = dept or a["department_id"]
                loc = loc or a["location_id"]
                status = "Available" if a["status"] in ("Assigned", "In Use") else a["status"]
            else:
                if not (emp or dept or loc):
                    raise ValueError("Choose an employee, a department or a location to assign the asset to.")
                if action == "Reassign" and emp == a["employee_id"] and dept == a["department_id"] and loc == a["location_id"]:
                    raise ValueError("Nothing would change: the selected accountability matches the current one.")
                if emp and not dept:
                    dept = d.val("SELECT department_id FROM employees WHERE id=?", (emp,)) or a["department_id"]
                dept = dept or a["department_id"]
                loc = loc or a["location_id"]
                if emp and status == "Available":
                    status = "Assigned"
                if not emp and status in ("Assigned", "In Use"):
                    status = "Available"
            with d.tx():
                d.run("INSERT INTO assignments(asset_id,action,prev_employee_id,new_employee_id,prev_department_id,department_id,prev_location_id,location_id,"
                      "assigned_date,assigned_by,remarks,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                      (a["id"], action, a["employee_id"], emp, a["department_id"], dept, a["location_id"], loc, when, g.user["username"], remarks, now()))
                d.run("UPDATE assets SET employee_id=?, department_id=?, location_id=?, assigned_date=?, status=?, updated_at=?, updated_by=? WHERE id=?",
                      (emp, dept, loc, when if emp else None, status, now(), g.user["username"], a["id"]))
                audit("Asset " + action.lower(), "Assignments", a["asset_id"], "from emp#%s to emp#%s; dept#%s; loc#%s" % (a["employee_id"], emp, dept, loc))
            mail.notify("asset_assigned", "%s: %s" % (action, a["asset_id"]), "%s was recorded for %s - %s by %s." % (action, a["asset_id"], a["name"], g.user["username"]))
            flash("%s recorded for %s." % (action, a["asset_id"]), "ok")
            return redirect(url_for("assets.detail", key=a["asset_id"]) + "#history")
        except ValueError as e:
            flash(str(e), "error")
            ctx["pre"] = request.form.get("asset", "")
    return render_template("workflow/assignment_form.html", **ctx)


# =========================================================== TRANSFERS
@bp.route("/transfers")
def transfers():
    d = get_db()
    where, params = ["1=1"], []
    add_scope(where, params, "a")
    q = (request.args.get("q") or "").strip()
    if q:
        where.append("(a.asset_id LIKE ? OR a.name LIKE ? OR t.reason LIKE ?)")
        params += ["%" + q + "%"] * 3
    frm = "FROM transfers t JOIN assets a ON a.id=t.asset_id WHERE " + " AND ".join(where)
    total, page, pages, per, off = _paged(d, frm, params, "", to_int(request.args.get("page")) or 1)
    L = "(SELECT label FROM locations WHERE id=%s)"
    E = "(SELECT full_name FROM employees WHERE id=%s)"
    Dp = "(SELECT name FROM departments WHERE id=%s)"
    rows = d.all("SELECT t.*, a.asset_id AS code, a.name AS aname, %s AS pl, %s AS nl, %s AS pe, %s AS ne, %s AS pd, %s AS nd " %
                 (L % "t.prev_location_id", L % "t.new_location_id", E % "t.prev_employee_id", E % "t.new_employee_id",
                  Dp % "t.prev_department_id", Dp % "t.new_department_id") + frm + " ORDER BY t.id DESC LIMIT ? OFFSET ?", params + [per, off])
    return render_template("workflow/transfers.html", rows=rows, total=total, page=page, pages=pages, args=request.args)


def apply_transfer(d, a, new_loc, new_dept, new_emp, when, authorized, reason, remarks, actor=None):
    """Caller must hold a transaction. Records transfer (+ assignment history when accountability changes).
    `actor` is the user the history names (the person who requested it); default = the signed-in user."""
    actor = actor or g.user["username"]
    new_loc = new_loc or a["location_id"]
    new_dept = new_dept or a["department_id"]
    emp_changed = new_emp is not None and new_emp != a["employee_id"]
    emp = new_emp if new_emp is not None else a["employee_id"]
    d.run("INSERT INTO transfers(asset_id,prev_location_id,new_location_id,prev_employee_id,new_employee_id,prev_department_id,new_department_id,"
          "transfer_date,authorized_by,reason,remarks,created_by,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
          (a["id"], a["location_id"], new_loc, a["employee_id"], emp, a["department_id"], new_dept, when, authorized, reason, remarks, actor, now()))
    if emp_changed:
        d.run("INSERT INTO assignments(asset_id,action,prev_employee_id,new_employee_id,prev_department_id,department_id,prev_location_id,location_id,assigned_date,assigned_by,remarks,created_at)"
              " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (a["id"], "Transfer of accountability", a["employee_id"], emp, a["department_id"], new_dept, a["location_id"], new_loc,
                                                    when, actor, "Via transfer: " + (reason or ""), now()))
    status = a["status"]
    if emp_changed and emp and status == "Available":
        status = "Assigned"
    d.run("UPDATE assets SET location_id=?, department_id=?, employee_id=?, assigned_date=?, status=?, updated_at=?, updated_by=? WHERE id=?",
          (new_loc, new_dept, emp, when if emp_changed else a["assigned_date"], status, now(), actor, a["id"]))


@bp.route("/transfers/new", methods=["GET", "POST"])
@perm_required("transfer")
def transfer_new():
    d = get_db()
    ctx = dict(m=masters(d), choices=_asset_choices(d, action="transfer"), pre=request.values.get("asset", ""), today=today(), user_name=g.user["full_name"])
    if request.method == "POST":
        try:
            a = _asset_or_404(d, request.form.get("asset"), "transfer")
            _active_only(a)
            loc, dept, emp = (to_int(request.form.get(k)) for k in ("location_id", "department_id", "employee_id"))
            reason = clean(request.form.get("reason"), 500)
            if not reason:
                raise ValueError("Please give the reason for the transfer.")
            auth = clean(request.form.get("authorized_by"), 200)
            if not auth:
                raise ValueError("Enter who authorized this transfer.")
            same_loc = loc in (None, a["location_id"])
            same_dept = dept in (None, a["department_id"])
            same_emp = emp is None or emp == a["employee_id"]
            if same_loc and same_dept and same_emp:
                raise ValueError("Nothing would change. Choose a different location, department or accountable person.")
            when = to_date(request.form.get("date"), "Transfer date") or today()
            from ..services import approvals as apr
            if dept is not None and dept != a["department_id"] and apr.setting_on("transfer_cross_dept"):
                # moving equipment to ANOTHER department is a sensitive transaction: it waits for a second person's approval
                dname = lambda i: d.val("SELECT name FROM departments WHERE id=?", (i,)) or "-"
                try:
                    with d.tx():
                        aid, ref = apr.request_approval(d, "transfer_cross_dept", "Transfer %s to %s" % (a["asset_id"], dname(dept)),
                                                        "%s (%s): %s -> %s. Reason: %s" % (a["asset_id"], a["name"], dname(a["department_id"]), dname(dept), reason),
                                                        "asset", a["id"], a["department_id"],
                                                        dict(location_id=loc, department_id=dept, employee_id=emp, date=when, reason=reason, remarks=clean(request.form.get("remarks"), 1000),
                                                             from_department_id=a["department_id"], asset_version=a["version"], authorized_by=auth))
                except apr.ApprovalError as e:
                    raise ValueError(str(e))
                flash("Sent for approval (%s). The asset moves only after another authorised person approves." % ref, "ok")
                return redirect(url_for("approvals.detail", aid=aid))
            with d.tx():
                apply_transfer(d, a, loc, dept, emp, when,
                               auth, reason, clean(request.form.get("remarks"), 1000))
                audit("Asset transferred", "Transfers", a["asset_id"], "loc#%s->%s dept#%s->%s emp#%s->%s; %s" % (a["location_id"], loc, a["department_id"], dept, a["employee_id"], emp, reason))
            mail.notify("asset_transferred", "Transfer: %s" % a["asset_id"], "%s - %s was transferred (recorded by %s)." % (a["asset_id"], a["name"], g.user["username"]))
            flash("Transfer recorded for %s." % a["asset_id"], "ok")
            return redirect(url_for("assets.detail", key=a["asset_id"]) + "#history")
        except ValueError as e:
            flash(str(e), "error")
            ctx["pre"] = request.form.get("asset", "")
    return render_template("workflow/transfer_form.html", **ctx)


# =========================================================== INSPECTIONS
@bp.route("/inspections")
def inspections():
    d = get_db()
    where, params = ["1=1"], []
    add_scope(where, params, "a")
    q = (request.args.get("q") or "").strip()
    if q:
        where.append("(i.report_no LIKE ? OR a.asset_id LIKE ? OR a.name LIKE ? OR i.inspector_name LIKE ?)")
        params += ["%" + q + "%"] * 4
    for k, col in (("verification", "i.verification"), ("priority", "i.priority"), ("condition", "i.condition")):
        if request.args.get(k):
            where.append(col + "=?")
            params.append(request.args[k])
    if request.args.get("date_from"):
        where.append("i.inspection_date>=?"); params.append(request.args["date_from"])
    if request.args.get("date_to"):
        where.append("i.inspection_date<=?"); params.append(request.args["date_to"])
    frm = "FROM inspections i JOIN assets a ON a.id=i.asset_id WHERE " + " AND ".join(where)
    total, page, pages, per, off = _paged(d, frm, params, "", to_int(request.args.get("page")) or 1)
    rows = d.all("SELECT i.*, a.asset_id AS code, a.name AS aname " + frm + " ORDER BY i.id DESC LIMIT ? OFFSET ?", params + [per, off])
    ps, pp = scope_sql("a")
    pending = d.val("SELECT COUNT(*) FROM assets a WHERE " + asvc.pending_sql() + ps, pp)
    return render_template("workflow/inspections.html", rows=rows, total=total, page=page, pages=pages, args=request.args, pending=pending,
                           verifs=VERIFICATIONS, priorities=PRIORITIES, conds=INSPECTION_CONDITIONS)


def file_inspection(d, a, name, when, verif, cond, prio, f, found_loc=None):
    """Create a standard inspection record for asset row `a` and apply its effects on condition/status. Caller holds the transaction.
    `f` is a dict-like of optional free-text fields. Returns (inspection id, report no)."""
    no = next_doc_no(d, "inspections", "report_no", "INS")
    snap_loc = d.val("SELECT label FROM locations WHERE id=?", (a["location_id"],))
    cur = d.run("INSERT INTO inspections(report_no,asset_id,inspection_date,inspector_name,inspector_position,office,verification,condition,"
                "physical_condition,functional_condition,observed_issues,defects,missing_parts,recommendations,corrective_actions,priority,"
                "snap_location,snap_accountable,snap_asset_name,snap_property_no,prev_condition,prev_status,created_by,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (no, a["id"], when, name, clean(f.get("inspector_position"), 200), clean(f.get("office"), 200), verif, cond,
                 clean(f.get("physical_condition"), 2000), clean(f.get("functional_condition"), 2000), clean(f.get("observed_issues"), 2000),
                 clean(f.get("defects"), 2000), clean(f.get("missing_parts"), 2000), clean(f.get("recommendations"), 2000),
                 clean(f.get("corrective_actions"), 2000), prio, snap_loc or a["current_location"], a["accountable"], a["name"], a["property_no"],
                 a["condition"], a["status"], g.user["username"], now()))
    iid = cur.lastrowid
    new_status, new_cond = a["status"], a["condition"]
    if verif == "Asset Missing":
        new_status = "Missing"
    else:
        new_cond = cond
        if a["status"] in ("Missing", "Lost"):
            new_status = "Assigned" if a["employee_id"] else "Available"
        if verif == "Asset Under Maintenance":
            new_status = "Under Maintenance"
        if verif == "Asset Not Serviceable" and new_status not in ("Under Maintenance",):
            new_status = "For Repair"
    d.run("UPDATE assets SET condition=?, status=?, last_inspection_date=?, updated_at=?, updated_by=? WHERE id=?",
          (new_cond, new_status, when, now(), g.user["username"], a["id"]))
    if verif != "Asset Missing" and found_loc and found_loc != a["location_id"]:
        apply_transfer(d, d.one("SELECT * FROM assets WHERE id=?", (a["id"],)), found_loc, None, None, when, name,
                       "Found at a different location during inspection " + no, None)
    return iid, no


@bp.route("/inspections/new", methods=["GET", "POST"])
@perm_required("inspect")
def inspection_new():
    d = get_db()
    ctx = dict(m=masters(d), choices=_asset_choices(d, action="inspect"), pre=request.values.get("asset", ""), today=today(), verifs=VERIFICATIONS,
               priorities=PRIORITIES, conds=INSPECTION_CONDITIONS, form=request.form if request.method == "POST" else {})
    if request.method == "POST":
        try:
            a = _asset_or_404(d, request.form.get("asset"), "inspect")
            f = request.form
            when = to_date(f.get("inspection_date"), "Inspection date") or today()
            verif, cond, prio = f.get("verification"), f.get("condition"), f.get("priority") or "Low"
            if verif not in VERIFICATIONS or prio not in PRIORITIES:
                raise ValueError("Choose the verification result and priority.")
            if cond not in INSPECTION_CONDITIONS:
                raise ValueError("Choose a condition rating.")
            if verif == "Asset Damaged" and cond not in ("Poor", "Damaged", "Unserviceable"):
                raise ValueError("An asset reported as damaged should be rated Poor, Damaged or Unserviceable.")
            if verif == "Asset Not Serviceable":
                cond = "Unserviceable"
            name = clean(f.get("inspector_name"), 200)
            if not name:
                raise ValueError("Inspector name is required.")
            found_loc = to_int(f.get("found_location_id"))
            with d.tx():
                iid, no = file_inspection(d, a, name, when, verif, cond, prio, f, found_loc)
                n, errs = save_uploads(d, request.files.getlist("files"), "inspection", iid, g.user["username"])
                audit("Inspection filed", "Inspections", a["asset_id"], "%s: %s / %s / %s priority" % (no, verif, cond, prio))
            for e in errs:
                flash(e, "warn")
            mail.notify("inspection", "Inspection %s completed" % no, "%s - %s inspected: condition %s, verification %s, by %s." % (a["asset_id"], a["name"], cond, verif, g.user["username"]))
            flash("Inspection %s filed for %s." % (no, a["asset_id"]), "ok")
            return redirect(url_for("workflow.inspection_detail", iid=iid))
        except ValueError as e:
            flash(str(e), "error")
            ctx["pre"] = request.form.get("asset", "")
    return render_template("workflow/inspection_form.html", **ctx)


@bp.route("/inspections/<int:iid>")
def inspection_detail(iid):
    d = get_db()
    i = d.one("SELECT * FROM inspections WHERE id=?", (iid,))
    if not i:
        abort(404)
    a = asvc.find_asset(d, str(i["asset_id"]))
    if a is None:
        abort(404)
    return render_template("workflow/inspection_detail.html", i=i, a=a, atts=attachments_for(d, "inspection", iid))


@bp.route("/inspections/<int:iid>/evidence", methods=["POST"])
@perm_required("inspect")
def inspection_evidence(iid):
    d = get_db()
    i = d.one("SELECT * FROM inspections WHERE id=?", (iid,))
    if not i:
        abort(404)
    require_asset(d.one("SELECT * FROM assets WHERE id=?", (i["asset_id"],)), "inspect")
    with d.tx():
        n, errs = save_uploads(d, request.files.getlist("files"), "inspection", iid, g.user["username"])
        if n:
            audit("Evidence added", "Inspections", i["report_no"], "%d file(s)" % n)
    for e in errs:
        flash(e, "warn")
    if n:
        flash("%d file(s) added as evidence. The inspection findings themselves are never changed." % n, "ok")
    return redirect(url_for("workflow.inspection_detail", iid=iid))


@bp.route("/inspections/<int:iid>/pdf")
def inspection_pdf(iid):
    d = get_db()
    i = d.one("SELECT * FROM inspections WHERE id=?", (iid,))
    if not i:
        abort(404)
    a = asvc.find_asset(d, str(i["asset_id"]))
    if a is None:
        abort(404)
    buf = pdfs.inspection_pdf(i, a, get_setting("org_name"), current_app.config["ROOT"], attachments_for(d, "inspection", iid))
    return send_file(buf, mimetype="application/pdf", download_name="%s.pdf" % i["report_no"], as_attachment=request.args.get("dl") == "1")


# =========================================================== MAINTENANCE
def _restore_status_after_maintenance(d, asset_row_id, prev):
    a = d.one("SELECT * FROM assets WHERE id=?", (asset_row_id,))
    still = d.val("SELECT COUNT(*) FROM maintenance WHERE asset_id=? AND status='In Progress'", (asset_row_id,))
    if still or a["status"] not in ("Under Maintenance", "For Repair"):
        return
    target = prev if prev and prev not in ("Under Maintenance", "For Repair") else ("Assigned" if a["employee_id"] else "Available")
    d.run("UPDATE assets SET status=?, updated_at=?, updated_by=? WHERE id=?", (target, now(), g.user["username"], asset_row_id))


@bp.route("/maintenance")
def maintenance():
    d = get_db()
    where, params = ["1=1"], []
    add_scope(where, params, "a")
    q = (request.args.get("q") or "").strip()
    if q:
        where.append("(m.maint_no LIKE ? OR a.asset_id LIKE ? OR a.name LIKE ? OR m.provider LIKE ? OR m.technician LIKE ?)")
        params += ["%" + q + "%"] * 5
    if request.args.get("status"):
        where.append("m.status=?"); params.append(request.args["status"])
    frm = "FROM maintenance m JOIN assets a ON a.id=m.asset_id WHERE " + " AND ".join(where)
    total, page, pages, per, off = _paged(d, frm, params, "", to_int(request.args.get("page")) or 1)
    rows = d.all("SELECT m.*, a.asset_id AS code, a.name AS aname " + frm + " ORDER BY m.id DESC LIMIT ? OFFSET ?", params + [per, off])
    cost = d.val("SELECT COALESCE(SUM(m.cost),0) " + frm + " AND m.status='Completed'", params)
    return render_template("workflow/maintenance.html", rows=rows, total=total, page=page, pages=pages, args=request.args, statuses=MAINT_STATUSES, cost=cost)


def _maint_values(f):
    status = f.get("status") or "Scheduled"
    if status not in MAINT_STATUSES:
        raise ValueError("Choose a valid maintenance status.")
    typ = f.get("maint_type") or "Corrective"
    if typ not in MAINT_TYPES:
        raise ValueError("Choose a maintenance type.")
    md = to_date(f.get("maint_date"), "Maintenance date") or today()
    cd = to_date(f.get("completion_date"), "Completion date")
    if status == "Completed" and not cd:
        cd = today()
    if cd and cd < md:
        raise ValueError("Completion date cannot be before the maintenance date.")
    cost = to_float(f.get("cost"))
    if cost is not None and cost < 0:
        raise ValueError("Cost cannot be negative.")
    rep = to_int(f.get("repeat_days"))
    if rep is not None and not (0 < rep <= 3650):
        raise ValueError("Repeat interval must be between 1 and 3650 days.")
    return dict(maint_type=typ, problem=clean(f.get("problem"), 2000), provider=clean(f.get("provider"), 200), maint_date=md,
                completion_date=cd, cost=cost, technician=clean(f.get("technician"), 200), status=status,
                remarks=clean(f.get("remarks"), 1000), repeat_days=rep)


@bp.route("/maintenance/new", methods=["GET", "POST"])
@perm_required("maintenance")
def maintenance_new():
    d = get_db()
    ctx = dict(choices=_asset_choices(d, action="maintenance"), pre=request.values.get("asset", ""), today=today(), types=MAINT_TYPES, mstatuses=MAINT_STATUSES, mt=None)
    if request.method == "POST":
        try:
            a = _asset_or_404(d, request.form.get("asset"), "maintenance")
            if a["status"] in INACTIVE_STATUSES:
                raise ValueError("%s is %s; maintenance cannot be logged for it." % (a["asset_id"], a["status"].lower()))
            v = _maint_values(request.form)
            with d.tx():
                no = next_doc_no(d, "maintenance", "maint_no", "MNT")
                prev = a["status"]
                cols = list(v) + ["maint_no", "asset_id", "prev_status", "created_by", "created_at"]
                d.run("INSERT INTO maintenance(%s) VALUES(%s)" % (",".join(cols), ",".join("?" * len(cols))),
                      list(v.values()) + [no, a["id"], prev, g.user["username"], now()])
                if v["status"] == "In Progress" and a["status"] not in ("Under Maintenance", "For Repair"):
                    d.run("UPDATE assets SET status='Under Maintenance', updated_at=?, updated_by=? WHERE id=?", (now(), g.user["username"], a["id"]))
                audit("Maintenance logged", "Maintenance", a["asset_id"], "%s %s (%s)" % (no, v["maint_type"], v["status"]))
            mail.notify("maintenance", "Maintenance %s scheduled" % no, "%s recorded for %s - %s." % (no, a["asset_id"], a["name"]))
            flash("Maintenance %s recorded." % no, "ok")
            return redirect(url_for("workflow.maintenance"))
        except ValueError as e:
            flash(str(e), "error")
            ctx["pre"] = request.form.get("asset", "")
            ctx["mt"] = request.form
    return render_template("workflow/maintenance_form.html", **ctx)


@bp.route("/maintenance/<int:mid>/edit", methods=["GET", "POST"])
@perm_required("maintenance")
def maintenance_edit(mid):
    d = get_db()
    m = d.one("SELECT m.*, a.asset_id AS code, a.name AS aname FROM maintenance m JOIN assets a ON a.id=m.asset_id WHERE m.id=?", (mid,))
    if not m:
        abort(404)
    require_asset(d.one("SELECT * FROM assets WHERE id=?", (m["asset_id"],)), "maintenance")
    ctx = dict(choices=[], pre=m["code"], today=today(), types=MAINT_TYPES, mstatuses=MAINT_STATUSES, mt=m, edit=True)
    if request.method == "POST":
        try:
            v = _maint_values(request.form)
            with d.tx():
                sets = ",".join("%s=?" % k for k in v)
                d.run("UPDATE maintenance SET %s WHERE id=?" % sets, list(v.values()) + [mid])
                a = d.one("SELECT * FROM assets WHERE id=?", (m["asset_id"],))
                if v["status"] == "In Progress" and a["status"] not in ("Under Maintenance", "For Repair"):
                    d.run("UPDATE maintenance SET prev_status=? WHERE id=?", (a["status"], mid))
                    d.run("UPDATE assets SET status='Under Maintenance', updated_at=?, updated_by=? WHERE id=?", (now(), g.user["username"], a["id"]))
                if v["status"] in ("Completed", "Cancelled") and m["status"] != v["status"]:
                    _restore_status_after_maintenance(d, a["id"], m["prev_status"])
                if v["status"] == "Completed" and m["status"] != "Completed" and v["repeat_days"]:
                    nxt = d.val("SELECT date(?, ?)", (v["completion_date"], "+%d days" % v["repeat_days"]))
                    no = next_doc_no(d, "maintenance", "maint_no", "MNT")
                    d.run("INSERT INTO maintenance(maint_no,asset_id,maint_type,problem,provider,maint_date,status,remarks,repeat_days,prev_status,created_by,created_at)"
                          " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (no, m["asset_id"], v["maint_type"], v["problem"], v["provider"], nxt, "Scheduled",
                                                              "Auto-scheduled from " + m["maint_no"], v["repeat_days"], m["prev_status"], g.user["username"], now()))
                audit("Maintenance updated", "Maintenance", m["code"], "%s -> %s" % (m["maint_no"], v["status"]))
            flash("Maintenance record updated.", "ok")
            return redirect(url_for("workflow.maintenance"))
        except ValueError as e:
            flash(str(e), "error")
            ctx["mt"] = dict(m) | request.form.to_dict()
    return render_template("workflow/maintenance_form.html", **ctx)


# =========================================================== INVENTORY / STOCKTAKING
def _session_summary(d, sid):
    r = d.one("""SELECT
      SUM(CASE WHEN expected=1 THEN 1 ELSE 0 END) AS expected,
      SUM(CASE WHEN found=1 THEN 1 ELSE 0 END) AS found,
      SUM(CASE WHEN expected=1 AND found=0 THEN 1 ELSE 0 END) AS missing,
      SUM(CASE WHEN found=1 AND expected=0 THEN 1 ELSE 0 END) AS unexpected,
      SUM(CASE WHEN found=1 AND found_condition IN ('Damaged','Unserviceable') THEN 1 ELSE 0 END) AS damaged,
      SUM(CASE WHEN found=1 AND expected=1 AND found_location_id IS NOT NULL AND found_location_id<>COALESCE(exp_location_id,0) THEN 1 ELSE 0 END) AS loc_disc,
      SUM(CASE WHEN found=1 AND expected=1 AND found_employee_id IS NOT NULL AND found_employee_id<>COALESCE(exp_employee_id,0) THEN 1 ELSE 0 END) AS acc_disc,
      SUM(CASE WHEN found=1 AND expected=1 AND found_condition IS NOT NULL AND found_condition<>COALESCE(exp_condition,'') THEN 1 ELSE 0 END) AS cond_disc
      FROM inv_items WHERE session_id=?""", (sid,))
    return {k: (r[k] or 0) for k in r.keys()}


@bp.route("/inventory")
def inventory():
    d = get_db()
    rows = d.all("SELECT s.*, (SELECT label FROM locations WHERE id=s.scope_location_id) AS loc, (SELECT name FROM departments WHERE id=s.scope_department_id) AS dept FROM inv_sessions s ORDER BY id DESC")
    sums = {r["id"]: _session_summary(d, r["id"]) for r in rows}
    return render_template("workflow/inventory.html", rows=rows, sums=sums)


@bp.route("/inventory/new", methods=["GET", "POST"])
@perm_required("inventory")
def inventory_new():
    d = get_db()
    if request.method == "POST":
        name = clean(request.form.get("name"), 200)
        loc, dept, scan_loc = (to_int(request.form.get(k)) for k in ("scope_location_id", "scope_department_id", "scan_location_id"))
        if not name:
            flash("Give the session a name, for example 'Annual count 2026 - Admin Office'.", "error")
        else:
            with d.tx():
                cur = d.run("INSERT INTO inv_sessions(name,scope_location_id,scope_department_id,scan_location_id,notes,created_by,created_at) VALUES(?,?,?,?,?,?,?)",
                            (name, loc, dept, scan_loc or loc, clean(request.form.get("notes"), 1000), g.user["username"], now()))
                sid = cur.lastrowid
                w, p = ["a.archived=0", "a.status NOT IN ('Retired','Disposed')"], []
                if loc:
                    w.append("a.location_id=?"); p.append(loc)
                if dept:
                    w.append("a.department_id=?"); p.append(dept)
                d.run("INSERT INTO inv_items(session_id,asset_id,expected,exp_location_id,exp_employee_id,exp_condition) "
                      "SELECT ?, a.id, 1, a.location_id, a.employee_id, a.condition FROM assets a WHERE " + " AND ".join(w), [sid] + p)
                n = d.val("SELECT COUNT(*) FROM inv_items WHERE session_id=?", (sid,))
                audit("Inventory session created", "Inventory", name, "%d expected assets" % n)
            flash("Session created with %d expected assets." % n, "ok")
            return redirect(url_for("workflow.inventory_detail", sid=sid))
    return render_template("workflow/inventory_form.html", m=masters(d))


@bp.route("/inventory/<int:sid>")
def inventory_detail(sid):
    d = get_db()
    s = d.one("SELECT s.*, (SELECT label FROM locations WHERE id=s.scope_location_id) AS loc, (SELECT label FROM locations WHERE id=s.scan_location_id) AS scanloc, "
              "(SELECT name FROM departments WHERE id=s.scope_department_id) AS dept FROM inv_sessions s WHERE id=?", (sid,))
    if not s:
        abort(404)
    view = request.args.get("view", "all")
    flt = {"found": "AND i.found=1", "missing": "AND i.expected=1 AND i.found=0", "unexpected": "AND i.expected=0",
           "location": "AND i.found=1 AND i.expected=1 AND i.found_location_id IS NOT NULL AND i.found_location_id<>COALESCE(i.exp_location_id,0)",
           "accountability": "AND i.found=1 AND i.expected=1 AND i.found_employee_id IS NOT NULL AND i.found_employee_id<>COALESCE(i.exp_employee_id,0)",
           "condition": "AND i.found=1 AND i.expected=1 AND i.found_condition IS NOT NULL AND i.found_condition<>COALESCE(i.exp_condition,'')",
           "damaged": "AND i.found=1 AND i.found_condition IN ('Damaged','Unserviceable')"}.get(view, "")
    items = d.all("""SELECT i.*, a.asset_id AS code, a.name AS aname,
        (SELECT label FROM locations WHERE id=i.exp_location_id) AS expl, (SELECT label FROM locations WHERE id=i.found_location_id) AS foundl,
        (SELECT full_name FROM employees WHERE id=i.exp_employee_id) AS expe, (SELECT full_name FROM employees WHERE id=i.found_employee_id) AS founde
        FROM inv_items i JOIN assets a ON a.id=i.asset_id WHERE i.session_id=? %s ORDER BY i.found, a.asset_id LIMIT 1000""" % flt, (sid,))
    return render_template("workflow/inventory_detail.html", s=s, items=items, sm=_session_summary(d, sid), view=view, m=masters(d), conds=CONDITIONS)


@bp.route("/inventory/<int:sid>/scan", methods=["POST"])
@perm_required("inventory")
def inventory_scan(sid):
    d = get_db()
    s = d.one("SELECT * FROM inv_sessions WHERE id=?", (sid,))
    wants_json = request.headers.get("X-Requested-With") == "fetch"

    def reply(ok, msg, code=200):
        if wants_json:
            return jsonify(ok=ok, message=msg), code
        flash(msg, "ok" if ok else "error")
        return redirect(url_for("workflow.inventory_detail", sid=sid))
    if not s:
        abort(404)
    if s["status"] != "Open":
        return reply(False, "This session is closed.", 409)
    a = asvc.find_asset(d, asvc.extract_asset_key(request.form.get("code")))
    if not a:
        return reply(False, "No asset matches '%s'." % (request.form.get("code") or ""), 404)
    require_asset(a, "view")
    loc = to_int(request.form.get("location_id")) or s["scan_location_id"]
    emp = to_int(request.form.get("employee_id"))
    cond = request.form.get("condition") or None
    if cond and cond not in CONDITIONS:
        cond = None
    with d.tx():
        it = d.one("SELECT * FROM inv_items WHERE session_id=? AND asset_id=?", (sid, a["id"]))
        if not it:
            d.run("INSERT INTO inv_items(session_id,asset_id,expected,exp_location_id,exp_employee_id,exp_condition) VALUES(?,?,0,?,?,?)",
                  (sid, a["id"], a["location_id"], a["employee_id"], a["condition"]))
        d.run("UPDATE inv_items SET found=1, found_at=?, found_by=?, found_location_id=?, found_employee_id=?, found_condition=? WHERE session_id=? AND asset_id=?",
              (now(), g.user["username"], loc, emp, cond, sid, a["id"]))
        audit("Inventory scan", "Inventory", s["name"], a["asset_id"])
        d.run("""INSERT INTO qr_activity(user_id,username,asset_row_id,asset_id,action,location,department,remarks,created_at,ip)
                 VALUES(?,?,?,?,?,?,?,?,?,?)""",
              (g.user["id"], g.user["username"], a["id"], a["asset_id"], "Inventory QR/ID scan",
               d.val("SELECT label FROM locations WHERE id=?", (loc,)) if loc else (a["location"] if "location" in a.keys() else ""),
               a["department"] if "department" in a.keys() else "",
               "Inventory session %s" % sid, now(), request.remote_addr or ""))
    note = "" if it else " (not expected in this session - added as unexpected)"
    if it and loc and it["exp_location_id"] and loc != it["exp_location_id"]:
        note = " - location differs from the register"
    return reply(True, "Found: %s - %s%s" % (a["asset_id"], a["name"], note))


@bp.route("/inventory/<int:sid>/item/<int:iid>/unfound", methods=["POST"])
@perm_required("inventory")
def inventory_unfound(sid, iid):
    d = get_db()
    s = d.one("SELECT * FROM inv_sessions WHERE id=?", (sid,))
    if not s or s["status"] != "Open":
        abort(409)
    with d.tx():
        d.run("UPDATE inv_items SET found=0, found_at=NULL, found_by=NULL, found_location_id=NULL, found_employee_id=NULL, found_condition=NULL WHERE id=? AND session_id=?", (iid, sid))
        audit("Inventory scan reverted", "Inventory", s["name"], "item #%d" % iid)
    return redirect(url_for("workflow.inventory_detail", sid=sid, view=request.args.get("view", "all")))


@bp.route("/inventory/<int:sid>/close", methods=["POST"])
@perm_required("inventory")
def inventory_close(sid):
    d = get_db()
    s = d.one("SELECT * FROM inv_sessions WHERE id=?", (sid,))
    if not s or s["status"] != "Open":
        abort(409)
    flag = request.form.get("flag_missing") == "1"
    n = 0
    with d.tx():
        if flag:
            miss = d.all("SELECT a.id, a.asset_id FROM inv_items i JOIN assets a ON a.id=i.asset_id WHERE i.session_id=? AND i.expected=1 AND i.found=0 AND a.status NOT IN ('Missing','Lost','Retired','Disposed')", (sid,))
            for r in miss:
                d.run("UPDATE assets SET status='Missing', updated_at=?, updated_by=? WHERE id=?", (now(), g.user["username"], r["id"]))
                audit("Flagged missing by inventory", "Assets", r["asset_id"], s["name"])
                n += 1
        d.run("UPDATE inv_sessions SET status='Closed', closed_at=?, closed_by=? WHERE id=?", (now(), g.user["username"], sid))
        audit("Inventory session closed", "Inventory", s["name"], "flagged %d missing" % n)
    flash("Session closed%s." % (" and %d unfound asset(s) flagged as Missing" % n if flag else ""), "ok")
    return redirect(url_for("workflow.inventory_detail", sid=sid))


@bp.route("/inventory/<int:sid>/export.csv")
def inventory_export(sid):
    d = get_db()
    s = d.one("SELECT * FROM inv_sessions WHERE id=?", (sid,))
    if not s:
        abort(404)
    rows = d.all("""SELECT a.asset_id, a.name, i.expected, i.found, i.found_at, i.found_by,
        (SELECT label FROM locations WHERE id=i.exp_location_id) AS expl, (SELECT label FROM locations WHERE id=i.found_location_id) AS foundl,
        (SELECT full_name FROM employees WHERE id=i.exp_employee_id) AS expe, (SELECT full_name FROM employees WHERE id=i.found_employee_id) AS founde,
        i.exp_condition, i.found_condition FROM inv_items i JOIN assets a ON a.id=i.asset_id WHERE i.session_id=? ORDER BY a.asset_id""", (sid,))
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Asset ID", "Name", "Expected", "Found", "Found at", "Found by", "Expected location", "Found location", "Expected holder", "Found holder", "Expected condition", "Found condition"])
    for r in rows:
        w.writerow([r["asset_id"], r["name"], "Yes" if r["expected"] else "No", "Yes" if r["found"] else "No", r["found_at"] or "", r["found_by"] or "",
                    r["expl"] or "", r["foundl"] or "", r["expe"] or "", r["founde"] or "", r["exp_condition"] or "", r["found_condition"] or ""])
    return Response("\ufeff" + out.getvalue(), mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=inventory-session-%d.csv" % sid})
