"""Read-only RBAC configuration diagnostics for Super Administrators."""
from ..constants import ACTIONS, DEPT_SCOPED_ROLES, PERM_INFO, ROLES, CUSTOM_PREFIX


def run_checks(db):
    """Return actionable RBAC findings without changing users, roles, or grants."""
    checks = []

    def add(code, status, title, detail, recommendation):
        checks.append({"code": code, "status": status, "title": title,
                       "detail": detail, "recommendation": recommendation})

    active_super = db.val("SELECT COUNT(*) FROM users WHERE role='super_admin' AND active=1") or 0
    total_super = db.val("SELECT COUNT(*) FROM users WHERE role='super_admin'") or 0
    if active_super == 0:
        add("super_admin_missing", "critical", "No active Super Administrator",
            "There are %d Super Administrator account(s), but none is active." % total_super,
            "Restore or create an authorized Super Administrator account immediately.")
    else:
        add("super_admin_present", "pass", "Active Super Administrator account(s)",
            "%d active Super Administrator account(s) are available." % active_super,
            "Keep at least one active account and protect its credentials.")

    disabled_super = total_super - active_super
    if disabled_super:
        add("super_admin_disabled", "warn", "Inactive Super Administrator account(s)",
            "%d Super Administrator account(s) are inactive." % disabled_super,
            "Review whether each inactive account should remain disabled or be securely restored.")

    dept_roles = tuple(DEPT_SCOPED_ROLES)
    placeholders = ",".join("?" for _ in dept_roles)
    dept_users = db.all("SELECT username, role, access_scope FROM users WHERE active=1 AND role IN (%s) AND access_scope='all' ORDER BY username" % placeholders, dept_roles)
    if dept_users:
        add("department_scope", "critical", "Department-only roles have property-wide scope",
            "Affected accounts: " + ", ".join("%s (%s)" % (r["username"], r["role"]) for r in dept_users),
            "Correct the account scope to department-only and review recent access/audit activity.")
    else:
        add("department_scope", "pass", "Built-in department scopes are consistent",
            "No active Department Administrator, Department Representative, or Purchasing Officer has a property-wide scope value.",
            "Keep department scope enforced in server-side authorization.")

    custom_rows = db.all("SELECT id, name, active, dept_only, perms FROM custom_roles ORDER BY name")
    custom_keys = {CUSTOM_PREFIX + str(r["id"]): r for r in custom_rows}
    custom_scope = []
    for role_key, role in custom_keys.items():
        if role["dept_only"]:
            users = db.all("SELECT username FROM users WHERE active=1 AND role=? AND access_scope='all' ORDER BY username", (role_key,))
            custom_scope.extend((role["name"], u["username"]) for u in users)
    if custom_scope:
        add("custom_department_scope", "critical", "Department-only custom roles have property-wide scope",
            "Affected accounts: " + ", ".join("%s — %s" % x for x in custom_scope),
            "Correct the affected user scopes and confirm the custom role is intentionally department-bound.")
    else:
        add("custom_department_scope", "pass", "Custom department scopes are consistent",
            "No active user assigned to a department-only custom role has a property-wide scope value.",
            "Review this check whenever custom roles or user assignments change.")

    inactive_assignments = []
    for role_key, role in custom_keys.items():
        if not role["active"]:
            count = db.val("SELECT COUNT(*) FROM users WHERE active=1 AND role=?", (role_key,)) or 0
            if count:
                inactive_assignments.append("%s (%d user(s))" % (role["name"], count))
    if inactive_assignments:
        add("inactive_custom_role", "critical", "Active users are assigned to disabled custom roles",
            "; ".join(inactive_assignments),
            "Assign affected users to an active role, then disable or remove obsolete role assignments.")
    else:
        add("inactive_custom_role", "pass", "No active users are assigned to disabled custom roles",
            "All active users with custom roles are assigned to active role definitions.",
            "Disable custom roles only after reassignment of their users.")

    known_perms = set(PERM_INFO) | {"manage_super"}
    reserved_role_perms = [role["name"] for role in custom_rows
                           if "manage_super" in set((role["perms"] or "").split(","))]
    if reserved_role_perms:
        add("reserved_super_permission", "critical", "Custom roles contain the reserved Super Administrator permission",
            "Affected custom roles: " + ", ".join(reserved_role_perms),
            "Remove the reserved permission from custom roles and review the audit trail for prior use. Only the built-in Super Administrator role may hold this permission.")
    else:
        add("reserved_super_permission", "pass", "Reserved Super Administrator permission is protected",
            "No custom role definition contains the reserved manage_super permission.",
            "Keep this permission exclusive to the built-in Super Administrator role.")

    unknown_role_perms = []
    for role in custom_rows:
        unknown = sorted(set((role["perms"] or "").split(",")) - {""} - known_perms)
        if unknown:
            unknown_role_perms.append("%s: %s" % (role["name"], ", ".join(unknown)))
    if unknown_role_perms:
        add("unknown_role_permissions", "warn", "Custom roles contain unrecognized permissions",
            "; ".join(unknown_role_perms),
            "Review the permissions against the current permission registry before changing or deleting anything.")
    else:
        add("unknown_role_permissions", "pass", "Custom role permissions match the current registry",
            "No unrecognized permission keys were found in custom role definitions.",
            "Keep custom role permissions aligned with the central permission registry.")

    unknown_overrides = db.all("SELECT DISTINCT perm FROM user_permission_overrides ORDER BY perm")
    unknown_overrides = [r["perm"] for r in unknown_overrides if r["perm"] not in known_perms]
    if unknown_overrides:
        add("unknown_user_overrides", "warn", "User overrides contain unrecognized permissions",
            ", ".join(unknown_overrides),
            "Review stale overrides and remove them only after confirming they are no longer used.")
    else:
        add("unknown_user_overrides", "pass", "User permission overrides are recognized",
            "No unrecognized permission keys were found in individual user overrides.",
            "Continue reviewing permission changes through the audit trail.")

    unknown_grants = db.all("SELECT DISTINCT perms FROM access_grants WHERE active=1")
    invalid_actions = sorted({p for r in unknown_grants for p in (r["perms"] or "").split(",") if p and p not in ACTIONS})
    if invalid_actions:
        add("unknown_grant_actions", "warn", "Active inventory grants contain unrecognized actions",
            ", ".join(invalid_actions),
            "Inspect the affected grants and reconcile them with the supported inventory action list.")
    else:
        add("unknown_grant_actions", "pass", "Inventory grant actions are recognized",
            "No unrecognized action keys were found in active inventory grants.",
            "Keep grant actions restricted to the supported action registry.")

    counts = {s: sum(1 for c in checks if c["status"] == s) for s in ("critical", "warn", "pass")}
    return {"checks": checks, "counts": counts,
            "overall": "critical" if counts["critical"] else ("review" if counts["warn"] else "healthy")}
