"""Security event log + suspicious-activity detection.

Events are written on their OWN connection (like the access-denied log) so they persist even when the request that caused them is
rolled back or aborted. They are append-only (database triggers); an administrator can later *review* an alert once, with a note.
"""
import time

from flask import current_app, has_request_context, request

from ..db import now, open_standalone

SEVERITY_ORDER = {"info": 0, "low": 1, "medium": 2, "high": 3, "critical": 4}
EVENT_LABELS = {
    "login_success": "Sign-in", "login_failure": "Failed sign-in", "login_locked": "Sign-in locked (too many failures)",
    "login_blocked": "Sign-in refused (suspended account)", "logout": "Sign-out", "mfa_success": "Second step passed",
    "mfa_failure": "Second step failed", "mfa_enrolled": "Authenticator enrolled", "mfa_reset": "Authenticator reset",
    "mfa_recovery_used": "Recovery code used", "access_denied": "Unauthorised access attempt", "idor_attempt": "Attempt to open another department's record",
    "suspicious": "Suspicious activity", "role_change": "Role changed", "permission_change": "Permissions changed",
    "user_created": "User created", "user_suspended": "User suspended", "user_reactivated": "User reactivated",
    "user_deactivated": "User deactivated", "password_reset": "Password reset by administrator", "password_changed": "Password changed",
    "session_revoked": "Session revoked", "session_expired": "Session expired", "admin_action": "Administrative action",
    "backup_failed": "Backup failed", "backup_overdue": "Backup overdue", "restore_performed": "Restore performed",
    "settings_changed": "Security settings changed", "csrf_rejected": "Request rejected (CSRF)", "new_device": "Sign-in from a new address",
}


def _ctx():
    ip = ua = ""
    if has_request_context():
        ip = request.remote_addr or ""
        ua = (request.headers.get("User-Agent") or "")[:200]
    return ip, ua


def record(event_type, severity="info", username=None, user_id=None, detail="", needs_review=False, actor=None, db=None, alert=None):
    """Write one security event. Returns its id (or None if logging itself failed - logging must never break the request)."""
    ip, ua = _ctx()
    own = db is None
    d = db
    try:
        if own:
            d = open_standalone(current_app)
        if own:
            d.conn.execute("BEGIN IMMEDIATE")
        cur = d.run("INSERT INTO security_events(ts,event_type,severity,username,user_id,actor,ip,user_agent,detail,needs_review) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (now(), event_type, severity, username, user_id, actor, ip, ua, (detail or "")[:600], 1 if needs_review else 0))
        eid = cur.lastrowid
        if own:
            d.conn.execute("COMMIT")
    except Exception as e:           # never let monitoring break a request
        try:
            if own and d is not None:
                d.conn.execute("ROLLBACK")
        except Exception:
            pass
        current_app.logger.warning("security event could not be recorded (%s): %s", event_type, e)
        return None
    finally:
        if own and d is not None:
            d.conn.close()
    if alert if alert is not None else (SEVERITY_ORDER.get(severity, 0) >= 3 or needs_review):
        _alert(event_type, severity, username, detail, eid)
    return eid


def _alert(event_type, severity, username, detail, eid):
    """Tell everyone who holds the Security centre permission (own connection; best effort)."""
    try:
        from . import notifications as nf
        d = open_standalone(current_app)
        try:
            d.conn.execute("BEGIN IMMEDIATE")
            nf.notify_perm("security", "security", EVENT_LABELS.get(event_type, event_type) + (" - %s" % username if username else ""), detail or "",
                           "/admin/security#alerts", "bad" if SEVERITY_ORDER.get(severity, 0) >= 3 else "warn", ("security_event", eid),
                           dedupe="secev-%s" % eid, db=d)
            d.conn.execute("COMMIT")
        finally:
            d.conn.close()
    except Exception as e:
        current_app.logger.warning("security alert could not be delivered: %s", e)


def _recent(d, event_type, username=None, ip=None, minutes=15):
    since = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - minutes * 60))
    q, a = "SELECT 1 FROM security_events WHERE event_type=? AND ts>=?", [event_type, since]
    if username is not None:
        q += " AND username=?"; a.append(username)
    if ip is not None:
        q += " AND ip=?"; a.append(ip)
    return bool(d.val(q + " LIMIT 1", a))


def analyze_failure(d, username, ip):
    """Called after a failed sign-in (the failure is already stored in login_attempts). Raises 'suspicious' alerts, de-duplicated for 15 minutes."""
    since = time.time() - 600
    row = d.one("""SELECT SUM(username=? COLLATE NOCASE) AS per_user, COUNT(DISTINCT CASE WHEN username=? COLLATE NOCASE THEN ip END) AS ips_for_user,
                   SUM(ip=?) AS per_ip, COUNT(DISTINCT CASE WHEN ip=? THEN lower(username) END) AS users_from_ip
                   FROM login_attempts WHERE ok=0 AND ts>?""", (username, username, ip, ip, since))
    if not row:
        return
    if (row["users_from_ip"] or 0) >= 8 and not _recent(d, "suspicious", ip=ip) :
        record("suspicious", "high", username=None, detail="Password spraying: %d different accounts tried from %s in 10 minutes" % (row["users_from_ip"], ip), needs_review=True)
    if (row["ips_for_user"] or 0) >= 3 and (row["per_user"] or 0) >= 6 and not _recent(d, "suspicious", username=username):
        record("suspicious", "high", username=username, detail="Distributed guessing: %d failures for '%s' from %d addresses in 10 minutes" % (row["per_user"], username, row["ips_for_user"]), needs_review=True)


def analyze_success(d, user, ip):
    """After a successful sign-in: failures just before it, and a first sign-in from an address the account has not used before."""
    since = time.time() - 900
    fails = d.val("SELECT COUNT(*) FROM login_attempts WHERE ok=0 AND ts>? AND username=? COLLATE NOCASE", (since, user["username"])) or 0
    if fails >= 5:
        record("suspicious", "medium", username=user["username"], user_id=user["id"],
               detail="Signed in successfully after %d failed attempts in the last 15 minutes - confirm this was the account owner" % fails, needs_review=True)
    prior = d.val("SELECT COUNT(*) FROM security_events WHERE event_type='login_success' AND user_id=?", (user["id"],)) or 0
    seen_ip = d.val("SELECT 1 FROM security_events WHERE event_type='login_success' AND user_id=? AND ip=? LIMIT 1", (user["id"], ip))
    if prior and not seen_ip:
        record("new_device", "low", username=user["username"], user_id=user["id"], detail="First sign-in from %s" % ip)


def analyze_denied(username, path):
    """Repeated access-denied events by one person are escalated once."""
    try:
        d = open_standalone(current_app)
        try:
            since = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 600))
            n = d.val("SELECT COUNT(*) FROM security_events WHERE event_type='access_denied' AND username=? AND ts>=?", (username, since)) or 0
            if n >= 8 and not _recent(d, "suspicious", username=username):
                pass_ = True
            else:
                pass_ = False
        finally:
            d.conn.close()
        if pass_:
            record("suspicious", "medium", username=username, detail="%d refused requests in 10 minutes (last: %s)" % (n, path), needs_review=True)
    except Exception as e:
        current_app.logger.warning("denied-analysis failed: %s", e)
