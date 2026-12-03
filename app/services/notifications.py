"""Notification centre: one row per recipient, so read state and role/department visibility are exact.

Recipients are always chosen by PERMISSION (and department scope) - never by a hidden button - so a notification
can only reach someone who is allowed to act on or see the underlying record.
"""
from flask import g, has_request_context

from ..constants import ADMIN_ROLES
from ..db import get_db, now

SEVERITIES = ("info", "warn", "bad")


def _user_unrestricted(u):
    from ..security import role_dept_scoped
    if u["role"] in ADMIN_ROLES:
        return True
    if role_dept_scoped(u["role"]):
        return False
    return u["access_scope"] == "all"


def recipients(perm, department_id=None, exclude_user_id=None, db=None):
    """Active, not-suspended users who hold `perm`; when `department_id` is given, only property-wide users and members of that department."""
    from ..security import user_perms
    d = db or get_db()
    out = []
    for u in d.all("SELECT * FROM users WHERE active=1 AND suspended=0"):
        if exclude_user_id and u["id"] == exclude_user_id:
            continue
        if perm not in user_perms(u):
            continue
        if department_id and not _user_unrestricted(u) and u["department_id"] != department_id:
            continue
        out.append(u)
    return out


def notify(user_ids, kind, title, body="", link=None, severity="info", entity=None, dedupe=None, db=None):
    """Create a notification for each user id. `dedupe` makes the call idempotent per user (same key = no second row). Returns number created."""
    d = db or get_db()
    etype, eid = (entity or (None, None))
    made = 0
    for uid in set(user_ids):
        cur = d.run("INSERT OR IGNORE INTO notifications(user_id,kind,severity,title,body,link,entity_type,entity_id,dedupe_key,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (uid, kind, severity if severity in SEVERITIES else "info", title[:200], (body or "")[:1000], link, etype,
                     str(eid) if eid is not None else None, dedupe, now()))
        made += cur.rowcount if cur.rowcount > 0 else 0
    return made


def notify_perm(perm, kind, title, body="", link=None, severity="info", entity=None, dedupe=None, department_id=None, exclude_user_id=None, db=None):
    ids = [u["id"] for u in recipients(perm, department_id, exclude_user_id, db)]
    return notify(ids, kind, title, body, link, severity, entity, dedupe, db)


def unread_count(user_id=None):
    if user_id is None:
        u = getattr(g, "user", None)
        if not u:
            return 0
        user_id = u["id"]
    return get_db().val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND read_at IS NULL", (user_id,)) or 0


def mark_read(user_id, ids=None):
    d = get_db()
    if ids is None:
        d.run("UPDATE notifications SET read_at=? WHERE user_id=? AND read_at IS NULL", (now(), user_id))
    else:
        ids = [int(i) for i in ids]
        if ids:
            d.run("UPDATE notifications SET read_at=? WHERE user_id=? AND read_at IS NULL AND id IN (%s)" % ",".join("?" * len(ids)), [now(), user_id] + ids)
