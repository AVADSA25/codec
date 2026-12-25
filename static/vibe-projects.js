/* Vibe projects on the page (docs/VIBE-PROJECTS-DESIGN.md).

   Keeps a project's files as editor models, shows them as tabs, writes the AI's files
   into them while the answer streams, applies them behind a checkpoint when it ends,
   and offers Undo and the Versions drawer. Loaded after static/vibe-files.js and
   before the page's own script; the page calls into window.VibeProj and this file
   calls the page's globals (ed, addMsg, addOut, esc, detectLang) only when it runs.

   Nothing here runs a file. Every file name and label is put on the page with
   textContent, never as HTML.

   An attached folder (P-050, docs/VIBE-ATTACH-FOLDER-DESIGN.md) is opened by the path the owner types at this Mac.
   Its files are listed by name and opened one by one from the Files drawer (a repo is too big to load whole);
   Revert and the agent card's undo put back only the files Vibe's AI changed; a whole-folder Restore says first how
   many other files it changes; deleting it detaches it and leaves the folder as it is. */
(function () {
  'use strict';

  var VF = window.VibeFiles;
  var KIND = { start: 'Start', before: 'Before AI', ai: 'AI change', restore: 'Restore',
    before_restore: 'Before restore', manual: 'Saved' };
  var PLACEHOLDER = /^(\/\/ Ask CODEC to build something|# New project)\s*$/;
  var CONTEXT_CHARS = 60000;

  // files[path] = { model, base, fresh }   base = what is on disk, fresh = made during this answer
  var P = { id: null, title: '', files: {}, active: null, canUndo: false, disabled: false,
    scratch: null, live: null, lastAi: null, saveTimer: null, tabTimer: null,
    run: null, agent: false, changes: null,     // run: what is live on this Mac { mode, url, since, timer, ready }
    attached: null, list: [], locked: false };  // an attached folder (P-050): its state, its listed files, read-only
  var NAMES_SHOWN = 300;          // file names of an attached folder told to the model at most
  var FILES_SHOWN = 500;          // rows of the Files drawer at most
  // Showing or running a project works only on this Mac (the server says no to anything else).
  var ON_MAC = /^(localhost|127\.0\.0\.1|\[::1\])$/.test(location.hostname);
  // CODEC on Windows (the server marks the page): files can be shown there, commands cannot be run yet.
  var WINDOWS = (document.documentElement || { dataset: {} }).dataset.os === 'windows';

  function $(id) { return document.getElementById(id); }
  function toast(m) { if (window.CodecShell && window.CodecShell.toast) window.CodecShell.toast(m); }
  function out(cls, m) { if (typeof window.addOut === 'function') window.addOut(cls, m); }
  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }

  function api(method, url, body) {
    var opts = { method: method, credentials: 'same-origin' };
    if (body !== undefined) { opts.headers = { 'Content-Type': 'application/json' }; opts.body = JSON.stringify(body); }
    return fetch(url, opts).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (d) {
        if (!r.ok) { var e = new Error((d && d.error) || ('HTTP ' + r.status)); e.status = r.status; throw e; }
        return d;
      });
    });
  }
  function base(path) { return '/api/vibe/projects/' + P.id + path; }
  function fileUrl(path) { return base('/file?path=' + encodeURIComponent(path)); }

  // ── an attached folder: plain functions (tested in Node, tests/test_vibe_attach_page.py) ──
  function attachRequest(path, notes, windows) {
    var p = String(path == null ? '' : path).trim();
    if (!p) return { error: 'Type the folder\'s path, for example ' + (windows ? 'C:\\Users\\you\\Projects\\my-app.' : '~/Projects/my-app.') };
    // A Windows path has many forms: the server reads it and says what is wrong with it.
    if (!windows && p.charAt(0) !== '/' && p.charAt(0) !== '~') return { error: 'Type the full path, starting with / or ~/.' };
    return { body: { path: p, folder_notes: notes === true } };
  }

  // The files the composer's @ list offers (P-069). A created project: the files open in the editor, as always.
  // An attached folder: those plus every listed file (the server's listing leaves out .git, .vibe and secret-looking
  // names), without files that are plainly not text. Display only; picking still needs the path to be in this list.
  function mentionable(open, listed, attached) {
    var NOT_TEXT = /\.(png|jpe?g|gif|webp|bmp|ico|icns|pdf|zip|gz|tgz|tar|7z|rar|mp3|mp4|mov|m4a|wav|webm|woff2?|ttf|otf|eot|exe|dll|so|dylib|class|jar|wasm|psd|sqlite3?|db|bin|o|pyc)$/i;
    var own = (open || []).slice();
    if (!attached) return own;                      // created project: exactly what was offered before
    var seen = {}, out = [];
    own.concat((listed || []).map(function (f) { return f && f.path != null ? String(f.path) : String(f); })).forEach(function (p, i) {
      if (!p || seen[p] || (i >= own.length && NOT_TEXT.test(p))) return;
      seen[p] = 1; out.push(p);
    });
    return out;
  }

  // Which project the next message goes to (shown above the composer). Nothing open: sending makes a new one.
  function sendTarget(id, title, att) {
    if (!id) return { none: true, text: 'No project is open. Sending makes a new project.' };
    var name = String(title || id);
    if (!att) return { none: false, text: 'Sends to project: ' + name };
    return { none: false, text: 'Sends to attached folder: ' + name + (att.path ? ' (' + String(att.path) + ')' : '') };
  }

  function attachedState(att) {
    if (!att) return null;
    var where = String(att.path || '');
    if (att.missing) return { kind: 'missing', locked: true, text: String(att.missing) };
    if (att.read_only) return { kind: 'readonly', locked: true, text: where + ': ' + String(att.read_only) };
    return { kind: 'attached', locked: false, text: 'Attached folder: ' + where +
      (att.folder_notes ? ' (its AGENTS.md is used as notes)' : '') };
  }

  function filterList(files, query, cap) {
    var q = String(query || '').trim().toLowerCase();
    var all = (files || []).map(function (f) { return typeof f === 'string' ? f : f.path; })
      .filter(function (p) { return !q || p.toLowerCase().indexOf(q) !== -1; });
    return { shown: all.slice(0, cap), more: Math.max(0, all.length - cap) };
  }

  function namesLine(paths, cap) {
    var shown = paths.slice(0, cap);
    return shown.join(', ') + (paths.length > cap ? ', ... and ' + (paths.length - cap) + ' more' : '');
  }

  function restoreAsk(cp, pv) {
    var label = cp.label || cp.id;
    if (!pv || !pv.attached) {
      return { title: 'Restore this version?', message: 'Your files go back to "' + label +
        '". The files as they are now are saved as a version first, so nothing is lost.', confirm: 'Restore' };
    }
    var n = pv.files || 0, other = pv.other || 0;
    return { title: 'Restore the whole folder?', confirm: 'Restore', danger: other > 0,
      message: 'The whole folder goes back to "' + label + '": ' + n + (n === 1 ? ' file changes' : ' files change') +
        (other ? ', and ' + other + (other === 1 ? ' of them is a file' : ' of them are files') +
          ' Vibe\'s AI did not change (your own work, git, a build)' : '') +
        '. The files as they are now are saved as a version first.' };
  }

  function detachAsk() {
    return { title: 'Detach this folder?', confirm: 'Detach',
      message: 'Vibe forgets this folder: its versions, run logs and allowed commands go to the trash folder, and so ' +
        'does this chat. Nothing in the folder is moved, changed or deleted.' };
  }

  function restoreBody(cid, attached) {
    return attached ? { checkpoint: cid, scope: 'ai' } : { checkpoint: cid };
  }

  // ── editor models ───────────────────────────────────────────────────────
  function makeModel(path, text) {
    var m = window.monaco.editor.createModel(text, VF.monacoLang(path));
    m.onDidChangeContent(function () { if (!P.live) { scheduleTabs(); if (!P.agent) scheduleSave(); } });
    return m;
  }

  // A model of our own to show when no project file is open. Monaco throws away the model it
  // made for the editor as soon as another one is shown, so that one cannot be kept for this.
  function scratch(text) {
    if (!P.scratch || P.scratch.isDisposed()) {
      P.scratch = window.monaco.editor.createModel(text || '// Ask CODEC to build something\n', 'plaintext');
    }
    return P.scratch;
  }

  // One undo step in the editor for the whole write, so Cmd-Z also takes it back.
  function setText(model, text) {
    if (model.getValue() === text) return;
    model.pushStackElement();
    model.pushEditOperations([], [{ range: model.getFullModelRange(), text: text }], function () { return null; });
    model.pushStackElement();
  }

  function order(paths) {
    function rank(p) { return p === 'index.html' ? 0 : /^(main|app|script)\./.test(p) ? 1 : 2; }
    return paths.slice().sort(function (a, b) { return rank(a) - rank(b) || (a < b ? -1 : a > b ? 1 : 0); });
  }

  function activate(path) {
    var f = P.files[path];
    if (!f && P.attached && listed(path)) {        // an attached folder's file is loaded when it is first opened
      return loadFiles([path]).then(function () { if (P.files[path]) activate(path); });
    }
    if (!f || !window.ed) return;
    P.active = path;
    if (window.ed.getModel() !== f.model) window.ed.setModel(f.model);
    var fn = $('fn');
    if (fn) { fn.value = path; fn.readOnly = true; fn.title = 'The open file. Renaming is not available yet.'; }
    var lg = $('lg');
    if (lg) lg.disabled = true;
    renderTabs();
  }

  function renderTabs() {
    showTarget();
    var bar = $('ftabs');
    if (!bar) return;
    var paths = order(Object.keys(P.files));
    bar.hidden = !P.id || !paths.length;
    bar.textContent = '';
    paths.forEach(function (p) {
      var f = P.files[p];
      var b = el('button', 'ftab' + (p === P.active ? ' sel' : ''));
      b.type = 'button';
      b.setAttribute('role', 'tab');
      b.setAttribute('aria-selected', p === P.active ? 'true' : 'false');
      b.title = p;
      b.appendChild(el('span', 'ftab-n', p.split('/').pop()));
      if (f.fresh) b.appendChild(el('span', 'ftab-dot live'));
      else if (f.model.getValue() !== f.base) b.appendChild(el('span', 'ftab-dot'));
      b.addEventListener('click', function () { activate(p); });
      bar.appendChild(b);
    });
    var undo = $('undoBtn'), ver = $('verBtn'), runb = $('runBtn'), fb = $('filesBtn');
    if (undo) { undo.hidden = !P.id; undo.disabled = !P.canUndo || P.agent || P.locked; }
    if (ver) ver.hidden = !P.id;
    if (fb) fb.hidden = !(P.id && P.attached);
    if (runb) runb.hidden = !(P.id && ON_MAC);
    var sv = $('saveLbl'), svb = $('saveBtn');      // in a project, Save keeps the files as a version
    if (sv) sv.textContent = P.id ? 'Save version' : 'Save';
    if (svb) svb.title = P.id ? 'Keep the files as they are now as a version (see Versions)' : 'Save file';
  }
  function scheduleTabs() { clearTimeout(P.tabTimer); P.tabTimer = setTimeout(renderTabs, 250); }

  // The preview follows the files: after an undo, a restore, an opened project and a saved edit.
  function refreshPreview() {
    if (typeof window.refreshPreview === 'function') window.refreshPreview();
  }

  // ── saving the person's own edits ──────────────────────────────────────
  function scheduleSave() {
    clearTimeout(P.saveTimer);
    P.saveTimer = setTimeout(function () {
      flush().then(function () { if (!P.live) refreshPreview(); }).catch(function () {});
    }, 1500);
  }

  // What an answer has written into the editor so far is the AI's, not the person's: it is saved by finish() alone,
  // through /apply, which checks the names and keeps the version before.
  function dirtyPaths() {
    var arriving = (P.live && P.live.touched) || {};
    return Object.keys(P.files).filter(function (p) {
      var f = P.files[p];
      return !f.fresh && !arriving[p] && f.model.getValue() !== f.base;
    });
  }

  function flush(keepalive) {
    if (!P.id || P.agent) return Promise.resolve();      // while the agent works the folder is its own
    if (P.locked) return Promise.resolve();              // an attached folder past its limits, or missing: read-only
    var id = P.id;
    var jobs = dirtyPaths().map(function (p) {
      var f = P.files[p], text = f.model.getValue();
      var opts = { method: 'PUT', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ path: p, content: text }) };
      if (keepalive && text.length < 30000) opts.keepalive = true;
      return fetch('/api/vibe/projects/' + id + '/file', opts).then(function (r) {
        if (!r.ok) return r.json().catch(function () { return {}; }).then(function (d) { throw new Error(d.error || ('HTTP ' + r.status)); });
        if (P.files[p]) P.files[p].base = text;
      });
    });
    return Promise.all(jobs).then(function () {
      renderTabs();
      if (jobs.length && P.changes && P.changes.id === id && versionsOpen()) loadChanges();   // Changes follows the autosave (P-069)
    });
  }

  // ── opening, creating, leaving a project ───────────────────────────────
  function dispose() {
    Object.keys(P.files).forEach(function (p) {
      try { P.files[p].model.dispose(); } catch (e) { /* already gone */ }
    });
    P.files = {};
  }

  function detach() {
    clearTimeout(P.saveTimer);
    if (P.run && P.id) stopLive(true);
    if (Object.keys(P.files).length && window.ed && window.monaco) window.ed.setModel(scratch());
    dispose();
    P.id = null; P.title = ''; P.active = null; P.canUndo = false; P.live = null; P.lastAi = null;
    P.attached = null; P.list = []; P.locked = false;
    closeFiles();
    showAttached();
    if (window.VibeAgent) window.VibeAgent.leave();
    setBusy(false);
    var fn = $('fn'), lg = $('lg');
    if (fn) { fn.readOnly = false; fn.title = ''; }
    if (lg) lg.disabled = false;
    closeVersions();
    renderTabs();
  }

  function pickFirst(paths) {
    return order(paths)[0] || null;
  }

  function open(id) {
    return api('GET', '/api/vibe/projects/' + id).then(function (info) {
      detach();
      P.id = id; P.title = info.title || id; P.canUndo = !!info.can_undo;
      takeAttached(info);
      // An attached folder opens with one file at most; the Files drawer opens the others.
      var want = P.attached ? order(P.list.map(function (f) { return f.path; })).slice(0, 1) : info.files.map(function (f) { return f.path; });
      return loadFiles(want).then(function () {
        var first = pickFirst(Object.keys(P.files));
        if (first) activate(first); else renderTabs();
        refreshPreview();
        adoptLive(id);
        if (window.VibeAgent) window.VibeAgent.adopt(id);
        leftOff(id).then(function (n) {
          var cm = $('cm');
          if (!n || P.id !== id || !cm) return;
          var old = $('leftOff'); if (old) old.remove();
          cm.appendChild(n);
        });
        return info;
      });
    });
  }

  // The page was reloaded while a project was live: pick it up again so it can be stopped from here.
  function adoptLive(id) {
    if (!ON_MAC) return;
    api('GET', '/api/vibe/projects/' + id + '/live?since=0').then(function (d) {
      if (P.id !== id || P.run) return;
      if (d.state === 'ready' || d.state === 'starting') beginLive(d.kind, d);
    }).catch(function () { /* nothing live, or not allowed */ });
  }

  function loadFiles(paths) {
    return Promise.all(paths.map(function (p) {
      return api('GET', fileUrl(p)).catch(function () { return null; });
    })).then(function (list) {
      list.forEach(function (d, i) {
        if (!d || d.binary || d.too_large || typeof d.content !== 'string') return;
        var path = paths[i], f = P.files[path];
        if (f) { setText(f.model, d.content); f.base = d.content; f.fresh = false; }
        else P.files[path] = { model: makeModel(path, d.content), base: d.content, fresh: false };
      });
    });
  }

  // An attached folder's state from project info: its listed files, read-only or missing, the banner.
  function takeAttached(info) {
    P.attached = info && info.attached ? info.attached : null;
    P.list = P.attached && Array.isArray(info.files) ? info.files : [];
    var st = attachedState(P.attached);
    P.locked = !!(st && st.locked);
    if (window.ed && window.ed.updateOptions) window.ed.updateOptions({ readOnly: P.agent || P.locked });
    showAttached();
  }

  function listed(path) {
    return P.list.some(function (f) { return f.path === path; });
  }

  function isAttached(id) { return !!(P.attached && P.id === id); }

  function showAttached() {
    var b = $('attBanner'), t = $('attText');
    var st = attachedState(P.id ? P.attached : null);
    if (b) { b.hidden = !st; b.className = 'abn' + (st && st.locked ? ' abn-warn' : ''); }
    if (t) t.textContent = st ? st.text : '';
    showTarget();
  }

  function showTarget() {
    var b = $('sendTarget'), t = $('sendTargetText'), o = $('sendTargetOpen');
    var on = !P.disabled && !!VF;
    var st = sendTarget(P.id, P.title, P.id ? P.attached : null);
    if (b) b.hidden = !on;
    if (t) t.textContent = st.text;
    if (o) o.hidden = !st.none;
  }

  // After an undo or a restore: make the editor match the folder again.
  function reload() {
    return api('GET', '/api/vibe/projects/' + P.id).then(function (info) {
      takeAttached(info);
      var want = info.files.map(function (f) { return f.path; });
      if (P.attached) want = want.filter(function (p) { return !!P.files[p]; });     // only the files already open
      Object.keys(P.files).forEach(function (p) {
        if (want.indexOf(p) === -1) {
          if (window.ed && window.ed.getModel() === P.files[p].model) window.ed.setModel(scratch());
          try { P.files[p].model.dispose(); } catch (e) { /* gone */ }
          delete P.files[p];
        }
      });
      P.canUndo = !!info.can_undo;
      return loadFiles(want).then(function () {
        if (!P.files[P.active]) P.active = pickFirst(Object.keys(P.files));
        if (P.active) activate(P.active); else renderTabs();
        refreshPreview();
      });
    });
  }

  function meaningful(text) { return text.trim().length > 10 && !PLACEHOLDER.test(text.trim()); }

  function titleFrom(msg) {
    var t = String(msg || '').trim();
    t = t.length > 40 ? t.substring(0, 40).replace(/\s+\S*$/, '') : t;
    t = t.replace(/[^a-zA-Z0-9 _-]/g, '').trim().replace(/\s+/g, '-').toLowerCase();
    return t.length > 3 ? t : 'untitled';
  }

  function create(msg) {
    var text = window.ed ? window.ed.getValue() : '';
    var seed = [];
    var seedPath = '';
    if (meaningful(text)) {
      var fnv = ($('fn') && $('fn').value || '').trim();
      var hasExt = /\.[A-Za-z0-9]{1,8}$/.test(fnv) && !/^untitled/i.test(fnv);
      var lang = typeof window.detectLang === 'function' ? window.detectLang(text) : '';
      seedPath = hasExt ? fnv : VF.defaultName(lang);
      seed.push({ path: seedPath, content: text });
    }
    return api('POST', '/api/vibe/projects', { title: titleFrom(msg), files: seed }).then(function (info) {
      P.id = info.id; P.title = info.title || info.id; P.canUndo = false;
      if (seedPath) {   // what the editor showed becomes the project's first file
        var m = makeModel(seedPath, text);
        P.files[seedPath] = { model: m, base: text, fresh: false };
        window.ed.setModel(m);
        activate(seedPath);
      } else renderTabs();
    });
  }

  // Called by the page when a message is sent. Resolves true when the project flow runs,
  // false when the page should use the single-file flow.
  function begin(msg) {
    if (P.disabled || !VF || !window.monaco) return Promise.resolve(false);
    var go = P.id ? flush().catch(function (e) { toast('Could not save your edits: ' + e.message); })
                  : create(msg);
    return go.then(function () { return true; }, function (e) {
      if (!P.id) { P.disabled = true; showTarget(); out('sy', 'Projects are not available here; using single-file Vibe'); return false; }
      throw e;
    });
  }

  // ── what the model is told about the files ─────────────────────────────
  function contextBlock(editorText) {
    var paths = P.id ? order(Object.keys(P.files)) : [];
    if (!paths.length) {
      return meaningful(editorText || '') ? '\n\n[CURRENT CODE]\n```\n' + editorText + '\n```' : '';
    }
    paths = [P.active].concat(paths.filter(function (p) { return p !== P.active; })).filter(Boolean);
    var names = P.attached ? namesLine(order(P.list.map(function (f) { return f.path; })), NAMES_SHOWN) +
      '\nOpen in the editor (shown below): ' + paths.join(', ') : paths.join(', ');
    var used = 0, parts = ['\n\n[PROJECT FILES]\nOpen file: ' + P.active + '\nAll files: ' + names];
    paths.forEach(function (p) {
      var text = P.files[p].model.getValue();
      if (used + text.length > CONTEXT_CHARS) { parts.push('(' + p + ' is not shown: too long for this message)'); return; }
      used += text.length;
      parts.push('```' + (VF.langOfPath(p) || '') + ' file:' + p + '\n' + text + (text.slice(-1) === '\n' ? '' : '\n') + '```');
    });
    return parts.join('\n');
  }

  // ── an answer arriving ─────────────────────────────────────────────────
  function startLive() {
    P.live = { active0: P.active, touched: {}, cur: null, last: {} };
  }

  function live(raw) {
    if (!P.live) startLive();
    var blocks = VF.resolvePaths(VF.parseBlocks(raw), P.live.active0).filter(function (b) { return b.code.length > 0; });
    blocks.forEach(function (b, i) {
      var f = P.files[b.path];
      if (!f) {
        f = P.files[b.path] = { model: makeModel(b.path, ''), base: '', fresh: true };
        P.live.touched[b.path] = 'new';
      } else if (!P.live.touched[b.path]) {
        P.live.touched[b.path] = 'old';
        f.model.pushStackElement();
      }
      if (P.live.last[b.path] !== b.code) {
        P.live.last[b.path] = b.code;
        f.model.pushEditOperations([], [{ range: f.model.getFullModelRange(), text: b.code }], function () { return null; });
      }
      if (i === blocks.length - 1 && P.live.cur !== b.path) { P.live.cur = b.path; activate(b.path); }
      else if (i === blocks.length - 1) renderTabs();
    });
    // Follow the typing only while the editor can be seen: revealing a line in a hidden editor
    // (code pane hidden, phone on another tab) leaves it scrolled to the end when it comes back.
    var node = window.ed && window.ed.getDomNode && window.ed.getDomNode();
    if (node && node.offsetHeight > 0 && P.live.cur && window.ed.getModel() === (P.files[P.live.cur] || {}).model) {
      window.ed.revealLine(window.ed.getModel().getLineCount());
    }
  }

  function endLive() {
    Object.keys((P.live || {}).touched || {}).forEach(function (p) {
      if (P.files[p]) P.files[p].model.pushStackElement();
    });
  }

  function revertLive() {
    var live = P.live;
    P.live = null;
    if (!live) return;
    Object.keys(live.touched).forEach(function (p) {
      var f = P.files[p];
      if (!f) return;
      if (live.touched[p] === 'new') {
        if (window.ed && window.ed.getModel() === f.model) window.ed.setModel(scratch());
        try { f.model.dispose(); } catch (e) { /* gone */ }
        delete P.files[p];
      } else setText(f.model, f.base);
    });
    if (!P.files[P.active] && live.active0 && P.files[live.active0]) P.active = live.active0;
    if (P.files[P.active]) activate(P.active); else renderTabs();
  }

  function abort() {
    var had = !!P.live;
    revertLive();
    return had;
  }

  // The answer is complete: write its files behind a checkpoint.
  function finish(raw, message) {
    var live0 = P.live;
    var blocks = VF.resolvePaths(VF.parseBlocks(raw), live0 ? live0.active0 : P.active).filter(function (b) { return b.code.trim() !== ''; });
    if (!blocks.length) { revertLive(); return Promise.resolve({ applied: false, blocks: [] }); }
    blocks = blocks.map(function (b) { return { lang: b.lang, path: b.path, code: b.code.slice(-1) === '\n' ? b.code : b.code + '\n' }; });
    endLive();
    return api('POST', base('/apply'), { blocks: blocks.map(function (b) { return { path: b.path, content: b.code }; }), label: message })
      .then(function (res) {
        P.live = null;
        blocks.forEach(function (b) {
          var f = P.files[b.path];
          if (f) { setText(f.model, b.code); f.base = b.code; f.fresh = false; }
          if (P.attached && !listed(b.path)) P.list.push({ path: b.path });      // a new file of an attached folder
        });
        if (res.checkpoint) { P.canUndo = true; P.lastAi = res.checkpoint.id; }
        renderTabs();
        return { applied: true, res: res, blocks: blocks };
      }, function (e) { revertLive(); throw e; });
  }

  // ── what the person sees in the chat after an apply ───────────────────
  // index: the answer's place in the chat (hist). With it, and outside a private chat, the answer also offers
  // Rewind to here (P-077): the page's rewindTo restores this checkpoint and hides the later messages.
  function messageNode(explanation, result, index) {
    var box = el('div', 'mg ma');
    if (explanation) {
      var p = el('div', null, explanation);
      p.style.whiteSpace = 'pre-wrap';
      box.appendChild(p);
    }
    var res = result.res || {};
    var chips = el('div', 'chips');
    (res.changed || []).forEach(function (c) {
      var chip = el('button', 'chip ' + c.status);
      chip.type = 'button';
      chip.title = 'Open ' + c.path;
      chip.appendChild(el('span', 'chip-n', c.path));
      chip.appendChild(el('span', 'chip-s', c.status === 'added' ? 'new' : '+' + c.added + ' −' + c.removed));
      chip.addEventListener('click', function () { if (P.files[c.path] || (P.attached && listed(c.path))) activate(c.path); });
      chips.appendChild(chip);
    });
    if (!(res.changed || []).length) chips.appendChild(el('span', 'chip-none', 'No file changed'));
    box.appendChild(chips);
    if (res.checkpoint && res.before) {
      var undo = el('button', 'undo-link', 'Revert to before this');
      undo.type = 'button';
      undo.addEventListener('click', function () { revertTo(res.before, res.checkpoint.id, undo); });
      box.appendChild(undo);
    }
    if (res.checkpoint && typeof index === 'number' && window._vibePrivate !== true && typeof window.rewindTo === 'function') {
      var rw = el('button', 'undo-link', 'Rewind to here');
      rw.type = 'button';
      rw.title = 'Files back to this answer, later messages hidden (Undo rewind brings them back)';
      rw.addEventListener('click', function () { window.rewindTo(index, res.checkpoint.id, rw); });
      box.appendChild(rw);
    }
    return box;
  }

  // A reloaded answer (P-077): its text now, and its chips, Revert and Rewind from the checkpoint its row stores.
  // pid is passed in because the page draws the chat while the project is still opening.
  var FILES_LINE = /\n?\[Files (?:written|changed): [^\]\n]*\]\s*$/;
  function savedTurnNode(text, cid, index, pid) {
    var full = String(text == null ? '' : text);
    var box = el('div', 'mg ma');
    var p = el('div', null, full.replace(FILES_LINE, '') || full);
    p.style.whiteSpace = 'pre-wrap';
    box.appendChild(p);
    if (!/^c\d{4,}$/.test(String(cid || '')) || !/^[a-z0-9][a-z0-9-]{2,60}$/.test(String(pid || ''))) { p.textContent = full; return box; }
    api('GET', '/api/vibe/projects/' + pid + '/checkpoints/' + encodeURIComponent(cid) + '/changes').then(function (d) {
      var n = messageNode(null, { res: d }, index);
      while (n.firstChild) box.appendChild(n.firstChild);
    }).catch(function () {
      p.textContent = full;      // the version is gone: keep the file list the text carries
    });
    return box;
  }

  // Copy to a new project (P-077): exactly this version's files and the history up to it. The page opens the copy.
  function forkFrom(cp, btn) {
    if (!P.id) return Promise.resolve();
    if (P.agent) { toast('The agent is working on these files. Stop it first.'); return Promise.resolve(); }
    btn.disabled = true;
    return flush().catch(function () {}).then(function () { return api('POST', base('/fork'), { checkpoint: cp.id }); })
      .then(function (info) {
        closeVersions();
        toast('Copied to a new project');
        if (typeof window.openForked === 'function') return window.openForked(info);
      }, function (e) { btn.disabled = false; toast('Could not copy: ' + e.message); });
  }

  // How many files the versions do not keep (P-077): build folders, files over 1 MB, links.
  function unversionedText(u) {
    if (!u || !u.count) return '';
    var why = [];
    var names = Object.keys(u.folders || {}).filter(function (k) { return u.folders[k] > 0; });
    if (names.length) why.push('in ' + names.join(', '));
    if (u.large) why.push(u.large + ' over 1 MB');
    if (u.links) why.push(u.links + (u.links === 1 ? ' link' : ' links'));
    if (u.secrets) why.push(u.secrets + (u.secrets === 1 ? ' secret-looking file' : ' secret-looking files') + ', never copied');
    return (u.capped ? 'More than ' : '') + u.count + (u.count === 1 ? ' file is' : ' files are') + ' not versioned' +
      (why.length ? ' (' + why.join(', ') + ')' : '') + '. Versions, Restore and Copy leave them as they are.';
  }

  // Where you left off (P-077): the last agent run's own report, from its log. No model is asked.
  // Shown when the chat does not already end with that report; runs a rewind went back over are listed.
  function leftOff(id) {
    return api('GET', '/api/vibe/projects/' + id + '/agent/left-off').then(function (d) {
      if (P.id !== id || !d || d.live) return null;
      var rewound = Array.isArray(d.rewound) ? d.rewound : [];
      var hist = Array.isArray(window.hist) ? window.hist : [];
      var last = hist.length ? String(hist[hist.length - 1].content || '') : '';
      var report = d.run && typeof d.report === 'string' ? d.report.trim() : '';
      var showReport = !!d.run && (report ? last.indexOf(report) !== 0 : !hist.length);
      if (!showReport && !rewound.length) return null;
      var box = el('div', 'mg ma vleft');
      box.id = 'leftOff';
      box.appendChild(el('div', 'vleft-h', 'Where you left off'));
      if (showReport) {
        var when = d.ended ? fmtTime(d.ended * 1000) : '';
        box.appendChild(el('div', 'vleft-g', String(d.goal || '')));
        box.appendChild(el('div', 'vmeta', [String(d.status || ''), d.steps ? d.steps + (d.steps === 1 ? ' step' : ' steps') : '', when]
          .filter(Boolean).join('  ·  ')));
        var r = el('div', null, report || 'The run ended without a report.');
        r.style.whiteSpace = 'pre-wrap';
        box.appendChild(r);
      }
      if (rewound.length) {
        box.appendChild(el('div', 'vmeta', 'Rewound: ' + rewound.map(function (x) { return '"' + String(x.goal || x.run) + '"'; }).join(', ') +
          '. Their logs are kept.'));
      }
      return box;
    }).catch(function () { return null; });
  }

  function setTitle(t) { if (P.id && typeof t === 'string' && t.trim()) { P.title = t.trim(); showTarget(); } }

  function revertTo(beforeId, cpId, btn) {
    var later = P.lastAi && P.lastAi !== cpId;
    var att = !!P.attached;
    var ask = window.CodecShell && window.CodecShell.ask
      ? window.CodecShell.ask({ title: 'Go back to before this change?',
          message: (att ? 'Only the files Vibe\'s AI changed go back; your own changes to other files stay. ' :
            later ? 'Later changes are removed from your files too. ' : '') + 'Every version stays in Versions, so you can come back.',
          confirm: 'Go back' })
      : Promise.resolve(true);
    return Promise.resolve(ask).then(function (ok) {
      if (!ok) return;
      return flush().then(function () { return api('POST', base('/restore'), restoreBody(beforeId, att)); })
        .then(reload).then(function () { toast('Went back to before that change'); if (btn) btn.disabled = true; })
        .catch(function (e) { toast('Could not go back: ' + e.message); });
    });
  }

  // ── undo and versions ──────────────────────────────────────────────────
  function undo() {
    if (!P.id) return Promise.resolve();
    return flush().then(function () { return api('POST', base('/undo')); })
      .then(function () { return reload(); })
      .then(function () { toast('Undid the last AI change'); out('sy', 'Undid the last AI change'); })
      .catch(function (e) { toast(e.status === 409 ? 'Nothing to undo' : 'Could not undo: ' + e.message); if (e.status === 409) { P.canUndo = false; renderTabs(); } });
  }

  function fmtTime(ts) {
    var d = new Date(ts);
    return isNaN(d) ? '' : d.toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
  }

  function diffNode(text) {
    var pre = el('pre', 'vdiff');
    String(text || '').split('\n').forEach(function (ln, i, all) {
      if (i === all.length - 1 && ln === '') return;
      var cls = ln.indexOf('+++') === 0 || ln.indexOf('---') === 0 ? 'h' : ln[0] === '+' ? 'a' : ln[0] === '-' ? 'r' : ln.indexOf('@@') === 0 ? 'h' : '';
      pre.appendChild(el('span', cls, ln + '\n'));
    });
    return pre;
  }

  function versions() {
    if (!P.id) return Promise.resolve();
    var drawer = $('vd'), listEl = $('vdList');
    if (!drawer || !listEl) return Promise.resolve();
    listEl.textContent = '';
    listEl.appendChild(el('div', 'vmsg', 'Loading...'));
    drawer.classList.add('vo');
    var ov = $('vov'); if (ov) ov.classList.add('sh');
    P.changes = null;
    return flush().catch(function () {}).then(function () { return api('GET', base('/checkpoints?limit=200')); }).then(function (cps) {
      listEl.textContent = '';
      if (!cps.length) { listEl.appendChild(el('div', 'vmsg', P.attached ? 'Versions start with your first change.' : 'No versions yet.')); return; }
      listEl.appendChild(changesRow(cps[0]));
      cps.forEach(function (cp, i) { listEl.appendChild(versionRow(cp, i === 0)); });
      var id = P.id;
      api('GET', base('/unversioned')).then(function (u) {        // P-077: what the versions do not keep
        var t = unversionedText(u);
        if (t && P.id === id && versionsOpen()) listEl.insertBefore(el('div', 'vmsg vunv', t), listEl.firstChild);
      }).catch(function () {});
    }).catch(function (e) { listEl.textContent = ''; listEl.appendChild(el('div', 'vmsg', 'Could not load versions: ' + e.message)); });
  }

  function versionsOpen() { var d = $('vd'); return !!(d && d.classList.contains('vo')); }

  // The first entry: the files as they are now against the newest version (P-069). Read again after each autosave.
  function changesRow(newest) {
    var row = el('div', 'vrow vchg');
    var head = el('button', 'vrow-h');
    head.type = 'button';
    head.setAttribute('aria-expanded', 'true');
    head.appendChild(el('span', 'vkind k-now', 'Now'));
    head.appendChild(el('span', 'vlabel', 'Changes since the last version'));
    var meta = el('span', 'vmeta', 'Loading...');
    head.appendChild(meta);
    var body = el('div', 'vbody');
    head.addEventListener('click', function () {
      body.hidden = !body.hidden;
      head.setAttribute('aria-expanded', body.hidden ? 'false' : 'true');
    });
    row.appendChild(head); row.appendChild(body);
    P.changes = { id: P.id, from: newest.id, meta: meta, body: body, seq: 0 };
    loadChanges();
    return row;
  }

  function loadChanges() {
    var c = P.changes;
    if (!c || c.id !== P.id) return Promise.resolve();
    var seq = ++c.seq;
    return api('GET', base('/diff?from=' + encodeURIComponent(c.from) + '&to=working')).then(function (d) {
      if (P.changes !== c || c.seq !== seq) return;
      var files = d.files || [];
      c.meta.textContent = files.length ? files.length + (files.length === 1 ? ' file changed' : ' files changed') : 'No changes';
      c.body.textContent = '';
      if (!files.length) { c.body.appendChild(el('div', 'vmsg', 'The files are as the last version keeps them.')); return; }
      files.forEach(function (f) {
        var h = el('div', 'vfile');
        h.appendChild(el('span', 'vfile-s s-' + f.status, f.status));
        if (P.files[f.path]) {
          var name = el('button', 'vfile-n vfile-open', f.path);
          name.type = 'button'; name.title = 'Open ' + f.path;
          name.addEventListener('click', function () { activate(f.path); closeVersions(); });
          h.appendChild(name);
        } else h.appendChild(el('span', 'vfile-n', f.path));
        c.body.appendChild(h);
        c.body.appendChild(diffNode(f.diff));
      });
    }).catch(function (e) {
      if (P.changes !== c || c.seq !== seq) return;
      c.meta.textContent = '';
      c.body.textContent = '';
      c.body.appendChild(el('div', 'vmsg', 'Could not load the changes: ' + e.message));
    });
  }

  function versionRow(cp, newest) {
    var row = el('div', 'vrow');
    var head = el('button', 'vrow-h');
    head.type = 'button';
    head.setAttribute('aria-expanded', 'false');
    head.appendChild(el('span', 'vkind k-' + cp.kind, KIND[cp.kind] || cp.kind));
    head.appendChild(el('span', 'vlabel', cp.label || cp.id));
    var st = cp.stat || {};
    var meta = fmtTime(cp.ts) + (st.lines_added || st.lines_removed ? '  ·  +' + st.lines_added + ' −' + st.lines_removed : '') +
      '  ·  ' + (cp.files_count || 0) + (cp.files_count === 1 ? ' file' : ' files') +
      (cp.rewound ? '  ·  rewound' : '');     // a rewind went back over it (P-077)
    head.appendChild(el('span', 'vmeta', meta));
    row.appendChild(head);
    var body = el('div', 'vbody');
    body.hidden = true;
    row.appendChild(body);
    var loaded = false;
    head.addEventListener('click', function () {
      body.hidden = !body.hidden;
      head.setAttribute('aria-expanded', body.hidden ? 'false' : 'true');
      if (body.hidden || loaded) return;
      loaded = true;
      body.appendChild(el('div', 'vmsg', 'Loading...'));
      api('GET', base('/diff?from=' + encodeURIComponent(cp.parent || '') + '&to=' + encodeURIComponent(cp.id))).then(function (d) {
        body.textContent = '';
        if (!d.files.length) body.appendChild(el('div', 'vmsg', 'No file differs from the version before it.'));
        d.files.forEach(function (f) {
          var h = el('div', 'vfile');
          h.appendChild(el('span', 'vfile-s s-' + f.status, f.status));
          h.appendChild(el('span', 'vfile-n', f.path));
          body.appendChild(h);
          body.appendChild(diffNode(f.diff));
        });
        if (newest) body.appendChild(el('div', 'vmsg', 'This is the current version.'));
        else {
          var btn = el('button', 'bb vrestore', 'Restore this version');
          btn.type = 'button';
          btn.addEventListener('click', function () { restoreTo(cp, btn); });
          body.appendChild(btn);
        }
        var fk = el('button', 'bb vrestore', 'Copy to a new project');
        fk.type = 'button';
        fk.title = 'A new project with this version\'s files and the history up to it. This one stays as it is.';
        fk.addEventListener('click', function () { forkFrom(cp, fk); });
        body.appendChild(fk);
      }).catch(function (e) { body.textContent = ''; body.appendChild(el('div', 'vmsg', 'Could not load: ' + e.message)); });
    });
    return row;
  }

  function restoreTo(cp, btn) {
    // An attached folder: how many files a whole-folder restore changes, asked first (R-13).
    var pv = P.attached ? flush().catch(function () {}).then(function () {
      return api('GET', base('/restore/preview?checkpoint=' + encodeURIComponent(cp.id)));
    }) : Promise.resolve(null);
    return pv.then(function (d) {
      var q = restoreAsk(cp, d);
      return window.CodecShell && window.CodecShell.ask ? window.CodecShell.ask(q) : true;
    }, function (e) { toast('Could not check the folder: ' + e.message); return false; }).then(function (ok) {
      if (!ok) return;
      btn.disabled = true;
      return flush().then(function () { return api('POST', base('/restore'), { checkpoint: cp.id }); })
        .then(reload)
        .then(function () { closeVersions(); toast('Restored'); out('sy', 'Restored a version'); })
        .catch(function (e) { btn.disabled = false; toast('Could not restore: ' + e.message); });
    });
  }

  // The Save button in a project: pending edits go to disk, then the files as they are now become a version.
  function saveVersion() {
    if (!P.id) return Promise.resolve(null);
    if (P.agent) { toast('The agent is working on these files. Stop it to save a version.'); return Promise.resolve(null); }
    return flush().then(function () { return api('POST', base('/checkpoint'), { label: 'Saved version' }); })
      .then(function (d) {
        var cp = d && d.checkpoint, msg = cp ? 'Saved a version' : 'Nothing changed since the last version';
        toast(msg); out('sy', msg);
        return cp || null;
      }, function (e) { toast('Could not save a version: ' + e.message); out('er', 'Could not save a version: ' + e.message); return null; });
  }

  function closeVersions() {
    P.changes = null;
    var d = $('vd'); if (d) d.classList.remove('vo');
    var ov = $('vov'); if (ov) ov.classList.remove('sh');
  }

  // ── showing or running the project on this Mac (step 2b) ───────────────
  var SANDBOX = { serve: 'allow-scripts allow-forms allow-modals',
    run: 'allow-scripts allow-same-origin allow-forms allow-modals allow-popups' };

  function liveChip(text, cls) {
    var c = $('liveState'), b = $('stopLiveBtn');
    if (c) { c.hidden = !text; c.textContent = text || ''; c.className = 'ph-live' + (cls ? ' ' + cls : ''); }
    if (b) b.hidden = !(P.run && P.run.mode);
  }

  function showInline() {
    var pf = $('pf');
    if (pf) { pf.removeAttribute('src'); pf.setAttribute('sandbox', 'allow-scripts'); }
    refreshPreview();
  }

  function liveEnded(text) {
    var was = P.run;
    clearTimeout(was && was.timer);
    P.run = null;
    liveChip(text || '', text ? 'down' : '');
    if (text) setTimeout(function () { if (!P.run) liveChip(''); }, 6000);
    showInline();
  }

  function pollLive() {
    var r = P.run;
    if (!r || !P.id) return;
    // A hidden tab does not ask: what nobody looks at is stopped after the idle time, not kept alive.
    if (document.hidden) { r.timer = setTimeout(pollLive, 5000); return; }
    api('GET', base('/live?since=' + r.since)).then(function (d) {
      if (P.run !== r) return;
      (d.lines || []).forEach(function (ln) { out('ot', ln); });
      if (typeof d.next === 'number') r.since = d.next;
      if (d.state === 'ready') {
        if (!r.ready) {
          r.ready = true; r.url = d.url;
          var pf = $('pf'), wrap = document.querySelector('.pv-wrap');
          if (pf) { pf.removeAttribute('srcdoc'); pf.setAttribute('sandbox', SANDBOX[r.mode]); pf.src = d.url; }
          if (wrap) wrap.classList.add('has');
          window._pvReady = false;      // the inline preview's inspect needs its own frame
          out('sy', (r.mode === 'serve' ? 'Showing the files on ' : 'Running on ') + d.url.replace(/^http:\/\//, '').replace(/\/$/, ''));
        }
        liveChip((r.mode === 'serve' ? 'Localhost :' : 'Running :') + d.port, 'up');
      } else if (d.state === 'starting') {
        liveChip('Starting :' + d.port, 'wait');
      } else if (d.state === 'exited') {
        out('sy', 'The command ended (exit ' + d.exit_code + ')');
        toast('The command ended (exit ' + d.exit_code + ')');
        return liveEnded('Ended (exit ' + d.exit_code + ')');
      } else {          // none: stopped from elsewhere, or idle
        return liveEnded('');
      }
      r.timer = setTimeout(pollLive, 1000);
    }).catch(function (e) {
      if (P.run !== r) return;
      out('er', 'Lost touch with the running project: ' + e.message);
      liveEnded('');
    });
  }

  function beginLive(mode, info) {
    P.run = { mode: mode, since: 0, ready: false, url: info.url, timer: null };
    liveChip((mode === 'serve' ? 'Opening :' : 'Starting :') + info.port, 'wait');
    pollLive();
  }

  function stopLive(quiet) {
    if (!P.id) return Promise.resolve();
    var r = P.run;
    clearTimeout(r && r.timer);
    var id = P.id;
    P.run = null;
    liveChip('');
    if (!quiet) showInline();
    return fetch('/api/vibe/projects/' + id + '/stop', { method: 'POST', credentials: 'same-origin' })
      .then(function () { if (!quiet) out('sy', 'Stopped'); }, function () { /* the server drops it when idle */ });
  }

  function liveActive() { return !!(P.run && P.run.ready); }
  function liveReload() {
    var pf = $('pf');
    if (P.run && P.run.ready && P.run.mode === 'serve' && pf) pf.src = P.run.url;   // a dev server reloads itself
  }

  // What the dialog starts with: vibe.json's start (a file the AI may write: only a suggestion), else a guess.
  function suggestCommand() {
    var txt = function (p) { return P.files[p] ? P.files[p].model.getValue() : ''; };
    try {
      var v = JSON.parse(txt('vibe.json') || '{}');
      if (v && typeof v.start === 'string' && v.start.trim()) return { command: v.start.trim().slice(0, 500), port: v.port };
    } catch (e) { /* not valid json: ignore */ }
    try {
      var pkg = JSON.parse(txt('package.json') || '{}');
      var sc = (pkg && pkg.scripts) || {};
      if (sc.dev) return { command: 'npm run dev' };
      if (sc.start) return { command: 'npm start' };
    } catch (e) { /* ignore */ }
    var guess = ['server.js', 'app.js', 'index.js'].filter(function (f) { return P.files[f] && /listen\(/.test(txt(f)); })[0];
    if (guess) return { command: 'node ' + guess };
    guess = ['app.py', 'main.py', 'server.py'].filter(function (f) { return P.files[f]; })[0];
    if (guess) return { command: 'python3 ' + guess };
    return { command: '' };
  }

  function runDialog() {
    if (!P.id) return;
    var d = $('rd');
    if (!d) return;
    var an = $('rdAttNote'); if (an) an.hidden = !P.attached;      // a command runs the folder's own scripts
    // The chips after an agent run (P-069) pass { mode: 'serve' | 'run', command } to open it on their option.
    var opts = arguments[0] && typeof arguments[0] === 'object' && typeof arguments[0].mode === 'string' ? arguments[0] : {};
    var s = suggestCommand();
    $('rdCommand').value = (opts.mode === 'run' && opts.command) || s.command || '';
    $('rdPort').value = s.port || '';
    $('rdErr').textContent = '';
    var mode = WINDOWS ? 'serve' : opts.mode === 'run' || opts.mode === 'serve' ? opts.mode : (s.command && !P.files['index.html']) ? 'run' : 'serve';
    if (WINDOWS) { d.querySelector('h2').textContent = 'ON THIS PC'; $('rdWinNote').hidden = false; }
    var sync = function () { $('rdRun').hidden = document.querySelector('input[name=rmode]:checked').value !== 'run'; };
    document.querySelectorAll('input[name=rmode]').forEach(function (x) { x.checked = x.value === mode; x.onchange = sync; });
    sync();
    d.classList.add('ro');
    var ov = $('rov'); if (ov) ov.classList.add('sh');
  }

  function closeRun() {
    var d = $('rd'); if (d) d.classList.remove('ro');
    var ov = $('rov'); if (ov) ov.classList.remove('sh');
  }

  function runGo() {
    var mode = document.querySelector('input[name=rmode]:checked').value;
    var err = $('rdErr'), go = $('rdGo');
    err.textContent = '';
    var command = $('rdCommand').value.trim();
    if (mode === 'run' && !command) { err.textContent = 'Type the command to run.'; return Promise.resolve(); }
    var port = $('rdPort').value ? parseInt($('rdPort').value, 10) : null;
    go.disabled = true;
    // The files on disk first, so what starts is what the editor shows.
    return flush().catch(function () {}).then(function () {
      return mode === 'serve' ? api('POST', base('/serve')) : api('POST', base('/run'), { command: command, port: port });
    }).then(function (info) {
      closeRun();
      if (P.run) clearTimeout(P.run.timer);
      beginLive(mode, info);
    }).catch(function (e) { err.textContent = e.message; })
      .then(function () { go.disabled = false; });
  }

  // ── what the agent's page code needs (static/vibe-agent.js) ───────────
  // While an agent run holds the project the editor can be looked at but not typed in.
  function setBusy(on) {
    P.agent = !!on;
    if (window.ed && window.ed.updateOptions) window.ed.updateOptions({ readOnly: !!on || P.locked });
    var b = $('agentBanner'); if (b) b.hidden = !on;
    renderTabs();
  }

  function restoreId(cid) {
    var att = !!P.attached;      // an agent card's undo puts back only what Vibe's AI changed (R-13)
    return flush().catch(function () {}).then(function () { return api('POST', base('/restore'), restoreBody(cid, att)); }).then(reload);
  }

  // ── attaching a folder, its Files drawer, detaching it (P-050) ─────────
  // The attach form sits in the Projects drawer (opened and closed with its button), so it needs no dialog of its own.
  function attachDialog() {
    var box = $('attachBox');
    if (!box || !ON_MAC) return;
    if (!box.hidden) { closeAttach(); return; }
    $('adErr').textContent = '';
    $('adNotes').checked = false;          // off by default (R-16)
    box.hidden = false;
    var b = $('attachBtn'); if (b) b.setAttribute('aria-expanded', 'true');
    var inp = $('adPath'); if (inp) inp.focus();
  }

  function closeAttach() {
    var box = $('attachBox'); if (box) box.hidden = true;
    var b = $('attachBtn'); if (b) b.setAttribute('aria-expanded', 'false');
  }

  function attachGo() {
    var err = $('adErr'), go = $('adGo');
    var req = attachRequest($('adPath').value, $('adNotes').checked, WINDOWS);
    err.textContent = '';
    if (req.error) { err.textContent = req.error; return Promise.resolve(); }
    go.disabled = true;
    return api('POST', '/api/vibe/projects/attach', req.body).then(function (info) {
      closeAttach();
      $('adPath').value = '';
      if (typeof window.openAttached === 'function') return window.openAttached(info);
      return open(info.id);
    }).catch(function (e) { err.textContent = e.message; })
      .then(function () { go.disabled = false; });
  }

  // The Files list opens above the editor (a panel, not a dialog): type part of a name, click a file to open it.
  function filesDrawer() {
    if (!P.id || !P.attached) return;
    var d = $('fpick'); if (!d) return;
    if (!d.hidden) { closeFiles(); return; }
    var q = $('fdQ'); if (q) q.value = '';
    renderFiles();
    d.hidden = false;
    var fb = $('filesBtn'); if (fb) fb.setAttribute('aria-expanded', 'true');
    if (q) q.focus();
  }

  function renderFiles() {
    var box = $('fdList'); if (!box) return;
    var q = $('fdQ');
    var got = filterList(order(P.list.map(function (f) { return f.path; })), q ? q.value : '', FILES_SHOWN);
    box.textContent = '';
    if (!got.shown.length) { box.appendChild(el('div', 'vmsg', P.list.length ? 'No file matches.' : 'No files.')); return; }
    got.shown.forEach(function (p) {
      var b = el('button', 'vfile vfile-open' + (P.files[p] ? ' sel' : ''), p);
      b.type = 'button'; b.title = 'Open ' + p;
      b.addEventListener('click', function () { closeFiles(); activate(p); });
      box.appendChild(b);
    });
    if (got.more) box.appendChild(el('div', 'vmsg', got.more + ' more: type part of a name to find them.'));
  }

  function closeFiles() {
    var d = $('fpick'); if (d) d.hidden = true;
    var fb = $('filesBtn'); if (fb) fb.setAttribute('aria-expanded', 'false');
  }

  (function () {               // + Attach a folder is offered at this Mac only (the server says 403 elsewhere)
    var ab = $('attachBtn'); if (ab) ab.hidden = !ON_MAC;
    var inp = $('adPath');
    if (WINDOWS) {
      inp.placeholder = 'C:\\Users\\you\\Projects\\my-app';
      $('runBtn').title = 'Show the project on localhost';
      $('runBtn').setAttribute('aria-label', 'Show the project on localhost');
    }
    if (inp) inp.addEventListener('keydown', function (e) { if (e.key === 'Enter') { e.preventDefault(); attachGo(); } });
    var q = $('fdQ');
    if (q) q.addEventListener('keydown', function (e) { if (e.key === 'Escape') { e.stopPropagation(); closeFiles(); } });
  })();

  // ── small hooks for the page ───────────────────────────────────────────
  // The page the inline preview shows: the open file when it is a page, else index.html.
  function previewPath() {
    if (!P.id) return null;
    return P.active && /\.html?$/i.test(P.active) && P.files[P.active] ? P.active : (P.files['index.html'] ? 'index.html' : null);
  }

  function previewSource() {
    var root = previewPath();
    if (!root) return null;
    var texts = {};
    Object.keys(P.files).forEach(function (p) { texts[p] = P.files[p].model.getValue(); });
    return VF.inlineAssets(texts[root], texts);
  }

  function setActiveText(text) {
    var f = P.files[P.active];
    if (f) setText(f.model, text); else if (window.ed) window.ed.setValue(text);
  }

  // Inspect reads and edits the file the preview shows, whichever tab is open.
  function fileText(path) { return P.files[path] ? P.files[path].model.getValue() : null; }
  function setFileText(path, text) {
    var f = P.files[path];
    if (f) setText(f.model, text);
  }

  document.addEventListener('visibilitychange', function () { if (document.hidden && P.id) flush(true).catch(function () {}); });
  window.addEventListener('pagehide', function () { if (P.id) flush(true).catch(function () {}); });

  window.VibeProj = {
    begin: begin, contextBlock: contextBlock, live: live, finish: finish, abort: abort, open: open,
    detach: detach, undo: undo, versions: versions, closeVersions: closeVersions, messageNode: messageNode,
    previewSource: previewSource, setActiveText: setActiveText, previewPath: previewPath, fileText: fileText,
    setFileText: setFileText, saveVersion: saveVersion,
    attachDialog: attachDialog, closeAttach: closeAttach, attachGo: attachGo, filesDrawer: filesDrawer,
    filterFiles: renderFiles, closeFiles: closeFiles, isAttached: isAttached, detachAsk: detachAsk,
    savedTurnNode: savedTurnNode, forkFrom: forkFrom, unversionedText: unversionedText, leftOff: leftOff, setTitle: setTitle,
    runDialog: runDialog, closeRun: closeRun, runGo: runGo, stopLive: stopLive, liveActive: liveActive,
    liveReload: liveReload, reload: reload, activate: activate, restoreId: restoreId, setBusy: setBusy, diffNode: diffNode,
    id: function () { return P.id; }, title: function () { return P.title; }, active: function () { return P.active; },
    on: function () { return !!P.id; }, flush: flush,
    paths: function () { return P.id ? order(Object.keys(P.files)) : []; },     // the open project's text files (P-069 @file)
    listPaths: function () { return P.id ? order(mentionable(Object.keys(P.files), P.list, !!P.attached)) : []; },   // the @file list
    onMac: function () { return ON_MAC; }, available: function () { return !P.disabled && !!VF; },
    sendTarget: sendTarget, showTarget: showTarget,
    _state: P   // for tests and debugging
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', showTarget); else showTarget();
})();
