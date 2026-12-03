"""Room Master helpers, asset moves (assign / room-to-room / remove) and room inspection rules.

Every move writes ONE permanent row to `room_movements` (never updated or deleted - enforced by triggers) and updates the asset's
current department / location / room in the same transaction, so "current location" and "movement history" cannot disagree.
"""
from flask import g

from ..constants import INACTIVE_STATUSES
from ..db import audit, get_setting, now
from .common import to_int

RESULTS = ["Found", "Missing", "Damaged", "Wrong Equipment", "Requires Maintenance", "Requires Replacement"]
INSPECTION_RESULTS = RESULTS + ["Extra", "Wrong Room"]
ROOM_KINDS = ("Assign", "Transfer", "Remove")


def room_label(r):
    """'Tower A - Room 1205 (Floor 12)' from a rooms row / joined columns."""
    if r is None:
        return None
    b = r["building"] if "building" in r.keys() else None
    return "%sRoom %s (Floor %s)" % ((b + " - ") if b else "", r["room_no"], r["floor"])


def get_room(d, rid):
    return d.one("""SELECT rm.*, rt.name AS room_type, rs.name AS room_status, dp.name AS department, l.label AS location
                    FROM rooms rm LEFT JOIN room_types rt ON rt.id=rm.room_type_id LEFT JOIN room_statuses rs ON rs.id=rm.status_id
                    LEFT JOIN departments dp ON dp.id=rm.department_id LEFT JOIN locations l ON l.id=rm.location_id WHERE rm.id=?""", (rid,))


def _where_text(d, a):
    """Human text for an asset's current place (used in history rows)."""
    if a["room_id"]:
        return room_label(d.one("SELECT * FROM rooms WHERE id=?", (a["room_id"],)))
    loc = d.val("SELECT label FROM locations WHERE id=?", (a["location_id"],)) if a["location_id"] else None
    return loc or "No room / unassigned"


def move_asset(d, a, to_room_id=None, to_location_id=None, to_dept_id=None, reason=None, remarks=None, when=None, user=None):
    """Assign an asset to a room, move it room-to-room, or take it out of a room. Caller holds d.tx(); caller has already
    checked the user's permission on this asset. Raises ValueError with a user-readable message. Returns (movement id, kind)."""
    user = user or g.user
    if a["archived"] or a["status"] in INACTIVE_STATUSES:
        raise ValueError("%s is %s and can no longer be moved." % (a["asset_id"], "archived" if a["archived"] else a["status"].lower()))
    cur_room = d.one("SELECT * FROM rooms WHERE id=?", (a["room_id"],)) if a["room_id"] else None
    new_room = None
    if to_room_id:
        new_room = d.one("SELECT * FROM rooms WHERE id=?", (to_room_id,))
        if not new_room:
            raise ValueError("That room does not exist.")
        if not new_room["active"]:
            raise ValueError("Room %s is inactive. Reactivate it in the Room Master first." % new_room["room_no"])
        if cur_room and cur_room["id"] == new_room["id"]:
            raise ValueError("%s is already in %s." % (a["asset_id"], room_label(new_room)))
        kind = "Transfer" if cur_room else "Assign"
    else:
        if not cur_room:
            raise ValueError("%s is not in a room, so there is nothing to remove it from. Choose a destination room." % a["asset_id"])
        if not (to_location_id or to_dept_id):
            raise ValueError("Choose where the asset goes (a location or department) when taking it out of a room.")
        kind = "Remove"
    reason = (reason or "").strip()
    if kind in ("Transfer", "Remove") and not reason:
        raise ValueError("Please select the reason for the transfer.")
    if kind == "Assign" and not reason:
        reason = "Installation"
    dept, loc = a["department_id"], a["location_id"]
    if new_room:
        if new_room["department_id"] and get_setting("room_updates_department", "1") == "1":
            dept = new_room["department_id"]
        if to_dept_id and not new_room["department_id"]:
            dept = to_dept_id
        if new_room["location_id"]:
            loc = new_room["location_id"]
    else:
        dept = to_dept_id or dept
        loc = to_location_id or loc
    from_text = _where_text(d, a)
    to_text = room_label(new_room) if new_room else (
        d.val("SELECT label FROM locations WHERE id=?", (loc,)) or d.val("SELECT name FROM departments WHERE id=?", (dept,)) or "Storage")
    ts = now()
    cur = d.run("""INSERT INTO room_movements(asset_id,kind,from_room_id,to_room_id,from_text,to_text,from_dept_id,to_dept_id,from_location_id,to_location_id,
                   moved_at,reason,remarks,created_by,created_by_dept,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (a["id"], kind, cur_room["id"] if cur_room else None, new_room["id"] if new_room else None, from_text, to_text,
                 a["department_id"], dept, a["location_id"], loc, (when or ts[:10]) + ts[10:], reason, remarks, user["username"],
                 d.val("SELECT name FROM departments WHERE id=?", (user["department_id"],)) if user["department_id"] else None, ts))
    d.run("UPDATE assets SET room_id=?, department_id=?, location_id=?, updated_at=?, updated_by=? WHERE id=?",
          (new_room["id"] if new_room else None, dept, loc, ts, user["username"], a["id"]))
    if cur_room:    # the old room no longer expects it
        d.run("DELETE FROM room_expected WHERE room_id=? AND asset_id=?", (cur_room["id"], a["id"]))
    if new_room:    # a deliberate assignment makes the asset part of the room's expected equipment
        d.run("INSERT OR IGNORE INTO room_expected(room_id,asset_id,added_at,added_by) VALUES(?,?,?,?)", (new_room["id"], a["id"], ts, user["username"]))
    audit("Room " + kind.lower(), "Rooms", a["asset_id"],
          "%s -> %s; dept #%s -> #%s; location #%s -> #%s; reason: %s" % (from_text, to_text, a["department_id"], dept, a["location_id"], loc, reason))
    return cur.lastrowid, kind


def expected_vs_actual(d, room_id, scope_sql="", scope_params=()):
    """Live comparison for one room. Returns dict(expected=[...], extra=[...]) of asset rows.
    expected: assets the room should hold, each with `present` (bool): in this room now and not reported missing.
    extra: assets physically recorded in the room that are not on its expected list."""
    exp = d.all("""SELECT a.*, c.name AS category FROM room_expected x JOIN assets a ON a.id=x.asset_id LEFT JOIN categories c ON c.id=a.category_id
                   WHERE x.room_id=? AND a.archived=0 AND a.status NOT IN ('Retired','Disposed')""" + scope_sql + " ORDER BY a.name, a.asset_id", [room_id] + list(scope_params))
    exp = [dict(r, present=(r["room_id"] == room_id and r["status"] not in ("Missing", "Lost"))) for r in exp]
    extra = d.all("""SELECT a.*, c.name AS category FROM assets a LEFT JOIN categories c ON c.id=a.category_id
                     WHERE a.room_id=? AND a.archived=0 AND a.status NOT IN ('Retired','Disposed','Lost')
                       AND NOT EXISTS (SELECT 1 FROM room_expected x WHERE x.room_id=a.room_id AND x.asset_id=a.id)""" + scope_sql, [room_id] + list(scope_params))
    return dict(expected=exp, extra=[dict(r) for r in extra])


# ------------------------------------------------------------------ Room summary: rooms x equipment deployed
ACTIVE_ASSET = "a.archived=0 AND a.status NOT IN ('Retired','Disposed','Lost')"
BAD_CONDITIONS = ("Poor", "Damaged", "Unserviceable")


def floor_key(f):
    import re
    m = re.match(r"-?\d+", str(f))
    return (0, int(m.group()), str(f)) if m else (1, 0, str(f))


def room_summary(d, ss, sp, args, max_cats=8):
    """Everything the Room Summary page and its exports need, from three set-based queries.
    ss/sp = the signed-in user's asset scope (so department users only count their own equipment)."""
    w, p = [], []
    if args.get("show") != "all":
        w.append("rm.active=1")
    for key, col in (("floor", "rm.floor"), ("room_type_id", "rm.room_type_id"), ("department_id", "rm.department_id")):
        if (args.get(key) or "").strip():
            w.append(col + "=?")
            p.append(args[key].strip())
    rooms = d.all("""SELECT rm.*, rt.name AS room_type, dp.name AS department FROM rooms rm LEFT JOIN room_types rt ON rt.id=rm.room_type_id
                     LEFT JOIN departments dp ON dp.id=rm.department_id""" + ((" WHERE " + " AND ".join(w)) if w else "") + " ORDER BY rm.floor, rm.room_no", p)
    cat_w, cat_p = "", []
    cat = to_int(args.get("category_id"))
    if cat is not None:
        cat_w, cat_p = " AND a.category_id=?", [cat]
    eq = d.all("""SELECT a.room_id, a.id, a.asset_id, a.name, a.condition, a.status, COALESCE(c.name,'Uncategorised') AS cat,
                         COALESCE(a.acquisition_cost, a.purchase_cost, 0) AS v FROM assets a LEFT JOIN categories c ON c.id=a.category_id
                  WHERE a.room_id IS NOT NULL AND """ + ACTIVE_ASSET + ss + cat_w, sp + cat_p)
    missing = {r["room_id"]: r["n"] for r in d.all(
        """SELECT x.room_id, COUNT(*) n FROM room_expected x JOIN assets a ON a.id=x.asset_id WHERE a.archived=0 AND a.status NOT IN ('Retired','Disposed')
           AND (a.room_id IS NOT x.room_id OR a.status IN ('Missing','Lost'))""" + ss + " GROUP BY x.room_id", sp)}
    by_room = {}
    for e in eq:
        by_room.setdefault(e["room_id"], []).append(e)
    shown = {r["id"] for r in rooms}
    cat_total = {}
    for rid, items in by_room.items():
        if rid in shown:
            for e in items:
                cat_total[e["cat"]] = cat_total.get(e["cat"], 0) + 1
    ranked = sorted(cat_total, key=lambda c: (-cat_total[c], c))
    columns = ranked[:max_cats] + (["Other"] if len(ranked) > max_cats else [])
    top = set(ranked[:max_cats])
    hide_empty = args.get("empty") == "hide"
    floors, grand = {}, dict(rooms=0, with_equipment=0, n=0, value=0.0, bad=0, missing=0, cats={c: 0 for c in columns})
    for r in rooms:
        items = by_room.get(r["id"], [])
        if hide_empty and not items:
            continue
        cats = {c: 0 for c in columns}
        names = {}
        for e in items:
            cats[e["cat"] if e["cat"] in top else "Other"] += 1
            names.setdefault(e["name"], []).append(e["asset_id"])
        row = dict(id=r["id"], room_no=r["room_no"], floor=r["floor"], building=r["building"], room_type=r["room_type"], department=r["department"], active=r["active"],
                   n=len(items), value=float(sum(e["v"] for e in items)), bad=sum(1 for e in items if e["condition"] in BAD_CONDITIONS), missing=missing.get(r["id"], 0),
                   cats=cats, equipment=sorted(((n, len(ids), sorted(ids)) for n, ids in names.items()), key=lambda t: (-t[1], t[0].lower())))
        f = floors.setdefault(r["floor"], dict(floor=r["floor"], rooms=[], n=0, value=0.0, bad=0, missing=0, cats={c: 0 for c in columns}, with_equipment=0))
        f["rooms"].append(row)
        for tgt in (f, grand):
            tgt["n"] += row["n"]
            tgt["value"] += row["value"]
            tgt["bad"] += row["bad"]
            tgt["missing"] += row["missing"]
            for c in columns:
                tgt["cats"][c] += cats[c]
        f["with_equipment"] += 1 if row["n"] else 0
        grand["rooms"] += 1
        grand["with_equipment"] += 1 if row["n"] else 0
    return dict(floors=sorted(floors.values(), key=lambda f: floor_key(f["floor"])), columns=columns, grand=grand)
