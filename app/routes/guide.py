"""Help, type-ahead search suggestions and the administrator's system-health page."""
import os
import shutil
import sys
from datetime import datetime

from flask import Blueprint, current_app, jsonify, render_template, request

from ..constants import APP_VERSION
from ..db import SCHEMA_VERSION, get_db, get_setting
from ..netutil import lan_ips
from ..security import can, perm_required, scope_sql
from ..services import assets as asvc
from ..services import backup as bk
from ..services import guidance, mail

bp = Blueprint("guide", __name__)


@bp.route("/search/suggest")
def suggest():
    """Type-ahead for the header search. Scoped to what the user may see; at most 8 assets and 4 rooms; needs 2+ characters."""
    q = (request.args.get("q") or "").strip()[:60]
    if len(q) < 2:
        return jsonify(results=[])
    d = get_db()
    like = "%" + q.replace("%", "").replace("_", "") + "%"
    ss, sp = scope_sql("a")
    rows = d.all("""SELECT a.asset_id, a.name, a.serial_no, a.condition, rm.room_no, rm.floor FROM assets a LEFT JOIN rooms rm ON rm.id=a.room_id
        WHERE a.archived=0 AND (a.asset_id LIKE ? OR a.name LIKE ? OR a.serial_no LIKE ? OR a.property_no LIKE ?)""" + ss + " ORDER BY (a.asset_id LIKE ?) DESC, a.name LIMIT 8",
                 [like] * 4 + sp + [q + "%"])
    out = [dict(kind="Asset", label="%s - %s" % (r["asset_id"], r["name"]),
                detail=" | ".join(x for x in (("S/N " + r["serial_no"]) if r["serial_no"] else "", ("Room %s (Floor %s)" % (r["room_no"], r["floor"])) if r["room_no"] else "", r["condition"]) if x),
                url="/assets/" + r["asset_id"]) for r in rows]
    for r in d.all("SELECT id, room_no, floor, building FROM rooms WHERE active=1 AND (room_no LIKE ? OR building LIKE ?) ORDER BY floor, room_no LIMIT 4", (like, like)):
        out.append(dict(kind="Room", label="Room %s" % r["room_no"], detail="Floor %s%s" % (r["floor"], (" - " + r["building"]) if r["building"] else ""), url="/rooms/%d" % r["id"]))
    return jsonify(results=out)


@bp.route("/help")
def help_page():
    return render_template("help.html")


_START = datetime.now()


@bp.route("/admin/health")
@perm_required("health", "settings")
def health():
    from ..services import integrity as ig
    from ..services import health as hs
    d = get_db()
    cfg = current_app.config
    du = shutil.disk_usage(os.path.dirname(cfg["DB_PATH"]))
    size = lambda p: os.path.getsize(p) if os.path.exists(p) else 0
    folder = lambda p: sum(os.path.getsize(os.path.join(r, f)) for r, _d, fs in os.walk(p) for f in fs) if os.path.isdir(p) else 0
    bl = bk.list_backups(current_app)
    from ..services.common import ttl_cached
    checks = ttl_cached(("ig-checks", cfg["DB_PATH"]), 120, lambda: ig.run_checks(d))     # data-integrity scan: repeated at most every 2 minutes
    age = guidance.backup_age_days()
    info = dict(
        version=APP_VERSION, schema=SCHEMA_VERSION, python=sys.version.split()[0], started=_START.strftime("%Y-%m-%d %H:%M"),
        db_path=os.path.basename(cfg["DB_PATH"]), db_mb=size(cfg["DB_PATH"]) / 1048576, wal_mb=size(cfg["DB_PATH"] + "-wal") / 1048576,
        uploads_mb=folder(cfg["UPLOAD_DIR"]) / 1048576, backups_mb=folder(cfg["BACKUP_DIR"]) / 1048576, backups=len(bl),
        last_backup=(bl[0]["mtime"] + " (%d day(s) ago)" % age) if bl else "none",
        disk_free_gb=du.free / 1073741824, disk_total_gb=du.total / 1073741824,
        urls=["http://%s:%s" % (ip, cfg["PORT"]) for ip in lan_ips()],
        counts={k: d.val("SELECT COUNT(*) FROM " + t) for k, t in (("Assets", "assets"), ("Rooms", "rooms"), ("Users (active)", "users WHERE active=1"),
                                                                    ("Audit entries", "audit_log"), ("Room movements", "room_movements"))},
        outbox={r["status"]: r["n"] for r in d.all("SELECT status, COUNT(*) n FROM email_outbox GROUP BY status")},
        email_on=mail.enabled(), integrity=ig.summary(checks),
    )
    rows = hs.checks(current_app, d)
    return render_template("admin/health.html", i=info, checks=rows, overall=hs.overall(rows), tasks=hs.tasks(d),
                           errors=d.all("SELECT * FROM app_errors ORDER BY id DESC LIMIT 10"), runs=d.all("SELECT * FROM backup_runs ORDER BY id DESC LIMIT 8"))
