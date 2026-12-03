"""Purchases: the single entry point for new equipment. Recording a purchase creates the assets and their inventory numbers."""
import csv
import io
import json
import os
from functools import wraps

from flask import (Blueprint, Response, abort, current_app, flash, g, redirect, render_template, request, send_file, url_for)

from ..db import audit, get_db, get_setting, now
from ..constants import PURCHASE_DEPT_ROLES
from ..security import role_dept_scoped
from ..security import log_denied, perm_required, purchase_scope, purchase_visible, unrestricted
from ..services import mail
from ..services import purchasing as pu
from ..services.common import clean, masters, paginate, to_int
from ..services.files import attachments_for, save_uploads

bp = Blueprint("purchases", __name__)


def view_required(fn):
    """Purchase records show costs and suppliers: property-wide users see all of them, everyone else only purchases made for their own department."""
    @wraps(fn)
    def wrapper(*a, **kw):
        ok, _dept = purchase_scope()
        if not ok:
            if getattr(g, "user", None):
                log_denied("purchase register refused")
            abort(403)
        return fn(*a, **kw)
    return wrapper


def _fixed(d):
    """(department id, name) when the signed-in user may only buy for their own department (Purchasing Officer), else None."""
    u = g.user
    if (u["role"] in PURCHASE_DEPT_ROLES or role_dept_scoped(u["role"])) and not unrestricted():
        row = d.one("SELECT id, name FROM departments WHERE id=?", (u["department_id"],)) if u["department_id"] else None
        if not row:
            abort(403)
        return (row["id"], row["name"])
    return None


def _dept_clause(alias="p"):
    ok, dept = purchase_scope()
    return ((" AND %s.department_id=?" % alias, [dept]) if dept is not None else ("", []))


def _suppliers(d):
    dc, dp = _dept_clause("purchases")
    return [r[0] for r in d.all("SELECT DISTINCT supplier FROM purchases WHERE supplier<>''" + dc + " ORDER BY supplier COLLATE NOCASE LIMIT 500", dp)]


def _get(d, pid):
    p = d.one("SELECT * FROM purchases WHERE id=?", (pid,))
    if not p or not purchase_visible(p):
        abort(404)
    return p


# ------------------------------------------------------------------ list
@bp.route("/purchases")
@view_required
def index():
    d = get_db()
    a = request.args
    where, params = [], []
    q = (a.get("q") or "").strip()
    if q:
        like = "%" + q.replace("%", "").replace("_", "") + "%"
        where.append("(p.purchase_no LIKE ? OR p.po_no LIKE ? OR p.invoice_no LIKE ? OR p.supplier LIKE ? OR EXISTS (SELECT 1 FROM purchase_lines l WHERE l.purchase_id=p.id AND (l.item_name LIKE ? OR l.brand LIKE ? OR l.model LIKE ?)))")
        params += [like] * 7
    if (a.get("supplier") or "").strip():
        where.append("p.supplier=? COLLATE NOCASE")
        params.append(a["supplier"].strip())
    if (a.get("date_from") or "").strip():
        where.append("p.purchase_date>=?")
        params.append(a["date_from"])
    if (a.get("date_to") or "").strip():
        where.append("p.purchase_date<=?")
        params.append(a["date_to"])
    if a.get("status") in ("Recorded", "Voided"):
        where.append("p.status=?")
        params.append(a["status"])
    dc, dp = _dept_clause("p")
    if dc:
        where.append(dc[5:])
        params += dp
    dep = to_int(a.get("department_id"))
    if dep is not None:
        where.append("p.department_id=?")
        params.append(dep)
    W = (" WHERE " + " AND ".join(where)) if where else ""
    total = d.val("SELECT COUNT(*) FROM purchases p" + W, params)
    page, pages = paginate(total, to_int(a.get("page")) or 1, 25)
    rows = d.all("SELECT p.*, dp.name AS department FROM purchases p LEFT JOIN departments dp ON dp.id=p.department_id" + W + " ORDER BY p.purchase_date DESC, p.id DESC LIMIT 25 OFFSET ?", params + [(page - 1) * 25])
    sums = d.one("SELECT COUNT(*) n, COALESCE(SUM(unit_count),0) u, COALESCE(SUM(total_cost),0) c FROM purchases p" + (W + " AND " if W else " WHERE ") + "p.status='Recorded'", params)
    qs = {k: v for k, v in a.items() if k != "page"}
    return render_template("purchases/index.html", rows=rows, total=total, page=page, pages=pages, args=a, qs=qs, sums=sums, suppliers=_suppliers(d), m=masters(d), all_depts=purchase_scope()[1] is None)


# ------------------------------------------------------------------ new
def _blank_row():
    return {"item_name": "", "category": "", "brand": "", "model": "", "quantity": "1", "unit_cost": "", "serials": "", "warranty_expiry": "", "description": "", "remarks": ""}


def _rows_from_form(form):
    keys = [k for k in _blank_row()]
    n = max([len(form.getlist(k)) for k in keys if k != "remarks"] + [1])
    out = []
    for i in range(n):
        r = {k: (form.getlist("line_remarks" if k == "remarks" else k)[i] if i < len(form.getlist("line_remarks" if k == "remarks" else k)) else "") for k in keys}
        out.append(r)
    return out


@bp.route("/purchases/new", methods=["GET", "POST"])
@perm_required("purchase")
def new():
    d = get_db()
    if request.method == "POST":
        try:
            h = pu.parse_header(request.form, d, _fixed(d))
            lines, errs = pu.parse_form_lines(d, request.form, h)
            if errs:
                raise pu.PurchaseError(" | ".join(errs))
            with d.tx():
                pid, no, made = pu.create_purchase(d, h, lines, g.user["username"])
                n, ferrs = save_uploads(d, request.files.getlist("files"), "purchase", pid, g.user["username"])
            for e in ferrs:
                flash(e, "warn")
            mail.notify("asset_created", "Purchase %s recorded for %s" % (no, h["department"]), "%s recorded purchase %s from %s for %s: %d asset(s), %s to %s. They are waiting for a status and a location or room." % (
                g.user["username"], no, h["supplier"], h["department"], len(made), made[0], made[-1]))
            flash("Purchase %s recorded. %d asset(s) added to the %s inventory with inventory numbers %s to %s." % (no, len(made), h["department"], made[0], made[-1]), "ok")
            return redirect(url_for("purchases.detail", pid=pid))
        except pu.PurchaseError as e:
            flash(str(e), "error")
            return render_template("purchases/form.html", mode="new", h=request.form, rows=_rows_from_form(request.form), m=masters(d), suppliers=_suppliers(d), fixed=_fixed(d))
    from ..db import today
    return render_template("purchases/form.html", mode="new", h={"purchase_date": today()}, rows=[_blank_row()], m=masters(d), suppliers=_suppliers(d), fixed=_fixed(d))


# ------------------------------------------------------------------ detail
@bp.route("/purchases/<int:pid>")
@view_required
def detail(pid):
    d = get_db()
    p = _get(d, pid)
    dept_name = d.val("SELECT name FROM departments WHERE id=?", (p["department_id"],)) if p["department_id"] else None
    lines = d.all("""SELECT l.*, c.name AS category, dp.name AS department FROM purchase_lines l LEFT JOIN categories c ON c.id=l.category_id
                     LEFT JOIN departments dp ON dp.id=l.department_id WHERE l.purchase_id=? ORDER BY l.line_no""", (pid,))
    units = d.all("""SELECT a.id, a.asset_id, a.name, a.serial_no, a.status, a.condition, a.archived, a.purchase_line_id, dp.name AS department, rm.room_no, lc.label AS location
                     FROM assets a LEFT JOIN departments dp ON dp.id=a.department_id LEFT JOIN rooms rm ON rm.id=a.room_id LEFT JOIN locations lc ON lc.id=a.location_id
                     WHERE a.purchase_id=? ORDER BY a.asset_id""", (pid,))
    return render_template("purchases/detail.html", p=p, dept_name=dept_name, lines=lines, units=units[:1000], n_units=len(units), atts=attachments_for(d, "purchase", pid),
                           void_block=untouched(d, p), audits=d.all("SELECT * FROM audit_log WHERE module='Purchases' AND record=? ORDER BY id DESC LIMIT 30", (p["purchase_no"],)))


def untouched(d, p):
    return pu.untouched_reason(d, p["id"]) if p["status"] == "Recorded" else "it is already voided"


# ------------------------------------------------------------------ edit / serials / void / files
@bp.route("/purchases/<int:pid>/edit", methods=["GET", "POST"])
@perm_required("purchase")
def edit(pid):
    d = get_db()
    p = _get(d, pid)
    if p["status"] != "Recorded":
        flash("A voided purchase cannot be changed.", "error")
        return redirect(url_for("purchases.detail", pid=pid))
    lines = d.all("SELECT l.*, c.name AS category, dp.name AS department FROM purchase_lines l LEFT JOIN categories c ON c.id=l.category_id "
                  "LEFT JOIN departments dp ON dp.id=l.department_id WHERE l.purchase_id=? ORDER BY l.line_no", (pid,))
    if request.method == "POST":
        try:
            h = pu.parse_header(request.form, d, need_dept=False)
            L = pu.lookups(d)
            f = request.form
            ids = f.getlist("line_id")
            updates = []
            for i, lid in enumerate(ids):
                line = next((x for x in lines if str(x["id"]) == lid), None)
                if not line:
                    abort(400)
                rec = {k: (f.getlist(k)[i] if i < len(f.getlist(k)) else "") for k in ("item_name", "category", "brand", "model", "unit_cost", "warranty_expiry", "description")}
                rec["remarks"] = f.getlist("line_remarks")[i] if i < len(f.getlist("line_remarks")) else ""
                rec.update(quantity=str(line["quantity"]), supplier="x", purchase_date=now()[:10], department=line["department"] or "")
                e, c = pu.check_record({**L, "serials": {}}, rec)
                e = [x for x in e if not x.startswith(("Supplier", "Purchase Date"))]
                if e:
                    raise pu.PurchaseError("Line %d: %s" % (line["line_no"], "; ".join(e)))
                c["department_id"] = line["department_id"]
                updates.append((line, c))
            with d.tx():
                pu.update_header(d, p, h, g.user["username"])
                for line, c in updates:
                    pu.update_line(d, p, line, c, g.user["username"])
            flash("Purchase updated. Changes were carried to its assets wherever they still matched the original values.", "ok")
            return redirect(url_for("purchases.detail", pid=pid))
        except pu.PurchaseError as e:
            flash(str(e), "error")
    return render_template("purchases/edit.html", p=p, lines=lines, h=(request.form if request.method == "POST" else p), m=masters(d), suppliers=_suppliers(d))


@bp.route("/purchases/<int:pid>/serials", methods=["POST"])
@perm_required("purchase")
def serials(pid):
    d = get_db()
    p = _get(d, pid)
    if p["status"] != "Recorded":
        abort(400)
    rows = d.all("SELECT id, asset_id, serial_no FROM assets WHERE purchase_id=? AND archived=0", (pid,))
    new, seen, errs = {}, {}, []
    for r in rows:
        v = clean(request.form.get("serial_%d" % r["id"]), 200)
        if (v or "") == (r["serial_no"] or ""):
            continue
        if v:
            if v.lower() in seen:
                errs.append("Serial '%s' is entered twice" % v)
            seen[v.lower()] = r["asset_id"]
            dup = d.one("SELECT asset_id FROM assets WHERE serial_no=? COLLATE NOCASE AND id<>? AND archived=0", (v, r["id"]))
            if dup:
                errs.append("Serial '%s' already belongs to %s" % (v, dup["asset_id"]))
        new[r["id"]] = (v, r["asset_id"], r["serial_no"])
    if errs:
        flash("; ".join(errs), "error")
        return redirect(url_for("purchases.detail", pid=pid) + "#units")
    if new:
        with d.tx():
            for rid, (v, aid, old) in new.items():
                d.run("UPDATE assets SET serial_no=?, updated_at=?, updated_by=? WHERE id=?", (v, now(), g.user["username"], rid))
                audit("Serial number set", "Assets", aid, "%r -> %r (purchase %s)" % (old, v, p["purchase_no"]))
            audit("Purchase serials updated", "Purchases", p["purchase_no"], "%d serial number(s) changed" % len(new))
    flash("%d serial number(s) saved." % len(new), "ok")
    return redirect(url_for("purchases.detail", pid=pid) + "#units")


@bp.route("/purchases/<int:pid>/void", methods=["POST"])
@perm_required("purchase")
def void(pid):
    d = get_db()
    p = _get(d, pid)
    try:
        with d.tx():
            if p["status"] != "Recorded":
                raise pu.PurchaseError("This purchase is already voided.")
            pu.void_purchase(d, p, clean(request.form.get("reason"), 300), g.user["username"])
    except pu.PurchaseError as e:
        flash(str(e), "error")
        return redirect(url_for("purchases.detail", pid=pid))
    flash("Purchase %s voided. Its equipment was archived (history kept); inventory numbers are never reused." % p["purchase_no"], "ok")
    return redirect(url_for("purchases.detail", pid=pid))


@bp.route("/purchases/<int:pid>/upload", methods=["POST"])
@perm_required("purchase")
def upload(pid):
    d = get_db()
    p = _get(d, pid)
    with d.tx():
        n, errs = save_uploads(d, request.files.getlist("files"), "purchase", pid, g.user["username"], clean(request.form.get("caption"), 200) or "")
        if n:
            audit("Attachment added", "Purchases", p["purchase_no"], "%d file(s)" % n)
    for e in errs:
        flash(e, "warn")
    if n:
        flash("%d file(s) attached." % n, "ok")
    return redirect(url_for("purchases.detail", pid=pid) + "#files")


@bp.route("/purchases/files/<int:fid>/remove", methods=["POST"])
@perm_required("purchase")
def remove_file(fid):
    d = get_db()
    f = d.one("SELECT * FROM attachments WHERE id=? AND entity_type='purchase'", (fid,))
    if not f:
        abort(404)
    p = _get(d, f["entity_id"])
    with d.tx():
        d.run("DELETE FROM attachments WHERE id=?", (fid,))
        audit("Attachment removed", "Purchases", p["purchase_no"], f["filename"])
    try:
        os.remove(os.path.join(current_app.config["UPLOAD_DIR"], f["stored_name"]))
    except OSError:
        pass
    flash("Attachment removed.", "ok")
    return redirect(url_for("purchases.detail", pid=p["id"]) + "#files")


# ------------------------------------------------------------------ bulk import of purchases
def _batch(d, bid):
    b = d.one("SELECT * FROM import_batches WHERE id=? AND kind='purchases'", (bid,))
    if not b or (not unrestricted() and b["uploaded_by"] != g.user["username"]):
        abort(404)
    return b


@bp.route("/purchases/import")
@perm_required("purchase")
def import_index():
    d = get_db()
    mine, mp = ("", []) if unrestricted() else (" AND uploaded_by=?", [g.user["username"]])
    return render_template("purchases/import.html", batches=d.all("SELECT * FROM import_batches WHERE kind='purchases'" + mine + " ORDER BY id DESC LIMIT 30", mp), columns=pu.COLUMNS, fixed=_fixed(d))


@bp.route("/purchases/import/template.xlsx")
@perm_required("purchase")
def import_template():
    return send_file(pu.template_xlsx(get_db()), download_name="EVLI_purchase_import_template.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", as_attachment=True)


@bp.route("/purchases/import/upload", methods=["POST"])
@perm_required("purchase")
def import_upload():
    f = request.files.get("file")
    if not f or not f.filename:
        flash("Choose an .xlsx or .csv file first.", "error")
        return redirect(url_for("purchases.import_index"))
    try:
        d = get_db()
        bid = pu.stage(d, f.filename, f.read(pu.MAX_BYTES + 1), g.user["username"], _fixed(d))
    except pu.PurchaseError as e:
        flash(str(e), "error")
        return redirect(url_for("purchases.import_index"))
    return redirect(url_for("purchases.import_preview", bid=bid))


@bp.route("/purchases/import/<int:bid>")
@perm_required("purchase")
def import_preview(bid):
    d = get_db()
    b = _batch(d, bid)
    flt = request.args.get("show", "")
    where = " AND status IN ('Error','Rejected')" if flt == "errors" else ""
    total = d.val("SELECT COUNT(*) FROM import_rows WHERE batch_id=?" + where, (bid,))
    page, pages = paginate(total, to_int(request.args.get("page")) or 1, 100)
    rows = [dict(r, rec=json.loads(r["data"]), errs=json.loads(r["errors"] or "[]")) for r in
            d.all("SELECT * FROM import_rows WHERE batch_id=?" + where + " ORDER BY row_no LIMIT 100 OFFSET ?", (bid, (page - 1) * 100))]
    counts = {r["status"]: r["n"] for r in d.all("SELECT status, COUNT(*) n FROM import_rows WHERE batch_id=? GROUP BY status", (bid,))}
    valid = d.all("SELECT data FROM import_rows WHERE batch_id=? AND status='Valid'", (bid,))
    units = 0
    for r in valid:
        try:
            units += int(json.loads(r["data"]).get("quantity") or 0)
        except ValueError:
            pass
    return render_template("purchases/import_preview.html", b=b, rows=rows, counts=counts, units=units, page=page, pages=pages, show=flt, columns=pu.COLUMNS,
                           qs={k: v for k, v in request.args.items() if k != "page"}, m=masters(d))


@bp.route("/purchases/import/<int:bid>/row/<int:rid>", methods=["POST"])
@perm_required("purchase")
def import_fix_row(bid, rid):
    d = get_db()
    b = _batch(d, bid)
    r = d.one("SELECT * FROM import_rows WHERE id=? AND batch_id=?", (rid, bid))
    if not r or b["status"] != "Staged" or r["status"] not in ("Valid", "Error"):
        abort(400)
    if request.form.get("skip") == "1":
        with d.tx():
            d.run("UPDATE import_rows SET status='Skipped', errors='[]' WHERE id=?", (rid,))
    else:
        rec = {k: (request.form.get(k) or "").strip()[:2000] for k in pu.KEYS}
        with d.tx():
            d.run("UPDATE import_rows SET data=? WHERE id=?", (json.dumps(rec), rid))
    pu.revalidate_batch(d, bid, _fixed(d))
    return redirect(url_for("purchases.import_preview", bid=bid, show=request.args.get("show", "")) + "#r%d" % rid)


@bp.route("/purchases/import/<int:bid>/confirm", methods=["POST"])
@perm_required("purchase")
def import_confirm(bid):
    d = get_db()
    _batch(d, bid)
    try:
        n, a, rej = pu.confirm(d, bid, g.user["username"], strict=request.form.get("strict") == "1", fixed=_fixed(d))
    except pu.PurchaseError as e:
        flash(str(e), "error")
        return redirect(url_for("purchases.import_preview", bid=bid))
    mail.notify("asset_created", "Purchase import %s completed" % _batch(d, bid)["batch_no"], "%s imported %d purchase(s) creating %d asset(s)." % (g.user["username"], n, a))
    flash("Import finished: %d purchase(s) recorded, %d asset(s) created, %d row(s) rejected." % (n, a, rej), "ok" if not rej else "warn")
    return redirect(url_for("purchases.import_summary", bid=bid))


@bp.route("/purchases/import/<int:bid>/cancel", methods=["POST"])
@perm_required("purchase")
def import_cancel(bid):
    d = get_db()
    b = _batch(d, bid)
    if b["status"] == "Staged":
        with d.tx():
            d.run("UPDATE import_batches SET status='Cancelled' WHERE id=?", (bid,))
            audit("Purchase import cancelled", "Import", b["batch_no"], b["filename"])
    flash("Import cancelled. Nothing was saved.", "ok")
    return redirect(url_for("purchases.import_index"))


@bp.route("/purchases/import/<int:bid>/summary")
@perm_required("purchase")
def import_summary(bid):
    d = get_db()
    b = _batch(d, bid)
    made = d.all("SELECT p.purchase_no, p.supplier, p.po_no, p.invoice_no, p.unit_count, p.total_cost, p.id, dp.name AS department FROM purchases p LEFT JOIN departments dp ON dp.id=p.department_id WHERE p.batch_id=? ORDER BY p.id", (bid,))
    return render_template("purchases/import_summary.html", b=b, bad=pu.error_report_rows(d, bid), made=made)


@bp.route("/purchases/import/<int:bid>/errors.<fmt>")
@perm_required("purchase")
def import_errors(bid, fmt):
    d = get_db()
    b = _batch(d, bid)
    rows = pu.error_report_rows(d, bid)
    head = ["Row", "Reason(s) for rejection", "Supplier", "Item Name", "Category", "Quantity"]
    safe = lambda c: ("'" + str(c)) if isinstance(c, str) and c[:1] in "=+-@" else c
    if fmt == "csv":
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(head)
        for r in rows:
            w.writerow([safe(c) for c in r])
        return Response("\ufeff" + buf.getvalue(), mimetype="text/csv", headers={"Content-Disposition": 'attachment; filename="%s-errors.csv"' % b["batch_no"]})
    if fmt == "xlsx":
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.append(head)
        for r in rows:
            ws.append([safe(c) for c in r])
        out = io.BytesIO()
        wb.save(out)
        out.seek(0)
        return send_file(out, download_name="%s-errors.xlsx" % b["batch_no"], as_attachment=True,
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    abort(404)
