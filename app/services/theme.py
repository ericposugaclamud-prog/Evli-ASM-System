"""System colour themes. Pure Python (no Flask): turns a chosen preset or custom colours into a small stylesheet that overrides the
colour tokens in app.css. Every colour is corrected so text stays readable (WCAG AA, 4.5:1)."""
import re
from collections import OrderedDict

DEFAULT = "navy"
HEX = re.compile(r"#[0-9a-fA-F]{6}")
WHITE, BLACK, INK = "#ffffff", "#000000", "#0b1f3a"

PRESETS = OrderedDict([
    # The default keeps the stored key "navy" (existing databases save it) but is now the Picasso hospitality palette:
    # deep Mediterranean blue (primary, menu), elegant gold (accent), olive green (second), warm ivory (canvas), charcoal ink.
    ("navy", dict(name="Picasso Mediterranean (default)", primary="#1a5f96", dark="#0c3150", accent="#b9923b", second="#5c6c24", canvas="#f6f1e6")),
    ("ocean", dict(name="Ocean blue", primary="#1769e0", dark="#0b2a5e", accent="#0ea5e9", second="#0f7f7e", canvas="#eef2f9")),
    ("slate", dict(name="Slate", primary="#334e7a", dark="#16202e", accent="#3b82f6", second="#475569", canvas="#f1f3f6")),
    ("emerald", dict(name="Emerald", primary="#0f7a4f", dark="#0b2e22", accent="#10b981", second="#0e7490", canvas="#eef4f0")),
    ("graphite", dict(name="Graphite", primary="#3d4a63", dark="#1b1f27", accent="#14b8a6", second="#64748b", canvas="#f0f1f3")),
])
CUSTOM_DEFAULTS = dict(primary="#1a5f96", dark="#0c3150", accent="#b9923b")


def _rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def _hex(c):
    return "#%02x%02x%02x" % tuple(max(0, min(255, int(round(v)))) for v in c)


def mix(a, b, t):
    """a moved towards b by fraction t."""
    ra, rb = _rgb(a), _rgb(b)
    return _hex([ra[i] * (1 - t) + rb[i] * t for i in range(3)])


def _lum(h):
    f = lambda c: c / 12.92 if c <= .03928 else ((c + .055) / 1.055) ** 2.4
    r, g, b = [f(v / 255) for v in _rgb(h)]
    return .2126 * r + .7152 * g + .0722 * b


def contrast(a, b):
    hi, lo = sorted((_lum(a), _lum(b)), reverse=True)
    return (hi + .05) / (lo + .05)


def _fix(color, against, ratio, toward):
    """Move `color` towards `toward` (black or white) until it has `ratio` contrast with every colour in `against`."""
    against = [against] if isinstance(against, str) else list(against)
    c = color
    for _ in range(40):
        if all(contrast(c, a) >= ratio for a in against):
            return c
        c = mix(c, toward, .05)
    return c


def _rgba(h, a):
    r, g, b = _rgb(h)
    return "rgba(%d,%d,%d,%s)" % (r, g, b, a)


def clean(h, fallback):
    return h.lower() if isinstance(h, str) and HEX.fullmatch(h) else fallback


def preset_list():
    return [dict(key=k, name=v["name"], swatches=[v["primary"], v["dark"], v["accent"], v["second"]]) for k, v in PRESETS.items()]


def resolve(key, primary=None, dark=None, accent=None):
    """-> (key, colours) with the colours the chosen theme starts from (before readability corrections)."""
    if key in PRESETS:
        return key, dict(PRESETS[key])
    if key == "custom":
        p = clean(primary, CUSTOM_DEFAULTS["primary"])
        return key, dict(name="Custom", primary=p, dark=clean(dark, CUSTOM_DEFAULTS["dark"]), accent=clean(accent, CUSTOM_DEFAULTS["accent"]),
                         second=PRESETS[DEFAULT]["second"], canvas=mix(p, WHITE, .95))
    return DEFAULT, dict(PRESETS[DEFAULT])


def palette(c):
    """All derived colours, each corrected for readable text."""
    P = _fix(c["primary"], WHITE, 4.5, BLACK)                       # buttons, active menu item: white text on it
    P100 = mix(P, WHITE, .88)
    P700 = _fix(mix(P, BLACK, .25), [WHITE, P100], 4.5, BLACK)      # links and info labels on white / tint
    D = _fix(c["dark"], WHITE, 7, BLACK)                            # sidebar, card title bands: white text on it
    A = _fix(c["accent"], INK, 4.5, WHITE)                          # accent: dark text on it
    A100 = mix(A, WHITE, .82)
    A_ink = _fix(mix(A, BLACK, .45), A100, 4.5, BLACK)
    S = _fix(c["second"], WHITE, 4.5, BLACK)
    S100 = mix(S, WHITE, .88)
    S_ink = _fix(S, S100, 4.5, BLACK)
    canvas = c["canvas"]
    return dict(P=P, P100=P100, P700=P700, P500=mix(P, WHITE, .25), P300=mix(P, WHITE, .55), P50=mix(P, WHITE, .94), D=D,
                D2=mix(D, WHITE, .08), D9=mix(D, BLACK, .35), A=A, A100=A100, A_ink=A_ink, S=S, S100=S100, S_ink=S_ink, canvas=canvas,
                n50=mix(canvas, WHITE, .6), n200=mix(canvas, BLACK, .04), n300=mix(canvas, BLACK, .11), thead=mix(canvas, BLACK, .035))


def build(key=DEFAULT, primary=None, dark=None, accent=None):
    """-> dict(css, color, pal, c1, c2, c3, ink). css is '' for the default theme (app.css already is it)."""
    key, c = resolve(key, primary, dark, accent)
    p = palette(c)
    pal = [p["P"], p["S"], p["A"], p["D"], "#12a05a", "#64748b", "#0f7f7e", "#8a8f9c", "#7c3aed"]
    seen, spare = set(), ["#4f78ee", "#14b8a6", "#c2410c", "#7c8aa5", "#b45309"]
    for i, v in enumerate(pal):                                     # no two chart colours alike
        while v in seen:
            v = spare.pop(0)
        pal[i] = v
        seen.add(v)
    out = dict(css="", color=p["D"], pal=pal, c1=p["P"], c2=p["S"], c3=p["A"], ink=p["D"])
    t = (
        ":root{--c-black:%(D)s;--c-black-2:%(D2)s;--c-brand-900:%(D9)s;--c-brand-800:%(D)s;--c-brand-700:%(P700)s;--c-brand-600:%(P)s;"
        "--c-brand-500:%(P500)s;--c-brand-300:%(P300)s;--c-brand-100:%(P100)s;--c-brand-50:%(P50)s;--c-info:%(P700)s;--c-info-100:%(P100)s;"
        "--c-info-line:%(P300)s;--blue-d:%(P700)s;--c-yellow:%(A)s;--c-yellow-100:%(A100)s;--c-accent:%(A)s;--c-accent-100:%(A100)s;"
        "--n-100:%(canvas)s;--n-50:%(n50)s;--n-200:%(n200)s;--n-300:%(n300)s;--c-thead:%(thead)s;--ring:0 0 0 3px " + _rgba(p["P"], ".3") + ";"
        "--c-gold:%(A)s;--c-gold-100:%(A100)s;--c-gold-700:%(A_ink)s;--c-olive:%(S)s;--c-olive-100:%(S100)s;--c-olive-700:%(S_ink)s;--c-ivory:%(canvas)s;"
        "--cubist:linear-gradient(90deg,%(P)s 0 33.34%%,%(S)s 33.34%% 66.67%%,%(A)s 66.67%% 100%%)}"
        ".side{background:linear-gradient(185deg,%(D2)s 0%%,%(D)s 55%%,%(D9)s 100%%)}"
        ".nav a.on{box-shadow:inset 3px 0 0 %(A)s}"
        ".btn.pill:not(.alt){box-shadow:0 8px 18px " + _rgba(p["P"], ".32") + "}"
        ".top{background:" + _rgba(p["canvas"], ".92") + "}"
        ".tabs a.on{border-color:%(S)s}"
        ".bar:nth-child(3n+2) i{background:%(S)s}"
        ".launch .tile:nth-child(3n+2) .ti{background:%(S100)s;color:%(S_ink)s}"
        ".c-purple,.c-amber,.launch .tile:nth-child(3n) .ti{color:%(A_ink)s}"
        ".login .art{background-color:%(D)s;background-image:linear-gradient(135deg,transparent 58%%," + _rgba(p["P"], ".95") + " 58%% 70%%,transparent 70%%),"
        "linear-gradient(60deg,transparent 74%%," + _rgba(p["S"], ".9") + " 74%% 84%%,transparent 84%%),"
        "linear-gradient(160deg,transparent 86%%," + _rgba(p["A"], ".95") + " 86%%),linear-gradient(160deg,%(D2)s 0%%,%(D)s 60%%)}"
        ".lock small,.brand small{color:%(A)s}"
    ) % p
    out["css"] = t
    return out
