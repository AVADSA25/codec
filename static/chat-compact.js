/* A long chat goes on from a handover, and the ring that shows how full it is
 * (docs/CHAT-CONTEXT-WINDOW-DESIGN.md). Loaded by codec_chat.html before its own script and
 * tested with Node (tests/test_chat_compact_page.py).
 *
 * The handover is one row of the chat: role 'user', source 'handover'. It is written by
 * POST /api/chat/compact and added at the END, so nothing before it moves or is lost: the page
 * keeps showing everything, only what is sent to the model changes (toSend). */
(function (root, make) {
  if (typeof module === 'object' && module.exports) module.exports = make(root);
  else root.ChatCompact = make(root);
})(typeof self !== 'undefined' ? self : this, function (root) {
  'use strict';
  // The same numbers as codec_chat_compact.py (a test pins them equal).
  var KEEP_TURNS = 3, KEEP_SHARE = 0.3, CHARS = 3.5, TRIES = 3;

  function isHandover(m) { return !!m && m.source === 'handover'; }
  function lastHandover(hist) {
    for (var i = hist.length - 1; i >= 0; i--) if (isHandover(hist[i])) return i;
    return -1;
  }
  function chars(rows) { return rows.reduce(function (n, m) { return n + String(m.content || '').length; }, 0); }
  function plain(m) { return { role: m.role, content: m.content }; }
  /* What goes to the model: the newest handover, the last turns before it word for word (up to
   * three, together under 30 % of the window, the last one always), then all that came after. */
  function toSend(hist, windowTokens) {
    var h = lastHandover(hist);
    if (h < 0) return hist.map(plain);
    var room = (windowTokens || 12000) * CHARS * KEEP_SHARE, start = h, turns = 0;
    for (var i = h - 1; i >= 0 && turns < KEEP_TURNS && !isHandover(hist[i]); i--) {
      if (hist[i].role !== 'user') continue;
      if (turns && chars(hist.slice(i, h)) > room) break;
      start = i; turns++;
    }
    return [hist[h]].concat(hist.slice(start, h), hist.slice(h + 1)).map(plain);
  }
  function questions(rows) { return rows.filter(function (m) { return m.role === 'user' && !isHandover(m); }).length; }
  /* By itself: the server says it is time, fewer than three failures for this chat and window,
   * and at least two questions since the last handover. */
  function mayTry(hist, ctx, fails) {
    return !!(ctx && ctx.due) && (fails || 0) < TRIES && questions(hist.slice(lastHandover(hist) + 1)) >= 2;
  }
  /* A handover lands only on the chat it was written from, plus at most one newer question. */
  function stillFits(covered, hist) {
    return covered.length <= hist.length && covered.every(function (m, i) { return m === hist[i]; }) &&
      questions(hist.slice(covered.length)) <= 1;
  }
  function k(n) { return n >= 1e6 ? String(Math.round(n / 1e5) / 10) + 'M' : n >= 1000 ? Math.round(n / 1000) + 'K' : String(Math.round(n)); }
  function meter(ctx) { return ctx.window ? k(ctx.used) + ' of ' + k(ctx.window) : k(ctx.used); }
  /* A stored handover is a fixed first paragraph for the model, then the text the owner reads. */
  function split(content) {
    var at = String(content || '').indexOf('\n\n');
    return at < 0 ? ['', String(content || '')] : [content.slice(0, at + 2), content.slice(at + 2)];
  }
  function choiceLabel(c, cloud) {
    return k(c.tokens) + (cloud ? (c.usd != null ? ' (up to $' + (c.usd < 0.01 ? c.usd.toFixed(3) : c.usd.toFixed(2)) + ' a message)' : '')
      : ' (first read ' + (c.first_read_s < 90 ? c.first_read_s + ' s' : Math.round(c.first_read_s / 60) + ' min') + ')');
  }

  // ── The page ──────────────────────────────────────────────────────────────
  // chatHist, isProcessing, sessionId and temporaryChat are the page's own variables.
  var ctx = null, info = null, busy = false, fails = {}, carry = null;
  function $(id) { return root.document.getElementById(id); }
  function el(tag, cls, text) {
    var e = root.document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }
  function button(text, run) {
    var b = el('button', 'cl-btn', text);
    b.type = 'button';
    b.addEventListener('click', run);
    return b;
  }
  function windowTokens() { return (ctx && ctx.window) || (info && info.window) || 0; }
  function send(hist) { return toSend(hist, windowTokens()); }
  function draw() {
    var r = $('ctxRing');
    if (!r) return;
    r.hidden = !ctx;
    if (!ctx) return;
    var share = ctx.window ? Math.min(1, ctx.used / ctx.window) : 0;
    r.querySelector('.ctx-fill').setAttribute('stroke-dasharray', (share * 100).toFixed(1) + ' 100');
    r.querySelector('.ctx-txt').textContent = meter(ctx);
    r.classList.toggle('busy', busy);
    r.classList.toggle('full', share >= 0.8);
    r.title = busy ? 'Writing the handover' : 'How much of this chat the model gets: ' + meter(ctx) + ' tokens';
    r.setAttribute('aria-label', r.title);
  }
  function context(c) {   // the stream's `context` frame, just before a reply ends
    ctx = c;
    draw();
    if (c.due) idle(function () { compact(true); });
  }
  function reset() { ctx = null; carry = null; draw(); }
  function idle(then) {
    if (!root.isProcessing) { then(); return; }
    root.setTimeout(function () { idle(then); }, 200);
  }
  var WHY = { voice: 'A voice call is on. Compact after the call', short: 'Nothing to compact yet' };
  function compact(auto) {
    if (busy || root.isProcessing) {
      if (!auto) root.showToast(busy ? 'Already writing the handover' : 'Wait for the reply to finish');
      return Promise.resolve(false);
    }
    var sid = root.sessionId, temp = root.temporaryChat, covered = root.chatHist.slice(), key = sid + ':' + windowTokens();
    if (auto && !mayTry(covered, ctx, fails[key])) return Promise.resolve(false);
    if (!auto && questions(covered.slice(lastHandover(covered) + 1)) < 1) { root.showToast(WHY.short); return Promise.resolve(false); }
    busy = true; draw();
    if (!auto) root.showToast('Writing the handover');
    return root.fetch('/api/chat/compact', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ messages: root._withSystem(root.chatHist), auto: !!auto })
    }).then(function (r) { return r.json(); }).catch(function () { return {}; }).then(function (d) {
      return new Promise(function (done) {
        idle(function () {
          busy = false;
          var same = sid === root.sessionId && temp === root.temporaryChat;
          if (d.ok && same && stillFits(covered, root.chatHist)) { land(d); done(true); return; }
          if (!d.ok && !WHY[d.reason]) fails[key] = (fails[key] || 0) + 1;
          draw();
          if (!auto && same) root.showToast(d.ok ? 'The chat changed meanwhile. Try again' : WHY[d.reason] || 'The handover did not work. The chat is unchanged');
          done(false);
        });
      });
    });
  }
  function land(d) {
    var row = { role: 'user', content: d.content, source: 'handover' };
    root.chatHist.push(row);
    line(row);
    root.saveMessages([row]);
    var w = d.window || windowTokens();
    ctx = { used: Math.round(chars(toSend(root.chatHist, w)) / CHARS), window: w, due: false };
    draw();
    root.scrollBottom();
  }
  /* "Compacted at 14:32", with the handover under it. */
  function line(row, ts, carried) {
    var at = ts ? new Date(String(ts).replace(/(\.\d{3})\d+/, '$1')) : new Date(), box = el('div', 'compact-line');
    var time = isNaN(at) ? '' : at.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    if (time && at.toDateString() !== new Date().toDateString()) time = at.toLocaleDateString([], { month: 'short', day: 'numeric' }) + ', ' + time;
    var head = el('div', 'voice-divider', carried ? 'Continues from a handover' : time ? 'Compacted at ' + time : 'Compacted');
    head.setAttribute('role', 'separator');
    var det = el('details'), text = el('div', 'cl-text', split(row.content)[1]), acts = el('div', 'cl-acts');
    var edit = button('Edit', function () { editor(row, text, acts); });
    acts.appendChild(button('Copy', function (e) { root.copyMsgText(split(row.content)[1], e.currentTarget); }));
    acts.appendChild(edit);
    acts.appendChild(button('Start a new chat from this handover', function () { startFrom(row); }));
    det.appendChild(el('summary', '', 'Handover: what the model keeps of everything above'));
    det.appendChild(text);
    det.appendChild(acts);
    // Only the newest handover is sent to the model, so only that one can be edited.
    det.addEventListener('toggle', function () { edit.hidden = root.chatHist[lastHandover(root.chatHist)] !== row; });
    box.appendChild(head);
    box.appendChild(det);
    var es = $('emptyState');
    if (es) es.remove();
    $('messages').appendChild(box);
    return box;
  }
  function editor(row, text, acts) {
    var ta = el('textarea', 'cl-edit'), bar = el('div', 'cl-acts'), parts = split(row.content);
    ta.value = parts[1];
    ta.setAttribute('aria-label', 'Handover');
    function close() { ta.remove(); bar.remove(); text.hidden = acts.hidden = false; }
    var save = button('Save', function () {
      var body = ta.value.trim();
      if (!body) { root.showToast('The handover cannot be empty'); return; }
      var content = parts[0] + body, sid = root.sessionId, onServer = !root.temporaryChat && carry !== row;
      save.disabled = true;
      (onServer ? root.fetch('/api/qchat/session/' + encodeURIComponent(sid) + '/handover', {
        method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ content: content })
      }).then(function (r) { if (!r.ok) throw new Error(r.status); }) : Promise.resolve()).then(function () {
        if (sid === root.sessionId) root._savedRows.forEach(function (m) { if (isHandover(m) && m.content === row.content) m.content = content; });
        row.content = content;
        text.textContent = body;
        close();
      }).catch(function () { save.disabled = false; root.showToast('Could not save the handover'); });
    });
    bar.appendChild(save);
    bar.appendChild(button('Cancel', close));
    text.hidden = acts.hidden = true;
    text.parentNode.appendChild(ta);
    text.parentNode.appendChild(bar);
    ta.focus();
  }
  /* The new chat is saved with its first message, so it gets that message as its title. */
  function startFrom(row) {
    if (root.isProcessing) { root.showToast('Wait for the reply to finish'); return; }
    var copy = { role: 'user', content: row.content, source: 'handover' };
    root.startNewSession();
    carry = copy;
    root.chatHist.push(copy);
    line(copy, null, true);
    root._syncSendState();
    $('chatInput').focus();
  }
  function takeCarry(rows) {   // saveMessages: the handover goes in front of the first saved rows
    if (!carry) return rows;
    var out = [carry].concat(rows);
    carry = null;
    return out;
  }
  function restore(row, ts, i) { root.chatHist.push({ role: 'user', content: row.content || '', source: 'handover' }); return line(root.chatHist[root.chatHist.length - 1], ts, i === 0); }

  // ── How much of a chat this model gets: a group in the model menu ─────────
  function loadWindow() {
    return root.fetch('/api/chat/context').then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); }).then(function (d) {
      info = d;
      if (ctx) { ctx.window = d.window; draw(); }
      var sel = $('modelSelect'), old = sel && sel.querySelector('optgroup[data-window]');
      if (old) old.remove();
      if (!sel || !d.model || !(d.choices || []).length) return;
      var g = el('optgroup');
      g.label = 'How much of a chat it gets';
      g.dataset.window = '1';
      function add(value, text, on) { var o = el('option', '', text + (on ? ', in use' : '')); o.value = 'window:' + value; g.appendChild(o); }
      var own = typeof d.choice === 'number';
      add('auto', 'Auto, ' + k(d.auto), !own);
      d.choices.forEach(function (c) { add(c.tokens, choiceLabel(c, d.cloud), own && c.tokens === d.window); });
      sel.appendChild(g);
    }).catch(function () {});
  }
  /* switchModel() hands over a picked 'window:…' entry. True when it was one. */
  function pick(value) {
    var m = /^window:(auto|\d+)$/.exec(value || '');
    if (!m) return false;
    var model = info && info.model, set = {};
    if (!model) return true;
    set[model] = m[1] === 'auto' ? 'auto' : +m[1];
    root.fetch('/api/config', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ chat_context: set }) })
      .then(function (r) { if (!r.ok) throw new Error(r.status); return loadWindow(); })
      .then(function () { root.showToast('This model now gets up to ' + k(info.window) + ' tokens of a chat'); })
      .catch(function () { root.showToast('Could not save that'); });
    return true;
  }
  function tap(btn) {
    if (!ctx) return;
    var items = [{ label: meter(ctx) + ' tokens of this chat', run: function () {} }];
    if (info && info.compact && info.compact.enabled) items.push({ label: 'Compacts by itself at ' + info.compact.at_percent + '%', run: function () {} });
    items.push({ label: 'Compact now', run: function () { compact(false); } });
    root.CodecShell.actions(btn, items);
  }

  return {
    toSend: toSend, mayTry: mayTry, stillFits: stillFits, split: split, meter: meter, choiceLabel: choiceLabel, isHandover: isHandover,
    k: k, KEEP_TURNS: KEEP_TURNS, KEEP_SHARE: KEEP_SHARE,
    send: send, context: context, reset: reset, compact: compact, line: line, restore: restore, takeCarry: takeCarry,
    loadWindow: loadWindow, pick: pick, tap: tap
  };
});
