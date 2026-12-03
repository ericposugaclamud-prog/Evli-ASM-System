"""EVLI on Vercel (serverless).  Local Windows use does NOT go through this file: it is only the Vercel entry point.

Vercel gives each function instance a read-only project folder and a temporary, private /tmp, and it never runs background threads.
So this entry point: keeps all data under /tmp, takes the secrets from environment variables, and does not start the
backup/mail threads that run.py starts.  Everything else is the same application (same pages, roles, permissions, imports, QR, reports).

Vercel looks for a top-level `app = Flask(...)` in this file, so `app` below is a plain Flask object whose request handling is handed over
to the real EVLI application (or to a setup page when a required setting is missing).

IMPORTANT: /tmp is not shared between instances and is wiped on redeploy/idle.  Use this for a demo, trial or review.  For a real,
persistent installation use a host with a disk (see DEPLOY_VERCEL.md, 'Real use').
"""
import os
import shutil
import sys

from flask import Flask

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

DATA = os.environ.get("EVLI_DATA_ROOT") or "/tmp/evli"
os.environ["EVLI_DATA_ROOT"] = DATA
os.environ.setdefault("EVLI_BEHIND_PROXY", "1")        # Vercel terminates HTTPS and forwards X-Forwarded-* headers
os.environ.setdefault("EVLI_PUBLIC_HTTPS_PORT", "443")

REQUIRED = {
    "EVLI_SECRET_KEY": "a long random text (at least 32 characters). It signs sign-in cookies; without it every new instance would log people out.",
    "EVLI_INITIAL_ADMIN_PASSWORD": "the first password for the user 'admin' (8+ characters with upper and lower case letters and a number).",
}
missing = {k: v for k, v in REQUIRED.items() if not (os.environ.get(k) or "").strip()}


def _setup_page(environ, start_response):
    rows = "".join("<li><code>%s</code>: %s</li>" % (k, v) for k, v in missing.items())
    body = ("<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'><title>EVLI setup</title>"
            "<body style='font:15px/1.5 system-ui,Segoe UI,sans-serif;max-width:42rem;margin:3rem auto;padding:0 1rem'>"
            "<h1>EVLI needs two settings before it can start</h1><p>In Vercel open <b>Project &rarr; Settings &rarr; Environment Variables</b>, add:</p><ul>%s</ul>"
            "<p>Then <b>Redeploy</b>. Nothing else is required.</p></body>" % rows).encode()
    start_response("503 Service Unavailable", [("Content-Type", "text/html; charset=utf-8"), ("Content-Length", str(len(body))), ("Cache-Control", "no-store")])
    return [body]


if missing:
    real_app = _setup_page
else:
    # Optional: a starting database shipped with the project (seed/evli.db). Copied only when this instance has none yet.
    seed = os.path.join(ROOT, "seed", "evli.db")
    target = os.path.join(DATA, "database", "evli.db")
    if os.path.exists(seed) and not os.path.exists(target):
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copyfile(seed, target)
    from app import create_app                         # noqa: E402

    real_app = create_app({"INITIAL_ADMIN_PASSWORD": os.environ["EVLI_INITIAL_ADMIN_PASSWORD"]})

app = Flask(__name__, static_folder=None)               # the object Vercel looks for ...
app.wsgi_app = real_app                                  # ... every request is answered by the real EVLI application
