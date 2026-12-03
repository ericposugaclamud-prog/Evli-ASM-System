"""Server-side session registry. The browser cookie carries only a random token; the database stores its SHA-256 hash, so a stolen
database cannot be used to take over a session, and an administrator (or the user) can revoke any session instantly."""
import hashlib
import re
import secrets
import time

from flask import request

from ..db import get_db, now

TOUCH_EVERY = 30            # seconds: last-seen is written at most this often (keeps reads cheap)


def _h(token):
    return hashlib.sha256(token.encode()).hexdigest()


def device_label(ua):
    ua = ua or ""
    os_ = next((n for k, n in (("Windows", "Windows"), ("Android", "Android"), ("iPhone", "iPhone"), ("iPad", "iPad"), ("Mac OS", "macOS"), ("Linux", "Linux")) if k in ua), "Unknown device")
    br = next((n for k, n in (("Edg/", "Edge"), ("OPR/", "Opera"), ("Chrome/", "Chrome"), ("Firefox/", "Firefox"), ("Safari/", "Safari")) if k in ua), "browser")
    return "%s - %s" % (br, os_)


def create(user_id, mfa_verified=False, db=None):
    d = db or get_db()
    token = secrets.token_urlsafe(32)
    ua = (request.headers.get("User-Agent") or "")[:200]
    d.run("INSERT INTO user_sessions(token_hash,user_id,created_at,last_seen,last_seen_ts,ip,user_agent,mfa_verified) VALUES(?,?,?,?,?,?,?,?)",
          (_h(token), user_id, now(), now(), time.time(), request.remote_addr or "", ua, 1 if mfa_verified else 0))
    return token


def lookup(token, user_id):
    """The live (not revoked, not ended) session row for this cookie token, or None."""
    if not token:
        return None
    return get_db().one("SELECT * FROM user_sessions WHERE token_hash=? AND user_id=? AND revoked_at IS NULL AND ended_at IS NULL", (_h(token), user_id))


def touch(row):
    if time.time() - row["last_seen_ts"] >= TOUCH_EVERY:
        get_db().run("UPDATE user_sessions SET last_seen=?, last_seen_ts=?, ip=? WHERE id=?", (now(), time.time(), request.remote_addr or row["ip"], row["id"]))


def end(token):
    if token:
        get_db().run("UPDATE user_sessions SET ended_at=? WHERE token_hash=? AND ended_at IS NULL", (now(), _h(token)))


def revoke(session_id, by, reason="Revoked"):
    cur = get_db().run("UPDATE user_sessions SET revoked_at=?, revoked_by=?, revoke_reason=? WHERE id=? AND revoked_at IS NULL AND ended_at IS NULL",
                       (now(), by, reason, session_id))
    return cur.rowcount


def revoke_user(user_id, by, reason, except_token=None):
    keep = _h(except_token) if except_token else ""
    cur = get_db().run("UPDATE user_sessions SET revoked_at=?, revoked_by=?, revoke_reason=? WHERE user_id=? AND revoked_at IS NULL AND ended_at IS NULL AND token_hash<>?",
                       (now(), by, reason, user_id, keep))
    return cur.rowcount


def active(user_id=None, idle_seconds=3600):
    """Sessions that are not revoked/ended and were seen within the idle limit (the app signs out idle sessions on its own)."""
    q = ("SELECT s.*, u.username, u.full_name, u.role FROM user_sessions s JOIN users u ON u.id=s.user_id "
         "WHERE s.revoked_at IS NULL AND s.ended_at IS NULL AND s.last_seen_ts>?")
    a = [time.time() - idle_seconds]
    if user_id:
        q += " AND s.user_id=?"; a.append(user_id)
    return get_db().all(q + " ORDER BY s.last_seen_ts DESC", a)


def purge_old(days=90):
    """Housekeeping: forget the registry rows of sessions that ended a long time ago (security events keep the history)."""
    cutoff = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - days * 86400))
    get_db().run("DELETE FROM user_sessions WHERE COALESCE(ended_at, revoked_at, last_seen) < ?", (cutoff,))
