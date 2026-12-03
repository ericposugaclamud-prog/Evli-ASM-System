"""Secure HTTPS (Caddy reverse proxy) settings, validation and Caddyfile generation.

Pure functions only (no Flask import) so the launcher, the setup tool and the tests can all use them.
Everything that is written into the Caddyfile is validated first, so a typo or a hostile value can never inject Caddyfile syntax.

Layout (inside the data root, next to database/, uploads/, backups/ - keep this folder when you upgrade or move the system):
    https/https.json        the settings below
    https/Caddyfile         generated at every start - never edit by hand
    https/caddy-data/       Caddy's certificate storage; contains the private root CA that phones trust. DO NOT DELETE.
    https/public/           the root certificate and the phone-setup page, served to phones
    https/logs/caddy.log    Caddy's own log
"""
import ipaddress
import json
import os
import re
import socket

DEFAULTS = {
    "enabled": False,
    "mode": "lan",              # "lan": private network, certificates from Caddy's own CA | "domain": public domain, automatic Let's Encrypt
    "domain": "",               # domain mode only
    "email": "",                # domain mode: expiry notices from the certificate authority
    "https_port": 443,          # the port phones and PCs use (https://address)
    "legacy_http_port": 8080,   # the old plain-HTTP port printed QR tags point to: it now only redirects to HTTPS
    "app_port": 8081,           # the Python application, reachable from this computer only
    "admin_port": 20190,        # Caddy's control port, this computer only
    "redirect_port_80": False,  # also answer plain http://address (port 80) with a redirect (always on in domain mode)
    "also_lan": False,          # domain mode: also accept https://<LAN address> with a private certificate
    "lan_name": "",             # lan mode: the name people type, e.g. evli.asm.system (needs a DNS / hosts entry that points to this computer)
    "extra_hosts": [],          # more names / addresses the LAN certificate must cover, e.g. the computer's DNS name
    "caddy_exe": "",            # optional full path to caddy.exe
}

MODES = ("lan", "domain")
_HOST = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$")
_DOMAIN = re.compile(r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
_EMAIL = re.compile(r"^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,24}$")
_PRIVATE_SUFFIX = (".local", ".lan", ".internal", ".home", ".localdomain", ".corp", ".intranet", ".test", ".invalid", ".example", ".localhost")


class ConfigError(ValueError):
    """A setting is wrong; the message is written for a non-technical administrator."""


def paths(data_root):
    base = os.path.join(data_root, "https")
    storage = os.path.join(base, "caddy-data")
    return {
        "dir": base,
        "config": os.path.join(base, "https.json"),
        "caddyfile": os.path.join(base, "Caddyfile"),
        "storage": storage,
        "public": os.path.join(base, "public"),
        "logs": os.path.join(base, "logs"),
        "caddy_log": os.path.join(base, "logs", "caddy.log"),
        "root_crt": os.path.join(storage, "pki", "authorities", "local", "root.crt"),
        "public_crt": os.path.join(base, "public", "EVLI-Root-CA.crt"),
        "setup_page": os.path.join(base, "public", "phone-setup.html"),
        "trusted_marker": os.path.join(base, ".server-trusts-root-ca"),
    }


def _port(v, name, lo=1, hi=65535):
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise ConfigError("%s must be a number." % name)
    if not lo <= n <= hi:
        raise ConfigError("%s must be between %d and %d." % (name, lo, hi))
    return n


def is_ip(text):
    try:
        ipaddress.ip_address(text)
        return True
    except ValueError:
        return False


def validate(cfg):
    """Return a clean copy of `cfg` (defaults filled in) or raise ConfigError."""
    c = dict(DEFAULTS)
    c.update({k: v for k, v in (cfg or {}).items() if k in DEFAULTS})
    c["enabled"] = bool(c["enabled"])
    c["mode"] = str(c["mode"]).strip().lower()
    if c["mode"] not in MODES:
        raise ConfigError("Mode must be 'lan' (private network) or 'domain' (public domain name).")
    for k, label in (("https_port", "HTTPS port"), ("legacy_http_port", "Old HTTP port"), ("app_port", "Application port"), ("admin_port", "Caddy control port")):
        c[k] = _port(c[k], label)
    c["redirect_port_80"] = bool(c["redirect_port_80"])
    c["also_lan"] = bool(c["also_lan"])
    if len({c["https_port"], c["legacy_http_port"], c["app_port"], c["admin_port"]}) != 4:
        raise ConfigError("The HTTPS port, old HTTP port, application port and control port must all be different.")
    if c["redirect_port_80"] and 80 in (c["https_port"], c["legacy_http_port"], c["app_port"], c["admin_port"]):
        raise ConfigError("Port 80 is already used for something else in these settings.")
    c["domain"] = str(c["domain"] or "").strip().lower().rstrip(".")
    c["email"] = str(c["email"] or "").strip()
    if c["mode"] == "domain":
        if not c["domain"]:
            raise ConfigError("Enter your public domain name, for example inventory.yourcompany.com.")
        if is_ip(c["domain"]) or not _DOMAIN.match(c["domain"]) or c["domain"].endswith(_PRIVATE_SUFFIX):
            raise ConfigError("'%s' is not a public domain name. Public certificates cannot be issued for IP addresses or private names such as .local - use the private-network (LAN) mode instead." % c["domain"])
        if c["email"] and not _EMAIL.match(c["email"]):
            raise ConfigError("The e-mail address does not look right.")
        c["redirect_port_80"] = True
        if c["https_port"] != 443:
            raise ConfigError("Automatic public certificates need the standard HTTPS port 443 (and port 80) to be reachable from the internet.")
    c["lan_name"] = str(c["lan_name"] or "").strip().lower().rstrip(".")
    if c["mode"] == "domain":
        c["lan_name"] = ""
    elif c["lan_name"] and (is_ip(c["lan_name"]) or not _HOST.match(c["lan_name"]) or "." not in c["lan_name"]):
        raise ConfigError("'%s' is not a valid system name. Use a name with at least one dot, for example evli.asm.system." % c["lan_name"])
    hosts = []
    raw = c["extra_hosts"]
    if isinstance(raw, str):
        raw = re.split(r"[,\s;]+", raw)
    for h in raw or []:
        h = str(h).strip().lower()
        if not h:
            continue
        if not (is_ip(h) or _HOST.match(h)):
            raise ConfigError("'%s' is not a valid computer name or address." % h)
        if h not in hosts:
            hosts.append(h)
    c["extra_hosts"] = hosts
    c["caddy_exe"] = str(c["caddy_exe"] or "").strip()
    if any(ch in c["caddy_exe"] for ch in '"\n\r\0'):
        raise ConfigError("The Caddy path contains characters that are not allowed.")
    return c


def load(data_root):
    """The saved settings, validated. Missing file = HTTPS not set up (enabled False)."""
    p = paths(data_root)["config"]
    if not os.path.exists(p):
        return dict(DEFAULTS)
    try:
        with open(p, "r", encoding="utf-8-sig") as f:
            raw = json.load(f)
    except (OSError, ValueError) as e:
        raise ConfigError("The HTTPS settings file could not be read (%s): %s" % (p, e))
    if not isinstance(raw, dict):
        raise ConfigError("The HTTPS settings file is not valid: %s" % p)
    return validate(raw)


def save(data_root, cfg):
    c = validate(cfg)
    p = paths(data_root)
    os.makedirs(p["dir"], exist_ok=True)
    tmp = p["config"] + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(c, f, indent=2)
    os.replace(tmp, p["config"])          # never leaves a half-written file
    return c


def computer_name():
    try:
        n = socket.gethostname().strip().lower()
    except OSError:
        return ""
    return n if _HOST.match(n) else ""


def lan_hosts(cfg, ips, name=None):
    """Every address/name the private certificate must cover, best first, no duplicates."""
    out = []
    for h in ([cfg["lan_name"]] if cfg.get("lan_name") else []) + list(ips) + ["localhost", "127.0.0.1"] + ([name] if name else []) + list(cfg.get("extra_hosts") or []):
        if h and h not in out:
            out.append(h)
    return out


def _q(path):
    """A path for use inside a Caddyfile quoted string (forward slashes work on Windows too)."""
    s = str(path).replace("\\", "/")
    if any(ch in s for ch in '"`\n\r\0{}'):
        raise ConfigError("A folder name contains characters that cannot be used with Caddy: %s" % path)
    return s


def _origin(host, port):
    return "https://%s" % host if port == 443 else "https://%s:%d" % (host, port)


# No curly braces anywhere in this page: Caddy treats {...} inside a response body as a placeholder and would erase it.
_DOWN_PAGE = ("<!doctype html><html lang=en><head><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
              "<meta http-equiv=refresh content=5><title>Starting - EVLI Inventory System</title></head>"
              "<body style='font-family:Segoe UI,Arial,sans-serif;background:#f3f4f7;color:#1d2433;margin:0;padding:3rem 1rem;text-align:center'>"
              "<div style='max-width:30rem;margin:0 auto'><h1 style='font-size:1.3rem;color:#14284b'>EVLI Inventory System is starting</h1>"
              "<p>The system is restarting or being updated. This page tries again every few seconds - your data is safe.</p></div></body></html>")


def render_caddyfile(cfg, ips, p, name=None):
    """The complete Caddyfile for `cfg`. `ips` are this computer's current private addresses (best first)."""
    c = validate(cfg)
    hp, ap = c["https_port"], c["app_port"]
    lan = c["mode"] == "lan"
    L = ["# Generated by EVLI Inventory System at every start. Do not edit - change settings with SETUP_HTTPS.bat.", "{"]
    L.append("\tadmin 127.0.0.1:%d" % c["admin_port"])
    L.append('\tstorage file_system "%s"' % _q(p["storage"]))
    L += ["\tlog {", '\t\toutput file "%s" {' % _q(p["caddy_log"]), "\t\t\troll_size 5MiB", "\t\t\troll_keep 5", "\t\t}", "\t\tlevel INFO", "\t}"]
    if lan:
        L += ["\tlocal_certs", "\tskip_install_trust", "\tauto_https disable_redirects"]
        if ips:
            L.append("\tdefault_sni %s" % ips[0])
    else:
        L.append("\temail %s" % c["email"] if c["email"] else "\t# no e-mail given: certificate expiry notices are not sent")
        if c["also_lan"]:
            L.append("\tskip_install_trust")
    L.append("}")
    L.append("")
    L += ["(evli_site) {", "\tencode zstd gzip", "\thandle /_internal/* {", "\t\trespond 404", "\t}",
          "\thandle /EVLI-Root-CA.crt {", '\t\troot * "%s"' % _q(p["public"]), "\t\tfile_server", "\t}",
          "\thandle /phone-setup {", "\t\trewrite * /phone-setup.html", '\t\troot * "%s"' % _q(p["public"]), "\t\tfile_server", "\t}",
          "\thandle {", "\t\treverse_proxy 127.0.0.1:%d {" % ap, "\t\t\tlb_try_duration 10s", "\t\t\tlb_try_interval 250ms",
          "\t\t\ttransport http {", "\t\t\t\tdial_timeout 3s", "\t\t\t\tresponse_header_timeout 5m", "\t\t\t}", "\t\t}", "\t}",
          "\thandle_errors {", "\t\t@down expression {http.error.status_code} in [502, 503, 504]", "\t\thandle @down {",
          '\t\t\theader Content-Type "text/html; charset=utf-8"', "\t\t\theader Retry-After 5", "\t\t\trespond `%s` 503" % _DOWN_PAGE, "\t\t}", "\t}", "}", ""]
    if lan:
        sites = ", ".join("https://%s:%d" % (h, hp) for h in lan_hosts(c, ips, name))
        L += ["%s {" % sites, "\ttls internal", "\timport evli_site", "}", ""]
        # old tags (http://<ip>:8080/...) land on the chosen system name; without one they stay on the address they used
        redirect_to = _origin(c["lan_name"], hp) if c["lan_name"] else "https://{http.request.host}" + ("" if hp == 443 else ":%d" % hp)
    else:
        L += ["%s {" % c["domain"], "\timport evli_site", "}", ""]
        if c["also_lan"] and ips:
            sites = ", ".join("https://%s:%d" % (h, hp) for h in lan_hosts(c, ips, name))
            L += ["%s {" % sites, "\ttls internal", "\timport evli_site", "}", ""]
        redirect_to = "https://%s" % c["domain"]
    # the OLD plain-HTTP address printed on existing QR tags: still answers, and sends the phone to the secure address.
    # The certificate file, the phone page and /healthz stay reachable over plain HTTP (a phone cannot trust the certificate before it has it).
    L += ["http://:%d {" % c["legacy_http_port"],
          "\thandle /EVLI-Root-CA.crt {", '\t\troot * "%s"' % _q(p["public"]), "\t\tfile_server", "\t}",
          "\thandle /phone-setup {", "\t\trewrite * /phone-setup.html", '\t\troot * "%s"' % _q(p["public"]), "\t\tfile_server", "\t}",
          "\thandle /healthz {", "\t\treverse_proxy 127.0.0.1:%d" % ap, "\t}",
          "\thandle {"] + (["\t\t@byip header_regexp Host ^[0-9]+\\.[0-9]+\\.[0-9]+\\.[0-9]+(:[0-9]+)?$",
                           "\t\tredir @byip https://{http.request.host}%s{uri} 308" % ("" if hp == 443 else ":%d" % hp)] if lan and c["lan_name"] else []) + [
          "\t\tredir %s{uri} 308" % redirect_to, "\t}", "}", ""]
    if c["redirect_port_80"] and c["mode"] == "lan":
        L += ["http://:80 {", "\tredir %s{uri} 308" % redirect_to, "}", ""]
    return "\n".join(L).rstrip("\n") + "\n"


def public_origin(cfg):
    """The one address that identifies the system (https://evli.asm.system, https://inventory.example.com), or '' when none is chosen."""
    try:
        c = validate(cfg)
    except ConfigError:
        return ""
    if not c["enabled"]:
        return ""
    if c["mode"] == "domain":
        return _origin(c["domain"], 443)
    return _origin(c["lan_name"], c["https_port"]) if c["lan_name"] else ""


def public_addresses(cfg, ips):
    """Addresses people type into a browser, for messages and the phone-setup page."""
    c = validate(cfg)
    if c["mode"] == "domain":
        out = [_origin(c["domain"], c["https_port"])]
        if c["also_lan"]:
            out += [_origin(i, c["https_port"]) for i in ips]
        return out
    return ([_origin(c["lan_name"], c["https_port"])] if c["lan_name"] else []) + [_origin(i, c["https_port"]) for i in ips]


def phone_setup_html(cfg, ips, org="EVLI Inventory System"):
    """A plain page (no scripts) that walks a phone user through installing the certificate once."""
    from html import escape
    c = validate(cfg)
    addrs = public_addresses(c, ips)
    legacy = ["http://%s:%d/phone-setup" % (i, c["legacy_http_port"]) for i in ips[:1]]
    need_cert = c["mode"] == "lan" or c["also_lan"]
    h = ["<!doctype html><html lang=en><head><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>",
         "<title>Secure access - %s</title>" % escape(org),
         "<style>body{font-family:Segoe UI,Arial,sans-serif;background:#f3f4f7;color:#1d2433;margin:0;padding:1rem;line-height:1.5}main{max-width:40rem;margin:0 auto}"
         "section{background:#fff;border:1px solid #dde1ea;border-radius:10px;padding:1rem 1.2rem;margin-bottom:1rem}h1{color:#14284b;font-size:1.4rem}h2{font-size:1.1rem;margin-top:0}"
         "a.btn{display:inline-block;background:#14284b;color:#fff;padding:.7rem 1.1rem;border-radius:9px;text-decoration:none;font-weight:600}</style></head><body><main>",
         "<h1>Secure access to %s</h1>" % escape(org)]
    h.append("<section><h2>Open the system</h2><p>Use this address on phones, tablets and computers:</p><p>%s</p></section>" %
             "<br>".join('<a href="%s"><b>%s</b></a>' % (escape(a), escape(a)) for a in addrs))
    if need_cert:
        h.append("<section><h2>Step 1 - install the security certificate (once per phone)</h2>"
                 "<p>This private network uses its own certificate. Installing it once makes the lock icon appear and lets the camera scanner work.</p>"
                 '<p><a class="btn" href="/EVLI-Root-CA.crt">Download certificate</a></p>'
                 "<p><b>iPhone / iPad:</b> tap <i>Allow</i> to download the profile, open <i>Settings &rarr; Profile Downloaded &rarr; Install</i>, then go to "
                 "<i>Settings &rarr; General &rarr; About &rarr; Certificate Trust Settings</i> and switch on <i>EVLI</i> / <i>Caddy Local Authority</i>.</p>"
                 "<p><b>Android:</b> open <i>Settings &rarr; Security &rarr; Encryption &amp; credentials &rarr; Install a certificate &rarr; CA certificate</i> "
                 "(the path differs a little between phone brands), choose the downloaded file and confirm.</p>"
                 "<p><b>Windows computers:</b> the server computer trusts it automatically. On another PC open the downloaded file, choose <i>Install Certificate &rarr; Local Machine &rarr; "
                 "Trusted Root Certification Authorities</i>.</p></section>")
        h.append("<section><h2>Step 2 - open the secure address</h2><p>Open the address above. If the browser still warns, check that the certificate was switched on (iPhone) or "
                 "installed as a <i>CA certificate</i> (Android).</p></section>")
    else:
        h.append("<section><h2>Nothing to install</h2><p>This address has a public certificate that every phone and computer already trusts.</p></section>")
    if c["mode"] == "lan" and c["lan_name"]:
        h.append("<section><h2>If the name does not open</h2><p>The name <b>%s</b> must point to the server computer. Ask your network administrator to add a DNS record "
                 "<i>%s &rarr; %s</i> on the router / hotel DNS, or add that line to the phone or computer's hosts file. The IP address above always works meanwhile.</p></section>"
                 % (escape(c["lan_name"]), escape(c["lan_name"]), escape(ips[0] if ips else "the server's address")))
    if legacy:
        h.append("<p style='font-size:.85rem;color:#5b6578'>Old printed QR tags still work: they open the old address and are sent to the secure one automatically. This page: %s</p>" % escape(legacy[0]))
    h.append("</main></body></html>")
    return "".join(h)
