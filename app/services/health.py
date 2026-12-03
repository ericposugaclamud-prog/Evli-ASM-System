"""System health: every check returns (status, headline, detail) with status 'ok' | 'warn' | 'bad' | 'off'. Read-only; changes nothing."""
import os
import shutil
import sqlite3
import time
from datetime import datetime

from .. import httpsconf as hc
from . import backup as bk
from . import monitor

DISK_WARN_GB, DISK_BAD_GB = 5.0, 1.0


def _cert_expiry(data_root):
    """Earliest expiry among the certificates the HTTPS service holds: (days_left, name) or None when HTTPS is not set up."""
    p = hc.paths(data_root)
    found = []
    try:
        from cryptography import x509
    except Exception:
        return None
    for root, _dirs, files in os.walk(p["storage"]):
        for f in files:
            if f.endswith(".crt"):
                try:
                    c = x509.load_pem_x509_certificate(open(os.path.join(root, f), "rb").read())
                    exp = getattr(c, "not_valid_after_utc", None) or c.not_valid_after
                    days = (exp.replace(tzinfo=None) - datetime.utcnow()).total_seconds() / 86400.0
                    found.append((days, f))
                except Exception:
                    continue
    return min(found) if found else None


def checks(app, d):
    cfg = app.config
    out = []

    # application server
    up = (datetime.now() - app.config.get("STARTED_AT", datetime.now())).total_seconds()
    out.append(("Application server", "ok", "Running", "Up for %d min. Version %s." % (up // 60, app.config.get("APP_VERSION_STR", ""))))

    # database connectivity + integrity (quick_check is fast; the full check is on the Data integrity page)
    try:
        from .common import ttl_cached

        def scan():                                  # a full scan: seconds on a large register, so it is repeated at most every 2 minutes
            t0 = time.time()
            qc_ = d.val("PRAGMA quick_check")
            return qc_, len(d.conn.execute("PRAGMA foreign_key_check").fetchall()), (time.time() - t0) * 1000, datetime.now().strftime("%H:%M:%S")
        qc, fk, ms, at = ttl_cached(("integrity", cfg["DB_PATH"]), 120, scan)
        if qc != "ok" or fk:
            out.append(("Database", "bad", "Integrity problem", "quick_check: %s; foreign-key problems: %d. Restore from the latest backup and call support." % (qc, fk)))
        else:
            mb = os.path.getsize(cfg["DB_PATH"]) / 1048576.0
            out.append(("Database", "ok", "Connected, integrity OK", "%.1f MB. Integrity checked at %s (took %.0f ms; repeated every 2 minutes)." % (mb, at, ms)))
    except sqlite3.Error as e:
        out.append(("Database", "bad", "Cannot be read", str(e)))

    # backups
    st = bk.status(app)
    if not st["enabled"]:
        out.append(("Backups", "warn", "Automatic backups are OFF", "Turn them on in Settings so there is always a recent copy."))
    elif st["overdue"]:
        out.append(("Backups", "bad", "Backup overdue", "Last good backup: %s. Limit: %.0f hours." % (st["last_ok"]["ts"] if st["last_ok"] else "none", st["overdue_hours"])))
    elif st["last_fail"] and (not st["last_ok"] or st["last_fail"]["id"] > st["last_ok"]["id"]):
        out.append(("Backups", "bad", "The latest backup attempt failed", (st["last_fail"]["detail"] or "")[:200]))
    else:
        out.append(("Backups", "ok", "Last good backup %s" % (st["last_ok"]["ts"] if st["last_ok"] else "(older file)"), "%d backup file(s) kept." % st["count"]))
    rt = st["restore_test"]
    if not rt:
        out.append(("Restore test", "warn", "Never tested", "The monitor tests a restore on a separate copy every few days; you can run it on the Backup page."))
    elif not rt["ok"]:
        out.append(("Restore test", "bad", "Last restore test FAILED", (rt["detail"] or "")[:200]))
    else:
        out.append(("Restore test", "ok", "Passed on %s" % rt["ts"], rt["detail"] or ""))

    # disk
    du = shutil.disk_usage(os.path.dirname(cfg["DB_PATH"]))
    free = du.free / 1073741824.0
    out.append(("Disk space", "bad" if free < DISK_BAD_GB else ("warn" if free < DISK_WARN_GB else "ok"), "%.1f GB free of %.0f GB" % (free, du.total / 1073741824.0),
                "Backups and photos need room to grow." if free >= DISK_WARN_GB else "Free up space soon: backups will start failing."))

    # HTTPS certificate
    c = _cert_expiry(cfg.get("DATA_ROOT") or os.path.dirname(cfg["DB_PATH"]))
    if c is None:
        out.append(("HTTPS certificate", "off", "HTTPS not set up", "Phone cameras need HTTPS. Run SETUP_HTTPS.bat to enable it."))
    else:
        days, name = c
        out.append(("HTTPS certificate", "bad" if days < 7 else ("warn" if days < 30 else "ok"), "Expires in %d day(s)" % days if days >= 0 else "EXPIRED", "Earliest expiry among: %s." % name))

    # application errors
    n24 = d.val("SELECT COUNT(*) FROM app_errors WHERE ts >= datetime('now','-1 day')") or 0
    last = d.one("SELECT ts, path, error_type FROM app_errors ORDER BY id DESC LIMIT 1")
    out.append(("Application errors", "bad" if n24 >= 10 else ("warn" if n24 else "ok"), "%d in the last 24 hours" % n24,
                ("Latest: %s on %s (%s). See logs/server.log." % (last["ts"], last["path"], last["error_type"])) if last else "None recorded."))

    # background processes
    beat = d.one("SELECT * FROM system_heartbeat WHERE name='scheduler'")
    if beat is None:
        out.append(("Background monitor", "warn" if app.testing else "bad", "No heartbeat yet", "The scheduler has not reported in. It starts with the server."))
    else:
        age = (datetime.now() - datetime.strptime(beat["last_beat"], "%Y-%m-%d %H:%M:%S")).total_seconds()
        failed = [r["name"][5:] for r in d.all("SELECT name FROM system_heartbeat WHERE name LIKE 'task:%' AND ok=0")]
        if age > 600:
            out.append(("Background monitor", "bad", "Stopped (last beat %d min ago)" % (age // 60), "Restart the server. Scheduled backups and alerts are not running."))
        elif failed:
            out.append(("Background monitor", "warn", "Running, but task(s) failed: %s" % ", ".join(failed), "See each task below."))
        else:
            out.append(("Background monitor", "ok", "Running", "Last beat %d s ago." % age))

    # security
    openalerts = d.val("SELECT COUNT(*) FROM security_events WHERE needs_review=1 AND resolved_at IS NULL") or 0
    out.append(("Security alerts", "warn" if openalerts else "ok", "%d unresolved" % openalerts, "Open the Security centre to review them."))
    return out


def tasks(d):
    return d.all("SELECT name, last_beat, detail, ok FROM system_heartbeat WHERE name LIKE 'task:%' ORDER BY name")


def overall(rows):
    s = [r[1] for r in rows]
    return "bad" if "bad" in s else ("warn" if "warn" in s else "ok")
