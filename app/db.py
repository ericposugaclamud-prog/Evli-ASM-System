"""SQLite access layer: schema, migrations, transactions, settings, audit trail."""
import hashlib
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime

from flask import current_app, g, has_request_context, session

SCHEMA_VERSION = 12

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE COLLATE NOCASE, full_name TEXT NOT NULL,
  position TEXT, password_hash TEXT NOT NULL,
  role TEXT NOT NULL CHECK (role IN ('admin','officer','inspector','viewer')),
  active INTEGER NOT NULL DEFAULT 1, must_change INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, last_login TEXT);
CREATE TABLE IF NOT EXISTS login_attempts (id INTEGER PRIMARY KEY, username TEXT, ip TEXT, ts REAL, ok INTEGER);
CREATE TABLE IF NOT EXISTS categories (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE, active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS departments (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE, active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS locations (
  id INTEGER PRIMARY KEY, site TEXT NOT NULL, building TEXT, floor TEXT, room TEXT,
  label TEXT NOT NULL UNIQUE COLLATE NOCASE, active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS employees (
  id INTEGER PRIMARY KEY, employee_no TEXT, full_name TEXT NOT NULL, position TEXT,
  department_id INTEGER REFERENCES departments(id), active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS counters (year INTEGER PRIMARY KEY, last INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS assets (
  id INTEGER PRIMARY KEY,
  asset_id TEXT NOT NULL UNIQUE, property_no TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL, description TEXT,
  category_id INTEGER REFERENCES categories(id), subcategory TEXT,
  brand TEXT, model TEXT, serial_no TEXT,
  acquisition_date TEXT, purchase_date TEXT, supplier TEXT,
  purchase_cost REAL, acquisition_cost REAL, invoice_no TEXT, warranty_expiry TEXT,
  employee_id INTEGER REFERENCES employees(id), custodian TEXT,
  department_id INTEGER REFERENCES departments(id), assigned_date TEXT,
  location_id INTEGER REFERENCES locations(id), current_location TEXT,
  condition TEXT NOT NULL DEFAULT 'Good', status TEXT NOT NULL DEFAULT 'Available',
  remarks TEXT, last_inspection_date TEXT, archived INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, created_by TEXT, updated_at TEXT, updated_by TEXT);
CREATE INDEX IF NOT EXISTS ix_assets_name ON assets(name);
CREATE INDEX IF NOT EXISTS ix_assets_serial ON assets(serial_no);
CREATE INDEX IF NOT EXISTS ix_assets_status ON assets(status);
CREATE INDEX IF NOT EXISTS ix_assets_emp ON assets(employee_id);
CREATE INDEX IF NOT EXISTS ix_assets_loc ON assets(location_id);
CREATE INDEX IF NOT EXISTS ix_assets_dept ON assets(department_id);
CREATE TABLE IF NOT EXISTS attachments (
  id INTEGER PRIMARY KEY, entity_type TEXT NOT NULL, entity_id INTEGER NOT NULL,
  filename TEXT NOT NULL, stored_name TEXT NOT NULL UNIQUE, is_image INTEGER NOT NULL DEFAULT 0,
  caption TEXT, uploaded_by TEXT, uploaded_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_att_entity ON attachments(entity_type, entity_id);
CREATE TABLE IF NOT EXISTS assignments (
  id INTEGER PRIMARY KEY, asset_id INTEGER NOT NULL REFERENCES assets(id),
  action TEXT NOT NULL, prev_employee_id INTEGER REFERENCES employees(id),
  new_employee_id INTEGER REFERENCES employees(id), prev_department_id INTEGER REFERENCES departments(id),
  department_id INTEGER REFERENCES departments(id), prev_location_id INTEGER REFERENCES locations(id),
  location_id INTEGER REFERENCES locations(id), assigned_date TEXT NOT NULL,
  assigned_by TEXT, remarks TEXT, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_assign_asset ON assignments(asset_id);
CREATE TABLE IF NOT EXISTS transfers (
  id INTEGER PRIMARY KEY, asset_id INTEGER NOT NULL REFERENCES assets(id),
  prev_location_id INTEGER REFERENCES locations(id), new_location_id INTEGER REFERENCES locations(id),
  prev_employee_id INTEGER REFERENCES employees(id), new_employee_id INTEGER REFERENCES employees(id),
  prev_department_id INTEGER REFERENCES departments(id), new_department_id INTEGER REFERENCES departments(id),
  transfer_date TEXT NOT NULL, authorized_by TEXT, reason TEXT, remarks TEXT,
  created_by TEXT, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_transfer_asset ON transfers(asset_id);
CREATE TABLE IF NOT EXISTS inspections (
  id INTEGER PRIMARY KEY, report_no TEXT NOT NULL UNIQUE, asset_id INTEGER NOT NULL REFERENCES assets(id),
  inspection_date TEXT NOT NULL, inspector_name TEXT NOT NULL, inspector_position TEXT, office TEXT,
  verification TEXT NOT NULL, condition TEXT NOT NULL,
  physical_condition TEXT, functional_condition TEXT, observed_issues TEXT, defects TEXT,
  missing_parts TEXT, recommendations TEXT, corrective_actions TEXT, priority TEXT NOT NULL DEFAULT 'Low',
  snap_location TEXT, snap_accountable TEXT, snap_asset_name TEXT, snap_property_no TEXT,
  prev_condition TEXT, prev_status TEXT, session_id INTEGER,
  created_by TEXT, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_insp_asset ON inspections(asset_id);
CREATE TABLE IF NOT EXISTS maintenance (
  id INTEGER PRIMARY KEY, maint_no TEXT NOT NULL UNIQUE, asset_id INTEGER NOT NULL REFERENCES assets(id),
  maint_type TEXT NOT NULL, problem TEXT, provider TEXT, maint_date TEXT NOT NULL, completion_date TEXT,
  cost REAL, technician TEXT, status TEXT NOT NULL DEFAULT 'Scheduled', remarks TEXT,
  prev_status TEXT, repeat_days INTEGER, created_by TEXT, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_maint_asset ON maintenance(asset_id);
CREATE TABLE IF NOT EXISTS disposals (
  id INTEGER PRIMARY KEY, asset_id INTEGER NOT NULL REFERENCES assets(id),
  disposal_date TEXT NOT NULL, reason TEXT NOT NULL, method TEXT, approved_by TEXT, approval_ref TEXT,
  est_value REAL, remarks TEXT, prev_status TEXT, created_by TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS inv_sessions (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'Open',
  scope_location_id INTEGER REFERENCES locations(id), scope_department_id INTEGER REFERENCES departments(id),
  scan_location_id INTEGER REFERENCES locations(id), notes TEXT,
  created_by TEXT, created_at TEXT NOT NULL, closed_at TEXT, closed_by TEXT);
CREATE TABLE IF NOT EXISTS inv_items (
  id INTEGER PRIMARY KEY, session_id INTEGER NOT NULL REFERENCES inv_sessions(id),
  asset_id INTEGER NOT NULL REFERENCES assets(id), expected INTEGER NOT NULL DEFAULT 1,
  exp_location_id INTEGER, exp_employee_id INTEGER, exp_condition TEXT,
  found INTEGER NOT NULL DEFAULT 0, found_at TEXT, found_by TEXT,
  found_location_id INTEGER, found_employee_id INTEGER, found_condition TEXT, notes TEXT,
  UNIQUE(session_id, asset_id));
CREATE TABLE IF NOT EXISTS audit_log (
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL, user TEXT, action TEXT NOT NULL, module TEXT NOT NULL,
  record TEXT, details TEXT, ip TEXT, prev_hash TEXT, hash TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS trg_audit_no_update BEFORE UPDATE ON audit_log
BEGIN SELECT RAISE(ABORT, 'Audit log is read-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_audit_no_delete BEFORE DELETE ON audit_log
BEGIN SELECT RAISE(ABORT, 'Audit log is read-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_assets_no_delete BEFORE DELETE ON assets
BEGIN SELECT RAISE(ABORT, 'Assets cannot be deleted; archive them instead'); END;
CREATE TRIGGER IF NOT EXISTS trg_assetid_immutable BEFORE UPDATE OF asset_id ON assets
WHEN OLD.asset_id <> NEW.asset_id
BEGIN SELECT RAISE(ABORT, 'Asset ID cannot be changed'); END;
CREATE TRIGGER IF NOT EXISTS trg_hist_assign BEFORE DELETE ON assignments BEGIN SELECT RAISE(ABORT, 'History is permanent'); END;
CREATE TRIGGER IF NOT EXISTS trg_hist_transfer BEFORE DELETE ON transfers BEGIN SELECT RAISE(ABORT, 'History is permanent'); END;
CREATE TRIGGER IF NOT EXISTS trg_hist_insp BEFORE DELETE ON inspections BEGIN SELECT RAISE(ABORT, 'History is permanent'); END;
CREATE TRIGGER IF NOT EXISTS trg_hist_insp_u BEFORE UPDATE ON inspections BEGIN SELECT RAISE(ABORT, 'Inspection records are never overwritten'); END;
"""

DEFAULT_SETTINGS = {
    "brand_name": "EVLI Asset Management System",
    "org_name": "Your Organization",
    "org_address": "",
    "report_footer": "",
    "id_prefix": "EVLI",
    "id_format": "{prefix}-{year}-{seq:06d}",
    "base_url": "",
    "qr_address_mode": "auto",     # auto = system name when set, else this computer's address; ip = always this computer's IP address (works without DNS)
    "inspection_interval_days": "365",
    "maintenance_reminder_days": "30",
    "backup_keep": "14",
    "auto_backup": "1",
    "session_minutes": "60",
    "tag_show_serial": "1",
    "tag_show_location": "1",
    "tag_show_department": "0",
    "tag_show_logo": "0",          # company logo at the bottom-left of printed tags
    "tag_logo_size": "m",
    "tag_fields": "",              # details printed on tags (comma list; "" = not chosen yet -> original serial/location/department switches; "none" = Asset ID only)
    "tag_note": "",                # optional extra line printed on every tag
    "ui_font": "default",
    "ui_theme": "navy",          # system colour: a preset name or "custom" (see services/theme.py)
    "ui_theme_primary": "#1d4ed8", "ui_theme_dark": "#0b1f3a", "ui_theme_accent": "#2563eb",   # used when ui_theme = custom
    "tag_width_mm": "92",
    "tag_height_mm": "56",
    "tag_dpi": "300",
    "secure_cookies": "0",
    "min_password_length": "10",
    "purchase_only": "1",          # 1 = new equipment can only enter the system through a purchase record
    "purchase_prefix": "PUR",
    "av_scan_command": "",
    # e-mail (optional). The SMTP password is NOT stored here; see services/mail.py (encrypted).
    "smtp_enabled": "0", "smtp_host": "", "smtp_port": "587", "smtp_security": "starttls",
    "smtp_user": "", "smtp_from": "", "smtp_from_name": "EVLI Asset Management System", "smtp_auth": "1",
    "notify_asset_created": "1", "notify_asset_assigned": "1", "notify_asset_transferred": "1",
    "notify_inspection": "1", "notify_damaged": "1", "notify_poor": "1",
    "notify_disposal_pending": "1", "notify_disposal_approved": "1",
    "notify_maintenance": "1", "notify_maintenance_overdue": "1",
    "notify_user_activity": "1", "notify_security": "1",
    # --- 3.0 security
    "mfa_enforcement": "1",            # administrators and approvers must use a second sign-in step (authenticator app)
    "password_history_count": "5", "password_max_age_days": "0", "password_require_symbol": "1",     # 0 = passwords do not expire
    "session_max_hours": "12",         # absolute limit, whatever the activity
    # --- 3.0 approvals / audit access
    "approval_cross_dept_transfer": "1", "approval_asset_archive": "1",
    "room_audit_departments": "",
    # --- 3.0 backups / monitoring
    "backup_interval_hours": "24", "backup_overdue_hours": "36", "backup_keep_premigration": "5", "backup_restore_test_days": "7",
}


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def today():
    return datetime.now().strftime("%Y-%m-%d")


class DB:
    def __init__(self, conn):
        self.conn = conn

    def all(self, sql, args=()):
        return self.conn.execute(sql, args).fetchall()

    def one(self, sql, args=()):
        return self.conn.execute(sql, args).fetchone()

    def val(self, sql, args=()):
        r = self.conn.execute(sql, args).fetchone()
        return r[0] if r else None

    def run(self, sql, args=()):
        return self.conn.execute(sql, args)

    @contextmanager
    def tx(self):
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")


def connect(path):
    conn = sqlite3.connect(path, timeout=15, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    return conn


def get_db():
    if "db" not in g:
        g.db = DB(connect(current_app.config["DB_PATH"]))
    return g.db


def close_db(_exc=None):
    d = g.pop("db", None)
    if d is not None:
        d.conn.close()


def open_standalone(app):
    return DB(connect(app.config["DB_PATH"]))


# ---------------------------------------------------------------- settings
def get_setting(key, default=None):
    d = get_db()
    r = d.val("SELECT value FROM settings WHERE key=?", (key,))
    if r is None:
        return DEFAULT_SETTINGS.get(key, default)
    return r


def set_setting(key, value):
    get_db().run("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, str(value)))


# ---------------------------------------------------------------- audit
def audit(action, module, record="", details="", user=None, db=None):
    """Append a hash-chained audit record. Call inside a db.tx() so it is atomic with the change."""
    d = db or get_db()
    ip = ""
    if has_request_context():
        from flask import request
        ip = request.remote_addr or ""
        if user is None:
            user = session.get("username", "")
    ts = now()
    prev = d.val("SELECT hash FROM audit_log ORDER BY id DESC LIMIT 1") or ""
    raw = "|".join([prev, ts, user or "", action, module, str(record), str(details)])
    h = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    d.run("INSERT INTO audit_log(ts,user,action,module,record,details,ip,prev_hash,hash) VALUES(?,?,?,?,?,?,?,?,?)",
          (ts, user, action, module, str(record), str(details), ip, prev, h))
    try:
        _mirror_permission_change(d, ts, user, action, record, details)
    except Exception as e:      # a permission-history row must never stop the audited action itself, but the reason is logged
        try:
            current_app.logger.warning("permission history row not written: %s", e)
        except Exception:
            pass
    try:
        logdir = current_app.config["LOG_DIR"]
        with open(os.path.join(logdir, "audit.log"), "a", encoding="utf-8") as f:
            f.write("%s | %s | %s | %s | %s | %s\n" % (ts, user, module, action, record, str(details).replace("\n", " ")))
    except Exception as e:      # the database row above is the record of truth; a full disk or locked log file must not stop the action, but it must be visible
        try:
            current_app.logger.warning("audit.log file could not be written: %s", e)
        except Exception:
            pass


# Audit actions that change who may do what. Each is mirrored into the append-only `permission_changes` table, in the SAME transaction.
PERMISSION_ACTIONS = {"User permissions changed": "permissions", "User access changed": "access", "Inventory access granted": "grant",
                      "Inventory access revoked": "grant", "Custom role created": "role", "Custom role changed": "role", "Custom role enabled": "role",
                      "Custom role disabled": "role", "User created": "user", "User deactivated": "user", "User reactivated": "user",
                      "User suspended": "user", "Password reset by administrator": "user", "Authenticator reset": "user"}


def _mirror_permission_change(d, ts, user, action, record, details):
    kind = PERMISSION_ACTIONS.get(action)
    if not kind:
        return
    d.run("INSERT INTO permission_changes(ts,actor,target_type,target_id,target_name,change_type,before_value,after_value,detail) VALUES(?,?,?,?,?,?,?,?,?)",
          (ts, user or "system", kind, None, str(record), action, None, None, str(details)[:1000]))


def verify_audit_chain(d):
    prev, bad = "", None
    for r in d.all("SELECT * FROM audit_log ORDER BY id"):
        raw = "|".join([prev, r["ts"], r["user"] or "", r["action"], r["module"], r["record"] or "", r["details"] or ""])
        if r["prev_hash"] != prev or hashlib.sha256(raw.encode("utf-8")).hexdigest() != r["hash"]:
            bad = r["id"]
            break
        prev = r["hash"]
    return bad


# ---------------------------------------------------------------- numbering
def format_asset_id(fmt, prefix, year, seq):
    return fmt.format(prefix=prefix, year=year, seq=seq)


def next_asset_id(d):
    """Must be called inside d.tx(). Counter is monotonic so IDs are never reused."""
    year = datetime.now().year
    d.run("INSERT INTO counters(year,last) VALUES(?,0) ON CONFLICT(year) DO NOTHING", (year,))
    d.run("UPDATE counters SET last=last+1 WHERE year=?", (year,))
    seq = d.val("SELECT last FROM counters WHERE year=?", (year,))
    fmt = get_setting("id_format")
    prefix = get_setting("id_prefix")

    def make(n):
        try:
            return format_asset_id(fmt, prefix, year, n)
        except Exception:                   # a damaged format setting must never stop registration
            return format_asset_id(DEFAULT_SETTINGS["id_format"], prefix, year, n)
    aid = make(seq)
    while d.val("SELECT 1 FROM assets WHERE asset_id=? OR property_no=?", (aid, aid)):   # an imported legacy ID already uses it: skip ahead
        d.run("UPDATE counters SET last=last+1 WHERE year=?", (year,))
        seq = d.val("SELECT last FROM counters WHERE year=?", (year,))
        aid = make(seq)                     # same configured format as every other ID (it used to fall back to the default format here)
    return aid


def next_doc_no(d, table, column, prefix):
    year = datetime.now().year
    head = "%s-%d-" % (prefix, year)
    # highest number actually used this year (not "the newest row"): immune to odd rows, edited numbers and unusual ordering
    best = 0
    for (no,) in d.conn.execute("SELECT %s FROM %s WHERE substr(%s,1,?)=?" % (column, table, column), (len(head), head)):
        tail = (no or "")[len(head):]
        if tail.isascii() and tail.isdigit():
            best = max(best, int(tail))
    return "%s%05d" % (head, best + 1)


def loc_label(site, building="", floor="", room=""):
    return " / ".join(p.strip() for p in (site, building, floor, room) if p and p.strip())


# ---------------------------------------------------------------- init
def _pre_migration_backup(path, backup_dir):
    """Copy the database (SQLite online backup) before any migration touches it."""
    import sqlite3 as _s
    os.makedirs(backup_dir, exist_ok=True)
    dest = os.path.join(backup_dir, "evli_db_pre-migration_%s.db" % datetime.now().strftime("%Y%m%d_%H%M%S"))
    src = _s.connect(path, timeout=30)
    dst = _s.connect(dest)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return dest


def migrate_file(path, backup_dir, logger=None):
    """Bring the database file at `path` up to SCHEMA_VERSION. Safe to call repeatedly."""
    from .migrations import MIGRATIONS
    conn = connect(path)
    try:
        d = DB(conn)
        has_data = bool(d.val("SELECT 1 FROM sqlite_master WHERE type='table' AND name='assets'")) and \
            bool(d.val("SELECT 1 FROM users LIMIT 1")) if d.val("SELECT 1 FROM sqlite_master WHERE name='users'") else False
        ver = d.val("PRAGMA user_version")
        if has_data and ver < SCHEMA_VERSION:
            try:
                b = _pre_migration_backup(path, backup_dir)
                if logger:
                    logger.info("Pre-migration backup written: %s", b)
            except Exception as e:  # refuse to migrate without a backup
                raise RuntimeError("Could not back up the database before upgrading: %s" % e)
        d.conn.executescript(SCHEMA)  # v1 baseline, all IF NOT EXISTS
        ver = d.val("PRAGMA user_version")
        for v in sorted(MIGRATIONS):
            if ver < v:
                if v >= 4:   # table rebuilds (users) need foreign keys off; the pragma is a no-op inside a transaction
                    d.conn.execute("PRAGMA foreign_keys=OFF")
                d.conn.execute("BEGIN IMMEDIATE")
                try:
                    MIGRATIONS[v](d.conn)
                    d.conn.execute("PRAGMA user_version=%d" % v)
                    d.conn.execute("COMMIT")
                except BaseException:
                    d.conn.execute("ROLLBACK")
                    d.conn.execute("PRAGMA foreign_keys=ON")
                    raise
                ver = v
                d.conn.execute("PRAGMA foreign_keys=ON")
                if logger:
                    logger.info("Database migrated to schema version %d", v)
        fk = d.all("PRAGMA foreign_key_check")
        if fk and logger:
            logger.warning("foreign_key_check reports %d problem(s) (pre-existing data)", len(fk))
    finally:
        conn.close()


def init_db(app):
    import secrets
    from werkzeug.security import generate_password_hash
    path = app.config["DB_PATH"]
    os.makedirs(os.path.dirname(path), exist_ok=True)
    migrate_file(path, app.config["BACKUP_DIR"], app.logger)
    conn = connect(path)
    d = DB(conn)
    with d.tx():
        for k, v in DEFAULT_SETTINGS.items():
            d.run("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (k, v))
        if not d.val("SELECT 1 FROM users LIMIT 1"):
            pw = app.config.get("INITIAL_ADMIN_PASSWORD") or (secrets.token_urlsafe(9) + "aA1")
            d.run("INSERT INTO users(username,full_name,position,password_hash,role,must_change,created_at,password_changed_at) VALUES(?,?,?,?,?,?,?,?)",
                  ("admin", "System Administrator", "Administrator", generate_password_hash(pw), "super_admin", 1, now(), now()))
            d.run("UPDATE users SET access_scope='all' WHERE username='admin'")
            if not app.config.get("INITIAL_ADMIN_PASSWORD"):
                notice = os.path.join(os.path.dirname(path), "INITIAL_ADMIN_PASSWORD.txt")
                with open(notice, "w") as f:
                    f.write("EVLI Inventory System - first sign-in\nUsername: admin\nPassword: %s\n"
                            "You must change this password at first sign-in. This file is deleted automatically afterwards.\n" % pw)
                app.config["INITIAL_PASSWORD_FILE"] = notice
                app.config["INITIAL_PASSWORD"] = pw
        if not d.val("SELECT 1 FROM categories LIMIT 1"):
            for c in ["IT Equipment", "Laptop", "Desktop", "Office Furniture", "Office Equipment", "Vehicles", "Machinery & Tools",
                      "Appliances", "Medical/Laboratory Equipment", "Other"]:
                d.run("INSERT INTO categories(name) VALUES(?)", (c,))
        if not d.val("SELECT 1 FROM departments LIMIT 1"):
            for c in ["Information Technology", "Front Office", "Housekeeping", "Engineering", "Finance", "Human Resources",
                      "Sales & Marketing", "Purchasing", "Security", "Food & Beverage", "Administration"]:
                d.run("INSERT INTO departments(name) VALUES(?)", (c,))
        for table, names in (("room_types", ["Standard", "Deluxe", "Suite", "Executive", "Studio", "One Bedroom", "Two Bedroom", "Other"]),
                             ("room_statuses", ["Vacant", "Occupied", "Out of Order", "Out of Service", "Under Maintenance", "Renovation", "Active", "Inactive"]),
                             ("transfer_reasons", ["Guest room replacement", "Maintenance", "Repair", "Upgrade", "Renovation", "Temporary transfer",
                                                   "Room request", "Department request", "Replacement", "Installation", "Other"])):
            if not d.val("SELECT 1 FROM %s LIMIT 1" % table):
                for n in names:
                    d.run("INSERT INTO %s(name) VALUES(?)" % table, (n,))
        d.run("UPDATE users SET department_id=(SELECT id FROM departments WHERE active=1 ORDER BY (name='Information Technology') DESC, id LIMIT 1) WHERE username='admin' AND department_id IS NULL AND (SELECT COUNT(*) FROM users)=1")
        if not d.val("SELECT 1 FROM locations LIMIT 1"):
            d.run("INSERT INTO locations(site,building,floor,room,label) VALUES(?,?,?,?,?)",
                  ("Main Site", "Main Building", "1F", "Admin Office", "Main Site / Main Building / 1F / Admin Office"))
    conn.close()
