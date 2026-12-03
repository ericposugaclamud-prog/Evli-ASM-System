"""Optional e-mail notifications.

* Entirely optional: with SMTP disabled (default) nothing is queued and the system works fully offline.
* Notifications are queued in `email_outbox` and sent by a background thread, so a slow or unreachable mail
  server can never delay or break a save. Failures are recorded and retried (3 attempts).
* The SMTP password is never stored in plain text. It is encrypted with Fernet (AES-128-CBC + HMAC) using a key from
  the EVLI_SECRET_KEY environment variable, or else a random key file (database/mail.key, owner-only) that is created on
  first use. Back the key file up together with the database; without it the stored password must be re-entered.
"""
import base64
import hashlib
import os
import smtplib
import ssl
import threading
import time
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr

from flask import current_app, has_request_context

from ..db import DB, connect, get_db, get_setting, now, set_setting

EVENTS = {   # key -> (label, recipient roles)
    "asset_created": ("New asset registration", ("super_admin", "admin", "officer", "inventory_officer")),
    "asset_assigned": ("Asset assignment", ("super_admin", "admin", "officer", "inventory_officer")),
    "asset_transferred": ("Asset transfer", ("super_admin", "admin", "officer", "inventory_officer")),
    "inspection": ("Inspection completion", ("super_admin", "admin", "officer", "inspector")),
    "damaged": ("Damaged asset finding", ("super_admin", "admin", "officer", "approver")),
    "poor": ("Poor-condition asset finding", ("super_admin", "admin", "officer", "approver")),
    "disposal_pending": ("Pending disposal approval", ("super_admin", "admin", "approver")),
    "disposal_approved": ("Approved disposal", ("super_admin", "admin", "officer")),
    "maintenance": ("Maintenance schedule", ("super_admin", "admin", "officer", "inventory_officer")),
    "maintenance_overdue": ("Overdue maintenance", ("super_admin", "admin", "officer", "inventory_officer")),
    "user_activity": ("User account activity", ("super_admin", "admin")),
    "security": ("Security alert", ("super_admin", "admin")),
}

_wake = threading.Event()


# ------------------------------------------------------------------ credential encryption
def _fernet(app=None):
    try:
        from cryptography.fernet import Fernet
    except ImportError:
        raise RuntimeError("The 'cryptography' package is required to store e-mail credentials securely.")
    env = os.environ.get("EVLI_SECRET_KEY")
    if env:
        key = base64.urlsafe_b64encode(hashlib.sha256(env.encode()).digest())
    else:
        a = app or current_app
        kf = os.path.join(os.path.dirname(a.config["DB_PATH"]), "mail.key")
        if not os.path.exists(kf):
            fd = os.open(kf, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(Fernet.generate_key())
        with open(kf, "rb") as f:
            key = f.read().strip()
    return Fernet(key)


def store_password(plain):
    set_setting("smtp_password_enc", _fernet().encrypt(plain.encode("utf-8")).decode("ascii") if plain else "")


def read_password(app=None, d=None):
    if d is not None:
        enc = d.val("SELECT value FROM settings WHERE key='smtp_password_enc'")
    else:
        enc = get_setting("smtp_password_enc", "")
    if not enc:
        return ""
    try:
        return _fernet(app).decrypt(enc.encode("ascii")).decode("utf-8")
    except Exception:
        return ""


# ------------------------------------------------------------------ sending
def _cfg(d):
    g = lambda k, dflt="": d.val("SELECT value FROM settings WHERE key=?", (k,)) or dflt
    return dict(host=g("smtp_host"), port=int(g("smtp_port", "587") or 587), security=g("smtp_security", "starttls"),
                user=g("smtp_user"), auth=g("smtp_auth", "1") == "1", sender=g("smtp_from"),
                sender_name=g("smtp_from_name", "EVLI Asset Management System"))


def _send(cfg, password, to_addr, subject, body):
    if not cfg["host"] or not cfg["sender"]:
        raise RuntimeError("SMTP server and sender address are not configured.")
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr((cfg["sender_name"], cfg["sender"]))
    msg["To"] = to_addr
    msg.set_content(body)
    ctx = ssl.create_default_context()
    if cfg["security"] == "ssl":
        srv = smtplib.SMTP_SSL(cfg["host"], cfg["port"], timeout=15, context=ctx)
    else:
        srv = smtplib.SMTP(cfg["host"], cfg["port"], timeout=15)
    try:
        srv.ehlo()
        if cfg["security"] == "starttls":
            srv.starttls(context=ctx)
            srv.ehlo()
        if cfg["auth"] and cfg["user"]:
            srv.login(cfg["user"], password)
        srv.send_message(msg)
    finally:
        try:
            srv.quit()
        except Exception:
            pass


def send_test(to_addr):
    """Synchronous test used by the Settings page. Returns (ok, message) - never raises, never reveals credentials."""
    d = get_db()
    try:
        _send(_cfg(d), read_password(), to_addr, "EVLI Asset Management System - test e-mail",
              "This is a test message from the EVLI Asset Management System.\nIf you can read it, your e-mail settings work.")
        return True, "Test e-mail sent to %s." % to_addr
    except Exception as e:
        return False, "Could not send: %s" % _safe_err(e)


def _safe_err(e):
    msg = str(e) or e.__class__.__name__
    return msg.replace("\n", " ")[:250]


# ------------------------------------------------------------------ queueing
def enabled():
    return get_setting("smtp_enabled", "0") == "1"


def notify(event, subject, body, to_user=None, extra_user=None):
    """Queue a notification. Safe to call anywhere (inside or outside a transaction); never raises."""
    try:
        if not has_request_context() and not current_app:
            return
        if not enabled() or get_setting("notify_" + event, "1") != "1" or event not in EVENTS:
            return
        d = get_db()
        recips = {}
        roles = EVENTS[event][1]
        q = "SELECT id,email FROM users WHERE active=1 AND notify_email=1 AND email IS NOT NULL AND email<>'' AND role IN (%s)" % ",".join("?" * len(roles))
        for r in d.all(q, roles):
            recips[r["id"]] = r["email"]
        for uid in (to_user, extra_user):
            if uid:
                r = d.one("SELECT id,email FROM users WHERE id=? AND active=1 AND notify_email=1 AND email IS NOT NULL AND email<>''", (uid,))
                if r:
                    recips[r["id"]] = r["email"]
        org = get_setting("org_name", "")
        full = "%s\n\n--\n%s%s\nThis is an automatic message. You can turn notifications off in your profile." % (
            body, get_setting("brand_name", "EVLI Asset Management System"), (" - " + org) if org else "")
        for addr in sorted(set(recips.values())):
            d.run("INSERT INTO email_outbox(event,to_addr,subject,body,created_at) VALUES(?,?,?,?,?)",
                  (event, addr, "[EVLI] " + subject, full, now()))
        if recips:
            _wake.set()
    except Exception as e:  # notifications must never break the action that triggered them
        try:
            current_app.logger.warning("notify(%s) failed: %s", event, e)
        except Exception:
            pass


def process_queue(app, limit=50):
    """Send queued messages now. Returns (sent, failed). Used by the background thread and by tests."""
    d = DB(connect(app.config["DB_PATH"]))
    sent = failed = 0
    try:
        cfg = _cfg(d)
        if d.val("SELECT value FROM settings WHERE key='smtp_enabled'") != "1":
            return 0, 0
        pw = read_password(app, d)
        rows = d.all("SELECT * FROM email_outbox WHERE status='Queued' AND attempts<3 ORDER BY id LIMIT ?", (limit,))
        for r in rows:
            try:
                _send(cfg, pw, r["to_addr"], r["subject"], r["body"])
                d.run("UPDATE email_outbox SET status='Sent', attempts=attempts+1, sent_at=?, last_error=NULL WHERE id=?", (now(), r["id"]))
                sent += 1
            except Exception as e:
                n = r["attempts"] + 1
                d.run("UPDATE email_outbox SET attempts=?, last_error=?, status=? WHERE id=?",
                      (n, _safe_err(e), "Failed" if n >= 3 else "Queued", r["id"]))
                failed += 1
                if isinstance(e, (OSError, smtplib.SMTPServerDisconnected)):
                    break   # server unreachable (e.g. no internet): stop this round, retry later
    finally:
        d.conn.close()
    return sent, failed


def overdue_digest(app):
    """Once a day: one e-mail listing overdue maintenance (if any)."""
    d = DB(connect(app.config["DB_PATH"]))
    try:
        today = datetime.now().strftime("%Y-%m-%d")
        if d.val("SELECT value FROM settings WHERE key='last_overdue_notice'") == today:
            return 0
        rows = d.all("""SELECT m.maint_no, m.maint_type, m.maint_date, a.asset_id, a.name FROM maintenance m JOIN assets a ON a.id=m.asset_id
                        WHERE m.status IN ('Scheduled','In Progress') AND date(m.maint_date) < date('now') ORDER BY m.maint_date LIMIT 100""")
        d.run("INSERT INTO settings(key,value) VALUES('last_overdue_notice',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (today,))
        n = len(rows)
    finally:
        d.conn.close()
    if n:
        with app.app_context():
            notify("maintenance_overdue", "%d overdue maintenance item(s)" % n,
                   "\n".join("%s  %s - %s (%s) was due %s" % (r["maint_no"], r["asset_id"], r["name"], r["maint_type"], r["maint_date"]) for r in rows))
    return n


def start_mailer(app):
    def loop():
        while True:
            try:
                overdue_digest(app)
                process_queue(app)
            except Exception as e:
                app.logger.error("Mailer loop error: %s", e)
            _wake.wait(60)
            _wake.clear()
    t = threading.Thread(target=loop, name="mailer", daemon=True)
    t.start()
    return t
