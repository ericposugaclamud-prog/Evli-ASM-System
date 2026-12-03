"""Factory data reset.

Everything here runs only after the route has checked: Super Administrator, a two-step confirmation, the signed-in
user's password again and a typed phrase. This module itself:
  1. makes and verifies a full backup (nothing is deleted if that fails),
  2. wipes the data in ONE database transaction (all or nothing), temporarily lifting the "history is permanent"
     triggers and putting every one of them back before the commit,
  3. only then removes uploaded files, compacts the database file and signs the other users out.

Two scopes:
  "data" - remove all items and transactions; keep user accounts, roles, settings and the master lists
           (departments, categories, locations, rooms, employees, room types/statuses, transfer reasons).
  "full" - remove everything, including the master lists, rooms, employees, settings and every user account except the
           administrator who performs the reset; settings and the standard lists return to their first-install defaults.
"""
import os
import shutil
import time

from ..db import DB, audit, connect, init_db
from . import backup as bk

MODES = ("data", "full")
PHRASE = "RESET EVLI"

# Lists kept by the "data" scope (and wiped + re-seeded by "full").
MASTER_TABLES = frozenset({"categories", "departments", "locations", "employees", "rooms",
                           "room_types", "room_statuses", "transfer_reasons"})
# Access configuration kept by the "data" scope.
ACCESS_TABLES = frozenset({"users", "custom_roles", "user_permission_overrides", "access_grants",
                           # security history and monitoring survive a data reset (a full reset still clears them)
                           "user_sessions", "password_history", "security_events", "permission_changes", "backup_runs", "system_heartbeat"})
# Every table that holds items / transactions / history. Anything not listed anywhere is treated as data too,
# so a future table can never survive a "fresh start" by accident (test_reset checks this list stays complete).
DATA_TABLES = frozenset({
    "assets", "assignments", "transfers", "inspections", "maintenance", "disposals", "disposal_candidates",
    "disposal_events", "disposal_requests", "purchases", "purchase_lines", "attachments", "import_batches",
    "import_rows", "email_outbox", "inv_items", "inv_sessions", "room_expected", "room_inspection_items",
    "room_inspections", "room_movements", "room_qr_expected", "room_qr_scans", "room_qr_sessions",
    "department_qr_expected", "department_qr_scans", "department_qr_sessions", "qr_activity", "audit_log",
    "login_attempts", "counters", "notifications", "approvals", "dq_resolutions", "offline_drafts", "app_errors"})

# What the confirmation screen counts, in plain words.
SUMMARY = (
    ("Items (assets)", ("assets",)),
    ("Assignments, transfers and room movements", ("assignments", "transfers", "room_movements", "room_expected")),
    ("Inspections and room / department verifications", ("inspections", "room_inspections", "room_qr_sessions",
                                                          "department_qr_sessions", "inv_sessions")),
    ("Maintenance records", ("maintenance",)),
    ("Purchases and purchase lines", ("purchases", "purchase_lines")),
    ("Disposal requests and records", ("disposal_requests", "disposals", "disposal_candidates")),
    ("Attachments and photos", ("attachments",)),
    ("Import batches", ("import_batches",)),
    ("Audit trail entries", ("audit_log",)),
)


def _tables(d):
    return [r["name"] for r in d.all("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]


def _count(d, table):
    try:
        return d.val('SELECT COUNT(*) FROM "%s"' % table) or 0
    except Exception:
        return 0


def tables_to_clear(all_tables, mode, keep_numbering=False):
    """Tables whose rows are deleted. `users` and `settings` are handled separately in the full scope."""
    if mode not in MODES:
        raise ValueError("Unknown reset scope")
    if mode == "data":
        keep = set(ACCESS_TABLES) | MASTER_TABLES | {"settings"}
    else:                                   # full: only the performing administrator (users) and the settings table itself stay
        keep = {"users", "settings", "user_sessions"}
    if keep_numbering:
        keep.add("counters")
    return [t for t in all_tables if t not in keep]


def preview(d, upload_dir, mode, keep_numbering=False):
    """Counts shown on the confirmation screen: what will be removed and what stays."""
    remove = [(label, sum(_count(d, t) for t in tbls)) for label, tbls in SUMMARY]
    files = 0
    if os.path.isdir(upload_dir):
        files = sum(1 for f in os.listdir(upload_dir) if os.path.isfile(os.path.join(upload_dir, f)))
    remove.append(("Uploaded files", files))
    keep = []
    users = _count(d, "users")
    if mode == "data":
        keep.append(("User accounts and roles", users))
        keep.append(("System settings and branding", _count(d, "settings")))
        keep += [("Departments", _count(d, "departments")), ("Categories", _count(d, "categories")),
                 ("Rooms", _count(d, "rooms")), ("Employees", _count(d, "employees")),
                 ("Locations", _count(d, "locations"))]
    else:
        remove += [("Other user accounts", max(users - 1, 0)), ("Rooms", _count(d, "rooms")),
                   ("Employees", _count(d, "employees")), ("Departments", _count(d, "departments")),
                   ("Categories", _count(d, "categories")), ("Locations", _count(d, "locations"))]
        keep.append(("Your administrator account", 1))
    return dict(remove=remove, keep=keep, total_items=_count(d, "assets"))


def _wipe(d, user, mode, keep_numbering, backup_name):
    """One transaction: lift the immutability triggers, delete, put every trigger back, write the first audit entry."""
    tables = _tables(d)
    clear = tables_to_clear(tables, mode, keep_numbering)
    before = {t: _count(d, t) for t in clear}
    with d.tx():
        d.conn.execute("PRAGMA defer_foreign_keys=ON")        # foreign keys are verified once, at COMMIT
        triggers = d.all("SELECT name, sql FROM sqlite_master WHERE type='trigger' AND sql IS NOT NULL")
        for t in triggers:
            d.conn.execute('DROP TRIGGER IF EXISTS "%s"' % t["name"])
        for t in clear:
            d.conn.execute('DELETE FROM "%s"' % t)
        if mode == "full":
            d.run("DELETE FROM user_sessions WHERE user_id<>?", (user["id"],))   # the performing administrator stays signed in
            d.run("DELETE FROM users WHERE id<>?", (user["id"],))
            d.run("UPDATE users SET department_id=NULL")
            d.conn.execute("DELETE FROM settings")
        for t in triggers:                                     # every protective trigger is restored before COMMIT
            d.conn.execute(t["sql"])
        removed_assets = before.get("assets", 0)
        audit("Factory reset", "System", mode,
              "%s reset by %s. Items removed: %d; audit entries removed: %d; numbering %s; backup: %s" % (
                  "Full factory" if mode == "full" else "Data", user["username"], removed_assets,
                  before.get("audit_log", 0), "kept" if keep_numbering else "restarted", backup_name),
              user=user["username"], db=d)
        # sign every OTHER user out; the person performing the reset stays signed in
        d.run("UPDATE users SET session_version=session_version+1 WHERE id<>?", (user["id"],))
    return before


def _after(app, d, mode):
    """Work that must happen after the commit: reseed defaults, compact the file, remove uploaded files."""
    if mode == "full":
        init_db(app)                                           # idempotent: default settings + standard lists
        conn = connect(app.config["DB_PATH"])
        try:
            DB(conn).run("UPDATE users SET department_id=(SELECT id FROM departments WHERE active=1 "
                         "ORDER BY (name='Information Technology') DESC, id LIMIT 1) WHERE department_id IS NULL")
        finally:
            conn.close()
    up = app.config["UPLOAD_DIR"]
    removed = 0
    if os.path.isdir(up):
        for f in os.listdir(up):
            p = os.path.join(up, f)
            if os.path.isfile(p):
                try:
                    os.remove(p)
                    removed += 1
                except OSError as e:
                    app.logger.warning("reset: could not remove %s: %s", f, e)
        branding = os.path.join(up, "branding")
        if mode == "full" and os.path.isdir(branding):
            keep = os.path.join(app.config["BACKUP_DIR"], "branding_before_reset_" + time.strftime("%Y%m%d_%H%M%S"))
            shutil.move(branding, keep)                        # moved, not deleted: the logo is never lost
    try:
        d.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        d.conn.execute("VACUUM")                               # physically drop the deleted data from the file
    except Exception as e:
        app.logger.warning("reset: compact skipped: %s", e)
    return removed


def perform(app, d, user, mode, keep_numbering=False):
    """Back up, wipe, clean up. Raises (and changes nothing) if the backup cannot be made and verified."""
    if mode not in MODES:
        raise ValueError("Unknown reset scope")
    path = bk.make_backup(app, kind="pre-reset", full=True)     # RuntimeError here aborts before anything is deleted
    backup_name = os.path.basename(path)
    before = _wipe(d, user, mode, keep_numbering, backup_name)
    files = _after(app, d, mode)
    app.logger.warning("FACTORY RESET (%s) performed by %s; backup %s", mode, user["username"], backup_name)
    return dict(backup=backup_name, items=before.get("assets", 0), files=files)
