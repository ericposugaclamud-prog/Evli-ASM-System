"""Bulk asset import and bulk attachment matching."""
import csv
import io
import json
import os
import re

from flask import (Blueprint, Response, abort, flash, g, redirect, render_template, request, send_file, url_for)

from ..db import audit, get_db
from ..security import direct_entry_allowed, perm_required, unrestricted
from ..services import importer as imp
from ..services import masterlist as ml
from ..services.common import clean, paginate, to_int
from ..services.files import save_uploads

bp = Blueprint("imports", __name__)


@bp.route("/import")
@perm_required("import")
def index():
    d = get_db()
    return render_template("imports/index.html", batches=d.all("SELECT * FROM import_batches WHERE kind='assets' ORDER BY id DESC LIMIT 30"), columns=imp.COLUMNS,
                           direct=direct_entry_allowed())


@bp.route("/import/template.xlsx")
@perm_required("import")
def template():
    return send_file(imp.template_xlsx(get_db()), download_name="EVLI_asset_import_template.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", as_attachment=True)


@bp.route("/import/upload", methods=["POST"])
@perm_required("import")
def upload():
    # Equipment the property already owns (opening load) is not a purchase, so it is allowed even while "equipment only through purchases" is on.
    source = "existing" if request.form.get("source") == "existing" else ""
    if not direct_entry_allowed() and source != "existing":
        flash("New equipment is entered through Purchases (Purchases > Bulk import purchases).", "warn")
        return redirect(url_for("imports.index"))
    f = request.files.get("file")
    if not f or not f.filename:
        flash("Choose an .xlsx or .csv file first.", "error")
        return redirect(url_for("imports.index"))
    try:
        bid = imp.stage(get_db(), f.filename, f.read(imp.MAX_BYTES + 1), g.user["username"], source)
    except imp.ImportError_ as e:
        flash(str(e), "error")
        return redirect(url_for("imports.index"))
    return redirect(url_for("imports.preview", bid=bid))


def _batch(d, bid):
    b = d.one("SELECT * FROM import_batches WHERE id=? AND kind='assets'", (bid,))
    if not b:
        abort(404)
    return b


@bp.route("/import/<int:bid>")
@perm_required("import")
def preview(bid):
    d = get_db()
    b = _batch(d, bid)
    flt = request.args.get("show", "")
    where = " AND status IN ('Error','Rejected')" if flt == "errors" else ""
    total = d.val("SELECT COUNT(*) FROM import_rows WHERE batch_id=?" + where, (bid,))
    page, pages = paginate(total, to_int(request.args.get("page")) or 1, 100)
    rows = [dict(r, rec=json.loads(r["data"]), errs=json.loads(r["errors"] or "[]")) for r in
            d.all("SELECT * FROM import_rows WHERE batch_id=?" + where + " ORDER BY row_no LIMIT 100 OFFSET ?", (bid, (page - 1) * 100))]
    counts = {r["status"]: r["n"] for r in d.all("SELECT status, COUNT(*) n FROM import_rows WHERE batch_id=? GROUP BY status", (bid,))}
    return render_template("imports/preview.html", b=b, rows=rows, counts=counts, page=page, pages=pages, show=flt, columns=imp.COLUMNS,
                           qs={k: v for k, v in request.args.items() if k != "page"})


@bp.route("/import/<int:bid>/row/<int:rid>", methods=["POST"])
@perm_required("import")
def fix_row(bid, rid):
    d = get_db()
    b = _batch(d, bid)
    r = d.one("SELECT * FROM import_rows WHERE id=? AND batch_id=?", (rid, bid))
    if not r or b["status"] != "Staged" or r["status"] not in ("Valid", "Error"):
        abort(400)
    rec = {k: (request.form.get(k) or "").strip()[:2000] for k, *_ in imp.COLUMNS}
    if request.form.get("skip") == "1":
        with d.tx():
            d.run("UPDATE import_rows SET status='Skipped', errors='[]' WHERE id=?", (rid,))
    else:
        with d.tx():
            d.run("UPDATE import_rows SET data=? WHERE id=?", (json.dumps(rec), rid))
    imp.revalidate_batch(d, bid)
    return redirect(url_for("imports.preview", bid=bid, show=request.args.get("show", "")) + "#r%d" % rid)


@bp.route("/import/<int:bid>/confirm", methods=["POST"])
@perm_required("import")
def confirm(bid):
    d = get_db()
    b = _batch(d, bid)
    if not direct_entry_allowed() and (b["summary"] or "") != imp.EXISTING_TAG:
        flash("New equipment is entered through Purchases.", "warn")
        return redirect(url_for("imports.index"))
    try:
        n, rej = imp.confirm(d, bid, g.user["username"], strict=request.form.get("strict") == "1")
    except imp.ImportError_ as e:
        flash(str(e), "error")
        return redirect(url_for("imports.preview", bid=bid))
    flash("Import finished: %d asset(s) created, %d row(s) rejected." % (n, rej), "ok" if not rej else "warn")
    return redirect(url_for("imports.summary", bid=bid))


@bp.route("/import/<int:bid>/cancel", methods=["POST"])
@perm_required("import")
def cancel(bid):
    d = get_db()
    b = _batch(d, bid)
    if b["status"] == "Staged":
        with d.tx():
            d.run("UPDATE import_batches SET status='Cancelled' WHERE id=?", (bid,))
            audit("Import cancelled", "Import", b["batch_no"], b["filename"])
    flash("Import cancelled. Nothing was saved.", "ok")
    return redirect(url_for("imports.index"))


@bp.route("/import/<int:bid>/summary")
@perm_required("import")
def summary(bid):
    d = get_db()
    b = _batch(d, bid)
    return render_template("imports/summary.html", b=b, bad=imp.error_report_rows(d, bid),
                           ok=d.all("SELECT row_no, asset_id FROM import_rows WHERE batch_id=? AND status='Imported' ORDER BY row_no LIMIT 500", (bid,)))


@bp.route("/import/<int:bid>/errors.<fmt>")
@perm_required("import")
def errors(bid, fmt):
    d = get_db()
    b = _batch(d, bid)
    rows = imp.error_report_rows(d, bid)
    head = ["Row", "Reason(s) for rejection", "Asset Name", "Category", "Serial Number", "Property Number"]
    if fmt == "csv":
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(head)
        for r in rows:
            w.writerow([("'" + str(c)) if isinstance(c, str) and c[:1] in "=+-@" else c for c in r])   # neutralise spreadsheet formulas
        return Response("\ufeff" + buf.getvalue(), mimetype="text/csv", headers={"Content-Disposition": 'attachment; filename="%s-errors.csv"' % b["batch_no"]})
    if fmt == "xlsx":
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.append(head)
        for r in rows:
            ws.append([("'" + str(c)) if isinstance(c, str) and c[:1] in "=+-@" else c for c in r])
        out = io.BytesIO()
        wb.save(out)
        out.seek(0)
        return send_file(out, download_name="%s-errors.xlsx" % b["batch_no"], as_attachment=True,
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    abort(404)


# ------------------------------------------------------------ bulk attachments
def match_asset(d, filename):
    """File -> asset by name. 'EVLI-2026-000001.jpg', 'EVLI-2026-000001_front.jpg', 'SN123 side.png' all match;
    asset ID, property number and serial number are tried (longest key wins, so IDs never match by prefix of another ID)."""
    stem = os.path.splitext(os.path.basename(filename))[0].strip().lower()
    best = None
    for a in d.all("SELECT id, asset_id, property_no, serial_no FROM assets WHERE archived=0"):
        for key in (a["asset_id"], a["property_no"], a["serial_no"]):
            k = (key or "").strip().lower()
            if k and (stem == k or re.match(re.escape(k) + r"[_ ]", stem)):
                if best is None or len(k) > best[1]:
                    best = (a, len(k))
    return best[0] if best else None


@bp.route("/import/attachments", methods=["GET", "POST"])
@perm_required("import")
def attachments():
    d = get_db()
    results = None
    if request.method == "POST":
        results = []
        files = [f for f in request.files.getlist("files") if f and f.filename]
        if len(files) > 200:
            flash("Upload at most 200 files at a time.", "error")
            files = []
        for f in files:
            a = match_asset(d, f.filename)
            if not a:
                results.append((f.filename, None, "No asset matches this file name"))
                continue
            with d.tx():
                n, errs = save_uploads(d, [f], "asset", a["id"], g.user["username"], clean(request.form.get("caption"), 200) or "")
                if n:
                    audit("Attachment added (bulk)", "Assets", a["asset_id"], f.filename)
            results.append((f.filename, a["asset_id"], "Attached" if n else (errs[0] if errs else "Not saved")))
        if files:
            with d.tx():
                audit("Bulk attachments", "Import", "attachments", "%d file(s), %d attached" % (len(files), sum(1 for r in results if r[2] == "Attached")))
    return render_template("imports/attachments.html", results=results)


# ------------------------------------------------------------ PBSR masterlist (existing equipment, opening balance)
def _ml_guard():
    """Loading the whole property's register is limited to users with property-wide access."""
    if not unrestricted():
        abort(403)


def _ml_batch(d, bid):
    b = d.one("SELECT * FROM import_batches WHERE id=? AND kind=?", (bid, ml.KIND))
    if not b:
        abort(404)
    return b


@bp.route("/import/masterlist")
@perm_required("import")
def masterlist():
    _ml_guard()
    d = get_db()
    return render_template("imports/masterlist.html", batches=d.all("SELECT * FROM import_batches WHERE kind=? ORDER BY id DESC LIMIT 15", (ml.KIND,)), sheets=ml.SHEETS)


@bp.route("/import/masterlist/upload", methods=["POST"])
@perm_required("import")
def masterlist_upload():
    _ml_guard()
    f = request.files.get("file")
    if not f or not f.filename:
        flash("Choose the masterlist .xlsx file first.", "error")
        return redirect(url_for("imports.masterlist"))
    try:
        bid = ml.stage(get_db(), f.filename, f.read(ml.MAX_BYTES + 1), g.user["username"])
    except ml.MasterlistError as e:
        flash(str(e), "error")
        return redirect(url_for("imports.masterlist"))
    return redirect(url_for("imports.masterlist_preview", bid=bid))


@bp.route("/import/masterlist/<int:bid>")
@perm_required("import")
def masterlist_preview(bid):
    _ml_guard()
    d = get_db()
    b = _ml_batch(d, bid)
    rows = ml.batch_rows(d, bid)
    show = request.args.get("show", "all")
    sheet = request.args.get("sheet", "")
    flt = [x for x in rows if (not sheet or x[1]["sheet"] == sheet)
           and (show == "all" or (show == "new" and x[0]["status"] in ("Valid", "Imported")) or (show == "skipped" and x[0]["status"] == "Skipped")
                or (show == "notes" and x[1].get("notes")))]
    page, pages = paginate(len(flt), to_int(request.args.get("page")) or 1, 100)
    shown = flt[(page - 1) * 100: page * 100]
    n_new = sum(1 for x in rows if x[0]["status"] in ("Valid", "Imported"))
    return render_template("imports/masterlist_preview.html", b=b, rows=shown, n_total=len(rows), n_new=n_new, n_noted=sum(1 for x in rows if x[1].get("notes") and x[0]["status"] in ("Valid", "Imported")),
                           summary=ml.sheet_summary(rows), labels=ml.SHEETS, create=ml.will_create(d, rows) if b["status"] == "Staged" else None, show=show, sheet=sheet,
                           page=page, pages=pages, shown_total=len(flt), qs=dict({k: v for k, v in request.args.items() if k != "page"}, bid=bid))


@bp.route("/import/masterlist/<int:bid>/confirm", methods=["POST"])
@perm_required("import")
def masterlist_confirm(bid):
    _ml_guard()
    d = get_db()
    _ml_batch(d, bid)
    try:
        n, skipped = ml.confirm(d, bid, g.user["username"], request.form.getlist("sheets"))
    except ml.MasterlistError as e:
        flash(str(e), "error")
        return redirect(url_for("imports.masterlist_preview", bid=bid))
    flash("Masterlist loaded: %d asset(s) created, %d record(s) skipped (already in the system, duplicates or sheets you did not tick)." % (n, skipped), "ok")
    return redirect(url_for("imports.masterlist_preview", bid=bid))


@bp.route("/import/masterlist/<int:bid>/cancel", methods=["POST"])
@perm_required("import")
def masterlist_cancel(bid):
    _ml_guard()
    d = get_db()
    b = _ml_batch(d, bid)
    if b["status"] == "Staged":
        with d.tx():
            d.run("UPDATE import_batches SET status='Cancelled' WHERE id=?", (bid,))
            audit("Masterlist import cancelled", "Import", b["batch_no"], b["filename"])
    flash("Import cancelled. Nothing was saved.", "ok")
    return redirect(url_for("imports.masterlist"))
