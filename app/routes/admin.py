import csv
import io
import os
import re
import secrets
import sqlite3
import tempfile
import time

from flask import (Blueprint, Response, abort, current_app, flash, g, redirect, render_template, request, send_file,
                   session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

from ..services import theme as th
from ..constants import (ACTIONS, ACTION_LABELS, ADMIN_ROLES, ASSIGNABLE_PERMS, CUSTOM_PREFIX, DEPT_SCOPED_ROLES, PERM_INFO, PERMISSIONS, ROLES, UI_FONTS)
from ..db import (audit, format_asset_id, get_db, get_setting, loc_label, now, set_setting, verify_audit_chain)
from ..netutil import lan_ips
from ..security import can, password_problem, password_reused, perm_required, remember_password
from ..services import backup as bk
from ..services import branding
from ..security import custom_roles, role_dept_scoped, role_labels, role_perms, user_overrides, user_perms
from ..services import mail, secevents
from ..services import sessions as ses
from ..services import reset as rst
from ..services import tags as tg
from ..services.common import masters as _m,  clean, paginate, to_int

bp = Blueprint("admin", __name__)


# ------------------------------------------------------------------ users
USER_GRANT_NOTE = "Set on the user form"      # grants written from the user form carry this note, so the form can replace them


def _ids(d, table, values):
    """Valid ids from a multi-select (unknown / repeated values dropped, order kept)."""
    out = []
    for v in values:
        i = to_int(v)
        if i and i not in out and d.val("SELECT 1 FROM %s WHERE id=?" % table, (i,)):
            out.append(i)
    return out


def _sync_overrides(d, uid, username, role, f):
    """Per-user permission overrides from the user form (radio per permission: role default / allow / deny). Returns True when changed."""
    if f.get("ov_form") != "1":
        return False
    wanted = {} if role in ADMIN_ROLES else {p: f.get("ov_" + p) for p in ASSIGNABLE_PERMS if f.get("ov_" + p) in ("allow", "deny")}
    old = user_overrides(uid)
    if wanted == old:
        return False
    if uid == g.user["id"] and g.user["role"] not in ADMIN_ROLES:
        raise ValueError("You cannot change your own permissions.")
    if g.user["role"] not in ADMIN_ROLES:
        over = [p for p, e in wanted.items() if e == "allow" and p not in user_perms() and old.get(p) != "allow"]
        if over:
            raise ValueError("You can only allow permissions you have yourself: %s." % ", ".join(PERM_INFO[p][1] for p in over))
    d.run("DELETE FROM user_permission_overrides WHERE user_id=?", (uid,))
    for p, e in wanted.items():
        d.run("INSERT INTO user_permission_overrides(user_id,perm,effect,created_by,created_at) VALUES(?,?,?,?,?)", (uid, p, e, g.user["username"], now()))
    audit("User permissions changed", "Users", username, "Allowed: %s; denied: %s" % (
        ", ".join(sorted(p for p, e in wanted.items() if e == "allow")) or "none", ", ".join(sorted(p for p, e in wanted.items() if e == "deny")) or "none"))
    return True


def _sync_user_access(d, uid, username, deps, locs):
    """Make the user's form-managed grants equal the selected departments and locations. Returns True when something changed."""
    old = {(r["scope_type"], r["scope_id"]) for r in d.all("SELECT scope_type, scope_id FROM access_grants WHERE user_id=? AND active=1 AND note=?", (uid, USER_GRANT_NOTE))}
    new = {("department", i) for i in deps} | {("location", i) for i in locs}
    if old == new:
        return False
    d.run("UPDATE access_grants SET active=0 WHERE user_id=? AND active=1 AND note=?", (uid, USER_GRANT_NOTE))
    for st, sid in sorted(new):
        d.run("INSERT INTO access_grants(user_id,dept_id,scope_type,scope_id,perms,note,created_by,created_at) VALUES(?,?,?,?,?,?,?,?)",
              (uid, None, st, sid, ",".join(ACTIONS), USER_GRANT_NOTE, g.user["username"], now()))
    audit("User access changed", "Users", username, "Selected departments: %s; locations: %s%s" % (
        sorted(i for t, i in new if t == "department") or "none", sorted(i for t, i in new if t == "location") or "none",
        " (nothing selected = all departments and locations)" if not new else ""))
    return True

@bp.route("/admin/users")
@perm_required("users")
def users():
    return render_template("admin/users.html", rows=get_db().all(
        "SELECT u.*, d.name AS dept FROM users u LEFT JOIN departments d ON d.id=u.department_id ORDER BY u.active DESC, u.username"))


def _last_admin(d, uid):
    return d.val("SELECT COUNT(*) FROM users WHERE role IN ('admin','super_admin') AND active=1 AND id<>?", (uid,)) == 0


def _may_manage_role(d, role):
    """Only a Super Administrator may create or modify Super Administrator accounts
    (an Administrator may do so only while no active Super Administrator exists, e.g. right after upgrading)."""
    if role != "super_admin" or can("manage_super"):
        return True
    return d.val("SELECT COUNT(*) FROM users WHERE role='super_admin' AND active=1") == 0


@bp.route("/admin/users/new", methods=["GET", "POST"])
@bp.route("/admin/users/<int:uid>", methods=["GET", "POST"])
@perm_required("users")
def user_form(uid=None):
    d = get_db()
    u = d.one("SELECT * FROM users WHERE id=?", (uid,)) if uid else None
    if uid and not u:
        abort(404)
    if request.method == "POST":
        f = request.form
        try:
            username = (f.get("username") or "").strip()
            full = clean(f.get("full_name"), 200)
            role = f.get("role")
            active = 1 if f.get("active", "1") == "1" else 0
            pw = f.get("password") or ""
            email = (f.get("email") or "").strip()[:200]
            dept = to_int(f.get("department_id"))
            if not re.fullmatch(r"[A-Za-z0-9._-]{3,40}", username):
                raise ValueError("Username must be 3-40 letters, numbers, dots, dashes or underscores.")
            if not full:
                raise ValueError("Full name is required.")
            if role not in role_labels():
                raise ValueError("Choose a role.")
            if u and uid == g.user["id"] and g.user["role"] not in ADMIN_ROLES and role != u["role"]:
                raise ValueError("You cannot change your own role.")
            if g.user["role"] not in ADMIN_ROLES and (not u or u["role"] != role) and not role_perms(role) <= user_perms():
                raise ValueError("You can only assign roles that have no more permissions than your own.")
            if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
                raise ValueError("Enter a valid e-mail address, or leave it empty.")
            if dept and not d.val("SELECT 1 FROM departments WHERE id=?", (dept,)):
                raise ValueError("Unknown department.")
            if not dept:
                raise ValueError("Every user must be assigned to a department.")
            new_form = f.get("access_form") == "1"
            sel_d, sel_l = _ids(d, "departments", f.getlist("access_departments")), _ids(d, "locations", f.getlist("access_locations"))
            managed = new_form or role in ADMIN_ROLES or role_dept_scoped(role)          # False = legacy post: leave the selections alone
            if role in ADMIN_ROLES:
                scope, sel_d, sel_l = "all", [], []                 # administrators always have access to everything
            elif role_dept_scoped(role):
                scope, sel_d, sel_l = "department", [], []          # purchasing officers and department administrators work inside their assigned department
            elif new_form:
                had = bool(uid and d.val("SELECT 1 FROM access_grants WHERE user_id=? AND active=1 AND note=?", (uid, USER_GRANT_NOTE)))
                keep = bool(u and f.get("access_keep") == "1" and u["access_scope"] == "department" and not had)
                scope = "department" if (sel_d or sel_l or keep) else "all"      # nothing selected = all departments and locations
            else:
                scope = f.get("access_scope") if f.get("access_scope") in ("all", "department") else "department"
            if not _may_manage_role(d, role) or (u and u["role"] == "super_admin" and not can("manage_super")):
                raise ValueError("Only a Super Administrator can create or change Super Administrator accounts.")
            if d.val("SELECT 1 FROM users WHERE username=? COLLATE NOCASE AND id<>?", (username, uid or 0)):
                raise ValueError("That username is already taken.")
            if pw and password_problem(pw, username):
                raise ValueError(password_problem(pw, username))
            if pw and u and password_reused(u["id"], pw):
                raise ValueError("That password was used recently by this account. Choose a new one.")
            if u:
                if u["id"] == g.user["id"] and (not active or role not in ADMIN_ROLES):
                    raise ValueError("You cannot deactivate or demote your own account.")
                if u["role"] in ADMIN_ROLES and (role not in ADMIN_ROLES or not active) and _last_admin(d, u["id"]):
                    raise ValueError("At least one active administrator is required.")
                bump = bool(pw) or role != u["role"] or (not active and u["active"]) or u["department_id"] != dept or u["access_scope"] != scope
                with d.tx():
                    d.run("UPDATE users SET username=?, full_name=?, position=?, role=?, active=?, email=?, department_id=?, notify_email=?, access_scope=? WHERE id=?",
                          (username, full, clean(f.get("position"), 200), role, active, email or None, dept, 1 if f.get("notify_email") else 0, scope, uid))
                    if managed and _sync_user_access(d, uid, username, sel_d, sel_l):
                        bump = True
                    if _sync_overrides(d, uid, username, role, f):
                        bump = True
                    if u["department_id"] != dept or u["access_scope"] != scope or u["role"] != role:
                        audit("User access changed", "Users", username, "department #%s -> #%s; scope %s -> %s; role %s -> %s" % (
                            u["department_id"], dept, u["access_scope"], scope, u["role"], role))
                    if pw:
                        remember_password(uid, u["password_hash"])
                        d.run("UPDATE users SET password_hash=?, must_change=1, password_changed_at=? WHERE id=?", (generate_password_hash(pw), now(), uid))
                        ses.revoke_user(uid, g.user["username"], "Password reset by administrator")
                        audit("Password reset by administrator", "Users", username, "Temporary password set; user must change it at next sign-in")
                    if u["active"] and not active:
                        d.run("UPDATE users SET deactivated_at=? WHERE id=?", (now(), uid))
                        ses.revoke_user(uid, g.user["username"], "Account deactivated")
                        audit("User deactivated", "Users", username, "Account deactivated by %s" % g.user["username"])
                    elif not u["active"] and active:
                        d.run("UPDATE users SET deactivated_at=NULL WHERE id=?", (uid,))
                        audit("User reactivated", "Users", username, "Account reactivated by %s" % g.user["username"])
                    if bump:   # existing sessions of that account stop working immediately
                        d.run("UPDATE users SET session_version=session_version+1 WHERE id=?", (uid,))
                    audit("User updated", "Users", username, "role=%s active=%s%s" % (role, active, "; password reset" if pw else ""))
                if u["role"] != role and (role in ADMIN_ROLES or u["role"] in ADMIN_ROLES):
                    secevents.record("role_change", "high", username=username, actor=g.user["username"], needs_review=True,
                                     detail="Role %s -> %s (administrator-level change)" % (u["role"], role))
                elif u["role"] != role:
                    secevents.record("role_change", "low", username=username, actor=g.user["username"], detail="Role %s -> %s" % (u["role"], role))
                if pw:
                    secevents.record("password_reset", "medium", username=username, actor=g.user["username"], detail="Password set by an administrator")
                mail.notify("user_activity", "User account changed", "Account '%s' was updated by %s (role: %s, active: %s%s)." % (
                    username, g.user["username"], role_labels()[role], "yes" if active else "no", ", password reset" if pw else ""))
                flash("User saved.", "ok")
            else:
                if not pw:
                    raise ValueError("A starting password is required.")
                with d.tx():
                    new_id = d.run("INSERT INTO users(username,full_name,position,password_hash,role,active,must_change,created_at,email,department_id,notify_email,password_changed_at,access_scope) VALUES(?,?,?,?,?,?,1,?,?,?,?,?,?)",
                          (username, full, clean(f.get("position"), 200), generate_password_hash(pw), role, active, now(), email or None, dept,
                           1 if f.get("notify_email", "1") else 0, now(), scope)).lastrowid
                    if managed:
                        _sync_user_access(d, new_id, username, sel_d, sel_l)
                    _sync_overrides(d, new_id, username, role, f)
                    audit("User created", "Users", username, "role=" + role)
                secevents.record("user_created", "low", username=username, actor=g.user["username"], detail="Role %s" % role)
                mail.notify("user_activity", "User account created", "Account '%s' (%s) was created by %s." % (username, role_labels()[role], g.user["username"]))
                flash("User created. They will be asked to change the password at first sign-in.", "ok")
            return redirect(url_for("admin.users"))
        except ValueError as e:
            flash(str(e), "error")
            u = dict(u or {}) | f.to_dict()
    mine = d.all("SELECT scope_type, scope_id FROM access_grants WHERE user_id=? AND active=1 AND note=?", (uid or 0, USER_GRANT_NOTE))
    if request.method == "POST":
        sel = {"department": [to_int(x) for x in request.form.getlist("access_departments")], "location": [to_int(x) for x in request.form.getlist("access_locations")]}
    else:
        sel = {t: [r["scope_id"] for r in mine if r["scope_type"] == t] for t in ("department", "location")}
    cur_ov = {p: request.form.get("ov_" + p) for p in ASSIGNABLE_PERMS} if request.method == "POST" else (user_overrides(uid) if uid else {})
    perm_rows = [dict(perm=p, group=PERM_INFO[p][0], label=PERM_INFO[p][1], desc=PERM_INFO[p][2], ov=cur_ov.get(p) or "") for p in ASSIGNABLE_PERMS]
    return render_template("admin/user_form.html", u=u, new=uid is None, perm_rows=perm_rows, role_map={k: sorted(role_perms(k)) for k in role_labels()},
                           admin_roles=list(ADMIN_ROLES), can_override=True, depts=d.all("SELECT id,name FROM departments WHERE active=1 ORDER BY name"),
                           locs=d.all("SELECT id,label FROM locations WHERE active=1 ORDER BY label"), sel=sel, had_selection=bool(mine))


# ------------------------------------------------------------------ master data
MASTERS = {
    "categories": dict(title="Categories", table="categories", fields=[("name", "Name")]),
    "departments": dict(title="Departments", table="departments", fields=[("name", "Name")]),
    "locations": dict(title="Locations", table="locations", fields=[("site", "Property / site"), ("building", "Building"), ("floor", "Floor"), ("room", "Room / office")]),
    "room_types": dict(title="Room types", table="room_types", fields=[("name", "Name")]),
    "room_statuses": dict(title="Room statuses", table="room_statuses", fields=[("name", "Name")]),
    "transfer_reasons": dict(title="Transfer reasons", table="transfer_reasons", fields=[("name", "Name")]),
    "employees": dict(title="Employees / accountable persons", table="employees", fields=[("employee_no", "Employee ID"), ("full_name", "Full name"), ("position", "Position")]),
}


@bp.route("/admin/masters")
@bp.route("/admin/masters/<kind>")
@perm_required("masters")
def masters(kind="categories"):
    if kind not in MASTERS:
        abort(404)
    d = get_db()
    spec = MASTERS[kind]
    if kind == "employees":
        rows = d.all("SELECT e.*, d.name AS department, (SELECT COUNT(*) FROM assets a WHERE a.employee_id=e.id) AS used FROM employees e LEFT JOIN departments d ON d.id=e.department_id ORDER BY e.active DESC, e.full_name")
    elif kind == "locations":
        rows = d.all("SELECT *, (SELECT COUNT(*) FROM assets a WHERE a.location_id=locations.id) AS used FROM locations ORDER BY active DESC, label")
    else:
        col = "category_id" if kind == "categories" else "department_id"
        rows = d.all("SELECT *, (SELECT COUNT(*) FROM assets a WHERE a.%s=%s.id) AS used FROM %s ORDER BY active DESC, name" % (col, spec["table"], spec["table"]))
    edit = d.one("SELECT * FROM %s WHERE id=?" % spec["table"], (to_int(request.args.get("edit")),)) if request.args.get("edit") else None
    return render_template("admin/masters.html", kind=kind, spec=spec, rows=rows, masters=MASTERS, edit=edit,
                           departments=d.all("SELECT * FROM departments WHERE active=1 ORDER BY name"))


@bp.route("/admin/masters/<kind>/save", methods=["POST"])
@perm_required("masters")
def masters_save(kind):
    if kind not in MASTERS:
        abort(404)
    d = get_db()
    spec = MASTERS[kind]
    f = request.form
    rid = to_int(f.get("id"))
    vals = {k: clean(f.get(k), 200) for k, _l in spec["fields"]}
    try:
        first = spec["fields"][0][0] if kind != "employees" else "full_name"
        if kind == "locations":
            if not vals["site"]:
                raise ValueError("Property / site is required.")
            vals["label"] = loc_label(vals["site"], vals["building"] or "", vals["floor"] or "", vals["room"] or "")
        elif not vals.get(first):
            raise ValueError("Name is required.")
        if kind == "employees":
            vals["department_id"] = to_int(f.get("department_id"))
        with d.tx():
            if rid:
                d.run("UPDATE %s SET %s WHERE id=?" % (spec["table"], ",".join("%s=?" % k for k in vals)), list(vals.values()) + [rid])
                if kind == "locations":
                    pass
            else:
                d.run("INSERT INTO %s(%s) VALUES(%s)" % (spec["table"], ",".join(vals), ",".join("?" * len(vals))), list(vals.values()))
            audit("Master data saved", "Settings", spec["title"], str({k: v for k, v in vals.items()}))
        flash("Saved.", "ok")
    except sqlite3.IntegrityError:
        flash("That entry already exists.", "error")
    except ValueError as e:
        flash(str(e), "error")
    return redirect(url_for("admin.masters", kind=kind))


@bp.route("/admin/masters/<kind>/<int:rid>/toggle", methods=["POST"])
@perm_required("masters")
def masters_toggle(kind, rid):
    if kind not in MASTERS:
        abort(404)
    d = get_db()
    t = MASTERS[kind]["table"]
    with d.tx():
        d.run("UPDATE %s SET active=1-active WHERE id=?" % t, (rid,))
        audit("Master data toggled", "Settings", "%s #%d" % (kind, rid), "")
    return redirect(url_for("admin.masters", kind=kind))


@bp.route("/admin/masters/<kind>/<int:rid>/delete", methods=["POST"])
@perm_required("masters")
def masters_delete(kind, rid):
    if kind not in MASTERS:
        abort(404)
    d = get_db()
    t = MASTERS[kind]["table"]
    try:
        with d.tx():
            d.run("DELETE FROM %s WHERE id=?" % t, (rid,))
            audit("Master data deleted", "Settings", "%s #%d" % (kind, rid), "Unused entry removed")
        flash("Entry deleted.", "ok")
    except sqlite3.IntegrityError:
        flash("This entry is used by existing records, so it can't be deleted. Deactivate it instead to hide it from new records.", "error")
    return redirect(url_for("admin.masters", kind=kind))


# ------------------------------------------------------------------ settings
@bp.route("/admin/settings", methods=["GET", "POST"])
@perm_required("settings")
def settings():
    d = get_db()
    if request.method == "POST":
        f = request.form
        try:
            fmt = (f.get("id_format") or "").strip()
            prefix = (f.get("id_prefix") or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9]{1,10}", prefix):
                raise ValueError("ID prefix must be 1-10 letters or numbers.")
            try:
                a, b = format_asset_id(fmt, prefix, 2026, 1), format_asset_id(fmt, prefix, 2026, 2)
            except Exception:
                raise ValueError("ID format is invalid. Use {prefix}, {year} and {seq:06d}, e.g. {prefix}-{year}-{seq:06d}.")
            if a == b:
                raise ValueError("ID format must include {seq} so every ID is unique.")
            if not all(re.fullmatch(r"[A-Za-z0-9._-]{3,40}", x) for x in (a, b, format_asset_id(fmt, prefix, 2026, 999999))):
                raise ValueError("ID format may only produce letters, numbers, dots, dashes and underscores (3-40 characters), e.g. EVLI-2026-000001.")
            base = (f.get("base_url") or "").strip().rstrip("/")
            if base and not re.fullmatch(r"https?://[A-Za-z0-9._-]+(:\d{2,5})?", base):
                raise ValueError("QR base address must look like http://192.168.1.50:8080")
            nums = {}
            for k, lo, hi in (("inspection_interval_days", 1, 3650), ("maintenance_reminder_days", 1, 365), ("backup_keep", 1, 365), ("session_minutes", 5, 1440)):
                v = to_int(f.get(k))
                if v is None or not lo <= v <= hi:
                    raise ValueError("%s must be between %d and %d." % (k.replace("_", " ").capitalize(), lo, hi))
                nums[k] = v
            with d.tx():
                set_setting("org_name", clean(f.get("org_name"), 120) or "Your Organization")
                set_setting("brand_name", clean(f.get("brand_name"), 80) or "EVLI Asset Management System")
                set_setting("org_address", clean(f.get("org_address"), 200) or "")
                set_setting("report_footer", clean(f.get("report_footer"), 200) or "")
                for k, lo, hi in (("tag_width_mm", 20, 300), ("tag_height_mm", 15, 300), ("depreciation_years", 0, 100), ("min_password_length", 8, 64)):
                    v = to_int(f.get(k)) if k != "depreciation_years" else (to_int(f.get(k)) or 0)
                    if v is None or not lo <= v <= hi:
                        raise ValueError("%s must be between %d and %d." % (k.replace("_", " ").capitalize(), lo, hi))
                    set_setting(k, v)
                if f.get("tag_dpi") in ("150", "203", "300", "600"):
                    set_setting("tag_dpi", f.get("tag_dpi"))
                set_setting("av_scan_command", clean(f.get("av_scan_command"), 300) or "")
                set_setting("id_prefix", prefix.upper())
                set_setting("id_format", fmt)
                set_setting("base_url", base)
                qmode = f.get("qr_address_mode") or "auto"
                if qmode not in ("auto", "ip"):
                    raise ValueError("Unknown QR address choice.")
                if qmode != get_setting("qr_address_mode", "auto"):
                    audit("QR address mode changed", "Settings", "qr_address_mode", "%s -> %s" % (get_setting("qr_address_mode", "auto"), qmode))
                set_setting("qr_address_mode", qmode)
                for k, v in nums.items():
                    set_setting(k, v)
                font = f.get("ui_font") or "default"
                if font not in UI_FONTS:
                    raise ValueError("Unknown font.")
                if font != get_setting("ui_font", "default"):
                    audit("System font changed", "Settings", "ui_font", "%s -> %s" % (get_setting("ui_font", "default"), font))
                set_setting("ui_font", font)
                tkey = f.get("ui_theme") or th.DEFAULT
                if tkey not in th.PRESETS and tkey != "custom":
                    raise ValueError("Unknown colour theme.")
                tcols = {}
                for k, dflt in (("ui_theme_primary", th.CUSTOM_DEFAULTS["primary"]), ("ui_theme_dark", th.CUSTOM_DEFAULTS["dark"]), ("ui_theme_accent", th.CUSTOM_DEFAULTS["accent"])):
                    v = (f.get(k) or dflt).strip()
                    if not th.HEX.fullmatch(v):
                        raise ValueError("Custom colours must look like #1f4fd8.")
                    tcols[k] = v.lower()
                _was = (get_setting("ui_theme", th.DEFAULT), get_setting("ui_theme_primary", ""), get_setting("ui_theme_dark", ""), get_setting("ui_theme_accent", ""))
                if (tkey, tcols["ui_theme_primary"], tcols["ui_theme_dark"], tcols["ui_theme_accent"]) != _was:
                    audit("System colour changed", "Settings", "ui_theme", "%s -> %s" % (_was[0], tkey))
                set_setting("ui_theme", tkey)
                for k, v in tcols.items():
                    set_setting(k, v)
                set_setting("tag_logo_size", f.get("tag_logo_size") if f.get("tag_logo_size") in ("s", "m", "l") else "m")
                up_dir = current_app.config["UPLOAD_DIR"]
                lf = request.files.get("logo_file")
                if lf and lf.filename:
                    try:
                        w_, h_ = branding.save_logo(lf.read(branding.MAX_BYTES + 1), up_dir)
                    except branding.LogoError as e:
                        raise ValueError(str(e))
                    audit("Company logo uploaded", "Settings", "tag_logo", "%s (%dx%d px)" % (lf.filename[:80], w_, h_))
                elif f.get("remove_logo"):
                    branding.remove_logo(up_dir)
                    audit("Company logo removed", "Settings", "tag_logo", "Built-in logo is used again")
                if f.get("tag_fields_present") == "1":
                    chosen = tg.canonical(f.getlist("tag_field"))
                    set_setting("tag_fields", ",".join(chosen) or "none")
                    set_setting("tag_note", " ".join((f.get("tag_note") or "").split())[:tg.NOTE_MAX])
                    for flag, key in (("tag_show_serial", "serial_no"), ("tag_show_location", "location"), ("tag_show_department", "department")):
                        set_setting(flag, "1" if key in chosen else "0")      # kept in step for older screens and reports
                    legacy_tag_boxes = ()
                else:
                    legacy_tag_boxes = ("tag_show_serial", "tag_show_location", "tag_show_department")
                for k in ("auto_backup", *legacy_tag_boxes, "tag_show_logo", "secure_cookies", "purchase_only"):
                    if k == "purchase_only" and (get_setting("purchase_only", "1") == "1") != bool(f.get(k)):
                        audit("Purchase-only rule changed", "Settings", "purchase_only", "Equipment must come from purchases: %s" % ("ON" if f.get(k) else "OFF - direct asset registration and asset import are allowed"))
                    set_setting(k, "1" if f.get(k) else "0")
                audit("Settings changed", "Settings", "system", "Settings updated")
            flash("Settings saved. Existing asset IDs are not changed; new IDs use the new format.", "ok")
            return redirect(url_for("admin.settings"))
        except ValueError as e:
            flash(str(e), "error")
    s = {r["key"]: r["value"] for r in d.all("SELECT * FROM settings")}
    ips, port = lan_ips(), current_app.config["PORT"]
    https = None
    if current_app.config.get("BEHIND_PROXY"):
        port = current_app.config["LEGACY_HTTP_PORT"]      # the plain-HTTP test page lives on the old port, which stays reachable
        https = dict(port=current_app.config["PUBLIC_PORT"], host=current_app.config["PUBLIC_HOST"], legacy=port)
    from .. import qr as _qr
    net_tests = [dict(ip=ip, url="http://%s:%s/healthz" % (ip, port), svg=_qr.to_svg("http://%s:%s/healthz" % (ip, port), border=2)) for ip in ips[:3]]
    stale_base = None
    _b = (s.get("base_url") or "").strip()
    if _b:
        _h = _b.split("://", 1)[-1].split("/", 1)[0].rsplit(":", 1)[0]
        if re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", _h) and _h not in ips:
            stale_base = _h
    return render_template("admin/settings.html", s=s, ips=ips, port=port, net_tests=net_tests, stale_base=stale_base, qr_now=__import__("app.routes.main", fromlist=["qr_base_url"]).qr_base_url(), https=https, qr_domain=current_app.config.get("QR_ORIGIN"), ui_fonts=UI_FONTS, tag_field_groups=tg.FIELD_GROUPS, tag_chosen=tg.default_fields(s), tag_note_max=tg.NOTE_MAX,
                           ui_font_stacks={k: (v[1] or "") for k, v in UI_FONTS.items()},
                           themes=th.preset_list(),
                           has_logo=os.path.exists(branding.logo_path(current_app.config["UPLOAD_DIR"])))


@bp.route("/admin/company-logo.png")
@perm_required("settings")
def company_logo():
    p = branding.logo_path(current_app.config["UPLOAD_DIR"])
    if not os.path.exists(p):
        abort(404)
    return send_file(p, mimetype="image/png", max_age=0)


# ------------------------------------------------------------------ audit
@bp.route("/admin/audit")
@perm_required("audit")
def audit_view():
    d = get_db()
    where, params = ["1=1"], []
    for k, col in (("user", "user"), ("module", "module"), ("action", "action")):
        if request.args.get(k):
            where.append("%s LIKE ?" % col)
            params.append("%" + request.args[k] + "%")
    if request.args.get("q"):
        where.append("(record LIKE ? OR details LIKE ?)")
        params += ["%" + request.args["q"] + "%"] * 2
    if request.args.get("date_from"):
        where.append("date(ts)>=?"); params.append(request.args["date_from"])
    if request.args.get("date_to"):
        where.append("date(ts)<=?"); params.append(request.args["date_to"])
    w = " AND ".join(where)
    if request.args.get("format") == "csv":
        rows = d.all("SELECT ts,user,module,action,record,details,ip FROM audit_log WHERE %s ORDER BY id DESC" % w, params)
        out = io.StringIO()
        cw = csv.writer(out)
        cw.writerow(["Timestamp", "User", "Module", "Action", "Record", "Details", "IP"])
        for r in rows:
            cw.writerow(list(r))
        return Response("\ufeff" + out.getvalue(), mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=audit-trail.csv"})
    total = d.val("SELECT COUNT(*) FROM audit_log WHERE " + w, params)
    page, pages = paginate(total, to_int(request.args.get("page")) or 1, 50)
    rows = d.all("SELECT * FROM audit_log WHERE %s ORDER BY id DESC LIMIT 50 OFFSET ?" % w, params + [(page - 1) * 50])
    chain = None
    if request.args.get("verify"):
        bad = verify_audit_chain(d)
        chain = "intact" if bad is None else "broken at entry #%d" % bad
    modules = [r[0] for r in d.all("SELECT DISTINCT module FROM audit_log ORDER BY 1")]
    return render_template("admin/audit.html", rows=rows, total=total, page=page, pages=pages, args=request.args, chain=chain, modules=modules,
                           qs={k: v for k, v in request.args.items() if k not in ("page", "verify", "format")})


# ------------------------------------------------------------------ backups
def _reauth():
    """Backups hold every user's password hash and all records: downloading or restoring one needs the person's own password again."""
    return check_password_hash(g.user["password_hash"], request.form.get("password") or "")


@bp.route("/admin/backups")
@perm_required("backup")
def backups():
    return render_template("admin/backups.html", rows=bk.list_backups(current_app), st=bk.status(current_app),
                           runs=get_db().all("SELECT * FROM backup_runs ORDER BY id DESC LIMIT 10"))


@bp.route("/admin/backups/create", methods=["POST"])
@perm_required("backup")
def backup_create():
    full = request.form.get("full") == "1"
    try:
        p = bk.make_backup(current_app, "manual", full)
        d = get_db()
        with d.tx():
            audit("Backup created", "Backup", os.path.basename(p), "full" if full else "database")
        flash("Backup created and verified: %s" % os.path.basename(p), "ok")
    except Exception as e:
        current_app.logger.exception("Backup failed")
        flash("Backup failed: %s. Nothing was changed." % e, "error")
    return redirect(url_for("admin.backups"))


@bp.route("/admin/backups/<name>/download", methods=["POST"])
@perm_required("backup")
def backup_download(name):
    p = bk.safe_path(current_app, name)
    if not p:
        abort(404)
    if not _reauth():
        flash("Your password is not correct, so nothing was downloaded.", "error")
        secevents.record("access_denied", "medium", username=g.user["username"], user_id=g.user["id"], detail="Backup download refused: wrong password confirmation (%s)" % name)
        return redirect(url_for("admin.backups"))
    d = get_db()
    with d.tx():
        audit("Backup downloaded", "Backup", name, "")
    secevents.record("admin_action", "medium", username=g.user["username"], user_id=g.user["id"], detail="Backup downloaded: %s" % name)
    return send_file(p, as_attachment=True, download_name=os.path.basename(p))


@bp.route("/admin/backups/<name>/verify", methods=["POST"])
@perm_required("backup")
def backup_verify(name):
    ok, msg = bk.verify_backup(current_app, name)
    bk.record_run(current_app, "verify", name, ok, detail=msg, verified=ok)
    flash(("Backup verified: " if ok else "Backup problem: ") + msg, "ok" if ok else "error")
    return redirect(url_for("admin.backups"))


@bp.route("/admin/backups/restore-test", methods=["POST"])
@perm_required("backup")
def backup_restore_test():
    ok, msg = bk.restore_test(current_app, request.form.get("name") or None)
    d = get_db()
    with d.tx():
        audit("Restore test", "Backup", request.form.get("name") or "latest", ("passed: " if ok else "FAILED: ") + msg)
    flash(msg if ok else "Restore test FAILED: " + msg, "ok" if ok else "error")
    return redirect(url_for("admin.backups"))


@bp.route("/admin/backups/<name>/delete", methods=["POST"])
@perm_required("backup")
def backup_delete(name):
    p = bk.safe_path(current_app, name)
    if not p:
        abort(404)
    os.remove(p)
    if os.path.exists(p + ".sha256"):
        os.remove(p + ".sha256")
    d = get_db()
    with d.tx():
        audit("Backup deleted", "Backup", name, "")
    flash("Backup file deleted.", "ok")
    return redirect(url_for("admin.backups"))


@bp.route("/admin/backups/restore", methods=["POST"])
@perm_required("backup")
def backup_restore():
    if (request.form.get("confirm") or "").strip() != "RESTORE":
        flash("Type RESTORE in the confirmation box to proceed. Nothing was changed.", "error")
        return redirect(url_for("admin.backups"))
    if not _reauth():
        flash("Your password is not correct, so nothing was restored.", "error")
        secevents.record("access_denied", "high", username=g.user["username"], user_id=g.user["id"], detail="Restore refused: wrong password confirmation", needs_review=True)
        return redirect(url_for("admin.backups"))
    tmp = None
    try:
        up = request.files.get("file")
        if up and up.filename:
            ext = ".zip" if up.filename.lower().endswith(".zip") else ".db"
            fd, tmp = tempfile.mkstemp(suffix=ext, dir=current_app.config["BACKUP_DIR"], prefix="incoming_")
            os.close(fd)
            up.save(tmp)
            path = tmp
        else:
            path = bk.safe_path(current_app, request.form.get("name"))
            if not path:
                raise RuntimeError("Choose a backup from the list or upload a backup file.")
        info, safety = bk.restore(current_app, path, g.user["username"])
        secevents.record("restore_performed", "high", username=g.user["username"], actor=g.user["username"], needs_review=True,
                         detail="Database restored from %s (%d assets); safety copy %s" % (os.path.basename(path), info["assets"], os.path.basename(safety)))
        flash("Restore complete: %d assets. A safety copy of the previous data was saved as %s. If you cannot sign in, use an account from the restored data." %
              (info["assets"], os.path.basename(safety)), "ok")
    except Exception as e:
        current_app.logger.exception("Restore failed")
        flash("Restore was not performed: %s. Your current data is unchanged." % e, "error")
    finally:
        if tmp and os.path.exists(tmp):
            os.remove(tmp)
    return redirect(url_for("admin.backups"))


# ------------------------------------------------------------------ e-mail (optional)
@bp.route("/admin/email", methods=["GET", "POST"])
@perm_required("email_config")
def email_settings():
    d = get_db()
    if request.method == "POST":
        f = request.form
        act = f.get("action", "save")
        try:
            if act == "test":
                to = (f.get("test_to") or "").strip()
                if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", to):
                    raise ValueError("Enter a valid address to send the test to.")
                ok, msg = mail.send_test(to)
                flash(msg, "ok" if ok else "error")
                with d.tx():
                    audit("E-mail test", "Settings", "email", "to %s: %s" % (to, "sent" if ok else "failed"))
                return redirect(url_for("admin.email_settings"))
            host = (f.get("smtp_host") or "").strip()
            port = to_int(f.get("smtp_port"))
            sender = (f.get("smtp_from") or "").strip()
            if f.get("smtp_security") not in ("starttls", "ssl", "none"):
                raise ValueError("Choose an encryption method.")
            if not port or not 1 <= port <= 65535:
                raise ValueError("SMTP port must be between 1 and 65535.")
            if sender and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", sender):
                raise ValueError("Sender address is not a valid e-mail address.")
            if f.get("smtp_enabled") and (not host or not sender):
                raise ValueError("Enter the SMTP server and sender address before turning e-mail on.")
            with d.tx():
                set_setting("smtp_enabled", "1" if f.get("smtp_enabled") else "0")
                set_setting("smtp_host", host[:200]); set_setting("smtp_port", port)
                set_setting("smtp_security", f.get("smtp_security")); set_setting("smtp_user", (f.get("smtp_user") or "").strip()[:200])
                set_setting("smtp_auth", "1" if f.get("smtp_auth") else "0")
                set_setting("smtp_from", sender); set_setting("smtp_from_name", clean(f.get("smtp_from_name"), 100) or "EVLI Asset Management System")
                if f.get("clear_password"):
                    mail.store_password("")
                elif f.get("smtp_password"):
                    mail.store_password(f.get("smtp_password"))     # encrypted before it touches the database
                for ev in mail.EVENTS:
                    set_setting("notify_" + ev, "1" if f.get("notify_" + ev) else "0")
                audit("E-mail settings changed", "Settings", "email", "SMTP %s:%s enabled=%s" % (host, port, "yes" if f.get("smtp_enabled") else "no"))
            flash("E-mail settings saved.", "ok")
            return redirect(url_for("admin.email_settings"))
        except (ValueError, RuntimeError) as e:
            flash(str(e), "error")
    s = {r["key"]: r["value"] for r in d.all("SELECT * FROM settings")}
    out = d.all("SELECT * FROM email_outbox ORDER BY id DESC LIMIT 15")
    return render_template("admin/email.html", s=s, events=mail.EVENTS, has_pw=bool(s.get("smtp_password_enc")), outbox=out)


# ------------------------------------------------------------------ inventory access management
@bp.route("/admin/access", methods=["GET", "POST"])
@perm_required("access")
def access():
    """WHAT a user / department may reach (own department is automatic) and WHICH actions are allowed there."""
    d = get_db()
    if request.method == "POST":
        f = request.form
        act = f.get("action")
        try:
            if act == "grant":
                uid, did = to_int(f.get("user_id")), to_int(f.get("dept_id"))
                if bool(uid) == bool(did):
                    raise ValueError("Choose either one user or one department to grant access to.")
                st = f.get("scope_type")
                if st not in ("department", "category", "location", "room"):
                    raise ValueError("Choose what inventory to grant.")
                table = {"department": "departments", "category": "categories", "location": "locations", "room": "rooms"}[st]
                sids = _ids(d, table, f.getlist("scope_" + st))
                if not sids:
                    raise ValueError("Choose at least one %s to grant." % st)
                perms = [p for p in ACTIONS if f.get("perm_" + p)]
                if "view" not in perms:
                    raise ValueError("Every grant must include View.")
                if uid and not d.val("SELECT 1 FROM users WHERE id=?", (uid,)):
                    raise ValueError("Unknown user.")
                if did and not d.val("SELECT 1 FROM departments WHERE id=?", (did,)):
                    raise ValueError("Unknown department.")
                with d.tx():
                    for sid in sids:                       # one grant per selected item
                        d.run("INSERT INTO access_grants(user_id,dept_id,scope_type,scope_id,perms,note,created_by,created_at) VALUES(?,?,?,?,?,?,?,?)",
                              (uid, did, st, sid, ",".join(perms), clean(f.get("note"), 200), g.user["username"], now()))
                        audit("Inventory access granted", "Users", ("user #%s" % uid) if uid else ("department #%s" % did), "%s #%s: %s" % (st, sid, ",".join(perms)))
                    if uid:
                        d.run("UPDATE users SET session_version=session_version+1 WHERE id=? AND id<>?", (uid, g.user["id"]))
                flash("Access granted (%d item%s)." % (len(sids), "" if len(sids) == 1 else "s"), "ok")
            elif act == "revoke":
                gid = to_int(f.get("grant_id"))
                gr = d.one("SELECT * FROM access_grants WHERE id=? AND active=1", (gid,))
                if not gr:
                    raise ValueError("That grant no longer exists.")
                with d.tx():
                    d.run("UPDATE access_grants SET active=0 WHERE id=?", (gid,))
                    if gr["user_id"]:
                        d.run("UPDATE users SET session_version=session_version+1 WHERE id=? AND id<>?", (gr["user_id"], g.user["id"]))
                    audit("Inventory access revoked", "Users", ("user #%s" % gr["user_id"]) if gr["user_id"] else ("department #%s" % gr["dept_id"]), "%s #%s: %s" % (gr["scope_type"], gr["scope_id"], gr["perms"]))
                flash("Access revoked.", "ok")
        except ValueError as e:
            flash(str(e), "error")
        return redirect(url_for("admin.access"))
    grants = d.all("""SELECT g.*, u.username, dp.name AS grantee_dept,
        CASE g.scope_type WHEN 'department' THEN (SELECT name FROM departments WHERE id=g.scope_id) WHEN 'category' THEN (SELECT name FROM categories WHERE id=g.scope_id)
             WHEN 'location' THEN (SELECT label FROM locations WHERE id=g.scope_id) ELSE (SELECT 'Room ' || room_no || ' (Floor ' || floor || ')' FROM rooms WHERE id=g.scope_id) END AS target
        FROM access_grants g LEFT JOIN users u ON u.id=g.user_id LEFT JOIN departments dp ON dp.id=g.dept_id WHERE g.active=1 ORDER BY g.id DESC""")
    users = d.all("SELECT u.id, u.username, u.full_name, u.role, u.access_scope, dp.name AS dept FROM users u LEFT JOIN departments dp ON dp.id=u.department_id WHERE u.active=1 ORDER BY u.username")
    return render_template("admin/access.html", grants=grants, users=users, actions=ACTIONS, labels=ACTION_LABELS, roles=ROLES, m=_m(d),
                           rooms=d.all("SELECT id, room_no, floor FROM rooms WHERE active=1 ORDER BY floor, room_no"))


@bp.route("/admin/rbac-audit")
@perm_required("manage_super")
def rbac_audit():
    """Read-only RBAC diagnostics, restricted to Super Administrators."""
    from ..services import rbac_audit as rbac
    report = rbac.run_checks(get_db())
    return render_template("admin/rbac_audit.html", report=report)


@bp.route("/admin/integrity")
@perm_required("audit")
def integrity():
    from ..services import integrity as ig
    checks = ig.run_checks(get_db())
    return render_template("admin/integrity.html", checks=checks, sm=ig.summary(checks))


# ------------------------------------------------------------------ custom roles
def _role_form_values(f):
    name = " ".join((f.get("name") or "").split())[:60]
    perms = [p for p in ASSIGNABLE_PERMS if f.get("perm_" + p)]
    return dict(name=name, description=clean(f.get("description"), 200), perms=perms, dept_only=1 if f.get("dept_only") else 0)


@bp.route("/admin/roles")
@perm_required("users")
def roles():
    d = get_db()
    custom = d.all("SELECT r.*, (SELECT COUNT(*) FROM users u WHERE u.role='%s' || r.id) AS n_users FROM custom_roles r ORDER BY r.active DESC, r.name" % CUSTOM_PREFIX)
    builtin = [(k, ROLES[k], sorted(PERMISSIONS[k] - {"manage_super"}, key=lambda p: ASSIGNABLE_PERMS.index(p) if p in ASSIGNABLE_PERMS else 99),
                d.val("SELECT COUNT(*) FROM users WHERE role=?", (k,))) for k in ROLES]
    return render_template("admin/roles.html", custom=custom, builtin=builtin, info=PERM_INFO, nperm=len(ASSIGNABLE_PERMS))


@bp.route("/admin/roles/new", methods=["GET", "POST"])
@bp.route("/admin/roles/<int:rid>", methods=["GET", "POST"])
@perm_required("users")
def role_form(rid=None):
    d = get_db()
    r = d.one("SELECT * FROM custom_roles WHERE id=?", (rid,)) if rid else None
    if rid and not r:
        abort(404)
    key = (CUSTOM_PREFIX + str(rid)) if rid else None
    vals = dict(name=r["name"], description=r["description"], perms=[p for p in (r["perms"] or "").split(",") if p], dept_only=r["dept_only"]) if r else dict(name="", description="", perms=["view"], dept_only=0)
    if request.method == "GET" and request.args.get("copy"):
        src = request.args["copy"]
        if src in role_labels():
            vals["perms"] = [p for p in ASSIGNABLE_PERMS if p in role_perms(src)]
            vals["dept_only"] = 1 if role_dept_scoped(src) else 0
    if request.method == "POST":
        f = request.form
        try:
            act = f.get("action", "save")
            if act in ("disable", "enable") and r:
                if act == "disable":
                    n = d.val("SELECT COUNT(*) FROM users WHERE role=?", (key,))
                    if n:
                        raise ValueError("%d user(s) still have this role. Give them another role first." % n)
                with d.tx():
                    d.run("UPDATE custom_roles SET active=?, updated_by=?, updated_at=? WHERE id=?", (1 if act == "enable" else 0, g.user["username"], now(), rid))
                    audit("Custom role %sd" % act, "Roles", r["name"])
                flash("Role %sd." % act, "ok")
                return redirect(url_for("admin.roles"))
            v = _role_form_values(f)
            if len(v["name"]) < 3:
                raise ValueError("Give the role a name of at least 3 characters.")
            if v["name"].lower() in {x.lower() for x in ROLES.values()}:
                raise ValueError("That name is used by a built-in role. Choose another.")
            if d.val("SELECT 1 FROM custom_roles WHERE name=? COLLATE NOCASE AND id<>?", (v["name"], rid or 0)):
                raise ValueError("A role with that name already exists.")
            if "view" not in v["perms"]:
                raise ValueError("Every role needs at least 'View assets'.")
            if g.user["role"] not in ADMIN_ROLES:
                extra = [p for p in v["perms"] if p not in user_perms()]
                if extra:
                    raise ValueError("You can only give a role permissions you have yourself: %s." % ", ".join(PERM_INFO[p][1] for p in extra))
            with d.tx():
                if r:
                    d.run("UPDATE custom_roles SET name=?, description=?, perms=?, dept_only=?, updated_by=?, updated_at=? WHERE id=?",
                          (v["name"], v["description"], ",".join(v["perms"]), v["dept_only"], g.user["username"], now(), rid))
                    old = set((r["perms"] or "").split(","))
                    if old != set(v["perms"]) or r["dept_only"] != v["dept_only"]:   # people with this role sign in again so the change applies at once
                        d.run("UPDATE users SET session_version=session_version+1, access_scope=CASE WHEN ?=1 THEN 'department' ELSE access_scope END WHERE role=?", (v["dept_only"], key))
                    audit("Custom role changed", "Roles", v["name"], "added: %s; removed: %s" % (", ".join(sorted(set(v["perms"]) - old)) or "none", ", ".join(sorted(old - set(v["perms"]) - {""})) or "none"))
                else:
                    rid = d.run("INSERT INTO custom_roles(name,description,perms,dept_only,created_by,created_at) VALUES(?,?,?,?,?,?)",
                                (v["name"], v["description"], ",".join(v["perms"]), v["dept_only"], g.user["username"], now())).lastrowid
                    audit("Custom role created", "Roles", v["name"], "%d permission(s)" % len(v["perms"]))
            flash("Role saved.", "ok")
            return redirect(url_for("admin.roles"))
        except ValueError as e:
            flash(str(e), "error")
            vals = _role_form_values(f)
    groups = {}
    for p in ASSIGNABLE_PERMS:
        groups.setdefault(PERM_INFO[p][0], []).append(p)
    mine = ASSIGNABLE_PERMS if g.user["role"] in ADMIN_ROLES else tuple(p for p in ASSIGNABLE_PERMS if p in user_perms())
    return render_template("admin/role_form.html", r=r, v=vals, groups=groups, info=PERM_INFO, mine=mine, copy_from=role_labels(),
                           n_users=d.val("SELECT COUNT(*) FROM users WHERE role=?", (key,)) if key else 0)


# ------------------------------------------------------------------ factory data reset (Super Administrator only)
RESET_FLOW_SECONDS = 600       # the confirmation step must be finished within 10 minutes
RESET_MAX_TRIES = 3            # wrong passwords before the confirmation is cancelled
RESET_LOCK_FAILS = 5           # wrong passwords within 10 minutes (all attempts) before resets are refused for a while


def _reset_flow():
    f = session.get("reset_flow")
    if not f or f.get("uid") != g.user["id"] or time.time() > f.get("exp", 0) or f.get("mode") not in rst.MODES:
        session.pop("reset_flow", None)
        return None
    return f


def _reset_page(f, **kw):
    d = get_db()
    return render_template("admin/reset_confirm.html", f=f, phrase=rst.PHRASE,
                           pv=rst.preview(d, current_app.config["UPLOAD_DIR"], f["mode"], f["kn"]), **kw)


@bp.route("/admin/reset")
@perm_required("manage_super")
def reset_start():
    d = get_db()
    up = current_app.config["UPLOAD_DIR"]
    return render_template("admin/reset.html", data=rst.preview(d, up, "data"), full=rst.preview(d, up, "full"))


@bp.route("/admin/reset/review", methods=["POST"])
@perm_required("manage_super")
def reset_review():
    mode = request.form.get("mode")
    if mode not in rst.MODES:
        flash("Choose what to reset.", "error")
        return redirect(url_for("admin.reset_start"))
    if request.form.get("understand") != "1":
        flash("Tick the box to confirm that you understand the data cannot be recovered from the system after the reset.", "error")
        return redirect(url_for("admin.reset_start"))
    f = dict(t=secrets.token_urlsafe(24), mode=mode, kn=request.form.get("keep_numbering") == "1",
             uid=g.user["id"], exp=time.time() + RESET_FLOW_SECONDS, tries=0)
    session["reset_flow"] = f
    audit("Factory reset requested", "System", mode, "Confirmation screen opened (nothing deleted yet)")
    return _reset_page(f)


@bp.route("/admin/reset/confirm", methods=["POST"])
@perm_required("manage_super")
def reset_confirm():
    f = _reset_flow()
    if not f or not secrets.compare_digest(str(request.form.get("token", "")), f["t"]):
        session.pop("reset_flow", None)
        flash("The reset confirmation expired or is not valid. Nothing was changed. Start again.", "error")
        return redirect(url_for("admin.reset_start"))
    d = get_db()
    ip = request.remote_addr or ""
    recent_fail = d.val("SELECT COUNT(*) FROM login_attempts WHERE ok=0 AND ts>? AND username=? COLLATE NOCASE", (time.time() - 600, g.user["username"] + " [reset]")) or 0
    if recent_fail >= RESET_LOCK_FAILS:
        flash("Too many wrong passwords. The reset is locked for a few minutes. Nothing was changed.", "error")
        return redirect(url_for("admin.reset_start"))
    if not check_password_hash(g.user["password_hash"], request.form.get("password", "")):
        f["tries"] += 1
        session["reset_flow"] = f
        d.run("INSERT INTO login_attempts(username,ip,ts,ok) VALUES(?,?,?,0)", (g.user["username"] + " [reset]", ip, time.time()))
        audit("Factory reset refused", "System", f["mode"], "Wrong password on the reset confirmation (attempt %d of %d)" % (f["tries"], RESET_MAX_TRIES))
        if f["tries"] >= RESET_MAX_TRIES:
            session.pop("reset_flow", None)
            flash("Wrong password %d times. The reset was cancelled and nothing was changed." % RESET_MAX_TRIES, "error")
            return redirect(url_for("admin.reset_start"))
        flash("That password is not correct. Nothing was changed. You have %d attempt(s) left." % (RESET_MAX_TRIES - f["tries"]), "error")
        return _reset_page(f)
    if (request.form.get("phrase") or "").strip().upper() != rst.PHRASE:
        flash("Type %s exactly to confirm. Nothing was changed." % rst.PHRASE, "error")
        return _reset_page(f)
    if request.form.get("sure") != "1":
        flash("Tick the final confirmation box. Nothing was changed.", "error")
        return _reset_page(f)
    try:
        res = rst.perform(current_app, d, dict(g.user), f["mode"], f["kn"])
    except Exception as e:                       # backup or wipe failed: the database transaction rolled back
        current_app.logger.error("Factory reset failed: %s", e)
        session.pop("reset_flow", None)
        flash("The reset could not be completed and nothing was deleted: %s" % e, "error")
        return redirect(url_for("admin.reset_start"))
    session.pop("reset_flow", None)
    try:
        mail.notify("security", "Factory reset performed", "%s performed a %s reset of the EVLI Inventory System from %s. Backup: %s." % (
            g.user["username"], "full factory" if f["mode"] == "full" else "data", ip, res["backup"]))
    except Exception as e:                       # the reset itself succeeded; a mail problem must not hide that, but it is logged
        current_app.logger.warning("Reset notification e-mail not sent: %s", e)
    flash("Reset complete. %d item(s) removed. A full backup was saved first: %s. The system is ready for a fresh start." % (res["items"], res["backup"]), "ok")
    return redirect(url_for("main.dashboard"))
