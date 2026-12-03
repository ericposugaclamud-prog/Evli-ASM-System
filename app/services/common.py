from datetime import datetime


def masters(d, include_inactive=False):
    w = "" if include_inactive else " WHERE active=1"
    return dict(
        categories=d.all("SELECT * FROM categories%s ORDER BY name" % w),
        departments=d.all("SELECT * FROM departments%s ORDER BY name" % w),
        locations=d.all("SELECT * FROM locations%s ORDER BY label" % w),
        employees=d.all("SELECT e.*, d.name AS department FROM employees e LEFT JOIN departments d ON d.id=e.department_id%s ORDER BY e.full_name"
                        % (w.replace("active", "e.active") if w else "")),
    )


SQLITE_MAX_INT = 2 ** 63 - 1
MAX_AMOUNT = 1e15


def to_int(v):
    """Whole number, or None when empty / not a number / too large for the database (a huge value must never crash a page)."""
    v = (v or "").strip() if isinstance(v, str) else v
    try:
        n = int(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None
    if n is not None and abs(n) > SQLITE_MAX_INT:
        return None
    return n


def to_float(v):
    """A money amount. NaN, infinity and absurd sizes are rejected: they would poison totals, book values and exports."""
    import math
    if v is None or str(v).strip() == "":
        return None
    try:
        x = float(str(v).replace(",", ""))
    except ValueError:
        raise ValueError("'%s' is not a valid amount" % v)
    if not math.isfinite(x) or abs(x) > MAX_AMOUNT:
        raise ValueError("'%s' is not a valid amount" % v)
    return x


def to_date(v, label="Date"):
    """A real calendar date, returned in the one stored form YYYY-MM-DD (so '2026-1-5' becomes '2026-01-05' and text sorting stays correct)."""
    v = (v or "").strip()
    if not v:
        return None
    try:
        dt = datetime.strptime(v, "%Y-%m-%d")
    except ValueError:
        raise ValueError("%s must be a valid date (YYYY-MM-DD)" % label)
    if not 1900 <= dt.year <= 2100:
        raise ValueError("%s must be a valid date (YYYY-MM-DD)" % label)
    return dt.strftime("%Y-%m-%d")


def clean(v, maxlen=500):
    return (v or "").strip()[:maxlen] or None


def paginate(total, page, per):
    pages = max(1, (total + per - 1) // per)
    page = min(max(1, page), pages)
    return page, pages


_TTL = {}


def ttl_cached(key, seconds, fn):
    """Cache a slow-changing, expensive figure (integrity scan, data-quality score) for a short time. Keyed per database file so nothing leaks between installations."""
    import time
    hit = _TTL.get(key)
    if hit and time.time() - hit[0] < seconds:
        return hit[1]
    value = fn()
    _TTL[key] = (time.time(), value)
    return value


def ttl_clear():
    _TTL.clear()
