APP_NAME = "EVLI Asset Management System"
APP_SHORT = "EVLI"
LEGACY_APP_NAMES = ("EVLI Inventory System", "Picasso Property Inventory System")   # old default names; stored settings equal to these are renamed by migration 12
APP_VERSION = "3.0.0"

CONDITIONS = ["New", "Excellent", "Good", "Fair", "Poor", "Damaged", "Unserviceable"]
INSPECTION_CONDITIONS = ["Excellent", "Good", "Fair", "Poor", "Damaged", "Unserviceable"]
STATUSES = ["Available", "Assigned", "In Use", "Under Maintenance", "For Repair",
            "Missing", "Lost", "Retired", "Disposed"]
INACTIVE_STATUSES = ("Retired", "Disposed", "Lost")
VERIFICATIONS = ["Asset Found", "Asset Missing", "Asset Transferred", "Asset Damaged",
                 "Asset Under Maintenance", "Asset Not Serviceable"]
PRIORITIES = ["Low", "Medium", "High", "Critical"]
MAINT_STATUSES = ["Scheduled", "In Progress", "Completed", "Cancelled"]
MAINT_TYPES = ["Preventive", "Corrective", "Repair", "Calibration", "Cleaning/Servicing", "Upgrade", "Other"]
DISPOSAL_REASONS = ["Obsolete", "Damaged beyond repair", "Poor condition - not economical to repair", "Lost", "Sold", "Donated", "Replaced", "Retired"]
DISPOSAL_METHODS = ["Sale", "Auction", "Donation", "Recycling", "Destruction", "Transfer to another organization", "Other"]
DISPOSAL_CONDITIONS = ("Poor", "Damaged", "Unserviceable")   # conditions that make an asset a disposal candidate
DISPOSAL_ACTIVE = ("Pending Approval", "Returned", "Approved")
DISPOSAL_STATUSES = ["Pending Approval", "Returned", "Approved", "Rejected", "Completed", "Cancelled"]

ROLES = {"super_admin": "Super Administrator", "admin": "Administrator", "officer": "Property Officer",
         "inventory_officer": "Inventory Officer", "dept_user": "Department User", "dept_rep": "Department Representative",
         "inspector": "Inspector/Auditor", "approver": "Approver", "viewer": "Read-only User",
         "purchasing_officer": "Purchasing Officer", "dept_admin": "Department Administrator"}

_ADMIN = {"view", "asset_write", "asset_archive", "assign", "transfer", "inspect", "maintenance", "dispose",
          "dispose_approve", "inventory", "reports", "export", "tags", "users", "masters", "settings", "backup", "audit",
          "import", "email_config", "rooms", "access", "purchase", "purchase_view", "asset_update", "room_update",
          "security", "approvals", "quality", "quality_resolve", "health"}
PERMISSIONS = {
    "super_admin": _ADMIN | {"manage_super"},
    "admin": set(_ADMIN),
    "officer": {"view", "asset_write", "asset_update", "assign", "transfer", "inspect", "maintenance", "dispose",
                "inventory", "reports", "export", "tags", "import", "rooms", "room_update", "approvals", "quality", "quality_resolve"},
    "inventory_officer": {"view", "asset_write", "asset_update", "assign", "transfer", "inspect", "maintenance",
                          "inventory", "reports", "export", "tags", "import", "rooms", "room_update", "quality", "quality_resolve"},
    "dept_user": {"view", "asset_write", "asset_update", "assign", "transfer", "inspect", "maintenance", "reports", "export", "tags", "room_update"},
    "dept_rep": {"view", "reports", "export", "tags"},
    "inspector": {"view", "inspect", "inventory", "reports", "export", "quality"},
    "approver": {"view", "reports", "export", "dispose_approve", "approvals"},
    "viewer": {"view", "reports", "export"},
    # Purchasing Officer: the only (non-admin) role that brings new equipment into the system - by recording purchases.
    # Always limited to ONE department (the officer's assigned department): what is bought is added to that department's inventory.
    "purchasing_officer": {"view", "purchase", "purchase_view", "reports", "export", "tags"},
    # Department Administrator: receives the department's new equipment - updates its status/condition and assigns a location or room.
    # (No asset_write: purchase data such as cost and supplier stays under the purchase record.)
    "dept_admin": {"view", "asset_update", "assign", "transfer", "inspect", "maintenance", "reports", "export", "tags", "purchase_view", "quality"},
}
# roles (besides administrators) that may open the purchase register read-only (property-wide users only)
for _r in ("officer", "inventory_officer", "approver"):
    PERMISSIONS[_r] = PERMISSIONS[_r] | {"purchase_view"}

# Granular actions an administrator can grant on a slice of the inventory, and the role permission each one needs.
ACTIONS = ["view", "add", "edit", "transfer", "inspect", "import", "export", "archive", "maintenance", "disposal", "approve"]
ACTION_LABELS = {"view": "View", "add": "Add", "edit": "Edit", "transfer": "Transfer", "inspect": "Inspect", "import": "Import",
                 "export": "Export", "archive": "Archive", "maintenance": "Maintenance", "disposal": "Disposal", "approve": "Approve"}
ACTION_ROLE_PERM = {"view": "view", "add": "asset_write", "edit": "asset_write", "transfer": "transfer", "inspect": "inspect", "import": "import", "update": "asset_update",
                    "export": "export", "archive": "asset_archive", "maintenance": "maintenance", "disposal": "dispose", "approve": "dispose_approve"}
ADMIN_ROLES = ("super_admin", "admin")
# roles whose view of the register is limited to their own department
DEPT_SCOPED_ROLES = ("dept_rep", "dept_admin", "purchasing_officer")   # always limited to their own department(s)
PURCHASE_DEPT_ROLES = ("purchasing_officer",)                          # may only record purchases for their own department

ALLOWED_UPLOADS = {"jpg", "jpeg", "png", "gif", "webp", "pdf", "doc", "docx", "xls", "xlsx", "txt", "csv"}
IMAGE_EXT = {"jpg", "jpeg", "png", "gif", "webp"}
MAX_UPLOAD_MB = 10

# Computer specifications are recorded for these categories (matched case-insensitively by category name).
COMPUTER_CATEGORIES = ("Laptop", "Desktop")
ROM_TYPES = ["SSD", "SSD (NVMe)", "HDD", "SSHD (hybrid)", "eMMC", "Other"]
SPEC_FIELDS = (("os_version", "OS version"), ("cpu", "CPU"), ("ram", "RAM"), ("rom", "ROM (storage size)"), ("rom_type", "ROM type"))

# System fonts the administrator can choose (installed fonts only: the program works offline, so nothing is downloaded).
# key -> (label, CSS font stack for text, CSS font stack for headings)
_FALL = ',system-ui,-apple-system,Roboto,"Helvetica Neue",Arial,sans-serif'
UI_FONTS = {
    "default": ("Default (system font, same as the Minibar system)", None, None),
    "segoe": ("Segoe UI", '"Segoe UI"' + _FALL, '"Segoe UI"' + _FALL),
    "arial": ("Arial", 'Arial,"Helvetica Neue",Helvetica,sans-serif', 'Arial,"Helvetica Neue",Helvetica,sans-serif'),
    "centurygothic": ("Century Gothic", '"Century Gothic",CenturyGothic,"Apple Gothic",Futura,"URW Gothic","Avant Garde",sans-serif',
                      '"Century Gothic",CenturyGothic,"Apple Gothic",Futura,"URW Gothic","Avant Garde",sans-serif'),
    "calibri": ("Calibri", 'Calibri,Carlito' + _FALL, 'Calibri,Carlito' + _FALL),
    "verdana": ("Verdana (wide, easy to read)", 'Verdana,Geneva,DejaVu Sans,sans-serif', 'Verdana,Geneva,DejaVu Sans,sans-serif'),
    "tahoma": ("Tahoma", 'Tahoma,Geneva,Verdana,sans-serif', 'Tahoma,Geneva,Verdana,sans-serif'),
    "trebuchet": ("Trebuchet MS", '"Trebuchet MS",Helvetica,sans-serif', '"Trebuchet MS",Helvetica,sans-serif'),
    "georgia": ("Georgia (serif)", 'Georgia,"Palatino Linotype",serif', 'Georgia,"Palatino Linotype",serif'),
    "times": ("Times New Roman (serif)", '"Times New Roman",Times,serif', '"Times New Roman",Times,serif'),
    "system": ("Device default (whatever this computer uses)", 'system-ui,-apple-system,"Segoe UI",Roboto,sans-serif', 'system-ui,-apple-system,"Segoe UI",Roboto,sans-serif'),
    "mono": ("Monospace (Consolas)", 'Consolas,"Courier New",monospace', 'Consolas,"Courier New",monospace'),
}

# Permissions an administrator can give to a custom role or to one user (manage_super stays reserved for Super Administrators).
# group, label, plain-language description
PERM_INFO = {
    "view": ("Assets", "View assets", "See the asset register, asset pages and the dashboard"),
    "asset_write": ("Assets", "Add and edit assets", "Register assets and change all of their details"),
    "asset_update": ("Assets", "Update received equipment", "Change status, condition and room/location of assets (no cost or supplier data)"),
    "asset_archive": ("Assets", "Archive assets", "Archive and restore assets"),
    "assign": ("Assets", "Assign to people", "Assign and return assets to employees"),
    "transfer": ("Assets", "Transfer", "Transfer assets between departments, locations and rooms"),
    "inspect": ("Assets", "Inspect", "Record inspections"),
    "maintenance": ("Assets", "Maintenance", "Record repairs and maintenance"),
    "tags": ("Assets", "Print tags", "Print and export asset tags and QR codes"),
    "inventory": ("Assets", "Physical inventory", "Run inventory counts and room checks"),
    "room_update": ("Assets", "Update room items", "Assign, transfer or remove equipment in Room inventory and change a room's expected list (everyone with View can still see room contents)"),
    "rooms": ("Assets", "Rooms", "Manage the Room Master and room contents"),
    "dispose": ("Disposal", "Request disposal", "Create and submit disposal requests"),
    "dispose_approve": ("Disposal", "Approve disposal", "Approve, return or reject disposal requests"),
    "purchase": ("Purchasing", "Record purchases", "Record purchases that bring new equipment into the system"),
    "purchase_view": ("Purchasing", "View purchases", "Open the purchase register (read-only)"),
    "reports": ("Reports and data", "Reports", "Run reports"),
    "export": ("Reports and data", "Export", "Export lists and reports to Excel or PDF"),
    "import": ("Reports and data", "Import", "Bulk import from Excel"),
    "users": ("Administration", "Manage users", "Create users, change roles and permissions"),
    "access": ("Administration", "Inventory access", "Grant users or departments access to other inventory"),
    "masters": ("Administration", "Master data", "Departments, categories, locations, employees"),
    "settings": ("Administration", "Settings", "System settings, logo and font"),
    "email_config": ("Administration", "E-mail settings", "Configure e-mail notifications"),
    "backup": ("Administration", "Backup and restore", "Create, download and restore backups"),
    "audit": ("Administration", "Audit trail", "Read the audit trail and data integrity checks"),
    "security": ("Administration", "Security centre", "Security dashboard: sign-in history, alerts, active sessions, account lock/suspend and permission-change history"),
    "health": ("Administration", "System health", "System health dashboard: server, database, backups, disk, certificate and errors"),
    "approvals": ("Approvals", "Decide approvals", "Approve or reject two-person approvals raised by someone else (never your own)"),
    "quality": ("Reports and data", "Data quality", "Open the data-quality monitor for the inventory you can see"),
    "quality_resolve": ("Reports and data", "Resolve data-quality issues", "Acknowledge or waive data-quality findings with a note (records are never changed automatically)"),
}
ASSIGNABLE_PERMS = tuple(PERM_INFO)
CUSTOM_PREFIX = "custom:"
