"""Disposal dashboard, candidates, approval workflow."""
from flask import (Blueprint, abort, current_app, flash, g, redirect, render_template, request, url_for)

from ..constants import (DISPOSAL_ACTIVE, DISPOSAL_CONDITIONS, DISPOSAL_METHODS, DISPOSAL_REASONS, DISPOSAL_STATUSES,
                         INACTIVE_STATUSES)
from ..db import audit, get_db, get_setting, now, today
from ..security import add_scope, can, can_asset, perm_required, require_asset, scope_sql
from ..services import assets as asvc
from ..services import disposal as dsvc
from ..services import mail
from ..services.common import clean, masters, paginate, to_date, to_float, to_int
from ..services.files import attachments_for, save_uploads

bp = Blueprint("disposal", __name__)

SORTS = {"asset_id": "a.asset_id", "name": "a.name", "condition": "a.condition", "value": "value",
         "flagged": "dc.flagged_at", "department": "dp.name", "location": "l.label"}


def _filters(args):
    w, p = [], []
    q = (args.get("q") or "").strip()
    if q:
        like = "%" + q.replace("%", "").replace("_", "") + "%"
        cols = ["a.asset_id", "a.name", "a.serial_no", "a.property_no", "e.full_name", "dp.name", "l.label", "c.name"]
        w.append("(" + " OR ".join("%s LIKE ?" % c for c in cols) + ")")
        p += [like] * len(cols)
    for key, col in (("condition", "a.condition"), ("category_id", "a.category_id"), ("department_id", "a.department_id"), ("location_id", "a.location_id")):
        v = (args.get(key) or "").strip()
        if v:
            w.append("%s=?" % col)
            p.append(v)
    add_scope(w, p, "a")
    rs = (args.get("req") or "").strip()
    if rs == "none":
        w.append("NOT EXISTS (SELECT 1 FROM disposal_requests r WHERE r.asset_id=a.id AND r.status IN ('Pending Approval','Returned','Approved'))")
    elif rs in DISPOSAL_ACTIVE:
        w.append("EXISTS (SELECT 1 FROM disposal_requests r WHERE r.asset_id=a.id AND r.status=?)")
        p.append(rs)
    if (args.get("acquired_from") or "").strip():
        w.append("a.acquisition_date>=?")
        p.append(args["acquired_from"])
    if (args.get("acquired_to") or "").strip():
        w.append("a.acquisition_date<=?")
        p.append(args["acquired_to"])
    return ((" AND " + " AND ".join(w)) if w else ""), p


def stats(d):
    ws, wp = scope_sql("a")
    cand = d.one("SELECT COUNT(*) n, COALESCE(SUM(COALESCE(a.acquisition_cost,a.purchase_cost,0)),0) v, "
                 "SUM(CASE WHEN a.condition='Poor' THEN 1 ELSE 0 END) poor, "
                 "SUM(CASE WHEN a.condition IN ('Damaged','Unserviceable') THEN 1 ELSE 0 END) dam "
                 "FROM disposal_candidates dc JOIN assets a ON a.id=dc.asset_id WHERE dc.resolved_at IS NULL" + ws, wp)
    rq = {r["status"]: r["n"] for r in d.all("SELECT r.status, COUNT(*) n FROM disposal_requests r JOIN assets a ON a.id=r.asset_id WHERE 1=1" + ws + " GROUP BY r.status", wp)}
    val = d.val("SELECT COALESCE(SUM(p.est_value),0) FROM disposals p JOIN assets a ON a.id=p.asset_id WHERE 1=1" + ws, wp)
    return dict(candidates=cand["n"], cand_value=cand["v"], poor=cand["poor"] or 0, damaged=cand["dam"] or 0,
                pending=rq.get("Pending Approval", 0), returned=rq.get("Returned", 0), approved=rq.get("Approved", 0),
                rejected=rq.get("Rejected", 0), completed=rq.get("Completed", 0), disposal_value=val)


@bp.route("/disposal")
def index():
    d = get_db()
    dsvc.sync_candidates(d)
    where, params = _filters(request.args)
    sort = request.args.get("sort", "flagged")
    direction = "ASC" if request.args.get("dir") == "asc" else "DESC"
    order = SORTS.get(sort, "dc.flagged_at")
    total = d.val("SELECT COUNT(*) FROM (" + dsvc.CANDIDATE_SQL + where + ")", params)
    per = 25
    page, pages = paginate(total, to_int(request.args.get("page")) or 1, per)
    rows = d.all(dsvc.CANDIDATE_SQL + where + " ORDER BY %s %s, a.id LIMIT ? OFFSET ?" % (order, direction), params + [per, (page - 1) * per])
    years = get_setting("depreciation_years", "0")
    cands = []
    for r in rows:
        x = dict(r)
        x["book"] = dsvc.book_value(r["value"], r["acquisition_date"], years)
        x["recommended"] = dsvc.RECOMMENDED.get(r["condition"], "Review")
        x["eligible"] = "No - request %s %s" % (r["req_no"], r["req_status"].lower()) if r["req_id"] else "Eligible for disposal request"
        cands.append(x)
    qs = {k: v for k, v in request.args.items() if k != "page"}
    return render_template("disposal/index.html", rows=cands, total=total, page=page, pages=pages, args=request.args, qs=qs,
                           sort=sort, direction=direction, st=stats(d), m=masters(d), conds=DISPOSAL_CONDITIONS, years=years)


@bp.route("/disposal/requests")
def requests():
    d = get_db()
    w, p = [], []
    st = (request.args.get("status") or "").strip()
    if st in DISPOSAL_STATUSES:
        w.append("r.status=?")
        p.append(st)
    q = (request.args.get("q") or "").strip()
    if q:
        like = "%" + q.replace("%", "").replace("_", "") + "%"
        w.append("(r.request_no LIKE ? OR a.asset_id LIKE ? OR a.name LIKE ? OR r.requested_by LIKE ?)")
        p += [like] * 4
    add_scope(w, p, "a")
    frm = "FROM disposal_requests r JOIN assets a ON a.id=r.asset_id" + ((" WHERE " + " AND ".join(w)) if w else "")
    total = d.val("SELECT COUNT(*) " + frm, p)
    page, pages = paginate(total, to_int(request.args.get("page")) or 1, 25)
    rows = d.all("SELECT r.*, a.asset_id AS code, a.name AS aname, a.status AS astatus " + frm + " ORDER BY r.id DESC LIMIT 25 OFFSET ?", p + [(page - 1) * 25])
    qs = {k: v for k, v in request.args.items() if k != "page"}
    return render_template("disposal/requests.html", rows=rows, total=total, page=page, pages=pages, args=request.args, qs=qs, statuses=DISPOSAL_STATUSES, st=stats(d))


def _asset_choices(d):
    ss, sp = scope_sql("assets", "disposal")
    return d.all("SELECT asset_id, name, condition FROM assets WHERE archived=0 AND status NOT IN ('Retired','Disposed','Lost') "
                 + ss + " ORDER BY asset_id LIMIT 3000", sp)


def _form_ctx(d, asset=None, req=None):
    insps = d.all("SELECT id, report_no, inspection_date, condition FROM inspections WHERE asset_id=? ORDER BY id DESC", (asset["id"],)) if asset else []
    return dict(choices=_asset_choices(d), asset=asset, req=req, insps=insps, reasons=DISPOSAL_REASONS, methods=DISPOSAL_METHODS, today=today())


def _read_form(d, asset, f):
    reason = f.get("reason")
    if reason not in DISPOSAL_REASONS:
        raise ValueError("Choose a disposal reason.")
    method = f.get("method")
    if method not in DISPOSAL_METHODS:
        raise ValueError("Choose a disposal method.")
    if f.get("verified") != "1":
        raise ValueError("Tick the box to confirm you verified the inspection findings and evidence.")
    est = to_float(f.get("est_value"))
    if est is not None and est < 0:
        raise ValueError("Estimated residual value cannot be negative.")
    return reason, method, est, to_int(f.get("inspection_id")), clean(f.get("damage_description"), 2000), clean(f.get("remarks"), 1000)


@bp.route("/disposal/new", methods=["GET", "POST"])
@perm_required("dispose")
def new():
    d = get_db()
    key = request.values.get("asset", "")
    asset = asvc.find_asset(d, asvc.extract_asset_key(key)) if key else None
    if asset:
        require_asset(asset, "disposal")
    if request.method == "POST":
        try:
            if not asset:
                raise ValueError("Pick the asset first.")
            reason, method, est, insp, dmg, remarks = _read_form(d, asset, request.form)
            bv = dsvc.book_value(asset["value"], asset["acquisition_date"], get_setting("depreciation_years", "0"))
            with d.tx():
                rid, no = dsvc.create_request(d, asset, g.user["username"], reason, method, est, insp, dmg, remarks, bv)
                n, errs = save_uploads(d, request.files.getlist("files"), "disposal_request", rid, g.user["username"])
            for e in errs:
                flash(e, "warn")
            mail.notify("disposal_pending", "Disposal approval needed: %s" % no,
                        "%s requested disposal of %s - %s (%s, condition %s). Reason: %s. It is waiting for approval." % (
                            g.user["username"], asset["asset_id"], asset["name"], method, asset["condition"], reason))
            flash("Disposal request %s submitted for approval. The asset status has not changed." % no, "ok")
            return redirect(url_for("disposal.detail", rid=rid))
        except ValueError as e:
            flash(str(e), "error")
        except Exception as e:  # unique index race for duplicate active requests
            if "UNIQUE" in str(e).upper():
                flash("That asset already has an active disposal request.", "error")
            else:
                raise
    return render_template("disposal/form.html", **_form_ctx(d, asset))


def _req_or_404(d, rid):
    r = d.one("SELECT r.*, a.asset_id AS code, a.name AS aname, a.status AS astatus, a.department_id AS dept_id FROM disposal_requests r JOIN assets a ON a.id=r.asset_id WHERE r.id=?", (rid,))
    if not r:
        abort(404)
    if not can_asset(d.one("SELECT * FROM assets WHERE id=?", (r["asset_id"],)), "view"):
        abort(404)
    return r


def _may_self_decide():
    """Nobody may decide a disposal request they submitted: two-person approval is absolute (also enforced by trigger trg_disposal_two_person)."""
    return False


def _decide(d, r, act, note, ref, user):
    """Approve / return / reject one request. Raises ValueError with the reason when it is not allowed. Returns the new status."""
    if not can("dispose_approve"):
        abort(403)
    if r["status"] != "Pending Approval":
        raise ValueError("Only a request that is waiting for approval can be decided.")
    own = r["requested_by"] == user
    by_setting = False
    if own:
        raise ValueError("You submitted this request, so someone else must approve it (separation of duties).")
    self_marked = own and not by_setting          # decided through the Super Administrator permission: always needs a reason and is flagged
    if (act in ("reject", "return") or self_marked) and not note:
        raise ValueError("Please enter a reason%s." % (" (you are deciding your own request)" if self_marked else " so the requester understands the decision"))
    new = {"approve": "Approved", "reject": "Rejected", "return": "Returned"}[act]
    label = {"approve": "Approved", "reject": "Rejected", "return": "Returned for changes"}[act] + (" (own request - self-decided)" if own else "")
    with d.tx():
        d.run("UPDATE disposal_requests SET status=?, decided_by=?, decided_at=?, decision_note=?, approval_ref=?, updated_at=? WHERE id=? AND status='Pending Approval'",
              (new, user, now(), note, ref, now(), r["id"]))
        dsvc.log_event(d, r["id"], label, user, note)
        audit("Disposal request " + new.lower() + (" (self-decided)" if own else ""), "Disposal", r["code"], "%s by %s%s" % (r["request_no"], user, (": " + note) if note else ""))
    return new


@bp.route("/disposal/bulk", methods=["POST"])
def bulk():
    """Decide several pending requests at once. Each one is checked on its own (scope, separation of duties); the result says what was done."""
    d = get_db()
    act = request.form.get("action")
    note = clean(request.form.get("note"), 1000)
    ref = clean(request.form.get("approval_ref"), 100)
    ids = [to_int(x) for x in request.form.getlist("ids")]
    ids = [i for i in dict.fromkeys(ids) if i]
    if act not in ("approve", "return", "reject") or not ids:
        flash("Tick at least one request and choose Approve, Return or Reject.", "error")
        return redirect(url_for("disposal.requests", status="Pending Approval"))
    if not can("dispose_approve"):
        abort(403)
    if act in ("return", "reject") and not note:
        flash("Please enter a reason so the requesters understand the decision.", "error")
        return redirect(url_for("disposal.requests", status="Pending Approval"))
    done, failed = [], []
    for i in ids:
        r = d.one("SELECT r.*, a.asset_id AS code, a.name AS aname FROM disposal_requests r JOIN assets a ON a.id=r.asset_id WHERE r.id=?", (i,))
        owner = d.one("SELECT * FROM assets WHERE id=?", (r["asset_id"],)) if r else None
        if not r or not can_asset(owner, "approve"):
            failed.append("#%s: not available to you" % i)
            continue
        try:
            _decide(d, r, act, note, ref, g.user["username"])
            done.append(r["request_no"])
        except ValueError as e:
            failed.append("%s: %s" % (r["request_no"], str(e).split(" (")[0]))
    if done:
        flash("%d request(s) %s: %s." % (len(done), {"approve": "approved", "return": "returned", "reject": "rejected"}[act], ", ".join(done)), "ok")
    if failed:
        flash("Not changed - " + "; ".join(failed), "warn")
    return redirect(url_for("disposal.requests", status="Pending Approval"))


@bp.route("/disposal/<int:rid>")
def detail(rid):
    d = get_db()
    r = _req_or_404(d, rid)
    a = asvc.find_asset(d, r["code"])
    return render_template("disposal/detail.html", r=r, a=a, events=d.all("SELECT * FROM disposal_events WHERE request_id=? ORDER BY id", (rid,)),
                           atts=attachments_for(d, "disposal_request", rid),
                           insp=d.one("SELECT * FROM inspections WHERE id=?", (r["inspection_id"],)) if r["inspection_id"] else None,
                           today=today(), self_ok=_may_self_decide(), self_by_perm=get_setting("disposal_self_approval") != "1" and can("dispose_self_approve"))


@bp.route("/disposal/<int:rid>/print")
def print_view(rid):
    d = get_db()
    r = _req_or_404(d, rid)
    from datetime import datetime
    return render_template("disposal/print.html", now_str=datetime.now().strftime("%Y-%m-%d %H:%M"), r=r, a=asvc.find_asset(d, r["code"]), events=d.all("SELECT * FROM disposal_events WHERE request_id=? ORDER BY id", (rid,)),
                           insp=d.one("SELECT * FROM inspections WHERE id=?", (r["inspection_id"],)) if r["inspection_id"] else None)


@bp.route("/disposal/<int:rid>/edit", methods=["GET", "POST"])
@perm_required("dispose")
def edit(rid):
    d = get_db()
    r = _req_or_404(d, rid)
    if r["status"] != "Returned":
        flash("Only a request that was returned for changes can be edited.", "warn")
        return redirect(url_for("disposal.detail", rid=rid))
    a = asvc.find_asset(d, r["code"])
    require_asset(a, "disposal")
    if request.method == "POST":
        try:
            reason, method, est, insp, dmg, remarks = _read_form(d, a, request.form)
            with d.tx():
                d.run("UPDATE disposal_requests SET reason=?, method=?, est_value=?, inspection_id=?, damage_description=?, remarks=?, status='Pending Approval', updated_at=? WHERE id=? AND status='Returned'",
                      (reason, method, est, insp, dmg, remarks, now(), rid))
                n, errs = save_uploads(d, request.files.getlist("files"), "disposal_request", rid, g.user["username"])
                dsvc.log_event(d, rid, "Resubmitted after changes", g.user["username"], reason)
                audit("Disposal request resubmitted", "Disposal", r["code"], r["request_no"])
            mail.notify("disposal_pending", "Disposal approval needed: %s (resubmitted)" % r["request_no"],
                        "%s resubmitted request %s for %s - %s." % (g.user["username"], r["request_no"], r["code"], r["aname"]))
            flash("Request resubmitted for approval.", "ok")
            return redirect(url_for("disposal.detail", rid=rid))
        except ValueError as e:
            flash(str(e), "error")
    return render_template("disposal/form.html", **_form_ctx(d, a, r))


@bp.route("/disposal/<int:rid>/action", methods=["POST"])
def action(rid):
    d = get_db()
    r = _req_or_404(d, rid)
    act = request.form.get("action")
    note = clean(request.form.get("note"), 1000)
    user = g.user["username"]
    owner = d.one("SELECT * FROM assets WHERE id=?", (r["asset_id"],))
    need = {"approve": "approve", "reject": "approve", "return": "approve"}.get(act, "disposal")
    if act in ("cancel", "complete") and not (can_asset(owner, "disposal") or can_asset(owner, "approve")):
        require_asset(owner, "disposal")
    elif act not in ("cancel", "complete"):
        require_asset(owner, need)
    try:
        if act in ("approve", "reject", "return"):
            new = _decide(d, r, act, note, clean(request.form.get("approval_ref"), 100), user)
            ru = d.val("SELECT id FROM users WHERE username=? COLLATE NOCASE", (r["requested_by"],))
            if act == "approve":
                mail.notify("disposal_approved", "Disposal approved: %s" % r["request_no"],
                            "Request %s for %s - %s was approved by %s. It can now be processed." % (r["request_no"], r["code"], r["aname"], user), to_user=ru)
            flash("Request %s." % new.lower(), "ok")
        elif act == "cancel":
            if not (can("dispose") or can("dispose_approve")):
                abort(403)
            if r["status"] not in DISPOSAL_ACTIVE:
                raise ValueError("This request is already closed.")
            with d.tx():
                d.run("UPDATE disposal_requests SET status='Cancelled', decided_by=?, decided_at=?, decision_note=?, updated_at=? WHERE id=?", (user, now(), note, now(), rid))
                dsvc.log_event(d, rid, "Cancelled", user, note)
                audit("Disposal request cancelled", "Disposal", r["code"], r["request_no"])
            flash("Request cancelled. The asset was not changed.", "ok")
        elif act == "complete":
            if not (can("dispose") or can("dispose_approve")):
                abort(403)
            if r["status"] != "Approved":
                raise ValueError("Only an approved request can be processed. Final disposal requires approval first.")
            if request.form.get("confirm") != "1":
                raise ValueError("Tick the confirmation box. Completing the disposal changes the asset status and cannot be undone.")
            when = to_date(request.form.get("disposal_date"), "Disposal date") or today()
            final = to_float(request.form.get("final_value"))
            if final is not None and final < 0:
                raise ValueError("The recorded disposal value cannot be negative.")
            a = asvc.find_asset(d, r["code"])
            if a["status"] in INACTIVE_STATUSES:
                raise ValueError("The asset is already %s." % a["status"].lower())
            status = "Lost" if r["reason"] == "Lost" else ("Retired" if r["reason"] == "Retired" else "Disposed")
            with d.tx():
                cur = d.run("INSERT INTO disposals(asset_id,disposal_date,reason,method,approved_by,approval_ref,est_value,remarks,prev_status,created_by,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                            (r["asset_id"], when, r["reason"], r["method"], r["decided_by"], "%s %s" % (r["request_no"], r["approval_ref"] or "") , final if final is not None else r["est_value"],
                             note or r["remarks"], a["status"], user, now()))
                d.run("UPDATE assets SET status=?, updated_at=?, updated_by=? WHERE id=?", (status, now(), user, r["asset_id"]))
                d.run("UPDATE disposal_requests SET status='Completed', disposal_date=?, final_value=?, completed_by=?, completed_at=?, legacy_disposal_id=?, updated_at=? WHERE id=? AND status='Approved'",
                      (when, final, user, now(), cur.lastrowid, now(), rid))
                n, errs = save_uploads(d, request.files.getlist("files"), "disposal_request", rid, user)
                dsvc.log_event(d, rid, "Disposal completed", user, "Asset now %s" % status)
                audit("Asset disposed/retired", "Disposal", r["code"], "%s; %s; approved by %s; now %s" % (r["request_no"], r["reason"], r["decided_by"], status))
                dsvc.sync_candidates(d, "disposal", in_tx=True)
            for e in errs:
                flash(e, "warn")
            flash("%s is now %s. The disposal record is permanent." % (r["code"], status.lower()), "ok")
        else:
            abort(400)
    except ValueError as e:
        flash(str(e), "error")
    return redirect(url_for("disposal.detail", rid=rid))


# ---- old URLs keep working
@bp.route("/disposals")
def legacy_list():
    return redirect(url_for("disposal.index"), 301)


@bp.route("/disposals/new")
def legacy_new():
    return redirect(url_for("disposal.new", **request.args), 301)
