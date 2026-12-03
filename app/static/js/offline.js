/* EVLI offline drafts. A field update made without a connection is kept on THIS device and sent when the connection returns.
 * Safety rules (the server enforces them too): every draft carries the asset's row version it was based on; the server applies it only if
 * that version is still current, otherwise it holds it as a conflict for a person to review - a newer record is never overwritten silently.
 * Drafts are idempotent (client_id), so a lost response and a retry cannot apply a change twice. Photos are not queued offline.
 * createQueue(store, fetchFn, csrfFn) is storage-agnostic so it can be unit-tested in Node; the browser uses an IndexedDB store. */
(function (root) {
  'use strict';
  function uuid() {
    if (root.crypto && root.crypto.randomUUID) return root.crypto.randomUUID();
    return 'd' + Date.now().toString(36) + Math.random().toString(36).slice(2, 10);
  }
  function createQueue(store, fetchFn, csrfFn) {
    var syncing = false;
    return {
      add: function (draft) {
        var d = Object.assign({ client_id: uuid(), captured_at: new Date().toISOString(), state: 'Waiting' }, draft);
        return store.put('drafts', d).then(function () { return d; });
      },
      list: function () { return store.all('drafts'); },
      discard: function (id) { return store.del('drafts', id); },
      /* Sends every waiting draft. Resolves to a summary {applied, conflict, rejected, failed}. Network failure leaves drafts untouched. */
      sync: function () {
        if (syncing) return Promise.resolve({ busy: true });
        syncing = true;
        var sum = { applied: 0, conflict: 0, rejected: 0, failed: 0 };
        return store.all('drafts').then(function (all) {
          var waiting = all.filter(function (d) { return d.state === 'Waiting'; });
          if (!waiting.length) return sum;
          var body = JSON.stringify({ drafts: waiting.map(function (d) { return { client_id: d.client_id, kind: d.kind, asset: d.asset, base_version: d.base_version, payload: d.payload, captured_at: d.captured_at }; }) });
          return fetchFn('/api/sync', { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrfFn() }, body: body })
            .then(function (r) { if (r.status === 401 || r.status === 400 && false) { throw new Error('signin'); } if (!r.ok) throw new Error('http ' + r.status); return r.json(); })
            .then(function (j) {
              var byId = {}; waiting.forEach(function (d) { byId[d.client_id] = d; });
              return Promise.all((j.results || []).map(function (res) {
                var d = byId[res.client_id]; if (!d) return null;
                if (res.status === 'Applied') { sum.applied++; return store.del('drafts', d.client_id); }
                if (res.status === 'Conflict') { sum.conflict++; d.state = 'Conflict'; d.message = res.message; return store.put('drafts', d); }
                sum.rejected++; d.state = 'Rejected'; d.message = res.message; return store.put('drafts', d);
              })).then(function () { return sum; });
            })
            .catch(function (e) { sum.failed = waiting.length; sum.error = String(e && e.message || e); return sum; });
        }).then(function (s) { syncing = false; return s; }, function (e) { syncing = false; throw e; });
      }
    };
  }

  // ---------------- IndexedDB store (browser only)
  function idbStore() {
    var dbp = null;
    function open() {
      if (dbp) return dbp;
      dbp = new Promise(function (res, rej) {
        var rq = indexedDB.open('evli-offline', 1);
        rq.onupgradeneeded = function () { var db = rq.result; db.createObjectStore('drafts', { keyPath: 'client_id' }); db.createObjectStore('assets', { keyPath: 'asset_id' }); };
        rq.onsuccess = function () { res(rq.result); }; rq.onerror = function () { rej(rq.error); };
      });
      return dbp;
    }
    function tx(name, mode, fn) { return open().then(function (db) { return new Promise(function (res, rej) { var t = db.transaction(name, mode), o = t.objectStore(name), out = fn(o); t.oncomplete = function () { res(out && out.result); }; t.onerror = function () { rej(t.error); }; }); }); }
    return {
      put: function (n, v) { return tx(n, 'readwrite', function (o) { return o.put(v); }); },
      all: function (n) { return tx(n, 'readonly', function (o) { return o.getAll(); }); },
      del: function (n, k) { return tx(n, 'readwrite', function (o) { return o.delete(k); }); },
      clear: function (n) { return tx(n, 'readwrite', function (o) { return o.clear(); }); }
    };
  }
  root.EVLIOffline = { createQueue: createQueue };
  if (typeof module !== 'undefined' && module.exports) { module.exports = root.EVLIOffline; return; }
  if (typeof document === 'undefined') return;

  // ---------------- page wiring
  var store = idbStore(), csrf = function () { var m = document.querySelector('meta[name="csrf-token"]'); return m ? m.content : ''; };
  var queue = createQueue(store, function (u, o) { return root.fetch(u, o); }, csrf);
  root.EVLIQueue = queue;
  function banner(text, tone) {
    var b = document.getElementById('offline-banner');
    if (!b) { b = document.createElement('div'); b.id = 'offline-banner'; b.setAttribute('role', 'status'); document.body.insertBefore(b, document.body.firstChild); }
    b.className = 'flash ' + (tone || 'warn') + ' offline-banner'; b.textContent = text; b.hidden = !text;
  }
  function refresh() {
    queue.list().then(function (l) {
      var w = l.filter(function (d) { return d.state === 'Waiting'; }).length, c = l.filter(function (d) { return d.state === 'Conflict'; }).length, r = l.filter(function (d) { return d.state === 'Rejected'; }).length;
      var parts = []; if (w) parts.push(w + ' change(s) waiting to be sent'); if (c) parts.push(c + ' need review (see Offline conflicts)'); if (r) parts.push(r + ' could not be applied');
      banner(!navigator.onLine ? 'You are offline. ' + (parts.join('; ') || 'Changes are saved on this device.') : parts.join('; '), c || r ? 'warn' : 'info');
      var s = document.getElementById('drafts-summary'), ul = document.getElementById('drafts-list');
      if (s) { s.textContent = l.length ? l.length + ' draft(s) on this device.' : 'No drafts saved.'; }
      if (ul) { ul.innerHTML = ''; l.forEach(function (d) { var li = document.createElement('li'); li.textContent = d.asset + ' - ' + d.kind + ' - ' + d.state + (d.message ? ': ' + d.message : ''); ul.appendChild(li); }); }
    });
  }
  function syncNow() { if (!navigator.onLine) return Promise.resolve(); return queue.sync().then(function (s) { refresh(); return s; }); }
  root.addEventListener('online', syncNow); root.addEventListener('offline', refresh);

  // remember the assets this person opened by scan (what they are allowed to see), so a draft can be prepared offline
  function cacheAssetFromPage() {
    var box = document.getElementById('field-actions'); if (!box || !navigator.onLine) return;
    root.fetch(box.getAttribute('data-snapshot'), { credentials: 'same-origin' }).then(function (r) { return r.ok ? r.json() : null; }).then(function (j) { if (j) store.put('assets', j); });
  }
  // forms marked data-offline: if the request cannot reach the server, keep it as a draft instead of losing it
  document.addEventListener('submit', function (e) {
    var f = e.target; if (!f.getAttribute || !f.getAttribute('data-offline')) return;
    if (navigator.onLine) return;                                         // online: normal form post, server decides
    var box = document.getElementById('field-actions'); if (!box) return;
    if (f.querySelector('input[type=file]') && f.querySelector('input[type=file]').files.length) { banner('Photos need a connection. Remove the photo or wait until you are online.', 'warn'); e.preventDefault(); return; }
    e.preventDefault();
    var payload = {}; new FormData(f).forEach(function (v, k) { if (k !== '_csrf' && k !== 'kind' && k !== 'files' && typeof v === 'string') payload[k] = v; });
    queue.add({ kind: f.getAttribute('data-offline'), asset: box.getAttribute('data-asset'), base_version: parseInt(box.getAttribute('data-version'), 10), payload: payload }).then(function () { banner('Saved on this device. It will be sent when you are back online.', 'info'); refresh(); });
  }, true);
  // signing out removes the saved asset details from this device (waiting drafts are kept: they are the person's own unsent work)
  document.addEventListener('submit', function (e) { var f = e.target; if (f.action && /\/logout$/.test(f.action)) { store.clear('assets'); } }, true);
  var retry = document.getElementById('retry'); if (retry) retry.addEventListener('click', function () { location.href = '/'; });
  if ('serviceWorker' in navigator) { navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(function () { /* HTTP (non-secure) pages cannot register a service worker: the app still works online */ }); }
  cacheAssetFromPage(); refresh(); syncNow();
  if (document.getElementById('cache-list')) { store.all('assets').then(function (l) { var ul = document.getElementById('cache-list'); l.forEach(function (a) { var li = document.createElement('li'); li.textContent = a.asset_id + ' - ' + a.name + ' (' + a.condition + ' / ' + a.status + ')'; ul.appendChild(li); }); if (!l.length) ul.innerHTML = '<li class="muted">None yet. Scan an asset while online to make it available.</li>'; }); }
})(typeof window !== 'undefined' ? window : globalThis);
