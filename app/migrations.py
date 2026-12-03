"""Versioned, additive schema migrations for the EVLI Inventory System.

Rules (see docs/ARCHITECTURE.md):
  * Migrations only ADD tables, columns, indexes and triggers. Data is never dropped.
    (The one table rebuild - `users`, needed to widen the role CHECK constraint - copies every row.)
  * A file backup is taken automatically before any migration touches an existing database.
  * Each migration runs in one transaction; if anything fails, nothing is applied.
  * PRAGMA user_version records the schema level. Version 1 = original Picasso schema.
"""

MIGRATIONS = {}


def migration(version):
    def deco(fn):
        MIGRATIONS[version] = fn
        return fn
    return deco


ALL_ROLES = "'super_admin','admin','officer','inventory_officer','dept_rep','inspector','approver','viewer'"


@migration(2)
def v2(conn):
    ex = conn.execute
    # ---- users: widen role CHECK, add email/department/session fields (rows are copied, none lost)
    ex("""CREATE TABLE users_v2 (
      id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE COLLATE NOCASE, full_name TEXT NOT NULL,
      position TEXT, password_hash TEXT NOT NULL,
      role TEXT NOT NULL CHECK (role IN (%s)),
      active INTEGER NOT NULL DEFAULT 1, must_change INTEGER NOT NULL DEFAULT 0,
      created_at TEXT NOT NULL, last_login TEXT,
      email TEXT, department_id INTEGER REFERENCES departments(id), photo_stored TEXT,
      notify_email INTEGER NOT NULL DEFAULT 1, session_version INTEGER NOT NULL DEFAULT 1,
      password_changed_at TEXT)""" % ALL_ROLES)
    ex("""INSERT INTO users_v2(id,username,full_name,position,password_hash,role,active,must_change,created_at,last_login,password_changed_at)
          SELECT id,username,full_name,position,password_hash,role,active,must_change,created_at,last_login,created_at FROM users""")
    ex("DROP TABLE users")
    ex("ALTER TABLE users_v2 RENAME TO users")
    ex("CREATE INDEX IF NOT EXISTS ix_users_email ON users(email)")

    # ---- disposal candidates (automatic list; reconciled from asset condition)
    ex("""CREATE TABLE IF NOT EXISTS disposal_candidates (
      id INTEGER PRIMARY KEY, asset_id INTEGER NOT NULL REFERENCES assets(id),
      condition TEXT NOT NULL, source TEXT, flagged_at TEXT NOT NULL, resolved_at TEXT, resolution TEXT)""")
    ex("CREATE UNIQUE INDEX IF NOT EXISTS ux_cand_open ON disposal_candidates(asset_id) WHERE resolved_at IS NULL")

    # ---- disposal requests (approval workflow). The legacy `disposals` table is kept and still receives the final record.
    ex("""CREATE TABLE IF NOT EXISTS disposal_requests (
      id INTEGER PRIMARY KEY, request_no TEXT NOT NULL UNIQUE,
      asset_id INTEGER NOT NULL REFERENCES assets(id),
      status TEXT NOT NULL CHECK (status IN ('Pending Approval','Returned','Approved','Rejected','Completed','Cancelled')),
      reason TEXT NOT NULL, method TEXT, est_value REAL,
      inspection_id INTEGER REFERENCES inspections(id),
      asset_condition TEXT, book_value REAL, findings TEXT, damage_description TEXT, prev_status TEXT,
      requested_by TEXT NOT NULL, requested_at TEXT NOT NULL, remarks TEXT,
      decided_by TEXT, decided_at TEXT, decision_note TEXT, approval_ref TEXT,
      disposal_date TEXT, final_value REAL, completed_by TEXT, completed_at TEXT,
      legacy_disposal_id INTEGER, updated_at TEXT)""")
    ex("CREATE UNIQUE INDEX IF NOT EXISTS ux_dreq_active ON disposal_requests(asset_id) WHERE status IN ('Pending Approval','Returned','Approved')")
    ex("CREATE INDEX IF NOT EXISTS ix_dreq_status ON disposal_requests(status)")
    ex("""CREATE TABLE IF NOT EXISTS disposal_events (
      id INTEGER PRIMARY KEY, request_id INTEGER NOT NULL REFERENCES disposal_requests(id),
      event TEXT NOT NULL, by_user TEXT, note TEXT, ts TEXT NOT NULL)""")
    ex("CREATE INDEX IF NOT EXISTS ix_devent_req ON disposal_events(request_id)")
    ex("""CREATE TRIGGER IF NOT EXISTS trg_dreq_no_delete BEFORE DELETE ON disposal_requests
          BEGIN SELECT RAISE(ABORT, 'Disposal requests are permanent records'); END""")
    ex("""CREATE TRIGGER IF NOT EXISTS trg_dreq_final_lock BEFORE UPDATE ON disposal_requests
          WHEN OLD.status IN ('Completed','Rejected','Cancelled')
          BEGIN SELECT RAISE(ABORT, 'A closed disposal record cannot be changed'); END""")
    ex("""CREATE TRIGGER IF NOT EXISTS trg_devent_no_update BEFORE UPDATE ON disposal_events
          BEGIN SELECT RAISE(ABORT, 'Disposal history is permanent'); END""")
    ex("""CREATE TRIGGER IF NOT EXISTS trg_devent_no_delete BEFORE DELETE ON disposal_events
          BEGIN SELECT RAISE(ABORT, 'Disposal history is permanent'); END""")
    # legacy completed-disposal rows become read-only too
    ex("""CREATE TRIGGER IF NOT EXISTS trg_disposals_no_update BEFORE UPDATE ON disposals
          BEGIN SELECT RAISE(ABORT, 'Completed disposal records cannot be changed'); END""")
    ex("""CREATE TRIGGER IF NOT EXISTS trg_disposals_no_delete BEFORE DELETE ON disposals
          BEGIN SELECT RAISE(ABORT, 'Completed disposal records cannot be deleted'); END""")
    # disposed/retired/lost assets can never receive new assignments or transfers (defence in depth)
    ex("""CREATE TRIGGER IF NOT EXISTS trg_no_assign_inactive BEFORE INSERT ON assignments
          WHEN (SELECT status FROM assets WHERE id=NEW.asset_id) IN ('Disposed','Retired','Lost')
          BEGIN SELECT RAISE(ABORT, 'Disposed, retired or lost assets cannot be assigned'); END""")
    ex("""CREATE TRIGGER IF NOT EXISTS trg_no_transfer_inactive BEFORE INSERT ON transfers
          WHEN (SELECT status FROM assets WHERE id=NEW.asset_id) IN ('Disposed','Retired','Lost')
          BEGIN SELECT RAISE(ABORT, 'Disposed, retired or lost assets cannot be transferred'); END""")

    # ---- bulk import
    ex("""CREATE TABLE IF NOT EXISTS import_batches (
      id INTEGER PRIMARY KEY, batch_no TEXT NOT NULL UNIQUE, filename TEXT, file_type TEXT,
      uploaded_by TEXT, uploaded_at TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'Staged' CHECK (status IN ('Staged','Confirmed','Cancelled')),
      total_rows INTEGER NOT NULL DEFAULT 0, imported_rows INTEGER NOT NULL DEFAULT 0, rejected_rows INTEGER NOT NULL DEFAULT 0,
      confirmed_at TEXT, confirmed_by TEXT, summary TEXT)""")
    ex("""CREATE TABLE IF NOT EXISTS import_rows (
      id INTEGER PRIMARY KEY, batch_id INTEGER NOT NULL REFERENCES import_batches(id),
      row_no INTEGER NOT NULL, data TEXT NOT NULL, errors TEXT,
      status TEXT NOT NULL DEFAULT 'Error' CHECK (status IN ('Valid','Error','Imported','Rejected','Skipped')),
      asset_id TEXT)""")
    ex("CREATE INDEX IF NOT EXISTS ix_irow_batch ON import_rows(batch_id)")

    # ---- optional e-mail notifications (queued; failures never block a transaction)
    ex("""CREATE TABLE IF NOT EXISTS email_outbox (
      id INTEGER PRIMARY KEY, event TEXT NOT NULL, to_addr TEXT NOT NULL, subject TEXT NOT NULL, body TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'Queued' CHECK (status IN ('Queued','Sent','Failed','Skipped')),
      attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT, created_at TEXT NOT NULL, sent_at TEXT)""")
    ex("CREATE INDEX IF NOT EXISTS ix_outbox_status ON email_outbox(status)")

    # ---- performance indexes
    for sql in (
        "CREATE INDEX IF NOT EXISTS ix_assets_cond ON assets(condition)",
        "CREATE INDEX IF NOT EXISTS ix_assets_arch ON assets(archived)",
        "CREATE INDEX IF NOT EXISTS ix_assets_acq ON assets(acquisition_date)",
        "CREATE INDEX IF NOT EXISTS ix_assets_cat ON assets(category_id)",
        "CREATE INDEX IF NOT EXISTS ix_assets_serial_nc ON assets(serial_no COLLATE NOCASE)",
        "CREATE INDEX IF NOT EXISTS ix_audit_mod_rec ON audit_log(module, record)",
        "CREATE INDEX IF NOT EXISTS ix_audit_ts ON audit_log(ts)",
        "CREATE INDEX IF NOT EXISTS ix_insp_asset_id ON inspections(asset_id, id)",
        "CREATE INDEX IF NOT EXISTS ix_maint_status_date ON maintenance(status, maint_date)",
        "CREATE INDEX IF NOT EXISTS ix_disp_asset ON disposals(asset_id)",
        "CREATE INDEX IF NOT EXISTS ix_attempts_ts ON login_attempts(ts)",
    ):
        ex(sql)


ALL_ROLES_V3 = "'super_admin','admin','officer','inventory_officer','dept_user','dept_rep','inspector','approver','viewer'"


@migration(3)
def v3(conn):
    """Hotel edition: rooms, room movements/inspections, department/inventory access grants, per-user access scope."""
    ex = conn.execute
    # ---- users: add 'dept_user' role and access_scope (rows copied; existing users keep property-wide access except Department Reps)
    ex("""CREATE TABLE users_v3 (
      id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE COLLATE NOCASE, full_name TEXT NOT NULL,
      position TEXT, password_hash TEXT NOT NULL,
      role TEXT NOT NULL CHECK (role IN (%s)),
      active INTEGER NOT NULL DEFAULT 1, must_change INTEGER NOT NULL DEFAULT 0,
      created_at TEXT NOT NULL, last_login TEXT,
      email TEXT, department_id INTEGER REFERENCES departments(id), photo_stored TEXT,
      notify_email INTEGER NOT NULL DEFAULT 1, session_version INTEGER NOT NULL DEFAULT 1,
      password_changed_at TEXT,
      access_scope TEXT NOT NULL DEFAULT 'department' CHECK (access_scope IN ('all','department')))""" % ALL_ROLES_V3)
    ex("""INSERT INTO users_v3(id,username,full_name,position,password_hash,role,active,must_change,created_at,last_login,email,department_id,photo_stored,
                              notify_email,session_version,password_changed_at,access_scope)
          SELECT id,username,full_name,position,password_hash,role,active,must_change,created_at,last_login,email,department_id,photo_stored,
                 notify_email,session_version,password_changed_at, CASE WHEN role='dept_rep' THEN 'department' ELSE 'all' END FROM users""")
    ex("DROP TABLE users")
    ex("ALTER TABLE users_v3 RENAME TO users")
    ex("CREATE INDEX IF NOT EXISTS ix_users_email ON users(email)")
    ex("CREATE INDEX IF NOT EXISTS ix_users_dept ON users(department_id)")

    # ---- simple masters
    for t in ("room_types", "room_statuses", "transfer_reasons"):
        ex("CREATE TABLE IF NOT EXISTS %s (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE, active INTEGER NOT NULL DEFAULT 1)" % t)

    # ---- Room Master
    ex("""CREATE TABLE IF NOT EXISTS rooms (
      id INTEGER PRIMARY KEY, room_no TEXT NOT NULL, floor TEXT NOT NULL, building TEXT,
      room_type_id INTEGER REFERENCES room_types(id), status_id INTEGER REFERENCES room_statuses(id),
      department_id INTEGER REFERENCES departments(id), location_id INTEGER REFERENCES locations(id),
      active INTEGER NOT NULL DEFAULT 1, remarks TEXT,
      created_at TEXT NOT NULL, created_by TEXT, updated_at TEXT, updated_by TEXT)""")
    ex("CREATE UNIQUE INDEX IF NOT EXISTS ux_rooms_no ON rooms(COALESCE(building,'') COLLATE NOCASE, room_no COLLATE NOCASE)")
    ex("CREATE INDEX IF NOT EXISTS ix_rooms_floor ON rooms(floor)")
    ex("ALTER TABLE assets ADD COLUMN room_id INTEGER REFERENCES rooms(id)")
    ex("CREATE INDEX IF NOT EXISTS ix_assets_room ON assets(room_id)")
    ex("CREATE INDEX IF NOT EXISTS ix_assets_dept ON assets(department_id)")
    ex("CREATE INDEX IF NOT EXISTS ix_assets_loc ON assets(location_id)")
    ex("CREATE INDEX IF NOT EXISTS ix_assets_status ON assets(status)")

    # ---- expected equipment per room (configuration; changes are audited)
    ex("""CREATE TABLE IF NOT EXISTS room_expected (
      id INTEGER PRIMARY KEY, room_id INTEGER NOT NULL REFERENCES rooms(id), asset_id INTEGER NOT NULL REFERENCES assets(id),
      added_at TEXT NOT NULL, added_by TEXT, UNIQUE(room_id, asset_id))""")
    ex("CREATE INDEX IF NOT EXISTS ix_rexp_asset ON room_expected(asset_id)")

    # ---- permanent movement history (assign to room / room-to-room / back to a location)
    ex("""CREATE TABLE IF NOT EXISTS room_movements (
      id INTEGER PRIMARY KEY, asset_id INTEGER NOT NULL REFERENCES assets(id),
      kind TEXT NOT NULL CHECK (kind IN ('Assign','Transfer','Remove','Relocate')),
      from_room_id INTEGER REFERENCES rooms(id), to_room_id INTEGER REFERENCES rooms(id),
      from_text TEXT, to_text TEXT,
      from_dept_id INTEGER REFERENCES departments(id), to_dept_id INTEGER REFERENCES departments(id),
      from_location_id INTEGER REFERENCES locations(id), to_location_id INTEGER REFERENCES locations(id),
      moved_at TEXT NOT NULL, reason TEXT, remarks TEXT, created_by TEXT NOT NULL, created_by_dept TEXT, created_at TEXT NOT NULL)""")
    ex("CREATE INDEX IF NOT EXISTS ix_rmov_asset ON room_movements(asset_id, id)")
    ex("CREATE INDEX IF NOT EXISTS ix_rmov_from ON room_movements(from_room_id)")
    ex("CREATE INDEX IF NOT EXISTS ix_rmov_to ON room_movements(to_room_id)")
    ex("""CREATE TRIGGER IF NOT EXISTS trg_rmov_no_update BEFORE UPDATE ON room_movements
          BEGIN SELECT RAISE(ABORT, 'Movement history is permanent'); END""")
    ex("""CREATE TRIGGER IF NOT EXISTS trg_rmov_no_delete BEFORE DELETE ON room_movements
          BEGIN SELECT RAISE(ABORT, 'Movement history is permanent'); END""")
    ex("""CREATE TRIGGER IF NOT EXISTS trg_rmov_no_inactive BEFORE INSERT ON room_movements
          WHEN (SELECT status FROM assets WHERE id=NEW.asset_id) IN ('Disposed','Retired','Lost')
          BEGIN SELECT RAISE(ABORT, 'Disposed, retired or lost assets cannot be moved'); END""")

    # ---- room inspections (expected vs actual); permanent once filed
    ex("""CREATE TABLE IF NOT EXISTS room_inspections (
      id INTEGER PRIMARY KEY, insp_no TEXT NOT NULL UNIQUE, room_id INTEGER NOT NULL REFERENCES rooms(id),
      inspection_date TEXT NOT NULL, inspector_name TEXT NOT NULL, notes TEXT, created_by TEXT NOT NULL, created_at TEXT NOT NULL)""")
    ex("""CREATE TABLE IF NOT EXISTS room_inspection_items (
      id INTEGER PRIMARY KEY, room_insp_id INTEGER NOT NULL REFERENCES room_inspections(id), asset_id INTEGER NOT NULL REFERENCES assets(id),
      expected INTEGER NOT NULL DEFAULT 1,
      result TEXT NOT NULL CHECK (result IN ('Found','Missing','Damaged','Wrong Equipment','Requires Maintenance','Requires Replacement','Extra','Wrong Room')),
      actual_room_id INTEGER REFERENCES rooms(id), notes TEXT, inspection_id INTEGER REFERENCES inspections(id))""")
    ex("CREATE INDEX IF NOT EXISTS ix_rii_insp ON room_inspection_items(room_insp_id)")
    ex("CREATE INDEX IF NOT EXISTS ix_rii_asset ON room_inspection_items(asset_id, id)")
    for t in ("room_inspections", "room_inspection_items"):
        ex("CREATE TRIGGER IF NOT EXISTS trg_%s_no_update BEFORE UPDATE ON %s BEGIN SELECT RAISE(ABORT, 'Inspection records are permanent'); END" % (t, t))
        ex("CREATE TRIGGER IF NOT EXISTS trg_%s_no_delete BEFORE DELETE ON %s BEGIN SELECT RAISE(ABORT, 'Inspection records are permanent'); END" % (t, t))

    # ---- inventory access grants: WHAT a user/department may reach beyond its own department, and WHICH actions are allowed there
    ex("""CREATE TABLE IF NOT EXISTS access_grants (
      id INTEGER PRIMARY KEY, user_id INTEGER REFERENCES users(id), dept_id INTEGER REFERENCES departments(id),
      scope_type TEXT NOT NULL CHECK (scope_type IN ('department','category','location','room')),
      scope_id INTEGER NOT NULL, perms TEXT NOT NULL, note TEXT, active INTEGER NOT NULL DEFAULT 1,
      created_by TEXT, created_at TEXT NOT NULL,
      CHECK (user_id IS NOT NULL OR dept_id IS NOT NULL))""")
    ex("CREATE INDEX IF NOT EXISTS ix_grants_user ON access_grants(user_id, active)")
    ex("CREATE INDEX IF NOT EXISTS ix_grants_dept ON access_grants(dept_id, active)")


ALL_ROLES_V4 = "'super_admin','admin','officer','inventory_officer','dept_user','dept_rep','inspector','approver','viewer','purchasing_officer'"


@migration(4)
def v4(conn):
    """Purchasing module: Purchasing Officer role, purchases + purchase lines, assets linked to the purchase that created them,
    import batches that can hold purchases. (Runs with foreign keys OFF - see db.migrate_file - because `users` is rebuilt.)"""
    ex = conn.execute
    ex("""CREATE TABLE users_v4 (
      id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE COLLATE NOCASE, full_name TEXT NOT NULL,
      position TEXT, password_hash TEXT NOT NULL,
      role TEXT NOT NULL CHECK (role IN (%s)),
      active INTEGER NOT NULL DEFAULT 1, must_change INTEGER NOT NULL DEFAULT 0,
      created_at TEXT NOT NULL, last_login TEXT,
      email TEXT, department_id INTEGER REFERENCES departments(id), photo_stored TEXT,
      notify_email INTEGER NOT NULL DEFAULT 1, session_version INTEGER NOT NULL DEFAULT 1,
      password_changed_at TEXT,
      access_scope TEXT NOT NULL DEFAULT 'department' CHECK (access_scope IN ('all','department')))""" % ALL_ROLES_V4)
    ex("""INSERT INTO users_v4(id,username,full_name,position,password_hash,role,active,must_change,created_at,last_login,email,department_id,photo_stored,
                              notify_email,session_version,password_changed_at,access_scope)
          SELECT id,username,full_name,position,password_hash,role,active,must_change,created_at,last_login,email,department_id,photo_stored,
                 notify_email,session_version,password_changed_at,access_scope FROM users""")
    ex("DROP TABLE users")
    ex("ALTER TABLE users_v4 RENAME TO users")
    ex("CREATE INDEX IF NOT EXISTS ix_users_email ON users(email)")
    ex("CREATE INDEX IF NOT EXISTS ix_users_dept ON users(department_id)")

    ex("""CREATE TABLE IF NOT EXISTS purchases (
      id INTEGER PRIMARY KEY, purchase_no TEXT NOT NULL UNIQUE, po_no TEXT, supplier TEXT NOT NULL, invoice_no TEXT,
      purchase_date TEXT NOT NULL, remarks TEXT,
      status TEXT NOT NULL DEFAULT 'Recorded' CHECK (status IN ('Recorded','Voided')),
      source TEXT NOT NULL DEFAULT 'Manual', batch_id INTEGER REFERENCES import_batches(id),
      line_count INTEGER NOT NULL DEFAULT 0, unit_count INTEGER NOT NULL DEFAULT 0, total_cost REAL NOT NULL DEFAULT 0,
      created_by TEXT NOT NULL, created_at TEXT NOT NULL, updated_by TEXT, updated_at TEXT,
      void_reason TEXT, voided_by TEXT, voided_at TEXT)""")
    ex("CREATE INDEX IF NOT EXISTS ix_pur_date ON purchases(purchase_date)")
    ex("CREATE INDEX IF NOT EXISTS ix_pur_supplier ON purchases(supplier COLLATE NOCASE)")
    ex("""CREATE TABLE IF NOT EXISTS purchase_lines (
      id INTEGER PRIMARY KEY, purchase_id INTEGER NOT NULL REFERENCES purchases(id), line_no INTEGER NOT NULL,
      item_name TEXT NOT NULL, description TEXT, category_id INTEGER REFERENCES categories(id), brand TEXT, model TEXT,
      quantity INTEGER NOT NULL CHECK (quantity >= 1), unit_cost REAL NOT NULL DEFAULT 0, warranty_expiry TEXT,
      department_id INTEGER REFERENCES departments(id), remarks TEXT)""")
    ex("CREATE INDEX IF NOT EXISTS ix_pline_pur ON purchase_lines(purchase_id)")
    ex("ALTER TABLE assets ADD COLUMN purchase_id INTEGER REFERENCES purchases(id)")
    ex("ALTER TABLE assets ADD COLUMN purchase_line_id INTEGER REFERENCES purchase_lines(id)")
    ex("CREATE INDEX IF NOT EXISTS ix_assets_purchase ON assets(purchase_id)")
    ex("ALTER TABLE import_batches ADD COLUMN kind TEXT NOT NULL DEFAULT 'assets'")
    ex("""CREATE TRIGGER IF NOT EXISTS trg_pur_no_delete BEFORE DELETE ON purchases
          BEGIN SELECT RAISE(ABORT, 'Purchase records are permanent; void them instead'); END""")
    ex("""CREATE TRIGGER IF NOT EXISTS trg_pline_no_delete BEFORE DELETE ON purchase_lines
          BEGIN SELECT RAISE(ABORT, 'Purchase lines are permanent'); END""")
    ex("""CREATE TRIGGER IF NOT EXISTS trg_pur_void_final BEFORE UPDATE ON purchases WHEN OLD.status='Voided'
          BEGIN SELECT RAISE(ABORT, 'A voided purchase cannot be changed'); END""")


ALL_ROLES_V5 = ALL_ROLES_V4 + ",'dept_admin'"


@migration(5)
def v5(conn):
    """Purchases belong to a department (the Purchasing Officer's assigned department) and new roles: Department Administrator.
    Runs with foreign keys OFF (see db.migrate_file)."""
    ex = conn.execute
    ex("""CREATE TABLE users_v5 (
      id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE COLLATE NOCASE, full_name TEXT NOT NULL,
      position TEXT, password_hash TEXT NOT NULL,
      role TEXT NOT NULL CHECK (role IN (%s)),
      active INTEGER NOT NULL DEFAULT 1, must_change INTEGER NOT NULL DEFAULT 0,
      created_at TEXT NOT NULL, last_login TEXT,
      email TEXT, department_id INTEGER REFERENCES departments(id), photo_stored TEXT,
      notify_email INTEGER NOT NULL DEFAULT 1, session_version INTEGER NOT NULL DEFAULT 1,
      password_changed_at TEXT,
      access_scope TEXT NOT NULL DEFAULT 'department' CHECK (access_scope IN ('all','department')))""" % ALL_ROLES_V5)
    ex("""INSERT INTO users_v5(id,username,full_name,position,password_hash,role,active,must_change,created_at,last_login,email,department_id,photo_stored,
                              notify_email,session_version,password_changed_at,access_scope)
          SELECT id,username,full_name,position,password_hash,role,active,must_change,created_at,last_login,email,department_id,photo_stored,
                 notify_email,session_version,password_changed_at,access_scope FROM users""")
    ex("DROP TABLE users")
    ex("ALTER TABLE users_v5 RENAME TO users")
    ex("CREATE INDEX IF NOT EXISTS ix_users_email ON users(email)")
    ex("CREATE INDEX IF NOT EXISTS ix_users_dept ON users(department_id)")
    # purchasing officers are always department-limited from now on
    ex("UPDATE users SET access_scope='department' WHERE role='purchasing_officer'")
    ex("ALTER TABLE purchases ADD COLUMN department_id INTEGER REFERENCES departments(id)")
    # purchases recorded under 2.3.0: the department of their assets (when every asset went to one department)
    ex("""UPDATE purchases SET department_id=(SELECT MIN(a.department_id) FROM assets a WHERE a.purchase_id=purchases.id)
          WHERE (SELECT COUNT(DISTINCT a.department_id) FROM assets a WHERE a.purchase_id=purchases.id AND a.department_id IS NOT NULL)=1
            AND NOT EXISTS (SELECT 1 FROM assets a WHERE a.purchase_id=purchases.id AND a.department_id IS NULL)""")
    ex("CREATE INDEX IF NOT EXISTS ix_pur_dept ON purchases(department_id)")


@migration(6)
def v6(conn):
    """Computer specifications (Laptop / Desktop): OS version, CPU, RAM, ROM size and ROM type, plus `source_ref`,
    a hidden key that lets the masterlist import be re-run without creating duplicates. Additive only."""
    ex = conn.execute
    for col in ("os_version", "cpu", "ram", "rom", "rom_type", "source_ref"):
        ex("ALTER TABLE assets ADD COLUMN %s TEXT" % col)
    ex("CREATE UNIQUE INDEX IF NOT EXISTS ux_assets_source_ref ON assets(source_ref) WHERE source_ref IS NOT NULL")
    # Existing installations get the two categories; a brand-new database gets them with the other defaults in db.init_db.
    if ex("SELECT 1 FROM categories LIMIT 1").fetchone():
        for name in ("Laptop", "Desktop"):
            ex("INSERT OR IGNORE INTO categories(name, active) VALUES(?,1)", (name,))


@migration(7)
def v7(conn):
    """Custom roles and per-user permission overrides. `users` is rebuilt without the fixed role list (the role is now validated by the application,
    because a custom role is stored as 'custom:<id>'). Every row is copied. Runs with foreign keys OFF (see db.migrate_file)."""
    ex = conn.execute
    ex("""CREATE TABLE users_v7 (
      id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE COLLATE NOCASE, full_name TEXT NOT NULL,
      position TEXT, password_hash TEXT NOT NULL,
      role TEXT NOT NULL,
      active INTEGER NOT NULL DEFAULT 1, must_change INTEGER NOT NULL DEFAULT 0,
      created_at TEXT NOT NULL, last_login TEXT,
      email TEXT, department_id INTEGER REFERENCES departments(id), photo_stored TEXT,
      notify_email INTEGER NOT NULL DEFAULT 1, session_version INTEGER NOT NULL DEFAULT 1,
      password_changed_at TEXT,
      access_scope TEXT NOT NULL DEFAULT 'department' CHECK (access_scope IN ('all','department')))""")
    ex("""INSERT INTO users_v7(id,username,full_name,position,password_hash,role,active,must_change,created_at,last_login,email,department_id,photo_stored,
                              notify_email,session_version,password_changed_at,access_scope)
          SELECT id,username,full_name,position,password_hash,role,active,must_change,created_at,last_login,email,department_id,photo_stored,
                 notify_email,session_version,password_changed_at,access_scope FROM users""")
    ex("DROP TABLE users")
    ex("ALTER TABLE users_v7 RENAME TO users")
    ex("CREATE INDEX IF NOT EXISTS ix_users_email ON users(email)")
    ex("CREATE INDEX IF NOT EXISTS ix_users_dept ON users(department_id)")
    ex("""CREATE TABLE IF NOT EXISTS custom_roles (
      id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE, description TEXT,
      perms TEXT NOT NULL, dept_only INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1,
      created_by TEXT, created_at TEXT NOT NULL, updated_by TEXT, updated_at TEXT)""")
    ex("""CREATE TABLE IF NOT EXISTS user_permission_overrides (
      user_id INTEGER NOT NULL REFERENCES users(id), perm TEXT NOT NULL, effect TEXT NOT NULL CHECK (effect IN ('allow','deny')),
      created_by TEXT, created_at TEXT NOT NULL, PRIMARY KEY (user_id, perm))""")


@migration(8)
def v8(conn):
    """Add workload-oriented indexes for common asset, room and purchasing filters.
    Index-only migration: no rows are rewritten and no business data is changed."""
    ex = conn.execute
    statements = (
        "CREATE INDEX IF NOT EXISTS ix_assets_dept_status_arch ON assets(department_id, status, archived)",
        "CREATE INDEX IF NOT EXISTS ix_assets_room_status_arch ON assets(room_id, status, archived)",
        "CREATE INDEX IF NOT EXISTS ix_assets_loc_status_arch ON assets(location_id, status, archived)",
        "CREATE INDEX IF NOT EXISTS ix_assets_created_id ON assets(created_at, id)",
        "CREATE INDEX IF NOT EXISTS ix_room_expected_room_asset ON room_expected(room_id, asset_id)",
        "CREATE INDEX IF NOT EXISTS ix_disposal_asset_status ON disposal_requests(asset_id, status)",
        "CREATE INDEX IF NOT EXISTS ix_purchases_dept_date ON purchases(department_id, purchase_date)",
    )
    for statement in statements:
        ex(statement)


@migration(9)
def v9(conn):
    """Add QR activity and room verification session records. Additive only."""
    ex = conn.execute
    ex("""CREATE TABLE IF NOT EXISTS qr_activity (
      id INTEGER PRIMARY KEY, user_id INTEGER REFERENCES users(id), username TEXT NOT NULL,
      asset_row_id INTEGER REFERENCES assets(id), asset_id TEXT NOT NULL,
      action TEXT NOT NULL, previous_values TEXT, new_values TEXT,
      location TEXT, department TEXT, remarks TEXT, created_at TEXT NOT NULL,
      ip TEXT)""")
    ex("CREATE INDEX IF NOT EXISTS ix_qr_activity_asset_time ON qr_activity(asset_id, created_at)")
    ex("CREATE INDEX IF NOT EXISTS ix_qr_activity_user_time ON qr_activity(user_id, created_at)")
    ex("""CREATE TABLE IF NOT EXISTS room_qr_sessions (
      id INTEGER PRIMARY KEY, room_id INTEGER NOT NULL REFERENCES rooms(id),
      inspector_name TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'Open',
      created_by TEXT NOT NULL, created_at TEXT NOT NULL, closed_at TEXT,
      notes TEXT)""")
    ex("CREATE INDEX IF NOT EXISTS ix_room_qr_sessions_room_time ON room_qr_sessions(room_id, created_at)")
    ex("""CREATE TABLE IF NOT EXISTS room_qr_scans (
      id INTEGER PRIMARY KEY, session_id INTEGER NOT NULL REFERENCES room_qr_sessions(id),
      asset_id INTEGER NOT NULL REFERENCES assets(id), expected INTEGER NOT NULL,
      result TEXT NOT NULL, scanned_by TEXT NOT NULL, scanned_at TEXT NOT NULL,
      remarks TEXT, UNIQUE(session_id, asset_id))""")
    ex("CREATE INDEX IF NOT EXISTS ix_room_qr_scans_session_result ON room_qr_scans(session_id, result)")


@migration(10)
def v10(conn):
    """Add department-level QR verification sessions; additive and independent of existing inventory records."""
    ex = conn.execute
    ex("""CREATE TABLE IF NOT EXISTS department_qr_sessions (
      id INTEGER PRIMARY KEY, department_id INTEGER NOT NULL REFERENCES departments(id),
      inspector_name TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'Open',
      created_by TEXT NOT NULL, created_at TEXT NOT NULL, closed_at TEXT,
      notes TEXT)""")
    ex("CREATE INDEX IF NOT EXISTS ix_department_qr_sessions_dept_time ON department_qr_sessions(department_id, created_at)")
    ex("""CREATE TABLE IF NOT EXISTS department_qr_scans (
      id INTEGER PRIMARY KEY, session_id INTEGER NOT NULL REFERENCES department_qr_sessions(id),
      asset_id INTEGER NOT NULL REFERENCES assets(id), expected INTEGER NOT NULL,
      result TEXT NOT NULL, scanned_by TEXT NOT NULL, scanned_at TEXT NOT NULL,
      remarks TEXT, UNIQUE(session_id, asset_id))""")
    ex("CREATE INDEX IF NOT EXISTS ix_department_qr_scans_session_result ON department_qr_scans(session_id, result)")
    ex("""CREATE TABLE IF NOT EXISTS room_qr_expected (
      session_id INTEGER NOT NULL REFERENCES room_qr_sessions(id),
      asset_id INTEGER NOT NULL REFERENCES assets(id), PRIMARY KEY(session_id, asset_id))""")
    ex("""CREATE TABLE IF NOT EXISTS department_qr_expected (
      session_id INTEGER NOT NULL REFERENCES department_qr_sessions(id),
      asset_id INTEGER NOT NULL REFERENCES assets(id), PRIMARY KEY(session_id, asset_id))""")
    # Append-only event and snapshot tables; session headers alone may be completed/annotated.
    for table in ("qr_activity", "room_qr_scans", "department_qr_scans", "room_qr_expected", "department_qr_expected"):
        ex("CREATE TRIGGER IF NOT EXISTS trg_%s_no_update BEFORE UPDATE ON %s BEGIN SELECT RAISE(ABORT, 'QR audit records are immutable'); END" % (table, table))
        ex("CREATE TRIGGER IF NOT EXISTS trg_%s_no_delete BEFORE DELETE ON %s BEGIN SELECT RAISE(ABORT, 'QR audit records are immutable'); END" % (table, table))


@migration(11)
def v11(conn):
    """Data repair, no records added or removed: blank cost cells that older imports saved as empty TEXT become 'no value' (NULL).
    An empty string is not NULL, so COALESCE(cost, ...) returned it as the asset's value and cost filters / sorting counted such assets
    as worth more than anything. Real amounts, dates, IDs, QR codes, users and permissions are not touched."""
    for col in ("acquisition_cost", "purchase_cost"):
        conn.execute("UPDATE assets SET %s=NULL WHERE typeof(%s)='text' AND trim(%s)=''" % (col, col, col))


@migration(12)
def v12(conn):
    """EVLI Asset Management System 3.0 - security, approvals, notifications, data quality, offline sync and monitoring.

    STRICTLY ADDITIVE. No existing row is deleted or rewritten, no asset ID / QR identifier / user / audit record is touched.
      * new columns on `users` (MFA, suspension, lock) and `assets` (row `version` for conflict detection) - all nullable or defaulted;
      * new tables (security events, sessions, password history, permission-change history, notifications, approvals,
        data-quality resolutions, offline drafts, backup runs, application errors, heartbeats);
      * protective triggers (append-only history; the initiator of an approval can never decide it);
      * a few settings are brought up to date ONLY where they still hold the untouched old default value.
    """
    ex = conn.execute
    # ---- users: MFA, suspension, lock
    for col, ddl in (("mfa_secret", "TEXT"), ("mfa_enabled", "INTEGER NOT NULL DEFAULT 0"), ("mfa_recovery", "TEXT"),
                     ("mfa_last_step", "INTEGER NOT NULL DEFAULT 0"), ("mfa_enrolled_at", "TEXT"),
                     ("suspended", "INTEGER NOT NULL DEFAULT 0"), ("suspended_reason", "TEXT"), ("suspended_at", "TEXT"),
                     ("deactivated_at", "TEXT"), ("last_login_ip", "TEXT")):
        ex("ALTER TABLE users ADD COLUMN %s %s" % (col, ddl))
    # ---- assets: monotonically increasing row version (offline-sync conflict detection)
    ex("ALTER TABLE assets ADD COLUMN version INTEGER NOT NULL DEFAULT 1")
    ex("""CREATE TRIGGER IF NOT EXISTS trg_assets_version AFTER UPDATE ON assets WHEN NEW.version = OLD.version
          BEGIN UPDATE assets SET version = version + 1 WHERE id = NEW.id; END""")

    # ---- security events (append-only; only the review columns can be completed later)
    ex("""CREATE TABLE IF NOT EXISTS security_events (
      id INTEGER PRIMARY KEY, ts TEXT NOT NULL, event_type TEXT NOT NULL, severity TEXT NOT NULL DEFAULT 'info',
      username TEXT, user_id INTEGER, actor TEXT, ip TEXT, user_agent TEXT, detail TEXT,
      needs_review INTEGER NOT NULL DEFAULT 0, resolved_at TEXT, resolved_by TEXT, resolution_note TEXT)""")
    ex("CREATE INDEX IF NOT EXISTS ix_secev_ts ON security_events(ts)")
    ex("CREATE INDEX IF NOT EXISTS ix_secev_type_ts ON security_events(event_type, ts)")
    ex("CREATE INDEX IF NOT EXISTS ix_secev_review ON security_events(needs_review, resolved_at)")
    ex("CREATE INDEX IF NOT EXISTS ix_secev_user_ts ON security_events(username, ts)")
    ex("CREATE TRIGGER IF NOT EXISTS trg_secev_no_delete BEFORE DELETE ON security_events BEGIN SELECT RAISE(ABORT, 'Security events are permanent'); END")
    ex("""CREATE TRIGGER IF NOT EXISTS trg_secev_only_review BEFORE UPDATE ON security_events
          WHEN OLD.ts IS NOT NEW.ts OR OLD.event_type IS NOT NEW.event_type OR OLD.severity IS NOT NEW.severity OR OLD.username IS NOT NEW.username
            OR OLD.user_id IS NOT NEW.user_id OR OLD.actor IS NOT NEW.actor OR OLD.ip IS NOT NEW.ip OR OLD.detail IS NOT NEW.detail
            OR OLD.needs_review IS NOT NEW.needs_review OR (OLD.resolved_at IS NOT NULL)
          BEGIN SELECT RAISE(ABORT, 'Security events can only be reviewed once, never edited'); END""")

    # ---- server-side session registry (token is stored only as a SHA-256 hash)
    ex("""CREATE TABLE IF NOT EXISTS user_sessions (
      id INTEGER PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, user_id INTEGER NOT NULL REFERENCES users(id),
      created_at TEXT NOT NULL, last_seen TEXT NOT NULL, last_seen_ts REAL NOT NULL, ip TEXT, user_agent TEXT,
      mfa_verified INTEGER NOT NULL DEFAULT 0, revoked_at TEXT, revoked_by TEXT, revoke_reason TEXT, ended_at TEXT)""")
    ex("CREATE INDEX IF NOT EXISTS ix_usess_user ON user_sessions(user_id, ended_at, revoked_at)")

    ex("""CREATE TABLE IF NOT EXISTS password_history (
      id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), password_hash TEXT NOT NULL, created_at TEXT NOT NULL)""")
    ex("CREATE INDEX IF NOT EXISTS ix_pwhist_user ON password_history(user_id, id)")

    # ---- permission / role change history (append-only)
    ex("""CREATE TABLE IF NOT EXISTS permission_changes (
      id INTEGER PRIMARY KEY, ts TEXT NOT NULL, actor TEXT NOT NULL, target_type TEXT NOT NULL, target_id TEXT, target_name TEXT,
      change_type TEXT NOT NULL, before_value TEXT, after_value TEXT, detail TEXT)""")
    ex("CREATE INDEX IF NOT EXISTS ix_permchg_ts ON permission_changes(ts)")
    ex("CREATE TRIGGER IF NOT EXISTS trg_permchg_no_update BEFORE UPDATE ON permission_changes BEGIN SELECT RAISE(ABORT, 'Permission history is permanent'); END")
    ex("CREATE TRIGGER IF NOT EXISTS trg_permchg_no_delete BEFORE DELETE ON permission_changes BEGIN SELECT RAISE(ABORT, 'Permission history is permanent'); END")

    # ---- two-person rule for disposal, enforced by the database as well as the application (applies to NEW decisions only)
    ex("""CREATE TRIGGER IF NOT EXISTS trg_disposal_two_person BEFORE UPDATE ON disposal_requests
          WHEN OLD.status = 'Pending Approval' AND NEW.status IN ('Approved','Rejected','Returned') AND NEW.decided_by IS OLD.requested_by
          BEGIN SELECT RAISE(ABORT, 'The person who requested a disposal cannot decide it'); END""")

    # ---- notifications (one row per recipient so read state and role-based visibility are exact)
    ex("""CREATE TABLE IF NOT EXISTS notifications (
      id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), kind TEXT NOT NULL, severity TEXT NOT NULL DEFAULT 'info',
      title TEXT NOT NULL, body TEXT, link TEXT, entity_type TEXT, entity_id TEXT, dedupe_key TEXT,
      created_at TEXT NOT NULL, read_at TEXT)""")
    ex("CREATE INDEX IF NOT EXISTS ix_notif_user ON notifications(user_id, read_at, id)")
    ex("CREATE UNIQUE INDEX IF NOT EXISTS ux_notif_dedupe ON notifications(user_id, dedupe_key) WHERE dedupe_key IS NOT NULL")
    ex("CREATE TRIGGER IF NOT EXISTS trg_notif_no_delete BEFORE DELETE ON notifications WHEN OLD.read_at IS NULL BEGIN SELECT RAISE(ABORT, 'Unread notifications are kept'); END")

    # ---- two-person approvals
    ex("""CREATE TABLE IF NOT EXISTS approvals (
      id INTEGER PRIMARY KEY, ref_no TEXT NOT NULL UNIQUE, kind TEXT NOT NULL, title TEXT NOT NULL, summary TEXT,
      entity_type TEXT, entity_id INTEGER, department_id INTEGER REFERENCES departments(id), payload TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'Pending' CHECK (status IN ('Pending','Approved','Rejected','Cancelled')),
      requested_by TEXT NOT NULL, requested_by_id INTEGER NOT NULL REFERENCES users(id), requested_at TEXT NOT NULL,
      decided_by TEXT, decided_by_id INTEGER REFERENCES users(id), decided_at TEXT, decision_note TEXT, applied_at TEXT)""")
    ex("CREATE INDEX IF NOT EXISTS ix_appr_status ON approvals(status, id)")
    ex("CREATE INDEX IF NOT EXISTS ix_appr_entity ON approvals(entity_type, entity_id, status)")
    ex("CREATE TRIGGER IF NOT EXISTS trg_appr_no_delete BEFORE DELETE ON approvals BEGIN SELECT RAISE(ABORT, 'Approval records are permanent'); END")
    ex("""CREATE TRIGGER IF NOT EXISTS trg_appr_two_person BEFORE UPDATE ON approvals
          WHEN NEW.status = 'Approved' AND (NEW.decided_by_id IS NULL OR NEW.decided_by_id = OLD.requested_by_id)
          BEGIN SELECT RAISE(ABORT, 'The person who requested a transaction cannot approve it'); END""")
    ex("""CREATE TRIGGER IF NOT EXISTS trg_appr_final BEFORE UPDATE ON approvals
          WHEN OLD.status <> 'Pending' AND (NEW.status IS NOT OLD.status OR NEW.decided_by_id IS NOT OLD.decided_by_id
               OR NEW.payload IS NOT OLD.payload OR NEW.requested_by_id IS NOT OLD.requested_by_id)
          BEGIN SELECT RAISE(ABORT, 'A decided approval can no longer be changed'); END""")

    # ---- data quality: findings are computed live; people may acknowledge / waive them with a note (history kept)
    ex("""CREATE TABLE IF NOT EXISTS dq_resolutions (
      id INTEGER PRIMARY KEY, rule TEXT NOT NULL, subject TEXT NOT NULL, asset_id INTEGER REFERENCES assets(id),
      status TEXT NOT NULL CHECK (status IN ('Acknowledged','Waived')), note TEXT NOT NULL, resolved_by TEXT NOT NULL, resolved_at TEXT NOT NULL)""")
    ex("CREATE INDEX IF NOT EXISTS ix_dqres_subject ON dq_resolutions(rule, subject, id)")
    ex("CREATE TRIGGER IF NOT EXISTS trg_dqres_no_update BEFORE UPDATE ON dq_resolutions BEGIN SELECT RAISE(ABORT, 'History is permanent'); END")
    ex("CREATE TRIGGER IF NOT EXISTS trg_dqres_no_delete BEFORE DELETE ON dq_resolutions BEGIN SELECT RAISE(ABORT, 'History is permanent'); END")

    # ---- offline drafts received from phones/tablets (validated, never silently overwriting newer server data)
    ex("""CREATE TABLE IF NOT EXISTS offline_drafts (
      id INTEGER PRIMARY KEY, client_id TEXT NOT NULL UNIQUE, user_id INTEGER NOT NULL REFERENCES users(id), kind TEXT NOT NULL,
      asset_id INTEGER REFERENCES assets(id), payload TEXT NOT NULL, base_version INTEGER, captured_at TEXT, received_at TEXT NOT NULL,
      status TEXT NOT NULL CHECK (status IN ('Applied','Conflict','Rejected')), result TEXT, resolved_by TEXT, resolved_at TEXT)""")
    ex("CREATE INDEX IF NOT EXISTS ix_offline_status ON offline_drafts(status, id)")
    ex("CREATE TRIGGER IF NOT EXISTS trg_offline_no_delete BEFORE DELETE ON offline_drafts BEGIN SELECT RAISE(ABORT, 'Records are permanent'); END")

    # ---- monitoring
    ex("""CREATE TABLE IF NOT EXISTS backup_runs (
      id INTEGER PRIMARY KEY, ts TEXT NOT NULL, kind TEXT NOT NULL, filename TEXT, size_bytes INTEGER, sha256 TEXT,
      ok INTEGER NOT NULL, verified INTEGER NOT NULL DEFAULT 0, detail TEXT, duration_ms INTEGER)""")
    ex("CREATE INDEX IF NOT EXISTS ix_backup_runs_ts ON backup_runs(ts)")
    ex("""CREATE TABLE IF NOT EXISTS app_errors (
      id INTEGER PRIMARY KEY, ts TEXT NOT NULL, ref TEXT, method TEXT, path TEXT, username TEXT, error_type TEXT, message TEXT)""")
    ex("CREATE INDEX IF NOT EXISTS ix_app_errors_ts ON app_errors(ts)")
    ex("CREATE TABLE IF NOT EXISTS system_heartbeat (name TEXT PRIMARY KEY, last_beat TEXT NOT NULL, detail TEXT, ok INTEGER NOT NULL DEFAULT 1)")

    # ---- settings: only where the stored value is still the untouched old default
    def upd(key, old, new):
        conn.execute("UPDATE settings SET value=? WHERE key=? AND value=?", (new, key, old))
    for old_name in ("EVLI Inventory System", "Picasso Property Inventory System"):
        upd("brand_name", old_name, "EVLI Asset Management System")
        upd("smtp_from_name", old_name, "EVLI Asset Management System")
    upd("session_minutes", "480", "60")                  # shared hotel PCs: idle sign-out after 1 hour (was 8)
    upd("ui_theme", "picasso", "navy")                   # navy / white / blue design; the gold-accent preset is retired
    upd("ui_theme_accent", "#f5b800", "#2563eb")
    upd("ui_theme_primary", "#1f4fd8", "#1d4ed8")
    upd("ui_theme_dark", "#14161c", "#0b1f3a")
    # departments allowed to audit EVERY room (Housekeeping, IT, Engineering, Finance), chosen from the department names that exist today
    ids = [r[0] for r in conn.execute("SELECT id, name FROM departments").fetchall()
           if any(k in (r[1] or "").lower() for k in ("housekeep", "engineer", "information tech", "finance"))
           or (r[1] or "").strip().lower() in ("it", "hk", "eng", "fin")]
    conn.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('room_audit_departments',?)", (",".join(str(i) for i in sorted(ids)),))
