"""Background monitor: ONE scheduler thread that runs the scheduled backup, backup-health checks, the periodic restore test, operational alert
digests and housekeeping. Each task records a heartbeat (system_heartbeat) so the health dashboard can show whether it is alive, and a task that
fails is logged and reported - it never stops the thread or the other tasks. `tick(app)` runs whatever is due (tests call it directly)."""
import os
import threading
import time
from datetime import datetime, timedelta

from ..constants import INACTIVE_STATUSES
from ..db import now, open_standalone
from . import backup as bk
from . import notifications as nf
from . import secevents

TICK_SECONDS = 60
LIVE = "a.archived=0 AND a.status NOT IN (%s)" % ",".join("'%s'" % s for s in INACTIVE_STATUSES)
_thread = None


def _setting(d, key, default):
    v = d.val("SELECT value FROM settings WHERE key=?", (key,))
    return v if v not in (None, "") else default


def _beat(app, name, ok=True, detail=""):
    d = open_standalone(app)
    try:
        with d.tx():
            d.run("INSERT INTO system_heartbeat(name,last_beat,detail,ok) VALUES(?,?,?,?) ON CONFLICT(name) DO UPDATE SET last_beat=excluded.last_beat, detail=excluded.detail, ok=excluded.ok",
                  (name, now(), (detail or "")[:300], 1 if ok else 0))
    finally:
        d.conn.close()


def _last(app, name):
    d = open_standalone(app)
    try:
        r = d.val("SELECT last_beat FROM system_heartbeat WHERE name=?", ("task:" + name,))
        return datetime.strptime(r, "%Y-%m-%d %H:%M:%S") if r else None
    finally:
        d.conn.close()


def _due(app, name, every_hours):
    last = _last(app, name)
    return last is None or datetime.now() - last >= timedelta(hours=every_hours)


def _alert_admins(app, kind, title, body, link, dedupe):
    """Backup / system problems go to everyone who may see the health dashboard or the security centre."""
    d = open_standalone(app)
    try:
        with d.tx(), app.app_context():
            for perm in ("health", "settings"):
                nf.notify_perm(perm, kind, title, body, link, "bad", dedupe=dedupe, db=d)
    finally:
        d.conn.close()


# ---------------------------------------------------------------- tasks
def task_backup(app):
    d = open_standalone(app)
    try:
        enabled = _setting(d, "auto_backup", "1") == "1"
        keep = int(float(_setting(d, "backup_keep", 14)))
        keep_pm = int(float(_setting(d, "backup_keep_premigration", 5)))
    finally:
        d.conn.close()
    if not enabled:
        return "disabled"
    try:
        p = bk.make_backup(app, kind="auto", full=True)
        bk.prune(app, keep, keep_pm)
        d = open_standalone(app)
        try:
            with d.tx(), app.app_context():
                from ..db import audit
                audit("Automatic backup", "Backup", os.path.basename(p), "Scheduled backup (verified, checksum written)", user="system", db=d)
        finally:
            d.conn.close()
        return "ok: " + os.path.basename(p)
    except Exception as e:
        with app.app_context():
            secevents.record("backup_failed", "high", detail=str(e)[:300], needs_review=True)
        _alert_admins(app, "backup", "Scheduled backup FAILED", str(e)[:300], "/admin/health", "backup-fail-%s" % datetime.now().strftime("%Y%m%d%H"))
        raise


def task_backup_check(app):
    st = bk.status(app)
    if st["overdue"]:
        age = "no backup yet" if st["age_hours"] is None else "last good backup %.0f hours ago" % st["age_hours"]
        with app.app_context():
            secevents.record("backup_overdue", "high", detail="Backup overdue: %s" % age, needs_review=True)
        _alert_admins(app, "backup", "Backup overdue", "%s (limit %.0f hours). Check the server and the Backup page." % (age, st["overdue_hours"]), "/admin/backups",
                      "backup-overdue-%s" % datetime.now().strftime("%Y%m%d"))
        return "overdue"
    return "ok"


def task_restore_test(app):
    ok, msg = bk.restore_test(app)
    if not ok:
        with app.app_context():
            secevents.record("backup_failed", "high", detail="Restore test failed: %s" % msg[:300], needs_review=True)
        _alert_admins(app, "backup", "Backup restore test FAILED", msg[:300], "/admin/backups", "restore-fail-%s" % datetime.now().strftime("%Y%m%d"))
        raise RuntimeError(msg)
    return msg


def _digest(d, kind, title, body_fmt, where, perm, link, severity, period):
    """One notification per recipient per department per period (week/day) summarising a standing backlog - never one per asset."""
    rows = d.all("SELECT a.department_id AS dept, COUNT(*) AS n FROM assets a WHERE %s AND (%s) GROUP BY a.department_id" % (LIVE, where))
    made = 0
    for r in rows:
        ids = [u["id"] for u in nf.recipients(perm, r["dept"], None, d)]
        made += nf.notify(ids, kind, title % r["n"], body_fmt, link, severity, dedupe="%s-%s-%s" % (kind, period, r["dept"]), db=d)
    return made


def task_alerts(app):
    """Operational notifications: damaged/missing assets, disposal candidates, overdue inspections, maintenance due. Weekly digests per department."""
    from ..db import get_setting
    period = datetime.now().strftime("%G-W%V")
    made = 0
    with app.app_context():
        from flask import g
        from ..db import get_db
        d = get_db()
        days = int(float(get_setting("inspection_interval_days", 365) or 365))
        made += _digest(d, "damaged", "%d asset(s) reported damaged or unserviceable", "Review them and arrange repair or a disposal request.",
                        "a.condition IN ('Damaged','Unserviceable') AND a.status NOT IN ('Missing')", "maintenance", "/assets?condition=Damaged", "warn", period)
        made += _digest(d, "missing", "%d asset(s) reported missing", "Locate them or record the loss through the proper workflow.", "a.status='Missing'", "inspect", "/assets?status=Missing", "bad", period)
        made += _digest(d, "disposal", "%d asset(s) are disposal candidates", "Poor, damaged or unserviceable assets with no disposal request yet. Nothing is disposed without approval.",
                        "a.condition IN ('Poor','Damaged','Unserviceable') AND NOT EXISTS (SELECT 1 FROM disposal_requests r WHERE r.asset_id=a.id AND r.status IN ('Pending Approval','Approved','Returned'))",
                        "dispose", "/disposal", "info", period)
        made += _digest(d, "inspection", "%d asset(s) are overdue for inspection", "Scan the tag or open Inspections to verify them.",
                        "a.last_inspection_date IS NULL OR date(a.last_inspection_date) <= date('now','-%d days')" % days, "inspect", "/inspections", "warn", period)
        rem = int(float(get_setting("maintenance_reminder_days", 14) or 14))
        rows = d.all("SELECT a.department_id AS dept, COUNT(*) AS n FROM maintenance m JOIN assets a ON a.id=m.asset_id WHERE m.status IN ('Scheduled','In Progress') "
                     "AND m.maint_date IS NOT NULL AND date(m.maint_date) <= date('now','+%d days') GROUP BY a.department_id" % rem)
        for r in rows:
            ids = [u["id"] for u in nf.recipients("maintenance", r["dept"], None, d)]
            made += nf.notify(ids, "maintenance", "%d maintenance job(s) are due or overdue" % r["n"], "Open Maintenance to schedule or complete them.", "/maintenance", "warn",
                              dedupe="maintenance-%s-%s" % (period, r["dept"]), db=d)
        d.run("DELETE FROM notifications WHERE read_at IS NOT NULL AND created_at < datetime('now','-180 days')")
    return "%d notification(s)" % made


def task_housekeeping(app):
    with app.app_context():
        from ..db import get_db
        from . import sessions
        d = get_db()
        d.run("DELETE FROM login_attempts WHERE ts < ?", (time.time() - 86400,))
        sessions.purge_old(90)
        d.run("DELETE FROM app_errors WHERE ts < datetime('now','-180 days')")
    return "ok"


TASKS = (  # (name, every_hours key/default, function)
    ("backup", ("backup_interval_hours", 24.0), task_backup),
    ("backup_check", (None, 6.0), task_backup_check),
    ("restore_test", ("backup_restore_test_days", 7.0, 24), task_restore_test),
    ("alerts", (None, 24.0), task_alerts),
    ("housekeeping", (None, 24.0), task_housekeeping),
)


def _interval(app, spec):
    key, default = spec[0], spec[1]
    mult = spec[2] if len(spec) > 2 else 1
    if not key:
        return default
    d = open_standalone(app)
    try:
        return max(0.05, float(_setting(d, key, default)) * mult)
    except (TypeError, ValueError):
        return default * mult
    finally:
        d.conn.close()


def tick(app, force=()):
    """Run every task that is due (or named in `force`). Returns {task: 'result' | 'FAILED: reason'}."""
    out = {}
    for name, spec, fn in TASKS:
        if name not in force and not _due(app, name, _interval(app, spec)):
            continue
        try:
            res = fn(app)
            _beat(app, "task:" + name, True, str(res))
            out[name] = res
        except Exception as e:
            app.logger.error("Monitor task %s failed: %s", name, e)
            _beat(app, "task:" + name, False, str(e))
            out[name] = "FAILED: %s" % e
    _beat(app, "scheduler", True, "alive")
    return out


def start(app):
    """Start the single scheduler thread (idempotent)."""
    global _thread
    if _thread and _thread.is_alive():
        return _thread

    def loop():
        time.sleep(20)                       # let the web server finish starting first
        while True:
            try:
                tick(app)
            except Exception as e:           # never kill the thread
                app.logger.error("Monitor tick failed: %s", e)
            time.sleep(TICK_SECONDS)
    _thread = threading.Thread(target=loop, name="evli-monitor", daemon=True)
    _thread.start()
    return _thread


def is_alive():
    return bool(_thread and _thread.is_alive())
