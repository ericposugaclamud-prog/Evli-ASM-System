"""EVLI Inventory System - server entry point."""
import os
import secrets
import socket
import sys
import threading

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

from werkzeug.serving import make_server  # noqa: E402

from app import create_app  # noqa: E402
from app.netutil import lan_ips  # noqa: E402
from app.services.backup import start_auto_backup  # noqa: E402
from app.services.mail import start_mailer  # noqa: E402


def port_in_use(port):
    s = socket.socket()
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    finally:
        s.close()


def main():
    port = int(os.environ.get("EVLI_PORT") or os.environ.get("PICASSO_PORT") or "8080")
    if port_in_use(port):
        print("ERROR: port %d is already in use. EVLI Inventory System may already be running (or another program uses this port)." % port)
        print("Set a different port with:  set EVLI_PORT=8090")
        return 2
    try:
        app = create_app({"PORT": port})
    except Exception as e:   # clear message instead of a raw traceback (e.g. database locked, upgrade failed)
        print("ERROR: the system could not start: %s" % e)
        print("Your data was not changed. Details are in logs\\server.log. If you just upgraded, a copy of the old database is in the backups folder.")
        return 3
    run_dir = os.path.join(os.path.dirname(app.config["DB_PATH"]))
    bind = os.environ.get("EVLI_BIND") or "0.0.0.0"       # 127.0.0.1 when Caddy (secure HTTPS) sits in front
    secure = bool(app.config.get("BEHIND_PROXY"))
    srv = make_server(bind, port, app, threaded=True)
    token = secrets.token_hex(16)
    tokfile = os.path.join(run_dir, "shutdown.token")
    with open(tokfile, "w") as f:
        f.write(token)
    with open(os.path.join(run_dir, "server.pid"), "w") as f:
        f.write(str(os.getpid()))
    with open(os.path.join(run_dir, "server.port"), "w") as f:
        f.write(str(port))
    app.config["SHUTDOWN_FUNC"] = lambda: threading.Thread(target=srv.shutdown, daemon=True).start()
    start_auto_backup(app)
    start_mailer(app)
    print("=" * 62)
    print(" EVLI Inventory System is running")
    if secure:
        print("   Application   : http://127.0.0.1:%d (this computer only; Caddy provides the secure HTTPS address)" % port)
    else:
        print("   This computer : http://localhost:%d" % port)
        for ip in lan_ips():
            print("   Network (LAN) : http://%s:%d" % (ip, port))
    print(" Keep this window open. Use STOP_EVLI_INVENTORY_SYSTEM.bat to stop.")
    if app.config.get("INITIAL_PASSWORD"):
        print(" FIRST SIGN-IN  user: admin   password: %s" % app.config["INITIAL_PASSWORD"])
        print(" (also saved in database\\INITIAL_ADMIN_PASSWORD.txt until you change it)")
    print("=" * 62, flush=True)
    app.logger.info("Server started on %s:%d%s", bind, port, " (behind Caddy HTTPS)" if secure else "")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        for f in (tokfile, os.path.join(run_dir, "server.pid"), os.path.join(run_dir, "server.port")):
            try:
                os.remove(f)
            except OSError:
                pass
        # fold the WAL back into the main database file for a clean stop
        try:
            import sqlite3
            c = sqlite3.connect(app.config["DB_PATH"])
            c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            c.close()
        except Exception:
            pass
        app.logger.info("Server stopped cleanly")
        print("Server stopped cleanly.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
