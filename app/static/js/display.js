/* EVLI display preferences: palette, text size, density. Loaded in <head> so the choice is applied before the page paints (no flash).
   Stored per browser (localStorage); nothing is sent to the server. The property default palette comes from Settings via <meta name="evli-palette-default">. */
(function () {
  var d = document.documentElement;
  var PAL = /^(auto|linen|sage|mist|dusk|night)$/, DEN = /^(comfortable|compact)$/;
  var SCALE = { small: 0.74, large: 0.98, larger: 1.12 };          // "default" = the built-in size, so it is simply not set
  var get = function (k) { try { return localStorage.getItem(k); } catch (e) { return null; } };
  var put = function (k, v) { try { if (v === null || v === undefined) localStorage.removeItem(k); else localStorage.setItem(k, v); } catch (e) {} };
  var meta = document.querySelector('meta[name="evli-palette-default"]');
  var def = meta && PAL.test(meta.content) ? meta.content : '';
  var mq = window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null;

  function choice() {                                                // what the person picked: 'default' | 'system' | a palette key
    var v = get('evli.palette');
    return v === 'system' || PAL.test(v || '') ? v : 'default';
  }
  function effective() {                                             // the palette actually shown ('' = original system colours)
    var c = choice();
    if (c === 'default') c = def;
    if (c === 'system') c = '';
    if (c === 'auto') c = mq && mq.matches ? 'dusk' : 'mist';
    return c;
  }
  function apply() {
    var p = effective();
    if (p) d.setAttribute('data-palette', p); else d.removeAttribute('data-palette');
    var s = get('evli.scale');
    if (SCALE[s]) d.style.setProperty('--ui-scale', SCALE[s]); else d.style.removeProperty('--ui-scale');
    var n = get('evli.density');
    if (DEN.test(n || '') && n !== 'comfortable') d.setAttribute('data-density', n); else d.removeAttribute('data-density');
  }
  apply();
  if (mq) { var onMq = function () { if (choice() === 'auto' || (choice() === 'default' && def === 'auto')) apply(); };
    if (mq.addEventListener) mq.addEventListener('change', onMq); else if (mq.addListener) mq.addListener(onMq); }

  window.EvliDisplay = {
    state: function () { return { palette: choice(), scale: SCALE[get('evli.scale')] ? get('evli.scale') : 'default', density: DEN.test(get('evli.density') || '') ? get('evli.density') : 'comfortable', def: def, shown: effective() }; },
    setPalette: function (v) { put('evli.palette', v === 'default' ? null : v); apply(); },
    setScale: function (v) { put('evli.scale', SCALE[v] ? v : null); apply(); },
    setDensity: function (v) { put('evli.density', v === 'compact' ? 'compact' : null); apply(); },
    reset: function () { put('evli.palette', null); put('evli.scale', null); put('evli.density', null); apply(); }
  };
})();
