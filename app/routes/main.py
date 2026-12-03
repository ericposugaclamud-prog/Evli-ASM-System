import io

from flask import (Blueprint, Response, abort, current_app, g, jsonify, redirect, render_template, request,
                   send_from_directory, url_for)

from .. import qr
from ..db import get_db, get_setting, today, now
from ..netutil import lan_ips, primary_ip
from ..security import perm_required, require_asset
from ..services import assets as asvc
from ..services.files import attachments_for

bp = Blueprint("main", __name__)


def _host_of(url):
    return url.split("://", 1)[-1].split("/", 1)[0].rsplit(":", 1)[0]


def _origin(host):
    """scheme://host[:port] as people reach this server: https (default port left out) behind Caddy, plain http otherwise."""
    cfg = current_app.config
    if cfg.get("BEHIND_PROXY"):
        port = int(cfg.get("PUBLIC_PORT") or 443)
        return "https://%s" % host if port == 443 else "https://%s:%d" % (host, port)
    port = cfg["PORT"]
    return "http://%s" % host if port == 80 else "http://%s:%s" % (host, port)


def qr_base_url():
    """Address written into QR codes. It follows the IP address this server computer has RIGHT NOW:
    1. a saved override is used only if it is a name (not an IP) or an IP that still belongs to this computer;
    2. the system name chosen in SETUP_HTTPS (public domain or private name such as evli.asm.system; always https://..., what people see when they scan);
    3. otherwise the address the browser used to reach the server, if that is one of this computer's addresses;
    4. otherwise the best detected address.
    With secure HTTPS switched on the address is https://... ; tags printed earlier (http://ip:8080/...) keep working because that
    port now forwards to the secure address."""
    import re as _re
    ips = lan_ips()
    base = (get_setting("base_url") or "").strip().rstrip("/")
    origin = current_app.config.get("QR_ORIGIN") or ""
    if not origin and current_app.config.get("BEHIND_PROXY") and current_app.config.get("PUBLIC_HOST"):
        origin = "https://%s" % current_app.config["PUBLIC_HOST"]
    ip_mode = get_setting("qr_address_mode", "auto") == "ip"
    if ip_mode:
        origin = ""                         # "Server IP address" mode: tags never depend on a name (DNS) being known to the phone
    if base:
        h = _host_of(base)
        is_ip = bool(_re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", h))
        if ip_mode and not is_ip:
            pass                      # a saved name is ignored in IP mode
        elif origin and is_ip:
            pass                      # the chosen system name replaces an old IP-based override
        elif not is_ip or h in ips or h.startswith("127."):
            return base
    if origin:
        return origin                       # the system name chosen in SETUP_HTTPS, always https
    try:
        h = request.host.rsplit(":", 1)[0]
        if h in ips:
            return _origin(h)
    except RuntimeError:
        pass
    ip = (primary_ip() if ip_mode else None) or (ips[0] if ips else None)
    if ip:
        return _origin(ip)
    return request.host_url.rstrip("/")


def asset_url(a):
    return "%s/asset/%s" % (qr_base_url(), a["asset_id"])


def attention_items():
    """What needs this user's attention (computed once per request: the bell and the dashboard share it)."""
    if getattr(g, "_attention", None) is None:
        try:
            from ..services import guidance
            g._attention = guidance.todo_items(get_db()) if getattr(g, "user", None) else []
        except Exception as e:                 # the bell must never break a page, but the reason is logged
            current_app.logger.warning("attention list failed: %s", e)
            g._attention = []
    return g._attention


@bp.app_context_processor
def helpers():
    def unread_notifications():
        from ..services import notifications as nf
        return nf.unread_count()

    def pending_approvals():
        from .approvals import _visible_clause
        if not g.get("user"):
            return 0
        vis, vp = _visible_clause()
        return get_db().val("SELECT COUNT(*) FROM approvals WHERE status='Pending' AND " + vis, vp) or 0
    def session_idle_seconds():
        try:
            return max(60, int(float(get_setting("session_minutes", 60)) * 60))
        except (TypeError, ValueError):
            return 3600
    return dict(session_idle_seconds=session_idle_seconds, asset_url=asset_url, attention_count=lambda: len(attention_items()), unread_notifications=unread_notifications, pending_approvals=pending_approvals)


@bp.route("/")
def dashboard():
    """Role- and department-aware dashboard (see services/dashboards.py). Detailed reporting lives in the Reports module, not here."""
    from ..services import dashboards
    from ..services import notifications as nf
    d = get_db()
    model = dashboards.build(d, g.user)
    notes = d.all("SELECT id, title, severity, created_at, link FROM notifications WHERE user_id=? AND read_at IS NULL ORDER BY id DESC LIMIT 5", (g.user["id"],))
    return render_template("dashboard.html", m=model, attention=attention_items()[:6], notes=notes, unread=nf.unread_count())


@bp.route("/search")
def search():
    q = (request.args.get("q") or "").strip()
    d = get_db()
    if q:
        a = asvc.find_asset(d, asvc.extract_asset_key(q))
        if a:
            return redirect(url_for("assets.detail", key=a["asset_id"]))
    return redirect(url_for("assets.listing", q=q))


@bp.route("/asset/<path:key>")
def asset_lookup(key):
    """Target of QR codes: opens the asset record (login required)."""
    d = get_db()
    a = asvc.find_asset(d, key)
    if not a:
        from ..security import note_hidden_asset
        note_hidden_asset(d, key)
        return render_template("error.html", code=404, title="Asset not found",
                               msg="No asset matches '%s'. It may have been mistyped or the tag is from another system." % key), 404
    require_asset(a, "view")
    # QR scans are part of the audit trail: who scanned which asset, when, from where
    with d.tx():
        d.run("""INSERT INTO qr_activity(user_id,username,asset_row_id,asset_id,action,previous_values,new_values,location,department,remarks,created_at,ip)
                 VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""", (g.user["id"], g.user["username"], a["id"], a["asset_id"], "QR scan", None, None, "", "", "Opened from a scanned tag or code", now(), request.remote_addr or ""))
    return redirect(url_for("assets.detail", key=a["asset_id"], via="qr"))


@bp.route("/qr/<path:key>.svg")
@perm_required("view")
def qr_svg(key):
    d = get_db()
    a = asvc.find_asset(d, key)
    if not a:
        abort(404)
    require_asset(a, "view")
    return Response(qr.to_svg(asset_url(a), border=2), mimetype="image/svg+xml")


@bp.route("/files/<int:fid>")
def file_get(fid):
    d = get_db()
    f = d.one("SELECT * FROM attachments WHERE id=?", (fid,))
    if not f:
        abort(404)
    from ..security import can, can_asset, unrestricted
    if f["entity_type"] == "purchase":
        from ..security import purchase_visible
        pr = d.one("SELECT * FROM purchases WHERE id=?", (f["entity_id"],))
        if not pr or not purchase_visible(pr):
            abort(404)
    elif not unrestricted():     # a file belongs to an asset, directly or via its inspection / maintenance / disposal record
        owner = {"asset": "SELECT a.* FROM assets a WHERE a.id=?",
                 "inspection": "SELECT a.* FROM inspections i JOIN assets a ON a.id=i.asset_id WHERE i.id=?",
                 "maintenance": "SELECT a.* FROM maintenance m JOIN assets a ON a.id=m.asset_id WHERE m.id=?",
                 "disposal_request": "SELECT a.* FROM disposal_requests r JOIN assets a ON a.id=r.asset_id WHERE r.id=?"}.get(f["entity_type"])
        if not owner or not can_asset(d.one(owner, (f["entity_id"],)), "view"):
            abort(404)
    return send_from_directory(current_app.config["UPLOAD_DIR"], f["stored_name"], as_attachment=not f["is_image"] or request.args.get("dl") == "1",
                               download_name=f["filename"])


@bp.app_context_processor
def inject_theme():
    """System colour chosen in Settings -> available to every template (login page included)."""
    from ..services import theme as th
    t = getattr(g, "_theme", None)
    if t is None:                                  # one settings lookup per request, however many templates are rendered
        try:
            v = {r["key"]: r["value"] for r in get_db().all("SELECT key,value FROM settings WHERE key LIKE 'ui_theme%'")}
            t = th.build(v.get("ui_theme") or th.DEFAULT, v.get("ui_theme_primary"), v.get("ui_theme_dark"), v.get("ui_theme_accent"))
        except Exception as e:                     # error pages must still render, in the default colours
            current_app.logger.warning("theme lookup failed, default colours used: %s", e)
            t = th.build(th.DEFAULT)
        g._theme = t
    return dict(theme_css=t["css"], theme_color=t["color"], theme_pal=t["pal"], theme_c1=t["c1"], theme_c2=t["c2"], theme_c3=t["c3"], theme_ink=t["ink"])


@bp.route("/network-check")
@perm_required("view")
def network_check():
    """Walk-around test: open it on a phone anywhere on the property to see whether tags scanned from that spot would open the system."""
    return render_template("network_check.html", base=qr_base_url(), mode=get_setting("qr_address_mode", "auto"), ips=lan_ips(),
                           port=current_app.config["PORT"])


@bp.route("/scan")
@perm_required("view")
def scan():
    return render_template("scan.html")


@bp.route("/api/lookup")
@perm_required("view")
def api_lookup():
    d = get_db()
    a = asvc.find_asset(d, asvc.extract_asset_key(request.args.get("code", "")))
    if not a:
        return jsonify(found=False), 404
    require_asset(a, "view")
    # Append-only activity record; it records the lookup without exposing fields outside the user's asset scope.
    d.run("""INSERT INTO qr_activity(user_id,username,asset_row_id,asset_id,action,location,department,remarks,created_at,ip)
             VALUES(?,?,?,?,?,?,?,?,?,?)""",
          (g.user["id"], g.user["username"], a["id"], a["asset_id"], "Asset QR lookup",
           a["location"] if "location" in a.keys() else "", a["department"] if "department" in a.keys() else "",
           "QR/manual scan lookup", now(), request.remote_addr or ""))
    return jsonify(found=True, asset_id=a["asset_id"], name=a["name"], url=url_for("assets.detail", key=a["asset_id"]))
