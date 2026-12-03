"""Finds out WHY the domain does not open on this computer. Every network probe can be replaced (tests), nothing here changes any setting."""
import ipaddress
import json
import os
import socket
import ssl
import urllib.request

from . import httpsconf as hc


def resolve(domain):
    try:
        return sorted({i[4][0] for i in socket.getaddrinfo(domain, None, socket.AF_INET)})
    except OSError:
        return []


def tls_check(domain, port, host="127.0.0.1", timeout=5):
    """Connect to Caddy on THIS computer and ask for the domain's certificate. Returns ('ok'|'noconnect'|'badcert', detail)."""
    try:
        raw = socket.create_connection((host, port), timeout=timeout)
    except OSError as e:
        return "noconnect", str(e)
    try:
        ctx = ssl.create_default_context()
        with ctx.wrap_socket(raw, server_hostname=domain) as s:
            s.getpeercert()
        return "ok", ""
    except ssl.SSLCertVerificationError as e:
        return "badcert", getattr(e, "verify_message", "") or str(e)
    except (ssl.SSLError, OSError) as e:
        return "badcert", str(e)
    finally:
        try:
            raw.close()
        except OSError:
            pass


def public_ip(timeout=4):
    for u in ("https://api.ipify.org", "https://ifconfig.me/ip"):
        try:
            with urllib.request.urlopen(u, timeout=timeout) as r:
                t = r.read(64).decode().strip()
                ipaddress.ip_address(t)
                return t
        except Exception:
            continue
    return ""


def acme_errors(log_path, limit=2):
    """The last certificate-related errors Caddy wrote (what Let's Encrypt complained about)."""
    try:
        with open(log_path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 60000))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return []
    out = []
    for ln in lines:
        try:
            j = json.loads(ln)
        except ValueError:
            continue
        txt = (str(j.get("msg", "")) + " " + str(j.get("error", ""))).lower()
        if j.get("level") == "error" and any(w in txt for w in ("acme", "challenge", "obtain", "certificate", "dns", "timeout")):
            out.append((str(j.get("error") or j.get("msg")))[:300])
    return out[-limit:]


def hosts_has_entry(domain, path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return any(domain in ln.split("#")[0].split() for ln in f.read().splitlines())
    except OSError:
        return False


def diagnose(cfg, droot, status=None, resolver=resolve, tls=tls_check, pub=public_ip, errors=acme_errors, hosts_path=None):
    """Returns (checks, cause, fix). checks = [(ok|warn|bad, text)]; cause/fix are plain sentences for an administrator."""
    checks = []
    lan_named = cfg.get("mode") == "lan" and bool(cfg.get("lan_name"))
    if not cfg.get("enabled") or not (cfg.get("mode") == "domain" or lan_named):
        return [("warn", "No system name is set up.")], "There is no system name (such as evli.asm.system) to check.", "Run SETUP_HTTPS.bat and enter the name."
    domain, port = (cfg["domain"] if cfg["mode"] == "domain" else cfg["lan_name"]), cfg["https_port"]
    p = hc.paths(droot)
    st = status or {}
    if st.get("state") != "running":
        msg = st.get("message") or "no status recorded"
        checks.append(("bad", "Secure HTTPS is not running: %s" % msg))
        return checks, "Caddy did not start: %s" % msg, "Fix the reason above (see logs\\supervisor.log), then start the system again."
    checks.append(("ok", "Caddy and the application are running."))
    if lan_named:
        return _diagnose_private_name(cfg, domain, port, checks, resolver, tls, hosts_path)
    kind, detail = tls(domain, port)
    errs = errors(p["caddy_log"]) if kind != "ok" else []
    if kind == "ok":
        checks.append(("ok", "Caddy has a valid certificate for %s." % domain))
    elif kind == "noconnect":
        checks.append(("bad", "Nothing answers on this computer's HTTPS port %d (%s)." % (port, detail)))
    else:
        checks.append(("bad", "Caddy does not have a valid certificate for %s yet (%s)." % (domain, detail)))
        for e in errs:
            checks.append(("warn", "Certificate authority said: %s" % e))
    ips = resolver(domain)
    if not ips:
        checks.append(("bad", "This computer cannot find an address for %s (DNS has no record, or it is not reachable)." % domain))
    else:
        checks.append(("ok", "%s points to %s." % (domain, ", ".join(ips))))
    mine = pub()
    if mine:
        checks.append(("ok", "This network's public address is %s." % mine))
    hosts = hosts_path
    has_hosts = bool(hosts) and hosts_has_entry(domain, hosts)
    if has_hosts:
        checks.append(("ok", "This computer opens %s directly (hosts entry present)." % domain))
    wrong = bool(ips and mine and mine not in ips and not all(ipaddress.ip_address(i).is_private for i in ips))
    if wrong:
        checks.append(("bad", "DNS points to %s but this network's public address is %s." % (", ".join(ips), mine)))
    if kind == "badcert" or kind == "noconnect":
        if not ips or wrong:
            return checks, "The domain's DNS record does not point to this network, so no certificate can be issued.", \
                "In your DNS provider, create an A record for %s -> %s, wait a few minutes, then restart the system." % (domain, mine or "this network's public IP")
        return checks, "Caddy is running but has no valid certificate yet.", \
            "Let's Encrypt must reach this PC on ports 80 and 443 from the internet: forward both ports on the router to this computer, allow them in Windows Firewall (SETUP_HTTPS.bat firewall), and make sure nothing else uses them. Then restart the system."
    if not has_hosts and (not ips or (mine and ips and mine in ips)):
        return checks, "The certificate is fine, but this computer cannot reach its own public address (the router does not loop traffic back, or DNS is not reachable from here).", \
            "Run SETUP_HTTPS.bat localname as administrator: it makes this computer open %s directly. Phones and other PCs are not affected." % domain
    return checks, "The server answers correctly.", "If a browser still fails, close it and open https://%s again." % domain


def _diagnose_private_name(cfg, name, port, checks, resolver, tls, hosts_path):
    """A private name such as evli.asm.system: no internet certificate - Caddy's own authority signs it, and DNS / hosts must point the name here."""
    has_hosts = bool(hosts_path) and hosts_has_entry(name, hosts_path)
    ips = resolver(name)
    if has_hosts:
        checks.append(("ok", "This computer opens %s directly (hosts entry present)." % name))
    if ips:
        checks.append(("ok", "%s points to %s." % (name, ", ".join(ips))))
    else:
        checks.append(("bad", "%s has no address: no DNS record and no hosts entry." % name))
    kind, detail = tls(name, port)
    if kind == "ok":
        checks.append(("ok", "Caddy answers for %s and this computer trusts its certificate." % name))
    elif kind == "noconnect":
        checks.append(("bad", "Nothing answers on this computer's HTTPS port %d (%s)." % (port, detail)))
    else:
        checks.append(("warn", "This computer does not trust the EVLI security certificate yet (%s)." % detail))
    if not ips:
        return checks, "The name %s does not point to this computer, so nothing can open it." % name, \
            "On the server run SETUP_HTTPS.bat localname as administrator. For phones and other PCs add a DNS record %s -> this computer's LAN address on the router / hotel DNS." % name
    if kind == "badcert":
        return checks, "The name works, but this computer does not trust the EVLI security certificate yet.", \
            "Run SETUP_HTTPS.bat trust as administrator. On phones open http://<server address>:8080/phone-setup and install the certificate."
    if kind == "noconnect":
        return checks, "Caddy is not answering on the HTTPS port.", "Check logs\\supervisor.log, then restart the system."
    return checks, "The server answers correctly.", "If a phone still fails, it needs the DNS record for %s and the certificate from /phone-setup." % name


def one_line(cfg, droot, status=None, **kw):
    _, cause, fix = diagnose(cfg, droot, status, **kw)
    return "%s %s" % (cause, fix)
