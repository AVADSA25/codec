"""The pages on Windows (docs/WINDOWS-PORT-DESIGN.md): what CODEC does not have there yet is neither shown nor
offered, and the Mac's pages stay as they are.

The server marks a Windows page (codec_words.page), codec.css hides what has the class `mac-only` there, and the
scripts ask for the mark. So all of it is checked on any computer, for Windows and for the Mac side by side.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest

import codec_portable
import codec_words

REPO = Path(__file__).resolve().parent.parent
PAGES = {n: (REPO / f"codec_{n}.html").read_text(encoding="utf-8")
         for n in ("auth", "auto", "chat", "cortex", "dashboard", "tasks", "vibe", "voice")}
JS = {n: (REPO / "static" / f"{n}.js").read_text(encoding="utf-8")
      for n in ("auto", "codec-shell", "vibe-agent", "vibe-projects")}
MARKED = "document.documentElement.dataset.os === 'windows'"

NODE = shutil.which("node")
node = pytest.mark.skipif(NODE is None, reason="node not installed")
both = pytest.mark.parametrize("windows", [False, True], ids=["mac", "windows"])


def run(script: str):
    """The JSON a script prints in Node. It goes in by stdin: a command line on Windows holds 32,767 characters."""
    out = subprocess.run([NODE, "-"], input=script, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert out.returncode == 0, out.stderr[-2000:]
    return json.loads(out.stdout)


def part(text: str, start: str, end: str) -> str:
    at = text.index(start)
    return text[at:text.index(end, at)]


def as_sent(text: str, windows: bool) -> str:
    """A page or a script as the server sends it."""
    return codec_words.windows(text) if windows else text


# ── the one rule ──

def test_one_rule_hides_a_part_and_only_on_a_marked_page():
    css = (REPO / "static" / "codec.css").read_text(encoding="utf-8")
    assert 'html[data-os="windows"] .mac-only { display: none !important; }' in css
    assert css.count(".mac-only") == 1, "on the Mac the class has no rule, so nothing changes there"
    for name, page in PAGES.items():
        assert 'href="/static/codec.css' in page, name
        assert not re.search(r"\.mac-only\s*[{,]", page), name


@pytest.mark.parametrize("name", PAGES)
def test_the_server_marks_a_page_on_windows_only(monkeypatch, name):
    monkeypatch.setattr(codec_portable, "WINDOWS", False)
    assert codec_words.page(PAGES[name]) is PAGES[name]
    assert 'data-os="' not in PAGES[name], "only the server says it"
    monkeypatch.setattr(codec_portable, "WINDOWS", True)
    assert re.search(r"<html[^>]*>", codec_words.page(PAGES[name])).group(0).startswith('<html data-os="windows"')


def test_a_script_asks_the_mark_and_never_the_browser():
    """He opens CODEC on Windows from a phone too, and CODEC on the Mac from a Windows PC."""
    for text in list(PAGES.values()) + list(JS.values()):
        for line in re.findall(r"^.*\bWINDOWS\s*=[^=].*$", text, re.M):
            assert "dataset" in line and "os" in line and "navigator" not in line, line


# ── what a page's own HTML still shows and offers ──

class Seen(HTMLParser):
    """The words and the buttons of a page's own HTML on Windows, without the parts that are `mac-only`."""
    EMPTY = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}

    def __init__(self, page: str):
        super().__init__()
        self.open, self.words, self.starts = [], [], []
        self.feed(codec_words.windows(page))

    def handle_starttag(self, tag, attrs):
        a = {k: v or "" for k, v in attrs}
        gone = "mac-only" in a.get("class", "").split() or tag in ("script", "style") or any(g for _, g in self.open)
        if not gone:
            self.words += [a[k] for k in ("title", "aria-label", "placeholder", "alt") if a.get(k)]
            self.starts += [a[k] for k in ("onclick", "href") if a.get(k)]
        if tag not in self.EMPTY:
            self.open.append((tag, gone))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in self.EMPTY:
            self.open.pop()

    def handle_endtag(self, tag):
        for i in range(len(self.open) - 1, -1, -1):
            if self.open[i][0] == tag:
                del self.open[i:]
                break

    def handle_data(self, data):
        if data.strip() and not (self.open and self.open[-1][1]):
            self.words.append(" ".join(data.split()))


NOT_THERE = re.compile(r"authenticate\(|toggle(Vibe)?Mic|toggleCall|startVoiceCall|startLiveChat|takeScreenshot|takeServerPhoto|"
                       r"snapFromPip|toggleWebcamPip|pickWorkingFolder|chooseMode\('image'\)|showTab\('security'\)|/voice\b|"
                       r"voiceReplies|wakeWord|dictation|x-apple")


@pytest.mark.parametrize("name", PAGES)
def test_no_button_starts_what_windows_does_not_have(name):
    seen = Seen(PAGES[name])
    assert [s for s in seen.starts if NOT_THERE.search(s)] == []
    assert name == "voice" or seen.starts, "the parser saw the page"


# A word that is still in the HTML, and why nobody reads it.
SAID_ELSEWHERE = {
    "vibe": {"ON THIS MAC",                     # runDialog() writes it
             "Close screenshot"},               # the button of a picture that is open
    "dashboard": {"Search past chats and voice",  # the page's script writes it
                  "Close screenshot"},
    "voice": {"CODEC — Voice Call",             # the page's title; the page says that calls are not there yet
              "Tap to start voice call", "Close screenshot"},
}


@pytest.mark.parametrize("name", PAGES)
def test_no_word_speaks_of_the_mac_or_of_what_is_not_there(name):
    left = re.compile(r"\b(mac|macos|touch id|windows hello|imessage|keychain|finder|system settings|pm2|webcam|screenshots?|voice|"
                      r"dictat\w+|whisper|hotkeys?|wake word|spotify|now playing)\b", re.I)
    page = PAGES[name]
    if name == "dashboard":     # the Security tab has no button there: only an approval card of Gate opens it
        page = page.replace(part(page, '<div class="panel" id="panel-security">', "<style>"), "")
    assert {w for w in Seen(page).words if left.search(w)} <= SAID_ELSEWHERE.get(name, set())


@pytest.mark.parametrize("name, marks", {
    "auth": ['id="touchidSection"', 'id="remoteNote"'],
    "auto": ['id="autoCall"', 'id="autoMic"'],
    "chat": ['id="folderBtn"', 'id="modeImageBtn"', 'id="micBtn"', 'id="voiceCallBtn"', 'id="webcamPip"', "takeScreenshot()\"", "takeServerPhoto()\"",
             'data-act="speak" title'],
    "cortex": ['id="activity-feed"'],
    "dashboard": ['id="setupKeys"', 'id="updateBanner"', 'id="subnav-security"', 'data-tile="now_playing"', 'data-tile="music_pause"',
                  'data-tile="music_resume"', 'data-tile="screenshot"', 'aria-labelledby="connOutsideH"', 'id="connPermsNote"', 'id="connPerms"',
                  'id="voiceSection"', 'id="micBtn"', "startLiveChat()\"", 'id="webcamPip"', 'data-act="replay">Replay'],
    "tasks": ['id="webcamPip"'],
    "vibe": ['id="vibeMic"', 'id="vibeFolder"', 'id="webcamPip"'],
    "voice": ['id="avatarWrap"', 'id="chatLink"', 'id="modeRow"', 'id="callBtn"', 'class="transcript-wrap', 'id="micRow"', 'id="webcamPip"'],
}.items())
def test_the_parts_that_go_carry_the_class(name, marks):
    page = PAGES[name]
    for mark in marks:
        assert page.count(mark) == 1, mark
        at = page.index(mark)
        assert re.search(r'class="[^"]*\bmac-only\b', page[page.rindex("<", 0, at):page.index(">", at) + 1]), mark


def test_the_parts_a_script_builds_carry_the_class():
    home, cortex = PAGES["dashboard"], PAGES["cortex"]
    assert '<div class="mcp-card mac-only"><div class="mcp-card-main"><div class="mcp-card-top"><span class="mcp-name">iMessage</span>' in home
    assert re.search(r'<div class="stat-card mac-only"><div class="stat-val">\' \+ \(status\.config\.tts_engine', home)
    for name in ("Voice", "STT", "Wake", "TTS"):
        assert f'<div class="setting-row mac-only"><b>{name}</b>' in cortex
    assert '<div class="setting-row"><b>LLM</b>' in cortex


# ── signing in ──

@node
@both
def test_the_sign_in_page_opens_at_the_pin(windows):
    script = as_sent(part(PAGES["auth"], "async function checkAvailability() {", "\ncheckAvailability();") + "\n"
                     + part(PAGES["auth"], "function setupPasskey(check) {", "\n}\n") + "\n}", windows)
    got = run("""
const els = {}, asked = [], window = {}; let focused = null;      // a browser that knows no passkeys
const document = { documentElement: { dataset: %s }, getElementById: id => els[id] = els[id] || { style: {}, textContent: '', focus() { focused = id; } } };
const fetch = async url => { asked.push(url); return { json: async () => url === '/api/auth/check'
  ? { touchid_available: true, pin_available: true, method: 'touchID' } : { totp_enabled: true } }; };
function setupPinInputs() {}
%s
checkAvailability().then(() => console.log(JSON.stringify({ asked, focused, finger: els.touchidSection && els.touchidSection.style.display,
  or: els.divider && els.divider.style.display, pin: els.pinSection.style.display, status: els.status ? els.status.textContent : '' })));
""" % ('{ os: "windows" }' if windows else "{}", script))
    assert got.pop("asked") == ["/api/auth/check", "/api/auth/status"], "the finger is only read when its button is pressed"
    assert got == ({"focused": "pin1", "finger": "none", "pin": "block", "status": ""} if windows else
                   {"focused": None, "or": "flex", "pin": "block", "status": "Touch ID ready"})


# ── the shell: sidebar, phone tabs, side panel, palette, read aloud ──

def test_the_shell_leaves_out_voice_dictation_and_the_cameras():
    shell = JS["codec-shell"]
    assert "{ id: 'voice', href: '/voice', label: 'Voice', icon: 'voice', cls: ' mac-only' }" in shell
    assert shell.count("cls: ' mac-only'") == 1 and shell.count("(n.cls || '')") == 2, "sidebar and phone tabs"
    for button in ("voiceBtn", "wakeBtn", "dictBtn", "screenBtn", "photoBtn", "camBtn"):
        assert f'<button type="button" class="sp-item mac-only" id="{button}"' in shell
    assert re.search(r"function speak\(text, opts\) \{\n    if \(WINDOWS\) return false;", shell)


def _jsdom() -> bool:
    return NODE is not None and subprocess.run([NODE, "-e", "require.resolve('jsdom')"], cwd=REPO, capture_output=True,
                                               env=os.environ.copy(), timeout=60).returncode == 0


@pytest.mark.skipif(not _jsdom(), reason="node with jsdom not resolvable (set NODE_PATH)")
@both
def test_the_shell_on_a_page(windows):
    harness = r"""
const { JSDOM } = require('jsdom');
const dom = new JSDOM('<!doctype html><html%s><head></head><body><script src="/static/codec-shell.js" data-page="tasks" data-title="Tasks"></script>' +
  '<main class="cs-main"></main></body></html>', { runScripts: 'outside-only', pretendToBeVisual: true, url: 'http://localhost/tasks' });
const w = dom.window, d = w.document;
w.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {}, addListener() {} });
w.fetch = () => Promise.resolve({ ok: false, status: 404, json: () => Promise.resolve({}) });
w.HTMLElement.prototype.scrollIntoView = () => {};
w.eval(%s);
const shown = sel => Array.from(d.querySelectorAll(sel)).filter(e => !(d.documentElement.dataset.os === 'windows' && e.closest('.mac-only')));
const said = sel => shown(sel).map(e => e.textContent.trim());
setTimeout(() => {
  w.CodecShell.palette();
  console.log(JSON.stringify({ side: said('.cs-nav a'), tabs: said('#csTabs a'), panel: shown('.sp-item').map(e => e.id).filter(Boolean),
    palette: said('.cs-pal-item .cs-pal-name'), spoke: w.CodecShell.speech.speak('Hello there.') }));
  process.exit(0);
}, 80);
""" % (' data-os="windows"' if windows else "", json.dumps(as_sent(JS["codec-shell"], windows)))
    got = run(harness)
    voice = [] if windows else ["Voice"]
    assert got["side"] == ["Today", "Chat", *voice, "Vibe", "Tasks", "Auto"]
    assert got["tabs"][:-1] == ["Today", "Chat", *voice, "Tasks"] and got["tabs"][-1].startswith("Inbox")
    assert ("Voice" in got["palette"]) is not windows and "Chat" in got["palette"]
    assert got["spoke"] is not windows
    assert {"voiceBtn", "wakeBtn", "dictBtn", "screenBtn", "photoBtn", "camBtn"} & set(got["panel"]) == \
        (set() if windows else {"voiceBtn", "wakeBtn", "dictBtn", "screenBtn", "photoBtn", "camBtn"})


# ── Settings ──

@node
@both
def test_settings_offers_what_the_computer_has(windows):
    page = as_sent(PAGES["dashboard"], windows)
    got = run("""
var WINDOWS = %s, box = {}, document = { getElementById: function () { return box; } };
function same(s) { return s; }
var escHtml = same, escAttr = same, loadHotkeyPresets = same, loadVibeDoctor = same, loadModelFit = same;
%s
var cfg = {}, all = [];
SETTINGS_SCHEMA.forEach(function (s) {
  cfg[s.sec] = {};
  all.push(s.title);
  s.fields.forEach(function (f) { cfg[s.sec][f.k] = f.c === 'select' ? f.opts[0][0] : ''; all.push(f.label); });
});
if (WINDOWS) cfg.llm.llm_provider = 'custom';
renderSettings(cfg);
console.log(JSON.stringify({ all: all, html: box.innerHTML }));
""" % (json.dumps(windows), part(page, "// P-029: the keys codec.py can hear", "// P-029: the keyboard presets")))
    html = got["html"]
    titles = re.findall(r'<div class="settings-title">([^<]*)</div>', html)
    labels = re.findall(r'class="setting-label"[^>]*>([^<]*)<', html)
    if not windows:
        assert set(got["all"]) <= set(titles + labels), "every section and every field, as before"
        assert '<option value="mlx" selected>This Mac (MLX)</option>' in html and '<option value="macos_say">macOS voice</option>' in html
        assert {"Best model for this Mac", "Keyboard preset", "Check"} <= set(labels)
        return
    assert titles == ["Identity", "Language model", "Vision", "Authentication", "Shift report", "Observer",
                      "Morning briefing sources", "Questions", "Step budget", "Vibe"]
    assert {"Provider", "Server address", "API key", "Require login", "Hour", "Watch what I am working on", "Steps per run"} <= set(labels)
    assert not {"Read text on screen", "Reminders", "Voice steps per request", "Let the agent ask to run commands", "Keyboard preset", "Check"} & set(labels)
    assert not re.search(r"\bMac\b|macOS|MLX|Touch ID|Best model|screen text|local", html, re.I)
    assert '<option value="custom" selected>Custom server</option>' in html
    assert ">Where replies come from.<" in html, "the Mac's sentence says that one choice keeps everything on the computer"


@node
@both
def test_the_button_switches_name_only_buttons_that_are_there(windows):
    page = PAGES["dashboard"]
    got = run("""
var WINDOWS = %s, box = {}, document = { getElementById: function () { return box; } };
function _getUIPrefs() { return {}; }
%s
%s
%s
renderUIToggles();
console.log(JSON.stringify(box.innerHTML));
""" % (json.dumps(windows), part(page, "function _offered(x)", "\n"), part(page, "var _uiFeatures = {", "function _getUIPrefs"),
       part(page, "function renderUIToggles() {", "function toggleUIFeature")))
    groups = re.findall(r'ui-toggle-group-title">([^<]*)<', got)
    rows = re.findall(r'ui-toggle-label">([^<]*)<', got)
    not_there = [r for r in rows if re.search(r"screenshot|webcam|voice|mic |transcript|nudge", r, re.I)]
    if windows:
        assert groups == ["Global", "Dashboard", "Chat", "Tasks"] and not_there == []
    else:
        assert groups == ["Global", "Dashboard", "Chat", "Voice", "Tasks"] and len(not_there) == 8
    assert "Inbox in the sidebar and tab bar" in rows and "Heartbeat tab" in rows


def test_home_says_how_windows_restarts_codec():
    home = PAGES["dashboard"]
    assert home.count("Choose Stop CODEC in the Start menu, then open CODEC again to apply.") == 2
    for toast in ("'Triggers saved. Restart CODEC (F13 off/on) to apply.'", "'Reset to defaults. Restart CODEC (F13 off/on) to apply.'"):
        assert f"else showToast({toast});" in home, "the Mac's own words, in the Mac's branch"
    assert "if (WINDOWS) document.getElementById('memQuery').placeholder = 'Search past chats';" in home
    perms = part(home, "async function loadConnPerms() {", "\n}\n")
    assert perms.index(MARKED) < perms.index("_connJSON("), "the list of the Mac's permissions is not asked for"
    assert "textContent = 'Check this PC';" in perms
    usage = part(home, "async function loadUsage() {", "\n}\n")
    assert usage.count("the local model") == 1 and "windows ? 'the model you connected' : 'the local model'" in usage


# ── Chat, Auto, Tasks ──

def test_chat_says_nothing_about_a_model_of_its_own_on_windows():
    chat = PAGES["chat"]
    assert "_showRms=(mode==='research'&&crew==='deep_research'&&!WINDOWS);" in chat
    assert "if(crew==='deep_research'&&!WINDOWS){" in chat, "the picked research model is not sent either"
    assert chat.count("a local-model glitch") == chat.count("(WINDOWS?'a model glitch':'a local-model glitch')") == 2
    assert "(WINDOWS?'Register':'Serve one with Cookbook, or register')+' a cloud model" in chat
    assert "if(WINDOWS)document.getElementById('modelSelect').title='Model';" in chat


@node
def test_autos_card_names_the_model_a_build_runs_on():
    logic = part(JS["auto"], "// logic: begin\n", "// logic: end")
    ask = "{kind: 'vibe', title: 'Tips', task: 'a tip page'}"
    got = run(logic + f"\nconsole.log(JSON.stringify([LOGIC.card({ask}, []), LOGIC.card({ask}, [], ''), LOGIC.card({ask}, [], 'the model you connected')]));")
    assert got[0] == got[1] and got[0]["body"].endswith("A new project on this Mac, with the local model. It can take several minutes.")
    assert got[2]["body"].endswith("A new project on this Mac, with the model you connected. It can take several minutes.")
    assert f"{MARKED} ? 'the model you connected' : ''" in JS["auto"]


def test_tasks_names_the_mail_that_is_counted_and_opens_folders_at_this_computer_only():
    tasks = PAGES["tasks"]
    assert f"meta += {MARKED} ? ' | Gmail' : ' | macOS Mail inbox';" in tasks
    assert f"[{MARKED} ? 'Waiting for the model' : 'Waiting for the local model', 'warn']" in tasks
    near = part(tasks, "var near = ", ";")
    assert near.split() == (f"var near = {MARKED} ? /Windows NT/.test(navigator.userAgent) : /Macintosh/.test(navigator.userAgent) "
                            "&& !(navigator.maxTouchPoints > 1)").split()


# ── the voice page ──

def test_the_voice_page_says_one_sentence_and_starts_no_call():
    page = PAGES["voice"]
    assert "if (WINDOWS) document.getElementById('statusLabel').textContent = 'Voice calls are not available on Windows yet. Please use Chat.';" in page
    start = part(page, "function startCall() {", "\n    }\n")
    assert start.split("\n")[1].strip() == "if (WINDOWS) return;", "before the microphone and the socket"


# ── the map ──

@node
@both
def test_the_map_shows_the_parts_that_run(windows):
    page = as_sent(PAGES["cortex"], windows)
    got = run("""
var document = { documentElement: { dataset: %s } };
%s
%s
console.log(JSON.stringify({ nodes: NODES, edges: EDGES, zones: ZONES.map(function (z) { return z.label; }), products: PRODUCTS,
  unknown: WINDOWS ? NOT_YET.concat(Object.keys(THERE)) : [] }));
""" % ('{ os: "windows" }' if windows else "{}", part(page, "var NODES = [", "// ── P2.15: escaping"),
       part(page, "var PRODUCTS = [", "function switchView(")))
    ids = {n["id"] for n in got["nodes"]}
    assert all(e["from"] in ids and e["to"] in ids for e in got["edges"]), "no line to a part that is not shown"
    names = [p["name"] for p in got["products"]]
    if not windows:
        assert ids == set(re.findall(r"^  \{id:'(\w+)'", PAGES["cortex"], re.M)) and len(ids) == 36
        assert "Ears" in got["zones"] and "Mouth" in got["zones"] and all(p.get("details") for p in got["products"])
        return
    assert set(got["unknown"]) <= set(re.findall(r"^  \{id:'(\w+)'", PAGES["cortex"], re.M)), "a part was renamed"
    assert {"dashboard", "chat", "vibe", "memory", "scheduler", "project", "telegram", "observer", "mcp", "heartbeat"} <= ids
    assert not {"whisper", "kokoro", "wake", "f13", "f16", "f18", "imessage", "screenshot", "voice_ws", "watcher", "watchdog"} & ids
    assert "Ears" not in got["zones"] and "Mouth" not in got["zones"]
    assert names == ["CODEC Chat", "CODEC Vibe", "CODEC Overview"] and not any("details" in p for p in got["products"])
    said = " ".join([n["label"] + " " + n["info"] for n in got["nodes"] if n["id"] != "audit"]
                    + [f"{p['subtitle']} {p['desc']} {' '.join(p['features'])}" for p in got["products"]])
    assert not re.search(r"\bMac\b|macOS|Qwen|Kokoro|Whisper|tkinter|PM2|iMessage|AppleScript|run it|activity feed|MLX", said, re.I)


# ── Vibe ──

def test_the_run_dialog_offers_the_server_only_and_says_the_servers_sentence():
    page, project = PAGES["vibe"], JS["vibe-projects"]
    assert '<label class="rd-opt mac-only"><input type="radio" name="rmode" value="run">' in page
    said = re.search(r'<p class="rd-note" id="rdWinNote" hidden>([^<]*)\.</p>', page).group(1)
    assert said in (REPO / "codec_vibe_runner.py").read_text(encoding="utf-8"), "one sentence, on the page and from the server"
    dialog = part(project, "function runDialog() {", "function closeRun() {")
    assert "var mode = WINDOWS ? 'serve' : opts.mode === 'run'" in dialog
    assert "if (WINDOWS) { d.querySelector('h2').textContent = 'ON THIS PC'; $('rdWinNote').hidden = false; }" in dialog


@node
def test_a_windows_folder_path_goes_to_the_server_as_typed():
    at = JS["vibe-projects"].index("  function attachRequest(")
    attach = JS["vibe-projects"][at:JS["vibe-projects"].index("\n  }\n", at) + 5]
    paths = ["C:\\Users\\you\\Projects\\my-app", "~\\Projects\\my-app", '"C:\\Users\\you\\My App"', "D:/work/app", "   "]
    got = run(f"{attach}\nconsole.log(JSON.stringify({json.dumps(paths)}.map(p => [attachRequest(p, false, true), attachRequest(p, false)])));")
    for path, (there, _here) in zip(paths[:4], got):
        assert there == {"body": {"path": path, "folder_notes": False}}, "the server reads it and says what is wrong with it"
    assert got[4][0]["error"] == "Type the folder's path, for example C:\\Users\\you\\Projects\\my-app."
    assert [here.get("error") for _there, here in got] == ["Type the full path, starting with / or ~/.", None] + \
        ["Type the full path, starting with / or ~/."] * 2 + ["Type the folder's path, for example ~/Projects/my-app."]


@node
@both
def test_the_agents_card_on_both_computers(windows):
    code = as_sent(JS["vibe-agent"], windows)
    asks = part(code, "var WINDOWS = ", ";")
    assert asks == "var WINDOWS = typeof document !== 'undefined' && (document.documentElement || { dataset: {} }).dataset.os === 'windows'"
    start = {"type": "start", "goal": "Add a form", "model": {"kind": "local", "label": "llm.example.com" if windows else "Local", "id": "org/some-model"}}
    away = {**start, "can_run": False}
    cloud = {"cloud": {"label": "Big one", "ready": True}}
    got = run(f"""
{code.replace(asks, f"var WINDOWS = {json.dumps(windows)}")}
var A = module.exports, r = A.newRun('p1');
function notes(ev) {{ return A.applyEvent(A.newRun('p1'), ev).filter(function (x) {{ return x.t === 'note'; }}).map(function (x) {{ return x.text; }}); }}
A.applyEvent(r, {json.dumps(start)});
console.log(JSON.stringify({{ here: notes({json.dumps(start)}), away: notes({json.dumps(away)}), model: A.modelText(r),
  chips: A.afterRunChips(['index.html', 'test_app.py'], '').map(function (c) {{ return c.mode; }}),
  models: (function (said) {{ A.runCommand({{ name: 'model', arg: '' }}, {{ say: function (m) {{ said.push(m); }} }}, {{}}, {json.dumps(cloud)}, 'local'); return said; }})([]) }}));
""")
    assert got["here"] == [], "a run started at the computer: the engine's own note says it, once"
    if windows:
        note = got["away"][0]
        engine = re.sub(r'"\s*\n\s*"', "", (REPO / "codec_vibe_agent.py").read_text(encoding="utf-8"))
        assert note.startswith("Commands do not run on Windows yet") and f'"{note}"' in engine, "the engine's words"
        assert got["model"] == "llm.example.com: some-model" and got["chips"] == ["serve"]
        assert got["models"] == ["Model for the next message: Your model.\n/model local - the model you connected\n"
                                 "/model cloud - Big one (you are asked before anything is sent)"]
    else:
        assert got["away"] == ["Commands are off for this run: it was started away from this Mac."]
        assert got["model"] == "Local: some-model" and got["chips"] == ["run", "serve"]
        assert got["models"] == ["Model for the next message: Local model.\n/model local - this Mac\n"
                                 "/model cloud - Big one (you are asked before anything is sent)"]
