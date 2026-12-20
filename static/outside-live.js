/* The live view inside CODEC (docs/GATE-HANDSHAKE-DESIGN.md section 5), on /outside/live/{handoff id}.

   A website paused on the Mac for a captcha, bot check or sign-in. The dashboard passes the live view's
   JPEG frames through (server-sent events, base64 in each message, as Gate's own viewer reads them) and the
   owner's taps, typing, keys and scrolls back; the phone never holds a Gate link or token. Done or Give up
   ends the handoff; a closed one answers 410 and the page says so.

   The top half is plain functions, so Node can test them (tests/test_outside_pages.py). */
(function (root) {
  'use strict';

  var MIN_SWIPE = 24;     // px on screen: less is a tap
  var MAX_SCROLL = 2000;  // the live view refuses more
  var TEXT = {
    done: 'Thanks. The run goes on.',
    abandon: 'Stopped. The run ends without reading the page.',
    gone: 'This check is over: it was cleared, given up, opened at the Mac, or its time ran out.',
    bad: 'This link is not complete. Open it again from the Inbox.'
  };

  // ── plain functions ────────────────────────────────────────────────────

  function handoffId(pathname) {
    var m = /^\/outside\/live\/([A-Za-z0-9_-]{1,64})\/?$/.exec(String(pathname || ''));
    return m ? m[1] : null;
  }
  function apiUrl(id, what) { return '/api/outside/live/' + encodeURIComponent(id) + '/' + what; }

  // One frame message is a base64 JPEG; anything else is dropped.
  function frameSrc(data) {
    return typeof data === 'string' && /^[A-Za-z0-9+/]+={0,2}$/.test(data) ? 'data:image/jpeg;base64,' + data : null;
  }

  // A tap on the picture as x, y from 0 to 1 of the page on the Mac; null outside the picture.
  function tapPoint(clientX, clientY, rect) {
    if (!rect || !(rect.width > 0) || !(rect.height > 0)) return null;
    var x = (clientX - rect.left) / rect.width, y = (clientY - rect.top) / rect.height;
    if (!(x >= 0 && x <= 1 && y >= 0 && y <= 1)) return null;
    return { x: Math.round(x * 10000) / 10000, y: Math.round(y * 10000) / 10000 };
  }

  // A finger moved by dy screen px over a picture shown shownHeight px tall of a frameHeight px page:
  // the page scrolls the other way, in its own px. 0 for a move too small to be a swipe.
  function swipeScroll(dy, shownHeight, frameHeight) {
    if (!(Math.abs(dy) >= MIN_SWIPE)) return 0;
    var scale = shownHeight > 0 && frameHeight > 0 ? frameHeight / shownHeight : 1;
    return Math.max(-MAX_SCROLL, Math.min(MAX_SCROLL, Math.round(-dy * scale)));
  }

  // The live view's refusal ({error} or plain text) as one short line.
  function reason(body, status) {
    var t = String(body || '').trim();
    try { var d = JSON.parse(t); t = String((d && (d.error || d.detail)) || ''); } catch (e) { /* plain text */ }
    t = t.replace(/\s+/g, ' ').slice(0, 160);
    return t ? 'Not taken: ' + t + '.' : 'Not taken (HTTP ' + status + ').';
  }

  var core = { TEXT: TEXT, handoffId: handoffId, apiUrl: apiUrl, frameSrc: frameSrc, tapPoint: tapPoint,
               swipeScroll: swipeScroll, reason: reason };
  if (typeof module !== 'undefined' && module.exports) module.exports = core;
  if (typeof document === 'undefined') return;

  // ── the viewer ─────────────────────────────────────────────────────────

  // Theme before first paint (this script is in the head): the same key and attribute as the shell's.
  (function () {
    var t = null;
    try { t = localStorage.getItem('codec-theme'); } catch (e) { /* storage blocked */ }
    if (t !== 'light' && t !== 'dark') {
      try { t = matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark'; } catch (e) { t = 'dark'; }
    }
    document.documentElement.setAttribute('data-theme', t);
  })();

  var S = { id: null, es: null, over: false, swipedAt: 0, touch: null };
  function $(id) { return document.getElementById(id); }
  function csrf(h) {
    var m = document.cookie.match(/(?:^|;\s*)codec_csrf=([^;]+)/);
    if (m) h['x-csrf-token'] = m[1];
    return h;
  }
  function say(text, err) {
    var s = $('olStatus');
    s.className = 'ol-status' + (err ? ' err' : '');
    s.textContent = text || '';
  }
  function end(text) {
    S.over = true;
    if (S.es) S.es.close();
    $('olLive').hidden = true;
    $('olEndedText').textContent = text;
    $('olEnded').hidden = false;
  }
  // Resolves true when the live view took it.
  function post(what, body) {
    if (S.over) return Promise.resolve(false);
    return fetch(apiUrl(S.id, what), { method: 'POST', credentials: 'same-origin', headers: csrf({ 'Content-Type': 'application/json' }),
                                       body: JSON.stringify(body || {}) }).then(function (r) {
      if (r.status === 410) { end(TEXT.gone); return false; }
      if (!r.ok) return r.text().then(function (t) { say(reason(t, r.status), true); return false; });
      say('');
      return true;
    }, function () { say('No connection to CODEC. Try again.', true); return false; });
  }

  function start() {
    S.id = handoffId(location.pathname);
    if (!S.id) { end(TEXT.bad); return; }
    var img = $('olImg');
    S.es = new EventSource(apiUrl(S.id, 'frames'));
    S.es.onmessage = function (e) {
      var src = frameSrc(e.data);
      if (!src) return;
      img.src = src;
      $('olWait').hidden = true;
    };
    S.es.onerror = function () {
      if (S.over) return;
      // A refused stream (410 over, 403 signed out) closes for good; a dropped one reconnects by itself.
      if (S.es.readyState === 2) end(TEXT.gone);
      else say('The picture stopped. Trying again...');
    };
    S.es.onopen = function () { say(''); };

    img.addEventListener('click', function (e) {
      if (Date.now() - S.swipedAt < 400) return;
      var p = tapPoint(e.clientX, e.clientY, img.getBoundingClientRect());
      if (p) post('tap', p);
    });
    img.addEventListener('touchstart', function (e) {
      S.touch = e.touches.length === 1 ? e.touches[0].clientY : null;
    }, { passive: true });
    img.addEventListener('touchend', function (e) {
      if (S.touch === null || !e.changedTouches.length) return;
      var dy = swipeScroll(e.changedTouches[0].clientY - S.touch, img.clientHeight, img.naturalHeight);
      S.touch = null;
      if (!dy) return;
      S.swipedAt = Date.now();
      post('scroll', { dy: dy });
    });

    $('olTypeForm').addEventListener('submit', function (e) {
      e.preventDefault();
      var t = $('olText'), text = t.value.slice(0, 500);
      if (!text) { t.focus(); return; }
      post('type', { text: text }).then(function (ok) { if (ok) t.value = ''; });
    });
    document.querySelectorAll('[data-key]').forEach(function (b) {
      b.addEventListener('click', function () { post('key', { key: b.getAttribute('data-key') }); });
    });
    document.querySelectorAll('[data-scroll]').forEach(function (b) {
      b.addEventListener('click', function () { post('scroll', { dy: +b.getAttribute('data-scroll') }); });
    });
    $('olDone').addEventListener('click', function () { post('done').then(function (ok) { if (ok) end(TEXT.done); }); });
    $('olQuit').addEventListener('click', function () { post('abandon').then(function (ok) { if (ok) end(TEXT.abandon); }); });
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
  else start();
})(this);
