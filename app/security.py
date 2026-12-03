import hmac
import secrets
import time
from functools import wraps

from flask import abort, current_app, flash, g, redirect, request, session, url_for

from .constants import ACTION_ROLE_PERM, ADMIN_ROLES, CUSTOM_PREFIX, DEPT_SCOPED_ROLES, PERMISSIONS, ROLES
from .db import get_db, get_setting

OPEN_ENDPOINTS = {"auth.login", "auth.login_mfa", "healthz", "static", "internal_shutdown", "auth.logout_get", "pwa.service_worker", "pwa.offline"}
# pages a signed-in user may still open while a required step (new password / authenticator enrolment) is pending
PENDING_OK = {"auth.change_password", "auth.logout", "auth.logout_get", "auth.mfa_setup", "auth.session_ping"}


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


def check_csrf():
    sent = request.form.get("_csrf") or request.headers.get("X-CSRF-Token") or ""
    good = session.get("csrf", "")
    if not good or not hmac.compare_digest(sent, good):
        abort(400, "Your session form expired. Please go back, refresh the page, and try again.")


def custom_roles():
    """{role key 'custom:<id>': row} for the custom roles (cached per request)."""
    if not hasattr(g, "_croles"):
        try:
            g._croles = {CUSTOM_PREFIX + str(r["id"]): r for r in get_db().all("SELECT * FROM custom_roles")}
        except Exception:
            g._croles = {}
    return g._croles


def role_perms(role):
    """Permissions of a built-in or custom role (a disabled or unknown custom role has none).

    Super Administrator is deliberately derived from the central permission registry,
    so newly registered module permissions are included automatically instead of
    relying on a manually maintained copy of the administrator permission set.
    """
    if role == "super_admin":
        from .constants import PERM_INFO
        return set(PERM_INFO) | {"manage_super"}
    if role in PERMISSIONS:
        return set(PERMISSIONS[role])
    r = custom_roles().get(role)
    return set((r["perms"] or "").split(",")) - {"", "manage_super"} if r and r["active"] else set()


def role_labels():
    out = dict(ROLES)
    for k, r in custom_roles().items():
        out[k] = r["name"] + " (custom)"
    return out


def role_dept_scoped(role):
    """Roles that always work inside the user's own department."""
    if role in DEPT_SCOPED_ROLES:
        return True
    r = custom_roles().get(role)
    return bool(r and r["dept_only"])


def user_overrides(uid):
    """{perm: 'allow'|'deny'} set on one user (never applies to administrators)."""
    try:
        return {r["perm"]: r["effect"] for r in get_db().all("SELECT perm, effect FROM user_permission_overrides WHERE user_id=?", (uid,))}
    except Exception:
        return {}


def user_perms(u=None):
    """Effective permissions: the role's, plus what an administrator allowed this user, minus what was denied. Cached per request for the signed-in user."""
    mine = u is None
    u = u if u is not None else getattr(g, "user", None)
    if not u:
        return set()
    if mine and hasattr(g, "_uperms"):
        return g._uperms
    perms = role_perms(u["role"])
    if u["role"] not in ADMIN_ROLES:
        for p, effect in user_overrides(u["id"]).items():
            if effect == "allow" and p != "manage_super":
                perms.add(p)
            elif effect == "deny":
                perms.discard(p)
    if mine:
        g._uperms = perms
    return perms


def can(perm):
    u = getattr(g, "user", None)
    return bool(u) and perm in user_perms()


GRANT_COLS = {"department": "department_id", "category": "category_id", "location": "location_id", "room": "room_id"}


def unrestricted():
    """Whether the user has property-wide inventory scope.

    Super Administrators and Administrators are property-wide. Department-bound
    built-in roles and custom roles marked department-only remain department-bound
    even if an old database row or a manually altered form leaves access_scope='all'.
    Other roles may be property-wide only when that scope is explicitly assigned.
    """
    u = getattr(g, "user", None)
    if not u:
        return False
    if u["role"] in ADMIN_ROLES:
        return True
    if role_dept_scoped(u["role"]):
        return False
    return u["access_scope"] == "all"


AUDIT_ACTIONS = ("view", "inspect")


def audit_departments():
    """Department ids that may audit (view + inspect) the equipment in EVERY room. Setting `room_audit_departments`, edited in Settings."""
    if not hasattr(g, "_auditdepts"):
        raw = get_setting("room_audit_departments", "") or ""
        g._auditdepts = {int(x) for x in raw.split(",") if x.strip().isdigit()}
    return g._auditdepts


def room_audit_access(action="view"):
    u = getattr(g, "user", None)
    return bool(u) and action in AUDIT_ACTIONS and bool(u["department_id"]) and u["department_id"] in audit_departments() and _role_allows(action)


def _role_allows(action):
    u = getattr(g, "user", None)
    return bool(u) and ACTION_ROLE_PERM.get(action) in user_perms()


def _my_grants():
    """Active grants for me or for my department: [(scope_type, scope_id, {actions})]. Cached per request."""
    if not hasattr(g, "_grants"):
        u = g.user
        rows = get_db().all("SELECT scope_type, scope_id, perms FROM access_grants WHERE active=1 AND (user_id=? OR (dept_id IS NOT NULL AND dept_id=?))",
                            (u["id"], u["department_id"] or -1))
        g._grants = [(r["scope_type"], r["scope_id"], set(r["perms"].split(","))) for r in rows]
    return g._grants


def scope_clause(alias="a", action="view"):
    """SQL fragment limiting `alias` (an assets row) to what the signed-in user may do `action` on. ('', []) when unrestricted.
    Own department = every action the ROLE allows; granted slices = only the actions listed in the grant (and the role allows)."""
    u = getattr(g, "user", None)
    if u is None:
        return "1=0", []
    if unrestricted():
        return "", []
    if action == "view" and getattr(g, "scope_action", None):
        action = g.scope_action          # e.g. 'export': a report download only contains rows the user may EXPORT, not merely view
    if not _role_allows(action):
        return "1=0", []
    parts, params = [], []
    if u["department_id"]:
        parts.append("%s.department_id=?" % alias)
        params.append(u["department_id"])
    if room_audit_access(action):
        parts.append("%s.room_id IS NOT NULL" % alias)       # authorised audit departments see every room's equipment (read + inspect only)
    by = {}
    for t, sid, perms in _my_grants():
        if action in perms:
            by.setdefault(GRANT_COLS[t], []).append(sid)
    for col, ids in by.items():
        parts.append("%s.%s IN (%s)" % (alias, col, ",".join("?" * len(ids))))
        params += ids
    return ("(" + " OR ".join(parts) + ")") if parts else "1=0", params


def add_scope(where, params, alias="a", action="view"):
    """Append the scope condition to a where-list / params-list pair (used by list queries)."""
    sql, p = scope_clause(alias, action)
    if sql:
        where.append(sql)
        params.extend(p)


def scope_sql(alias="a", action="view"):
    """' AND <scope>' (or '') plus its params, for queries that already have a WHERE."""
    sql, p = scope_clause(alias, action)
    return ((" AND " + sql) if sql else ""), p


def can_asset(a, action="view"):
    u = getattr(g, "user", None)
    if a is None or not u or not _role_allows(action):
        return False
    if unrestricted():
        return True
    keys = a.keys() if hasattr(a, "keys") else a
    if u["department_id"] and a["department_id"] == u["department_id"]:
        return True
    if room_audit_access(action) and "room_id" in keys and a["room_id"] is not None:
        return True
    for t, sid, perms in _my_grants():
        col = GRANT_COLS[t]
        if action in perms and col in keys and a[col] == sid:
            return True
    return False


def asset_visible(a):
    return can_asset(a, "view")


def note_hidden_asset(d, key):
    """The answer to the person stays a plain 404, but if `key` names a REAL asset they may not see, record an 'idor_attempt' security event."""
    try:
        r = d.one("SELECT asset_id FROM assets WHERE asset_id=? COLLATE NOCASE OR property_no=? COLLATE NOCASE", (key, key))
        if r and getattr(g, "user", None):
            log_denied("asset %s is outside this user's access" % r["asset_id"], "idor_attempt")
    except Exception as e:
        current_app.logger.warning("hidden-asset note failed: %s", e)


def log_denied(detail, kind="access_denied"):
    """Record a rejected request in the audit trail and the security-event log, on their own connections (the request itself is being aborted)."""
    try:
        from .db import audit, open_standalone
        d = open_standalone(current_app)
        try:
            with d.tx():
                audit("Access denied", "Security", request.path, detail, db=d)
        finally:
            d.conn.close()
    except Exception as e:
        current_app.logger.warning("access-denied audit failed: %s", e)
    try:
        from .services import secevents
        u = getattr(g, "user", None)
        secevents.record(kind, "low", username=u["username"] if u else None, user_id=u["id"] if u else None, detail="%s %s - %s" % (request.method, request.path, detail))
        if u:
            secevents.analyze_denied(u["username"], request.path)
    except Exception as e:
        current_app.logger.warning("access-denied event failed: %s", e)


def require_asset(a, action):
    """Abort unless the user may `action` this asset. Unseen assets answer 404 (their existence is not revealed); seen-but-forbidden 403."""
    if a is None:
        abort(404)
    if can_asset(a, action):
        return
    seen = can_asset(a, "view")
    log_denied("%s on asset %s refused" % (action, a["asset_id"] if "asset_id" in a.keys() else a["id"]), "access_denied" if seen else "idor_attempt")
    abort(403 if seen else 404)


def allowed_for_new(dept_id, category_id=None, location_id=None, room_id=None, action="add"):
    return can_asset({"department_id": dept_id, "category_id": category_id, "location_id": location_id, "room_id": room_id, "asset_id": "(new)"}, action)


def perm_required(*perms):
    """Route guard. With several permissions any ONE of them is enough (e.g. perm_required("health", "settings"))."""
    def deco(fn):
        @wraps(fn)
        def wrapper(*a, **kw):
            if not any(can(p) for p in perms):
                if getattr(g, "user", None):
                    log_denied("missing permission '%s'" % "' or '".join(perms))
                abort(403)
            return fn(*a, **kw)
        wrapper.required_perms = tuple(perms)          # introspected by the automated route-authorisation test
        return wrapper
    return deco


def mfa_required(u):
    """Administrators and designated approvers must use the authenticator-app second step (setting `mfa_enforcement`)."""
    if get_setting("mfa_enforcement", "1") != "1":
        return False
    if u["role"] in ADMIN_ROLES:
        return True
    p = user_perms(u)
    return "dispose_approve" in p or "approvals" in p


def _setting_num(key, default):
    try:
        return float(get_setting(key, default))
    except (TypeError, ValueError):
        return float(default)


def load_user():
    from .services import sessions as ses
    g.user = None
    g.session_row = None
    g.session_ended = None
    uid = session.get("uid")
    if not uid:
        return
    d = get_db()
    u = d.one("SELECT * FROM users WHERE id=? AND active=1 AND suspended=0", (uid,))
    if not u:
        ses.end(session.get("sid"))
        session.clear()
        g.session_ended = "account"
        return
    t = time.time()
    idle = max(60, int(_setting_num("session_minutes", 60) * 60))
    maxlife = _setting_num("session_max_hours", 12) * 3600
    row, why = None, None
    if session.get("sv") != u["session_version"]:
        why = "password"          # password changed / reset / account changed elsewhere -> old sessions die
    elif t - session.get("seen", 0) > idle:
        why = "idle"
    elif maxlife and t - session.get("started", session.get("seen", 0)) > maxlife:
        why = "max"
    else:
        row = ses.lookup(session.get("sid"), u["id"])
        if row is None:
            why = "revoked"
    if why:
        if why in ("idle", "max"):
            ses.end(session.get("sid"))
            try:
                from .services import secevents
                secevents.record("session_expired", "info", username=u["username"], user_id=u["id"], detail="Signed out automatically (%s)" % ("inactive" if why == "idle" else "maximum session length"))
            except Exception:
                pass
        session.clear()
        g.session_ended = why
        return
    g.user, g.session_row = u, row
    if request.endpoint == "auth.session_ping" and request.method == "GET":
        return                      # the countdown poll only reads the time left; it must never keep a session alive
    session["seen"] = t
    ses.touch(row)


def _remember_destination():
    """A scanned tag (or any link) that arrives before a forced password change / authenticator set-up is remembered, so the person is
    taken to that page afterwards instead of the dashboard. Only a path on this site is kept."""
    if request.method != "GET":
        return
    dest = request.full_path.rstrip("?")
    if dest.startswith("/") and not dest.startswith("//") and "\\" not in dest and not any(ord(c) < 32 or ord(c) == 127 for c in dest):
        session["after_setup"] = dest


def before_request():
    import secrets as _s
    ep = request.endpoint or ""
    g.csp_nonce = _s.token_urlsafe(16)           # per-request nonce: only scripts that carry it may run (no 'unsafe-inline' scripts)
    if ep in ("static", "healthz", "internal_shutdown"):
        return None
    load_user()
    if g.user is None and request.path.startswith("/api/") and ep not in OPEN_ENDPOINTS:
        abort(401)                  # machine callers get a plain 401 before anything else (a missing CSRF token is not the first problem)
    if request.method in ("POST", "PUT", "DELETE", "PATCH"):
        try:
            check_csrf()
        except Exception:
            try:
                from .services import secevents
                secevents.record("csrf_rejected", "low", username=g.user["username"] if g.user else None, detail="%s %s" % (request.method, request.path))
            except Exception:
                pass
            raise
    if ep in OPEN_ENDPOINTS:
        return None
    if g.user is None:
        if request.path.startswith("/api/"):
            abort(401)
        why = getattr(g, "session_ended", None)
        extra = {"expired": why} if why in ("idle", "max", "revoked", "password", "account") else {}
        return redirect(url_for("auth.login", next=request.full_path if request.method == "GET" else None, **extra))
    if g.user["must_change"] and ep not in PENDING_OK:
        flash("Please set a new password before continuing.", "warn")
        _remember_destination()
        return redirect(url_for("auth.change_password"))
    if ep not in PENDING_OK and not g.user["mfa_enabled"] and mfa_required(g.user):
        flash("Your role requires a second sign-in step. Set up an authenticator app to continue.", "warn")
        _remember_destination()
        return redirect(url_for("auth.mfa_setup"))
    return None


COMMON_PASSWORDS = {"password", "password1", "password123", "passw0rd", "qwerty123", "letmein123", "welcome123",
                    "admin123", "administrator", "changeme", "iloveyou1", "12345678", "123456789", "1234567890",
                    "evli2026", "picasso2026", "picasso@2026", "evli@2026"}


def password_problem(pw, username=""):
    try:
        minlen = max(8, int(get_setting("min_password_length", 10)))
    except (TypeError, ValueError):
        minlen = 10
    if len(pw) < minlen:
        return "Password must be at least %d characters." % minlen
    if pw.lower() == pw or pw.upper() == pw or not any(c.isdigit() for c in pw):
        return "Password must mix upper and lower case letters and include a number."
    if pw.lower() in COMMON_PASSWORDS or (username and len(username) >= 3 and username.lower() in pw.lower()):
        return "That password is too easy to guess. Avoid common passwords and your username."
    if get_setting("password_require_symbol", "1") == "1" and pw.isalnum():
        return "Password must also include a symbol such as # ! @ - _ ."
    if len(set(pw)) < 5 or any(pw[i] == pw[i + 1] == pw[i + 2] for i in range(len(pw) - 2)):
        return "Password is too repetitive. Avoid repeating the same character three times in a row."
    return None


def password_reused(user_id, new_pw):
    """True when `new_pw` equals the current password or one of the last N (setting `password_history_count`)."""
    from werkzeug.security import check_password_hash
    try:
        n = max(0, int(get_setting("password_history_count", 5)))
    except (TypeError, ValueError):
        n = 5
    d = get_db()
    hashes = [r[0] for r in d.all("SELECT password_hash FROM password_history WHERE user_id=? ORDER BY id DESC LIMIT ?", (user_id, max(n, 1)))]
    cur = d.val("SELECT password_hash FROM users WHERE id=?", (user_id,))
    if cur:
        hashes.append(cur)
    return n > 0 and any(check_password_hash(h, new_pw) for h in hashes)


def remember_password(user_id, password_hash):
    get_db().run("INSERT INTO password_history(user_id,password_hash,created_at) VALUES(?,?,?)", (user_id, password_hash, __import__("datetime").datetime.now().strftime("%Y-%m-%d %H:%M:%S")))


def purchase_scope():
    """(may_open, department_id). department_id None = every department (administrators and property-wide users);
    otherwise the purchase register is limited to purchases made for that department."""
    u = getattr(g, "user", None)
    if not u or not can("purchase_view"):
        return False, None
    if unrestricted():
        return True, None
    return bool(u["department_id"]), u["department_id"]


def purchase_visible(p):
    ok, dept = purchase_scope()
    return ok and (dept is None or p["department_id"] == dept)


def direct_entry_allowed():
    """False while the 'equipment only through purchases' rule is on (setting purchase_only). Then new assets can be created
    only by recording a purchase (one at a time or by bulk import)."""
    return get_setting("purchase_only", "1") != "1"
