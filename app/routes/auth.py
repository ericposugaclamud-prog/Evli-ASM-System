import os
import time

from flask import (Blueprint, abort, current_app, flash, g, jsonify, redirect, render_template, request, send_from_directory,
                   session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

from ..constants import ADMIN_ROLES
from ..db import audit, get_db, get_setting, now
from ..security import (mfa_required, password_problem, password_reused, remember_password)
from ..services import mail, mfa, secevents
from ..services import sessions as ses
from ..services import qr_helpers

bp = Blueprint("auth", __name__)
_DUMMY = generate_password_hash("not-a-real-password")


LOCK_PAIR, LOCK_USER, LOCK_IP = 8, 30, 100      # failures in 10 minutes


def _locked(d, username, ip):
    """Slow down password guessing without letting one person's typos lock out a whole building.
    Everyone on a hotel WiFi shares one public IP address, so the IP alone must not be the trigger:
      - the same person (username from this address) is paused after 8 failures;
      - one account attacked from many addresses is paused after 30;
      - one address trying very many accounts (password spraying) is paused after 100."""
    since = time.time() - 600
    row = d.one("""SELECT SUM(username=? COLLATE NOCASE AND ip=?) AS pair, SUM(username=? COLLATE NOCASE) AS usr, SUM(ip=?) AS addr
                   FROM login_attempts WHERE ok=0 AND ts>?""", (username, ip, username, ip, since))
    if not row:
        return False
    return (row["pair"] or 0) >= LOCK_PAIR or (row["usr"] or 0) >= LOCK_USER or (row["addr"] or 0) >= LOCK_IP


def safe_next(nxt):
    """True only for a path on THIS site. Control characters are refused because browsers silently delete tabs and newlines from a
    redirect address, which would turn '/<tab>/evil.example' into the outside address '//evil.example'."""
    from urllib.parse import urlsplit
    if not nxt or not nxt.startswith("/") or nxt.startswith("//") or "\\" in nxt:
        return False
    if any(ord(c) < 32 or ord(c) == 127 for c in nxt):
        return False
    u = urlsplit(nxt)
    return not u.scheme and not u.netloc and u.path.startswith("/") and not u.path.startswith("//")


def _password_expired(u):
    try:
        days = int(get_setting("password_max_age_days", 0))
    except (TypeError, ValueError):
        days = 0
    if days <= 0 or not u["password_changed_at"]:
        return False
    from datetime import datetime
    try:
        return (datetime.now() - datetime.strptime(u["password_changed_at"][:19], "%Y-%m-%d %H:%M:%S")).days >= days
    except ValueError:
        return False


def _finish_login(d, u, mfa_verified, nxt):
    """Create the signed-in session (cookie token + registry row), record it, and go to the requested page."""
    ip = request.remote_addr or ""
    secevents.analyze_success(d, u, ip)              # looks at PRIOR history, so it runs before this sign-in is recorded
    session.clear()
    with d.tx():
        token = ses.create(u["id"], mfa_verified, db=d)
        d.run("UPDATE users SET last_login=?, last_login_ip=? WHERE id=?", (now(), ip, u["id"]))
        if _password_expired(u) and not u["must_change"]:
            d.run("UPDATE users SET must_change=1 WHERE id=?", (u["id"],))
        audit("Login", "Auth", u["username"], "Signed in" + (" with authenticator" if mfa_verified else ""), user=u["username"])
    secevents.record("login_success", "info", username=u["username"], user_id=u["id"], detail="Signed in" + (" (second step passed)" if mfa_verified else ""))
    session["uid"] = u["id"]
    session["username"] = u["username"]
    session["seen"] = session["started"] = time.time()
    session["sv"] = u["session_version"]
    session["sid"] = token
    session.permanent = False
    return redirect(nxt if safe_next(nxt) else url_for("main.dashboard"))


@bp.route("/login", methods=["GET", "POST"])
def login():
    d = get_db()
    if g.get("user"):
        return redirect(url_for("main.dashboard"))
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        pw = request.form.get("password") or ""
        ip = request.remote_addr or ""
        if _locked(d, username, ip):
            mail.notify("security", "Sign-in locked after repeated failures",
                        "Sign-in for '%s' from %s was temporarily locked after repeated failed attempts." % (username, ip))
            if not secevents._recent(d, "login_locked", username=username, ip=ip, minutes=10):
                secevents.record("login_locked", "medium", username=username, detail="Temporarily locked after repeated failures from %s" % ip)
            flash("Too many failed attempts. Please wait 10 minutes and try again.", "error")
            return render_template("login.html"), 429
        u = d.one("SELECT * FROM users WHERE username=? COLLATE NOCASE AND active=1", (username,))
        # always run one hash check so response time does not reveal whether the username exists
        ok = check_password_hash(u["password_hash"], pw) if u else (check_password_hash(_DUMMY, pw) and False)
        suspended = bool(u and u["suspended"])
        with d.tx():
            d.run("DELETE FROM login_attempts WHERE ts<?", (time.time() - 86400,))
            d.run("INSERT INTO login_attempts(username,ip,ts,ok) VALUES(?,?,?,?)", (username, ip, time.time(), 1 if (ok and not suspended) else 0))
            if not (ok and not suspended):
                audit("Login failed", "Auth", username, "Invalid credentials" if not suspended else "Suspended account", user=username)
        if suspended and ok:
            secevents.record("login_blocked", "medium", username=u["username"], user_id=u["id"], detail="Correct password used on a suspended account")
        elif not ok:
            secevents.record("login_failure", "low", username=username, user_id=u["id"] if u else None, detail="Invalid credentials" + ("" if u else " (unknown user name)"))
            secevents.analyze_failure(d, username, ip)
        if ok and not suspended:
            nxt = request.args.get("next") or ""
            if u["mfa_enabled"]:
                session.clear()
                session["mfa_uid"] = u["id"]
                session["mfa_started"] = time.time()
                session["mfa_next"] = nxt if safe_next(nxt) else ""
                return redirect(url_for("auth.login_mfa"))
            return _finish_login(d, u, False, nxt)
        flash("Incorrect username or password.", "error")
    return render_template("login.html", expired=request.args.get("expired"))


@bp.route("/login/mfa", methods=["GET", "POST"])
def login_mfa():
    d = get_db()
    uid, started = session.get("mfa_uid"), session.get("mfa_started", 0)
    u = d.one("SELECT * FROM users WHERE id=? AND active=1 AND suspended=0", (uid,)) if uid else None
    if not u or time.time() - started > 300 or not u["mfa_enabled"]:
        session.pop("mfa_uid", None)
        if uid:
            flash("The second step timed out. Please sign in again.", "warn")
        return redirect(url_for("auth.login"))
    ip = request.remote_addr or ""
    if request.method == "POST":
        if _locked(d, u["username"], ip):
            flash("Too many failed attempts. Please wait 10 minutes and try again.", "error")
            return render_template("login_mfa.html", u=u), 429
        code = (request.form.get("code") or "").strip()
        good = False
        try:
            step = mfa.verify(mfa.decrypt_secret(u["mfa_secret"]), code, u["mfa_last_step"])
        except Exception as e:
            current_app.logger.error("MFA secret could not be read for %s: %s", u["username"], e)
            secevents.record("mfa_failure", "high", username=u["username"], user_id=u["id"], detail="The stored authenticator secret could not be decrypted (key file changed?)", needs_review=True)
            flash("Your authenticator cannot be checked right now. Ask an administrator to reset it.", "error")
            return render_template("login_mfa.html", u=u), 400
        if step:
            with d.tx():
                d.run("UPDATE users SET mfa_last_step=? WHERE id=?", (step, u["id"]))
            good = True
            secevents.record("mfa_success", "info", username=u["username"], user_id=u["id"])
        else:
            left = mfa.consume_recovery(u["mfa_recovery"], code)
            if left is not None:
                with d.tx():
                    d.run("UPDATE users SET mfa_recovery=? WHERE id=?", (left, u["id"]))
                    audit("Recovery code used", "Auth", u["username"], "Signed in with a one-time recovery code")
                good = True
                import json as _j
                secevents.record("mfa_recovery_used", "medium", username=u["username"], user_id=u["id"],
                                 detail="%d recovery codes left" % len(_j.loads(left)), needs_review=True)
        with d.tx():
            d.run("INSERT INTO login_attempts(username,ip,ts,ok) VALUES(?,?,?,?)", (u["username"], ip, time.time(), 1 if good else 0))
        if good:
            nxt = session.get("mfa_next") or ""
            return _finish_login(d, u, True, nxt)
        secevents.record("mfa_failure", "low", username=u["username"], user_id=u["id"], detail="Wrong authenticator code")
        secevents.analyze_failure(d, u["username"], ip)
        flash("That code is not correct. Check the time on your phone and try the newest code.", "error")
    return render_template("login_mfa.html", u=u)


@bp.route("/logout", methods=["POST"])
def logout():
    d = get_db()
    if session.get("username"):
        with d.tx():
            ses.end(session.get("sid"))
            audit("Logout", "Auth", session.get("username"), "Signed out")
        secevents.record("logout", "info", username=session.get("username"), user_id=session.get("uid"))
    session.clear()
    return redirect(url_for("auth.login"))


@bp.route("/logout", methods=["GET"], endpoint="logout_get")
def logout_get():
    return redirect(url_for("main.dashboard"))


@bp.route("/api/session", methods=["GET", "POST"])
def session_ping():
    """GET reports the time left (and does NOT extend it); POST ('Stay signed in') extends the idle timer."""
    idle = max(60, int(float(get_setting("session_minutes", 60)) * 60))
    left = idle - int(time.time() - session.get("seen", 0))
    if request.method == "POST":
        session["seen"] = time.time()
        left = idle
    return jsonify(remaining=max(left, 0), idle=idle)


@bp.route("/account/password", methods=["GET", "POST"])
def change_password():
    d = get_db()
    if request.method == "POST":
        cur, new, new2 = (request.form.get(k, "") for k in ("current", "new", "new2"))
        if not check_password_hash(g.user["password_hash"], cur):
            flash("Your current password is not correct.", "error")
            secevents.record("login_failure", "low", username=g.user["username"], user_id=g.user["id"], detail="Wrong current password on the change-password form")
        elif new != new2:
            flash("The new passwords do not match.", "error")
        elif password_problem(new, g.user["username"]):
            flash(password_problem(new, g.user["username"]), "error")
        elif check_password_hash(g.user["password_hash"], new):
            flash("Choose a password different from the current one.", "error")
        elif password_reused(g.user["id"], new):
            flash("You used that password recently. Choose one you have not used before.", "error")
        else:
            with d.tx():
                remember_password(g.user["id"], g.user["password_hash"])
                d.run("UPDATE users SET password_hash=?, must_change=0, session_version=session_version+1, password_changed_at=? WHERE id=?",
                      (generate_password_hash(new), now(), g.user["id"]))
                ses.revoke_user(g.user["id"], g.user["username"], "Password changed", except_token=session.get("sid"))
                audit("Password changed", "Users", g.user["username"], "Own password changed; other sessions signed out")
            secevents.record("password_changed", "info", username=g.user["username"], user_id=g.user["id"], detail="Own password changed; other sessions signed out")
            # keep THIS browser signed in, every other session for the account is now invalid
            session["sv"] = d.val("SELECT session_version FROM users WHERE id=?", (g.user["id"],))
            pf = os.path.join(os.path.dirname(current_app.config["DB_PATH"]), "INITIAL_ADMIN_PASSWORD.txt")
            if os.path.exists(pf):
                try:
                    os.remove(pf)
                except OSError:
                    pass
            mail.notify("user_activity", "Password changed", "The password for '%s' was changed." % g.user["username"], to_user=g.user["id"])
            flash("Password updated.", "ok")
            dest = session.pop("after_setup", "")           # e.g. the asset page the person scanned before being asked to set a password
            return redirect(dest if safe_next(dest) else url_for("main.dashboard"))
    return render_template("change_password.html")


# ------------------------------------------------------------ own security: sessions, sign-in history, authenticator
@bp.route("/account/security")
def account_security():
    d = get_db()
    mine = ses.active(g.user["id"], idle_seconds=int(float(get_setting("session_minutes", 60)) * 60))
    hist = d.all("SELECT ts, event_type, ip, detail FROM security_events WHERE user_id=? AND event_type IN "
                 "('login_success','login_failure','mfa_failure','mfa_success','password_changed','session_revoked','mfa_enrolled','mfa_reset','new_device') ORDER BY id DESC LIMIT 25", (g.user["id"],))
    return render_template("account_security.html", sessions=mine, history=hist, current_sid=g.session_row["id"] if g.session_row else None,
                           device_label=ses.device_label, required=mfa_required(g.user))


@bp.route("/account/sessions/<int:sid>/revoke", methods=["POST"])
def revoke_own_session(sid):
    d = get_db()
    row = d.one("SELECT * FROM user_sessions WHERE id=? AND user_id=?", (sid, g.user["id"]))
    if not row:
        abort(404)
    with d.tx():
        n = ses.revoke(sid, g.user["username"], "Signed out by the account owner")
        audit("Session revoked", "Security", g.user["username"], "Own session #%d signed out" % sid)
    if n:
        secevents.record("session_revoked", "info", username=g.user["username"], user_id=g.user["id"], detail="Own session #%d signed out" % sid)
    flash("That device was signed out.", "ok")
    return redirect(url_for("auth.account_security"))


@bp.route("/account/sessions/revoke-others", methods=["POST"])
def revoke_other_sessions():
    d = get_db()
    with d.tx():
        n = ses.revoke_user(g.user["id"], g.user["username"], "Signed out by the account owner", except_token=session.get("sid"))
        audit("Sessions revoked", "Security", g.user["username"], "%d other session(s) signed out by the owner" % n)
    secevents.record("session_revoked", "info", username=g.user["username"], user_id=g.user["id"], detail="%d other session(s) signed out by the owner" % n)
    flash("%d other device(s) signed out." % n, "ok")
    return redirect(url_for("auth.account_security"))


@bp.route("/account/mfa", methods=["GET", "POST"])
def mfa_setup():
    d = get_db()
    u = g.user
    if request.method == "POST":
        act = request.form.get("action", "")
        if act == "enable":
            secret = session.get("mfa_pending")
            step = mfa.verify(secret, request.form.get("code", "")) if secret else None
            if not step:
                flash("That code is not correct. Scan the QR code again and enter the current 6-digit code.", "error")
            else:
                plain, hashed = mfa.make_recovery_codes()
                with d.tx():
                    d.run("UPDATE users SET mfa_secret=?, mfa_enabled=1, mfa_recovery=?, mfa_last_step=?, mfa_enrolled_at=? WHERE id=?",
                          (mfa.encrypt_secret(secret), hashed, step, now(), u["id"]))
                    audit("Authenticator enrolled", "Security", u["username"], "Second sign-in step enabled")
                session.pop("mfa_pending", None)
                secevents.record("mfa_enrolled", "info", username=u["username"], user_id=u["id"], detail="Authenticator app enrolled")
                dest = session.pop("after_setup", "")
                return render_template("mfa_codes.html", codes=plain, first=True, after=dest if safe_next(dest) else "")
        elif act in ("disable", "recovery") and u["mfa_enabled"]:
            if not check_password_hash(u["password_hash"], request.form.get("password", "")):
                flash("Your password is not correct.", "error")
            elif act == "disable":
                if mfa_required(u):
                    flash("Your role requires the second step, so it cannot be turned off.", "error")
                else:
                    with d.tx():
                        d.run("UPDATE users SET mfa_enabled=0, mfa_secret=NULL, mfa_recovery=NULL WHERE id=?", (u["id"],))
                        audit("Authenticator removed", "Security", u["username"], "Second sign-in step turned off by the owner")
                    secevents.record("mfa_reset", "medium", username=u["username"], user_id=u["id"], detail="Owner turned the second step off", needs_review=False)
                    flash("Second step turned off.", "ok")
                    return redirect(url_for("auth.account_security"))
            else:
                plain, hashed = mfa.make_recovery_codes()
                with d.tx():
                    d.run("UPDATE users SET mfa_recovery=? WHERE id=?", (hashed, u["id"]))
                    audit("Recovery codes regenerated", "Security", u["username"], "New recovery codes issued")
                return render_template("mfa_codes.html", codes=plain, first=False)
        return redirect(url_for("auth.mfa_setup"))
    if u["mfa_enabled"]:
        return render_template("mfa_setup.html", enrolled=True, required=mfa_required(u))
    secret = session.get("mfa_pending") or mfa.new_secret()
    session["mfa_pending"] = secret
    uri = mfa.otpauth_uri(secret, u["username"], get_setting("brand_name") or "EVLI")
    return render_template("mfa_setup.html", enrolled=False, secret=secret, qr_svg=qr_helpers.svg(uri), required=mfa_required(u))


# ------------------------------------------------------------ own profile (name, e-mail, photo, notifications)
PHOTO_PX = 256


def _save_photo(file_storage):
    """Validate with Pillow, strip metadata, re-encode as PNG. Returns stored file name."""
    import uuid
    from PIL import Image
    try:
        im = Image.open(file_storage.stream)
        im.verify()
        file_storage.stream.seek(0)
        im = Image.open(file_storage.stream).convert("RGB")
    except Exception:
        raise ValueError("The profile photo must be a valid JPG, PNG or WebP image.")
    im.thumbnail((PHOTO_PX, PHOTO_PX))
    name = "avatar_" + uuid.uuid4().hex + ".png"
    im.save(os.path.join(current_app.config["UPLOAD_DIR"], name), "PNG")
    return name


@bp.route("/account/profile", methods=["GET", "POST"])
def profile():
    import re
    d = get_db()
    if request.method == "POST":
        f = request.form
        try:
            full = (f.get("full_name") or "").strip()[:200]
            email = (f.get("email") or "").strip()[:200]
            if not full:
                raise ValueError("Full name is required.")
            if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
                raise ValueError("Enter a valid e-mail address, or leave it empty.")
            photo = g.user["photo_stored"]
            up = request.files.get("photo")
            if up and up.filename:
                photo = _save_photo(up)
            with d.tx():
                d.run("UPDATE users SET full_name=?, position=?, email=?, notify_email=?, photo_stored=? WHERE id=?",
                      (full, (f.get("position") or "").strip()[:200] or None, email or None, 1 if f.get("notify_email") else 0, photo, g.user["id"]))
                audit("Profile updated", "Users", g.user["username"], "Own profile updated")
            flash("Profile saved.", "ok")
            return redirect(url_for("auth.profile"))
        except ValueError as e:
            flash(str(e), "error")
    return render_template("profile.html", u=g.user)


@bp.route("/account/photo/<int:uid>")
def photo(uid):
    u = get_db().one("SELECT photo_stored FROM users WHERE id=?", (uid,))
    if not u or not u["photo_stored"] or not u["photo_stored"].startswith("avatar_"):
        abort(404)
    return send_from_directory(current_app.config["UPLOAD_DIR"], u["photo_stored"], mimetype="image/png")
