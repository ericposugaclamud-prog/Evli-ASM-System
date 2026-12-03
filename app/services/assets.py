from ..constants import INACTIVE_STATUSES
from ..db import get_setting
from .common import to_int

FROM_ASSETS = """FROM assets a
LEFT JOIN categories c ON c.id=a.category_id
LEFT JOIN employees e ON e.id=a.employee_id
LEFT JOIN departments d ON d.id=a.department_id
LEFT JOIN locations l ON l.id=a.location_id
LEFT JOIN rooms rm ON rm.id=a.room_id
"""
BASE = """
SELECT a.*, c.name AS category, e.full_name AS accountable, e.employee_no AS employee_no,
       d.name AS department, l.label AS location,
       rm.room_no AS room_no, rm.floor AS floor, rm.building AS building,
       COALESCE(NULLIF(a.acquisition_cost, ''), NULLIF(a.purchase_cost, ''), 0) AS value
""" + FROM_ASSETS


def pending_sql():
    days = int(get_setting("inspection_interval_days", 365) or 365)
    inactive = ",".join("'%s'" % s for s in INACTIVE_STATUSES)
    return ("(a.archived=0 AND a.status NOT IN (%s) AND (a.last_inspection_date IS NULL OR "
            "date(a.last_inspection_date) <= date('now','-%d days')))" % (inactive, days))


def build_filter(args, include_archived_default=False):
    where, params = [], []
    q = (args.get("q") or "").strip()
    if q:
        like = "%" + q.replace("%", "").replace("_", "") + "%"
        cols = ["a.asset_id", "a.property_no", "a.name", "a.serial_no", "a.brand", "a.model",
                "e.full_name", "d.name", "l.label", "c.name", "a.description", "rm.room_no", "rm.floor", "a.cpu", "a.os_version"]
        where.append("(" + " OR ".join("%s LIKE ?" % c for c in cols) + ")")
        params += [like] * len(cols)
    for key, col in (("status", "a.status"), ("condition", "a.condition"), ("category_id", "a.category_id"),
                     ("location_id", "a.location_id"), ("department_id", "a.department_id"),
                     ("employee_id", "a.employee_id"), ("room_id", "a.room_id"), ("floor", "rm.floor"), ("purchase_id", "a.purchase_id")):
        v = (args.get(key) or "").strip()
        if v and key in ("status", "condition") and "," in v:          # dashboard links: e.g. condition=Damaged,Unserviceable
            vals = [x.strip() for x in v.split(",") if x.strip()][:10]
            where.append("%s IN (%s)" % (col, ",".join("?" * len(vals))))
            params.extend(vals)
        elif v:
            where.append("%s=?" % col)
            params.append(v)
    if (args.get("warranty") or "").strip() == "soon":                  # warranty ends within 60 days
        where.append("a.warranty_expiry IS NOT NULL AND a.warranty_expiry<>'' AND date(a.warranty_expiry) BETWEEN date('now') AND date('now','+60 days')")
    if (args.get("acquired_from") or "").strip():
        where.append("a.acquisition_date>=?")
        params.append(args["acquired_from"])
    if (args.get("acquired_to") or "").strip():
        where.append("a.acquisition_date<=?")
        params.append(args["acquired_to"])
    if (args.get("purchase") or "").strip() == "unassigned":     # new purchased stock still waiting for a department
        where.append("a.purchase_id IS NOT NULL AND a.room_id IS NULL AND a.location_id IS NULL AND a.status NOT IN ('Retired','Disposed','Lost')")
    insp = (args.get("inspection") or "").strip()
    if insp == "pending":
        where.append(pending_sql())
    elif insp == "never":
        where.append("a.last_inspection_date IS NULL")
    elif insp == "inspected":
        where.append("a.last_inspection_date IS NOT NULL")
    from ..security import add_scope
    add_scope(where, params, "a")
    if not (args.get("show_archived") == "1" or include_archived_default):
        where.append("a.archived=0")
    return (" WHERE " + " AND ".join(where)) if where else "", params


def find_asset(d, key):
    """Look up by numeric row id, asset_id or property number (case-insensitive)."""
    key = (key or "").strip()
    if not key:
        return None
    r = d.one(BASE + " WHERE a.asset_id=? COLLATE NOCASE OR a.property_no=? COLLATE NOCASE", (key, key))
    n = to_int(key) if key.isascii() else None
    if r is None and n is not None:
        r = d.one(BASE + " WHERE a.id=?", (n,))
    if r is not None:
        from ..security import asset_visible
        try:
            if not asset_visible(r):      # department representatives never see (or learn about) other departments' assets
                return None
        except RuntimeError:               # no request context (start-up scans, tests)
            pass
    return r


def extract_asset_key(text):
    """Accepts a raw ID, or a scanned URL like http://host:8080/asset/PIC-2026-000001."""
    t = (text or "").strip()
    if "/asset/" in t:
        t = t.split("/asset/", 1)[1]
    return t.split("?")[0].split("#")[0].strip("/ ")
