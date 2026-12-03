"""Mobile / field work: damage & missing reports, offline-draft synchronisation with conflict detection, conflict review, PWA service worker.

Rules that matter:
  * every action is checked on the SERVER for permission and department access (hiding a button is never the control);
  * a scan or a draft can only touch assets the signed-in person may already see;
  * an offline change is applied only when the asset's row `version` still equals the version the phone saw; otherwise it is held as a
    CONFLICT for a person to review - the newer server record is never silently overwritten;
  * reporting damage or loss never disposes of anything.
"""
import json
import os

from flask import Blueprint, Response, abort, current_app, flash, g, jsonify, redirect, render_template, request, send_from_directory, url_for

from ..constants import CONDITIONS, INACTIVE_STATUSES, STATUSES
from ..db import audit, get_db, now
from ..security import can, can_asset, note_hidden_asset, perm_required, require_asset
from ..services import assets as asvc
from ..services import notifications as nf
from ..services.common import clean, to_int
from ..services.files import save_uploads

bp = Blueprint("mobile", __name__)
pwa = Blueprint("pwa", __name__)
KINDS = ("condition", "status", "damage", "missing")
ACTIVE_STATUSES = [x for x in STATUSES if x not in INACTIVE_STATUSES]


# ------------------------------------------------------------------ core: one place that applies a field action
def _qr_log(d, a, action, prev, new, remarks):
    d.run("""INSERT INTO qr_activity(user_id,username,asset_row_id,asset_id,action,previous_values,new_values,location,department,remarks,created_at,ip)
             VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
          (g.user["id"], g.user["username"], a["id"], a["asset_id"], action, json.dumps(prev), json.dumps(new), a["current_location"] if "current_location" in a.keys() else "",
           "", remarks, now(), request.remote_addr or ""))


def can_field_act(a, kind):
    if kind in ("condition", "status", "damage", "missing"):
        return (can("asset_update") and can_asset(a, "update")) or (kind in ("damage", "missing") and can("inspect") and can_asset(a, "inspect"))
    return False


def apply_field_action(d, a, kind, payload, source="Mobile scan", captured_at=None):
    """Caller holds the transaction. Returns a short description. Raises ValueError with a message the person can act on."""
    if kind not in KINDS:
        raise ValueError("Unknown action.")
    if not can_field_act(a, kind):
        raise ValueError("You are not allowed to do this to this asset.")
    if a["archived"] or a["status"] in INACTIVE_STATUSES:
        raise ValueError("%s is %s and can no longer be changed here." % (a["asset_id"], "archived" if a["archived"] else a["status"].lower()))
    text = clean(payload.get("remarks") or payload.get("description"), 1000)
    when = (" (captured offline %s)" % captured_at) if captured_at else ""
    prev, new, sets = {"condition": a["condition"], "status": a["status"]}, {}, {}
    if kind == "condition":
        c = payload.get("condition")
        if c not in CONDITIONS:
            raise ValueError("Choose a valid condition.")
        if c == a["condition"]:
            return "no change"
        sets["condition"] = c
    elif kind == "status":
        st = payload.get("status")
        if st not in ACTIVE_STATUSES:
            raise ValueError("That status cannot be set here. Retiring, disposing or writing off an asset goes through the disposal workflow.")
        if st == a["status"]:
            return "no change"
        sets["status"] = st
    elif kind == "damage":
        if len(text or "") < 5:
            raise ValueError("Describe the damage (at least a few words).")
        if a["condition"] in ("Damaged", "Unserviceable"):
            raise ValueError("%s is already recorded as %s." % (a["asset_id"], a["condition"].lower()))
        sets["condition"] = "Damaged"
    elif kind == "missing":
        if len(text or "") < 5:
            raise ValueError("Say where and when it was last seen (at least a few words).")
        if a["status"] == "Missing":
            raise ValueError("%s is already reported missing." % a["asset_id"])
        sets["status"] = "Missing"
    new = dict(sets)
    d.run("UPDATE assets SET %s, updated_at=?, updated_by=? WHERE id=?" % ",".join("%s=?" % k for k in sets), list(sets.values()) + [now(), g.user["username"], a["id"]])
    label = {"condition": "Condition updated", "status": "Status updated", "damage": "Damage reported", "missing": "Reported missing"}[kind]
    audit(label, "Assets", a["asset_id"], "; ".join("%s: %r -> %r" % (k, prev[k], v) for k, v in sets.items()) + ((" - " + text) if text else "") + " [%s%s]" % (source, when))
    _qr_log(d, a, label, prev, new, (text or "") + when)
    return label


def _after_report(d, a, kind, text):
    """Tell the people who must act (department-scoped). Idempotent per asset+kind+state."""
    fresh = d.one("SELECT id, asset_id, name, department_id, version FROM assets WHERE id=?", (a["id"],))
    link = "/assets/%s" % a["asset_id"]
    if kind == "damage":
        nf.notify_perm("maintenance", "damaged", "Damage reported: %s" % a["asset_id"], "%s - %s. Reported by %s." % (a["name"], text, g.user["full_name"]), link, "warn",
                       ("asset", a["id"]), "dmg-%d-%d" % (a["id"], fresh["version"]), a["department_id"], g.user["id"], d)
    elif kind == "missing":
        nf.notify_perm("inspect", "missing", "Reported missing: %s" % a["asset_id"], "%s - %s. Reported by %s." % (a["name"], text, g.user["full_name"]), link, "bad",
                       ("asset", a["id"]), "mis-%d-%d" % (a["id"], fresh["version"]), a["department_id"], g.user["id"], d)


# ------------------------------------------------------------------ online forms
@bp.route("/assets/<key>/report", methods=["POST"])
def report(key):
    d = get_db()
    a = asvc.find_asset(d, key)
    if not a:
        note_hidden_asset(d, key)
        abort(404)
    require_asset(a, "view")
    kind = request.form.get("kind")
    if kind not in ("damage", "missing", "condition", "status"):
        abort(400)
    if not can_field_act(a, kind):
        abort(403)
    try:
        with d.tx():
            done = apply_field_action(d, a, kind, request.form)
            n, errs = save_uploads(d, request.files.getlist("files"), "asset", a["id"], g.user["username"], "Field report") if request.files else (0, [])
            _after_report(d, a, kind, clean(request.form.get("description") or request.form.get("remarks"), 300))
        for e in errs:
            flash(e, "warn")
        flash("%s for %s%s." % (done, a["asset_id"], " (%d photo(s) attached)" % n if n else ""), "ok")
    except ValueError as e:
        flash(str(e), "error")
    return redirect(url_for("assets.detail", key=a["asset_id"], via="qr"))


@bp.route("/api/asset/<key>/snapshot")
def snapshot(key):
    """What an offline copy needs: identity, current condition/status and the row version it is based on. Only for assets the person may see."""
    d = get_db()
    a = asvc.find_asset(d, key)
    if not a or not can_asset(a, "view"):
        if not a:
            note_hidden_asset(d, key)
        return jsonify(error="No matching asset or access denied."), 404
    return jsonify(asset_id=a["asset_id"], name=a["name"], version=a["version"], condition=a["condition"], status=a["status"], url=url_for("assets.detail", key=a["asset_id"], via="qr"),
                   can=dict(condition=can_field_act(a, "condition"), status=can_field_act(a, "status"), damage=can_field_act(a, "damage"), missing=can_field_act(a, "missing")),
                   saved_at=now())


# ------------------------------------------------------------------ offline synchronisation
@bp.route("/api/sync", methods=["POST"])
def sync():
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("drafts"), list):
        return jsonify(error="Expected {drafts: [...]}"), 400
    d = get_db()
    out = []
    for item in body["drafts"][:50]:
        out.append(_sync_one(d, item if isinstance(item, dict) else {}))
    return jsonify(results=out)


def _sync_one(d, it):
    """One draft, handled ATOMICALLY: duplicate check, access check, version check and the change itself all happen inside a single
    write transaction, so two phones (or a retry) can never both pass the version check and overwrite each other."""
    cid = str(it.get("client_id") or "")[:64]
    kind, key, base = it.get("kind"), str(it.get("asset") or ""), it.get("base_version")
    payload = it.get("payload") if isinstance(it.get("payload"), dict) else {}
    res = lambda status, msg, **kw: dict(client_id=cid, status=status, message=msg, **kw)
    if not cid or kind not in KINDS:
        return res("Rejected", "This draft is not valid.")
    notify_after = None
    with d.tx():
        prior = d.one("SELECT * FROM offline_drafts WHERE client_id=?", (cid,))
        if prior:                                                                # a retry after a lost response: report what happened, change nothing
            if prior["user_id"] != g.user["id"]:
                return res("Rejected", "This draft is not valid.")
            return res(prior["status"], prior["result"] or "", duplicate=True)
        a = asvc.find_asset(d, key)
        if not a or not can_asset(a, "view"):
            return res("Rejected", "The asset was not found or you no longer have access to it.")
        if not isinstance(base, int) or isinstance(base, bool):
            status, msg = "Rejected", "The draft has no version information, so it cannot be checked safely. Redo it online."
        elif a["version"] != base:
            status = "Conflict"
            msg = "The asset changed on the server after your phone saved it. Your change was NOT applied; review it under 'Offline conflicts'."
            audit("Offline draft held (conflict)", "Assets", a["asset_id"], "%s by %s captured %s; server version %s vs draft %s" % (kind, g.user["username"], it.get("captured_at"), a["version"], base))
            notify_after = a
        else:
            try:
                msg = apply_field_action(d, a, kind, payload, "Offline draft", it.get("captured_at"))
                _after_report(d, a, kind, clean(payload.get("description") or payload.get("remarks"), 300))
                status = "Applied"
            except ValueError as e:
                status, msg = "Rejected", str(e)
        _record(d, it, a, status, msg, res, commit=False)
        if notify_after:
            nf.notify([g.user["id"]], "sync", "Offline change needs review: %s" % a["asset_id"], "The record changed while you were offline. Review it before applying.", "/sync/conflicts",
                      "warn", ("asset", a["id"]), "conf-%s" % cid, db=d)
    extra = dict(current=dict(condition=a["condition"], status=a["status"], version=a["version"])) if status == "Conflict" else {}
    return res(status, msg, **extra)


def _record(d, it, a, status, result, res, commit=True):
    d.run("INSERT INTO offline_drafts(client_id,user_id,kind,asset_id,payload,base_version,captured_at,received_at,status,result) VALUES(?,?,?,?,?,?,?,?,?,?)",
          (str(it.get("client_id"))[:64], g.user["id"], it.get("kind"), a["id"], json.dumps(it.get("payload") or {})[:4000], it.get("base_version") if isinstance(it.get("base_version"), int) else None,
           str(it.get("captured_at") or "")[:40], now(), status, result[:500]))


@bp.route("/sync/conflicts")
def conflicts():
    d = get_db()
    rows = d.all("""SELECT o.*, a.asset_id AS aid, a.name, a.condition, a.status AS astatus, a.version, a.updated_by, a.updated_at, a.department_id, u.username AS who
                    FROM offline_drafts o JOIN assets a ON a.id=o.asset_id JOIN users u ON u.id=o.user_id
                    WHERE o.status='Conflict' AND o.resolved_at IS NULL ORDER BY o.id DESC LIMIT 200""")
    mine = [dict(r) for r in rows if r["user_id"] == g.user["id"] or (can("asset_update") and can_asset(asvc.find_asset(d, r["aid"]), "update"))]
    for r in mine:
        r["payload_j"] = json.loads(r["payload"] or "{}")
    return render_template("mobile/conflicts.html", rows=mine)


@bp.route("/sync/<int:oid>/resolve", methods=["POST"])
def resolve_conflict(oid):
    d = get_db()
    o = d.one("SELECT * FROM offline_drafts WHERE id=? AND status='Conflict' AND resolved_at IS NULL", (oid,))
    if not o:
        abort(404)
    a = d.one("SELECT * FROM assets WHERE id=?", (o["asset_id"],))
    if not (o["user_id"] == g.user["id"] or (can("asset_update") and can_asset(a, "update"))) or not can_asset(a, "view"):
        abort(404)
    if request.form.get("decision") == "discard":
        with d.tx():
            d.run("UPDATE offline_drafts SET resolved_by=?, resolved_at=?, result=? WHERE id=?", (g.user["username"], now(), "Discarded after review", oid))
            audit("Offline draft discarded", "Assets", a["asset_id"], "Reviewed by %s" % g.user["username"])
        flash("Discarded. The server record was left as it is.", "ok")
    else:
        try:
            with d.tx():
                done = apply_field_action(d, a, o["kind"], json.loads(o["payload"] or "{}"), "Offline draft, applied after review", o["captured_at"])
                d.run("UPDATE offline_drafts SET resolved_by=?, resolved_at=?, result=? WHERE id=?", (g.user["username"], now(), "Applied after review: " + done, oid))
                audit("Offline draft applied after review", "Assets", a["asset_id"], "Reviewed by %s" % g.user["username"])
            flash("Applied to the current record: %s." % done, "ok")
        except ValueError as e:
            flash(str(e), "error")
    return redirect(url_for("mobile.conflicts"))


# ------------------------------------------------------------------ PWA: service worker + offline page
SW = """
/* EVLI service worker: caches ONLY the public application shell (styles, scripts, icons, offline page). Pages and API answers that contain
   inventory data are never cached here: they always come from the server, so signing out really removes access. */
const CACHE = 'evli-shell-%(v)s';
const SHELL = ['/offline', '/static/css/app.css', '/static/js/app.js', '/static/js/offline.js', '/static/js/qrdecode.js', '/static/js/qrscan.js',
               '/static/img/icon-192.png', '/static/img/favicon.ico', '/static/manifest.webmanifest'];
self.addEventListener('install', e => { e.waitUntil(caches.open(CACHE).then(c => c.addAll(SHELL)).then(() => self.skipWaiting())); });
self.addEventListener('activate', e => { e.waitUntil(caches.keys().then(ks => Promise.all(ks.filter(k => k !== CACHE).map(k => caches.delete(k)))).then(() => self.clients.claim())); });
self.addEventListener('fetch', e => {
  const r = e.request, u = new URL(r.url);
  if (r.method !== 'GET' || u.origin !== location.origin) return;
  if (u.pathname.startsWith('/static/')) { e.respondWith(caches.match(r).then(hit => hit || fetch(r).then(res => { const c = res.clone(); caches.open(CACHE).then(x => x.put(r, c)); return res; }))); return; }
  if (r.mode === 'navigate') { e.respondWith(fetch(r).catch(() => caches.match('/offline'))); }
});
"""


@pwa.route("/sw.js")
def service_worker():
    from ..constants import APP_VERSION
    resp = Response(SW % {"v": APP_VERSION}, mimetype="application/javascript")
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["Service-Worker-Allowed"] = "/"
    return resp


@pwa.route("/offline")
def offline():
    return render_template("mobile/offline.html")
