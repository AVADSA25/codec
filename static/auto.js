/* CODEC Auto mode page (docs/AUTO-MODE-DESIGN.md, docs/AUTO-EVERYTHING-DESIGN.md).

   One chat box. Each message goes to POST /api/auto/route, which only decides
   (answer, skill, crew, Project, image, Vibe or the page a function is on). This
   script then runs the decision through the existing endpoints:
     answer   POST /api/chat, streamed, tools off (the router already decided no tool)
     skill    POST /api/chat with `skill` (the '@' pick path), after a Run card unless the
              skill only reads; destructive skills get the existing strict question,
              shown here inline from the shell's Inbox poller
     crew     POST /api/agents/run after a Run card, then its status every 3 s
     project  POST /api/agents after a Start card, then the plan with Approve / Reject
     image    POST /api/image/jobs after a Create card, then the job every 2 s, with Cancel
     vibe     POST /api/vibe/projects and its agent/run after a Build card, then its events
     page     nothing runs: a link to the page that has the function
   Attached files: the router gets their names only. Their text (or a photo's description)
   joins an answer, a crew, a Project or a Vibe project; an image gets the photo itself.
   Model and skill text is drawn with textContent or codecMarkdown (DOMPurify), never
   raw HTML. The conversation lives in sessionStorage only, the files in this page's
   memory only (their names are kept, to say after a reload that they are gone). */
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
    // The approval card for a decision, or null when it runs without one. `names`: attached files. `model`: what a
    // Vibe build runs on, when it is not the local model.
    card: function (d, names, model) {
      if (!d) return null;
      var withFiles = names && names.length ? '\n\nWith: ' + names.join(', ') : '';
      if (d.kind === 'image') {
        return { title: 'Create this image?', body: d.task + withFiles + '\n\nAbout 2 minutes. Chat waits meanwhile.',
                 ok: 'Create', cancel: 'Cancel' };
      }
      if (d.kind === 'vibe') {
        return { title: 'Build this in Vibe?', body: d.title + '\n\n' + d.task + withFiles +
                 '\n\nA new project on this Mac, with ' + (model || 'the local model') + '. It can take several minutes.', ok: 'Build', cancel: 'Cancel' };
      }
      if (d.kind === 'skill' && d.approval === 'confirm') {
        return { title: 'Run ' + d.name + '?', body: d.task, ok: 'Run', cancel: 'Cancel' };
      }
      if (d.kind === 'crew') {
        return { title: 'Run crew ' + d.name + '?', body: d.task + withFiles, ok: 'Run', cancel: 'Cancel' };
      }
      if (d.kind === 'project') {
        return { title: 'Start a Project: ' + (d.title || 'new project') + '?', body: d.task + withFiles, ok: 'Start', cancel: 'Cancel' };
      }
      return null;   // answer, read-only skill, strict skill (the consent gate asks itself)
    },
    // The line under a reply naming what answered.
    via: function (d) {
      if (!d || d.kind === 'answer') return 'Answered by CODEC';
      if (d.kind === 'skill') return 'via ' + d.name;
      if (d.kind === 'crew') return 'via crew ' + d.name;
      if (d.kind === 'image') return 'via Create image';
      if (d.kind === 'vibe') return 'via Vibe';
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
        if (Array.isArray(v) && v.length) out.push(k.replace(/_/g, ' ') + ': ' + v.join(', '));
        else if (v === true) out.push(k.replace(/_/g, ' '));
      });
      return out;
    },
    // Attached files as the chat's own blocks ([DOCUMENT: ...], routes/chat.py), at most 60,000 characters in all. A
    // marker inside a file is defused, so its text cannot end the block early.
    fileBlocks: function (files) {
      var each = Math.floor(60000 / Math.max(1, files.length));
      return files.map(function (f) {
        var t = String(f.text || '').replace(/\[(END )?(DOCUMENT|IMAGE)/g, '($1$2'), more = t.length - each;
        if (more > 0) t = t.slice(0, each) + '\n(cut here, ' + more + ' more characters)';
        var name = f.name.replace(/[\[\]\n]/g, ' ');
        return f.image ? '\n\n[IMAGE ANALYSIS of ' + name + ']\n' + t + '\n[END IMAGE]' : '\n\n[DOCUMENT: ' + name + ']\n' + t + '\n[END DOCUMENT]';
      }).join('');
    },
    // The chat's messages for one question: a new file goes with it, one asked about before goes in front, where the
    // chat's prompt budget takes only the parts that fit the question.
    chatMessages: function (history, text, files) {
      var old = files.filter(function (f) { return f.sent; }), fresh = files.filter(function (f) { return !f.sent; });
      return (old.length ? [{ role: 'user', content: LOGIC.fileBlocks(old).trim() }] : [])
        .concat(history, [{ role: 'user', content: text + (fresh.length ? LOGIC.fileBlocks(fresh) : '') }]);
    },
    // An attached file as a file of a new Vibe project: code and text keep their name, the rest is its text as .txt.
    vibeFile: function (f) {
      var name = f.name.replace(/[^\w. -]+/g, '_').replace(/^[. ]+/, '').slice(-80) || 'file';
      var plain = !f.image && /\.(html?|css|js|ts|json|md|txt|csv|tsv|py|xml|ya?ml|sql|svg|toml|ini)$/i.test(name);
      var t = String(f.text || '').replace(/^<<<USER_DOCUMENT[^\n]*>>>\n/, '').replace(/\n<<<END_DOCUMENT>>>$/, '');
      return { path: plain ? name : name + '.txt', content: t };
    },
    // One image job as {text, done, urls}: only this server's own result addresses are drawn.
    imageState: function (j) {
      if (!j) return { text: 'This image job was not found.', done: true, urls: [] };
      if (j.state === 'queued') return { text: j.note || 'Waiting for the image before it (' + (j.position || 1) + ' in line)...', urls: [] };
      if (j.state === 'running') {
        return { text: (j.note ? j.note + ' ' : '') + (j.stage === 'loading' ? 'Loading the image model on this Mac...'
          : 'Creating the image, step ' + (j.step || 0) + ' of ' + (j.steps || '?') + '...'), urls: [] };
      }
      if (j.state === 'done') {
        return { text: 'Created on this Mac in ' + Math.round(j.seconds || 0) + ' s.', done: true, urls: (j.results || []).filter(function (u) {
          return /^\/api\/image\/file\/[0-9a-f]{12}\/\d{2}\.png$/.test(u); }) };
      }
      return { text: j.state === 'cancelled' ? 'Cancelled.' : (j.error || 'The image could not be created.'), done: true, urls: [] };
    },
    // A Vibe run event as the progress line, or '' when it says nothing new.
    vibeLine: function (ev) {
      if (ev.type === 'tool') return 'step ' + ev.step + ', ' + String(ev.name || '').replace(/_/g, ' ') + (ev.arg ? ' ' + String(ev.arg).slice(0, 80) : '');
      if (ev.type === 'question') return 'waits for your answer in Vibe: ' + String(ev.text || '').slice(0, 300);
      if (ev.type === 'approval') return 'waits for your OK in Vibe to run: ' + String(ev.command || '').slice(0, 200);
      return '';
    },
    // A link kept with a message: this site's own pages only.
    ownLink: function (href) { return /^\/(?![\/\\])/.test(String(href || '')); }
  };
  // logic: end

  window.CodecAuto = { logic: LOGIC };
  var logEl = document.getElementById('autoLog');
  if (!logEl) return;   // loaded for its helpers only

  var STORE = 'codec-auto-log', WEB = 'codec-auto-web', NAMES = 'codec-auto-files', MAX_KEEP = 40;
  var MAX_FILES = 5, MAX_FILE_MB = 36;   // /api/upload takes 50 MB of base64, which is 37 MB of file
  var input = document.getElementById('autoInput'), sendBtn = document.getElementById('autoSend');
  var webBtn = document.getElementById('autoWeb'), micBtn = document.getElementById('autoMic');
  var fileIn = document.getElementById('autoFile'), chips = document.getElementById('autoFiles');
  var busy = false, log = [], files = [];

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
  // The local model leaves memory after a quiet spell: load it again while he types or walks to the call button.
  fetch('/api/chat/warm', { method: 'POST', headers: csrf({}) }).catch(function () {});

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
  // `extra`: {urls: image addresses, link: {href, label}}, kept in the log so a reload shows them again.
  function addExtra(wrap, extra) {
    ((extra && extra.urls) || []).forEach(function (u) {
      if (!LOGIC.ownLink(u)) return;
      var a = el('a', 'au-pic'), im = el('img');
      a.href = im.src = u;
      a.target = '_blank';
      a.rel = 'noopener';
      im.alt = 'Created image, opens in full size';
      im.addEventListener('load', scrollEnd);
      a.appendChild(im);
      wrap.appendChild(a);
    });
    var l = extra && extra.link;
    if (l && LOGIC.ownLink(l.href)) {
      var k = el('a', 'au-link', l.label);
      k.href = l.href;
      wrap.appendChild(k);
    }
  }
  function bubble(role, text, via, extra) {
    var wrap = el('div', 'au-msg au-' + role), body = el('div', 'au-body');
    if (role === 'assistant' && window.codecMarkdown) codecMarkdown.render(body, text || '');
    else body.textContent = text || '';
    wrap.appendChild(body);
    addExtra(wrap, extra);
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
    log.forEach(function (m) { bubble(m.role, m.content, m.via, m.extra); });
    document.getElementById('autoEmpty').hidden = log.length > 0;
  }
  function remember(role, content, via, extra) {
    log.push({ role: role, content: String(content || '').slice(0, 20000), via: via || '', extra: extra });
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

  // ── Attached files ───────────────────────────────────────────────────────
  function fileNames() { return files.map(function (f) { return f.name; }); }
  function drawFiles() {
    ssSet(NAMES, JSON.stringify(fileNames()));
    chips.textContent = '';
    chips.hidden = !files.length;
    files.forEach(function (f) {
      var c = el('span', 'au-chip' + (f.busy ? ' au-working' : '')), x = el('button', '', 'Remove');
      c.appendChild(el('span', 'au-chip-name', f.name));
      x.type = 'button';
      x.setAttribute('aria-label', 'Remove ' + f.name);
      x.addEventListener('click', function () { drop(f); });
      c.appendChild(x);
      chips.appendChild(c);
    });
  }
  function drop(f) { files = files.filter(function (g) { return g !== f; }); drawFiles(); }
  function dataUrl(file) {
    return new Promise(function (resolve, reject) {
      var rd = new FileReader();
      rd.onload = function () { resolve(String(rd.result)); };
      rd.onerror = function () { reject(new Error('it could not be opened')); };
      rd.readAsDataURL(file);
    });
  }
  // A photo as base64 JPEG, at most 1280 px a side: what the vision model and the image model take.
  function shrink(file) {
    return dataUrl(file).then(function (url) {
      return new Promise(function (resolve, reject) {
        var im = new Image();
        im.onload = function () {
          var k = Math.min(1, 1280 / Math.max(im.width, im.height)), cv = el('canvas');
          cv.width = Math.round(im.width * k);
          cv.height = Math.round(im.height * k);
          cv.getContext('2d').drawImage(im, 0, 0, cv.width, cv.height);
          resolve(cv.toDataURL('image/jpeg', 0.85).split(',')[1]);
        };
        im.onerror = function () { reject(new Error('this browser cannot open that kind of picture')); };
        im.src = url;
      });
    });
  }
  function attach(list) {
    Array.prototype.forEach.call(list, function (file) {
      if (files.length >= MAX_FILES) { toast('At most ' + MAX_FILES + ' files at a time.'); return; }
      if (file.size > MAX_FILE_MB * 1048576) { toast(file.name + ' is over ' + MAX_FILE_MB + ' MB.'); return; }
      var name = file.name || 'photo.jpg', n = 2;
      while (fileNames().indexOf(name) >= 0) name = (n++) + '-' + (file.name || 'photo.jpg');
      var f = { name: name, image: /^image\//.test(file.type) && file.type !== 'image/svg+xml', busy: true };
      f.ready = (f.image ? shrink(file).then(function (b) { f.photo = b; })
        : dataUrl(file).then(function (u) { return post('/api/upload', { filename: name, data: u.split(',')[1] || '' }); })
          .then(function (d) { f.text = d.text; if (!f.text) throw new Error('there is no text in it'); }))
        .then(function () { f.busy = false; drawFiles(); }, function (err) {
          f.error = name + ' could not be read: ' + err.message;
          drop(f);
          note(f.error, 'au-err');
        });
      files.push(f);
    });
    drawFiles();
  }
  // The text of every attached file; a photo is described once, with the question it came with.
  function readFiles(text) {
    var line = files.some(function (f) { return f.image && !f.text; }) ? note('Looking at the photo...', 'au-working') : null;
    return files.reduce(function (p, f) {
      return p.then(function () {
        if (!f.image || f.text) return;
        return post('/api/upload_image', { filename: f.name, data: f.photo, prompt: 'Describe this image in detail and write out ' +
          'any text in it. It comes with this message: ' + text.slice(0, 500) }).then(function (d) { f.text = d.text; });
      });
    }, Promise.resolve()).then(function () { if (line) line.remove(); return files; }, function (err) {
      if (line) line.remove();
      throw new Error('the photo could not be read (' + err.message + ')');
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
  function streamAnswer(messages) {
    var b = bubble('assistant', ''), text = '', md = window.codecMarkdown ? codecMarkdown.stream(b.body) : null;
    b.body.textContent = '...';
    var web = webOn();
    return fetch('/api/chat', {
      method: 'POST', headers: csrf({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({ messages: messages, stream: true, tools: false, web: web, force_search: web })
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

  function runCrew(d, blocks) {
    var args = { crew: d.name };
    Object.keys(d.args || {}).forEach(function (k, i) { args[k] = d.args[k] + (i ? '' : blocks); });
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

  function runProject(d, blocks) {
    var line = note('Drafting the plan...', 'au-working');
    watchQuestions(true);   // drafting may ask a clarifying question
    return post('/api/agents', { title: d.title || 'Project', description: d.task + blocks }).then(function (r) {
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

  function wait(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }

  function runImage(d) {
    var photos = files.filter(function (f) { return f.image; }).slice(0, 3);   // codec_image takes three
    var line = note('Starting the image...', 'au-working'), stop = el('button', 'cs-dbtn', 'Cancel');
    return post('/api/image/jobs', { prompt: d.task, refs: photos.map(function (f) { return f.photo; }), count: 1 }).then(function (r) {
      var url = '/api/image/jobs/' + encodeURIComponent(r.job.id);
      stop.type = 'button';
      stop.addEventListener('click', function () {
        stop.disabled = true;
        post(url + '/cancel').catch(function (err) { stop.disabled = false; toast('Not cancelled: ' + err.message); });
      });
      line.after(stop);
      scrollEnd();
      function tick() {
        return getJSON(url).then(function (v) { return LOGIC.imageState(v.job); }, function (err) {
          return err instanceof TypeError ? { text: 'No connection, trying again...', urls: [] } : { text: err.message, done: true, urls: [] };
        }).then(function (s) {
          line.textContent = s.text;
          if (!s.done) return wait(2000).then(tick);
          line.remove();
          stop.remove();
          var text = s.urls.length ? d.task : s.text, extra = { urls: s.urls };
          bubble('assistant', text, LOGIC.via(d) + (s.urls.length ? '. ' + s.text : ''), extra);
          remember('assistant', text, LOGIC.via(d), extra);
        });
      }
      return tick();
    }, function (err) { line.remove(); note('Image not started: ' + err.message, 'au-err'); });
  }

  function runVibe(d) {
    var line = note('Vibe is starting...', 'au-working'), link = null, open = null;
    var given = files.map(LOGIC.vibeFile);
    var goal = d.task + (given.length ? '\n\nFiles from the owner, already in the project: ' +
      given.map(function (f) { return f.path; }).join(', ') : '');
    return getJSON('/api/vibe/agent/live').then(function (live) {
      if (live.run) throw new Error('Vibe is busy with another run. Try again when it is done.');
      return post('/api/vibe/projects', { title: d.title || 'App', files: given });
    }).then(function (p) {
      link = { href: '/vibe?project=' + encodeURIComponent(p.id), label: 'Open in Vibe' };
      open = el('a', 'au-link', link.label);
      open.href = link.href;
      line.after(open);
      return post('/api/vibe/projects/' + encodeURIComponent(p.id) + '/agent/run', { goal: goal.slice(0, 4000), model: 'local' })
        .then(function (r) { return follow('/api/vibe/projects/' + encodeURIComponent(p.id) + '/agent/' + encodeURIComponent(r.run), 0, 0); });
    }).then(function (text) {
      bubble('assistant', text, LOGIC.via(d), { link: link });
      remember('assistant', text, LOGIC.via(d), { link: link });
    }, function (err) { addExtra(note('Vibe: ' + err.message, 'au-err'), { link: link }); }).then(function () { line.remove(); if (open) open.remove(); });

    // Long polling until the run ends; about a minute without an answer in a row gives up.
    function follow(url, since, fails) {
      return getJSON(url + '?since=' + since + '&wait=20').then(function (v) {
        var end = null;
        (v.events || []).forEach(function (ev) {
          var t = LOGIC.vibeLine(ev);
          if (t) line.textContent = 'Vibe ' + t;
          if (ev.type === 'end') end = ev;
        });
        if (!v.finished) return follow(url, v.next, 0);
        var said = (end && end.report) || '';
        return v.status === 'done' ? (said || 'Done.') : 'Vibe ended early (' + v.status + '). ' + said;
      }, function (err) {
        if (fails >= 20) throw new Error('no answer (' + err.message + '). The run may still be going: open it in Vibe.');
        return wait(3000).then(function () { return follow(url, since, fails + 1); });
      });
    }
  }

  function runDecision(d, history, text) {
    if (d.kind === 'page') {
      var said = 'I do not do that here. It is under ' + d.label + '.', extra = { link: { href: (d.args || {}).href, label: 'Open' } };
      bubble('assistant', said, '', extra);
      remember('assistant', said, '', extra);
      return;
    }
    var c = LOGIC.card(d, d.kind === 'image' ? files.filter(function (f) { return f.image; }).slice(0, 3).map(function (f) { return f.name; }) : fileNames(),
      document.documentElement.dataset.os === 'windows' ? 'the model you connected' : '');   // CODEC runs no model of its own there
    var go = c ? askCard(c) : Promise.resolve(true);
    return go.then(function (ok) {
      if (!ok) { remember('assistant', 'Cancelled: ' + LOGIC.via(d), ''); return; }
      if (d.kind === 'skill') return runSkill(d);
      if (d.kind === 'image') return runImage(d);
      return readFiles(text).then(function () {
        if (d.kind === 'vibe') return runVibe(d);
        if (d.kind === 'crew') return runCrew(d, LOGIC.fileBlocks(files));
        if (d.kind === 'project') return runProject(d, LOGIC.fileBlocks(files));
        var messages = LOGIC.chatMessages(history, text, files);
        return streamAnswer(messages);
      }, function (err) { note('Not done: ' + err.message + '. Try again.', 'au-err'); });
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
    var history = LOGIC.history(log, 6), mine = files.slice(), names = mine.length ? 'with ' + fileNames().join(', ') : '';
    var u = bubble('user', text, names);
    input.value = '';
    autosize();
    var thinking = note(mine.some(function (f) { return f.busy; }) ? 'Reading the files...' : 'Choosing how to do this...', 'au-working');
    Promise.all(mine.map(function (f) { return f.ready; })).then(function () {
      if (mine.some(function (f) { return f.error; })) throw new Error('a file could not be read');
      // files that all went with an earlier message do not keep the skills away
      return route({ text: text, history: history, web: webOn(), files: fileNames(), asked: mine.every(function (f) { return f.sent; }) });
    }).then(function (d) {
      thinking.remove();
      remember('user', text, names);
      if (d.kind !== 'answer' && d.kind !== 'page') note(d.source === 'trigger' ? 'Picked ' + LOGIC.via(d).replace('via ', '') : 'CODEC picked ' + LOGIC.via(d).replace('via ', ''), 'au-pick');
      return Promise.resolve(runDecision(d, history, text)).then(function () { mine.forEach(function (f) { f.sent = true; }); });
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
    files = [];
    save();
    drawFiles();
    drawLog();
    input.focus();
  };

  sendBtn.addEventListener('click', send);
  input.addEventListener('keydown', function (e) {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && window.innerWidth >= 768) { e.preventDefault(); send(); }
  });
  input.addEventListener('input', autosize);
  webBtn.addEventListener('click', function () { lsSet(WEB, webOn() ? '0' : '1'); syncWeb(); });
  document.getElementById('autoAttach').addEventListener('click', function () { fileIn.click(); });
  fileIn.addEventListener('change', function () { attach(fileIn.files); fileIn.value = ''; });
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
  var gone = [];
  try { gone = JSON.parse(ssGet(NAMES) || '[]'); } catch (e) { gone = []; }
  if (Array.isArray(gone) && gone.length) note('The page was loaded again, so these files are gone: ' + gone.join(', ') + '. Attach them again to ask about them.');
  drawFiles();
  syncWeb();
  try { if (lsGet('codec-mode') !== 'auto') lsSet('codec-mode', 'auto'); } catch (e) { /* this view only */ }
  if (window.CodecShell && CodecShell.setMode) { /* the shell's Mode row follows the stored mode */ }
})();
