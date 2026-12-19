/* CODEC Auto mode page (docs/AUTO-MODE-DESIGN.md).

   One chat box. Each message goes to POST /api/auto/route, which only decides
   (answer, skill, crew or Project). This script then runs the decision through
   the existing endpoints:
     answer   POST /api/chat, streamed, tools off (the router already decided no tool)
     skill    POST /api/chat with `skill` (the '@' pick path), after a Run card unless the
              skill only reads; destructive skills get the existing strict question,
              shown here inline from the shell's Inbox poller
     crew     POST /api/agents/run after a Run card, then its status every 3 s
     project  POST /api/agents after a Start card, then the plan with Approve / Reject
   Model and skill text is drawn with textContent or codecMarkdown (DOMPurify), never
   raw HTML. The conversation lives in sessionStorage only. */
(function () {
  'use strict';

  // ── Pure helpers (tests/test_auto_page.py runs this block under Node) ──────
  // logic: begin
  var LOGIC = {
    // Split an SSE buffer into complete `data:` payloads and the unfinished rest.
    sseFrames: function (buf) {
      var parts = String(buf || '').split('\n\n'), rest = parts.pop(), frames = [];
      parts.forEach(function (p) {
        p.split('\n').forEach(function (line) {
          if (line.indexOf('data: ') === 0) frames.push(line.slice(6));
        });
      });
      return { frames: frames, rest: rest };
    },
    // The approval card for a decision, or null when it runs without one.
    card: function (d) {
      if (!d) return null;
      if (d.kind === 'skill' && d.approval === 'confirm') {
        return { title: 'Run ' + d.name + '?', body: d.task, ok: 'Run', cancel: 'Cancel' };
      }
      if (d.kind === 'crew') {
        return { title: 'Run crew ' + d.name + '?', body: d.task, ok: 'Run', cancel: 'Cancel' };
      }
      if (d.kind === 'project') {
        return { title: 'Start a Project: ' + (d.title || 'new project') + '?', body: d.task, ok: 'Start', cancel: 'Cancel' };
      }
      return null;   // answer, read-only skill, strict skill (the consent gate asks itself)
    },
    // The line under a reply naming what answered.
    via: function (d) {
      if (!d || d.kind === 'answer') return 'Answered by CODEC';
      if (d.kind === 'skill') return 'via ' + d.name;
      if (d.kind === 'crew') return 'via crew ' + d.name;
      return 'via Project';
    },
    // The last turns sent along with a message: user and assistant text only, capped.
    history: function (log, turns) {
      return (log || []).filter(function (m) {
        return (m.role === 'user' || m.role === 'assistant') && typeof m.content === 'string' && m.content;
      }).slice(-(turns || 6)).map(function (m) { return { role: m.role, content: m.content.slice(0, 1000) }; });
    },
    // A plan's permission manifest as short lines ("network_domains: a, b").
    permLines: function (pm) {
      var out = [];
      Object.keys(pm || {}).sort().forEach(function (k) {
        var v = pm[k];
        if (Array.isArray(v) && v.length) out.push(k.replace(/_/g, ' ') + ': ' + v.slice(0, 12).join(', '));
        else if (v === true) out.push(k.replace(/_/g, ' '));
      });
      return out;
    }
  };
  // logic: end

  window.CodecAuto = { logic: LOGIC };
  var logEl = document.getElementById('autoLog');
  if (!logEl) return;   // loaded for its helpers only

  var STORE = 'codec-auto-log', WEB = 'codec-auto-web', MAX_KEEP = 40;
  var input = document.getElementById('autoInput'), sendBtn = document.getElementById('autoSend');
  var webBtn = document.getElementById('autoWeb'), micBtn = document.getElementById('autoMic');
  var busy = false, log = [];

  var ssGet = _ssGet, ssSet = _ssSet, lsGet = _lsGet, lsSet = _lsSet;  // the page's storage shim
  function toast(m) { if (window.CodecShell && CodecShell.toast) CodecShell.toast(m); }
  function webOn() { return lsGet(WEB) === '1'; }
  function csrf(h) {
    var m = document.cookie.match(/(?:^|;\s*)codec_csrf=([^;]+)/);
    if (m) h['x-csrf-token'] = m[1];
    return h;
  }
  function authCheck(r) {
    if (r.status === 401) { window.location.href = '/auth?redirect=' + encodeURIComponent('/auto'); throw new Error('Signed out'); }
    return r;
  }
  function post(url, body) {
    return fetch(url, { method: 'POST', headers: csrf({ 'Content-Type': 'application/json' }), body: JSON.stringify(body || {}) })
      .then(authCheck).then(function (r) {
        return r.json().catch(function () { return {}; }).then(function (d) {
          if (!r.ok) throw new Error((d && (d.error || d.detail)) || ('HTTP ' + r.status));
          return d;
        });
      });
  }
  function getJSON(url) {
    return fetch(url).then(authCheck).then(function (r) {
      return r.json().then(function (d) { if (!r.ok) throw new Error(d.error || d.detail || ('HTTP ' + r.status)); return d; });
    });
  }
  function save() {
    log = log.slice(-MAX_KEEP);
    ssSet(STORE, JSON.stringify(log));
  }

  // ── Drawing ──────────────────────────────────────────────────────────────
  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }
  function scrollEnd() { logEl.scrollTop = logEl.scrollHeight; }
  function bubble(role, text, via) {
    var wrap = el('div', 'au-msg au-' + role), body = el('div', 'au-body');
    if (role === 'assistant' && window.codecMarkdown) codecMarkdown.render(body, text || '');
    else body.textContent = text || '';
    wrap.appendChild(body);
    if (via) wrap.appendChild(el('div', 'au-via', via));
    logEl.appendChild(wrap);
    scrollEnd();
    return { wrap: wrap, body: body };
  }
  function note(text, cls) {
    var n = el('div', 'au-note' + (cls ? ' ' + cls : ''), text);
    logEl.appendChild(n);
    scrollEnd();
    return n;
  }
  function drawLog() {
    logEl.textContent = '';
    log.forEach(function (m) { bubble(m.role, m.content, m.via); });
    document.getElementById('autoEmpty').hidden = log.length > 0;
  }
  function remember(role, content, via) {
    log.push({ role: role, content: String(content || '').slice(0, 20000), via: via || '' });
    save();
    document.getElementById('autoEmpty').hidden = true;
  }
  // A card with two buttons; resolves true on the first, false on the second.
  function askCard(c) {
    return new Promise(function (resolve) {
      var card = el('article', 'cs-ib au-card');
      card.appendChild(el('div', 'cs-ib-title', c.title));
      if (c.body) card.appendChild(el('p', 'cs-ib-text', c.body));
      var acts = el('div', 'cs-ib-acts'), ok = el('button', 'cs-dbtn cs-dbtn-primary', c.ok), no = el('button', 'cs-dbtn', c.cancel);
      ok.type = no.type = 'button';
      acts.appendChild(ok);
      acts.appendChild(no);
      card.appendChild(acts);
      function done(v) {
        ok.disabled = no.disabled = true;
        card.classList.add('au-card-done');
        acts.replaceWith(el('p', 'au-card-state', v ? 'Approved' : 'Cancelled'));
        resolve(v);
      }
      ok.addEventListener('click', function () { done(true); });
      no.addEventListener('click', function () { done(false); });
      logEl.appendChild(card);
      scrollEnd();
      ok.focus();
    });
  }

  // ── Strict questions inline: the consent gate's question, from the shell's Inbox poller ──
  var Q = { since: 0, shown: {}, timer: null };
  function watchQuestions(on) {
    clearInterval(Q.timer);
    if (!on) return;
    Q.since = Date.now() / 1000 - 5;
    Q.timer = setInterval(function () { if (window.CodecShell) CodecShell.pollInbox(); }, 2000);
  }
  if (window.CodecShell && CodecShell.inbox) {
    CodecShell.inbox.onChange(function (items) {
      if (!Q.timer) return;
      (items || []).forEach(function (it) {
        if (it.kind !== 'question' || Q.shown[it.question_id] || !(it.at >= Q.since)) return;
        Q.shown[it.question_id] = true;
        logEl.appendChild(CodecShell.questionCard(it));
        scrollEnd();
      });
    });
  }

  // ── Running a decision ───────────────────────────────────────────────────
  function streamAnswer(history) {
    var b = bubble('assistant', ''), text = '', md = window.codecMarkdown ? codecMarkdown.stream(b.body) : null;
    b.body.textContent = '...';
    var web = webOn();
    return fetch('/api/chat', {
      method: 'POST', headers: csrf({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({ messages: history, stream: true, tools: false, web: web, force_search: web })
    }).then(authCheck).then(function (r) {
      if (!r.ok || !r.body) throw new Error('HTTP ' + r.status);
      var reader = r.body.getReader(), dec = new TextDecoder(), buf = '';
      function pump() {
        return reader.read().then(function (res) {
          if (res.done) return;
          var out = LOGIC.sseFrames(buf + dec.decode(res.value, { stream: true }));
          buf = out.rest;
          out.frames.forEach(function (f) {
            if (f === '[DONE]') return;
            try { var d = JSON.parse(f); } catch (e) { return; }
            if (typeof d.token === 'string') {
              text += d.token;
              if (md) md.update(text); else b.body.textContent = text;
              scrollEnd();
            }
          });
          return pump();
        });
      }
      return pump();
    }).then(function () {
      if (window.codecMarkdown) codecMarkdown.render(b.body, text || '(no answer)');
      else b.body.textContent = text || '(no answer)';
      b.wrap.appendChild(el('div', 'au-via', LOGIC.via({ kind: 'answer' })));
      remember('assistant', text, LOGIC.via({ kind: 'answer' }));
    }, function (err) {
      b.body.textContent = 'No answer: ' + err.message;
      b.wrap.classList.add('au-err');
    });
  }

  function runSkill(d) {
    var working = note('Running ' + d.name + '...', 'au-working');
    if (d.approval === 'strict') watchQuestions(true);
    var web = webOn();
    return post('/api/chat', { messages: [{ role: 'user', content: d.task }], skill: d.name, stream: false,
                               web: web, force_search: web })
      .then(function (r) {
        var text = (r && r.response) || '(nothing came back)';
        bubble('assistant', text, LOGIC.via(d));
        remember('assistant', text, LOGIC.via(d));
      }, function (err) { note(d.name + ' failed: ' + err.message, 'au-err'); })
      .then(function () { working.remove(); watchQuestions(false); });
  }

  function runCrew(d) {
    var args = { crew: d.name };
    Object.keys(d.args || {}).forEach(function (k) { args[k] = d.args[k]; });
    var line = note('Crew ' + d.name + ' starting...', 'au-working');
    return post('/api/agents/run', args).then(function (r) {
      return new Promise(function (resolve) {
        var t = setInterval(function () {
          getJSON('/api/agents/status/' + encodeURIComponent(r.job_id)).then(function (j) {
            var p = j.progress || [], last = p[p.length - 1];
            if (last && last.message) line.textContent = 'Crew ' + d.name + ': ' + String(last.message).slice(0, 160);
            if (j.status === 'running') return;
            clearInterval(t);
            line.remove();
            var text = j.status === 'complete' ? String(j.result || '(no result)') : ('Crew ended: ' + (j.error || j.status));
            bubble('assistant', text, LOGIC.via(d));
            remember('assistant', text, LOGIC.via(d));
            resolve();
          }, function () { /* weak network: try again on the next tick */ });
        }, 3000);
      });
    }, function (err) { line.remove(); note('Crew did not start: ' + err.message, 'au-err'); });
  }

  function planCard(agentId, plan) {
    var card = el('article', 'cs-ib au-card');
    card.appendChild(el('div', 'cs-ib-title', 'Plan ready'));
    (plan.goals || []).slice(0, 6).forEach(function (g) { card.appendChild(el('p', 'cs-ib-text', 'Goal: ' + g)); });
    var ol = el('ol', 'au-steps');
    (plan.checkpoints || []).slice(0, 12).forEach(function (c) { ol.appendChild(el('li', '', c.title || c.id)); });
    card.appendChild(ol);
    LOGIC.permLines(plan.permission_manifest).forEach(function (l) { card.appendChild(el('p', 'au-perm', l)); });
    var acts = el('div', 'cs-ib-acts'), ok = el('button', 'cs-dbtn cs-dbtn-primary', 'Approve'), no = el('button', 'cs-dbtn', 'Reject');
    ok.type = no.type = 'button';
    acts.appendChild(ok);
    acts.appendChild(no);
    card.appendChild(acts);
    function act(path, label) {
      ok.disabled = no.disabled = true;
      post('/api/agents/' + encodeURIComponent(agentId) + '/' + path, path === 'reject' ? { reason: 'Rejected in Auto mode' } : {})
        .then(function () {
          acts.replaceWith(el('p', 'au-card-state', label));
          if (path === 'approve') {
            var a = el('a', 'au-link', 'Follow it in Tasks');
            a.href = '/tasks';
            card.appendChild(a);
          }
        }, function (err) { ok.disabled = no.disabled = false; toast('Could not answer: ' + err.message); });
    }
    ok.addEventListener('click', function () { act('approve', 'Approved: the Project starts.'); });
    no.addEventListener('click', function () { act('reject', 'Rejected.'); });
    logEl.appendChild(card);
    scrollEnd();
  }

  function runProject(d) {
    var line = note('Drafting the plan...', 'au-working');
    watchQuestions(true);   // drafting may ask a clarifying question
    return post('/api/agents', { title: d.title || 'Project', description: d.task }).then(function (r) {
      return new Promise(function (resolve) {
        var t = setInterval(function () {
          getJSON('/api/agents/' + encodeURIComponent(r.agent_id)).then(function (a) {
            var st = (a.manifest || {}).status;
            if (st === 'draft_pending') return;
            clearInterval(t);
            line.remove();
            if (st === 'awaiting_approval' && a.plan) planCard(r.agent_id, a.plan);
            else note('The plan was not drafted (' + (st || 'unknown') + '). See Tasks.', 'au-err');
            remember('assistant', 'Project: ' + (d.title || ''), LOGIC.via(d));
            resolve();
          }, function () { /* try again on the next tick */ });
        }, 3000);
      });
    }, function (err) { line.remove(); note('Project not started: ' + err.message, 'au-err'); })
      .then(function () { watchQuestions(false); });
  }

  function runDecision(d, history) {
    if (d.kind === 'answer') return streamAnswer(history);
    var c = LOGIC.card(d);
    var go = c ? askCard(c) : Promise.resolve(true);
    return go.then(function (ok) {
      if (!ok) { remember('assistant', 'Cancelled: ' + LOGIC.via(d), ''); return; }
      if (d.kind === 'skill') return runSkill(d);
      if (d.kind === 'crew') return runCrew(d);
      if (d.kind === 'project') return runProject(d);
    });
  }

  // ── Sending ──────────────────────────────────────────────────────────────
  function routeOnce(body) {
    return post('/api/auto/route', body);
  }
  function route(body) {
    // Weak hotel Wi-Fi: one more try after 2 s when the request never reached the Mac.
    return routeOnce(body).catch(function (err) {
      if (!(err instanceof TypeError)) throw err;
      return new Promise(function (r) { setTimeout(r, 2000); }).then(function () { return routeOnce(body); });
    });
  }
  function setBusy(b) {
    busy = b;
    sendBtn.disabled = b;
    input.setAttribute('aria-busy', String(b));
  }
  function send() {
    var text = input.value.trim();
    if (!text || busy) return;
    setBusy(true);
    var history = LOGIC.history(log, 6);
    var u = bubble('user', text);
    input.value = '';
    autosize();
    var thinking = note('Choosing how to do this...', 'au-working');
    route({ text: text, history: history, web: webOn() }).then(function (d) {
      thinking.remove();
      remember('user', text);
      if (d.kind !== 'answer') note(d.source === 'trigger' ? 'Picked ' + LOGIC.via(d).replace('via ', '') : 'CODEC picked ' + LOGIC.via(d).replace('via ', ''), 'au-pick');
      return runDecision(d, history.concat([{ role: 'user', content: text }]));
    }, function (err) {
      thinking.remove();
      u.wrap.remove();
      input.value = text;
      autosize();
      note('Not sent: ' + err.message + '. Try again.', 'au-err');
    }).then(function () { setBusy(false); input.focus(); });
  }
  function autosize() {
    input.style.height = 'auto';
    input.style.height = Math.min(input.scrollHeight, 160) + 'px';
  }
  function syncWeb() {
    webBtn.setAttribute('aria-pressed', String(webOn()));
    webBtn.title = webOn() ? 'Web search on: the question may leave this Mac' : 'Web search off';
  }

  window.autoNewChat = function () {
    log = [];
    save();
    drawLog();
    input.focus();
  };

  sendBtn.addEventListener('click', send);
  input.addEventListener('keydown', function (e) {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && window.innerWidth >= 768) { e.preventDefault(); send(); }
  });
  input.addEventListener('input', autosize);
  webBtn.addEventListener('click', function () { lsSet(WEB, webOn() ? '0' : '1'); syncWeb(); });
  if (micBtn) {
    micBtn.addEventListener('click', function () {
      if (window.CodecShell && CodecShell.dictation) CodecShell.dictation.toggle(micBtn, input, {});
    });
  }
  document.getElementById('autoMenu').addEventListener('click', function () {
    if (window.CodecShell) CodecShell.setMode('menu');
  });
  document.querySelectorAll('[data-starter]').forEach(function (b) {
    b.addEventListener('click', function () { input.value = b.getAttribute('data-starter'); autosize(); send(); });
  });

  try { log = JSON.parse(ssGet(STORE) || '[]'); } catch (e) { log = []; }
  if (!Array.isArray(log)) log = [];
  drawLog();
  syncWeb();
  try { if (lsGet('codec-mode') !== 'auto') lsSet('codec-mode', 'auto'); } catch (e) { /* this view only */ }
  if (window.CodecShell && CodecShell.setMode) { /* the shell's Mode row follows the stored mode */ }
})();
