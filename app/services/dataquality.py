"""Data-quality monitor. Findings are computed live from the register (never stored, never auto-corrected).
People may Acknowledge or Waive a finding with a note (append-only history in dq_resolutions); fixing the record itself removes the finding."""
from ..constants import INACTIVE_STATUSES
from ..db import get_setting, now
from ..security import scope_sql
from . import assets as asvc

LIVE = "a.archived=0 AND a.status NOT IN (%s)" % ",".join("'%s'" % s for s in INACTIVE_STATUSES)
SERVING = "('Available','Assigned','In Use')"

# key: (title, severity, why it matters, what to do, SQL condition on alias `a`)
RULES = {
    "no_department": ("No department", "high", "Nobody's department is accountable for this asset and department users cannot see it.", "Open the asset and choose its department.",
                      "a.department_id IS NULL"),
    "no_location": ("No location or room", "high", "The asset cannot be found: it has neither a location nor a room.", "Open the asset and set its location or room.",
                    "a.location_id IS NULL AND a.room_id IS NULL AND TRIM(COALESCE(a.current_location,''))=''"),
    "incomplete": ("Missing or incomplete details", "medium", "A category, acquisition date or cost is missing, which weakens reports and valuation.", "Complete the missing details on the asset record.",
                   "(a.category_id IS NULL OR a.acquisition_date IS NULL OR TRIM(COALESCE(a.acquisition_date,''))='' OR (COALESCE(a.acquisition_cost,0)=0 AND COALESCE(a.purchase_cost,0)=0))"),
    "dup_serial": ("Duplicate serial number", "high", "Two active assets share the same serial number and brand: one may be a duplicate record.", "Compare the records, then correct or archive the duplicate.",
                   # one grouped scan (not a correlated sub-query per row): stays fast with tens of thousands of assets
                   "a.archived=0 AND TRIM(COALESCE(a.serial_no,''))<>'' AND (a.serial_no, COALESCE(a.brand,'')) IN "
                   "(SELECT serial_no, COALESCE(brand,'') FROM assets WHERE archived=0 AND TRIM(COALESCE(serial_no,''))<>'' GROUP BY serial_no, COALESCE(brand,'') HAVING COUNT(*)>1)"),
    "dup_property": ("Duplicate property number", "high", "Two assets carry the same property number, so tags are ambiguous.", "Give one of them its correct property number.",
                     "TRIM(COALESCE(a.property_no,''))<>'' AND a.property_no IN (SELECT property_no FROM assets WHERE TRIM(COALESCE(property_no,''))<>'' GROUP BY property_no HAVING COUNT(*)>1)"),
    "no_photo": ("Photo missing", "low", "High-value assets (or chosen categories) should have a photo for identification and audits.", "Upload a clear photo of the asset.", None),
    "no_custodian": ("No custodian", "medium", "The asset is not in a room and nobody is accountable for it personally.", "Assign it to an accountable person.",
                     "a.employee_id IS NULL AND TRIM(COALESCE(a.custodian,''))='' AND a.room_id IS NULL"),
    "overdue_inspection": ("Inspection overdue", "medium", "The last inspection is older than the inspection interval.", "Inspect the asset (scan its tag).",
                           "a.last_inspection_date IS NOT NULL AND date(a.last_inspection_date) <= date('now','-%d days')"),
    "unverified": ("Never verified", "medium", "The asset has never been inspected or verified.", "Verify it physically and record an inspection.",
                   "a.last_inspection_date IS NULL"),
    "inconsistent": ("Condition and status disagree", "high", "For example: poor condition but still in service, assigned without a custodian, or retired but still in a room.", "Check the asset and correct its condition or status. Nothing is changed automatically.",
                     "((a.condition IN ('Damaged','Unserviceable') AND a.status IN %s) OR (a.status='Assigned' AND a.employee_id IS NULL AND TRIM(COALESCE(a.custodian,''))='')"
                     " OR (a.status='Available' AND a.employee_id IS NOT NULL) OR (a.status IN ('Retired','Disposed','Lost') AND a.room_id IS NOT NULL))" % SERVING),
    "discrepancy": ("Unresolved inspection finding", "high", "The latest inspection reported the asset missing but its status still says it is available.", "Confirm whether it is missing and update its status.",
                    "(SELECT i.verification FROM inspections i WHERE i.asset_id=a.id ORDER BY i.id DESC LIMIT 1)='Asset Missing' AND a.status IN %s" % SERVING),
}
ORDER = ["no_department", "no_location", "dup_serial", "dup_property", "inconsistent", "discrepancy", "incomplete", "no_custodian", "unverified", "overdue_inspection", "no_photo"]


def _photo_cond():
    try:
        mincost = float(get_setting("dq_photo_min_cost", 10000) or 0)
    except ValueError:
        mincost = 10000.0
    cats = [int(x) for x in (get_setting("dq_photo_categories", "") or "").split(",") if x.strip().isdigit()]
    parts = []
    if mincost > 0:
        parts.append("COALESCE(a.acquisition_cost, a.purchase_cost, 0) >= %r" % mincost)
    if cats:
        parts.append("a.category_id IN (%s)" % ",".join(str(c) for c in cats))
    if not parts:
        return "0"
    return "(%s) AND NOT EXISTS (SELECT 1 FROM attachments t WHERE t.entity_type='asset' AND t.entity_id=a.id AND t.is_image=1)" % " OR ".join(parts)


def cond(key):
    c = RULES[key][4]
    if key == "no_photo":
        return _photo_cond()
    if key == "overdue_inspection":
        return c % int(get_setting("inspection_interval_days", 365) or 365)
    return c


def _status_expr():
    return "(SELECT r.status FROM dq_resolutions r WHERE r.rule=? AND r.subject='asset:'||a.id ORDER BY r.id DESC LIMIT 1)"


def _where(key, show_waived=False):
    """WHERE text and parameters (parameter order matches the placeholders in the text)."""
    sc, sp = scope_sql("a")
    w = "%s AND (%s)%s" % (LIVE, cond(key), sc)
    p = list(sp)
    if not show_waived:
        w += " AND COALESCE(%s,'')<>'Waived'" % _status_expr()
        p.append(key)
    return w, p


def counts(d):
    out, ids = [], set()
    for k in ORDER:
        w, p = _where(k)
        n = d.val("SELECT COUNT(*) FROM assets a WHERE " + w, p) or 0
        out.append(dict(key=k, title=RULES[k][0], severity=RULES[k][1], why=RULES[k][2], fix=RULES[k][3], n=n))
    total = d.val("SELECT COUNT(*) FROM assets a WHERE " + LIVE + scope_sql("a")[0], scope_sql("a")[1]) or 0
    # distinct assets with at least one open finding (an asset with 3 findings counts once)
    ors, params = [], []
    for k in ORDER:
        ors.append("(%s) AND COALESCE(%s,'')<>'Waived'" % (cond(k), _status_expr()))
        params.append(k)
    sc, sp = scope_sql("a")
    bad = d.val("SELECT COUNT(*) FROM assets a WHERE %s%s AND (%s)" % (LIVE, sc, " OR ".join("(%s)" % o for o in ors)), sp + params) or 0
    score = 100 if not total else round(100.0 * (total - bad) / total, 1)
    return out, dict(total=total, with_issues=bad, score=score)


def rows(d, key, limit, offset, show_waived=False):
    w, p = _where(key, show_waived)
    base = "FROM assets a LEFT JOIN departments dp ON dp.id=a.department_id WHERE " + w
    total = d.val("SELECT COUNT(*) " + base, p)
    res = d.all("SELECT a.id, a.asset_id, a.name, a.condition, a.status, a.serial_no, dp.name AS dept, a.current_location, a.last_inspection_date, "
                "(SELECT r.status FROM dq_resolutions r WHERE r.rule=%r AND r.subject='asset:'||a.id ORDER BY r.id DESC LIMIT 1) AS review, "
                "(SELECT r.note FROM dq_resolutions r WHERE r.rule=%r AND r.subject='asset:'||a.id ORDER BY r.id DESC LIMIT 1) AS review_note "
                "%s ORDER BY a.id LIMIT ? OFFSET ?" % (key, key, base), p + [limit, offset])
    return total, res


def resolve(d, key, asset_ids, status, note, user):
    n = 0
    for aid in asset_ids:
        d.run("INSERT INTO dq_resolutions(rule,subject,asset_id,status,note,resolved_by,resolved_at) VALUES(?,?,?,?,?,?,?)", (key, "asset:%d" % aid, aid, status, note, user, now()))
        n += 1
    return n
