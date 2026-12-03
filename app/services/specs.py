"""Computer specifications for Laptop / Desktop assets: OS version, CPU, RAM, ROM (storage size) and ROM type.
(The Model is the asset's normal Model field.) Specifications are only kept for the categories in COMPUTER_CATEGORIES."""
from ..constants import COMPUTER_CATEGORIES, ROM_TYPES, SPEC_FIELDS

KEYS = tuple(k for k, _l in SPEC_FIELDS)


def computer_category_ids(d):
    names = [n.lower() for n in COMPUTER_CATEGORIES]
    return [r["id"] for r in d.all("SELECT id, name FROM categories") if r["name"].strip().lower() in names]


def is_computer(d, category_id):
    return bool(category_id) and category_id in computer_category_ids(d)


def norm_rom_type(v):
    """Match a typed ROM type to the standard list (case-insensitive). Returns the standard spelling, or None if unknown."""
    t = (v or "").strip()
    if not t:
        return ""
    for r in ROM_TYPES:
        if r.lower() == t.lower():
            return r
    low = t.lower().replace(" ", "")
    alias = {"nvme": "SSD (NVMe)", "ssdnvme": "SSD (NVMe)", "m.2": "SSD (NVMe)", "m2": "SSD (NVMe)", "sshd": "SSHD (hybrid)", "hybrid": "SSHD (hybrid)",
             "harddisk": "HDD", "harddrive": "HDD", "hdd": "HDD", "solidstate": "SSD"}
    return alias.get(low)


def read(form):
    """Specification values from a submitted form (cleaned, not yet checked against the category). Raises ValueError for a bad ROM type."""
    out = {}
    for k in KEYS:
        out[k] = (form.get(k) or "").strip()[:120] or None
    rt = norm_rom_type(out["rom_type"])
    if out["rom_type"] and rt is None:
        raise ValueError("ROM type must be one of: %s." % ", ".join(ROM_TYPES))
    out["rom_type"] = rt or None
    return out


def blank():
    return {k: None for k in KEYS}


def for_category(d, category_id, specs):
    """Keep the specifications only when the asset is a Laptop/Desktop; otherwise they are cleared."""
    return specs if is_computer(d, category_id) else blank()
