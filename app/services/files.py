import os
import uuid

from flask import current_app
from werkzeug.utils import secure_filename

from ..constants import ALLOWED_UPLOADS, IMAGE_EXT, MAX_UPLOAD_MB
import shutil
import subprocess

from ..db import get_setting, now

MAGIC = {"jpg": b"\xff\xd8", "jpeg": b"\xff\xd8", "png": b"\x89PNG", "gif": b"GIF8", "pdf": b"%PDF",
         "webp": b"RIFF"}


def save_uploads(d, files, entity_type, entity_id, user, caption=""):
    saved, errors = 0, []
    for f in files:
        if not f or not f.filename:
            continue
        name = secure_filename(f.filename) or "file"
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if ext not in ALLOWED_UPLOADS:
            errors.append("%s: file type .%s is not allowed" % (f.filename, ext or "?"))
            continue
        head = f.stream.read(8)
        f.stream.seek(0, os.SEEK_END)
        size = f.stream.tell()
        f.stream.seek(0)
        if size > MAX_UPLOAD_MB * 1024 * 1024:
            errors.append("%s: larger than %d MB" % (f.filename, MAX_UPLOAD_MB))
            continue
        if ext in MAGIC and not head.startswith(MAGIC[ext]):
            errors.append("%s: content does not match its file type" % f.filename)
            continue
        stored = uuid.uuid4().hex + "." + ext
        dest = os.path.join(current_app.config["UPLOAD_DIR"], stored)
        f.save(dest)
        bad = _scan(dest)
        if bad:
            os.remove(dest)
            errors.append("%s: rejected by the virus scanner (%s)" % (f.filename, bad))
            continue
        d.run("INSERT INTO attachments(entity_type,entity_id,filename,stored_name,is_image,caption,uploaded_by,uploaded_at)"
              " VALUES(?,?,?,?,?,?,?,?)",
              (entity_type, entity_id, name, stored, 1 if ext in IMAGE_EXT else 0, caption, user, now()))
        saved += 1
    return saved, errors


def attachments_for(d, entity_type, entity_id):
    return d.all("SELECT * FROM attachments WHERE entity_type=? AND entity_id=? ORDER BY id", (entity_type, entity_id))


def _scan(path):
    """Optional anti-malware hook. Set `av_scan_command` in settings, e.g.  clamscan --no-summary {file}
    (exit code 0 = clean, 1 = infected). Disabled when empty or when the program is not installed. Returns a reason or ''."""
    cmd = (get_setting("av_scan_command") or "").strip()
    if not cmd or "{file}" not in cmd:
        return ""
    parts = [p.replace("{file}", path) for p in cmd.split()]
    if not shutil.which(parts[0]):
        return ""
    try:
        r = subprocess.run(parts, capture_output=True, timeout=60)
    except Exception:
        return "scan failed"
    return "malware detected" if r.returncode == 1 else ("scan error" if r.returncode not in (0, 1) else "")
