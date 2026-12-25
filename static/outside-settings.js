/* Settings > Security > Passkeys and Settings > Connectors > Outside callers (docs/GATE-HANDSHAKE-DESIGN.md,
   sections 1 and 3). A passkey logs the owner in (docs/PASSKEY-LOGIN-DESIGN.md) and approves a website action an
   outside program (Gate) asks for; an outside caller is a program that may ask. The WebAuthn helpers are the
   shell's (window.CodecOutside, static/codec-shell.js).

   The top half is plain functions, so Node can test them. The bottom half draws the two lists. Names, origins
   and paths go in with textContent, never as HTML. */
(function (root) {
  'use strict';

  var WINDOWS = typeof document !== 'undefined' && (document.documentElement || { dataset: {} }).dataset.os === 'windows';
  var MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

  // ── plain functions ────────────────────────────────────────────────────

  // "20 Dec 2026", or the fallback for a missing or broken time.
  function dayLabel(iso, none) {
    var d = new Date(iso || '');
    if (!iso || isNaN(d.getTime())) return none || '';
    return d.getDate() + ' ' + MONTHS[d.getMonth()] + ' ' + d.getFullYear();
  }

  function passkeyNote(p) {
    return 'Added ' + dayLabel(p.added_at, 'on an unknown day') + '. Last used ' + dayLabel(p.last_used, 'never') + '.';
  }

  // Added callers first, then each known name not added yet (offered with Add).
  function callerRows(d) {
    var rows = ((d && d.callers) || []).map(function (c) {
      return { name: c.name, added: true, note: 'Key file ' + (c.key_file || 'not given') + '. Added ' + dayLabel(c.added_at, 'on an unknown day') + '.' };
    });
    ((d && d.known) || []).forEach(function (n) {
      if (!rows.some(function (r) { return r.name === n; })) {
        rows.push({ name: n, added: false, note: 'Not added. Add writes it a key so it can ask you here.' });
      }
    });
    return rows;
  }

  var core = { dayLabel: dayLabel, passkeyNote: passkeyNote, callerRows: callerRows };
  if (typeof module !== 'undefined' && module.exports) module.exports = core;
  if (typeof document === 'undefined') return;

  // ── the lists ──────────────────────────────────────────────────────────

  function $(id) { return document.getElementById(id); }
  function mk(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }
  function csrf(h) {
    var m = document.cookie.match(/(?:^|;\s*)codec_csrf=([^;]+)/);
    if (m) h['x-csrf-token'] = m[1];
    return h;
  }
  function api(method, url, data) {
    var o = { method: method, headers: csrf(data === undefined ? {} : { 'Content-Type': 'application/json' }), credentials: 'same-origin' };
    if (data !== undefined) o.body = JSON.stringify(data);
    return fetch(url, o).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (d) {
        if (!r.ok) {
          var why = d && (d.error || d.detail);
          throw new Error(typeof why === 'string' && why ? why : 'HTTP ' + r.status);
        }
        return d;
      });
    });
  }
  function ask(o) { return root.CodecShell.ask(o); }
  function card(name, note, btn) {
    var c = mk('div', 'mcp-card'), main = mk('div', 'mcp-card-main'), top = mk('div', 'mcp-card-top');
    top.appendChild(mk('span', 'mcp-name', name));
    main.appendChild(top);
    main.appendChild(mk('div', 'mcp-note', note));
    if (btn) { var row = mk('div', 'mcp-state'); row.appendChild(btn); main.appendChild(row); }
    c.appendChild(main);
    return c;
  }
  function button(label, primary, onClick) {
    var b = mk('button', 'mcp-btn' + (primary ? ' mcp-btn-primary' : ''), label);
    b.type = 'button';
    b.addEventListener('click', function () { onClick(b); });
    return b;
  }
  function empty(box, text) { box.textContent = ''; box.appendChild(mk('div', 'mcp-empty', text)); }

  // Passkeys: a message under the list, with an optional link (Open at localhost).
  function pkSay(text, link) {
    var m = $('pkMsg');
    if (!m) return;
    m.hidden = !text;
    m.textContent = text || '';
    if (link) {
      var a = mk('a', '', link.label);
      a.href = link.href;
      m.appendChild(document.createTextNode(' '));
      m.appendChild(a);
    }
  }

  function passkeys() {
    var box = $('pkList'), add = $('pkAdd');
    if (!box) return;
    if (add && !add.__wired) { add.__wired = true; add.addEventListener('click', addPasskey); }
    api('GET', '/api/passkeys').then(function (d) {
      var where = $('pkWhere');
      if (where) where.textContent = d.rp_id ? 'This page is at ' + d.rp_id + ': a passkey added here works at this address only.' : '';
      var list = d.passkeys || [];
      if (!list.length) { empty(box, 'No passkey yet. Until you add one, log in with your PIN; no website action can be approved.'); return; }
      box.textContent = '';
      list.forEach(function (p) {
        box.appendChild(card(p.name || 'Passkey', (p.origin ? p.origin + '. ' : '') + passkeyNote(p),
          button('Remove', false, function (b) { removePasskey(p, b); })));
      });
    }, function (e) { empty(box, 'Could not list the passkeys: ' + e.message); });
  }

  function addPasskey() {
    var O = root.CodecOutside, bad = O.hostProblem(location, '/#security');
    if (bad) { pkSay(bad.text, bad.link); return; }
    if (!root.PublicKeyCredential || !navigator.credentials || !root.isSecureContext) {
      pkSay('This browser cannot make a passkey here. Use Chrome on the phone, or Chrome at localhost on the ' + (WINDOWS ? 'PC' : 'Mac') + '.');
      return;
    }
    pkSay('');
    var name;
    ask({ title: 'Add a passkey', message: 'A name, so you can tell this device apart later.',
          input: { label: 'Name', value: root.innerWidth < 768 ? 'Phone' : (WINDOWS ? 'PC' : 'Mac'), required: true, maxlength: 40 }, confirm: 'Next' })
      .then(function (n) {
        if (n == null) return null;
        name = n;
        return ask({ title: 'Your PIN', message: 'Type your CODEC PIN to confirm it is you.' + (WINDOWS ? '' : ' No PIN set: leave it empty and confirm with Touch ID on the Mac.'),
                     input: { label: 'PIN', type: 'password', inputmode: 'numeric', maxlength: 64 }, confirm: 'Add passkey' });
      })
      .then(function (pin) {
        if (pin == null) return null;
        return api('POST', '/api/passkeys/register/begin', { name: name, pin: pin }).then(function (a) {
          return navigator.credentials.create({ publicKey: O.createOptions(a) }).then(null, function (e) {
            throw new Error(O.passkeyError(e, 'add'));
          });
        }).then(function (cred) {
          return api('POST', '/api/passkeys/register/finish', O.registrationBody(cred));
        }).then(function () {
          root.CodecShell.toast('Passkey added.');
          passkeys();
        });
      })
      .catch(function (e) { pkSay(e.message); });
  }

  function removePasskey(p, b) {
    ask({ title: 'Remove this passkey?', message: '"' + (p.name || 'Passkey') + '" can no longer log in or approve website actions. Your devices get a notice.',
          confirm: 'Remove', danger: true }).then(function (ok) {
      if (!ok) return;
      b.disabled = true;
      api('DELETE', '/api/passkeys/' + encodeURIComponent(p.id)).then(function () { root.CodecShell.toast('Passkey removed.'); },
        function (e) { root.CodecShell.toast('Could not remove it: ' + e.message); }).then(passkeys);
    });
  }

  function callers() {
    var box = $('connOutside');
    if (!box) return;
    api('GET', '/api/outside/callers').then(function (d) {
      var rows = callerRows(d);
      if (!rows.length) { empty(box, 'No outside program is known to this version of CODEC.'); return; }
      box.textContent = '';
      rows.forEach(function (r) {
        box.appendChild(card(r.name, r.note, r.added ? button('Remove', false, function (b) { removeCaller(r.name, b); })
                                                     : button('Add ' + r.name, true, function (b) { addCaller(r.name, b); })));
      });
    }, function (e) { empty(box, 'Could not list the outside callers: ' + e.message); });
  }

  function addCaller(name, b) {
    ask({ title: 'Add ' + name + '?', message: 'CODEC writes a new key to the file ' + name + ' reads. ' + name +
          ' then asks you here, in the Inbox, to approve website actions and clear checks. You approve each action with your passkey.',
          confirm: 'Add' }).then(function (ok) {
      if (!ok) return;
      b.disabled = true;
      api('POST', '/api/outside/callers', { name: name }).then(function (d) {
        root.CodecShell.toast('Added. The key is in ' + (d.key_file || 'its key file') + '.');
      }, function (e) { root.CodecShell.toast('Could not add it: ' + e.message); }).then(callers);
    });
  }

  function removeCaller(name, b) {
    ask({ title: 'Remove ' + name + '?', message: name + '\'s key stops working at once: it can no longer ask you anything here until you add it again.',
          confirm: 'Remove', danger: true }).then(function (ok) {
      if (!ok) return;
      b.disabled = true;
      api('DELETE', '/api/outside/callers/' + encodeURIComponent(name)).then(function () { root.CodecShell.toast(name + ' removed.'); },
        function (e) { root.CodecShell.toast('Could not remove it: ' + e.message); }).then(callers);
    });
  }

  root.OutsideSettings = { passkeys: passkeys, callers: callers };
})(this);
