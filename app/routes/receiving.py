"""New equipment: the Department Administrator receives what the Purchasing Officer bought for the department -
updates its status/condition and assigns a location or room."""
from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for

from ..constants import CONDITIONS, INACTIVE_STATUSES, ROM_TYPES, STATUSES
from ..db import audit, get_db, now, today
from ..security import can_asset, perm_required, require_asset, scope_sql, unrestricted
from ..services import assets as asvc
from ..services import rooms as rsvc
from ..services import specs as spx
from ..services.common import clean, masters, paginate, to_int

bp = Blueprint("receiving", __name__)
ACTIVE_STATUSES = [s for s in STATUSES if s not in INACTIVE_STATUSES]
AWAITING = "a.purchase_id IS NOT NULL AND a.archived=0 AND a.room_id IS NULL AND a.location_id IS NULL AND a.status NOT IN ('Retired','Disposed','Lost')"
LIMIT = 200


def _rooms_for_user(d):
    """Rooms an administrator of a department may put its equipment in: its own department's rooms and shared (no-department) rooms."""
    if unrestricted():
        return d.all("SELECT r.id, r.room_no, r.floor, r.building, r.department_id FROM rooms r WHERE r.active=1 ORDER BY r.floor, r.room_no")
    return d.all("SELECT r.id, r.room_no, r.floor, r.building, r.department_id FROM rooms r WHERE r.active=1 AND (r.department_id IS NULL OR r.department_id=?) ORDER BY r.floor, r.room_no",
                 (g.user["department_id"],))


def apply_update(d, a, status=None, condition=None, room_id=None, location_id=None, remarks=None, specs=None):
    """Update one asset inside its own transaction. Returns a short description of what changed ('' if nothing). Raises ValueError."""
    done = []
    if a["archived"] or a["status"] in INACTIVE_STATUSES:
        raise ValueError("%s is %s and can no longer be updated here." % (a["asset_id"], "archived" if a["archived"] else a["status"].lower()))
    if status and status != a["status"]:
        if status not in ACTIVE_STATUSES:
            raise ValueError("%s: status '%s' cannot be set here (retire or dispose of equipment through the disposal workflow)." % (a["asset_id"], status))
        done.append(("status", a["status"], status))
    if condition and condition != a["condition"]:
        if condition not in CONDITIONS:
            raise ValueError("%s: unknown condition '%s'." % (a["asset_id"], condition))
        done.append(("condition", a["condition"], condition))
    if room_id and location_id:
        raise ValueError("%s: choose either a room or a location, not both (a room already sets the location)." % a["asset_id"])
    if room_id:
        if not can_asset(a, "transfer"):
            raise ValueError("%s: you are not allowed to assign a room to this asset." % a["asset_id"])
        room = d.one("SELECT * FROM rooms WHERE id=?", (room_id,))
        if not room:
            raise ValueError("%s: that room does not exist." % a["asset_id"])
        if room["department_id"] and room["department_id"] != a["department_id"]:
            raise ValueError("%s: room %s belongs to another department. Choose one of your own department's rooms or a shared room." % (a["asset_id"], room["room_no"]))
    spec_changes = []
    if specs is not None and spx.is_computer(d, a["category_id"]):
        spec_changes = [(k, a[k], specs[k]) for k in spx.KEYS if (a[k] or None) != (specs[k] or None)]
    if not (done or room_id or location_id or spec_changes):
        return ""
    with d.tx():
        if spec_changes:
            sets = ",".join("%s=?" % k for k, _o, _n in spec_changes)
            d.run("UPDATE assets SET %s, updated_at=?, updated_by=? WHERE id=?" % sets, [n for _k, _o, n in spec_changes] + [now(), g.user["username"], a["id"]])
            audit("Specifications updated", "Assets", a["asset_id"], "; ".join("%s: %r -> %r" % x for x in spec_changes))
        if done:
            sets = ",".join("%s=?" % k for k, _o, _n in done)
            d.run("UPDATE assets SET %s, updated_at=?, updated_by=? WHERE id=?" % sets, [n for _k, _o, n in done] + [now(), g.user["username"], a["id"]])
            audit("Status updated" if any(k == "status" for k, _o, _n in done) else "Condition updated", "Assets", a["asset_id"],
                  "; ".join("%s: %r -> %r" % x for x in done) + (("; " + remarks) if remarks else ""))
        if room_id:
            a2 = d.one("SELECT * FROM assets WHERE id=?", (a["id"],))
            rsvc.move_asset(d, a2, room_id, None, None, "Installation", remarks or "New equipment placement", today())
            done.append(("room", None, room_id))
        elif location_id:
            loc = d.one("SELECT * FROM locations WHERE id=? AND active=1", (location_id,))
            if not loc:
                raise ValueError("%s: unknown location." % a["asset_id"])
            d.run("UPDATE assets SET location_id=?, updated_at=?, updated_by=? WHERE id=?", (location_id, now(), g.user["username"], a["id"]))
            audit("Location assigned", "Assets", a["asset_id"], "location -> %s" % loc["label"])
            done.append(("location", None, location_id))
    return ", ".join([k for k, _o, _n in done] + (["specifications"] if spec_changes else []))


AWAIT = "(a.purchase_id IS NOT NULL AND a.room_id IS NULL AND a.location_id IS NULL AND a.status NOT IN ('Retired','Disposed','Lost'))"
PLACED = "(a.room_id IS NOT NULL OR a.location_id IS NOT NULL)"
PERIODS = ("30", "90", "365")
PER_PAGE = 50
FROM = """FROM assets a LEFT JOIN purchases pu ON pu.id=a.purchase_id LEFT JOIN departments dp ON dp.id=a.department_id LEFT JOIN categories c ON c.id=a.category_id
          LEFT JOIN rooms rm ON rm.id=a.room_id LEFT JOIN locations lc ON lc.id=a.location_id"""
SELECT = """SELECT a.*, c.name AS category, dp.name AS department, pu.purchase_no, pu.id AS pid, pu.supplier, rm.room_no, rm.floor, lc.label AS location_label,
            COALESCE(a.acquisition_cost, a.purchase_cost, 0) AS cost """


def _query(d):
    """Filters shared by the page and the export. Returns (where_sql, params, ctx). The access scope is always applied first."""
    a = request.args
    ss, sp = scope_sql("a")
    w, p = ["a.archived=0"], []
    q = (a.get("q") or "").strip()
    if q:
        like = "%" + q.replace("%", "").replace("_", "") + "%"
        w.append("(a.asset_id LIKE ? OR a.name LIKE ? OR a.serial_no LIKE ? OR a.brand LIKE ? OR a.model LIKE ?)")
        p += [like] * 5
    dep, cat = to_int(a.get("department_id")), to_int(a.get("category_id"))
    if unrestricted() and dep is not None:
        w.append("a.department_id=?")
        p.append(dep)
    if cat is not None:
        w.append("a.category_id=?")
        p.append(cat)
    if a.get("status") in STATUSES:
        w.append("a.status=?")
        p.append(a["status"])
    if (a.get("purchase") or "").strip():
        w.append("pu.purchase_no LIKE ?")
        p.append("%" + a["purchase"].strip().replace("%", "") + "%")
    dated = False
    for key, op in (("date_from", ">="), ("date_to", "<=")):
        if (a.get(key) or "").strip():
            w.append("substr(a.created_at,1,10)%s?" % op)
            p.append(a[key].strip())
            dated = True
    period = a.get("period") if a.get("period") in PERIODS else "90"
    # recent = recorded within the period, or (for purchased equipment) updated in the last 30 days - so an item does not vanish the moment it is received
    recent = "1=1" if dated else ("(substr(a.created_at,1,10)>=date('now','-%s days') OR (a.purchase_id IS NOT NULL AND substr(a.updated_at,1,10)>=date('now','-30 days')))" % period)
    return " AND ".join(w) + ss, p + sp, dict(period=period, recent=recent, dated=dated)


def _tab_sql(tab, ctx):
    return {"waiting": AWAIT, "placed": "(%s AND %s)" % (ctx["recent"], PLACED)}.get(tab, "(%s OR %s)" % (ctx["recent"], AWAIT))


def _rooms_labelled(d):
    return [dict(r, label=("%s / %s%s" % (r["floor"], r["room_no"], (" (%s)" % r["building"]) if r["building"] else ""))) for r in _rooms_for_user(d)]


@bp.route("/receiving")
@perm_required("view")
def index():
    d = get_db()
    W, P, ctx = _query(d)
    counts = {t: d.val("SELECT COUNT(*) " + FROM + " WHERE " + W + " AND " + _tab_sql(t, ctx), P) for t in ("waiting", "placed", "all")}
    tab = request.args.get("tab")
    if tab not in counts:
        tab = "waiting" if (can_update() and counts["waiting"]) else "all"
    TW = W + " AND " + _tab_sql(tab, ctx)
    total = counts[tab]
    page, pages = paginate(total, to_int(request.args.get("page")) or 1, PER_PAGE)
    rows = d.all(SELECT + FROM + " WHERE " + TW + " ORDER BY a.id DESC LIMIT %d OFFSET ?" % PER_PAGE, P + [(page - 1) * PER_PAGE])
    value = d.val("SELECT COALESCE(SUM(COALESCE(a.acquisition_cost, a.purchase_cost, 0)),0) " + FROM + " WHERE " + TW, P)
    editable = {r["id"]: can_asset(r, "update") for r in rows}
    qs = {k: v for k, v in request.args.items() if k != "page"}
    qs["tab"] = tab
    return render_template("receiving/index.html", rows=rows, total=total, tab=tab, counts=counts, value=value, page=page, pages=pages, per=PER_PAGE, qs=qs, args=request.args, ctx=ctx,
                           editable=editable, can_edit=can_update(), rooms=_rooms_labelled(d), m=masters(d), statuses=ACTIVE_STATUSES, conditions=CONDITIONS,
                           depts=d.all("SELECT id, name FROM departments WHERE active=1 ORDER BY name"), cats=d.all("SELECT id, name FROM categories WHERE active=1 ORDER BY name"),
                           all_depts=unrestricted(), back=request.full_path.rstrip("?"))


def can_update():
    from ..security import can
    return can("asset_update")


@bp.route("/receiving/export.<fmt>")
@perm_required("export")
def export(fmt):
    from .rooms import _tabular
    d = get_db()
    W, P, ctx = _query(d)
    tab = request.args.get("tab") if request.args.get("tab") in ("waiting", "placed", "all") else "all"
    rows = d.all(SELECT + FROM + " WHERE " + W + " AND " + _tab_sql(tab, ctx) + " ORDER BY a.id DESC LIMIT 20000", P)
    head = ["Inventory no.", "Equipment", "Brand", "Model", "Serial no.", "Category", "Department", "Purchase no.", "Supplier", "Recorded", "Recorded by", "Cost (PHP)", "Status", "Condition",
            "Room", "Location", "Placement"]
    data = [[r["asset_id"], r["name"], r["brand"] or "", r["model"] or "", r["serial_no"] or "", r["category"] or "", r["department"] or "", r["purchase_no"] or "", r["supplier"] or "",
             (r["created_at"] or "")[:10], r["created_by"] or "", r["cost"], r["status"], r["condition"], ("%s / %s" % (r["floor"], r["room_no"])) if r["room_no"] else "",
             r["location_label"] or "", "Placed" if (r["room_id"] or r["location_id"]) else "Awaiting placement"] for r in rows]
    with d.tx():
        audit("New equipment exported", "Assets", tab, "%s, %d rows" % (fmt.upper(), len(data)))
    return _tabular(head, data, "new-equipment-" + tab, fmt)


@bp.route("/receiving", methods=["POST"])
@perm_required("asset_update")
def save():
    d = get_db()
    ok, errs = 0, []
    for rid in request.form.getlist("ids")[:PER_PAGE * 2]:
        a = d.one("SELECT * FROM assets WHERE id=?", (to_int(rid),))
        if not a or not can_asset(a, "update"):
            errs.append("An item in the list is not in your department's inventory and was skipped.")
            continue
        try:
            if apply_update(d, a, request.form.get("status_%s" % rid), request.form.get("condition_%s" % rid), to_int(request.form.get("room_%s" % rid)),
                            to_int(request.form.get("location_%s" % rid))):
                ok += 1
        except ValueError as e:
            errs.append(str(e))
    if ok:
        flash("%d item(s) updated." % ok, "ok")
    for e in errs[:10]:
        flash(e, "error")
    if len(errs) > 10:
        flash("... and %d more problems." % (len(errs) - 10), "error")
    if not ok and not errs:
        flash("Nothing was changed. Choose a status, condition, room or location for the items you received.", "warn")
    back = request.form.get("back") or ""
    return redirect(back if back.startswith("/receiving") and "//" not in back and "\\" not in back else url_for("receiving.index"))


@bp.route("/assets/<key>/update", methods=["GET", "POST"])
@perm_required("asset_update")
def update(key):
    d = get_db()
    a = asvc.find_asset(d, key)
    require_asset(a, "update")
    if request.method == "POST":
        try:
            done = apply_update(d, a, request.form.get("status"), request.form.get("condition"), to_int(request.form.get("room_id")), to_int(request.form.get("location_id")),
                                clean(request.form.get("remarks"), 500), specs=spx.read(request.form) if spx.is_computer(d, a["category_id"]) else None)
            flash("%s updated (%s)." % (a["asset_id"], done) if done else "Nothing was changed.", "ok" if done else "warn")
            return redirect(url_for("assets.detail", key=a["asset_id"]))
        except ValueError as e:
            flash(str(e), "error")
    if a["archived"] or a["status"] in INACTIVE_STATUSES:
        abort(400)
    return render_template("receiving/update.html", a=a, rooms=_rooms_for_user(d), m=masters(d), statuses=ACTIVE_STATUSES, conditions=CONDITIONS,
                           is_computer=spx.is_computer(d, a["category_id"]), rom_types=ROM_TYPES)
