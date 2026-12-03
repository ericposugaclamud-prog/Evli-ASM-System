"""Data-quality monitor: findings, direct links to the records to correct, and note-based acknowledge / waive."""
import csv
import io

from flask import Blueprint, Response, abort, flash, g, redirect, render_template, request, url_for

from ..db import audit, get_db
from ..security import can, can_asset, perm_required
from ..services import dataquality as dq
from ..services.common import paginate, to_int

bp = Blueprint("quality", __name__)
PER = 50


@bp.route("/quality")
@perm_required("quality")
def index():
    cards, summary = dq.counts(get_db())
    return render_template("quality/index.html", cards=cards, s=summary)


@bp.route("/quality/<key>")
@perm_required("quality")
def rule(key):
    if key not in dq.RULES:
        abort(404)
    d = get_db()
    waived = request.args.get("waived") == "1"
    total, rows = dq.rows(d, key, PER, (max(1, to_int(request.args.get("page")) or 1) - 1) * PER, waived)
    page, pages = paginate(total, to_int(request.args.get("page")) or 1, PER)
    if page != (to_int(request.args.get("page")) or 1):
        total, rows = dq.rows(d, key, PER, (page - 1) * PER, waived)
    title, sev, why, fix, _ = dq.RULES[key]
    return render_template("quality/rule.html", key=key, title=title, sev=sev, why=why, fix=fix, rows=rows, total=total, page=page, pages=pages, waived=waived,
                           can_resolve=can("quality_resolve"), can_edit=can("asset_write"))


@bp.route("/quality/<key>/resolve", methods=["POST"])
@perm_required("quality_resolve")
def resolve(key):
    if key not in dq.RULES:
        abort(404)
    d = get_db()
    status = request.form.get("status")
    note = (request.form.get("note") or "").strip()[:500]
    if status not in ("Acknowledged", "Waived") or len(note) < 3:
        flash("Choose Acknowledge or Waive and write a short note explaining why.", "error")
        return redirect(url_for("quality.rule", key=key))
    ids = []
    for raw in request.form.getlist("ids"):
        i = to_int(raw)
        a = d.one("SELECT * FROM assets WHERE id=?", (i,)) if i else None
        if a and can_asset(a, "view"):                      # only assets this person may see; others are silently ignored
            ids.append(a["id"])
    if not ids:
        flash("Tick at least one asset.", "error")
        return redirect(url_for("quality.rule", key=key))
    with d.tx():
        n = dq.resolve(d, key, ids, status, note, g.user["username"])
        audit("Data-quality %s" % status.lower(), "Quality", dq.RULES[key][0], "%d asset(s): %s" % (n, note))
    flash("%d asset(s) marked %s. The records themselves were not changed." % (n, status.lower()), "ok")
    return redirect(url_for("quality.rule", key=key))


@bp.route("/quality/<key>/export.csv")
@perm_required("quality")
def export(key):
    if key not in dq.RULES or not can("export"):
        abort(404 if key not in dq.RULES else 403)
    total, rows = dq.rows(get_db(), key, 100000, 0, request.args.get("waived") == "1")
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Asset ID", "Name", "Department", "Condition", "Status", "Location", "Last inspection", "Review", "Note"])
    for r in rows:
        w.writerow([r["asset_id"], r["name"], r["dept"] or "", r["condition"], r["status"], r["current_location"] or "", r["last_inspection_date"] or "", r["review"] or "", r["review_note"] or ""])
    audit("Report exported", "Quality", dq.RULES[key][0], "%d rows (CSV)" % total)
    return Response("\ufeff" + buf.getvalue(), mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=data-quality-%s.csv" % key})
