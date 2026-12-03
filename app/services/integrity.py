"""Read-only data-integrity audit of the live database. Used by Admin > Data integrity, scripts/db_audit.py and the tests."""
from ..constants import CONDITIONS, DISPOSAL_STATUSES, STATUSES
from ..db import DB, verify_audit_chain


def _q(d, sql, params=()):
    return d.all(sql, params)


def run_checks(d: DB):
    """Returns a list of dict(name, level, count, detail, sample). level: 'error' (data is wrong), 'warn' (needs attention), 'info'."""
    out = []

    def add(name, level, rows, detail, fmt=lambda r: str(tuple(r))):
        out.append(dict(name=name, level=level if rows else "ok", count=len(rows), detail=detail, sample=[fmt(r) for r in rows[:5]]))

    ic = d.val("PRAGMA integrity_check")
    out.append(dict(name="SQLite integrity check", level="ok" if ic == "ok" else "error", count=0 if ic == "ok" else 1, detail="PRAGMA integrity_check", sample=[] if ic == "ok" else [str(ic)]))
    fk = _q(d, "PRAGMA foreign_key_check")
    add("Orphan / invalid foreign keys", "error", fk, "Rows pointing at records that do not exist", lambda r: "%s row %s -> %s" % (r[0], r[1], r[2]))
    add("Duplicate asset IDs or property numbers", "error",
        _q(d, "SELECT asset_id, COUNT(*) FROM assets GROUP BY lower(asset_id) HAVING COUNT(*)>1 UNION ALL SELECT property_no, COUNT(*) FROM assets WHERE property_no IS NOT NULL GROUP BY lower(property_no) HAVING COUNT(*)>1"),
        "Each asset ID / property number must be unique")
    add("Duplicate serial numbers (active assets)", "warn",
        _q(d, "SELECT serial_no, COUNT(*) FROM assets WHERE archived=0 AND serial_no IS NOT NULL AND serial_no<>'' GROUP BY lower(serial_no) HAVING COUNT(*)>1"),
        "Two active assets share a serial number")
    st = ",".join("'%s'" % s for s in STATUSES)
    cd = ",".join("'%s'" % s for s in CONDITIONS)
    add("Invalid asset status or condition", "error", _q(d, "SELECT asset_id, status, condition FROM assets WHERE status NOT IN (%s) OR condition NOT IN (%s)" % (st, cd)), "Values outside the configured lists")
    add("Disposed assets without a completed disposal record", "error",
        _q(d, "SELECT a.asset_id FROM assets a WHERE a.status='Disposed' AND NOT EXISTS (SELECT 1 FROM disposals p WHERE p.asset_id=a.id)"), "Status says Disposed but no disposal exists", lambda r: r[0])
    add("Disposal records for assets that are still active", "warn",
        _q(d, "SELECT a.asset_id, a.status FROM disposals p JOIN assets a ON a.id=p.asset_id WHERE a.status NOT IN ('Disposed','Retired','Lost')"), "A completed disposal exists but the asset status was changed back")
    add("Poor/Damaged assets missing from the disposal candidate list", "error",
        _q(d, "SELECT a.asset_id FROM assets a WHERE a.condition IN ('Poor','Damaged','Unserviceable') AND a.archived=0 AND a.status NOT IN ('Disposed','Retired','Lost') "
              "AND NOT EXISTS (SELECT 1 FROM disposal_candidates c WHERE c.asset_id=a.id AND c.resolved_at IS NULL)"), "The automatic list is out of step with asset conditions", lambda r: r[0])
    add("Assets whose current room differs from their last recorded movement", "error",
        _q(d, """SELECT a.asset_id, a.room_id, m.to_room_id FROM assets a JOIN room_movements m ON m.id=(SELECT MAX(id) FROM room_movements WHERE asset_id=a.id)
                 WHERE a.room_id IS NOT m.to_room_id"""), "Current location and movement history disagree")
    add("Assets in a room with no movement history", "warn",
        _q(d, "SELECT a.asset_id FROM assets a WHERE a.room_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM room_movements m WHERE m.asset_id=a.id)"), "Room set without a recorded movement", lambda r: r[0])
    add("Broken movement chains", "error",
        _q(d, """SELECT m.id, m.asset_id FROM room_movements m WHERE m.from_room_id IS NOT
                 (SELECT p.to_room_id FROM room_movements p WHERE p.asset_id=m.asset_id AND p.id<m.id ORDER BY p.id DESC LIMIT 1)
                 AND EXISTS (SELECT 1 FROM room_movements p WHERE p.asset_id=m.asset_id AND p.id<m.id)"""), "A movement starts somewhere the previous one did not end")
    add("Active assets inside inactive rooms", "warn",
        _q(d, "SELECT a.asset_id, r.room_no FROM assets a JOIN rooms r ON r.id=a.room_id WHERE r.active=0 AND a.archived=0 AND a.status NOT IN ('Disposed','Retired','Lost')"), "Room was deactivated while holding equipment")
    add("Expected-equipment entries for disposed or archived assets", "warn",
        _q(d, "SELECT r.room_no, a.asset_id FROM room_expected x JOIN assets a ON a.id=x.asset_id JOIN rooms r ON r.id=x.room_id WHERE a.archived=1 OR a.status IN ('Disposed','Retired')"), "Stale expected list entries")
    add("Users without a department", "warn", _q(d, "SELECT username FROM users WHERE department_id IS NULL AND active=1"), "Every user should belong to a department", lambda r: r[0])
    add("Active users in an inactive department", "warn",
        _q(d, "SELECT u.username, dp.name FROM users u JOIN departments dp ON dp.id=u.department_id WHERE u.active=1 AND dp.active=0"), "Reassign these users")
    add("Access grants pointing at missing records", "error",
        _q(d, """SELECT g.id FROM access_grants g WHERE g.active=1 AND NOT EXISTS (SELECT 1 FROM (
                 SELECT 'department' t, id FROM departments UNION ALL SELECT 'category', id FROM categories UNION ALL SELECT 'location', id FROM locations
                 UNION ALL SELECT 'room', id FROM rooms) x WHERE x.t=g.scope_type AND x.id=g.scope_id)"""), "A grant refers to a deleted department/category/location/room", lambda r: "grant #%s" % r[0])
    add("Disposal requests in an unknown state", "error", _q(d, "SELECT request_no FROM disposal_requests WHERE status NOT IN (%s)" % ",".join("'%s'" % s for s in DISPOSAL_STATUSES)), "", lambda r: r[0])
    add("Assets without a department", "info", _q(d, "SELECT asset_id FROM assets WHERE department_id IS NULL AND archived=0"), "Department-limited users cannot see these", lambda r: r[0])
    bad = verify_audit_chain(d)
    out.append(dict(name="Audit trail hash chain", level="ok" if bad is None else "error", count=0 if bad is None else 1, detail="Every audit entry links to the previous one",
                    sample=[] if bad is None else [str(bad)]))
    return out


def summary(checks):
    return {k: sum(1 for c in checks if c["level"] == k) for k in ("error", "warn", "info", "ok")}
