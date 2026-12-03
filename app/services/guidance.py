"""Plain-language guidance for users: a first-run setup checklist for administrators and a personal 'needs attention' list.
Everything is computed live from the database and respects the signed-in user's permissions and department scope."""
from datetime import datetime

from flask import current_app, g, url_for

from ..security import can, scope_sql, unrestricted
from . import assets as asvc
from . import backup as bk


def backup_age_days():
    """Days since the newest backup, or None if there is none."""
    bl = bk.list_backups(current_app)
    if not bl:
        return None
    return (datetime.now() - datetime.strptime(bl[0]["mtime"], "%Y-%m-%d %H:%M:%S")).days


def setup_steps(d):
    """First-run checklist for people who administer the system. Returns [] when not applicable."""
    if not (can("settings") or can("users")):
        return []
    n = lambda sql, *a: d.val(sql, a)
    steps = [
        dict(label="Add your departments", hint="Housekeeping, Engineering, Front Office, ...", done=n("SELECT COUNT(*) FROM departments WHERE active=1") >= 2,
             url=url_for("admin.masters", kind="departments")),
        dict(label="Create user accounts and give each a department", hint="Each person only sees their own department's inventory.", done=n("SELECT COUNT(*) FROM users WHERE active=1") >= 2,
             url=url_for("admin.users")),
        dict(label="Add your rooms", hint="Import a list or add them one by one.", done=n("SELECT COUNT(*) FROM rooms") > 0, url=url_for("rooms.master")),
        dict(label="Create a Purchasing Officer account", hint="All equipment enters the system through the purchases this person records.", done=n("SELECT COUNT(*) FROM users WHERE role='purchasing_officer' AND active=1") > 0,
             url=url_for("admin.user_form")),
        dict(label="Record your first purchases", hint="Type them in, or bulk import from Excel. Inventory numbers are created automatically.", done=n("SELECT COUNT(*) FROM purchases") > 0, url=url_for("purchases.new")),
        dict(label="Print asset tags", hint="PDF label sheets or PNG/JPG images.", done=n("SELECT COUNT(*) FROM audit_log WHERE action IN ('Tags exported','Tag exported')") > 0, url=url_for("assets.tags")),
        dict(label="Make a backup", hint="Also copy the backups folder to another disk or USB.", done=backup_age_days() is not None, url=url_for("admin.backups")),
        dict(label="Turn on e-mail notifications (optional)", hint="Needs an internet connection and an SMTP account.", done=n("SELECT value FROM settings WHERE key='smtp_enabled'") == "1",
             url=url_for("admin.email_settings"), optional=True),
    ]
    return steps


def todo_items(d):
    """What needs this user's attention right now. Only items the user can act on, only counts above zero."""
    items = []
    ss, sp = scope_sql("a")
    me = g.user["username"]

    def add(label, count, url, level="warn"):
        if count:
            items.append(dict(label=label, count=count, url=url, level=level))

    if can("inspect"):
        add("Assets due for inspection", d.val("SELECT COUNT(*) FROM assets a WHERE " + asvc.pending_sql() + ss, sp), url_for("reports.run", key="pending-inspection"))
    if can("maintenance"):
        add("Overdue maintenance", d.val("SELECT COUNT(*) FROM maintenance m JOIN assets a ON a.id=m.asset_id WHERE m.status IN ('Scheduled','In Progress') "
                                         "AND date(m.maint_date) < date('now')" + ss, sp), url_for("workflow.maintenance"), "bad")
    if can("dispose_approve"):
        add("Disposal requests waiting for your decision",
            d.val("SELECT COUNT(*) FROM disposal_requests r JOIN assets a ON a.id=r.asset_id WHERE r.status='Pending Approval' AND r.requested_by<>?" + ss, [me] + sp),
            url_for("disposal.requests", status="Pending Approval"))
    if can("dispose"):
        add("Approved disposals ready to process", d.val("SELECT COUNT(*) FROM disposal_requests r JOIN assets a ON a.id=r.asset_id WHERE r.status='Approved'" + ss, sp),
            url_for("disposal.requests", status="Approved"))
        add("Disposal requests returned to you for changes",
            d.val("SELECT COUNT(*) FROM disposal_requests r JOIN assets a ON a.id=r.asset_id WHERE r.status='Returned' AND r.requested_by=?" + ss, [me] + sp),
            url_for("disposal.requests", status="Returned"))
        add("Poor / damaged assets with no disposal request yet",
            d.val("SELECT COUNT(*) FROM disposal_candidates dc JOIN assets a ON a.id=dc.asset_id WHERE dc.resolved_at IS NULL AND NOT EXISTS "
                  "(SELECT 1 FROM disposal_requests r WHERE r.asset_id=a.id AND r.status IN ('Pending Approval','Returned','Approved'))" + ss, sp),
            url_for("disposal.index", req="none"), "info")
    if can("asset_update"):
        us, up = scope_sql("a", "update")
        add("New purchased equipment waiting for a status and a room or location",
            d.val("SELECT COUNT(*) FROM assets a WHERE a.purchase_id IS NOT NULL AND a.room_id IS NULL AND a.location_id IS NULL AND a.archived=0 "
                  "AND a.status NOT IN ('Retired','Disposed','Lost')" + us, up),
            url_for("receiving.index", tab="waiting"), "info")
    add("Room equipment missing or in the wrong room",
        d.val("SELECT COUNT(*) FROM room_expected x JOIN assets a ON a.id=x.asset_id WHERE a.archived=0 AND a.status NOT IN ('Retired','Disposed') "
              "AND (a.room_id IS NOT x.room_id OR a.status IN ('Missing','Lost'))" + ss, sp), url_for("reports.run", key="room-missing"), "bad")
    if can("email_config"):
        add("E-mail notifications that failed to send", d.val("SELECT COUNT(*) FROM email_outbox WHERE status='Failed'"), url_for("admin.email_settings"))
    if can("backup"):
        age = backup_age_days()
        if age is None:
            add("No backup exists yet", 1, url_for("admin.backups"), "bad")
        elif age >= 7:
            add("Last backup is %d days old" % age, 1, url_for("admin.backups"), "warn")
    return items


def quick_actions():
    """Shortcut tiles for the dashboard, only for things the user is allowed to do."""
    out = []
    if can("purchase"):
        out.append(("Record Item", url_for("purchases.new"), "New equipment gets inventory numbers automatically"))
        out.append(("Import purchases", url_for("purchases.import_index"), "Bulk import from Excel/CSV"))
    from ..security import direct_entry_allowed
    if can("asset_write") and direct_entry_allowed():
        out.append(("Register asset", url_for("assets.new"), "Add a single new asset"))
    out.append(("Find / scan", url_for("main.scan"), "Open an asset by QR code or ID"))
    if can("room_update"):
        out.append(("Assign to room", url_for("rooms.move"), "Assign or move room equipment"))
        out.append(("Move many to a room", url_for("rooms.bulk"), "Scan or paste a list of asset IDs"))
    if can("inspect"):
        out.append(("Inspect a room", url_for("rooms.index"), "Check expected vs actual equipment"))
    if can("dispose"):
        out.append(("Disposal", url_for("disposal.index"), "Review poor / damaged assets"))
    if can("import") and direct_entry_allowed():
        out.append(("Bulk import", url_for("imports.index"), "Add many assets from Excel/CSV"))
    if can("tags"):
        out.append(("Print tags", url_for("assets.tags"), "PDF sheets or PNG/JPG images"))
    return out
