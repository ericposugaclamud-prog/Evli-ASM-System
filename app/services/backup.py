"""Backup / restore of the SQLite database (and optionally uploads)."""
import glob
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
import zipfile
from datetime import datetime

from ..constants import APP_VERSION
from ..db import SCHEMA_VERSION, audit, connect, DB, now, open_standalone

REQUIRED_TABLES = {"assets", "users", "audit_log", "settings", "locations", "employees", "inspections"}


def _stamp():
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _rm_sidecars(path):
    """Remove SQLite's -wal / -shm / -journal companions of a scratch copy (they used to be left behind in the backups folder)."""
    for suf in ("-wal", "-shm", "-journal"):
        try:
            os.remove(path + suf)
        except OSError:
            pass


def _db_copy(src_path, dest_path):
    src = sqlite3.connect(src_path, timeout=30)
    dst = sqlite3.connect(dest_path)
    try:
        src.backup(dst)
        dst.execute("PRAGMA journal_mode=DELETE")      # a backup is a single self-contained file: no -wal / -shm companions
    finally:
        dst.close()
        src.close()


def validate_db_file(path):
    """Returns (ok, message, info). Never modifies the file."""
    try:
        con = sqlite3.connect("file:%s?mode=ro" % path.replace("\\", "/"), uri=True, timeout=10)
    except sqlite3.Error as e:
        return False, "Cannot open file: %s" % e, {}
    try:
        try:
            if con.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                return False, "Integrity check failed: the file is damaged.", {}
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            missing = REQUIRED_TABLES - tables
            if missing:
                return False, "This is not an EVLI database (missing: %s)." % ", ".join(sorted(missing)), {}
            ver = con.execute("PRAGMA user_version").fetchone()[0]
            if ver > SCHEMA_VERSION:
                return False, "This backup was made by a newer version of the system (schema %d)." % ver, {}
            info = dict(assets=con.execute("SELECT COUNT(*) FROM assets").fetchone()[0],
                        users=con.execute("SELECT COUNT(*) FROM users WHERE role IN ('admin','super_admin') AND active=1").fetchone()[0],
                        schema=ver)
            if info["users"] < 1:
                return False, "The backup has no active administrator account; restoring it would lock everyone out.", {}
            return True, "Valid backup: %d assets." % info["assets"], info
        except sqlite3.Error as e:
            return False, "Not a valid database file: %s" % e, {}
    finally:
        con.close()


def record_run(app, kind, filename, ok, size=None, sha=None, detail="", verified=False, started=None):
    """Write a backup_runs row on its own connection (feeds the health dashboard). Never raises."""
    try:
        d = open_standalone(app)
        try:
            with d.tx():
                d.run("INSERT INTO backup_runs(ts,kind,filename,size_bytes,sha256,ok,verified,detail,duration_ms) VALUES(?,?,?,?,?,?,?,?,?)",
                      (now(), kind, filename, size, sha, 1 if ok else 0, 1 if verified else 0, (detail or "")[:500], int((time.time() - started) * 1000) if started else None))
        finally:
            d.conn.close()
    except Exception as e:
        app.logger.warning("backup run could not be logged: %s", e)


def make_backup(app, kind="manual", full=False):
    """Create a verified backup: copy -> integrity check -> checksum (+ manifest in full backups). Failures are logged and raised."""
    started = time.time()
    bdir = app.config["BACKUP_DIR"]
    os.makedirs(bdir, exist_ok=True)
    name = "evli_%s_%s_%s" % ("full" if full else "db", kind, _stamp())
    tmp_db = os.path.join(bdir, name + ".tmp")
    final = None
    try:
        _db_copy(app.config["DB_PATH"], tmp_db)
        ok, msg, info = validate_db_file(tmp_db)
        _rm_sidecars(tmp_db)
        if not ok:
            raise RuntimeError("Backup verification failed: " + msg)
        db_sha = sha256_file(tmp_db)
        if not full:
            final = os.path.join(bdir, name + ".db")
            os.replace(tmp_db, final)
            sha = sha256_file(final)
            with open(final + ".sha256", "w") as f:
                f.write("%s  %s\n" % (sha, os.path.basename(final)))
        else:
            final = os.path.join(bdir, name + ".zip")
            up = app.config["UPLOAD_DIR"]
            files = [f for f in sorted(os.listdir(up)) if os.path.isfile(os.path.join(up, f))]
            with zipfile.ZipFile(final + ".part", "w", zipfile.ZIP_DEFLATED) as z:
                z.write(tmp_db, "evli.db")
                for f in files:
                    z.write(os.path.join(up, f), "uploads/" + f)
                z.writestr("manifest.json", json.dumps({"app": "EVLI Asset Management System", "version": APP_VERSION, "created": now(), "assets": info["assets"], "schema": info["schema"],
                                                         "db_sha256": db_sha, "upload_files": len(files)}, indent=2))
            os.replace(final + ".part", final)
            sha = sha256_file(final)
            with open(final + ".sha256", "w") as f:
                f.write("%s  %s\n" % (sha, os.path.basename(final)))
        record_run(app, kind, os.path.basename(final), True, os.path.getsize(final), sha, "Verified: %s" % msg, verified=True, started=started)
        return final
    except Exception as e:
        record_run(app, kind, os.path.basename(final) if final else name, False, detail=str(e), started=started)
        raise
    finally:
        for p in (tmp_db, (final + ".part") if final else None):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
        _rm_sidecars(tmp_db)


def list_backups(app):
    out = []
    for p in glob.glob(os.path.join(app.config["BACKUP_DIR"], "evli_*")) + glob.glob(os.path.join(app.config["BACKUP_DIR"], "picasso_*")):
        if p.endswith((".db", ".zip")):
            st = os.stat(p)
            base = os.path.basename(p)
            parts = base.split("_")
            out.append(dict(name=base, size=st.st_size, mtime=datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
                            kind=parts[2] if len(parts) > 2 else "?", full=base.endswith(".zip")))
    return sorted(out, key=lambda x: x["mtime"], reverse=True)


def safe_path(app, name):
    base = os.path.basename(name or "")
    p = os.path.join(app.config["BACKUP_DIR"], base)
    if not base.startswith(("evli_", "picasso_")) or not os.path.isfile(p):
        return None
    return p


def restore(app, path, user):
    """Validate, take a safety backup, then copy the backup INTO the live database using SQLite's backup API."""
    tmpdir = tempfile.mkdtemp(prefix="evli_restore_")
    try:
        src_db, uploads_dir = path, None
        if path.endswith(".zip"):
            with zipfile.ZipFile(path) as z:
                names = z.namelist()
                inner = "evli.db" if "evli.db" in names else ("picasso.db" if "picasso.db" in names else None)
                if inner is None:
                    raise RuntimeError("The ZIP does not contain a database file (evli.db).")
                z.extract(inner, tmpdir)
                for n in names:
                    if n.startswith("uploads/") and not n.endswith("/") and ".." not in n and "\\" not in n:
                        z.extract(n, tmpdir)
                src_db = os.path.join(tmpdir, inner)
                uploads_dir = os.path.join(tmpdir, "uploads")
        ok, msg, info = validate_db_file(src_db)
        if not ok:
            raise RuntimeError(msg)
        safety = make_backup(app, kind="pre-restore", full=False)
        src = sqlite3.connect(src_db)
        dst = sqlite3.connect(app.config["DB_PATH"], timeout=60)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        if uploads_dir and os.path.isdir(uploads_dir):
            for f in os.listdir(uploads_dir):
                target = os.path.join(app.config["UPLOAD_DIR"], f)
                if not os.path.exists(target):
                    shutil.copy2(os.path.join(uploads_dir, f), target)
        from ..db import migrate_file
        migrate_file(app.config["DB_PATH"], app.config["BACKUP_DIR"], app.logger)
        d = open_standalone(app)
        try:
            with d.tx():
                with app.app_context():
                    audit("Restore performed", "Backup", os.path.basename(path), "Restored %d assets; safety backup %s" % (info["assets"], os.path.basename(safety)), user=user, db=d)
        finally:
            d.conn.close()
        record_run(app, "restore", os.path.basename(path), True, detail="Restored %d assets" % info["assets"], verified=True)
        return info, safety
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def verify_backup(app, name):
    """Re-check an existing backup file without touching the live database. Returns (ok, message)."""
    path = safe_path(app, name)
    if not path:
        return False, "Backup file not found."
    tmpdir = tempfile.mkdtemp(prefix="evli_verify_")
    try:
        sidecar = path + ".sha256"
        if os.path.exists(sidecar):
            want = open(sidecar).read().split()[0]
            if sha256_file(path) != want:
                return False, "The file's checksum no longer matches: it was changed or damaged after it was written."
        db_path, manifest = path, None
        if path.endswith(".zip"):
            with zipfile.ZipFile(path) as z:
                bad = z.testzip()
                if bad:
                    return False, "The ZIP is damaged (%s)." % bad
                inner = "evli.db" if "evli.db" in z.namelist() else ("picasso.db" if "picasso.db" in z.namelist() else None)
                if not inner:
                    return False, "The ZIP has no database inside."
                z.extract(inner, tmpdir)
                db_path = os.path.join(tmpdir, inner)
                if "manifest.json" in z.namelist():
                    manifest = json.loads(z.read("manifest.json").decode("utf-8"))
        ok, msg, info = validate_db_file(db_path)
        if not ok:
            return False, msg
        if manifest and manifest.get("db_sha256") and sha256_file(db_path) != manifest["db_sha256"]:
            return False, "The database inside does not match the checksum recorded when the backup was made."
        if manifest and manifest.get("assets") is not None and manifest["assets"] != info["assets"]:
            return False, "The asset count differs from the manifest (%s vs %s)." % (info["assets"], manifest["assets"])
        return True, msg + " Checksums match."
    except (zipfile.BadZipFile, OSError, ValueError) as e:
        return False, "Cannot read the backup: %s" % e
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
        _rm_sidecars(path)


def restore_test(app, name=None):
    """Prove a backup can really be restored: restore it into a SEPARATE temporary copy, upgrade that copy to the current schema, and check it
    (integrity, foreign keys, audit-trail hash chain, asset count). The live database is never touched. Returns (ok, message)."""
    from ..db import DB, connect, migrate_file, verify_audit_chain
    started = time.time()
    names = [b["name"] for b in list_backups(app) if b["full"] or b["kind"] in ("auto", "manual")]
    name = name or (names[0] if names else None)
    if not name:
        record_run(app, "restore-test", None, False, detail="There is no backup to test", started=started)
        return False, "There is no backup to test."
    path = safe_path(app, name)
    tmpdir = tempfile.mkdtemp(prefix="evli_rtest_")
    try:
        ok, msg = verify_backup(app, name)
        if not ok:
            raise RuntimeError(msg)
        work = os.path.join(tmpdir, "restored.db")
        if path.endswith(".zip"):
            with zipfile.ZipFile(path) as z:
                inner = "evli.db" if "evli.db" in z.namelist() else "picasso.db"
                with z.open(inner) as src, open(work, "wb") as dst:
                    shutil.copyfileobj(src, dst)
        else:
            shutil.copyfile(path, work)
        before = sqlite3.connect(work).execute("SELECT COUNT(*) FROM assets").fetchone()[0]
        migrate_file(work, os.path.join(tmpdir, "bk"), app.logger)          # the copy is brought up to date exactly as a real restore would be
        con = connect(work)
        try:
            d = DB(con)
            if d.val("PRAGMA integrity_check") != "ok":
                raise RuntimeError("Integrity check failed on the restored copy.")
            if con.execute("PRAGMA foreign_key_check").fetchall():
                raise RuntimeError("Foreign-key problems found in the restored copy.")
            bad = verify_audit_chain(d)
            if bad is not None:
                raise RuntimeError("The audit trail's hash chain is broken at entry #%s in the backup." % bad)
            after = d.val("SELECT COUNT(*) FROM assets")
            if after != before:
                raise RuntimeError("Asset count changed during restore (%s -> %s)." % (before, after))
            admins = d.val("SELECT COUNT(*) FROM users WHERE role IN ('admin','super_admin') AND active=1")
            if not admins:
                raise RuntimeError("The restored copy has no active administrator.")
        finally:
            con.close()
        record_run(app, "restore-test", name, True, detail="Restored into a separate copy: %d assets, integrity and audit chain OK" % after, verified=True, started=started)
        return True, "Restore test passed for %s (%d assets, audit chain intact)." % (name, after)
    except Exception as e:
        record_run(app, "restore-test", name, False, detail=str(e), started=started)
        return False, str(e)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def prune(app, keep, keep_premigration=5):
    """Retention: `keep` newest automatic backups; the newest few pre-migration / pre-restore safety backups. Sidecar checksum files go with their backup."""
    groups = {"auto": keep, "pre-migration": keep_premigration, "pre-restore": keep_premigration}
    allb = list_backups(app)
    for kind, n in groups.items():
        for b in [x for x in allb if x["kind"] == kind][max(1, n):]:
            for suffix in ("", ".sha256"):
                try:
                    os.remove(os.path.join(app.config["BACKUP_DIR"], b["name"] + suffix))
                except OSError:
                    pass


def status(app):
    """Facts for the health dashboard: last good backup, overdue?, last verification / restore test."""
    d = open_standalone(app)
    try:
        def last(sql, a=()):
            return d.one(sql, a)
        lastok = last("SELECT * FROM backup_runs WHERE ok=1 AND kind IN ('auto','manual') ORDER BY id DESC LIMIT 1")
        lastfail = last("SELECT * FROM backup_runs WHERE ok=0 ORDER BY id DESC LIMIT 1")
        rtest = last("SELECT * FROM backup_runs WHERE kind='restore-test' ORDER BY id DESC LIMIT 1")
        overdue_h = float(d.val("SELECT value FROM settings WHERE key='backup_overdue_hours'") or 36)
        enabled = d.val("SELECT value FROM settings WHERE key='auto_backup'") == "1"
        age_h = None
        if lastok:
            age_h = (datetime.now() - datetime.strptime(lastok["ts"], "%Y-%m-%d %H:%M:%S")).total_seconds() / 3600.0
        elif list_backups(app):
            newest = list_backups(app)[0]
            age_h = (datetime.now() - datetime.strptime(newest["mtime"], "%Y-%m-%d %H:%M:%S")).total_seconds() / 3600.0
        return dict(last_ok=lastok, last_fail=lastfail, restore_test=rtest, age_hours=age_h, overdue=(enabled and (age_h is None or age_h > overdue_h)), enabled=enabled,
                    overdue_hours=overdue_h, count=len(list_backups(app)))
    finally:
        d.conn.close()


def start_auto_backup(app):
    """Compatibility entry point (run.py): starts the background monitor, which owns the scheduled backup."""
    from . import monitor
    return monitor.start(app)
