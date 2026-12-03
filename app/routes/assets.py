import json
import os

from flask import (Blueprint, Response, abort, current_app, flash, g, redirect, render_template, request,
                   send_file, url_for)

from ..constants import CONDITIONS, INACTIVE_STATUSES, ROM_TYPES, STATUSES
from ..db import audit, get_db, get_setting, next_asset_id, now, today
from ..security import allowed_for_new, can, direct_entry_allowed, log_denied, perm_required, unrestricted, require_asset
from ..services import assets as asvc
from ..services import specs as spx
from ..services import branding as brand
from ..services import mail, pdfs
from ..services.common import clean, masters, paginate, to_date, to_float, to_int
from ..services.files import attachments_for, save_uploads
from .main import qr_base_url

bp = Blueprint("assets", __name__)

SORTS = {"asset_id": "a.asset_id", "name": "a.name", "category": "c.name", "accountable": "e.full_name",
         "location": "l.label", "status": "a.status", "condition": "a.condition", "cost": "value", "updated": "a.updated_at"}


@bp.route("/assets")
def listing():
    d = get_db()
    where, params = asvc.build_filter(request.args)
    sort = request.args.get("sort", "asset_id")
    direction = "DESC" if request.args.get("dir") == "desc" else "ASC"
    order = SORTS.get(sort, "a.asset_id")
    total = d.val("SELECT COUNT(*) " + asvc.FROM_ASSETS + where, params)
    per = 25
    page, pages = paginate(total, to_int(request.args.get("page")) or 1, per)
    rows = d.all(asvc.BASE + where + " ORDER BY %s %s, a.id LIMIT ? OFFSET ?" % (order, direction), params + [per, (page - 1) * per])
    qs = {k: v for k, v in request.args.items() if k not in ("page",)}
    return render_template("assets/list.html", rows=rows, total=total, page=page, pages=pages, m=masters(d), args=request.args,
                           qs=qs, sort=sort, direction=direction, pending_sql=asvc.pending_sql())


def _form_values(d, existing=None):
    f = request.form
    v = {}
    name = clean(f.get("name"), 200)
    if not name:
        raise ValueError("Asset name is required.")
    v["name"] = name
    v["description"] = clean(f.get("description"), 2000)
    v["category_id"] = to_int(f.get("category_id"))
    for k in ("subcategory", "brand", "model", "serial_no", "supplier", "invoice_no", "custodian", "current_location", "remarks"):
        v[k] = clean(f.get(k), 1000 if k == "remarks" else 200)
    v["acquisition_date"] = to_date(f.get("acquisition_date"), "Acquisition date")
    v["purchase_date"] = to_date(f.get("purchase_date"), "Purchase date")
    v["warranty_expiry"] = to_date(f.get("warranty_expiry"), "Warranty expiration")
    for k in ("purchase_cost", "acquisition_cost"):
        v[k] = to_float(f.get(k))
        if v[k] is not None and v[k] < 0:
            raise ValueError("Costs cannot be negative.")
    cond = f.get("condition") or "Good"
    if cond not in CONDITIONS:
        raise ValueError("Choose a valid condition.")
    v["condition"] = cond
    st = f.get("status") or "Available"
    if st not in STATUSES:
        raise ValueError("Choose a valid status.")
    v["status"] = st
    if v["category_id"] and not d.val("SELECT 1 FROM categories WHERE id=?", (v["category_id"],)):
        raise ValueError("Unknown category.")
    v.update(spx.for_category(d, v["category_id"], spx.read(f)))    # OS / CPU / RAM / ROM / ROM type: Laptop and Desktop only
    if v["serial_no"]:
        dup = d.one("SELECT asset_id FROM assets WHERE serial_no=? COLLATE NOCASE AND id<>? AND archived=0", (v["serial_no"], existing["id"] if existing else 0))
        if dup:
            raise ValueError("Serial number already belongs to %s." % dup["asset_id"])
    return v


def _spec_ctx(d):
    return dict(computer_ids=spx.computer_category_ids(d), rom_types=ROM_TYPES)


def _blank():
    return {k: "" for k in ("name", "description", "category_id", "subcategory", "brand", "model", "serial_no", "acquisition_date",
                           "purchase_date", "supplier", "purchase_cost", "acquisition_cost", "invoice_no", "warranty_expiry",
                           "employee_id", "custodian", "department_id", "assigned_date", "location_id", "current_location",
                           "remarks", "property_no", "os_version", "cpu", "ram", "rom", "rom_type")} | {"condition": "Good", "status": "Available"}


@bp.route("/assets/new", methods=["GET", "POST"])
@perm_required("asset_write")
def new():
    d = get_db()
    if not direct_entry_allowed():
        flash("New equipment is entered through Purchases. Record the purchase and the inventory numbers are created automatically.", "warn")
        return redirect(url_for("purchases.new") if can("purchase") else url_for("assets.listing"))
    if request.method == "POST":
        try:
            v = _form_values(d)
            v["employee_id"] = to_int(request.form.get("employee_id"))
            v["department_id"] = to_int(request.form.get("department_id"))
            v["location_id"] = to_int(request.form.get("location_id"))
            v["assigned_date"] = to_date(request.form.get("assigned_date"), "Assigned date") or (today() if v["employee_id"] else None)
            if v["employee_id"] and not v["department_id"]:
                v["department_id"] = d.val("SELECT department_id FROM employees WHERE id=?", (v["employee_id"],))
            if not unrestricted():
                if not v["department_id"]:
                    v["department_id"] = g.user["department_id"]      # restricted users register into their own department by default
                if not allowed_for_new(v["department_id"], v.get("category_id"), v["location_id"], None, "add"):
                    log_denied("add asset in department #%s refused" % v["department_id"])
                    raise ValueError("You are not authorised to register assets for that department.")
            if v["employee_id"] and v["status"] == "Available":
                v["status"] = "Assigned"
            prop = clean(request.form.get("property_no"), 60)
            with d.tx():
                aid = next_asset_id(d)
                prop = prop or aid
                if d.val("SELECT 1 FROM assets WHERE property_no=? COLLATE NOCASE OR asset_id=? COLLATE NOCASE", (prop, prop)) and prop != aid:
                    raise ValueError("Property number '%s' is already used." % prop)
                cols = list(v.keys()) + ["asset_id", "property_no", "created_at", "created_by", "updated_at", "updated_by"]
                vals = list(v.values()) + [aid, prop, now(), g.user["username"], now(), g.user["username"]]
                cur = d.run("INSERT INTO assets(%s) VALUES(%s)" % (",".join(cols), ",".join("?" * len(cols))), vals)
                rid = cur.lastrowid
                if v["employee_id"] or v["department_id"] or v["location_id"]:
                    d.run("INSERT INTO assignments(asset_id,action,new_employee_id,department_id,location_id,assigned_date,assigned_by,remarks,created_at)"
                          " VALUES(?,?,?,?,?,?,?,?,?)", (rid, "Initial assignment", v["employee_id"], v["department_id"], v["location_id"],
                                                         v["assigned_date"] or today(), g.user["username"], "Registered", now()))
                audit("Asset created", "Assets", aid, "%s (%s)" % (v["name"], prop))
                n, errs = save_uploads(d, request.files.getlist("files"), "asset", rid, g.user["username"])
            for e in errs:
                flash(e, "warn")
            mail.notify("asset_created", "New asset %s" % aid, "%s (%s) was registered by %s." % (v["name"], aid, g.user["username"]))
            flash("Asset %s registered." % aid, "ok")
            return redirect(url_for("assets.detail", key=aid))
        except ValueError as e:
            flash(str(e), "error")
            vals = _blank() | request.form.to_dict()
            return render_template("assets/form.html", a=vals, m=masters(d), mode="new", **_spec_ctx(d))
    return render_template("assets/form.html", a=_blank(), m=masters(d), mode="new", **_spec_ctx(d))


@bp.route("/assets/<key>")
def detail(key):
    d = get_db()
    a = asvc.find_asset(d, key)
    if not a:
        abort(404)
    require_asset(a, "view")
    rid = a["id"]
    L = "(SELECT label FROM locations WHERE id=%s)"
    E = "(SELECT full_name FROM employees WHERE id=%s)"
    Dp = "(SELECT name FROM departments WHERE id=%s)"
    assigns = d.all("SELECT s.*, %s AS pe, %s AS ne, %s AS dept, %s AS loc FROM assignments s WHERE asset_id=? ORDER BY s.id DESC"
                    % (E % "s.prev_employee_id", E % "s.new_employee_id", Dp % "s.department_id", L % "s.location_id"), (rid,))
    transfers = d.all("SELECT t.*, %s AS pl, %s AS nl, %s AS pe, %s AS ne, %s AS pd, %s AS nd FROM transfers t WHERE asset_id=? ORDER BY t.id DESC"
                      % (L % "t.prev_location_id", L % "t.new_location_id", E % "t.prev_employee_id", E % "t.new_employee_id",
                         Dp % "t.prev_department_id", Dp % "t.new_department_id"), (rid,))
    moves = d.all("""SELECT * FROM (
        SELECT m.moved_at AS "when", 'Room ' || lower(m.kind) AS kind, m.from_text AS f, m.to_text AS t, m.created_by AS who,
               COALESCE(m.reason,'') || CASE WHEN COALESCE(m.remarks,'')<>'' THEN ' - ' || m.remarks ELSE '' END AS why FROM room_movements m WHERE m.asset_id=?
        UNION ALL SELECT t.transfer_date, 'Transfer', COALESCE((SELECT label FROM locations WHERE id=t.prev_location_id),''), COALESCE((SELECT label FROM locations WHERE id=t.new_location_id),''),
               t.created_by, COALESCE(t.reason,'') FROM transfers t WHERE t.asset_id=?
        UNION ALL SELECT s.assigned_date, s.action, '', '', s.assigned_by, COALESCE(s.remarks,'') FROM assignments s WHERE s.asset_id=?
      ) ORDER BY "when" DESC""", (rid, rid, rid))
    insps = d.all("SELECT * FROM inspections WHERE asset_id=? ORDER BY id DESC", (rid,))
    maints = d.all("SELECT * FROM maintenance WHERE asset_id=? ORDER BY id DESC", (rid,))
    disp = d.all("SELECT * FROM disposals WHERE asset_id=? ORDER BY id DESC", (rid,))
    atts = attachments_for(d, "asset", rid)
    audits = d.all("SELECT * FROM audit_log WHERE module='Assets' AND record=? ORDER BY id DESC LIMIT 30", (a["asset_id"],)) if can("audit") else []
    open_sessions = d.all("SELECT i.id, i.name, (SELECT found FROM inv_items x WHERE x.session_id=i.id AND x.asset_id=?) AS found "
                          "FROM inv_sessions i WHERE status='Open' ORDER BY id DESC", (rid,))
    return render_template("assets/detail.html", a=a, moves=moves, assigns=assigns, transfers=transfers, insps=insps, maints=maints, disp=disp,
                           atts=atts, purchase_no=(d.val("SELECT purchase_no FROM purchases WHERE id=?", (a["purchase_id"],)) if a["purchase_id"] else None), audits=audits, open_sessions=open_sessions, pending=bool(d.val("SELECT 1 FROM assets a WHERE a.id=? AND " + asvc.pending_sql(), (rid,))),
                           via=request.args.get("via"))


@bp.route("/assets/<key>/edit", methods=["GET", "POST"])
@perm_required("asset_write")
def edit(key):
    d = get_db()
    a = asvc.find_asset(d, key)
    require_asset(a, "edit")
    if request.method == "POST":
        try:
            v = _form_values(d, a)
            if not unrestricted() and v.get("department_id") != a["department_id"] and not allowed_for_new(v.get("department_id"), v.get("category_id"), v.get("location_id"), None, "add"):
                log_denied("move asset %s to department #%s refused" % (a["asset_id"], v.get("department_id")))
                raise ValueError("You are not authorised to move this asset into that department.")
            prop = clean(request.form.get("property_no"), 60) or a["property_no"]
            if prop.lower() != a["property_no"].lower() and d.val("SELECT 1 FROM assets WHERE (property_no=? COLLATE NOCASE OR asset_id=? COLLATE NOCASE) AND id<>?", (prop, prop, a["id"])):
                raise ValueError("Property number '%s' is already used." % prop)
            v["property_no"] = prop
            changes = []
            for k, new in v.items():
                old = a[k]
                if (old if old is not None else "") != (new if new is not None else ""):
                    changes.append("%s: %r -> %r" % (k, old, new))
            with d.tx():
                sets = ",".join("%s=?" % k for k in v) + ",updated_at=?,updated_by=?"
                d.run("UPDATE assets SET %s WHERE id=?" % sets, list(v.values()) + [now(), g.user["username"], a["id"]])
                audit("Asset updated", "Assets", a["asset_id"], "; ".join(changes) or "No field changes")
                n, errs = save_uploads(d, request.files.getlist("files"), "asset", a["id"], g.user["username"])
            for e in errs:
                flash(e, "warn")
            flash("Changes saved.", "ok")
            return redirect(url_for("assets.detail", key=a["asset_id"]))
        except ValueError as e:
            flash(str(e), "error")
            vals = dict(a) | request.form.to_dict()
            return render_template("assets/form.html", a=vals, m=masters(d), mode="edit", asset=a, **_spec_ctx(d))
    return render_template("assets/form.html", a=a, m=masters(d), mode="edit", asset=a, **_spec_ctx(d))


@bp.route("/assets/<key>/quick-update", methods=["GET", "POST"])
def quick_update(key):
    """Mobile-first, limited update path; server-side scope is checked independently of the UI."""
    if not (can("asset_update") or can("asset_write")):
        abort(403)
    d = get_db()
    a = asvc.find_asset(d, key)
    require_asset(a, "update" if can("asset_update") else "edit")
    if a["archived"] or a["status"] in INACTIVE_STATUSES:                 # a retired / disposed / lost / archived asset must never be revived from a phone
        flash("%s is %s and can no longer be updated here." % (a["asset_id"], "archived" if a["archived"] else a["status"].lower()), "error")
        return redirect(url_for("assets.detail", key=a["asset_id"], via="qr"))
    if request.method == "POST":
        condition = request.form.get("condition") or a["condition"]
        status = request.form.get("status") or a["status"]
        remarks = clean(request.form.get("remarks"), 1000)
        allowed_statuses = [x for x in STATUSES if x not in INACTIVE_STATUSES]       # 'Lost' too: write-offs go through their own workflow
        if condition not in CONDITIONS or status not in allowed_statuses:
            abort(400, "Choose a valid condition and status.")
        prev = {"condition": a["condition"], "status": a["status"], "remarks": a["remarks"] or ""}
        new = {"condition": condition, "status": status, "remarks": remarks}
        try:
            with d.tx():
                d.run("UPDATE assets SET condition=?,status=?,remarks=?,updated_at=?,updated_by=? WHERE id=?",
                      (condition, status, remarks, now(), g.user["username"], a["id"]))
                n, errs = save_uploads(d, request.files.getlist("files"), "asset", a["id"], g.user["username"], "Quick update")
                detail = "Quick update: %s -> %s; %s -> %s; remarks updated" % (prev["condition"], condition, prev["status"], status)
                audit("Asset quick update", "Assets", a["asset_id"], detail)
                d.run("""INSERT INTO qr_activity(user_id,username,asset_row_id,asset_id,action,previous_values,new_values,
                         location,department,remarks,created_at,ip) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                      (g.user["id"], g.user["username"], a["id"], a["asset_id"], "Quick update",
                       json.dumps(prev, ensure_ascii=False), json.dumps(new, ensure_ascii=False),
                       a["location"] if "location" in a.keys() else "", a["department"] if "department" in a.keys() else "",
                       remarks, now(), request.remote_addr or ""))
            for e in errs:
                flash(e, "warn")
            flash("Quick update saved.", "ok")
            return redirect(url_for("assets.detail", key=a["asset_id"], via="qr"))
        except ValueError as e:
            flash(str(e), "error")
    return render_template("assets/quick_update.html", a=a, conditions=CONDITIONS,
                           statuses=[x for x in STATUSES if x not in INACTIVE_STATUSES])


@bp.route("/assets/<key>/archive", methods=["POST"])
@perm_required("asset_archive")
def archive(key):
    d = get_db()
    a = asvc.find_asset(d, key)
    require_asset(a, "archive")
    restore = request.form.get("restore") == "1"
    from ..services import approvals as apr
    if not restore and apr.setting_on("asset_archive"):
        reason = clean(request.form.get("reason"), 300)
        if not reason:
            flash("Give a reason: archiving needs a second person's approval.", "error")
            return redirect(url_for("assets.detail", key=a["asset_id"]))
        try:
            with d.tx():
                aid, ref = apr.request_approval(d, "asset_archive", "Archive %s" % a["asset_id"], "%s (%s). Reason: %s" % (a["asset_id"], a["name"], reason),
                                                "asset", a["id"], a["department_id"], dict(restore=False, reason=reason))
        except apr.ApprovalError as e:
            flash(str(e), "error")
            return redirect(url_for("assets.detail", key=a["asset_id"]))
        flash("Sent for approval (%s). The asset is archived once another authorised person approves." % ref, "ok")
        return redirect(url_for("approvals.detail", aid=aid))
    with d.tx():
        d.run("UPDATE assets SET archived=?, updated_at=?, updated_by=? WHERE id=?", (0 if restore else 1, now(), g.user["username"], a["id"]))
        audit("Asset restored" if restore else "Asset archived", "Assets", a["asset_id"], clean(request.form.get("reason")) or "")
    flash("Asset %s." % ("restored to the register" if restore else "archived. Its history is kept and it can be restored"), "ok")
    return redirect(url_for("assets.detail", key=a["asset_id"]))


@bp.route("/assets/<key>/upload", methods=["POST"])
@perm_required("asset_write")
def upload(key):
    d = get_db()
    a = asvc.find_asset(d, key)
    require_asset(a, "edit")
    with d.tx():
        n, errs = save_uploads(d, request.files.getlist("files"), "asset", a["id"], g.user["username"], clean(request.form.get("caption"), 200) or "")
        if n:
            audit("Attachment added", "Assets", a["asset_id"], "%d file(s)" % n)
    for e in errs:
        flash(e, "warn")
    if n:
        flash("%d file(s) attached." % n, "ok")
    return redirect(url_for("assets.detail", key=a["asset_id"]) + "#files")


@bp.route("/files/<int:fid>/remove", methods=["POST"])
@perm_required("asset_write")
def remove_file(fid):
    d = get_db()
    f = d.one("SELECT * FROM attachments WHERE id=? AND entity_type='asset'", (fid,))
    if not f:
        abort(404)
    a = d.one("SELECT * FROM assets WHERE id=?", (f["entity_id"],))
    require_asset(a, "edit")                 # object-level check: the permission alone is not enough, the asset must be in this person's department/scope
    with d.tx():
        d.run("DELETE FROM attachments WHERE id=?", (fid,))
        audit("Attachment removed", "Assets", a["asset_id"], f["filename"])
    try:
        os.remove(os.path.join(current_app.config["UPLOAD_DIR"], f["stored_name"]))
    except OSError:
        pass
    flash("Attachment removed.", "ok")
    return redirect(url_for("assets.detail", key=a["asset_id"]) + "#files")


# ------------------------------------------------------------ tags
from io import BytesIO  # noqa: E402
from ..services import tags as tg  # noqa: E402
from ..security import asset_visible, can_asset, require_asset  # noqa: E402


def _settings():
    d = get_db()
    return {r["key"]: r["value"] for r in d.all("SELECT key,value FROM settings WHERE key LIKE 'tag_%' OR key='ui_font'")}


def _opts():
    try:
        o = tg.options_from(request.args if request.method == "GET" else request.values, _settings())
        o["logo_file"] = brand.logo_path(current_app.config["UPLOAD_DIR"])
        return o
    except tg.TagError as e:
        abort(400, str(e))


def _selected_assets():
    """Ids list, or every asset matching the filter when select=all_filtered (server-side, so >300 works)."""
    d = get_db()
    vals = request.values
    if vals.get("select") == "all_filtered":
        where, params = asvc.build_filter(vals)
        rows = d.all(asvc.BASE + where + " ORDER BY a.asset_id LIMIT ?", params + [tg.MAX_TAGS + 1])
    else:
        ids = [x for x in (vals.get("ids") or "").split(",") if x] + vals.getlist("ids")
        seen, rows = set(), []
        for i in ids:
            a = asvc.find_asset(d, str(i).strip())
            if a and a["id"] not in seen and asset_visible(a):
                seen.add(a["id"])
                rows.append(a)
    if len(rows) > tg.MAX_TAGS:
        abort(400, "Select at most %d tags at a time." % tg.MAX_TAGS)
    return rows


def _brand():
    return get_setting("brand_name") or "EVLI Inventory System"


@bp.route("/tags", methods=["GET"])
@perm_required("tags")
def tags():
    d = get_db()
    where, params = asvc.build_filter(request.args)
    total = d.val("SELECT COUNT(*) " + asvc.FROM_ASSETS + where, params)
    rows = d.all(asvc.BASE + where + " ORDER BY a.asset_id LIMIT 300", params)
    from ..constants import CONDITIONS
    qs = {k: v for k, v in request.args.items() if v}
    return render_template("assets/tags.html", rows=rows, total=total, m=masters(d), args=request.args, qs=qs, conditions=CONDITIONS,
                           presets=tg.PRESETS, papers=list(tg.PAPERS), st=_settings(), field_groups=tg.FIELD_GROUPS, chosen=tg.default_fields(_settings()), note_max=tg.NOTE_MAX)


@bp.route("/tags/export", methods=["GET", "POST"])
@perm_required("tags")
def tags_export():
    """One endpoint for every bulk output: fmt = preview | pdf | png | jpg (ZIP of images)."""
    fmt = request.values.get("fmt", "preview")
    o = _opts()
    assets = _selected_assets()
    if not assets:
        flash("Select at least one asset to print tags for.", "warn")
        return redirect(url_for("assets.tags"))
    d = get_db()
    base = qr_base_url()
    org = get_setting("org_name")
    try:
        if fmt == "preview":
            geo = tg.sheet_geometry(o)
            per = geo["cols"] * geo["rows"]
            q = {k: (v if len(v) > 1 else v[0]) for k, v in request.values.lists() if k not in ("fmt", "_csrf")}    # keeps every ticked asset and every chosen detail
            clipped = tg.check_fit(assets, o, current_app.config["ROOT"], geo)
            return render_template("assets/tag_preview.html", assets=assets[:48], total=len(assets), geo=geo, pages=-(-len(assets) // per), q=q, o=o, clipped=clipped)
        with d.tx():
            audit("Tags exported", "Assets", ",".join(a["asset_id"] for a in assets[:20]), "%d tag(s) as %s" % (len(assets), fmt.upper()))
        if fmt == "pdf":
            from ..services import pdfs
            buf, geo, pages = tg.tags_pdf(assets, base, org, _brand(), current_app.config["ROOT"], o, pdfs.tag_fonts(o.get("font")))
            return send_file(buf, mimetype="application/pdf", download_name="asset-tags.pdf", as_attachment=request.values.get("dl") == "1")
        if fmt in ("png", "jpg"):
            buf = tg.tags_zip(assets, base, org, _brand(), current_app.config["ROOT"], o, fmt)
            return send_file(buf, mimetype="application/zip", download_name="asset-tags-%s.zip" % fmt, as_attachment=True)
    except tg.TagError as e:
        flash(str(e), "error")
        return redirect(url_for("assets.tags"))
    abort(400)


@bp.route("/assets/<key>/tag.<fmt>")
@perm_required("tags")
def tag_single(key, fmt):
    if fmt not in ("png", "jpg", "jpeg"):
        abort(404)
    d = get_db()
    a = asvc.find_asset(d, key)
    if not a or not asset_visible(a):
        abort(404)
    o = _opts()
    try:
        data, mime, ext = tg.tag_image(a, qr_base_url(), get_setting("org_name"), _brand(), current_app.config["ROOT"], o, fmt)
    except tg.TagError as e:
        abort(400, str(e))
    if request.args.get("dl") == "1":
        with d.tx():
            audit("Tag exported", "Assets", a["asset_id"], "%s %gx%g mm %d dpi" % (ext.upper(), o["w"], o["h"], o["dpi"]))
    return Response(data, mimetype=mime, headers={"Content-Disposition": '%s; filename="%s.%s"' % ("attachment" if request.args.get("dl") == "1" else "inline", a["asset_id"], ext)})


# old URLs
@bp.route("/tags/preview")
@perm_required("tags")
def tags_preview():
    return redirect(url_for("assets.tags_export", fmt="preview", ids=request.args.get("ids", "")))


@bp.route("/tags/pdf")
@perm_required("tags")
def tags_pdf():
    return redirect(url_for("assets.tags_export", fmt="pdf", ids=request.args.get("ids", ""), dl=request.args.get("dl", "")))
