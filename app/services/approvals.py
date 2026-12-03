"""Two-person approval for sensitive transactions.

A request is stored (nothing changes yet). Someone ELSE who holds the `approvals` permission - and works in the affected department or has
property-wide scope - approves or rejects it. Approval applies the change in the SAME database transaction as the decision, using the same
code the normal screens use. The rule 'the initiator can never approve' is enforced three times: in the route, in `decide()`, and by a database
trigger (`trg_appr_two_person`), so it cannot be bypassed by a forged request, a custom role, or a bug in one layer.
"""
import json

from flask import current_app, g, url_for

from ..db import audit, next_doc_no, now
from ..security import can, unrestricted
from . import notifications as nf

HANDLERS = {}
KIND_LABELS = {"transfer_cross_dept": "Transfer to another department", "asset_archive": "Archive an asset"}


class ApprovalError(ValueError):
    pass


def handler(kind):
    def deco(fn):
        HANDLERS[kind] = fn
        return fn
    return deco


def setting_on(kind):
    from ..db import get_setting
    key = {"transfer_cross_dept": "approval_cross_dept_transfer", "asset_archive": "approval_asset_archive"}.get(kind)
    return bool(key) and get_setting(key, "1") == "1"


def eligible_approvers(d, department_id, exclude_user_id):
    return nf.recipients("approvals", department_id, exclude_user_id, d)


def request_approval(d, kind, title, summary, entity_type, entity_id, department_id, payload):
    """Caller holds the transaction. Returns (approval id, reference). Refuses duplicates and requests nobody could ever decide."""
    me = g.user
    if d.val("SELECT 1 FROM approvals WHERE kind=? AND entity_type=? AND entity_id=? AND status='Pending'", (kind, entity_type, entity_id)):
        raise ApprovalError("An approval for this item is already waiting for a decision.")
    approvers = eligible_approvers(d, department_id, me["id"])
    if not approvers:
        raise ApprovalError("This action needs a second person to approve it, but no other authorised approver is available for this department. "
                            "Ask an administrator to give someone the Approver role.")
    ref = next_doc_no(d, "approvals", "ref_no", "APR")
    cur = d.run("INSERT INTO approvals(ref_no,kind,title,summary,entity_type,entity_id,department_id,payload,status,requested_by,requested_by_id,requested_at) VALUES(?,?,?,?,?,?,?,?,'Pending',?,?,?)",
                (ref, kind, title[:200], (summary or "")[:500], entity_type, entity_id, department_id, json.dumps(payload), me["username"], me["id"], now()))
    aid = cur.lastrowid
    audit("Approval requested", "Approvals", ref, "%s: %s (requested by %s)" % (KIND_LABELS.get(kind, kind), summary or title, me["username"]))
    nf.notify([u["id"] for u in approvers], "approval", "Approval needed: %s" % title, "%s Requested by %s." % (summary or "", me["full_name"]),
              url_for("approvals.detail", aid=aid), "warn", ("approval", aid), dedupe="appr-%d" % aid, db=d)
    return aid, ref


def can_decide(a):
    """May the signed-in user decide this approval? (permission + department scope + never the initiator)"""
    u = g.user
    if not u or not can("approvals") or u["id"] == a["requested_by_id"]:
        return False
    return unrestricted() or (a["department_id"] is not None and u["department_id"] == a["department_id"])


def can_view(a):
    u = g.user
    return bool(u) and (u["id"] == a["requested_by_id"] or can_decide(a) or (can("approvals") and (unrestricted() or u["department_id"] == a["department_id"])))


def decide(d, a, approve, note):
    """Caller holds the transaction. Raises ApprovalError (nothing changed) when not allowed or when applying fails."""
    u = g.user
    if a["status"] != "Pending":
        raise ApprovalError("This request was already decided.")
    if u["id"] == a["requested_by_id"]:
        raise ApprovalError("You cannot decide a request you made yourself. Another authorised person must approve it.")
    if not can_decide(a):
        raise ApprovalError("You are not authorised to decide this request.")
    note = (note or "").strip()[:500]
    if not approve and len(note) < 3:
        raise ApprovalError("Please give a reason for rejecting.")
    if approve:
        fn = HANDLERS.get(a["kind"])
        if not fn:
            raise ApprovalError("Unknown request type.")
        fn(d, json.loads(a["payload"]), a, u)          # raises ApprovalError (e.g. the asset changed meanwhile) -> caller rolls back
    d.run("UPDATE approvals SET status=?, decided_by=?, decided_by_id=?, decided_at=?, decision_note=?, applied_at=? WHERE id=? AND status='Pending'",
          ("Approved" if approve else "Rejected", u["username"], u["id"], now(), note or None, now() if approve else None, a["id"]))
    audit("Approval %s" % ("granted" if approve else "rejected"), "Approvals", a["ref_no"],
          "%s; requested by %s, decided by %s%s" % (a["summary"] or a["title"], a["requested_by"], u["username"], (": " + note) if note else ""))
    nf.notify([a["requested_by_id"]], "approval", "%s: %s" % ("Approved" if approve else "Rejected", a["title"]),
              ("Decided by %s. %s" % (u["full_name"], note)).strip(), url_for("approvals.detail", aid=a["id"]), "info" if approve else "bad",
              ("approval", a["id"]), dedupe="appr-done-%d" % a["id"], db=d)


def cancel(d, a):
    if a["status"] != "Pending":
        raise ApprovalError("This request was already decided.")
    if g.user["id"] != a["requested_by_id"] and not can("users"):
        raise ApprovalError("Only the person who made the request can withdraw it.")
    d.run("UPDATE approvals SET status='Cancelled', decided_by=?, decided_by_id=?, decided_at=? WHERE id=? AND status='Pending'", (g.user["username"], g.user["id"], now(), a["id"]))
    audit("Approval withdrawn", "Approvals", a["ref_no"], "Withdrawn by %s" % g.user["username"])


# ------------------------------------------------------------------ handlers (apply the change using the normal code paths)
@handler("transfer_cross_dept")
def _apply_transfer(d, p, a, approver):
    from ..routes.workflow import apply_transfer
    asset = d.one("SELECT * FROM assets WHERE id=?", (a["entity_id"],))
    if not asset or asset["archived"] or asset["status"] in ("Retired", "Disposed", "Lost"):
        raise ApprovalError("The asset is no longer active, so the transfer cannot be applied. Reject this request.")
    if asset["department_id"] != p.get("from_department_id") or asset["version"] != p.get("asset_version", asset["version"]):
        raise ApprovalError("The asset changed after this request was made (department or details differ). Reject it and submit a new request.")
    apply_transfer(d, asset, p.get("location_id"), p.get("department_id"), p.get("employee_id"), p.get("date") or now()[:10], approver["full_name"] + " (approved " + a["ref_no"] + ")",
                   p.get("reason"), p.get("remarks"), actor=a["requested_by"])
    audit("Asset transferred", "Transfers", asset["asset_id"], "department #%s -> #%s via approval %s (requested by %s, approved by %s); %s" % (
        asset["department_id"], p.get("department_id"), a["ref_no"], a["requested_by"], approver["username"], p.get("reason")))


@handler("asset_archive")
def _apply_archive(d, p, a, approver):
    asset = d.one("SELECT * FROM assets WHERE id=?", (a["entity_id"],))
    if not asset:
        raise ApprovalError("The asset no longer exists.")
    restore = bool(p.get("restore"))
    if bool(asset["archived"]) == (not restore):
        raise ApprovalError("The asset is already in the requested state. Reject this request.")
    d.run("UPDATE assets SET archived=?, updated_at=?, updated_by=? WHERE id=?", (0 if restore else 1, now(), a["requested_by"], asset["id"]))
    audit("Asset restored" if restore else "Asset archived", "Assets", asset["asset_id"], "via approval %s (requested by %s, approved by %s) %s" % (a["ref_no"], a["requested_by"], approver["username"], p.get("reason") or ""))
