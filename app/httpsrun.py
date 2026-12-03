"""Runtime helpers for the secure-HTTPS mode: find Caddy, write and validate its settings, check ports, publish the phone certificate.
Used by supervisor.py (the Windows launcher) and scripts/https_setup.py (the setup wizard). No Flask import."""
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import time

from . import httpsconf as hc

_NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def is_windows():
    return os.name == "nt"


def is_admin():
    if not is_windows():
        return hasattr(os, "geteuid") and os.geteuid() == 0
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def caddy_path(root, cfg=None):
    """caddy.exe: EVLI_CADDY_EXE, then the setting, then <install folder>\\caddy\\caddy.exe, then PATH. None when missing."""
    names = ("caddy.exe",) if is_windows() else ("caddy",)
    cands = [os.environ.get("EVLI_CADDY_EXE") or "", (cfg or {}).get("caddy_exe") or ""] + [os.path.join(root, "caddy", n) for n in names]
    for c in cands:
        if c and os.path.isfile(c):
            return c
    return shutil.which("caddy")


def port_busy(port, host="127.0.0.1"):
    s = socket.socket()
    s.settimeout(0.5)
    try:
        return s.connect_ex((host, port)) == 0
    finally:
        s.close()


def run(exe, args, timeout=30):
    """Run Caddy briefly. Returns (exit code, combined output). Never raises."""
    try:
        r = subprocess.run([exe] + list(args), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout, creationflags=_NOWIN)
        return r.returncode, r.stdout.decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        return 124, "timed out after %d seconds" % timeout
    except OSError as e:
        return 126, str(e)


def write_caddyfile(cfg, data_root, ips):
    p = hc.paths(data_root)
    for k in ("dir", "storage", "public", "logs"):
        os.makedirs(p[k], exist_ok=True)
    text = hc.render_caddyfile(cfg, ips, p, hc.computer_name())
    tmp = p["caddyfile"] + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, p["caddyfile"])
    return p["caddyfile"]


def validate_caddyfile(exe, path):
    code, out = run(exe, ["validate", "--config", path, "--adapter", "caddyfile"], 45)
    return code == 0, out.strip()[-1500:]


def preflight(root, data_root, cfg, ips):
    """Everything that must be true before Caddy is started. Returns (ok, message, caddy_exe).
    On any failure the supervisor keeps the system reachable over plain HTTP (see supervisor.py) and shows this message."""
    exe = caddy_path(root, cfg)
    if not exe:
        return False, "caddy.exe was not found. Run SETUP_HTTPS.bat (it downloads Caddy), or copy caddy.exe into the 'caddy' folder next to START_EVLI_INVENTORY_SYSTEM.bat.", None
    code, out = run(exe, ["version"], 15)
    if code != 0:
        return False, "caddy.exe does not run on this computer (%s). Download it again with SETUP_HTTPS.bat." % (out.strip()[:200] or "exit code %d" % code), exe
    busy = []
    ports = [(cfg["https_port"], "HTTPS port %d" % cfg["https_port"]), (cfg["legacy_http_port"], "old HTTP port %d" % cfg["legacy_http_port"]),
             (cfg["admin_port"], "Caddy control port %d" % cfg["admin_port"]), (cfg["app_port"], "application port %d" % cfg["app_port"])]
    if cfg["redirect_port_80"]:
        ports.append((80, "port 80"))
    for port, label in ports:
        if port_busy(port):
            busy.append(label)
    if busy:
        return False, "These ports are already used by another program: %s. Close that program (for example IIS, Skype or another web server) or choose other ports with SETUP_HTTPS.bat." % ", ".join(busy), exe
    try:
        path = write_caddyfile(cfg, data_root, ips)
    except hc.ConfigError as e:
        return False, str(e), exe
    ok, out = validate_caddyfile(exe, path)
    if not ok:
        return False, "Caddy rejected its settings: %s" % (out or "no details"), exe
    return True, "ok", exe


def _sha(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def trust_root_windows(path):
    """Add the root certificate to this computer's Trusted Root store (needs administrator). Returns (ok, message)."""
    if not is_windows():
        return False, "not Windows"
    code, out = run("certutil", ["-addstore", "-f", "Root", path], 30)
    return code == 0, out.strip()[-300:]


def publish_certificate(cfg, data_root, ips, org="EVLI Asset Management System", log=print):
    """Once Caddy has created its private root certificate: copy it where phones can download it, rewrite the phone-setup page and,
    when running as administrator on Windows, trust it on this computer. Safe to call repeatedly. Returns True when a certificate exists."""
    p = hc.paths(data_root)
    need_cert = cfg["mode"] == "lan" or cfg["also_lan"]
    os.makedirs(p["public"], exist_ok=True)
    page = hc.phone_setup_html(cfg, ips, org)
    try:
        with open(p["setup_page"], "w", encoding="utf-8") as f:
            f.write(page)
    except OSError as e:
        log("Could not write the phone-setup page: %s" % e)
    if not need_cert:
        return True
    if not os.path.isfile(p["root_crt"]):
        return False
    try:
        if not os.path.isfile(p["public_crt"]) or _sha(p["public_crt"]) != _sha(p["root_crt"]):
            shutil.copyfile(p["root_crt"], p["public_crt"])
            log("Security certificate for phones published: %s" % p["public_crt"])
    except OSError as e:
        log("Could not publish the certificate: %s" % e)
        return False
    if is_windows():
        digest = _sha(p["root_crt"])
        done = ""
        try:
            with open(p["trusted_marker"], "r") as f:
                done = f.read().strip()
        except OSError:
            pass
        if done != digest:
            if is_admin():
                ok, msg = trust_root_windows(p["root_crt"])
                if ok:
                    with open(p["trusted_marker"], "w") as f:
                        f.write(digest)
                    log("This computer now trusts the EVLI security certificate.")
                else:
                    log("Could not add the certificate to Windows: %s" % msg)
            else:
                log("Not running as administrator: browsers on THIS computer will warn about the certificate until you run SETUP_HTTPS.bat once as administrator.")
    return True


HOSTS_BEGIN, HOSTS_END = "# EVLI begin", "# EVLI end"


def hosts_path():
    return os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "drivers", "etc", "hosts")


def _strip_block(text):
    out, skip = [], False
    for ln in text.splitlines():
        if ln.strip() == HOSTS_BEGIN:
            skip = True
            continue
        if ln.strip() == HOSTS_END:
            skip = False
            continue
        if not skip:
            out.append(ln)
    return out


def set_local_name(domain, path=None):
    """Make THIS computer open `domain` directly (hosts file: domain -> 127.0.0.1). Other devices are not affected. Idempotent."""
    path = path or hosts_path()
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        lines = _strip_block(f.read())
    while lines and not lines[-1].strip():
        lines.pop()
    lines += ["", HOSTS_BEGIN, "127.0.0.1 %s" % domain, HOSTS_END, ""]
    with open(path, "w", encoding="utf-8", newline="\r\n" if is_windows() else "\n") as f:
        f.write("\n".join(lines))


def remove_local_name(path=None):
    path = path or hosts_path()
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return False
    if HOSTS_BEGIN not in text:
        return False
    with open(path, "w", encoding="utf-8", newline="\r\n" if is_windows() else "\n") as f:
        f.write("\n".join(_strip_block(text)) + "\n")
    return True


def write_status(data_root, state, message):
    """Small status file (https/status.json) so SETUP_HTTPS.bat and the support person can see what happened."""
    p = hc.paths(data_root)
    try:
        os.makedirs(p["dir"], exist_ok=True)
        with open(os.path.join(p["dir"], "status.json"), "w", encoding="utf-8") as f:
            json.dump({"state": state, "message": message, "time": time.strftime("%Y-%m-%d %H:%M:%S")}, f, indent=2)
    except OSError:
        pass


def read_status(data_root):
    try:
        with open(os.path.join(hc.paths(data_root)["dir"], "status.json"), "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def app_env(cfg, https_active, base=None):
    """Environment for the Python application. HTTPS mode: listens on this computer only and trusts the local Caddy."""
    env = dict(base if base is not None else os.environ)
    if https_active:
        env.update({"EVLI_PORT": str(cfg["app_port"]), "EVLI_BIND": "127.0.0.1", "EVLI_BEHIND_PROXY": "1",
                    "EVLI_PUBLIC_HTTPS_PORT": str(cfg["https_port"]), "EVLI_LEGACY_HTTP_PORT": str(cfg["legacy_http_port"]),
                    "EVLI_PUBLIC_HOST": cfg["domain"] if cfg["mode"] == "domain" else ""})
    return env


def python_exe():
    return sys.executable
