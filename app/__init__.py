import logging
import os
from datetime import datetime
import secrets
from logging.handlers import RotatingFileHandler

from flask import Flask, g, jsonify, render_template, request, session, url_for

from . import db as dbm
from .constants import (APP_NAME, APP_VERSION, CONDITIONS, PERMISSIONS, ROLES, STATUSES)
from .security import before_request, can, csrf_token, role_labels


def create_app(config=None):
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    app = Flask(__name__)
    env = lambda k, d=None: os.environ.get("EVLI_" + k) or os.environ.get("PICASSO_" + k) or d  # PICASSO_* kept for old installs
    data = (config or {}).get("DATA_ROOT") or env("DATA_ROOT") or root
    dbdir = os.path.join(data, "database")
    new_db, legacy_db = os.path.join(dbdir, "evli.db"), os.path.join(dbdir, "picasso.db")
    # An existing Picasso database is used in place (never renamed or copied) so no data or WAL file is ever orphaned.
    db_path = new_db if (os.path.exists(new_db) or not os.path.exists(legacy_db)) else legacy_db
    app.config.update(
        ROOT=root, DATA_ROOT=data, PORT=int(env("PORT", 8080)), STARTED_AT=datetime.now(), APP_VERSION_STR=APP_VERSION,
        DB_PATH=db_path,
        UPLOAD_DIR=os.path.join(data, "uploads"), BACKUP_DIR=os.path.join(data, "backups"),
        LOG_DIR=os.path.join(data, "logs"), MAX_CONTENT_LENGTH=40 * 1024 * 1024,
        SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_NAME="evli_session",
        TESTING=False,
    )
    # Secure HTTPS: Caddy (the supervisor starts it) terminates TLS and forwards to this application, which then listens on this computer only.
    # These values come from the supervisor; a normal plain-HTTP start leaves them off and nothing below changes.
    behind = str(env("BEHIND_PROXY", "")) == "1"
    app.config.update(BEHIND_PROXY=behind, PUBLIC_PORT=int(env("PUBLIC_HTTPS_PORT", 443)), PUBLIC_HOST=env("PUBLIC_HOST", "") or "",
                      LEGACY_HTTP_PORT=int(env("LEGACY_HTTP_PORT", app.config["PORT"])))
    if config:
        app.config.update(config)
    # The public domain chosen in SETUP_HTTPS (https/https.json) is the system's address for QR codes, whether or not Caddy is running right now.
    app.config["QR_DOMAIN"] = app.config["QR_ORIGIN"] = ""
    try:
        from . import httpsconf as _hc
        _c = _hc.load(app.config["DATA_ROOT"])
        app.config["QR_ORIGIN"] = _hc.public_origin(_c)                    # e.g. https://evli.asm.system
        app.config["QR_DOMAIN"] = app.config["QR_ORIGIN"].replace("https://", "", 1)
    except Exception:
        pass
    if app.config["BEHIND_PROXY"]:
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)   # exactly one trusted hop: the local Caddy
        app.config["SESSION_COOKIE_SECURE"] = True
    for k in ("UPLOAD_DIR", "BACKUP_DIR", "LOG_DIR"):
        os.makedirs(app.config[k], exist_ok=True)
    os.makedirs(os.path.dirname(app.config["DB_PATH"]), exist_ok=True)

    keyfile = os.path.join(os.path.dirname(app.config["DB_PATH"]), "secret.key")
    if not os.path.exists(keyfile):
        with open(keyfile, "w") as f:
            f.write(secrets.token_hex(32))
    with open(keyfile) as f:
        app.secret_key = os.environ.get("EVLI_SECRET_KEY") or f.read().strip()

    handler = RotatingFileHandler(os.path.join(app.config["LOG_DIR"], "server.log"), maxBytes=2_000_000, backupCount=5, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    handler.setLevel(logging.INFO)
    app.logger.addHandler(handler)
    app.logger.setLevel(logging.INFO)

    dbm.init_db(app)
    # settings that must be known before the first request
    _d = dbm.open_standalone(app)
    try:
        if _d.val("SELECT value FROM settings WHERE key='secure_cookies'") == "1":
            app.config["SESSION_COOKIE_SECURE"] = True
        from .services import disposal as _dsvc
        with app.app_context():
            _dsvc.sync_candidates(_d, "startup-scan")   # pick up assets already Poor/Damaged
    finally:
        _d.conn.close()
    app.teardown_appcontext(dbm.close_db)
    app.before_request(before_request)

    from .routes import auth, main, assets, workflow, admin, reports, disposal, imports, rooms, guide, purchases, receiving, security_admin, approvals, quality, mobile
    for bp in (auth.bp, main.bp, assets.bp, workflow.bp, admin.bp, reports.bp, disposal.bp, imports.bp, rooms.bp, guide.bp, purchases.bp, receiving.bp, security_admin.bp, approvals.bp, quality.bp, mobile.bp, mobile.pwa):
        app.register_blueprint(bp)

    @app.route("/healthz")
    def healthz():
        try:
            d = dbm.open_standalone(app)
            ok = d.val("SELECT 1") == 1 and d.val("PRAGMA user_version") >= 1
            d.conn.close()
        except Exception as e:  # pragma: no cover
            app.logger.error("health check failed: %s", e)
            return jsonify(status="error"), 503
        return jsonify(status="ok" if ok else "error", app=APP_NAME, version=APP_VERSION)

    @app.route("/_internal/shutdown", methods=["POST"], endpoint="internal_shutdown")
    def internal_shutdown():
        from flask import abort
        tokfile = os.path.join(os.path.dirname(app.config["DB_PATH"]), "shutdown.token")
        if request.remote_addr not in ("127.0.0.1", "::1") or not os.path.exists(tokfile):
            abort(404)
        with open(tokfile) as f:
            tok = f.read().strip()
        import hmac
        if not hmac.compare_digest(tok, request.headers.get("X-Shutdown-Token", "")):
            abort(404)
        fn = app.config.get("SHUTDOWN_FUNC")
        if not fn:
            abort(404)
        fn()
        return jsonify(status="shutting-down")

    app.jinja_env.globals['csrf_token'] = csrf_token

    def url_with(endpoint, qs=None, **kw):
        """url_for that keeps the current filters (qs) but lets explicit values win - so changing the sort or page while a sort is already
        in the address can never raise 'multiple values for keyword argument'."""
        params = {k: v for k, v in (qs or {}).items() if k not in kw}
        params.update({k: v for k, v in kw.items() if v is not None})
        return url_for(endpoint, **params)

    app.jinja_env.globals['url_with'] = url_with

    def _masters():
        from .routes.admin import MASTERS
        return MASTERS

    def _direct():
        from .security import direct_entry_allowed
        try:
            return direct_entry_allowed()
        except Exception:
            return False

    def _font_css():
        from .constants import UI_FONTS
        try:
            f = UI_FONTS.get(dbm.get_setting("ui_font") or "default")
        except Exception:
            f = None
        return (":root{--sans:%s;--serif:%s}" % (f[1], f[2])) if f and f[1] else ""

    @app.context_processor
    def inject():
        from .security import can_asset as _ca
        return dict(csp_nonce=getattr(g, "csp_nonce", ""), can_asset=_ca, app_name=APP_NAME, brand_name=dbm.get_setting("brand_name") or APP_NAME, app_version=APP_VERSION, can=can, csrf_token=csrf_token,
                    user=getattr(g, "user", None), roles=role_labels(), org_name=dbm.get_setting("org_name"),
                    conditions=CONDITIONS, statuses=STATUSES, direct_entry=_direct(), masters=_masters(), font_css=_font_css())

    @app.template_filter("money")
    def money(v):
        try:
            return "{:,.2f}".format(float(v or 0))
        except (TypeError, ValueError):
            return "0.00"

    @app.template_filter("nz")
    def nz(v):
        return "" if v is None else v

    @app.template_filter("warranty_status")
    def warranty_status(expiry):
        """'With Warranty' while the warranty expiry date is today or later, 'Out of Warranty' after it,
        and None (nothing shown) when the asset has no valid warranty date."""
        v = str(expiry or "").strip()[:10]
        try:
            datetime.strptime(v, "%Y-%m-%d")
        except ValueError:
            return None
        return "With Warranty" if v >= dbm.today() else "Out of Warranty"

    @app.after_request
    def sync_after_change(resp):
        """Any successful change may alter an asset's condition; keep the disposal candidate list in step."""
        try:
            if request.method == "POST" and resp.status_code < 400 and getattr(g, "user", None) is not None:
                from .services import disposal as dsvc
                dsvc.sync_candidates(dbm.get_db())
        except Exception as e:  # never turn a successful save into an error page
            app.logger.warning("candidate sync failed: %s", e)
        return resp

    @app.after_request
    def headers(resp):
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "SAMEORIGIN"
        resp.headers["Referrer-Policy"] = "same-origin"
        resp.headers["Permissions-Policy"] = "camera=(self), microphone=(), geolocation=(), payment=()"
        resp.headers["Cross-Origin-Opener-Policy"] = "same-origin"
        if request.is_secure and (not app.config.get("BEHIND_PROXY") or app.config.get("PUBLIC_HOST")):
            resp.headers["Strict-Transport-Security"] = "max-age=31536000"
        nonce = getattr(g, "csp_nonce", "")
        resp.headers["Content-Security-Policy"] = ("default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; "
                                                   "script-src 'self'%s; connect-src 'self'; worker-src 'self'; manifest-src 'self'; media-src 'self' blob:; "
                                                   "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'self'" % (" 'nonce-%s'" % nonce if nonce else ""))
        if request.endpoint != "static":
            resp.headers["Cache-Control"] = "no-store"
        else:
            resp.headers["Cache-Control"] = "no-cache"      # always re-check; an unchanged file costs a 304, a changed one is never served stale
        return resp

    @app.url_defaults
    def _version_static(endpoint, values):
        """Stylesheets and scripts are requested as app.css?v=<file time>, so a browser can never pair a new page with an old, cached stylesheet."""
        if endpoint == "static" and "v" not in values and values.get("filename"):
            try:
                values["v"] = int(os.path.getmtime(os.path.join(app.static_folder, values["filename"])))
            except (OSError, TypeError):
                pass

    def err(code, title, msg):
        if request.path.startswith("/api/") or request.accept_mimetypes.best == "application/json":
            return jsonify(error=msg), code
        if getattr(g, "user", None) is None:
            from markupsafe import escape
            return ("<!doctype html><meta charset=utf-8><title>%s</title><body style='font-family:Segoe UI,sans-serif;max-width:560px;margin:4rem auto'>"
                    "<h1>%s</h1><p>%s</p><p><a href='/login'>Go to sign in</a></p>" % (escape(title), escape(title), escape(msg))), code
        return render_template("error.html", code=code, title=title, msg=msg), code

    @app.errorhandler(400)
    def e400(e): return err(400, "Request could not be processed", getattr(e, "description", "Bad request."))
    @app.errorhandler(401)
    def e401(e): return err(401, "Sign in required", "Please sign in to continue.")
    @app.errorhandler(403)
    def e403(e):
        who = role_labels().get(g.user["role"], "your role") if getattr(g, "user", None) else "your role"
        return err(403, "Not allowed", "%s accounts cannot do that here. If you need it for your work, ask your administrator to change your role or grant you access to this inventory. "
                                       "(The attempt was recorded.)" % who)
    @app.errorhandler(404)
    def e404(e): return err(404, "Page not found", "We couldn't find what you were looking for.")
    @app.errorhandler(413)
    def e413(e): return err(413, "File too large", "The uploaded files are too large (limit 40 MB per request).")

    @app.errorhandler(Exception)
    def e500(e):
        from werkzeug.exceptions import HTTPException
        if isinstance(e, HTTPException):
            return err(e.code, e.name, e.description)
        import uuid
        ref = uuid.uuid4().hex[:8].upper()
        app.logger.exception("Unhandled error on %s [ref %s]", request.path, ref)
        try:                          # feeds the health dashboard's "application errors" panel (own connection: the request's may be mid-rollback)
            _d = dbm.open_standalone(app)
            try:
                _d.run("INSERT INTO app_errors(ts,ref,method,path,username,error_type,message) VALUES(?,?,?,?,?,?,?)",
                       (dbm.now(), ref, request.method, request.path[:200], (g.user["username"] if getattr(g, "user", None) else None), type(e).__name__, str(e)[:300]))
            finally:
                _d.conn.close()
        except Exception:
            pass
        msg = "Something went wrong and the action was not completed. No data was lost. If this keeps happening, contact your administrator (see logs/server.log)."
        if "locked" in str(e).lower():
            msg = "The database is busy right now. Please try again in a moment."
        return err(500, "Something went wrong", msg + " Reference: %s" % ref)

    return app
