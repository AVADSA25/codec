"""The chat page's side of the handover (static/chat-compact.js, docs/CHAT-CONTEXT-WINDOW-DESIGN.md), run with Node
on a small stand-in for the page: the page's own variables, a fetch that answers what the test says, and bare elements."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

import codec_chat_compact

REPO = Path(__file__).resolve().parent.parent
CHAT = (REPO / "codec_chat.html").read_text(encoding="utf-8")
JS = REPO / "static" / "chat-compact.js"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")

_PAGE = r"""
function El(tag) { this.tag = tag; this.kids = []; this.on = {}; this.dataset = {}; this.attrs = {}; this.hidden = false; this.value = '';
  var c = this._c = {}; this.classList = {toggle: function (n, v) { c[n] = v; }}; }
El.prototype = {
  appendChild: function (k) { this.kids.push(k); k.parentNode = this; return k; },
  addEventListener: function (n, f) { this.on[n] = f; }, setAttribute: function (n, v) { this.attrs[n] = v; }, focus: function () {},
  remove: function () { var p = this.parentNode; if (p) p.kids = p.kids.filter(function (k) { return k !== this; }, this); this.parentNode = null; },
  querySelector: function (q) { return this.sub ? this.sub[q] : this.kids.filter(function (k) { return k.tag === 'optgroup'; })[0]; },
  all: function () { return this.kids.reduce(function (a, k) { return a.concat([k], k.all()); }, []); }
};
var ids = {messages: new El('div'), chatInput: new El('textarea'), modelSelect: new El('select'), ctxRing: new El('button')};
ids.ctxRing.sub = {'.ctx-fill': new El('circle'), '.ctx-txt': new El('span')};
var root = {
  document: {getElementById: function (i) { return ids[i] || null; }, createElement: function (t) { return new El(t); }},
  setTimeout: setTimeout, chatHist: [], _savedRows: [], isProcessing: false, sessionId: 's1', temporaryChat: false,
  toasts: [], asked: [], saved: [], answer: {},
  showToast: function (t) { root.toasts.push(t); }, scrollBottom: function () {}, _syncSendState: function () {}, copyMsgText: function () {},
  _withSystem: function (h) { return [{role: 'system', content: 'S'}].concat(C.send(h)); },
  saveMessages: function (rows) { root.saved.push(C.takeCarry(rows)); },
  startNewSession: function () { C.reset(); root.sessionId = 's2'; root.chatHist = []; ids.messages.kids = []; },
  fetch: function (url, o) { root.asked.push([url, o && o.body ? JSON.parse(o.body) : null]);
    var a = typeof root.answer === 'function' ? root.answer(url) : root.answer;
    return Promise.resolve({ok: !a.status, status: a.status || 200, json: function () { return Promise.resolve(a); }}); }
};
global.self = root;
var C = require(process.argv[1]);
function talk(n, size) { var out = []; for (var i = 0; i < n; i++) out.push({role: 'user', content: 'Q' + i + ' ' + 'x'.repeat(size || 20)}, {role: 'assistant', content: 'A' + i}); return out; }
function ho(t) { return {role: 'user', content: '(HANDOVER ...)\n\n' + (t || 'Facts.'), source: 'handover'}; }
function wait(ms) { return new Promise(function (r) { setTimeout(r, ms || 5); }); }
function first(rows) { return rows.map(function (m) { return m.content.split(' ')[0]; }); }
function btn(label) { return ids.messages.all().filter(function (e) { return e.tag === 'button' && e.textContent === label; }).pop(); }
(async function () { var out = {}; %s
  console.log(JSON.stringify(out)); })().catch(function (e) { console.error(e); process.exit(1); });
"""


def run(body: str) -> dict:
    r = subprocess.run(["node", "-e", _PAGE.replace("%s", body), str(JS)], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr[-1500:]
    return json.loads(r.stdout.strip().splitlines()[-1])


def test_the_numbers_are_the_servers():
    out = run("out.k = [C.KEEP_TURNS, C.KEEP_SHARE];")
    assert out["k"] == [codec_chat_compact.KEEP_TURNS, codec_chat_compact.KEEP_SHARE]


def test_what_goes_to_the_model():
    out = run("""
      out.plain = first(C.toSend(talk(2), 4000));
      var h = talk(5).concat([ho()], [{role: 'user', content: 'Q9'}]);
      out.after = first(C.toSend(h, 4000));
      out.big = first(C.toSend(talk(5, 3000).concat([ho()]), 4000));        // one turn fills the 30 %
      out.huge = first(C.toSend(talk(5, 90000).concat([ho()]), 4000));      // the last one always goes
      out.two = first(C.toSend(talk(1).concat([ho('old')], talk(1), [ho('new')]), 4000));
      out.keys = Object.keys(C.toSend(h, 4000)[0]);""")
    assert out["plain"] == ["Q0", "A0", "Q1", "A1"]
    assert out["after"] == ["(HANDOVER", "Q2", "A2", "Q3", "A3", "Q4", "A4", "Q9"]
    assert out["big"] == ["(HANDOVER", "Q4", "A4"] == out["huge"]
    assert out["two"] == ["(HANDOVER", "Q0", "A0"], "nothing from before the older handover"
    assert out["keys"] == ["role", "content"], "the server gets role and content only"


def test_when_it_tries_by_itself_and_where_it_may_land():
    out = run("""
      var due = {due: true}, h = talk(3);
      out.may = [C.mayTry(h, due, 0), C.mayTry(h, due, 3), C.mayTry(h, {due: false}, 0), C.mayTry(h, null, 0),
                 C.mayTry(h.concat([ho()], talk(1)), due, 0), C.mayTry(h.concat([ho()], talk(2)), due, 0)];
      out.fits = [C.stillFits(h, h), C.stillFits(h, h.concat(talk(1))), C.stillFits(h, h.concat(talk(2))), C.stillFits(h, h.slice(0, 4)),
                  C.stillFits(h, h.slice(0, 5).concat([{role: 'assistant', content: 'A2'}]))];""")
    assert out["may"] == [True, False, False, False, False, True]
    assert out["fits"] == [True, True, False, False, False], "an edited or regenerated answer is another chat"


def test_a_full_chat_goes_on_from_its_handover():
    out = run("""
      root.answer = {ok: true, content: '(HANDOVER ...)\\n\\nBlue door.', tokens: 9, window: 4000};
      root.chatHist = talk(3); root.isProcessing = true;
      C.context({used: 3300, window: 4000, due: true});
      out.ring = [ids.ctxRing.hidden, ids.ctxRing.sub['.ctx-txt'].textContent];
      await wait(); out.before = root.asked.length;                          // the reply is still running
      root.isProcessing = false; await wait(500);
      out.asked = root.asked; out.hist = root.chatHist.length; out.last = root.chatHist[6]; out.saved = root.saved; out.toasts = root.toasts;
      out.text = ids.messages.all().map(function (e) { return e.textContent || ''; }).join('|');
      out.ring2 = ids.ctxRing.sub['.ctx-txt'].textContent;""")
    assert out["ring"] == [False, "3K of 4K"] and out["before"] == 0
    (url, body), = out["asked"]
    assert url == "/api/chat/compact" and body["auto"] is True and len(body["messages"]) == 7
    assert out["hist"] == 7 and out["last"]["source"] == "handover" and out["saved"] == [[out["last"]]], "added at the end, nothing moved"
    assert "Compacted at" in out["text"] and "Blue door." in out["text"] and "(HANDOVER" not in out["text"]
    assert out["toasts"] == [] and out["ring2"].startswith("4") is False


def test_a_failure_changes_nothing_and_three_are_enough():
    out = run("""
      root.answer = {ok: false, reason: 'failed'}; root.chatHist = talk(3);
      for (var i = 0; i < 5; i++) { C.context({used: 3300, window: 4000, due: true}); await wait(20); }
      out.tries = root.asked.length; out.hist = root.chatHist.length; out.toasts = root.toasts.slice();
      await C.compact(false); out.byhand = root.toasts;
      root.answer = {ok: false, reason: 'voice'}; root.sessionId = 's9'; root.asked = [];
      for (i = 0; i < 5; i++) { C.context({used: 3300, window: 4000, due: true}); await wait(20); }
      out.voice = root.asked.length;""")
    assert out["tries"] == 3 and out["hist"] == 6 and out["toasts"] == []
    assert out["byhand"] == ["Writing the handover", "The handover did not work. The chat is unchanged"]
    assert out["voice"] == 5, "a voice call is a wait, not a failure"


def test_it_is_dropped_when_the_owner_moved_on():
    out = run("""
      var ok = {ok: true, content: '(H)\\n\\nx', window: 4000};
      root.chatHist = talk(3); root.answer = function () { root.sessionId = 'other'; return ok; };
      await C.compact(false); out.other = root.chatHist.length;
      root.answer = function () { root.chatHist = root.chatHist.slice(0, 4); return ok; };
      await C.compact(false); out.edited = [root.chatHist.length, root.toasts.pop()];
      root.chatHist = []; await C.compact(false); out.empty = root.toasts.pop();
      root.isProcessing = true; await C.compact(false); out.busy = root.toasts.pop();""")
    assert out["other"] == 6 and out["edited"] == [4, "The chat changed meanwhile. Try again"]
    assert out["empty"] == "Nothing to compact yet" and out["busy"] == "Wait for the reply to finish"


def test_a_new_chat_from_a_handover_is_saved_with_its_first_message():
    out = run("""
      root.chatHist = talk(3); C.restore(ho('Blue door.'), '2026-12-30T14:32:00.123456', 6);
      out.day = ids.messages.all()[1].textContent;
      btn('Start a new chat from this handover').on.click();
      out.hist = root.chatHist; out.saved0 = root.saved.length; out.head = ids.messages.all()[1].textContent;
      root.saveMessages([{role: 'user', content: 'Go on'}]); root.saveMessages([{role: 'assistant', content: 'Yes'}]);
      out.saved = root.saved;""")
    assert "30" in out["day"] and "14:32" in out["day"].replace("02:32", "14:32")
    assert out["head"] == "Continues from a handover" and out["saved0"] == 0 and len(out["hist"]) == 1
    assert [[m["content"].split("\n")[0] for m in rows] for rows in out["saved"]] == [["(HANDOVER ...)", "Go on"], ["Yes"]]


def test_only_the_newest_handover_can_be_edited_and_the_server_gets_the_whole_row():
    out = run("""
      root.chatHist = talk(2); C.restore(ho('Old.'), null, 4); root.chatHist = root.chatHist.concat(talk(2)); C.restore(ho('New.'), null, 9);
      root._savedRows = [{role: 'user', content: ho('New.').content, source: 'handover'}];
      var dets = ids.messages.all().filter(function (e) { return e.tag === 'details'; }); dets.forEach(function (d) { d.on.toggle(); });
      out.hidden = ids.messages.all().filter(function (e) { return e.textContent === 'Edit'; }).map(function (e) { return e.hidden; });
      btn('Edit').on.click();
      var ta = ids.messages.all().filter(function (e) { return e.tag === 'textarea'; })[0]; out.shown = ta.value; ta.value = ' Red door. ';
      root.answer = {}; btn('Save').on.click(); await wait();
      out.asked = root.asked.slice(); out.row = root.chatHist[9].content; out.mirror = root._savedRows[0].content;
      btn('Edit').on.click(); ta = ids.messages.all().filter(function (e) { return e.tag === 'textarea'; })[0]; ta.value = 'Green';
      root.answer = {status: 500}; btn('Save').on.click(); await wait(); out.after = root.chatHist[9].content;""")
    assert out["hidden"] == [True, False] and out["shown"] == "New."
    assert out["asked"] == [["/api/qchat/session/s1/handover", {"content": "(HANDOVER ...)\n\nRed door."}]]
    assert out["row"] == out["mirror"] == out["after"] == "(HANDOVER ...)\n\nRed door."


def test_the_model_menu_offers_the_lengths():
    out = run("""
      root.answer = {model: 'acme/one', window: 64000, auto: 80000, choice: 64000, cloud: false,
        choices: [{tokens: 12000, first_read_s: 10}, {tokens: 64000, first_read_s: 53}, {tokens: 128000, first_read_s: 107}]};
      await C.loadWindow(); await C.loadWindow();
      out.groups = ids.modelSelect.kids.length; out.opts = ids.modelSelect.kids[0].kids.map(function (o) { return [o.value, o.textContent]; });
      root.asked = [];
      out.pick = [C.pick('window:auto'), C.pick('window:12000'), C.pick('acme/one'), C.pick('')]; await wait();
      out.put = root.asked.filter(function (a) { return a[0] === '/api/config'; });
      out.cloud = [C.choiceLabel({tokens: 1000000, usd: 0.5}, true), C.choiceLabel({tokens: 32000, usd: 0.0022}, true), C.choiceLabel({tokens: 32000}, true)];""")
    assert out["groups"] == 1 and out["opts"] == [["window:auto", "Auto, 80K"], ["window:12000", "12K (first read 10 s)"],
                                                 ["window:64000", "64K (first read 53 s), in use"], ["window:128000", "128K (first read 2 min)"]]
    assert out["pick"] == [True, True, False, False]
    assert [a[1] for a in out["put"]] == [{"chat_context": {"acme/one": "auto"}}, {"chat_context": {"acme/one": 12000}}]
    assert out["cloud"] == ["1M (up to $0.50 a message)", "32K (up to $0.002 a message)", "32K"]


def test_the_page_is_wired():
    assert CHAT.count("if(j.context){ChatCompact.context(j.context)}") == 2, "the send and the regenerate loop"
    assert "concat(ChatCompact.send(hist)):ChatCompact.send(hist)" in CHAT
    assert "msgs=ChatCompact.takeCarry(msgs||[]).map(_rowCopy)" in CHAT and "if(ChatCompact.isHandover(m))r.source=m.source;" in CHAT
    assert "if(ChatCompact.pick(target)){sel.value=prev;_retryAfterSwitch=null;return}" in CHAT
    assert "{name:'compact'," in CHAT and 'id="compactItem"' in CHAT and 'id="ctxRing"' in CHAT
    assert "innerHTML" not in JS.read_text(encoding="utf-8"), "a handover's text is never read as HTML"
