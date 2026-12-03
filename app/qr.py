"""Dependency-free QR Code generator (byte mode, ECC level M, versions 1-10).

Produces a boolean module matrix that can be rendered as SVG (web) or drawn
directly into a PDF.  Works fully offline.
"""

# (data codewords, ec codewords per block, [(num_blocks, data_cw_per_block), ...])
_VERSIONS = {
    1: (16, 10, [(1, 16)]),
    2: (28, 16, [(1, 28)]),
    3: (44, 26, [(1, 44)]),
    4: (64, 18, [(2, 32)]),
    5: (86, 24, [(2, 43)]),
    6: (108, 16, [(4, 27)]),
    7: (124, 18, [(4, 31)]),
    8: (154, 22, [(2, 38), (2, 39)]),
    9: (182, 22, [(3, 36), (2, 37)]),
    10: (216, 26, [(4, 43), (1, 44)]),
}
_ALIGN = {1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30], 6: [6, 34],
          7: [6, 22, 38], 8: [6, 24, 42], 9: [6, 26, 46], 10: [6, 28, 50]}

_EXP = [0] * 512
_LOG = [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i] = _x
    _LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]


def _gmul(a, b):
    return 0 if a == 0 or b == 0 else _EXP[_LOG[a] + _LOG[b]]


def _generator(deg):
    g = [1]
    for i in range(deg):
        nxt = [0] * (len(g) + 1)
        for j, c in enumerate(g):
            nxt[j] ^= c
            nxt[j + 1] ^= _gmul(c, _EXP[i])
        g = nxt
    return g


def _rs_remainder(data, deg):
    g = _generator(deg)
    rem = [0] * deg
    for b in data:
        factor = b ^ rem[0]
        rem = rem[1:] + [0]
        for i in range(deg):
            rem[i] ^= _gmul(g[i + 1], factor)
    return rem


def _bit(v, i):
    return (v >> i) & 1 == 1


class QRCode:
    def __init__(self, text):
        data = text.encode("utf-8")
        self.version = None
        for v in range(1, 11):
            cap_bits = _VERSIONS[v][0] * 8
            need = 4 + (8 if v < 10 else 16) + len(data) * 8
            if need <= cap_bits:
                self.version = v
                break
        if self.version is None:
            raise ValueError("Text too long for QR code (max ~210 bytes)")
        v = self.version
        self.size = 17 + 4 * v
        self._mod = [[False] * self.size for _ in range(self.size)]
        self._fn = [[False] * self.size for _ in range(self.size)]
        codewords = self._encode(data, v)
        allcw = self._add_ecc(codewords, v)
        self._draw_function_patterns()
        self._draw_codewords(allcw)
        best, best_pen = 0, None
        for m in range(8):
            self._apply_mask(m)
            self._draw_format(m)
            pen = self._penalty()
            if best_pen is None or pen < best_pen:
                best, best_pen = m, pen
            self._apply_mask(m)  # undo (xor)
        self._apply_mask(best)
        self._draw_format(best)
        self.mask = best
        self.modules = self._mod

    @staticmethod
    def _encode(data, v):
        bits = []

        def put(val, n):
            for i in range(n - 1, -1, -1):
                bits.append((val >> i) & 1)
        put(0b0100, 4)
        put(len(data), 8 if v < 10 else 16)
        for b in data:
            put(b, 8)
        cap = _VERSIONS[v][0] * 8
        put(0, min(4, cap - len(bits)))
        while len(bits) % 8:
            bits.append(0)
        cws = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]
        pad = 0xEC
        while len(cws) < _VERSIONS[v][0]:
            cws.append(pad)
            pad = 0x11 if pad == 0xEC else 0xEC
        return cws

    @staticmethod
    def _add_ecc(cws, v):
        _, ecn, groups = _VERSIONS[v]
        blocks, pos = [], 0
        for count, dlen in groups:
            for _ in range(count):
                d = cws[pos:pos + dlen]
                pos += dlen
                blocks.append((d, _rs_remainder(d, ecn)))
        out = []
        maxlen = max(len(b[0]) for b in blocks)
        for i in range(maxlen):
            for d, _e in blocks:
                if i < len(d):
                    out.append(d[i])
        for i in range(ecn):
            for _d, e in blocks:
                out.append(e[i])
        return out

    def _set(self, x, y, dark):
        self._mod[y][x] = dark
        self._fn[y][x] = True

    def _draw_function_patterns(self):
        s = self.size
        for i in range(s):
            self._set(6, i, i % 2 == 0)
            self._set(i, 6, i % 2 == 0)
        for cx, cy in ((3, 3), (s - 4, 3), (3, s - 4)):
            for dy in range(-4, 5):
                for dx in range(-4, 5):
                    xx, yy = cx + dx, cy + dy
                    if 0 <= xx < s and 0 <= yy < s:
                        self._set(xx, yy, max(abs(dx), abs(dy)) not in (2, 4))
        pos = _ALIGN[self.version]
        n = len(pos)
        for i in range(n):
            for j in range(n):
                if (i == 0 and j == 0) or (i == 0 and j == n - 1) or (i == n - 1 and j == 0):
                    continue
                for dy in range(-2, 3):
                    for dx in range(-2, 3):
                        self._set(pos[i] + dx, pos[j] + dy, max(abs(dx), abs(dy)) != 1)
        self._draw_format(0)
        if self.version >= 7:
            rem = self.version
            for _ in range(12):
                rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
            bits = (self.version << 12) | rem
            for i in range(18):
                b = _bit(bits, i)
                a = s - 11 + i % 3
                c = i // 3
                self._set(a, c, b)
                self._set(c, a, b)

    def _draw_format(self, mask):
        s = self.size
        data = (0 << 3) | mask  # ECC level M indicator = 00
        rem = data
        for _ in range(10):
            rem = (rem << 1) ^ ((rem >> 9) * 0x537)
        bits = ((data << 10) | rem) ^ 0x5412
        for i in range(0, 6):
            self._set(8, i, _bit(bits, i))
        self._set(8, 7, _bit(bits, 6))
        self._set(8, 8, _bit(bits, 7))
        self._set(7, 8, _bit(bits, 8))
        for i in range(9, 15):
            self._set(14 - i, 8, _bit(bits, i))
        for i in range(0, 8):
            self._set(s - 1 - i, 8, _bit(bits, i))
        for i in range(8, 15):
            self._set(8, s - 15 + i, _bit(bits, i))
        self._set(8, s - 8, True)

    def _draw_codewords(self, data):
        s = self.size
        i = 0
        total = len(data) * 8
        right = s - 1
        while right >= 1:
            if right == 6:
                right = 5
            for vert in range(s):
                for j in range(2):
                    x = right - j
                    upward = ((right + 1) & 2) == 0
                    y = s - 1 - vert if upward else vert
                    if not self._fn[y][x] and i < total:
                        self._mod[y][x] = _bit(data[i >> 3], 7 - (i & 7))
                        i += 1
            right -= 2

    def _apply_mask(self, m):
        s = self.size
        for y in range(s):
            for x in range(s):
                if self._fn[y][x]:
                    continue
                if m == 0: inv = (x + y) % 2 == 0
                elif m == 1: inv = y % 2 == 0
                elif m == 2: inv = x % 3 == 0
                elif m == 3: inv = (x + y) % 3 == 0
                elif m == 4: inv = (x // 3 + y // 2) % 2 == 0
                elif m == 5: inv = x * y % 2 + x * y % 3 == 0
                elif m == 6: inv = (x * y % 2 + x * y % 3) % 2 == 0
                else: inv = ((x + y) % 2 + x * y % 3) % 2 == 0
                if inv:
                    self._mod[y][x] = not self._mod[y][x]

    def _penalty(self):
        s, m = self.size, self._mod
        pen = 0
        cols = [[m[y][x] for y in range(s)] for x in range(s)]
        for line in m + cols:
            run = 1
            for i in range(1, s):
                if line[i] == line[i - 1]:
                    run += 1
                    if run == 5: pen += 3
                    elif run > 5: pen += 1
                else:
                    run = 1
            sl = "".join("1" if c else "0" for c in line)
            for pat in ("10111010000", "00001011101"):
                start = 0
                while True:
                    k = sl.find(pat, start)
                    if k < 0: break
                    pen += 40
                    start = k + 1
        for y in range(s - 1):
            for x in range(s - 1):
                c = m[y][x]
                if c == m[y][x + 1] == m[y + 1][x] == m[y + 1][x + 1]:
                    pen += 3
        dark = sum(sum(1 for c in r if c) for r in m)
        k = abs(dark * 20 - s * s * 10) // (s * s)
        return pen + k * 10


def make_matrix(text):
    return QRCode(text).modules


def to_svg(text, border=2, fg="#000000", bg="#ffffff", size=None):
    mat = make_matrix(text)
    n = len(mat)
    parts = []
    for y, row in enumerate(mat):
        x = 0
        while x < n:
            if row[x]:
                start = x
                while x < n and row[x]:
                    x += 1
                parts.append("M%d,%dh%dv1h-%dz" % (start + border, y + border, x - start, x - start))
            else:
                x += 1
    dim = n + border * 2
    wh = ' width="%s" height="%s"' % (size, size) if size else ""
    return ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 %d %d"%s shape-rendering="crispEdges">'
            '<rect width="100%%" height="100%%" fill="%s"/><path d="%s" fill="%s"/></svg>'
            % (dim, dim, wh, bg, "".join(parts), fg))
