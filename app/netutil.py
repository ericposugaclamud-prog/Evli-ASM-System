import ipaddress
import socket
import time


def _is_private(ip):
    try:
        a = ipaddress.ip_address(ip)
        return a.version == 4 and a.is_private and not a.is_loopback and not a.is_link_local
    except ValueError:
        return False


def is_virtual(ip):
    """Ranges that VirtualBox / Docker / Hyper-V / WSL adapters use by default.
    A phone can never be on these networks, so they must not be offered first (or written into QR codes)."""
    if ip.startswith(("192.168.56.", "192.168.99.")):
        return True
    try:
        o = [int(x) for x in ip.split(".")]
        return o[0] == 172 and 16 <= o[1] <= 31
    except (ValueError, IndexError):
        return False


def order_ips(routed, others):
    """Best address first: addresses Windows actually routes LAN traffic through, then the rest;
    virtual-machine ranges always last; 192.168.x before 10.x before anything else."""
    def rank(ip):
        if ip.startswith("192.168."): return 0
        if ip.startswith("10."): return 1
        return 2
    seen, items = set(), []
    for n, (ip, r) in enumerate([(i, 0) for i in routed] + [(i, 1) for i in others]):
        if ip not in seen:
            seen.add(ip)
            items.append((is_virtual(ip), r, rank(ip), n, ip))
    return [x[-1] for x in sorted(items)]


_CACHE = {"t": 0.0, "v": []}


def lan_ips(max_age=15):
    """Private IPv4 addresses of this computer right now, best first.
    Re-detected at most every `max_age` seconds, so a changed address (new DHCP lease, other Wi-Fi) is followed without a restart."""
    now = time.time()
    if max_age and _CACHE["v"] and now - _CACHE["t"] < max_age:
        return list(_CACHE["v"])
    v = _detect()
    _CACHE["t"], _CACHE["v"] = now, v
    return list(v)


def _detect():
    routed, others = [], []
    for target in ("10.255.255.255", "192.168.255.255", "8.8.8.8"):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.settimeout(0.2)
            s.connect((target, 1))  # no packet is sent for UDP connect
            ip = s.getsockname()[0]
            if _is_private(ip) and ip not in routed:
                routed.append(ip)
        except OSError:
            pass
        finally:
            s.close()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if _is_private(ip) and ip not in others:
                others.append(ip)
    except OSError:
        pass
    return order_ips(routed, others)


def primary_ip():
    ips = lan_ips()
    return ips[0] if ips else None
