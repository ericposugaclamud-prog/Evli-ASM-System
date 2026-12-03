"""Role- and department-aware dashboards. Every figure is computed under the signed-in user's access scope (add_scope), so a dashboard can never
show more than the person may open. Each KPI card links to the matching filtered list. Reports are NOT duplicated here (they live in Reports)."""
import datetime
from urllib.parse import quote

from ..constants import INACTIVE_STATUSES
from ..db import get_setting
from ..security import add_scope, can, unrestricted
from . import assets as asvc

LIVE = "a.archived=0 AND a.status NOT IN (%s)" % ",".join("'%s'" % s for s in INACTIVE_STATUSES)

DEPT_FLAVOURS = (("engineering", ("engineer", "maintenance", "facilit")), ("housekeeping", ("housekeep", "laundry")),
                 ("it", ("information tech", "it dept", "i.t.")), ("finance", ("financ", "account", "audit", "budget")))
TITLES = {"admin": "Administration overview", "purchasing": "Purchasing", "property": "Property and inventory", "approver": "Approvals", "inspector": "Inspections and audit",
          "department": "Department inventory", "engineering": "Engineering", "housekeeping": "Housekeeping", "it": "Information technology", "finance": "Finance", "viewer": "Inventory overview"}


def kind_of(u, dept_name=""):
    role = u["role"]
    if role in ("super_admin", "admin"):
        return "admin"
    if role == "purchasing_officer":
        return "purchasing"
    if role in ("officer", "inventory_officer"):
        return "property"
    if role == "approver":
        return "approver"
    if role == "inspector":
        return "inspector"
    if role == "viewer":
        return "viewer"
    n = (dept_name or "").lower()
    if n == "it":
        return "it"
    for key, words in DEPT_FLAVOURS:
        if any(w in n for w in words):
            return key
    return "department"


def _k(label, value, href=None, tone="", hint=""):
    return dict(label=label, value=value, href=href, tone=tone, hint=hint)


def _money(v):
    return "{:,.0f}".format(v or 0)


def _tbl(title, cols, rows, more=None, empty="Nothing to show."):
    return dict(type="table", title=title, cols=cols, rows=rows, more=more, empty=empty)


def _list(title, items, more=None, empty="Nothing to show."):
    return dict(type="list", title=title, items=items, more=more, empty=empty)


def _bars(title, items, href_fn=None, more=None):
    return dict(type="bars", title=title, items=[(n, c, href_fn(n) if href_fn else None) for n, c in items], more=more, empty="No data yet.")


COND_BUCKETS = (("Excellent or new", ("New", "Excellent"), "blue"), ("Good", ("Good",), "olive"), ("Fair", ("Fair",), "gold"), ("Poor or worse", ("Poor", "Damaged", "Unserviceable"), "brick"))


def _insights(d, W, p, A, total, due_live):
    """Read-only summaries for the dashboard charts. Same access scope (W, p) as every KPI, so nothing outside the person's scope can appear.
    Display only: a failure here returns {} and the dashboard still renders."""
    try:
        counts = {}
        for r in d.all("SELECT a.condition, COUNT(*) FROM assets a WHERE %s AND %s GROUP BY a.condition" % (W, LIVE), p):
            counts[r[0]] = r[1]
        conds, acc, stops = [], 0.0, []
        for label, members, tone in COND_BUCKETS:
            n = sum(counts.get(m, 0) for m in members)
            pct = (n * 100.0 / total) if total else 0.0
            conds.append(dict(label=label, count=n, pct=int(round(pct)), tone=tone))
            if n:
                stops.append("var(--ch-%s) %.2f%% %.2f%%" % (tone, acc, acc + pct))
            acc += pct
        gradient = "conic-gradient(%s)" % ", ".join(stops) if stops else ""
        good = sum(c["count"] for c in conds[:2])
        status_mix = [dict(label=r[0] or "Not set", count=r[1], href=A + "status=" + quote(r[0] or ""))
                      for r in d.all("SELECT a.status, COUNT(*) FROM assets a WHERE %s AND %s GROUP BY a.status ORDER BY 2 DESC LIMIT 6" % (W, LIVE), p)]
        depts = []
        for r in d.all("SELECT dp.id, dp.name, COUNT(*), COALESCE(SUM(COALESCE(a.acquisition_cost,a.purchase_cost,0)),0), "
                       "SUM(CASE WHEN a.condition IN ('Poor','Damaged','Unserviceable') OR a.status='Missing' THEN 1 ELSE 0 END) "
                       "FROM assets a LEFT JOIN departments dp ON dp.id=a.department_id WHERE %s AND %s GROUP BY dp.id, dp.name ORDER BY 3 DESC LIMIT 8" % (W, LIVE), p):
            depts.append(dict(name=r[1] or "No department", count=r[2], value=_money(r[3]), attn=r[4] or 0, href=(A + "department_id=%d" % r[0]) if r[0] else A))
        top = max([x["count"] for x in depts] or [1])
        for x in depts:
            x["share"] = int(round(x["count"] * 100.0 / top))
        coverage = max(0, min(100, int(round((total - due_live) * 100.0 / total)))) if total else None
        return dict(conditions=conds, gradient=gradient, health_pct=int(round(good * 100.0 / total)) if total else None, status_mix=status_mix, departments=depts,
                    coverage=coverage, due=due_live, total=total)
    except Exception:           # charts are an extra; the figures and lists above are unaffected
        return {}


def build(d, u):
    from ..routes.approvals import _visible_clause
    dept_name = d.val("SELECT name FROM departments WHERE id=?", (u["department_id"],)) if u["department_id"] else ""
    kind = kind_of(u, dept_name)
    w, p = ["a.archived=0"], []
    add_scope(w, p, "a")
    W = " AND ".join(w)
    cnt = lambda x="1=1", q=(): d.val("SELECT COUNT(*) FROM assets a WHERE " + W + " AND " + x, p + list(q)) or 0
    P = asvc.pending_sql()
    A = "/assets?"
    total = cnt(LIVE)
    value = d.val("SELECT COALESCE(SUM(COALESCE(acquisition_cost,purchase_cost,0)),0) FROM assets a WHERE %s AND %s" % (W, LIVE), p)
    damaged = cnt("a.condition IN ('Damaged','Unserviceable') AND " + LIVE)
    poor = cnt("a.condition='Poor' AND " + LIVE)
    missing = cnt("a.status IN ('Missing','Lost')")
    overdue = cnt(P)
    maint = cnt("a.status IN ('Under Maintenance','For Repair')")
    vis, vp = _visible_clause()
    pend_appr = d.val("SELECT COUNT(*) FROM approvals WHERE status='Pending' AND " + vis, vp) or 0
    mine_waiting = d.val("SELECT COUNT(*) FROM approvals WHERE status='Pending' AND requested_by_id=?", (u["id"],)) or 0
    pend_disp = d.val("SELECT COUNT(*) FROM disposal_requests r JOIN assets a ON a.id=r.asset_id WHERE r.status='Pending Approval' AND " + W, p) or 0
    mismatch = d.val("SELECT COUNT(*) FROM room_expected x JOIN assets a ON a.id=x.asset_id WHERE a.archived=0 AND a.status NOT IN ('Retired','Disposed') AND (a.room_id IS NOT x.room_id OR a.status IN ('Missing','Lost')) AND " + W, p) or 0
    k, panels = [], []

    appr_rows = d.all("SELECT id, ref_no, title, requested_by, requested_at FROM approvals WHERE status='Pending' AND " + vis + " AND requested_by_id<>? ORDER BY id LIMIT 6", vp + [u["id"]])
    approvals_panel = _tbl("Waiting for your decision", ["Ref", "Request", "From"], [[dict(text=r["ref_no"], href="/approvals/%d" % r["id"]), r["title"], r["requested_by"]] for r in appr_rows],
                           "/approvals", "No approvals are waiting for you.") if can("approvals") else None
    overdue_rows = d.all("SELECT a.asset_id, a.name, a.last_inspection_date FROM assets a WHERE %s AND %s AND %s ORDER BY a.last_inspection_date IS NOT NULL, a.last_inspection_date LIMIT 6" % (W, LIVE, P), p)
    overdue_panel = _tbl("Inspections due", ["Asset", "Last inspected"], [[dict(text="%s  %s" % (r["asset_id"], r["name"]), href="/assets/%s" % r["asset_id"]), r["last_inspection_date"] or "Never"] for r in overdue_rows],
                         A + "inspection=pending", "Everything is inspected on time.")
    problem_rows = d.all("SELECT a.asset_id, a.name, a.condition, a.status FROM assets a WHERE %s AND %s AND (a.condition IN ('Damaged','Unserviceable') OR a.status IN ('Missing','Lost')) ORDER BY a.updated_at DESC LIMIT 6" % (W, "a.archived=0"), p)
    problems_panel = _tbl("Damaged or missing", ["Asset", "Condition", "Status"], [[dict(text="%s  %s" % (r["asset_id"], r["name"]), href="/assets/%s" % r["asset_id"]), r["condition"], r["status"]] for r in problem_rows],
                          A + "condition=Damaged,Unserviceable", "No damaged or missing assets.")

    if kind == "admin":
        from . import dataquality as dq
        from .common import ttl_cached
        from flask import current_app as _app
        _cards, dqs = ttl_cached(("dq-admin", _app.config["DB_PATH"]), 60, lambda: dq.counts(d))      # the score changes slowly; the detail pages are always live
        alerts = d.val("SELECT COUNT(*) FROM security_events WHERE needs_review=1 AND resolved_at IS NULL") or 0
        fails = d.val("SELECT COUNT(*) FROM security_events WHERE event_type='login_failure' AND ts>=datetime('now','-1 day')") or 0
        from . import backup as bk
        from flask import current_app
        st = bk.status(current_app)
        k = [_k("Active assets", total, A, "", "Property-wide"), _k("Asset value", _money(value), None), _k("Waiting approvals", pend_appr, "/approvals", "warn" if pend_appr else ""),
             _k("Open security alerts", alerts, "/admin/security#alerts", "bad" if alerts else ""), _k("Failed sign-ins (24h)", fails, "/admin/security?type=login_failure", "warn" if fails > 10 else ""),
             _k("Data quality", "%s%%" % dqs["score"], "/quality", "warn" if dqs["score"] < 90 else ""),
             _k("Backup", "Overdue" if st["overdue"] else ("OK" if st["last_ok"] else "None"), "/admin/backups", "bad" if st["overdue"] else ""),
             _k("Damaged / unserviceable", damaged, A + "condition=Damaged,Unserviceable", "warn" if damaged else ""), _k("Missing room equipment", mismatch, "/rooms", "warn" if mismatch else "")]
        ev = d.all("SELECT ts, event_type, severity, username, detail FROM security_events WHERE severity IN ('medium','high','critical') ORDER BY id DESC LIMIT 6")
        panels = [approvals_panel, _tbl("Recent security events", ["When", "Event", "Account"], [[e["ts"][5:16], dict(text=e["event_type"].replace("_", " "), href="/admin/security#events"), e["username"] or "-"] for e in ev], "/admin/security"),
                  _bars("Assets by department", [(r[0] or "No department", r[1]) for r in d.all("SELECT dp.name, COUNT(*) FROM assets a LEFT JOIN departments dp ON dp.id=a.department_id WHERE %s AND %s GROUP BY dp.name ORDER BY 2 DESC LIMIT 8" % (W, LIVE), p)],
                        lambda n: A + "department_id=%s" % (d.val("SELECT id FROM departments WHERE name=?", (n,)) or "")),
                  problems_panel]
    elif kind == "purchasing":
        pw = "purchase_id IS NOT NULL"
        k = [_k("Purchases recorded", d.val("SELECT COUNT(*) FROM purchases") or 0, "/purchases"),
             _k("Awaiting a department", cnt("a.purchase_id IS NOT NULL AND a.room_id IS NULL AND a.location_id IS NULL AND " + LIVE), A + "purchase=unassigned", "warn"),
             _k("Spend this month", _money(d.val("SELECT COALESCE(SUM(total_cost),0) FROM purchases WHERE substr(purchase_date,1,7)=strftime('%Y-%m','now')") or 0), "/purchases"),
             _k("Items received (30 days)", cnt("a.purchase_id IS NOT NULL AND a.created_at>=date('now','-30 days')"), "/receiving"),
             _k("Warranty ending soon", cnt("a.warranty_expiry IS NOT NULL AND a.warranty_expiry<>'' AND date(a.warranty_expiry) BETWEEN date('now') AND date('now','+60 days')"), A + "warranty=soon")]
        rows = d.all("SELECT id, purchase_no, supplier, purchase_date, total_cost FROM purchases ORDER BY id DESC LIMIT 6") if can("purchase_view") else []
        panels = [_tbl("Recent purchases", ["Purchase", "Supplier", "Date", "Total"], [[dict(text=r["purchase_no"], href="/purchases/%d" % r["id"]), r["supplier"] or "-", r["purchase_date"] or "-", _money(r["total_cost"])] for r in rows], "/purchases"), approvals_panel]
    elif kind == "approver":
        k = [_k("Waiting for me", d.val("SELECT COUNT(*) FROM approvals WHERE status='Pending' AND " + vis + " AND requested_by_id<>?", vp + [u["id"]]) or 0, "/approvals", "warn"),
             _k("Disposal requests to decide", pend_disp, "/disposal/requests?status=Pending+Approval", "warn" if pend_disp else ""), _k("My requests waiting", mine_waiting, "/approvals?tab=mine"),
             _k("Decided by me (30 days)", d.val("SELECT COUNT(*) FROM approvals WHERE decided_by_id=? AND decided_at>=date('now','-30 days')", (u["id"],)) or 0, "/approvals?tab=history")]
        dr = d.all("SELECT r.id, r.request_no, a.asset_id, a.name, r.requested_by FROM disposal_requests r JOIN assets a ON a.id=r.asset_id WHERE r.status='Pending Approval' AND " + W + " ORDER BY r.id LIMIT 6", p)
        panels = [approvals_panel, _tbl("Disposal requests", ["Request", "Asset", "From"], [[dict(text=r["request_no"], href="/disposal/%d" % r["id"]), r["name"], r["requested_by"]] for r in dr], "/disposal/requests?status=Pending+Approval")]
    elif kind == "inspector":
        k = [_k("Due for inspection", overdue, A + "inspection=pending", "warn" if overdue else ""), _k("Never verified", cnt("a.last_inspection_date IS NULL AND " + LIVE), A + "inspection=never"),
             _k("Inspected (30 days)", d.val("SELECT COUNT(*) FROM inspections i JOIN assets a ON a.id=i.asset_id WHERE i.inspection_date>=date('now','-30 days') AND " + W, p) or 0, "/inspections"),
             _k("Reported missing", missing, A + "status=Missing,Lost", "bad" if missing else ""), _k("Damaged", damaged, A + "condition=Damaged,Unserviceable", "warn" if damaged else ""),
             _k("Data quality findings", "Open", "/quality") if can("quality") else None]
        k = [x for x in k if x]
        ins = d.all("SELECT i.id, i.report_no, a.asset_id, a.name, i.inspection_date, i.verification FROM inspections i JOIN assets a ON a.id=i.asset_id WHERE " + W + " ORDER BY i.id DESC LIMIT 6", p)
        panels = [overdue_panel, _tbl("Recent inspections", ["Report", "Asset", "Result"], [[dict(text=r["report_no"], href="/inspections/%d" % r["id"]), r["name"], r["verification"]] for r in ins], "/inspections"), problems_panel]
    elif kind == "viewer":
        k = [_k("Active assets", total, A), _k("Asset value", _money(value)), _k("Damaged", damaged, A + "condition=Damaged,Unserviceable"), _k("Under maintenance", maint, A + "status=Under Maintenance,For Repair")]
        panels = [_bars("Assets by status", [(r[0], r[1]) for r in d.all("SELECT a.status, COUNT(*) FROM assets a WHERE %s GROUP BY a.status ORDER BY 2 DESC" % W, p)], lambda n: A + "status=" + n)]
    else:   # property officers, inventory officers and every department role (with a department flavour)
        scoped_dept = "?department_id=%d" % u["department_id"] if (u["department_id"] and not unrestricted()) else ""
        k = [_k("Active assets", total, A), _k("Waiting approvals", pend_appr, "/approvals", "warn" if pend_appr else ""), _k("Inspections due", overdue, A + "inspection=pending", "warn" if overdue else ""),
             _k("Damaged / unserviceable", damaged, A + "condition=Damaged,Unserviceable", "warn" if damaged else ""), _k("Missing", missing, A + "status=Missing,Lost", "bad" if missing else "")]
        panels = [approvals_panel, overdue_panel, problems_panel]
        if kind == "property":
            k.insert(1, _k("Asset value", _money(value)))
            k.append(_k("Missing room equipment", mismatch, "/rooms", "warn" if mismatch else ""))
            k.append(_k("Disposal candidates", d.val("SELECT COUNT(*) FROM assets a WHERE %s AND a.condition IN ('Poor','Damaged','Unserviceable') AND %s" % (W, LIVE), p) or 0, "/disposal", ""))
            k.append(_k("New stock awaiting a department", cnt("a.purchase_id IS NOT NULL AND a.room_id IS NULL AND a.location_id IS NULL AND " + LIVE), A + "purchase=unassigned", "warn"))
        elif kind == "engineering":
            k = [_k("Active assets", total, A), _k("Under maintenance / repair", maint, A + "status=Under Maintenance,For Repair", "warn" if maint else ""), _k("Maintenance due", d.val("SELECT COUNT(*) FROM maintenance m JOIN assets a ON a.id=m.asset_id WHERE m.status IN ('Scheduled','In Progress') AND date(m.maint_date)<=date('now','+%d days') AND %s" % (int(get_setting("maintenance_reminder_days", 30)), W), p) or 0, "/maintenance", "warn"),
                 _k("Warranty ending soon", cnt("a.warranty_expiry IS NOT NULL AND a.warranty_expiry<>'' AND date(a.warranty_expiry) BETWEEN date('now') AND date('now','+60 days')"), A + "warranty=soon"), _k("Damaged / unserviceable", damaged, A + "condition=Damaged,Unserviceable", "warn" if damaged else ""), _k("Inspections due", overdue, A + "inspection=pending")]
            mr = d.all("SELECT m.id, m.maint_no, a.asset_id, a.name, m.maint_date, m.status FROM maintenance m JOIN assets a ON a.id=m.asset_id WHERE m.status IN ('Scheduled','In Progress') AND " + W + " ORDER BY m.maint_date LIMIT 6", p)
            panels = [_tbl("Maintenance queue", ["Job", "Asset", "Due"], [[dict(text=r["maint_no"], href="/maintenance"), r["name"], r["maint_date"] or "-"] for r in mr], "/maintenance"), approvals_panel, problems_panel]
        elif kind == "housekeeping":
            rm = d.val("SELECT COUNT(*) FROM rooms WHERE active=1") or 0
            k = [_k("Rooms", rm, "/rooms"), _k("Room items out of place or missing", mismatch, "/rooms", "warn" if mismatch else ""), _k("Room equipment", cnt("a.room_id IS NOT NULL AND " + LIVE), A + "show_archived=0"),
                 _k("Damaged / unserviceable", damaged, A + "condition=Damaged,Unserviceable", "warn" if damaged else ""), _k("Inspections due", overdue, A + "inspection=pending", "warn" if overdue else "")]
            panels = [overdue_panel, problems_panel, approvals_panel]
        elif kind == "it":
            comp = "(a.cpu IS NOT NULL AND a.cpu<>'')"
            k = [_k("Computers and devices", cnt(comp + " AND " + LIVE), A + "q=laptop"), _k("Without a custodian", cnt("a.employee_id IS NULL AND TRIM(COALESCE(a.custodian,''))='' AND a.room_id IS NULL AND " + LIVE), "/quality/no_custodian" if can("quality") else A, "warn"),
                 _k("Warranty ending soon", cnt("a.warranty_expiry IS NOT NULL AND a.warranty_expiry<>'' AND date(a.warranty_expiry) BETWEEN date('now') AND date('now','+60 days')"), A + "warranty=soon"), _k("Damaged / unserviceable", damaged, A + "condition=Damaged,Unserviceable", "warn" if damaged else ""), _k("Inspections due", overdue, A + "inspection=pending")]
            panels = [overdue_panel, problems_panel, approvals_panel]
        elif kind == "finance":
            k = [_k("Asset value", _money(value)), _k("Active assets", total, A), _k("Disposal requests pending", pend_disp, "/disposal/requests?status=Pending+Approval", "warn" if pend_disp else ""),
                 _k("Poor / damaged (write-off risk)", poor + damaged, A + "condition=Poor,Damaged,Unserviceable", "warn" if poor + damaged else ""), _k("Missing or lost", missing, A + "status=Missing,Lost", "bad" if missing else "")]
            top = d.all("SELECT a.asset_id, a.name, COALESCE(a.acquisition_cost,a.purchase_cost,0) AS c FROM assets a WHERE %s AND %s ORDER BY c DESC LIMIT 6" % (W, LIVE), p)
            panels = [_tbl("Highest-value assets", ["Asset", "Cost"], [[dict(text="%s  %s" % (r["asset_id"], r["name"]), href="/assets/%s" % r["asset_id"]), _money(r["c"])] for r in top], A), approvals_panel, problems_panel]
    # Action-oriented recommendations are derived from the same permission-scoped figures as the KPIs.
    recommendations = []
    if overdue:
        recommendations.append(dict(title="Schedule overdue inspections", detail="%d asset(s) need verification." % overdue, href=A + "inspection=pending", priority="high"))
    if damaged or poor:
        candidates = damaged + poor
        recommendations.append(dict(title="Review damaged and poor-condition assets", detail="%d asset(s) may need repair, replacement, or disposal assessment." % candidates, href=A + "condition=Damaged,Poor,Unserviceable", priority="high"))
    if mismatch:
        recommendations.append(dict(title="Reconcile room inventory", detail="%d room item(s) do not match the expected room assignment." % mismatch, href="/rooms", priority="medium"))
    if pend_appr and can("approvals"):
        recommendations.append(dict(title="Process pending approvals", detail="%d request(s) are waiting for a decision." % pend_appr, href="/approvals", priority="medium"))
    if missing:
        recommendations.append(dict(title="Investigate missing or lost assets", detail="%d asset(s) are marked missing or lost." % missing, href=A + "status=Missing,Lost", priority="high"))
    if not recommendations:
        recommendations.append(dict(title="Keep records current", detail="No urgent issues are currently flagged. Continue routine inspections and asset verification.", href="/assets", priority="low"))
    due_live = cnt("%s AND %s" % (LIVE, P))
    today = datetime.date.today()
    hour = datetime.datetime.now().hour
    return dict(kind=kind, title=TITLES.get(kind, "Dashboard"), dept=dept_name, kpis=k, panels=[x for x in panels if x], mine_waiting=mine_waiting, recommendations=recommendations[:4],
                insights=_insights(d, W, p, A, total, due_live), today="%s, %d %s" % (today.strftime("%A"), today.day, today.strftime("%B %Y")),
                greeting="Good morning" if hour < 12 else ("Good afternoon" if hour < 18 else "Good evening"))
