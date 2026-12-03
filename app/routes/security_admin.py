"""Security centre: sign-in monitoring, alerts, sessions, account lock/suspend/reset, permission-change history.
Every route needs the `security` permission (Super Administrator and Administrator by default)."""
import secrets
import time

from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for
from werkzeug.security import generate_password_hash

from ..constants import ADMIN_ROLES
from ..db import audit, get_db, get_setting, now
from ..security import can, mfa_required, perm_required, remember_password
from ..services import secevents
from ..services import sessions as ses
from ..services.common import paginate, to_int

bp = Blueprint("secadmin", __name__)
PER = 40


def _hours_ago(h):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - h * 3600))


@bp.route("/admin/security")
@perm_required("security")
def dashboard():
    d = get_db()
    since = _hours_ago(24)
    n = lambda t, extra="": d.val("SELECT COUNT(*) FROM security_events WHERE event_type=? AND ts>=?" + extra, (t, since)) or 0
    idle = int(float(get_setting("session_minutes", 60)) * 60)
    active = ses.active(idle_seconds=idle)
    # accounts that must use the second step but have not enrolled yet
    pending_mfa = [u for u in d.all("SELECT * FROM users WHERE active=1 AND suspended=0 AND mfa_enabled=0") if mfa_required(u)]
    needs = d.val("SELECT COUNT(*) FROM users WHERE active=1 AND suspended=0") or 0
    kpi = dict(ok=n("login_success"), fail=n("login_failure"), locked=n("login_locked"), denied=(n("access_denied") + n("idor_attempt")),
               suspicious=n("suspicious"), sessions=len(active),
               open_alerts=d.val("SELECT COUNT(*) FROM security_events WHERE needs_review=1 AND resolved_at IS NULL") or 0,
               suspended=d.val("SELECT COUNT(*) FROM users WHERE suspended=1") or 0, pending_mfa=len(pending_mfa),
               mfa_on=d.val("SELECT COUNT(*) FROM users WHERE mfa_enabled=1 AND active=1") or 0, users=needs)
    alerts = d.all("SELECT * FROM security_events WHERE needs_review=1 AND resolved_at IS NULL ORDER BY id DESC LIMIT 50")
    # current pauses: same account+address with 8 or more failures in the last 10 minutes
    paused = d.all("SELECT username, ip, COUNT(*) AS n FROM login_attempts WHERE ok=0 AND ts>? GROUP BY lower(username), ip HAVING COUNT(*)>=8", (time.time() - 600,))
    where, params = ["1=1"], []
    f = request.args
    if f.get("type"):
        where.append("event_type=?"); params.append(f["type"])
    if f.get("user"):
        where.append("username LIKE ?"); params.append("%" + f["user"] + "%")
    if f.get("severity"):
        where.append("severity=?"); params.append(f["severity"])
    if f.get("date_from"):
        where.append("date(ts)>=?"); params.append(f["date_from"])
    if f.get("date_to"):
        where.append("date(ts)<=?"); params.append(f["date_to"])
    W = " AND ".join(where)
    total = d.val("SELECT COUNT(*) FROM security_events WHERE " + W, params)
    page, pages = paginate(total, to_int(f.get("page")) or 1, PER)
    events = d.all("SELECT * FROM security_events WHERE %s ORDER BY id DESC LIMIT %d OFFSET %d" % (W, PER, (page - 1) * PER), params)
    perm_hist = d.all("SELECT * FROM permission_changes ORDER BY id DESC LIMIT 30")
    admin_acts = d.all("SELECT ts,user,action,record,details FROM audit_log WHERE module IN ('Users','Roles','Settings','Backup','Security','System') ORDER BY id DESC LIMIT 30")
    suspended = d.all("SELECT id,username,full_name,suspended_reason,suspended_at FROM users WHERE suspended=1 ORDER BY suspended_at DESC")
    return render_template("admin/security.html", kpi=kpi, alerts=alerts, paused=paused, events=events, total=total, page=page, pages=pages, qs=request.args,
                           perm_hist=perm_hist, admin_acts=admin_acts, sessions=active, suspended=suspended, pending_mfa=pending_mfa,
                           labels=secevents.EVENT_LABELS, device_label=ses.device_label)


@bp.route("/admin/security/events/<int:eid>/resolve", methods=["POST"])
@perm_required("security")
def resolve_event(eid):
    d = get_db()
    ev = d.one("SELECT * FROM security_events WHERE id=?", (eid,))
    if not ev or not ev["needs_review"]:
        abort(404)
    note = (request.form.get("note") or "").strip()[:500]
    if len(note) < 3:
        flash("Write a short note explaining how this alert was reviewed.", "error")
        return redirect(url_for("secadmin.dashboard") + "#alerts")
    with d.tx():
        d.run("UPDATE security_events SET resolved_at=?, resolved_by=?, resolution_note=? WHERE id=? AND resolved_at IS NULL", (now(), g.user["username"], note, eid))
        audit("Security alert reviewed", "Security", "event #%d" % eid, note)
    flash("Alert marked as reviewed.", "ok")
    return redirect(url_for("secadmin.dashboard") + "#alerts")


@bp.route("/admin/sessions/<int:sid>/revoke", methods=["POST"])
@perm_required("security")
def revoke_session(sid):
    d = get_db()
    row = d.one("SELECT s.*, u.username, u.role FROM user_sessions s JOIN users u ON u.id=s.user_id WHERE s.id=?", (sid,))
    if not row:
        abort(404)
    _guard_target(row["role"])
    with d.tx():
        n = ses.revoke(sid, g.user["username"], "Revoked by administrator")
        audit("Session revoked", "Security", row["username"], "Session #%d revoked by %s" % (sid, g.user["username"]))
    if n:
        secevents.record("session_revoked", "medium", username=row["username"], user_id=row["user_id"], actor=g.user["username"], detail="Session #%d revoked by administrator" % sid)
    flash("Session revoked. That device is signed out.", "ok")
    return redirect(request.form.get("back") if (request.form.get("back") or "").startswith("/admin/") else url_for("secadmin.dashboard") + "#sessions")


def _guard_target(role):
    """Only a Super Administrator may act on a Super Administrator account."""
    if role == "super_admin" and not can("manage_super"):
        abort(403)


def _target(uid):
    u = get_db().one("SELECT * FROM users WHERE id=?", (uid,))
    if not u:
        abort(404)
    _guard_target(u["role"])
    return u


@bp.route("/admin/users/<int:uid>/security")
@perm_required("security")
def user_security(uid):
    d = get_db()
    u = _target(uid)
    hist = d.all("SELECT * FROM security_events WHERE user_id=? OR username=? COLLATE NOCASE ORDER BY id DESC LIMIT 60", (uid, u["username"]))
    perms = d.all("SELECT * FROM permission_changes WHERE target_name=? COLLATE NOCASE ORDER BY id DESC LIMIT 40", (u["username"],))
    idle = int(float(get_setting("session_minutes", 60)) * 60)
    locked = d.val("SELECT COUNT(*) FROM login_attempts WHERE ok=0 AND ts>? AND username=? COLLATE NOCASE", (time.time() - 600, u["username"])) or 0
    return render_template("admin/user_security.html", u=u, hist=hist, perms=perms, sessions=ses.active(uid, idle), labels=secevents.EVENT_LABELS,
                           locked=locked, required=mfa_required(u), device_label=ses.device_label)


def _others_admins(d, uid):
    return d.val("SELECT COUNT(*) FROM users WHERE role IN ('admin','super_admin') AND active=1 AND suspended=0 AND id<>?", (uid,))


@bp.route("/admin/users/<int:uid>/suspend", methods=["POST"])
@perm_required("security")
def suspend(uid):
    d = get_db()
    u = _target(uid)
    reason = (request.form.get("reason") or "").strip()[:300]
    if uid == g.user["id"]:
        flash("You cannot suspend your own account.", "error")
    elif len(reason) < 3:
        flash("Give a reason for the suspension.", "error")
    elif u["role"] in ADMIN_ROLES and not _others_admins(d, uid):
        flash("At least one active administrator must remain.", "error")
    else:
        with d.tx():
            d.run("UPDATE users SET suspended=1, suspended_reason=?, suspended_at=?, session_version=session_version+1 WHERE id=?", (reason, now(), uid))
            ses.revoke_user(uid, g.user["username"], "Account suspended")
            audit("User suspended", "Users", u["username"], "Suspended by %s: %s" % (g.user["username"], reason))
        secevents.record("user_suspended", "medium", username=u["username"], user_id=uid, actor=g.user["username"], detail=reason)
        flash("%s is suspended and signed out everywhere." % u["username"], "ok")
    return redirect(url_for("secadmin.user_security", uid=uid))


@bp.route("/admin/users/<int:uid>/reactivate", methods=["POST"])
@perm_required("security")
def reactivate(uid):
    d = get_db()
    u = _target(uid)
    with d.tx():
        d.run("UPDATE users SET suspended=0, suspended_reason=NULL, suspended_at=NULL WHERE id=?", (uid,))
        d.run("DELETE FROM login_attempts WHERE username=? COLLATE NOCASE", (u["username"],))
        audit("User reactivated", "Users", u["username"], "Suspension lifted by %s" % g.user["username"])
    secevents.record("user_reactivated", "low", username=u["username"], user_id=uid, actor=g.user["username"], detail="Suspension lifted")
    flash("%s can sign in again." % u["username"], "ok")
    return redirect(url_for("secadmin.user_security", uid=uid))


@bp.route("/admin/users/<int:uid>/reset-password", methods=["POST"])
@perm_required("security")
def reset_password(uid):
    d = get_db()
    u = _target(uid)
    temp = secrets.token_urlsafe(9) + "aA1#"
    with d.tx():
        remember_password(uid, u["password_hash"])
        d.run("UPDATE users SET password_hash=?, must_change=1, password_changed_at=?, session_version=session_version+1 WHERE id=?", (generate_password_hash(temp), now(), uid))
        d.run("DELETE FROM login_attempts WHERE username=? COLLATE NOCASE", (u["username"],))
        ses.revoke_user(uid, g.user["username"], "Password reset by administrator")
        audit("Password reset by administrator", "Users", u["username"], "Temporary password issued by %s; user must change it at next sign-in" % g.user["username"])
    secevents.record("password_reset", "medium", username=u["username"], user_id=uid, actor=g.user["username"], detail="Temporary password issued")
    flash("Temporary password for %s: %s - give it to them in person. It is shown only now and must be changed at first sign-in." % (u["username"], temp), "ok")
    return redirect(url_for("secadmin.user_security", uid=uid))


@bp.route("/admin/users/<int:uid>/reset-mfa", methods=["POST"])
@perm_required("security")
def reset_mfa(uid):
    d = get_db()
    u = _target(uid)
    if not u["mfa_enabled"]:
        flash("That account has no authenticator set up.", "warn")
    else:
        with d.tx():
            d.run("UPDATE users SET mfa_enabled=0, mfa_secret=NULL, mfa_recovery=NULL, mfa_last_step=0, session_version=session_version+1 WHERE id=?", (uid,))
            ses.revoke_user(uid, g.user["username"], "Authenticator reset")
            audit("Authenticator reset", "Users", u["username"], "Second sign-in step reset by %s (user must enrol again)" % g.user["username"])
        secevents.record("mfa_reset", "high", username=u["username"], user_id=uid, actor=g.user["username"], needs_review=True,
                         detail="Authenticator reset by administrator; the user must enrol a new device")
        flash("Authenticator reset. %s will be asked to set up a new device at next sign-in." % u["username"], "ok")
    return redirect(url_for("secadmin.user_security", uid=uid))


@bp.route("/admin/users/<int:uid>/revoke-sessions", methods=["POST"])
@perm_required("security")
def revoke_user_sessions(uid):
    d = get_db()
    u = _target(uid)
    with d.tx():
        n = ses.revoke_user(uid, g.user["username"], "Revoked by administrator")
        audit("Sessions revoked", "Security", u["username"], "%d session(s) revoked by %s" % (n, g.user["username"]))
    secevents.record("session_revoked", "medium", username=u["username"], user_id=uid, actor=g.user["username"], detail="%d session(s) revoked by administrator" % n)
    flash("%d session(s) revoked." % n, "ok")
    return redirect(url_for("secadmin.user_security", uid=uid))


@bp.route("/admin/users/<int:uid>/clear-lockout", methods=["POST"])
@perm_required("security")
def clear_lockout(uid):
    d = get_db()
    u = _target(uid)
    with d.tx():
        d.run("DELETE FROM login_attempts WHERE username=? COLLATE NOCASE AND ok=0", (u["username"],))
        audit("Lockout cleared", "Security", u["username"], "Failed-attempt counter cleared by %s" % g.user["username"])
    flash("Sign-in pause cleared for %s." % u["username"], "ok")
    return redirect(url_for("secadmin.user_security", uid=uid))


# ------------------------------------------------------------------ security & operations settings
SETTING_FIELDS = (  # (key, label, kind, lo, hi, help)
    ("mfa_enforcement", "Require the second sign-in step for administrators and approvers", "bool", None, None, "Strongly recommended. Turning it off is recorded as a high-severity security event."),
    ("session_max_hours", "Longest a session may last, whatever the activity (hours)", "int", 1, 72, "People must sign in again after this, even if they stay active. (Idle sign-out minutes are in Settings.)"),
    ("password_require_symbol", "New passwords must include a symbol", "bool", None, None, "Existing passwords keep working until they are changed."),
    ("password_history_count", "Passwords remembered (cannot be reused)", "int", 0, 24, "0 turns reuse checking off."),
    ("password_max_age_days", "Passwords expire after (days)", "int", 0, 730, "0 = never expire. When one expires, the person must choose a new one at next sign-in."),
    ("approval_cross_dept_transfer", "Transfers to another department need a second person's approval", "bool", None, None, "Two-person rule: the requester can never approve their own request."),
    ("approval_asset_archive", "Archiving an asset needs a second person's approval", "bool", None, None, ""),
    ("backup_interval_hours", "Automatic backup every (hours)", "int", 1, 168, "The monitor makes a verified full backup this often."),
    ("backup_overdue_hours", "Warn administrators when the last good backup is older than (hours)", "int", 2, 720, ""),
    ("backup_keep_premigration", "Safety copies kept from before upgrades and restores", "int", 1, 50, "The newest N are kept; older ones are removed automatically."),
    ("backup_restore_test_days", "Test-restore the newest backup every (days)", "int", 1, 90, "Restores into a separate copy and checks it; your live data is never touched."),
    ("dq_photo_min_cost", "Data quality: a photo is expected for assets costing at least", "int", 0, 100000000, "0 turns the photo check off (unless categories are chosen below)."),
)
RISKY_OFF = {"mfa_enforcement", "approval_cross_dept_transfer", "approval_asset_archive"}


@bp.route("/admin/security/settings", methods=["GET", "POST"])
@perm_required("security")
def settings():
    from ..db import set_setting
    d = get_db()
    depts = d.all("SELECT id,name FROM departments WHERE active=1 ORDER BY name")
    cats = d.all("SELECT id,name FROM categories WHERE active=1 ORDER BY name") if d.val("SELECT 1 FROM sqlite_master WHERE name='categories'") else []
    if request.method == "POST":
        f = request.form
        try:
            new = {}
            for key, label, kind, lo, hi, _h in SETTING_FIELDS:
                if kind == "bool":
                    new[key] = "1" if f.get(key) == "1" else "0"
                else:
                    v = to_int(f.get(key))
                    if v is None or not lo <= v <= hi:
                        raise ValueError("%s must be a number from %d to %d." % (label, lo, hi))
                    new[key] = str(v)
            valid_d = {str(x["id"]) for x in depts}
            new["room_audit_departments"] = ",".join(sorted((x for x in f.getlist("room_audit_departments") if x in valid_d), key=int))
            valid_c = {str(x["id"]) for x in cats}
            new["dq_photo_categories"] = ",".join(sorted((x for x in f.getlist("dq_photo_categories") if x in valid_c), key=int))
            if int(new["backup_overdue_hours"]) < int(new["backup_interval_hours"]):
                raise ValueError("The overdue warning must be longer than the backup interval.")
            changes, risky = [], []
            with d.tx():
                for k, v in new.items():
                    old = get_setting(k, "")
                    if old != v:
                        set_setting(k, v)
                        changes.append("%s: %s -> %s" % (k, old or "(blank)", v or "(blank)"))
                        if k in RISKY_OFF and v == "0":
                            risky.append(k)
                if changes:
                    audit("Security settings changed", "Settings", "security", "; ".join(changes)[:900])
            if changes:
                secevents.record("settings_changed", "high" if risky else "medium", username=g.user["username"], user_id=g.user["id"], actor=g.user["username"],
                                 detail=("PROTECTION TURNED OFF (%s). " % ", ".join(risky) if risky else "") + "; ".join(changes)[:400], needs_review=bool(risky))
                flash("Saved. %d setting(s) changed." % len(changes), "ok")
            else:
                flash("Nothing changed.", "ok")
            return redirect(url_for("secadmin.settings"))
        except ValueError as e:
            flash(str(e), "error")
    cur = {k: get_setting(k, "") for k, *_ in SETTING_FIELDS}
    sel_d = {x for x in (get_setting("room_audit_departments", "") or "").split(",") if x}
    sel_c = {x for x in (get_setting("dq_photo_categories", "") or "").split(",") if x}
    return render_template("admin/security_settings.html", fields=SETTING_FIELDS, cur=cur, depts=depts, cats=cats, sel_d=sel_d, sel_c=sel_c)
