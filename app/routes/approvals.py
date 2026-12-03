"""Approval centre (two-person approvals) and notification centre."""
import json

from flask import Blueprint, abort, flash, g, jsonify, redirect, render_template, request, url_for

from ..db import get_db
from ..security import can, unrestricted
from ..services import approvals as apr
from ..services import notifications as nf
from ..services.common import paginate, to_int

bp = Blueprint("approvals", __name__)
PER = 30


def _visible_clause():
    """SQL limiting approvals to those the signed-in user may see (own requests, or ones they may decide)."""
    u = g.user
    parts, params = ["requested_by_id=?"], [u["id"]]
    if can("approvals"):
        if unrestricted():
            parts.append("1=1")
        elif u["department_id"]:
            parts.append("department_id=?"); params.append(u["department_id"])
    return "(" + " OR ".join(parts) + ")", params


@bp.route("/approvals")
def listing():
    d = get_db()
    vis, vp = _visible_clause()
    tab = request.args.get("tab", "pending")
    where, params = [vis], list(vp)
    if tab == "mine":
        where.append("requested_by_id=?"); params.append(g.user["id"])
    elif tab == "history":
        where.append("status<>'Pending'")
    else:
        tab = "pending"
        where.append("status='Pending'")
    W = " AND ".join(where)
    total = d.val("SELECT COUNT(*) FROM approvals WHERE " + W, params)
    page, pages = paginate(total, to_int(request.args.get("page")) or 1, PER)
    rows = d.all("SELECT * FROM approvals WHERE %s ORDER BY id DESC LIMIT %d OFFSET %d" % (W, PER, (page - 1) * PER), params)
    counts = dict(pending=d.val("SELECT COUNT(*) FROM approvals WHERE %s AND status='Pending'" % vis, vp),
                  mine=d.val("SELECT COUNT(*) FROM approvals WHERE requested_by_id=? AND status='Pending'", (g.user["id"],)))
    return render_template("approvals/list.html", rows=rows, tab=tab, total=total, page=page, pages=pages, counts=counts, kinds=apr.KIND_LABELS, can_decide=apr.can_decide)


@bp.route("/approvals/<int:aid>")
def detail(aid):
    d = get_db()
    a = d.one("SELECT * FROM approvals WHERE id=?", (aid,))
    if not a or not apr.can_view(a):
        abort(404)                         # not even confirming that the record exists
    return render_template("approvals/detail.html", a=a, p=json.loads(a["payload"]), kinds=apr.KIND_LABELS, decidable=apr.can_decide(a),
                           mine=(a["requested_by_id"] == g.user["id"]))


@bp.route("/approvals/<int:aid>/decide", methods=["POST"])
def decide(aid):
    d = get_db()
    a = d.one("SELECT * FROM approvals WHERE id=?", (aid,))
    if not a or not apr.can_view(a):
        abort(404)
    approve = request.form.get("decision") == "approve"
    if request.form.get("decision") not in ("approve", "reject"):
        abort(400)
    try:
        with d.tx():
            apr.decide(d, a, approve, request.form.get("note"))
        flash("Approved and applied." if approve else "Rejected.", "ok")
    except apr.ApprovalError as e:
        flash(str(e), "error")
    return redirect(url_for("approvals.detail", aid=aid))


@bp.route("/approvals/<int:aid>/cancel", methods=["POST"])
def cancel(aid):
    d = get_db()
    a = d.one("SELECT * FROM approvals WHERE id=?", (aid,))
    if not a or not apr.can_view(a):
        abort(404)
    try:
        with d.tx():
            apr.cancel(d, a)
        flash("Request withdrawn.", "ok")
    except apr.ApprovalError as e:
        flash(str(e), "error")
    return redirect(url_for("approvals.detail", aid=aid))


# ------------------------------------------------------------------ notifications (always the signed-in user's own)
@bp.route("/notifications")
def notifications():
    d = get_db()
    show = request.args.get("show", "all")
    where, params = ["user_id=?"], [g.user["id"]]
    if show == "unread":
        where.append("read_at IS NULL")
    W = " AND ".join(where)
    total = d.val("SELECT COUNT(*) FROM notifications WHERE " + W, params)
    page, pages = paginate(total, to_int(request.args.get("page")) or 1, PER)
    rows = d.all("SELECT * FROM notifications WHERE %s ORDER BY id DESC LIMIT %d OFFSET %d" % (W, PER, (page - 1) * PER), params)
    return render_template("approvals/notifications.html", rows=rows, show=show, total=total, page=page, pages=pages, unread=nf.unread_count())


@bp.route("/notifications/read", methods=["POST"])
def mark_read():
    ids = request.form.getlist("id")
    nf.mark_read(g.user["id"], None if request.form.get("all") else [i for i in ids if i.isdigit()])
    return redirect(request.form.get("back") if (request.form.get("back") or "").startswith("/notifications") else url_for("approvals.notifications"))


@bp.route("/notifications/<int:nid>/open")
def open_one(nid):
    """Mark one notification read, then continue to what it is about (only to a path on this site)."""
    from .auth import safe_next
    row = get_db().one("SELECT * FROM notifications WHERE id=? AND user_id=?", (nid, g.user["id"]))
    if not row:
        abort(404)
    nf.mark_read(g.user["id"], [nid])
    return redirect(row["link"] if safe_next(row["link"] or "") else url_for("approvals.notifications"))


@bp.route("/api/notifications/count")
def count():
    return jsonify(unread=nf.unread_count())
