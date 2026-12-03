"""Disposal candidates and the disposal approval workflow.

Candidates are derived from the asset's recorded condition (Poor / Damaged / Unserviceable) and reconciled into
`disposal_candidates` so the list stays in sync automatically (see sync_candidates, called at start-up and after every
change that can alter a condition). Listing an asset as a candidate NEVER disposes of it: a request must be submitted,
reviewed and approved by an authorised user before the asset status changes.
"""
from datetime import datetime

from ..constants import DISPOSAL_ACTIVE, DISPOSAL_CONDITIONS, INACTIVE_STATUSES
from ..db import audit, next_doc_no, now, today
from . import mail

RECOMMENDED = {
    "Poor": "Monitor and assess repair cost; recommend disposal if repair is not economical.",
    "Damaged": "Recommend disposal, unless a repair assessment shows it is worth repairing.",
    "Unserviceable": "Recommend disposal.",
}
_COND_SQL = ",".join("'%s'" % c for c in DISPOSAL_CONDITIONS)
_INACTIVE_SQL = ",".join("'%s'" % s for s in INACTIVE_STATUSES)
ELIGIBLE_WHERE = "a.condition IN (%s) AND a.archived=0 AND a.status NOT IN (%s)" % (_COND_SQL, _INACTIVE_SQL)


def book_value(cost, acq_date, years):
    """Straight-line book value (no salvage). Returns None when it cannot be determined (no cost/date, or no
    depreciation life configured) - the UI then shows 'not available' instead of inventing a number."""
    try:
        years = float(years or 0)
        if not cost or not acq_date or years <= 0:
            return None
        cost = float(cost)
        if cost != cost or cost in (float("inf"), float("-inf")):
            return None
        age = (datetime.now() - datetime.strptime(acq_date[:10], "%Y-%m-%d")).days / 365.25
        return round(cost * min(1.0, max(0.0, 1 - age / years)), 2)     # never below zero, and never above the purchase cost (future-dated assets)
    except (TypeError, ValueError, OverflowError):
        return None


def sync_candidates(d, source="sync", in_tx=False):
    """Reconcile the candidate list with asset conditions. Idempotent and cheap when nothing changed."""
    need = d.val("""SELECT
        (SELECT COUNT(*) FROM assets a WHERE %s AND NOT EXISTS (SELECT 1 FROM disposal_candidates c WHERE c.asset_id=a.id AND c.resolved_at IS NULL))
      + (SELECT COUNT(*) FROM disposal_candidates c JOIN assets a ON a.id=c.asset_id
           WHERE c.resolved_at IS NULL AND (NOT (%s) OR a.condition<>c.condition))""" % (ELIGIBLE_WHERE, ELIGIBLE_WHERE))
    if not need:
        return 0
    flagged = []

    def work():
        for a in d.all("SELECT a.id, a.asset_id, a.name, a.condition FROM assets a WHERE %s AND NOT EXISTS "
                       "(SELECT 1 FROM disposal_candidates c WHERE c.asset_id=a.id AND c.resolved_at IS NULL) ORDER BY a.id" % ELIGIBLE_WHERE):
            d.run("INSERT INTO disposal_candidates(asset_id,condition,source,flagged_at) VALUES(?,?,?,?)", (a["id"], a["condition"], source, now()))
            audit("Disposal candidate flagged", "Disposal", a["asset_id"], "Condition %s - added to disposal candidates (no action taken)" % a["condition"], user="system", db=d)
            flagged.append(a)
        for c in d.all("""SELECT c.id, c.condition AS old, a.condition, a.status, a.archived, a.asset_id, a.id AS aid FROM disposal_candidates c
                          JOIN assets a ON a.id=c.asset_id WHERE c.resolved_at IS NULL"""):
            if c["archived"] or c["status"] in INACTIVE_STATUSES or c["condition"] not in DISPOSAL_CONDITIONS:
                why = ("Asset %s" % c["status"].lower()) if c["status"] in INACTIVE_STATUSES else ("Asset archived" if c["archived"] else "Condition now %s" % c["condition"])
                d.run("UPDATE disposal_candidates SET resolved_at=?, resolution=? WHERE id=?", (now(), why, c["id"]))
                audit("Disposal candidate cleared", "Disposal", c["asset_id"], why, user="system", db=d)
            elif c["condition"] != c["old"]:
                d.run("UPDATE disposal_candidates SET condition=? WHERE id=?", (c["condition"], c["id"]))
                audit("Disposal candidate updated", "Disposal", c["asset_id"], "Condition %s -> %s" % (c["old"], c["condition"]), user="system", db=d)

    if in_tx:
        work()
    else:
        with d.tx():
            work()
    # notifications after the data is safely written
    if len(flagged) > 5:
        mail.notify("damaged", "%d assets added to disposal candidates" % len(flagged),
                    "\n".join("%s - %s (%s)" % (a["asset_id"], a["name"], a["condition"]) for a in flagged[:60]))
    else:
        for a in flagged:
            ev = "poor" if a["condition"] == "Poor" else "damaged"
            mail.notify(ev, "%s asset: %s" % (a["condition"], a["asset_id"]),
                        "%s (%s) is now recorded as %s and was added to the disposal candidates list.\nNo disposal has been made; "
                        "it needs review and approval." % (a["name"], a["asset_id"], a["condition"]))
    return len(flagged)


CANDIDATE_SQL = """
SELECT a.*, c.name AS category, e.full_name AS accountable, dp.name AS department, l.label AS location,
       COALESCE(a.acquisition_cost, a.purchase_cost, 0) AS value,
       dc.flagged_at, dc.id AS cand_id,
       (SELECT i.id FROM inspections i WHERE i.asset_id=a.id ORDER BY i.id DESC LIMIT 1) AS insp_id,
       (SELECT i.inspection_date FROM inspections i WHERE i.asset_id=a.id ORDER BY i.id DESC LIMIT 1) AS insp_date,
       (SELECT i.condition FROM inspections i WHERE i.asset_id=a.id ORDER BY i.id DESC LIMIT 1) AS insp_condition,
       (SELECT COALESCE(i.observed_issues,'') || CASE WHEN COALESCE(i.defects,'')<>'' THEN ' / ' || i.defects ELSE '' END
          FROM inspections i WHERE i.asset_id=a.id ORDER BY i.id DESC LIMIT 1) AS insp_findings,
       (SELECT r.id FROM disposal_requests r WHERE r.asset_id=a.id AND r.status IN ('Pending Approval','Returned','Approved') LIMIT 1) AS req_id,
       (SELECT r.request_no FROM disposal_requests r WHERE r.asset_id=a.id AND r.status IN ('Pending Approval','Returned','Approved') LIMIT 1) AS req_no,
       (SELECT r.status FROM disposal_requests r WHERE r.asset_id=a.id AND r.status IN ('Pending Approval','Returned','Approved') LIMIT 1) AS req_status
FROM disposal_candidates dc
JOIN assets a ON a.id=dc.asset_id
LEFT JOIN categories c ON c.id=a.category_id
LEFT JOIN employees e ON e.id=a.employee_id
LEFT JOIN departments dp ON dp.id=a.department_id
LEFT JOIN locations l ON l.id=a.location_id
WHERE dc.resolved_at IS NULL
"""


def active_request(d, asset_row_id):
    return d.one("SELECT * FROM disposal_requests WHERE asset_id=? AND status IN ('Pending Approval','Returned','Approved')", (asset_row_id,))


def log_event(d, rid, event, user, note=""):
    d.run("INSERT INTO disposal_events(request_id,event,by_user,note,ts) VALUES(?,?,?,?,?)", (rid, event, user, note or "", now()))


def create_request(d, asset, user, reason, method, est_value, inspection_id, damage_description, remarks, book_val):
    """Must run inside d.tx(). The partial unique index also blocks a second active request for the same asset."""
    if asset["status"] in INACTIVE_STATUSES or asset["archived"]:
        raise ValueError("%s is %s and cannot be put forward for disposal." % (asset["asset_id"], "archived" if asset["archived"] else asset["status"].lower()))
    if active_request(d, asset["id"]):
        raise ValueError("%s already has an active disposal request." % asset["asset_id"])
    insp = None
    if inspection_id:
        insp = d.one("SELECT * FROM inspections WHERE id=? AND asset_id=?", (inspection_id, asset["id"]))
        if not insp:
            raise ValueError("That inspection does not belong to this asset.")
    findings = None
    if insp:
        findings = "; ".join(x for x in (insp["observed_issues"], insp["defects"], insp["recommendations"]) if x) or None
    no = next_doc_no(d, "disposal_requests", "request_no", "DR")
    cur = d.run("""INSERT INTO disposal_requests(request_no,asset_id,status,reason,method,est_value,inspection_id,asset_condition,book_value,
                   findings,damage_description,prev_status,requested_by,requested_at,remarks,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (no, asset["id"], "Pending Approval", reason, method, est_value, inspection_id, asset["condition"], book_val, findings,
                 damage_description, asset["status"], user, now(), remarks, now()))
    rid = cur.lastrowid
    log_event(d, rid, "Submitted for approval", user, reason)
    audit("Disposal request submitted", "Disposal", asset["asset_id"], "%s; %s; method %s" % (no, reason, method), user=user, db=d)
    return rid, no
