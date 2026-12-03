/* EVLI offline QR decoder (no network, no dependencies).
 * Reads QR codes in byte mode with error-correction level M, versions 1-10 - exactly what this system prints on asset tags and room labels.
 * Exposes jsQR(rgbaData, width, height) -> {data: "text"} | null, the same call shape the scanner pages already use.
 * Pipeline: adaptive threshold -> finder-pattern search (1:1:3:1:1) -> alignment pattern -> perspective transform -> sample grid ->
 *           format-info BCH -> unmask -> de-interleave -> Reed-Solomon (Berlekamp-Massey) -> byte-mode text. */
(function (root) {
  'use strict';
  var EXP = new Uint8Array(512), LOG = new Uint8Array(256);
  (function () { var x = 1; for (var i = 0; i < 255; i++) { EXP[i] = x; LOG[x] = i; x <<= 1; if (x & 256) x ^= 0x11d; } for (i = 255; i < 512; i++) EXP[i] = EXP[i - 255]; })();
  function mul(a, b) { return a && b ? EXP[LOG[a] + LOG[b]] : 0; }
  function inv(a) { return EXP[255 - LOG[a]]; }

  // [data codewords, ec codewords per block, [[blocks, data codewords per block], ...]] for ECC level M
  var VER = { 1: [16, 10, [[1, 16]]], 2: [28, 16, [[1, 28]]], 3: [44, 26, [[1, 44]]], 4: [64, 18, [[2, 32]]], 5: [86, 24, [[2, 43]]], 6: [108, 16, [[4, 27]]],
    7: [124, 18, [[4, 31]]], 8: [154, 22, [[2, 38], [2, 39]]], 9: [182, 22, [[3, 36], [2, 37]]], 10: [216, 26, [[4, 43], [1, 44]]] };
  var ALIGN = { 1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30], 6: [6, 34], 7: [6, 22, 38], 8: [6, 24, 42], 9: [6, 26, 46], 10: [6, 28, 50] };

  // ---------------------------------------------------------------- Reed-Solomon
  function rsCorrect(cw, nEc) {
    var n = cw.length, S = [], bad = false, i, j;
    for (i = 0; i < nEc; i++) { var s = 0; for (j = 0; j < n; j++) s = mul(s, EXP[i]) ^ cw[j]; S.push(s); if (s) bad = true; }
    if (!bad) return cw;
    var C = [1], B = [1], L = 0, m = 1, b = 1;
    for (var k = 0; k < nEc; k++) {
      var d = S[k]; for (i = 1; i <= L; i++) d ^= mul(C[i] || 0, S[k - i]);
      if (d === 0) { m++; continue; }
      var T = C.slice(), coef = mul(d, inv(b));
      while (C.length < B.length + m) C.push(0);
      for (i = 0; i < B.length; i++) C[i + m] ^= mul(coef, B[i]);
      if (2 * L <= k) { L = k + 1 - L; B = T; b = d; m = 1; } else m++;
    }
    while (C.length && C[C.length - 1] === 0) C.pop();
    if (L > nEc / 2 || C.length - 1 !== L) return null;
    var pos = [];
    for (var p = 0; p < n; p++) { var x = EXP[(255 - p) % 255], v = 0, xp = 1; for (i = 0; i < C.length; i++) { v ^= mul(C[i], xp); xp = mul(xp, x); } if (v === 0) pos.push(p); }
    if (pos.length !== L) return null;
    var om = []; for (i = 0; i < nEc; i++) { var o = 0; for (j = 0; j <= i && j < C.length; j++) o ^= mul(C[j], S[i - j]); om.push(o); }
    var out = cw.slice();
    for (var q = 0; q < pos.length; q++) {
      var Xk = EXP[pos[q]], Xi = inv(Xk), ov = 0, xpw = 1, dv = 0;
      for (i = 0; i < om.length; i++) { ov ^= mul(om[i], xpw); xpw = mul(xpw, Xi); }
      for (i = 1; i < C.length; i += 2) { var pw = 1; for (j = 0; j < i - 1; j++) pw = mul(pw, Xi); dv ^= mul(C[i], pw); }
      if (!dv) return null;
      out[n - 1 - pos[q]] ^= mul(Xk, mul(ov, inv(dv)));
    }
    for (i = 0; i < nEc; i++) { var s2 = 0; for (j = 0; j < n; j++) s2 = mul(s2, EXP[i]) ^ out[j]; if (s2) return null; }
    return out;
  }

  // ---------------------------------------------------------------- binarisation (adaptive threshold via integral image)
  function binarize(rgba, w, h, invert, bias, radDiv) {
    var g = new Uint8Array(w * h), i, p;
    for (i = 0, p = 0; i < g.length; i++, p += 4) { var v = (rgba[p] * 77 + rgba[p + 1] * 150 + rgba[p + 2] * 29) >> 8; g[i] = invert ? 255 - v : v; }
    var W = w + 1, I = new Float64Array(W * (h + 1)), x, y;
    for (y = 0; y < h; y++) { var row = 0; for (x = 0; x < w; x++) { row += g[y * w + x]; I[(y + 1) * W + x + 1] = I[y * W + x + 1] + row; } }
    var r = Math.max(8, Math.round(Math.min(w, h) / (radDiv || 16))), bin = new Uint8Array(w * h);
    for (y = 0; y < h; y++) {
      var y0 = Math.max(0, y - r), y1 = Math.min(h, y + r + 1);
      for (x = 0; x < w; x++) {
        var x0 = Math.max(0, x - r), x1 = Math.min(w, x + r + 1);
        var sum = I[y1 * W + x1] - I[y0 * W + x1] - I[y1 * W + x0] + I[y0 * W + x0], mean = sum / ((x1 - x0) * (y1 - y0));
        bin[y * w + x] = g[y * w + x] < mean * (bias || 0.92) - 2 ? 1 : 0;
      }
    }
    return bin;
  }

  // ---------------------------------------------------------------- finder patterns
  function runsAround(bin, w, h, cx, cy, dx, dy) {
    // five runs (dark, light, dark, light, dark) centred on (cx,cy) which must be dark; returns [r0..r4] or null
    function walk(sx, sy, ddx, ddy, wantDark, limit) {
      var n = 0, x = sx, y = sy;
      while (x >= 0 && y >= 0 && x < w && y < h && (bin[y * w + x] === 1) === wantDark && n < limit) { n++; x += ddx; y += ddy; }
      return n;
    }
    var lim = Math.max(w, h);
    var c1 = walk(cx, cy, dx, dy, true, lim), c2 = walk(cx - dx, cy - dy, -dx, -dy, true, lim);
    var a = walk(cx + dx * c1, cy + dy * c1, dx, dy, false, lim), b = walk(cx - dx * (c2 + 1), cy - dy * (c2 + 1), -dx, -dy, false, lim);
    var a2 = walk(cx + dx * (c1 + a), cy + dy * (c1 + a), dx, dy, true, lim), b2 = walk(cx - dx * (c2 + b + 1), cy - dy * (c2 + b + 1), -dx, -dy, true, lim);
    if (!c1 || !a || !b || !a2 || !b2) return null;
    return { runs: [b2, b, c1 + c2, a, a2], center: c1 + c2, off: (c1 - c2) / 2 };
  }
  function ratioOk(r) {
    var tot = r[0] + r[1] + r[2] + r[3] + r[4]; if (tot < 7) return 0;
    var m = tot / 7, v = m * 0.62;
    return Math.abs(r[0] - m) < v && Math.abs(r[1] - m) < v && Math.abs(r[2] - 3 * m) < 3 * v && Math.abs(r[3] - m) < v && Math.abs(r[4] - m) < v ? m : 0;
  }
  function findFinders(bin, w, h) {
    var cands = [], step = Math.max(1, Math.floor(h / 240)), y, x;
    for (y = 0; y < h; y += step) {
      var runs = [], cur = bin[y * w], len = 0, start = 0;
      for (x = 0; x <= w; x++) {
        var v = x < w ? bin[y * w + x] : -1;
        if (v === cur) { len++; continue; }
        runs.push([cur, len, x - len]);
        cur = v; len = 1;
      }
      for (var i = 0; i + 4 < runs.length; i++) {
        if (runs[i][0] !== 1) continue;
        var r = [runs[i][1], runs[i + 1][1], runs[i + 2][1], runs[i + 3][1], runs[i + 4][1]];
        var m = ratioOk(r); if (!m) continue;
        var cx = runs[i + 2][2] + runs[i + 2][1] / 2;
        // verify vertically through the centre, then horizontally again through the refined centre
        var vx = Math.round(cx - 0.5);
        var vr = runsAround(bin, w, h, vx, y, 0, 1); if (!vr || !ratioOk(vr.runs)) continue;
        var cy = y + vr.off + 0.0;
        var hr = runsAround(bin, w, h, vx, Math.round(cy - 0.5 + 0.5), 1, 0); if (!hr || !ratioOk(hr.runs)) continue;
        var fx = vx + hr.off + 0.5, fy = cy + 0.5 - 0.5 + 0.5, mod = (ratioOk(vr.runs) + ratioOk(hr.runs)) / 2;
        fy = y + vr.off + 0.5;
        var merged = false;
        for (var k = 0; k < cands.length; k++) {
          var c = cands[k];
          if (Math.abs(c.x - fx) < c.m * 2 && Math.abs(c.y - fy) < c.m * 2 && Math.abs(c.m - mod) < c.m * 0.5) {
            c.x = (c.x * c.n + fx) / (c.n + 1); c.y = (c.y * c.n + fy) / (c.n + 1); c.m = (c.m * c.n + mod) / (c.n + 1); c.n++; merged = true; break;
          }
        }
        if (!merged) cands.push({ x: fx, y: fy, m: mod, n: 1 });
      }
    }
    return cands;
  }
  function pickTriples(c) {
    c = c.slice().sort(function (a, b) { return b.n - a.n; }).slice(0, 9);
    var out = [], i, j, k;
    for (i = 0; i < c.length; i++) for (j = i + 1; j < c.length; j++) for (k = j + 1; k < c.length; k++) {
      var t = [c[i], c[j], c[k]], best = null;
      for (var o = 0; o < 3; o++) {
        var O = t[o], P = t[(o + 1) % 3], Q = t[(o + 2) % 3];
        var dp = Math.hypot(P.x - O.x, P.y - O.y), dq = Math.hypot(Q.x - O.x, Q.y - O.y);
        var cos = ((P.x - O.x) * (Q.x - O.x) + (P.y - O.y) * (Q.y - O.y)) / (dp * dq);
        var sizeDiff = Math.abs(dp - dq) / Math.max(dp, dq);
        var ms = Math.max(O.m, P.m, Q.m) / Math.min(O.m, P.m, Q.m);
        if (Math.abs(cos) < 0.35 && sizeDiff < 0.4 && ms < 1.6) { var score = Math.abs(cos) + sizeDiff + (ms - 1) - 0.02 * (O.n + P.n + Q.n); if (!best || score < best.score) best = { O: O, P: P, Q: Q, score: score }; }
      }
      if (best) out.push(best);
    }
    out.sort(function (a, b) { return a.score - b.score; });
    return out.slice(0, 4);
  }

  // ---------------------------------------------------------------- geometry
  function homography(src, dst) {
    var A = [], i, j, k;
    for (i = 0; i < 4; i++) {
      var u = src[i][0], v = src[i][1], x = dst[i][0], y = dst[i][1];
      A.push([u, v, 1, 0, 0, 0, -u * x, -v * x, x]); A.push([0, 0, 0, u, v, 1, -u * y, -v * y, y]);
    }
    for (i = 0; i < 8; i++) {
      var piv = i; for (j = i + 1; j < 8; j++) if (Math.abs(A[j][i]) > Math.abs(A[piv][i])) piv = j;
      if (Math.abs(A[piv][i]) < 1e-12) return null;
      var tmp = A[i]; A[i] = A[piv]; A[piv] = tmp;
      for (j = 0; j < 8; j++) { if (j === i) continue; var f = A[j][i] / A[i][i]; for (k = i; k < 9; k++) A[j][k] -= f * A[i][k]; }
    }
    var h = []; for (i = 0; i < 8; i++) h.push(A[i][8] / A[i][i]); h.push(1);
    return function (u, v) { var d = h[6] * u + h[7] * v + 1; return [(h[0] * u + h[1] * v + h[2]) / d, (h[3] * u + h[4] * v + h[5]) / d]; };
  }
  function findAlignment(bin, w, h, est, mvx, mvy) {
    var m = Math.hypot(mvx[0], mvx[1]), rad = Math.round(m * 4), step = Math.max(1, Math.round(m / 4)), scores = [], best = 0;
    for (var dy = -rad; dy <= rad; dy += step) for (var dx = -rad; dx <= rad; dx += step) {
      var cx = est[0] + dx, cy = est[1] + dy, score = 0;
      for (var a = -2; a <= 2; a++) for (var b = -2; b <= 2; b++) {
        var px = Math.round(cx + a * mvx[0] + b * mvy[0]), py = Math.round(cy + a * mvx[1] + b * mvy[1]);
        if (px < 0 || py < 0 || px >= w || py >= h) continue;
        var dark = bin[py * w + px] === 1, want = Math.max(Math.abs(a), Math.abs(b)) !== 1;
        if (dark === want) score++;
      }
      scores.push([cx, cy, score]); if (score > best) best = score;
    }
    if (best < 22) return null;
    // many positions fit equally well (a plateau): the true centre is the middle of the plateau, not its first point
    var sx = 0, sy = 0, n = 0;
    for (var i = 0; i < scores.length; i++) if (scores[i][2] >= best) { sx += scores[i][0]; sy += scores[i][1]; n++; }
    return [sx / n, sy / n];
  }

  // ---------------------------------------------------------------- module grid -> text
  function funcMap(ver) {
    var s = 17 + 4 * ver, f = [], i, j, x, y;
    for (i = 0; i < s; i++) { f.push(new Uint8Array(s)); }
    function box(x0, y0, x1, y1) { for (var yy = y0; yy <= y1; yy++) for (var xx = x0; xx <= x1; xx++) if (xx >= 0 && yy >= 0 && xx < s && yy < s) f[yy][xx] = 1; }
    box(0, 0, 8, 8); box(s - 8, 0, s - 1, 8); box(0, s - 8, 8, s - 1);
    for (i = 0; i < s; i++) { f[6][i] = 1; f[i][6] = 1; }
    var pos = ALIGN[ver], n = pos.length;
    for (i = 0; i < n; i++) for (j = 0; j < n; j++) { if ((i === 0 && j === 0) || (i === 0 && j === n - 1) || (i === n - 1 && j === 0)) continue; box(pos[i] - 2, pos[j] - 2, pos[i] + 2, pos[j] + 2); }
    if (ver >= 7) { box(s - 11, 0, s - 9, 5); box(0, s - 11, 5, s - 9); }
    return f;
  }
  var FMT = []; (function () { for (var d = 0; d < 32; d++) { var r = d; for (var i = 0; i < 10; i++) r = (r << 1) ^ ((r >> 9) * 0x537); FMT.push(((d << 10) | r) ^ 0x5412); } })();
  function popcnt(x) { var n = 0; while (x) { n += x & 1; x >>= 1; } return n; }
  function readFormat(M, s) {
    function bit(x, y) { return M[y][x] ? 1 : 0; }
    var a = 0, b = 0, i;
    for (i = 0; i < 6; i++) a |= bit(8, i) << i;
    a |= bit(8, 7) << 6; a |= bit(8, 8) << 7; a |= bit(7, 8) << 8;
    for (i = 9; i < 15; i++) a |= bit(14 - i, 8) << i;
    for (i = 0; i < 8; i++) b |= bit(s - 1 - i, 8) << i;
    for (i = 8; i < 15; i++) b |= bit(8, s - 15 + i) << i;
    var best = -1, bd = 99;
    for (var k = 0; k < 32; k++) { var d = Math.min(popcnt(FMT[k] ^ a), popcnt(FMT[k] ^ b)); if (d < bd) { bd = d; best = k; } }
    return bd <= 3 ? best : -1;
  }
  function maskBit(m, x, y) {
    switch (m) {
      case 0: return (x + y) % 2 === 0; case 1: return y % 2 === 0; case 2: return x % 3 === 0; case 3: return (x + y) % 3 === 0;
      case 4: return (Math.floor(x / 3) + Math.floor(y / 2)) % 2 === 0; case 5: return (x * y) % 2 + (x * y) % 3 === 0;
      case 6: return ((x * y) % 2 + (x * y) % 3) % 2 === 0; default: return ((x + y) % 2 + (x * y) % 3) % 2 === 0;
    }
  }
  function decodeMatrix(M, ver) {
    var s = 17 + 4 * ver, fmt = readFormat(M, s);
    if (fmt < 0 || (fmt >> 3) !== 0) return null;                       // not error-correction level M
    var mask = fmt & 7, F = funcMap(ver), bits = [], right, vert, j;
    for (right = s - 1; right >= 1; right -= 2) {
      if (right === 6) right = 5;
      for (vert = 0; vert < s; vert++) for (j = 0; j < 2; j++) {
        var x = right - j, up = ((right + 1) & 2) === 0, y = up ? s - 1 - vert : vert;
        if (!F[y][x]) { var v = M[y][x] ? 1 : 0; if (maskBit(mask, x, y)) v ^= 1; bits.push(v); }
      }
    }
    var info = VER[ver], total = info[0] + 0, ecn = info[1], blocks = [], nb = 0, i, k;
    info[2].forEach(function (g) { for (var q = 0; q < g[0]; q++) blocks.push(g[1]); });
    nb = blocks.length;
    var cws = []; for (i = 0; i + 7 < bits.length; i += 8) { var c = 0; for (k = 0; k < 8; k++) c = (c << 1) | bits[i + k]; cws.push(c); }
    var dataBlocks = blocks.map(function () { return []; }), ecBlocks = blocks.map(function () { return []; }), pos = 0, maxd = Math.max.apply(null, blocks);
    for (i = 0; i < maxd; i++) for (k = 0; k < nb; k++) if (i < blocks[k]) dataBlocks[k].push(cws[pos++]);
    for (i = 0; i < ecn; i++) for (k = 0; k < nb; k++) ecBlocks[k].push(cws[pos++]);
    var data = [];
    for (k = 0; k < nb; k++) { var fixed = rsCorrect(dataBlocks[k].concat(ecBlocks[k]), ecn); if (!fixed) return null; data = data.concat(fixed.slice(0, blocks[k])); }
    // byte-mode segments
    var bp = 0, text = [];
    function take(n) { var v = 0; for (var q = 0; q < n; q++) { var byte = data[(bp >> 3)]; if (byte === undefined) return -1; v = (v << 1) | ((byte >> (7 - (bp & 7))) & 1); bp++; } return v; }
    while (true) {
      var mode = take(4); if (mode <= 0) break;
      if (mode !== 4) return null;
      var cnt = take(ver <= 9 ? 8 : 16); if (cnt < 0) return null;
      for (i = 0; i < cnt; i++) { var by = take(8); if (by < 0) return null; text.push(by); }
    }
    try { return decodeURIComponent(text.map(function (b) { return '%' + (b < 16 ? '0' : '') + b.toString(16); }).join('')); }
    catch (e) { return text.map(function (b) { return String.fromCharCode(b); }).join(''); }
  }

  function moduleAlong(bin, w, h, c, ux, uy) {
    // module size measured along the code's own axis (direction u): centre dark block (1.5 modules each way) + light ring + dark ring = 3.5 modules each way
    var tot = 0;
    for (var sgn = -1; sgn <= 1; sgn += 2) {
      var t = 0, st = 0, len = [0, 0, 0], want = true, k = 0;
      while (k < 3 && t < 400) {
        var px = Math.floor(c.x + sgn * ux * t), py = Math.floor(c.y + sgn * uy * t);
        if (px < 0 || py < 0 || px >= w || py >= h) return 0;
        var dark = bin[py * w + px] === 1;
        if (dark === want) { len[k] += 0.5; } else { k++; want = !want; if (k < 3) len[k] += 0.5; }
        t += 0.5;
      }
      if (k < 3) return 0;
      tot += len[0] + len[1] + len[2];
    }
    return tot / 7;
  }

  function tryTriple(bin, w, h, T) {
    var O = T.O, P = T.P, Q = T.Q;
    var cross = (P.x - O.x) * (Q.y - O.y) - (P.y - O.y) * (Q.x - O.x);
    var TR = cross > 0 ? P : Q, BL = cross > 0 ? Q : P;
    var d1 = Math.hypot(TR.x - O.x, TR.y - O.y), d2 = Math.hypot(BL.x - O.x, BL.y - O.y);
    var ax = [(TR.x - O.x) / d1, (TR.y - O.y) / d1], ay = [(BL.x - O.x) / d2, (BL.y - O.y) / d2], ms = [];
    [[O, ax], [O, ay], [TR, ax], [BL, ay], [TR, ay], [BL, ax]].forEach(function (z) { var v = moduleAlong(bin, w, h, z[0], z[1][0], z[1][1]); if (v > 1) ms.push(v); });
    if (ms.length < 3) return null;
    ms.sort(function (a, b) { return a - b; });
    var m = ms[Math.floor(ms.length / 2)];
    var dimEst = (d1 + d2) / 2 / m + 7, ver = Math.round((dimEst - 17) / 4);
    var results = [ver, ver - 1, ver + 1];
    var tried = {};
    for (var ri = 0; ri < results.length; ri++) {
      var v = results[ri]; if (v < 1 || v > 10 || tried[v]) continue; tried[v] = 1;
      var s = 17 + 4 * v, span = s - 7;
      var mvx = [(TR.x - O.x) / span, (TR.y - O.y) / span], mvy = [(BL.x - O.x) / span, (BL.y - O.y) / span];
      var fwd = function (u, vv) { return [O.x + (u - 3.5) * mvx[0] + (vv - 3.5) * mvy[0], O.y + (u - 3.5) * mvx[1] + (vv - 3.5) * mvy[1]]; };
      var H = null;
      if (v >= 2) {
        var est = fwd(s - 6.5, s - 6.5), al = findAlignment(bin, w, h, est, mvx, mvy);
        if (al) H = homography([[3.5, 3.5], [s - 3.5, 3.5], [3.5, s - 3.5], [s - 6.5, s - 6.5]], [[O.x, O.y], [TR.x, TR.y], [BL.x, BL.y], al]);
      }
      if (!H) H = function (u, vv) { return fwd(u, vv); };
      var M = [], x, y;
      for (y = 0; y < s; y++) {
        M.push([]);
        for (x = 0; x < s; x++) {
          var votes = 0, offs = [[0.5, 0.5], [0.3, 0.5], [0.7, 0.5], [0.5, 0.3], [0.5, 0.7]];
          for (var q = 0; q < 5; q++) { var pt = H(x + offs[q][0], y + offs[q][1]), px = Math.floor(pt[0]), py = Math.floor(pt[1]); if (px >= 0 && py >= 0 && px < w && py < h && bin[py * w + px]) votes++; }
          M[y].push(votes >= 3);
        }
      }
      var out = decodeMatrix(M, v);
      if (out === null) { var Mt = M.map(function (r, yy) { return r.map(function (_, xx) { return M[xx][yy]; }); }); out = decodeMatrix(Mt, v); }   // mirrored image
      if (out !== null) return out;
    }
    return null;
  }

  // Several binarisation settings are tried in turn (a frame that fails with one often decodes with another: blur, glare, low contrast).
  var PASSES = [[false, 0.92, 16], [false, 0.97, 24], [false, 0.86, 10], [true, 0.92, 16], [false, 1.0, 32]];
  function decode(rgba, w, h) {
    for (var pass = 0; pass < PASSES.length; pass++) {
      var P = PASSES[pass], bin = binarize(rgba, w, h, P[0], P[1], P[2]);
      var f = findFinders(bin, w, h); if (f.length < 3) continue;
      var triples = pickTriples(f);
      for (var i = 0; i < triples.length; i++) { var r = tryTriple(bin, w, h, triples[i]); if (r !== null) return r; }
    }
    return null;
  }
  root.EVLIQR = { decode: decode, rsCorrect: rsCorrect, _i: { tryTriple: tryTriple, findAlignment: findAlignment, homography: homography, binarize: binarize, findFinders: findFinders, pickTriples: pickTriples, decodeMatrix: decodeMatrix, funcMap: funcMap, readFormat: readFormat } };
  root.jsQR = function (data, width, height) { var t = decode(data, width, height); return t === null ? null : { data: t }; };
  if (typeof module !== 'undefined' && module.exports) module.exports = root.EVLIQR;
})(typeof window !== 'undefined' ? window : (typeof self !== 'undefined' ? self : this));
