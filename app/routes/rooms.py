"""Hotel Room Master, room equipment, room-to-room transfers, room inspections (expected vs actual)."""
import csv
import io
import re
import sqlite3

from flask import (Blueprint, Response, abort, flash, g, jsonify, redirect, render_template, request, send_file, url_for)

from ..constants import INSPECTION_CONDITIONS
from ..db import audit, get_db, next_doc_no, now, today
from ..security import add_scope, can, can_asset, log_denied, perm_required, require_asset, scope_sql
from ..services import assets as asvc
from ..services import mail
from ..services import rooms as rsvc
from ..services.common import clean, masters, paginate, to_date, to_int
from .workflow import file_inspection

bp = Blueprint("rooms", __name__)
ROOM_NO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._/\-]{0,19}")
ACTIVE_ASSET = "a.archived=0 AND a.status NOT IN ('Retired','Disposed','Lost')"


def _lists(d):
    return dict(types=d.all("SELECT * FROM room_types WHERE active=1 ORDER BY name"), statuses=d.all("SELECT * FROM room_statuses WHERE active=1 ORDER BY name"),
                depts=d.all("SELECT id,name FROM departments WHERE active=1 ORDER BY name"), locs=d.all("SELECT id,label FROM locations WHERE active=1 ORDER BY label"),
                floors=[r[0] for r in d.all("SELECT DISTINCT floor FROM rooms ORDER BY floor")])


def _view_scope():
    """Room pages list rooms to everyone (a room number is not confidential), but the EQUIPMENT in a room is filtered by the viewer's access scope,
    exactly like every other asset list: a department user sees only their department's items. People in the configured audit departments
    (Housekeeping, IT, Engineering, Finance by default - Settings > Room audit access) and property-wide roles see every item in every room."""
    return scope_sql("a")


def _room_or_404(d, rid):
    r = rsvc.get_room(d, rid)
    if not r:
        abort(404)
    return r


def _floor_key(f):
    m = re.match(r"-?\d+", str(f))
    return (0, int(m.group()), str(f)) if m else (1, 0, str(f))


# ------------------------------------------------------------------ Room inventory: Floor -> Room -> Equipment
@bp.route("/rooms")
def index():
    d = get_db()
    ss, sp = _view_scope()
    w, p = [], []
    if request.args.get("show") != "all":
        w.append("rm.active=1")
    q = (request.args.get("q") or "").strip()
    if q:
        w.append("(rm.room_no LIKE ? OR rm.building LIKE ? OR rm.remarks LIKE ?)")
        p += ["%" + q + "%"] * 3
    for key, col in (("floor", "rm.floor"), ("room_type_id", "rm.room_type_id"), ("status_id", "rm.status_id"), ("department_id", "rm.department_id")):
        if (request.args.get(key) or "").strip():
            w.append(col + "=?")
            p.append(request.args[key])
    # three set-based queries (one pass over assets each) instead of three sub-selects per room: ~100x faster on large hotels
    equip = {r["room_id"]: (r["n"], r["bad"]) for r in d.all(
        "SELECT a.room_id, COUNT(*) n, SUM(CASE WHEN a.condition IN ('Poor','Damaged','Unserviceable') THEN 1 ELSE 0 END) bad FROM assets a WHERE a.room_id IS NOT NULL AND "
        + ACTIVE_ASSET + ss + " GROUP BY a.room_id", sp)}
    missing = {r["room_id"]: r["n"] for r in d.all(
        """SELECT x.room_id, COUNT(*) n FROM room_expected x JOIN assets a ON a.id=x.asset_id WHERE a.archived=0 AND a.status NOT IN ('Retired','Disposed')
           AND (a.room_id IS NOT x.room_id OR a.status IN ('Missing','Lost'))""" + ss + " GROUP BY x.room_id", sp)}
    rows = []
    for r in d.all("""SELECT rm.*, rt.name AS room_type, rs.name AS room_status, dp.name AS department
        FROM rooms rm LEFT JOIN room_types rt ON rt.id=rm.room_type_id LEFT JOIN room_statuses rs ON rs.id=rm.status_id LEFT JOIN departments dp ON dp.id=rm.department_id
        %s ORDER BY rm.floor, rm.room_no""" % (("WHERE " + " AND ".join(w)) if w else ""), p):
        n, bad = equip.get(r["id"], (0, 0))
        rows.append(dict(r, n_equip=n, n_bad=bad or 0, n_missing=missing.get(r["id"], 0)))
    floors = {}
    for r in rows:
        floors.setdefault(r["floor"], []).append(r)
    ordered = sorted(floors.items(), key=lambda kv: _floor_key(kv[0]))
    return render_template("rooms/index.html", floors=ordered, total=len(rows), args=request.args, L=_lists(d))


@bp.route("/rooms/summary")
def summary():
    d = get_db()
    ss, sp = _view_scope()
    S = rsvc.room_summary(d, ss, sp, request.args)
    return render_template("rooms/summary.html", S=S, args=request.args, L=_lists(d), cats=d.all("SELECT id, name FROM categories WHERE active=1 ORDER BY name"),
                           view=request.args.get("view") if request.args.get("view") in ("assets", "names") else "names")


@bp.route("/rooms/summary/export.<fmt>")
@perm_required("export")
def summary_export(fmt):
    d = get_db()
    ss, sp = scope_sql("a")
    S = rsvc.room_summary(d, ss, sp, request.args)
    cols = S["columns"]
    if request.args.get("kind") == "assets":
        rows = d.all(asvc.BASE + " WHERE a.room_id IS NOT NULL AND " + ACTIVE_ASSET + ss + " ORDER BY a.name", sp)
        keep = {r["id"] for f in S["floors"] for r in f["rooms"]}
        head = ["Floor", "Room", "Asset ID", "Equipment", "Category", "Serial number", "Condition", "Status", "Department", "Value (PHP)"]
        data = sorted(([a["floor"], a["room_no"], a["asset_id"], a["name"], a["category"] or "", a["serial_no"] or "", a["condition"], a["status"], a["department"] or "",
                        a["acquisition_cost"] or a["purchase_cost"] or 0] for a in rows if a["room_id"] in keep), key=lambda r: (rsvc.floor_key(r[0]), str(r[1]), r[3]))
        name = "room-equipment-list"
    else:
        head = ["Floor", "Room", "Room type", "Department"] + cols + ["Total equipment", "Value (PHP)", "Poor / damaged", "Missing vs expected"]
        data = [[f["floor"], r["room_no"], r["room_type"] or "", r["department"] or ""] + [r["cats"][c] for c in cols] + [r["n"], round(r["value"], 2), r["bad"], r["missing"]]
                for f in S["floors"] for r in f["rooms"]]
        name = "room-summary"
    with d.tx():
        audit("Room summary exported", "Rooms", name, "%s, %d rows" % (fmt.upper(), len(data)))
    return _tabular(head, data, name, fmt)


@bp.route("/rooms/<int:rid>")
def detail(rid):
    d = get_db()
    r = _room_or_404(d, rid)
    ss, sp = _view_scope()
    cmp = rsvc.expected_vs_actual(d, rid, ss, sp)
    equip = d.all(asvc.BASE + " WHERE a.room_id=? AND " + ACTIVE_ASSET + ss + " ORDER BY a.name, a.asset_id", [rid] + sp)
    hist = d.all("""SELECT m.*, a.asset_id AS code, a.name FROM room_movements m JOIN assets a ON a.id=m.asset_id
                    WHERE (m.from_room_id=? OR m.to_room_id=?)""" + ss + " ORDER BY m.id DESC LIMIT 50", [rid, rid] + sp)
    insps = d.all("SELECT * FROM room_inspections WHERE room_id=? ORDER BY id DESC LIMIT 10", (rid,))
    return render_template("rooms/detail.html", r=r, equip=equip, cmp=cmp, hist=hist, insps=insps, L=_lists(d))


@bp.route("/rooms/<int:rid>/export.<fmt>")
@perm_required("export")
def export_room(rid, fmt):
    d = get_db()
    r = _room_or_404(d, rid)
    ss, sp = scope_sql("a")
    rows = d.all(asvc.BASE + " WHERE a.room_id=? AND " + ACTIVE_ASSET + ss + " ORDER BY a.name", [rid] + sp)
    head = ["Floor", "Room", "Asset ID", "Equipment", "Serial number", "Condition", "Status", "Department"]
    data = [[r["floor"], r["room_no"], a["asset_id"], a["name"], a["serial_no"] or "", a["condition"], a["status"], a["department"] or ""] for a in rows]
    with d.tx():
        audit("Room inventory exported", "Rooms", r["room_no"], "%s, %d rows" % (fmt.upper(), len(data)))
    return _tabular(head, data, "room-%s-equipment" % r["room_no"], fmt)


def _safe(v):
    return ("'" + v) if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r") else v


def _tabular(head, data, name, fmt):
    name = re.sub(r"[^A-Za-z0-9_.-]", "_", name)
    if fmt == "csv":
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(head)
        for r in data:
            w.writerow([_safe(c) for c in r])
        return Response("\ufeff" + buf.getvalue(), mimetype="text/csv", headers={"Content-Disposition": 'attachment; filename="%s.csv"' % name})
    if fmt == "xlsx":
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.append(head)
        for r in data:
            ws.append([_safe(c) for c in r])
        out = io.BytesIO()
        wb.save(out)
        out.seek(0)
        return send_file(out, download_name=name + ".xlsx", as_attachment=True, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    abort(404)


# ------------------------------------------------------------------ Room Master (administration)
@bp.route("/rooms/master")
@perm_required("rooms")
def master():
    d = get_db()
    w, p = [], []
    q = (request.args.get("q") or "").strip()
    if q:
        w.append("(rm.room_no LIKE ? OR rm.building LIKE ?)")
        p += ["%" + q + "%"] * 2
    for key, col in (("floor", "rm.floor"), ("room_type_id", "rm.room_type_id"), ("status_id", "rm.status_id"), ("department_id", "rm.department_id")):
        if (request.args.get(key) or "").strip():
            w.append(col + "=?")
            p.append(request.args[key])
    if request.args.get("show") != "all":
        w.append("rm.active=1")
    frm = """FROM rooms rm LEFT JOIN room_types rt ON rt.id=rm.room_type_id LEFT JOIN room_statuses rs ON rs.id=rm.status_id
             LEFT JOIN departments dp ON dp.id=rm.department_id""" + ((" WHERE " + " AND ".join(w)) if w else "")
    total = d.val("SELECT COUNT(*) " + frm, p)
    page, pages = paginate(total, to_int(request.args.get("page")) or 1, 50)
    rows = d.all("SELECT rm.*, rt.name AS room_type, rs.name AS room_status, dp.name AS department " + frm + " ORDER BY rm.floor, rm.room_no LIMIT 50 OFFSET ?", p + [(page - 1) * 50])
    return render_template("rooms/master.html", rows=rows, total=total, page=page, pages=pages, args=request.args, qs={k: v for k, v in request.args.items() if k != "page"}, L=_lists(d))


def _read_room(d, f, rid=None):
    no = (f.get("room_no") or "").strip()
    floor = (f.get("floor") or "").strip()
    building = (f.get("building") or "").strip() or None
    if not no or not ROOM_NO_RE.fullmatch(no):
        raise ValueError("Room number is required (letters, numbers, space . _ / - up to 20 characters).")
    if not floor or len(floor) > 20:
        raise ValueError("Floor is required (up to 20 characters, e.g. 12 or G or B1).")
    v = dict(room_no=no, floor=floor, building=building, room_type_id=to_int(f.get("room_type_id")), status_id=to_int(f.get("status_id")),
             department_id=to_int(f.get("department_id")), location_id=to_int(f.get("location_id")), remarks=clean(f.get("remarks"), 500))
    for key, table in (("room_type_id", "room_types"), ("status_id", "room_statuses"), ("department_id", "departments"), ("location_id", "locations")):
        if v[key] and not d.val("SELECT 1 FROM %s WHERE id=?" % table, (v[key],)):
            raise ValueError("Unknown %s." % key.replace("_id", "").replace("_", " "))
    dup = d.val("SELECT id FROM rooms WHERE COALESCE(building,'')=COALESCE(?,'') COLLATE NOCASE AND room_no=? COLLATE NOCASE AND id<>?", (building, no, rid or 0))
    if dup:
        raise ValueError("Room %s already exists%s." % (no, (" in " + building) if building else ""))
    return v


@bp.route("/rooms/new", methods=["GET", "POST"])
@bp.route("/rooms/<int:rid>/edit", methods=["GET", "POST"])
@perm_required("rooms")
def form(rid=None):
    d = get_db()
    r = _room_or_404(d, rid) if rid else None
    if request.method == "POST":
        try:
            v = _read_room(d, request.form, rid)
            with d.tx():
                if r:
                    d.run("UPDATE rooms SET room_no=?,floor=?,building=?,room_type_id=?,status_id=?,department_id=?,location_id=?,remarks=?,updated_at=?,updated_by=? WHERE id=?",
                          (v["room_no"], v["floor"], v["building"], v["room_type_id"], v["status_id"], v["department_id"], v["location_id"], v["remarks"], now(), g.user["username"], rid))
                    audit("Room master changed", "Rooms", v["room_no"], "was: room %s floor %s type #%s status #%s dept #%s; now: room %s floor %s type #%s status #%s dept #%s" % (
                        r["room_no"], r["floor"], r["room_type_id"], r["status_id"], r["department_id"], v["room_no"], v["floor"], v["room_type_id"], v["status_id"], v["department_id"]))
                else:
                    d.run("INSERT INTO rooms(room_no,floor,building,room_type_id,status_id,department_id,location_id,remarks,created_at,created_by) VALUES(?,?,?,?,?,?,?,?,?,?)",
                          (v["room_no"], v["floor"], v["building"], v["room_type_id"], v["status_id"], v["department_id"], v["location_id"], v["remarks"], now(), g.user["username"]))
                    audit("Room created", "Rooms", v["room_no"], "floor %s" % v["floor"])
            flash("Room saved.", "ok")
            return redirect(url_for("rooms.master"))
        except ValueError as e:
            flash(str(e), "error")
            r = dict(r or {}) | request.form.to_dict()
        except sqlite3.IntegrityError:
            flash("That room already exists.", "error")
    return render_template("rooms/form.html", r=r, L=_lists(d), new=rid is None)


@bp.route("/rooms/master/range", methods=["GET", "POST"])
@perm_required("rooms")
def range_create():
    """Create many rooms at once, e.g. floor 2, rooms 202 to 219. Existing room numbers are skipped, never changed."""
    d = get_db()
    f = request.form if request.method == "POST" else {"floor": "2", "start": "202", "end": "219"}
    if request.method == "POST":
        try:
            floor = (f.get("floor") or "").strip()
            building = (f.get("building") or "").strip() or None
            prefix, suffix = (f.get("prefix") or "").strip(), (f.get("suffix") or "").strip()
            a, b = to_int(f.get("start")), to_int(f.get("end"))
            if not floor or len(floor) > 20:
                raise ValueError("Floor is required (up to 20 characters, e.g. 2 or G or B1).")
            if a is None or b is None or a < 0 or b < a:
                raise ValueError("Enter the first and last room number as whole numbers, first not larger than last.")
            if b - a + 1 > 500:
                raise ValueError("At most 500 rooms at a time.")
            v = {}
            for key, table in (("room_type_id", "room_types"), ("status_id", "room_statuses"), ("department_id", "departments")):
                v[key] = to_int(f.get(key))
                if v[key] and not d.val("SELECT 1 FROM %s WHERE id=?" % table, (v[key],)):
                    raise ValueError("Unknown %s." % key.replace("_id", "").replace("_", " "))
            made, skipped = [], []
            with d.tx():
                for n in range(a, b + 1):
                    no = "%s%s%s" % (prefix, n, suffix)
                    if not ROOM_NO_RE.fullmatch(no):
                        raise ValueError("Room number '%s' is not valid (letters, numbers, space . _ / - up to 20 characters)." % no)
                    if d.val("SELECT 1 FROM rooms WHERE COALESCE(building,'')=COALESCE(?,'') COLLATE NOCASE AND room_no=? COLLATE NOCASE", (building, no)):
                        skipped.append(no)
                        continue
                    d.run("INSERT INTO rooms(room_no,floor,building,room_type_id,status_id,department_id,location_id,remarks,created_at,created_by) VALUES(?,?,?,?,?,?,?,?,?,?)",
                          (no, floor, building, v["room_type_id"], v["status_id"], v["department_id"], None, None, now(), g.user["username"]))
                    made.append(no)
                audit("Rooms created by range", "Rooms", "%s-%s" % (made[0] if made else a, made[-1] if made else b), "floor %s: %d created, %d already existed" % (floor, len(made), len(skipped)))
            flash("%d room(s) created on floor %s%s." % (len(made), floor, (" - %d already existed and were left unchanged" % len(skipped)) if skipped else ""), "ok" if made else "warn")
            return redirect(url_for("rooms.summary", floor=floor))
        except ValueError as e:
            flash(str(e), "error")
    return render_template("rooms/range.html", f=f, L=_lists(d))


@bp.route("/rooms/<int:rid>/toggle", methods=["POST"])
@perm_required("rooms")
def toggle(rid):
    d = get_db()
    r = _room_or_404(d, rid)
    if r["active"]:
        n = d.val("SELECT COUNT(*) FROM assets a WHERE a.room_id=? AND " + ACTIVE_ASSET, (rid,))
        if n:
            flash("Room %s still holds %d asset(s). Move them out before deactivating the room." % (r["room_no"], n), "error")
            return redirect(url_for("rooms.master"))
    with d.tx():
        d.run("UPDATE rooms SET active=?, updated_at=?, updated_by=? WHERE id=?", (0 if r["active"] else 1, now(), g.user["username"], rid))
        audit("Room deactivated" if r["active"] else "Room reactivated", "Rooms", r["room_no"])
    flash("Room %s." % ("deactivated" if r["active"] else "reactivated"), "ok")
    return redirect(url_for("rooms.master"))


@bp.route("/rooms/master/export.<fmt>")
@perm_required("rooms")
def master_export(fmt):
    d = get_db()
    rows = d.all("""SELECT rm.*, rt.name AS room_type, rs.name AS room_status, dp.name AS department FROM rooms rm LEFT JOIN room_types rt ON rt.id=rm.room_type_id
                    LEFT JOIN room_statuses rs ON rs.id=rm.status_id LEFT JOIN departments dp ON dp.id=rm.department_id ORDER BY rm.floor, rm.room_no""")
    head = ["Room Number", "Floor", "Building", "Room Type", "Room Status", "Department", "Active", "Remarks"]
    data = [[r["room_no"], r["floor"], r["building"] or "", r["room_type"] or "", r["room_status"] or "", r["department"] or "", "Yes" if r["active"] else "No", r["remarks"] or ""] for r in rows]
    with d.tx():
        audit("Room master exported", "Rooms", "", "%s, %d rooms" % (fmt.upper(), len(data)))
    return _tabular(head, data, "room-master", fmt)


@bp.route("/rooms/master/import", methods=["GET", "POST"])
@perm_required("rooms")
def master_import():
    d = get_db()
    problems, done = [], None
    if request.method == "POST":
        f = request.files.get("file")
        try:
            if not f or not f.filename:
                raise ValueError("Choose a .csv or .xlsx file.")
            raw = f.read(4 * 1024 * 1024 + 1)
            if len(raw) > 4 * 1024 * 1024:
                raise ValueError("The file is larger than 4 MB.")
            rows = _read_table(f.filename, raw)
            look = {k: {r["name"].lower(): r["id"] for r in d.all("SELECT id,name FROM %s WHERE active=1" % t)} for k, t in (("type", "room_types"), ("status", "room_statuses"), ("dept", "departments"))}
            seen, clean_rows = set(), []
            for n, rec in rows:
                e = []
                no, floor, bld = rec.get("room number", ""), rec.get("floor", ""), rec.get("building", "") or None
                if not no or not ROOM_NO_RE.fullmatch(no):
                    e.append("invalid or missing Room Number")
                if not floor:
                    e.append("Floor is missing")
                ids = {}
                for col, key in (("room type", "type"), ("room status", "status"), ("department", "dept")):
                    v = rec.get(col, "")
                    if v and v.lower() not in look[key]:
                        e.append("%s '%s' does not exist" % (col.title(), v))
                    ids[key] = look[key].get(v.lower()) if v else None
                k = ((bld or "").lower(), no.lower())
                if k in seen:
                    e.append("duplicate of an earlier row in this file")
                seen.add(k)
                if no and d.val("SELECT 1 FROM rooms WHERE COALESCE(building,'')=? COLLATE NOCASE AND room_no=? COLLATE NOCASE", (bld or "", no)):
                    e.append("room already exists")
                if e:
                    problems.append((n, no, "; ".join(e)))
                clean_rows.append((no, floor, bld, ids, clean(rec.get("remarks"), 500)))
            if problems:
                flash("Nothing was imported: %d row(s) have problems. Fix them and upload again (all-or-nothing)." % len(problems), "error")
            else:
                with d.tx():
                    for no, floor, bld, ids, rem in clean_rows:
                        d.run("INSERT INTO rooms(room_no,floor,building,room_type_id,status_id,department_id,remarks,created_at,created_by) VALUES(?,?,?,?,?,?,?,?,?)",
                              (no, floor, bld, ids["type"], ids["status"], ids["dept"], rem, now(), g.user["username"]))
                    audit("Rooms imported", "Rooms", f.filename, "%d rooms" % len(clean_rows))
                done = len(clean_rows)
                flash("%d room(s) imported." % done, "ok")
        except ValueError as e:
            flash(str(e), "error")
    return render_template("rooms/import.html", problems=problems, done=done)


def _read_table(filename, raw):
    ext = (filename or "").rsplit(".", 1)[-1].lower()
    if ext == "xlsx":
        from openpyxl import load_workbook
        if not raw.startswith(b"PK"):
            raise ValueError("This does not look like a valid .xlsx file.")
        ws = load_workbook(io.BytesIO(raw), read_only=True, data_only=True).worksheets[0]
        data = [list(r) for r in ws.iter_rows(values_only=True)]
    elif ext == "csv":
        data = list(csv.reader(io.StringIO(raw.decode("utf-8-sig", errors="replace"))))
    else:
        raise ValueError("Upload an .xlsx or .csv file.")
    if not data:
        raise ValueError("The file is empty.")
    head = [str(h or "").strip().lower() for h in data[0]]
    if "room number" not in head or "floor" not in head:
        raise ValueError("The header row needs at least 'Room Number' and 'Floor' (columns: Room Number, Floor, Building, Room Type, Room Status, Department, Remarks).")
    out = []
    for i, r in enumerate(data[1:], start=2):
        rec = {h: ("" if v is None else str(v).strip()) for h, v in zip(head, r)}
        if any(rec.values()):
            out.append((i, rec))
        if len(out) > 5000:
            raise ValueError("Too many rows (limit 5000).")
    if not out:
        raise ValueError("No data rows found.")
    return out


# ------------------------------------------------------------------ assign / transfer / remove
@bp.route("/rooms/move", methods=["GET", "POST"])
@perm_required("room_update")
def move():
    d = get_db()
    ss, sp = scope_sql("assets", "transfer")
    choices = d.all("SELECT asset_id, name FROM assets WHERE archived=0 AND status NOT IN ('Retired','Disposed','Lost')" + ss + " ORDER BY asset_id LIMIT 3000", sp)
    ctx = dict(choices=choices, rooms=d.all("SELECT id, room_no, floor, building FROM rooms WHERE active=1 ORDER BY floor, room_no"),
               reasons=d.all("SELECT name FROM transfer_reasons WHERE active=1 ORDER BY id"), m=masters(d), pre=request.values.get("asset", ""),
               pre_room=request.values.get("room", ""), today=today(), asset=None)
    key = request.values.get("asset", "")
    if key:
        ctx["asset"] = asvc.find_asset(d, asvc.extract_asset_key(key))
        if ctx["asset"] is not None:
            require_asset(ctx["asset"], "transfer")          # the form itself is refused too, not only the POST
    if request.method == "POST":
        try:
            a = ctx["asset"]
            if not a:
                raise ValueError("Pick the asset (or scan its tag) first.")
            require_asset(a, "transfer")
            when = to_date(request.form.get("moved_on"), "Date") or today()
            with d.tx():
                mid, kind = rsvc.move_asset(d, a, to_int(request.form.get("room_id")), to_int(request.form.get("location_id")), to_int(request.form.get("department_id")),
                                            clean(request.form.get("reason"), 200), clean(request.form.get("remarks"), 1000), when)
            mail.notify("asset_transferred", "Room %s: %s" % (kind.lower(), a["asset_id"]), "%s - %s: room %s recorded by %s." % (a["asset_id"], a["name"], kind.lower(), g.user["username"]))
            flash("%s recorded for %s." % ({"Assign": "Room assignment", "Transfer": "Room transfer", "Remove": "Removal from room"}[kind], a["asset_id"]), "ok")
            return redirect(url_for("assets.detail", key=a["asset_id"]) + "#history")
        except ValueError as e:
            flash(str(e), "error")
    return render_template("rooms/move.html", **ctx)


@bp.route("/rooms/<int:rid>/expected", methods=["POST"])
@perm_required("room_update")
def expected(rid):
    """Maintain a room's expected equipment list: 'baseline' = everything currently in the room; 'remove' = drop one asset."""
    d = get_db()
    r = _room_or_404(d, rid)
    act = request.form.get("action")
    with d.tx():
        if act == "baseline":
            ss, sp = scope_sql("a", "edit")
            rows = d.all("SELECT a.id FROM assets a WHERE a.room_id=? AND " + ACTIVE_ASSET + ss, [rid] + sp)
            for a in rows:
                d.run("INSERT OR IGNORE INTO room_expected(room_id,asset_id,added_at,added_by) VALUES(?,?,?,?)", (rid, a["id"], now(), g.user["username"]))
            audit("Room expected equipment set", "Rooms", r["room_no"], "%d asset(s) from current contents" % len(rows))
        elif act == "remove":
            a = d.one("SELECT * FROM assets WHERE id=?", (to_int(request.form.get("asset_row")),))
            require_asset(a, "edit")
            d.run("DELETE FROM room_expected WHERE room_id=? AND asset_id=?", (rid, a["id"]))
            audit("Room expected equipment removed", "Rooms", r["room_no"], a["asset_id"])
        else:
            abort(400)
    flash("Expected equipment updated.", "ok")
    return redirect(url_for("rooms.detail", rid=rid))


# ------------------------------------------------------------------ room inspection
def _norm_cond(a):
    return a["condition"] if a["condition"] in INSPECTION_CONDITIONS else "Excellent"


def _asset_inspection_for(result, a):
    if result == "Found":
        return "Asset Found", _norm_cond(a), "Low", {}
    if result == "Missing":
        return "Asset Missing", _norm_cond(a), "High", {"observed_issues": "Not found during room inspection"}
    if result == "Damaged":
        return "Asset Damaged", "Damaged", "High", {}
    if result == "Requires Maintenance":
        return "Asset Found", _norm_cond(a), "High", {"recommendations": "Requires maintenance (room inspection)"}
    if result == "Requires Replacement":
        return "Asset Not Serviceable", "Unserviceable", "High", {"recommendations": "Requires replacement (room inspection)"}
    return None


@bp.route("/rooms/<int:rid>/inspect", methods=["GET", "POST"])
@perm_required("inspect")
def inspect(rid):
    d = get_db()
    r = _room_or_404(d, rid)
    ss, sp = scope_sql("a", "inspect")
    cmp = rsvc.expected_vs_actual(d, rid, ss, sp)
    if request.method == "POST":
        try:
            f = request.form
            name = clean(f.get("inspector_name"), 200)
            if not name:
                raise ValueError("Inspector name is required.")
            when = to_date(f.get("inspection_date"), "Inspection date") or today()
            items = []   # (asset row, expected, result, note, relocate)
            for a in cmp["expected"] + cmp["extra"]:
                exp = 1 if a in cmp["expected"] else 0
                res = f.get("res_%d" % a["id"]) or ("Found" if exp else "Extra")
                if res not in rsvc.INSPECTION_RESULTS:
                    raise ValueError("Choose a result for %s." % a["asset_id"])
                items.append((a, exp, res, clean(f.get("note_%d" % a["id"]), 500), f.get("reloc_%d" % a["id"]) == "1"))
            for tok in re.split(r"[,\n;]+", f.get("extra_ids") or ""):    # equipment the inspector found that the system does not list here
                tok = tok.strip()
                if not tok:
                    continue
                a = asvc.find_asset(d, asvc.extract_asset_key(tok))
                if not a:
                    raise ValueError("No asset matches '%s'." % tok)
                require_asset(a, "inspect")
                if any(i[0]["id"] == a["id"] for i in items):
                    continue
                items.append((a, 0, "Wrong Room" if a["room_id"] and a["room_id"] != rid else "Extra", None, f.get("reloc_new") == "1"))
            if not items:
                raise ValueError("This room has no expected equipment. Add equipment to it first, or list the equipment you found.")
            counts = {}
            with d.tx():
                no = next_doc_no(d, "room_inspections", "insp_no", "RINS")
                rid_i = d.run("INSERT INTO room_inspections(insp_no,room_id,inspection_date,inspector_name,notes,created_by,created_at) VALUES(?,?,?,?,?,?,?)",
                              (no, rid, when, name, clean(f.get("notes"), 1000), g.user["username"], now())).lastrowid
                for a, exp, res, note, reloc in items:
                    live = d.one(asvc.BASE + " WHERE a.id=?", (a["id"],))
                    link, actual = None, live["room_id"]
                    spec = _asset_inspection_for(res, live)
                    if spec and live["status"] not in ("Retired", "Disposed", "Lost") and can_asset(live, "inspect"):
                        verif, cond, prio, extra = spec
                        link, _n = file_inspection(d, live, name, when, verif, cond, prio, dict(extra, observed_issues=note or extra.get("observed_issues"), office="Room " + r["room_no"]))
                    if reloc and res in ("Extra", "Wrong Room") and can("transfer") and can_asset(live, "transfer"):
                        rsvc.move_asset(d, d.one("SELECT * FROM assets WHERE id=?", (a["id"],)), rid, None, None, "Found in this room during inspection " + no, None, when)
                        actual = rid
                    d.run("INSERT INTO room_inspection_items(room_insp_id,asset_id,expected,result,actual_room_id,notes,inspection_id) VALUES(?,?,?,?,?,?,?)",
                          (rid_i, a["id"], exp, res, actual, note, link))
                    counts[res] = counts.get(res, 0) + 1
                audit("Room inspection filed", "Rooms", r["room_no"], "%s: %s" % (no, ", ".join("%s %d" % kv for kv in sorted(counts.items()))))
            mail.notify("inspection", "Room inspection %s completed" % no, "Room %s (floor %s) inspected by %s: %s." % (r["room_no"], r["floor"], name, ", ".join("%s %d" % kv for kv in sorted(counts.items()))))
            flash("Room inspection %s filed." % no, "ok")
            return redirect(url_for("rooms.inspection_detail", iid=rid_i))
        except ValueError as e:
            flash(str(e), "error")
    return render_template("rooms/inspect.html", r=r, cmp=cmp, results=rsvc.INSPECTION_RESULTS, today=today(), form=request.form)


@bp.route("/rooms/inspections")
def inspections():
    d = get_db()
    ss, sp = _view_scope()
    rows = d.all("""SELECT i.*, rm.room_no, rm.floor,
        (SELECT COUNT(*) FROM room_inspection_items t JOIN assets a ON a.id=t.asset_id WHERE t.room_insp_id=i.id%s) AS n_items,
        (SELECT COUNT(*) FROM room_inspection_items t JOIN assets a ON a.id=t.asset_id WHERE t.room_insp_id=i.id AND t.result NOT IN ('Found')%s) AS n_issues
        FROM room_inspections i JOIN rooms rm ON rm.id=i.room_id ORDER BY i.id DESC LIMIT 200""" % (ss, ss), sp + sp)
    return render_template("rooms/inspections.html", rows=rows)


@bp.route("/rooms/inspections/<int:iid>")
def inspection_detail(iid):
    d = get_db()
    i = d.one("SELECT i.*, rm.room_no, rm.floor, rm.id AS rid FROM room_inspections i JOIN rooms rm ON rm.id=i.room_id WHERE i.id=?", (iid,))
    if not i:
        abort(404)
    ss, sp = _view_scope()
    items = d.all("""SELECT t.*, a.asset_id AS code, a.name, a.serial_no, a.department_id, a.category_id, a.location_id, a.room_id, ar.room_no AS actual_room, ins.report_no
        FROM room_inspection_items t JOIN assets a ON a.id=t.asset_id LEFT JOIN rooms ar ON ar.id=t.actual_room_id LEFT JOIN inspections ins ON ins.id=t.inspection_id
        WHERE t.room_insp_id=?""" % () + ss + " ORDER BY t.result='Found', a.name", [iid] + sp)
    counts = {}
    for t in items:
        counts[t["result"]] = counts.get(t["result"], 0) + 1
    return render_template("rooms/inspection_detail.html", i=i, items=items, counts=counts)




# ------------------------------------------------------------------ QR room verification (scan-only: never changes asset placement)
@bp.route("/rooms/<int:rid>/qr-verify", methods=["GET", "POST"])
@perm_required("inspect")
def qr_verify(rid):
    d = get_db()
    room = _room_or_404(d, rid)
    if request.method == "POST":
        name = clean(request.form.get("inspector_name"), 200) or g.user["full_name"]
        with d.tx():
            sid = d.run("""INSERT INTO room_qr_sessions(room_id,inspector_name,status,created_by,created_at,notes)
                           VALUES(?,?,'Open',?,?,?)""",
                        (rid, name, g.user["username"], now(), clean(request.form.get("notes"), 1000))).lastrowid
            d.run("""INSERT INTO room_qr_expected(session_id,asset_id)
                     SELECT ?,x.asset_id FROM room_expected x JOIN assets a ON a.id=x.asset_id
                     WHERE x.room_id=? AND a.archived=0""", (sid, rid))
            audit("QR room verification started", "Rooms", room["room_no"], "Session %s" % sid)
        return redirect(url_for("rooms.qr_verify", rid=rid, sid=sid))
    sid = to_int(request.args.get("sid"))
    session_row = d.one("SELECT * FROM room_qr_sessions WHERE id=? AND room_id=?", (sid, rid)) if sid else None
    if session_row and session_row["created_by"] != g.user["username"] and not can("manage_super"):
        abort(404)
    scope, scope_params = scope_sql("a", "inspect")
    expected = d.all("""SELECT a.id,a.asset_id,a.name,a.serial_no,a.room_id FROM room_qr_expected x
                        JOIN assets a ON a.id=x.asset_id WHERE x.session_id=? AND a.archived=0""" + scope +
                      " ORDER BY a.asset_id", [sid] + scope_params)
    scans = d.all("""SELECT s.*,a.asset_id AS code,a.name FROM room_qr_scans s JOIN assets a ON a.id=s.asset_id
                     WHERE s.session_id=?""" + scope + " ORDER BY s.id DESC", [sid] + scope_params) if session_row else []
    counts = {k: sum(1 for x in scans if x["result"] == k) for k in ("Verified", "Incorrectly located", "Unexpected")}
    scanned_ids = {x["asset_id"] for x in scans}
    missing = [a for a in expected if a["id"] not in scanned_ids]
    return render_template("rooms/qr_verify.html", r=room, session_row=session_row, expected=expected,
                           scans=scans, counts=counts, missing=missing)


@bp.route("/rooms/qr-sessions/<int:sid>/scan", methods=["POST"])
@perm_required("inspect")
def qr_verify_scan(sid):
    d = get_db()
    sess = d.one("SELECT * FROM room_qr_sessions WHERE id=?", (sid,))
    if not sess or sess["status"] != "Open":
        abort(404)
    if sess["created_by"] != g.user["username"] and not can("manage_super"):
        abort(404)
    payload = request.get_json(silent=True) or request.form
    raw = (payload.get("code") or "").strip()
    if not raw:
        return jsonify(ok=False, error="Scan or enter an asset ID."), 400
    a = asvc.find_asset(d, asvc.extract_asset_key(raw))
    if not a:
        return jsonify(ok=False, error="No matching asset was found."), 404
    require_asset(a, "inspect")
    if a["archived"]:
        return jsonify(ok=False, error="This asset is archived and cannot be verified."), 409
    prior = d.one("SELECT id,result FROM room_qr_scans WHERE session_id=? AND asset_id=?", (sid, a["id"]))
    if prior:
        return jsonify(ok=True, duplicate=True, result=prior["result"], asset_id=a["asset_id"], name=a["name"],
                       message="Already scanned in this session."), 200
    expected = bool(d.val("SELECT 1 FROM room_qr_expected WHERE session_id=? AND asset_id=?", (sid, a["id"])))
    result = "Verified" if expected and a["room_id"] == sess["room_id"] else ("Incorrectly located" if expected else "Unexpected")
    room_ctx = d.one("SELECT room_no,floor FROM rooms WHERE id=?", (sess["room_id"],))
    scan_location = "Floor %s / Room %s" % (room_ctx["floor"], room_ctx["room_no"]) if room_ctx else ""
    with d.tx():
        d.run("""INSERT INTO room_qr_scans(session_id,asset_id,expected,result,scanned_by,scanned_at,remarks)
                 VALUES(?,?,?,?,?,?,?)""", (sid, a["id"], 1 if expected else 0, result, g.user["username"], now(), "Scanned during room QR verification"))
        d.run("""INSERT INTO qr_activity(user_id,username,asset_row_id,asset_id,action,location,department,remarks,created_at,ip)
                 VALUES(?,?,?,?,?,?,?,?,?,?)""",
              (g.user["id"], g.user["username"], a["id"], a["asset_id"], "Room QR verification",
               scan_location, a["department"] if "department" in a.keys() else "",
               "Room session %s: %s" % (sid, result), now(), request.remote_addr or ""))
        audit("Asset QR scanned for room verification", "Rooms", a["asset_id"], "Room session %s: %s" % (sid, result))
    return jsonify(ok=True, duplicate=False, result=result, asset_row_id=a["id"], asset_id=a["asset_id"], name=a["name"],
                   message={"Verified":"Expected asset verified.","Incorrectly located":"Expected asset scanned, but its recorded room differs.","Unexpected":"Asset is not on this room's expected inventory."}[result])


@bp.route("/rooms/qr-sessions/<int:sid>/finish", methods=["POST"])
@perm_required("inspect")
def qr_verify_finish(sid):
    d = get_db()
    sess = d.one("SELECT * FROM room_qr_sessions WHERE id=?", (sid,))
    if not sess or sess["status"] != "Open":
        abort(404)
    if sess["created_by"] != g.user["username"] and not can("manage_super"):
        abort(404)
    with d.tx():
        d.run("UPDATE room_qr_sessions SET status='Completed',closed_at=?,notes=COALESCE(notes,'') || ? WHERE id=?",
              (now(), ("\n" + clean(request.form.get("notes"), 1000)) if clean(request.form.get("notes"), 1000) else "", sid))
        audit("QR room verification completed", "Rooms", str(sess["room_id"]), "Session %s" % sid)
    return redirect(url_for("rooms.qr_verify", rid=sess["room_id"], sid=sid))


# ------------------------------------------------------------------ department QR verification
def _department_qr_access(d, did):
    from ..security import unrestricted
    dept = d.one("SELECT * FROM departments WHERE id=? AND active=1", (did,))
    if not dept:
        abort(404)
    if not unrestricted() and g.user["department_id"] != did:
        abort(404)
    return dept


@bp.route("/departments/<int:did>/qr-verify", methods=["GET", "POST"])
@perm_required("inspect")
def department_qr_verify(did):
    d = get_db()
    dept = _department_qr_access(d, did)
    if request.method == "POST":
        name = clean(request.form.get("inspector_name"), 200) or g.user["full_name"]
        with d.tx():
            sid = d.run("""INSERT INTO department_qr_sessions(department_id,inspector_name,status,created_by,created_at,notes)
                           VALUES(?,?,'Open',?,?,?)""",
                        (did, name, g.user["username"], now(), clean(request.form.get("notes"), 1000))).lastrowid
            d.run("""INSERT INTO department_qr_expected(session_id,asset_id)
                     SELECT ?,id FROM assets WHERE department_id=? AND archived=0 AND status NOT IN ('Retired','Disposed')""",
                  (sid, did))
            n = d.val("SELECT COUNT(*) FROM department_qr_expected WHERE session_id=?", (sid,))
            audit("Department QR verification started", "Departments", dept["name"], "Session %s; %s expected assets" % (sid, n))
        return redirect(url_for("rooms.department_qr_verify", did=did, sid=sid))
    sid = to_int(request.args.get("sid"))
    sess = d.one("SELECT * FROM department_qr_sessions WHERE id=? AND department_id=?", (sid, did)) if sid else None
    if sess and sess["created_by"] != g.user["username"] and not can("manage_super"):
        abort(404)
    expected = d.all("""SELECT a.id,a.asset_id,a.name FROM department_qr_expected x JOIN assets a ON a.id=x.asset_id
                        WHERE x.session_id=? ORDER BY a.asset_id""", (sid,)) if sess else []
    scans = d.all("""SELECT s.*,a.asset_id AS code,a.name FROM department_qr_scans s JOIN assets a ON a.id=s.asset_id
                     WHERE s.session_id=? ORDER BY s.id DESC""", (sid,)) if sess else []
    counts = {k: sum(1 for x in scans if x["result"] == k) for k in ("Verified", "Unexpected")}
    scanned_ids = {x["asset_id"] for x in scans}
    missing = [a for a in expected if a["id"] not in scanned_ids]
    return render_template("rooms/department_qr_verify.html", dept=dept, session_row=sess,
                           expected=expected, scans=scans, counts=counts, missing=missing)


@bp.route("/departments/qr-sessions/<int:sid>/scan", methods=["POST"])
@perm_required("inspect")
def department_qr_verify_scan(sid):
    d = get_db()
    sess = d.one("SELECT * FROM department_qr_sessions WHERE id=?", (sid,))
    if not sess or sess["status"] != "Open":
        abort(404)
    dept = _department_qr_access(d, sess["department_id"])
    if sess["created_by"] != g.user["username"] and not can("manage_super"):
        abort(404)
    payload = request.get_json(silent=True) or request.form
    raw = (payload.get("code") or "").strip()
    a = asvc.find_asset(d, asvc.extract_asset_key(raw))
    if not a:
        return jsonify(ok=False, error="No matching asset was found."), 404
    require_asset(a, "inspect")
    prior = d.one("SELECT result FROM department_qr_scans WHERE session_id=? AND asset_id=?", (sid, a["id"]))
    if prior:
        return jsonify(ok=True, duplicate=True, result=prior["result"], asset_id=a["asset_id"], name=a["name"],
                       message="Already scanned in this session.")
    expected = bool(d.val("SELECT 1 FROM department_qr_expected WHERE session_id=? AND asset_id=?", (sid, a["id"])))
    result = "Verified" if expected else "Unexpected"
    with d.tx():
        d.run("""INSERT INTO department_qr_scans(session_id,asset_id,expected,result,scanned_by,scanned_at,remarks)
                 VALUES(?,?,?,?,?,?,?)""", (sid, a["id"], 1 if expected else 0, result, g.user["username"], now(), "Department QR verification"))
        d.run("""INSERT INTO qr_activity(user_id,username,asset_row_id,asset_id,action,location,department,remarks,created_at,ip)
                 VALUES(?,?,?,?,?,?,?,?,?,?)""",
              (g.user["id"], g.user["username"], a["id"], a["asset_id"], "Department QR verification",
               a["location"] if "location" in a.keys() else "", dept["name"],
               "Department session %s: %s" % (sid, result), now(), request.remote_addr or ""))
        audit("Asset QR scanned for department verification", "Departments", a["asset_id"], "Department %s session %s: %s" % (dept["name"], sid, result))
    return jsonify(ok=True, duplicate=False, result=result, asset_row_id=a["id"], asset_id=a["asset_id"], name=a["name"],
                   message="Expected asset verified." if expected else "Asset is not in this department's expected inventory.")


@bp.route("/departments/qr-sessions/<int:sid>/finish", methods=["POST"])
@perm_required("inspect")
def department_qr_verify_finish(sid):
    d = get_db()
    sess = d.one("SELECT * FROM department_qr_sessions WHERE id=?", (sid,))
    if not sess or sess["status"] != "Open":
        abort(404)
    dept = _department_qr_access(d, sess["department_id"])
    if sess["created_by"] != g.user["username"] and not can("manage_super"):
        abort(404)
    with d.tx():
        d.run("UPDATE department_qr_sessions SET status='Completed',closed_at=?,notes=COALESCE(notes,'') || ? WHERE id=?",
              (now(), ("\\n" + clean(request.form.get("notes"), 1000)) if clean(request.form.get("notes"), 1000) else "", sid))
        audit("Department QR verification completed", "Departments", dept["name"], "Session %s" % sid)
    return redirect(url_for("rooms.department_qr_verify", did=dept["id"], sid=sid))


# ------------------------------------------------------------------ move many assets into a room (scan or paste a list)
class _Abort(Exception):
    pass


@bp.route("/rooms/bulk", methods=["GET", "POST"])
@perm_required("room_update")
def bulk():
    d = get_db()
    ctx = dict(rooms=d.all("SELECT id, room_no, floor, building FROM rooms WHERE active=1 ORDER BY floor, room_no"),
               reasons=d.all("SELECT name FROM transfer_reasons WHERE active=1 ORDER BY id"), results=None, applied=False, form=request.form)
    if request.method == "POST":
        room_id = to_int(request.form.get("room_id"))
        reason = clean(request.form.get("reason"), 200)
        skip = request.form.get("skip_invalid") == "1"
        toks, seen = [], set()
        for t in re.split(r"[,\s;]+", request.form.get("ids") or ""):
            if t and t.lower() not in seen:
                seen.add(t.lower())
                toks.append(t)
        if not room_id:
            flash("Choose the destination room.", "error")
        elif not toks:
            flash("Scan or paste at least one asset ID.", "error")
        elif len(toks) > 200:
            flash("At most 200 assets at a time.", "error")
        else:
            results, ok = [], 0
            try:
                with d.tx():
                    for tok in toks:
                        a = asvc.find_asset(d, asvc.extract_asset_key(tok))
                        if not a:
                            results.append((tok, None, "No asset found (or you may not see it)"))
                            continue
                        if not can_asset(a, "transfer"):
                            log_denied("bulk room move of %s refused" % a["asset_id"])
                            results.append((tok, a["asset_id"], "You are not authorised to move this asset"))
                            continue
                        d.conn.execute("SAVEPOINT one")
                        try:
                            rsvc.move_asset(d, a, room_id, None, None, reason, None, None)
                            d.conn.execute("RELEASE one")
                            results.append((tok, a["asset_id"], "Moved"))
                            ok += 1
                        except ValueError as e:
                            d.conn.execute("ROLLBACK TO one")
                            d.conn.execute("RELEASE one")
                            results.append((tok, a["asset_id"], str(e)))
                    bad = len(results) - ok
                    if bad and not skip:
                        raise _Abort()            # all-or-nothing unless the user chose to skip the invalid ones
                    audit("Bulk room move", "Rooms", "room #%s" % room_id, "%d moved, %d skipped" % (ok, bad))
                ctx["applied"] = True
                flash("%d asset(s) moved%s." % (ok, (", %d skipped" % bad) if bad else ""), "ok" if not bad else "warn")
            except _Abort:
                results = [(t, a, ("Not moved: " + m) if m == "Moved" else m) for t, a, m in results]
                flash("Nothing was moved: %d of %d asset(s) have a problem. Fix them, or tick 'skip the ones with problems'." % (len(results) - ok, len(results)), "error")
            ctx["results"] = results
    return render_template("rooms/bulk.html", **ctx)


# ------------------------------------------------------------------ printable housekeeping checklists
def _checklist_rooms(d, rooms):
    ss, sp = _view_scope()
    out = []
    for r in rooms:
        cmp = rsvc.expected_vs_actual(d, r["id"], ss, sp)
        items = [(a, True) for a in cmp["expected"]] + [(a, False) for a in cmp["extra"]]
        out.append((r, items))
    return out


@bp.route("/rooms/<int:rid>/checklist")
def checklist(rid):
    d = get_db()
    r = _room_or_404(d, rid)
    from ..db import get_setting
    return render_template("rooms/checklist.html", rooms=_checklist_rooms(d, [r]), title="Room %s" % r["room_no"], org=get_setting("org_name"), stamp=now()[:16])


@bp.route("/rooms/floor/<floor>/checklist")
def floor_checklist(floor):
    d = get_db()
    rooms = d.all("SELECT * FROM rooms WHERE active=1 AND floor=? ORDER BY room_no", (floor,))
    if not rooms:
        abort(404)
    from ..db import get_setting
    return render_template("rooms/checklist.html", rooms=_checklist_rooms(d, rooms), title="Floor %s" % floor, org=get_setting("org_name"), stamp=now()[:16])
