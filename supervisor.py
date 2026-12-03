"""EVLI Inventory System - supervisor (what START_EVLI_INVENTORY_SYSTEM.bat and the Windows startup task run).

It starts the application and, when secure HTTPS has been set up (SETUP_HTTPS.bat), Caddy in front of it, then keeps both alive:
  * a crashed program is restarted (waiting a little longer after each repeated failure);
  * an application that stops answering /healthz is restarted safely;
  * if Caddy cannot run at all (missing, rejected settings, port taken) the system is kept reachable over plain HTTP like before
    and the reason is written to logs\\supervisor.log and https\\status.json;
  * a changed LAN address updates Caddy's certificate by itself;
  * STOP_EVLI_INVENTORY_SYSTEM.bat (or Ctrl+C) stops Caddy first, then asks the application to finish its saves and close the database.
Without HTTPS settings it simply supervises the application exactly as before (plain HTTP on EVLI_PORT, default 8080).
The database, uploads, asset IDs, QR tags, users and permissions are never touched here.
"""
import logging
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from logging.handlers import RotatingFileHandler

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

from app import httpsconf as hc  # noqa: E402
from app import httpsrun as hr  # noqa: E402
from app.netutil import lan_ips  # noqa: E402

HEALTH_EVERY = 10          # seconds between application health checks
HEALTH_FAILS = 3           # consecutive failures before a restart
IP_WATCH_EVERY = 30
BACKOFF = (2, 4, 8, 15, 30, 60)
STABLE_AFTER = 120         # a program that ran this long is considered healthy again (backoff resets)
log = logging.getLogger("evli.supervisor")


def data_root():
    return os.environ.get("EVLI_DATA_ROOT") or os.environ.get("PICASSO_DATA_ROOT") or ROOT


def setup_logging(droot):
    d = os.path.join(droot, "logs")
    os.makedirs(d, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = RotatingFileHandler(os.path.join(d, "supervisor.log"), maxBytes=1_000_000, backupCount=5, encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    log.setLevel(logging.INFO)
    log.handlers[:] = [fh, sh]


class SingleInstance:
    """Only one supervisor per installation. The operating system drops the lock when the process dies, so a crash never blocks the next start."""
    def __init__(self, path):
        self.path, self.fh = path, None

    def acquire(self):
        self.fh = open(self.path, "a+")
        try:
            if os.name == "nt":
                import msvcrt
                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            self.fh.close()
            self.fh = None
            return False

    def release(self):
        if self.fh:
            try:
                if os.name == "nt":
                    import msvcrt
                    self.fh.seek(0)
                    msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
                self.fh.close()
            except OSError:
                pass
            self.fh = None


class Child:
    """One supervised program with restart back-off."""
    def __init__(self, name, argv, env=None, cwd=None):
        self.name, self.argv, self.env, self.cwd = name, argv, env, cwd
        self.proc = None
        self.started = 0.0
        self.failures = 0
        self.next_try = 0.0

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def start(self):
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        self.proc = subprocess.Popen(self.argv, env=self.env, cwd=self.cwd, creationflags=flags)
        self.started = time.time()
        log.info("%s started (process %d)", self.name, self.proc.pid)

    def note_exit(self):
        """Call when the process is found dead. Schedules the next start."""
        code = self.proc.returncode if self.proc else None
        ran = time.time() - self.started
        self.failures = 0 if ran >= STABLE_AFTER else self.failures + 1
        wait = BACKOFF[min(self.failures, len(BACKOFF)) - 1] if self.failures else BACKOFF[0]
        self.next_try = time.time() + wait
        log.warning("%s stopped unexpectedly (exit code %s after %d s). Restarting in %d s.", self.name, code, ran, wait)
        self.proc = None

    def wait_exit(self, seconds):
        end = time.time() + seconds
        while self.alive() and time.time() < end:
            time.sleep(0.25)
        return not self.alive()


def http_ok(url, timeout=3):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status == 200 and b"ok" in r.read(200)
    except Exception:
        return False


class Supervisor:
    def __init__(self):
        self.droot = data_root()
        self.dbdir = os.path.join(self.droot, "database")
        os.makedirs(self.dbdir, exist_ok=True)
        self.stop_file = os.path.join(self.dbdir, "supervisor.stop")
        self.pid_file = os.path.join(self.dbdir, "supervisor.pid")
        self.stopping = False
        self.cfg = None
        self.https = False
        self.app = None
        self.caddy = None
        self.exe = None
        self.ips = []
        self.health_fail = 0
        self.last_health = 0.0
        self.last_ipcheck = 0.0
        self.cert_published = False
        self.app_port = 8080
        self.legacy_port = 8080

    # ------------------------------------------------------------------ decide the mode
    def decide(self):
        self.legacy_port = int(os.environ.get("EVLI_PORT") or os.environ.get("PICASSO_PORT") or "8080")
        try:
            cfg = hc.load(self.droot)
        except hc.ConfigError as e:
            log.error("HTTPS settings are not usable, starting in plain HTTP mode: %s", e)
            hr.write_status(self.droot, "degraded", str(e))
            cfg = dict(hc.DEFAULTS)
        self.cfg = cfg
        self.app_port = self.legacy_port
        if not cfg["enabled"]:
            return
        cfg["legacy_http_port"] = int(cfg["legacy_http_port"] or self.legacy_port)
        self.ips = lan_ips(max_age=0)
        ok, msg, exe = hr.preflight(ROOT, self.droot, cfg, self.ips)
        if not ok:
            log.error("Secure HTTPS cannot start - the system stays available over plain HTTP. Reason: %s", msg)
            hr.write_status(self.droot, "degraded", msg)
            self.legacy_port = cfg["legacy_http_port"]
            self.app_port = self.legacy_port
            return
        self.exe, self.https = exe, True
        self.app_port = cfg["app_port"]
        self.legacy_port = cfg["legacy_http_port"]
        log.info("Secure HTTPS is on (%s mode, port %d). Application listens on 127.0.0.1:%d.", cfg["mode"], cfg["https_port"], self.app_port)

    # ------------------------------------------------------------------ programs
    def make_app(self):
        env = hr.app_env(self.cfg, self.https)
        if not self.https:
            env["EVLI_PORT"] = str(self.legacy_port)
        return Child("EVLI application", [hr.python_exe(), os.path.join(ROOT, "run.py")], env, ROOT)

    def make_caddy(self):
        p = hc.paths(self.droot)
        return Child("Caddy", [self.exe, "run", "--config", p["caddyfile"], "--adapter", "caddyfile"], None, hc.paths(self.droot)["dir"])

    def app_url(self):
        return "http://127.0.0.1:%d/healthz" % self.app_port

    def wait_app_ready(self, seconds=90):
        end = time.time() + seconds
        while time.time() < end and not self.stopping:
            if http_ok(self.app_url()):
                return True
            if not self.app.alive():
                return False
            time.sleep(1)
        return False

    def ask_app_to_stop(self):
        """The same safe shutdown request STOP_EVLI_INVENTORY_SYSTEM.bat uses (finishes saves, closes the database)."""
        try:
            with open(os.path.join(self.dbdir, "shutdown.token")) as f:
                tok = f.read().strip()
            req = urllib.request.Request("http://127.0.0.1:%d/_internal/shutdown" % self.app_port, data=b"", method="POST", headers={"X-Shutdown-Token": tok})
            urllib.request.urlopen(req, timeout=10).read()
            return True
        except Exception as e:
            log.warning("Could not ask the application to stop politely: %s", e)
            return False

    def stop_app(self, patience):
        if not self.app or not self.app.alive():
            return
        self.ask_app_to_stop()
        if not self.app.wait_exit(patience):
            log.warning("The application did not close within %d s; ending it (the database is crash-safe).", patience)
            self.app.proc.terminate()
            self.app.wait_exit(15)

    def stop_caddy(self):
        if not self.caddy or not self.caddy.alive():
            return
        hr.run(self.exe, ["stop", "--address", "127.0.0.1:%d" % self.cfg["admin_port"]], 15)
        if not self.caddy.wait_exit(15):
            self.caddy.proc.terminate()
            self.caddy.wait_exit(10)

    # ------------------------------------------------------------------ Caddy upkeep
    def publish_cert_async(self):
        """The root certificate appears a few seconds after Caddy first starts; publish it for phones as soon as it exists."""
        def work():
            for _ in range(60):
                if self.stopping:
                    return
                try:
                    if hr.publish_certificate(self.cfg, self.droot, self.ips, log=log.info):
                        self.cert_published = True
                        return
                except Exception as e:      # never let this helper disturb the system
                    log.warning("Certificate publishing problem: %s", e)
                    return
                time.sleep(1)
        threading.Thread(target=work, daemon=True).start()

    def check_ip_change(self):
        now = time.time()
        if now - self.last_ipcheck < IP_WATCH_EVERY:
            return
        self.last_ipcheck = now
        ips = lan_ips(max_age=0)
        if ips == self.ips or not self.caddy or not self.caddy.alive():
            return
        log.info("This computer's network address changed (%s -> %s). Updating the secure certificate.", ", ".join(self.ips) or "none", ", ".join(ips) or "none")
        old = self.ips
        self.ips = ips
        try:
            path = hr.write_caddyfile(self.cfg, self.droot, ips)
            ok, out = hr.validate_caddyfile(self.exe, path)
            if not ok:
                raise RuntimeError(out)
            code, out = hr.run(self.exe, ["reload", "--config", path, "--adapter", "caddyfile", "--address", "127.0.0.1:%d" % self.cfg["admin_port"]], 30)
            if code != 0:
                raise RuntimeError(out)
            hr.publish_certificate(self.cfg, self.droot, ips, log=log.info)
        except Exception as e:
            log.error("Could not apply the new address, keeping the previous settings: %s", e)
            self.ips = old
            try:
                hr.write_caddyfile(self.cfg, self.droot, old)
            except Exception:
                pass

    def check_app_health(self):
        now = time.time()
        if now - self.last_health < HEALTH_EVERY or not self.app.alive():
            return
        self.last_health = now
        if http_ok(self.app_url()):
            self.health_fail = 0
            return
        self.health_fail += 1
        log.warning("The application did not answer the health check (%d of %d).", self.health_fail, HEALTH_FAILS)
        if self.health_fail >= HEALTH_FAILS and now - self.app.started > 60:
            log.error("The application is not responding. Restarting it safely.")
            self.health_fail = 0
            self.stop_app(60)
            if self.app.proc is not None and not self.app.alive():
                self.app.next_try = time.time() + 2
                self.app.proc = None

    # ------------------------------------------------------------------ main loop
    def run(self):
        self.decide()
        self.app = self.make_app()
        if os.path.exists(self.stop_file):
            os.remove(self.stop_file)
        self.touch_pid()
        self.app.start()
        ready = self.wait_app_ready()
        if not ready:
            log.warning("The application is not answering yet; continuing to watch it.")
        if self.https:
            self.caddy = self.make_caddy()
            self.caddy.start()
            self.publish_cert_async()
            hr.write_status(self.droot, "running", "Secure HTTPS is on.")
        log.info("EVLI Inventory System is running. Use STOP_EVLI_INVENTORY_SYSTEM.bat to stop it.")
        last_pid_touch = 0.0
        while not self.stopping:
            if os.path.exists(self.stop_file):
                log.info("Stop requested.")
                break
            now = time.time()
            if now - last_pid_touch > 5:
                self.touch_pid()
                last_pid_touch = now
            for child in (self.app, self.caddy):
                if child is None:
                    continue
                if child.proc is not None and not child.alive():
                    child.note_exit()
                if child.proc is None and time.time() >= child.next_try:
                    self.restart(child)
            if self.app.alive():
                self.check_app_health()
            if self.https:
                self.check_ip_change()
            time.sleep(1)
        self.shutdown()

    def restart(self, child):
        try:
            if child is self.caddy:
                path = hr.write_caddyfile(self.cfg, self.droot, self.ips)
                ok, out = hr.validate_caddyfile(self.exe, path)
                if not ok:
                    log.error("Caddy's settings are not valid: %s", out)
                    child.failures += 1
                    child.next_try = time.time() + BACKOFF[min(child.failures, len(BACKOFF)) - 1]
                    return
            child.start()
            if child is self.caddy:
                self.publish_cert_async()
        except OSError as e:
            child.failures += 1
            child.next_try = time.time() + BACKOFF[min(child.failures, len(BACKOFF)) - 1]
            log.error("%s could not be started: %s", child.name, e)

    def touch_pid(self):
        try:
            with open(self.pid_file, "w") as f:
                f.write(str(os.getpid()))
        except OSError:
            pass

    def shutdown(self):
        self.stopping = True
        log.info("Shutting down: Caddy first, then the application.")
        try:
            self.stop_caddy()
            self.stop_app(120)
        finally:
            for f in (self.pid_file, self.stop_file):
                try:
                    os.remove(f)
                except OSError:
                    pass
            if os.path.isdir(hc.paths(self.droot)["dir"]):
                hr.write_status(self.droot, "stopped", "Stopped cleanly.")
            log.info("EVLI Inventory System stopped cleanly.")

    def request_stop(self, *_):
        self.stopping = True


def main():
    droot = data_root()
    setup_logging(droot)
    os.makedirs(os.path.join(droot, "database"), exist_ok=True)
    lock = SingleInstance(os.path.join(droot, "database", "supervisor.lock"))
    if not lock.acquire():
        print("EVLI Inventory System is already running.")
        return 0
    sup = Supervisor()
    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                signal.signal(sig, sup.request_stop)
            except (ValueError, OSError):
                pass
    try:
        sup.run()
    except Exception:
        log.exception("The supervisor hit an unexpected error and is shutting the system down safely.")
        sup.shutdown()
        return 1
    finally:
        lock.release()
    return 0


if __name__ == "__main__":
    sys.exit(main())
