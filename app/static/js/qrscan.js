/* EVLI scanning helpers, shared by the scanner pages. Works offline.
 *   EVLIScan.detector()      -> {detect(videoEl)} using the browser's native BarcodeDetector when it exists, otherwise the bundled decoder
 *                               (qrdecode.js) on downscaled camera frames, so iPhones, Firefox and older Android browsers can scan live too.
 *   EVLIScan.decodeFile(f)   -> Promise<string|null>: reads a photo of a tag, trying several sizes (a 12-megapixel photo is never decoded at full size).
 */
(function (root) {
  'use strict';
  var work = null;
  function ctxFor(w, h) {
    if (!work) { work = document.createElement('canvas'); }
    work.width = w; work.height = h;
    return work.getContext('2d', { willReadFrequently: true });
  }
  function decodeSource(src, sw, sh, maxSide) {
    var k = Math.min(1, maxSide / Math.max(sw, sh)), w = Math.max(1, Math.round(sw * k)), h = Math.max(1, Math.round(sh * k));
    var c = ctxFor(w, h);
    c.drawImage(src, 0, 0, w, h);
    var px = c.getImageData(0, 0, w, h);
    var r = root.jsQR ? root.jsQR(px.data, w, h) : null;
    return r && r.data ? r.data : null;
  }
  function frameDetector() {
    var lastTry = 0, sizes = [720, 1080, 480], n = 0;
    return {
      native: false,
      detect: function (video) {
        var now = Date.now();
        if (now - lastTry < 160 || video.readyState < 2 || !video.videoWidth) return Promise.resolve([]);   // ~6 attempts per second keeps phones cool
        lastTry = now;
        var text = decodeSource(video, video.videoWidth, video.videoHeight, sizes[n++ % sizes.length]);
        return Promise.resolve(text ? [{ rawValue: text }] : []);
      }
    };
  }
  root.EVLIScan = {
    hasNative: function () { return 'BarcodeDetector' in root; },
    detector: function () {
      if ('BarcodeDetector' in root) {
        try { return new root.BarcodeDetector({ formats: ['qr_code'] }); } catch (e) { /* fall through to the bundled decoder */ }
      }
      return frameDetector();
    },
    decodeFile: function (file) {
      return createImageBitmap(file).then(function (bmp) {
        var out = null, sizes = [1600, 1000, 2400, 700];
        for (var i = 0; i < sizes.length && !out; i++) out = decodeSource(bmp, bmp.width, bmp.height, sizes[i]);
        if (bmp.close) bmp.close();
        return out;
      });
    }
  };
})(window);
