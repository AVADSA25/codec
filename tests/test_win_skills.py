"""The built-in skills on Windows: which are offered, and what each one asks for and answers there.

Windows is played, so the tests run on the Mac too: codec_win answers from win.answers and notes what it was asked.
The `win` fixture fails a test in which a skill started a program, wrote a text for a Terminal window, or called
codec_win with arguments it does not take. What needs the real Windows is marked windows_only.
"""
from __future__ import annotations

import ctypes.util
import importlib.util
import inspect
import ipaddress
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest
from platform_twins import windows_only

import codec_browser_policy
import codec_config
import codec_dispatch
import codec_keychain
import codec_portable
import codec_sandbox
import codec_skill_registry
import codec_terminal_text
import codec_win
import codec_win_supervisor
import codec_winpaths
from codec_skill_registry import NOT_ON_WINDOWS, WINDOWS_DESCRIPTIONS, SkillRegistry

SKILLS = Path(__file__).resolve().parents[1] / "skills"
# A word that is only right on the Mac.
MAC_WORDS = re.compile(r"\bMac\b|macOS|\bpm2\b|\bMLX\b|Keychain|Spotlight|Terminal window|Finder|AppleScript")

ANSWERS = {
    "active_window": {"app": "Notepad", "title": "plan.txt - Notepad", "pid": 4321, "path": "C:\\Windows\\notepad.exe"},
    "brightness": True, "chime": True, "clipboard_text": "copied text", "cpu_percent": 12.4,
    "memory": (6 * 2**30, 8 * 2**30), "mute": True, "notify": True, "open_picture": True, "open_in_own_browser": True, "open_url": True,
    "program": "", "screenshot": True, "set_clipboard_text": True, "speak": True, "start": "", "switch_to": "", "uptime_seconds": 90061.0,
    "top_processes": [{"name": "chrome", "cpu": 12.5, "memory_mb": 900}, {"name": "python", "cpu": 3.0, "memory_mb": 80}],
    "volume": lambda percent=None: 40 if percent is None else percent, "wifi_name": "Home",
}
NOTHING = {
    "active_window": {}, "brightness": False, "chime": False, "clipboard_text": "", "cpu_percent": None, "memory": (0, 0),
    "mute": False, "notify": False, "open_picture": False, "open_in_own_browser": False, "open_url": False,
    "program": "", "screenshot": False, "set_clipboard_text": False,
    "speak": False, "start": "", "switch_to": "", "uptime_seconds": 0.0, "top_processes": [], "volume": None, "wifi_name": "",
}


def _load(name):
    path = list(sys.path)
    try:
        spec = importlib.util.spec_from_file_location(f"_win_{name}", SKILLS / f"{name}.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.path[:] = path   # some skills put ~/codec-repo first


@pytest.fixture
def win(monkeypatch):
    asked, answers, wrong = [], dict(ANSWERS), []

    def no_program(argv, *a, **k):
        wrong.append(f"started {argv}")
        raise FileNotFoundError(argv)

    def fake(name):
        takes = inspect.signature(getattr(codec_win, name))

        def answer(*a, **k):
            try:
                takes.bind(*a, **k)
            except TypeError as e:
                wrong.append(f"codec_win.{name}: {e}")
            asked.append((name, *a, *k.values()))
            return answers[name](*a, **k) if callable(answers[name]) else answers[name]
        return answer

    monkeypatch.delenv("CODEC_MCP_TRANSPORT", raising=False)   # another test may have loaded codec_mcp_http
    monkeypatch.setattr(codec_portable, "WINDOWS", True)
    monkeypatch.setattr(ctypes.util, "find_library", lambda name: None)     # as on Windows; on Linux it starts gcc and ld
    monkeypatch.setattr(codec_keychain, "get_audit_hmac_secret", lambda: None)      # signing a line may start `security`
    monkeypatch.setattr(subprocess, "run", no_program)
    monkeypatch.setattr(subprocess, "Popen", no_program)
    monkeypatch.setattr(codec_terminal_text, "write_private", lambda *a: wrong.append("wrote a text for a Terminal window"))
    for name in ANSWERS:
        monkeypatch.setattr(codec_win, name, fake(name))
    yield SimpleNamespace(asked=asked, answers=answers)
    assert not wrong


@pytest.fixture
def model(monkeypatch):
    """The language model from Settings, answering model.says. model.calls: which address and model were asked."""
    import codec_llm
    import codec_models
    got = SimpleNamespace(says="bonjour", calls=[], config={"llm_base_url": "https://models.example.com/v1", "llm_model": "some-model"})

    def call(messages, **k):
        got.calls.append((k["base_url"], k["model"]))
        return got.says

    monkeypatch.setattr(codec_llm, "call", call)
    monkeypatch.setattr(codec_models, "_load_config", lambda: got.config)
    return got


@pytest.fixture
def home(monkeypatch, tmp_path):
    """`~` is a temp folder for everything that asks os.path.expanduser."""
    monkeypatch.setattr(os.path, "expanduser", lambda p: str(tmp_path) + p[1:] if str(p)[:2] in ("~", "~/") else p)
    return tmp_path


# ── which skills are there ──────────────────────────────────────────────────

def _registry(monkeypatch, tmp_path, windows, user_dir=None):
    monkeypatch.setattr(codec_portable, "WINDOWS", windows)
    monkeypatch.setattr(codec_skill_registry, "CUSTOM_TRIGGERS_PATH", str(tmp_path / "none.json"))
    registry = SkillRegistry(str(SKILLS), user_dir)
    registry.scan()
    return registry


def test_off_windows_every_skill_is_there_with_its_own_words(monkeypatch, tmp_path):
    mac = _registry(monkeypatch, tmp_path, False)
    assert set(NOT_ON_WINDOWS) | set(WINDOWS_DESCRIPTIONS) <= set(mac.names()), "the lists name real skills"
    assert not set(NOT_ON_WINDOWS) & set(WINDOWS_DESCRIPTIONS)
    assert len(mac.names()) == len([p for p in SKILLS.glob("*.py") if not p.name.startswith("_")])
    for name in mac.names():
        assert mac.get_meta(name) == codec_skill_registry._extract_metadata(mac._paths[name])


def test_a_skill_that_is_not_there_on_windows_is_in_no_list(monkeypatch, tmp_path):
    mac = _registry(monkeypatch, tmp_path, False)
    here = _registry(monkeypatch, tmp_path, True)
    assert set(here.names()) == set(mac.names()) - set(NOT_ON_WINDOWS)
    for name in NOT_ON_WINDOWS:
        assert here.get_meta(name) is None and here.get_triggers(name) == [] and here.load(name) is None
        for phrase in mac.get_triggers(name):
            assert name not in here.match_all_triggers(phrase)
    for name in here.names():
        assert here.get_triggers(name) == mac.get_triggers(name)
        assert not MAC_WORDS.search(here.get_description(name)), name


def test_who_asks_for_a_hidden_skill_by_name_gets_nothing(monkeypatch, tmp_path):
    import codec_mcp
    import routes.palette
    triggers = {n: _registry(monkeypatch, tmp_path, False).get_triggers(n) for n in NOT_ON_WINDOWS}
    monkeypatch.setattr(codec_dispatch, "registry", _registry(monkeypatch, tmp_path, True))
    for name, phrases in triggers.items():
        assert codec_dispatch.feature_module(name) is None
        assert codec_dispatch.run_feature(name, "x", "a test") is None
        for phrase in phrases:
            assert name not in ((codec_dispatch.check_skill(phrase) or {}).get("_all_matches") or [])
    offered = routes.palette.pickable_skills() | routes.palette.auto_extra_skills()
    offered |= {s["name"] for s in routes.palette.mentions()["skills"]}
    assert offered and not offered & set(NOT_ON_WINDOWS)
    tools = []
    monkeypatch.setattr(codec_mcp, "_mcp_registry", SkillRegistry(str(SKILLS)))
    codec_mcp._load_skill_tools_into(SimpleNamespace(tool=lambda: lambda fn: tools.append(fn.__name__)))
    assert tools and not set(tools) & set(NOT_ON_WINDOWS)


def test_the_owners_own_skill_with_a_hidden_name_is_offered(monkeypatch, tmp_path):
    (tmp_path / "mine").mkdir()
    (tmp_path / "mine" / "reminders.py").write_text(
        'SKILL_NAME = "reminders"\nSKILL_DESCRIPTION = "My list on this Mac"\nSKILL_TRIGGERS = ["remind me"]\n'
        'def run(task, app="", ctx=""):\n    return "mine: " + task\n', encoding="utf-8")
    here = _registry(monkeypatch, tmp_path, True, str(tmp_path / "mine"))
    assert here.get_description("reminders") == "My list on this Mac", "what the owner wrote is never reworded"
    assert here.match_all_triggers("remind me") == ["reminders"]
    assert here.run("reminders", "remind me") == "mine: remind me"


def test_every_skill_file_can_be_imported(win, monkeypatch, tmp_path):
    here, seen = _registry(monkeypatch, tmp_path, True), set()
    for path in SKILLS.glob("[!_]*.py"):
        mod = _load(path.stem)
        assert callable(mod.run), path.name
        seen.add(getattr(mod, "SKILL_NAME", path.stem))
    assert seen - set(here.names()) == set(NOT_ON_WINDOWS)


def test_the_skills_page_has_no_mac_note_and_shows_the_voice_badge(monkeypatch, tmp_path):
    import codec_skill_switches
    import routes.skills_page as page
    monkeypatch.setattr(codec_dispatch, "registry", _registry(monkeypatch, tmp_path, True))
    monkeypatch.setattr(codec_config, "CONFIG_PATH", str(tmp_path / "config.json"))
    monkeypatch.setitem(codec_skill_switches._CACHE, "stamp", None)
    monkeypatch.setattr(page, "GOOGLE_TOKEN", str(tmp_path / "google_token.json"))
    monkeypatch.setattr(page, "_keys", lambda: {"serper": False, "pexels": False})
    seen = page.catalog()
    assert seen["permissions_note"] == ""
    assert not {s["name"] for s in seen["skills"]} & set(NOT_ON_WINDOWS)
    assert any(s["paths"]["voice"] for s in seen["skills"])
    assert "Mac" not in seen["groups"] and {s["group"] for s in seen["skills"]} <= set(seen["groups"])
    assert next(s for s in seen["skills"] if s["name"] == "app_switch")["group"] == "PC"


# ── the sandbox ─────────────────────────────────────────────────────────────

def test_the_sandbox_refuses_before_it_writes_or_starts_anything(win, monkeypatch, tmp_path):
    mine = tmp_path / "mine"
    mine.mkdir()
    (mine / "marker.py").write_text(
        'SKILL_NAME = "marker"\nSKILL_TRIGGERS = ["mark it"]\n'
        'def run(task, app="", ctx=""):\n    raise SystemExit("this must never run")\n', encoding="utf-8")
    for name in ("SANDBOX_PROFILE_PATH", "SKILL_OUTPUT_DIR", "_CODEC_DIR"):
        monkeypatch.setattr(codec_sandbox, name, str(tmp_path / "state" / name))
    said = "Running this needs a sandbox that CODEC does not have on Windows yet."
    assert codec_sandbox.run_skill_sandboxed(str(mine / "marker.py"), "x") == (False, said)
    registry = _registry(monkeypatch, tmp_path, True, str(mine))
    assert registry.run("marker", "x", sandboxed=True) == said
    monkeypatch.setitem(sys.modules, "codec_sandbox", None)   # the import fails: still not run in the open
    assert registry.run("marker", "x", sandboxed=True) == said
    assert not registry.is_loaded("marker") and sorted(os.listdir(tmp_path)) == ["mine"]


def test_running_code_says_it_is_not_there(win):
    assert _load("terminal").run("run ls") == "Running a terminal command is not available on Windows yet."


# ── one answer each ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("skill, task, answers, asked, said", [
    ("active_window", "", {}, [("active_window",)],
     '{"app": "Notepad", "bundle_id": "", "window_title": "plan.txt - Notepad"}'),
    ("app_switch", "switch to chrome", {"switch_to": "Google Chrome"}, [("switch_to", "chrome")], "Switched to Google Chrome."),
    ("app_switch", "switch to chrome", {"start": lambda name: "Google Chrome" if name == "Google Chrome" else ""},
     [("switch_to", "chrome"), ("switch_to", "Google Chrome"), ("start", "chrome"), ("start", "Google Chrome")],
     "Opening Google Chrome."),
    ("app_switch", "open example.com in chrome", {}, [("open_url", "https://example.com", "Google Chrome")],
     "Opened https://example.com in Google Chrome."),
    ("app_switch", "open time magazine in edge", {}, [("open_url", "https://time.com", "Microsoft Edge")],
     "Opened https://time.com in Microsoft Edge."),
    ("app_switch", "open example.com", {"open_url": lambda url, browser="": not browser},
     [("open_url", "https://example.com", "Safari"), ("open_url", "https://example.com")],
     "Opened https://example.com in your browser."),
    ("brightness", "set brightness to 70", {}, [("brightness", 70)], "Brightness set to 70%"),
    ("brightness", "max brightness", {}, [("brightness", 100)], "Brightness set to 100%"),
    ("music", "play music", {"start": "Spotify"}, [("switch_to", "Spotify"), ("start", "Spotify")],
     "Spotify is open. Press play there: controlling the player is not available on Windows yet."),
    ("music", "pause music", {}, [], "CODEC cannot control the music player on Windows yet, nor see what is playing. "
                                     "Say \"play music\" to open Spotify."),
    ("process_manager", "top processes", {}, [("top_processes",)],
     "Top 2 processes by CPU:\n\u2022 chrome \u2014 CPU: 12.5% MEM: 900 MB\n\u2022 python \u2014 CPU: 3.0% MEM: 80 MB\n"),
    ("process_manager", "quit chrome", {}, [],
     "Ending a program is not available on Windows yet. Task Manager does it: press Ctrl+Shift+Esc."),
    ("tts_say", "say All done", {}, [("speak", "All done")], "Speaking: All done"),
    ("volume", "volume up", {}, [("volume",), ("volume", 55), ("mute", False)], "Volume up to 55%."),
    ("volume", "volume down", {}, [("volume",), ("volume", 25)], "Volume down to 25%."),
    ("volume", "set volume to 130", {}, [("volume",), ("volume", 100), ("mute", False)], "Volume set to 100%."),
    ("volume", "max volume", {}, [("volume",), ("volume", 100), ("mute", False)], "Volume set to 100%."),
    ("volume", "mute", {}, [("mute", True)], "Muted."),
    ("volume", "unmute", {}, [("mute", False)], "Unmuted."),
    ("volume", "brightness up", {}, [], 'Say how bright, for example "set brightness to 70".'),
    ("json_formatter", "format json", {"clipboard_text": ' {"a":1} '},
     [("clipboard_text",), ("set_clipboard_text", '{\n  "a": 1\n}')],
     "JSON is valid. Formatted and copied to clipboard (12 chars)."),
    ("google_keep", "google keep", {}, [], "Google Keep does not let other programs read its notes. "
                                           "CODEC has its own: just say \"my notes\" or \"save a note\"."),
])
def test_what_a_skill_asks_windows_for_and_answers(win, skill, task, answers, asked, said):
    win.answers.update(answers)
    assert _load(skill).run(task) == said
    assert win.asked == asked


@pytest.mark.parametrize("skill, task, said", [
    ("active_window", "", '{"error": "no window is in front"}'),
    ("app_switch", "switch to chrome", None),              # None: the next skill or the model takes over, as on the Mac
    ("app_switch", "open example.com", None),
    ("brightness", "set brightness to 70", "The brightness could not be changed. Most outside screens do not let a program "
                                           "do it: use the buttons on the screen."),
    ("music", "play music", "Spotify could not be opened. Is it installed?"),
    ("process_manager", "top processes", "Windows did not say which programs are running. Try again."),
    ("tts_say", "say All done", "Windows could not speak it. Check that a speaker is connected."),
    ("volume", "volume up", "The volume could not be changed. Check that a speaker is connected."),
    ("volume", "mute", "The volume could not be changed. Check that a speaker is connected."),
    ("volume", "unmute", "The volume could not be changed. Check that a speaker is connected."),
    ("json_formatter", "format json", "Clipboard is empty. Copy some JSON first."),
    ("password_generator", "generate a password", "The new password could not be put on the clipboard, so it is not used. Try again."),
])
def test_when_windows_gives_nothing_the_answer_says_so(win, skill, task, said):
    win.answers.update(NOTHING)
    assert _load(skill).run(task) == said


def test_formatted_json_that_did_not_reach_the_clipboard_is_not_called_copied(win):
    win.answers.update(clipboard_text='{"a": 1}', set_clipboard_text=False)
    assert "could not be put on the clipboard" in _load("json_formatter").run("format json")


def test_a_password_goes_to_the_clipboard_and_never_into_the_answer(win):
    said = _load("password_generator").run("generate a password 20")
    [(name, password, private)] = win.asked
    assert name == "set_clipboard_text" and len(password) == 20 and private is True
    assert said == "Password generated (20 chars) and copied to clipboard." and password not in said


def test_speaking_does_not_wait_for_the_last_word(win):
    done = threading.Event()
    win.answers["speak"] = lambda text: done.wait(20)
    try:
        assert _load("tts_say").run("say a very long text") == "Speaking: a very long text"
    finally:
        done.set()


# ── the browser ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("skill, task, url, said", [
    ("chrome_open", "open github.com", "https://github.com", "Opened https://github.com in {}."),
    ("chrome_search", "search google for red shoes", "https://www.google.com/search?q=red+shoes",
     "Searching Google for: red shoes"),
])
def test_an_address_is_checked_before_a_browser_opens_it(win, monkeypatch, skill, task, url, said):
    checked = []
    monkeypatch.setattr(codec_browser_policy, "check_url", lambda u, who: checked.append((u, who)) or (True, ""))
    run = _load(skill).run
    assert run(task) == said.format("CODEC's browser window") and checked == [(url, skill)]
    assert win.asked == [("open_in_own_browser", url)]
    win.answers["open_in_own_browser"] = False                    # neither Chrome nor Edge: the user's own browser
    assert run(task) == said.format("your browser") and win.asked[1:] == [("open_in_own_browser", url), ("open_url", url)]
    win.answers["open_url"] = False
    assert run(task) == "The browser could not be opened."
    win.asked.clear()
    monkeypatch.setattr(codec_browser_policy, "check_url", lambda u, who: (False, "not that page"))
    assert run(task) == "not that page" and win.asked == []


def test_an_empty_tab_opens_only_when_asked_for(win):
    run = _load("chrome_open").run
    assert run("open a new tab") == "Opened a new tab in CODEC's browser window."
    assert run("where do you go when it rains") is None
    assert win.asked == [("open_in_own_browser", "https://www.google.com")]


@pytest.fixture
def window(win, monkeypatch):
    """CODEC's browser window with three tabs."""
    import codec_cdp
    tabs = [{"id": "A", "type": "page", "title": "Red shoes", "url": "https://shop.example/red"},
            {"id": "B", "type": "page", "title": "Mail", "url": "https://mail.example"},
            {"id": "C", "type": "page", "title": "News", "url": "https://news.example"}]
    did = []

    def ask(path):
        did.append(path) if path else None
        return SimpleNamespace(json=lambda: [*tabs, {"id": "W", "type": "service_worker"}], raise_for_status=lambda: None)
    monkeypatch.setattr(codec_cdp, "_ask_window", ask)
    return SimpleNamespace(did=did, tabs=tabs)


@pytest.mark.parametrize("skill, task, did", [
    ("chrome_close", "close this tab", ["/close/A"]), ("chrome_close", "close all tabs", ["/close/B", "/close/C"]),
    ("chrome_close", "quit chrome", ["/close/A", "/close/B", "/close/C"]), ("chrome_close", "close window", ["/close/A", "/close/B", "/close/C"]),
    ("chrome_automate", "close everything", ["/close/A", "/close/B", "/close/C"]),
    ("chrome_tabs", "switch to tab mail", ["/activate/B"]), ("chrome_tabs", "switch to tab bank", []), ("chrome_tabs", "list tabs", [])])
def test_tabs_are_listed_closed_and_brought_to_the_front(window, skill, task, did):
    said = _load(skill).run(task)
    assert window.did == did and not MAC_WORDS.search(said)
    if task == "list tabs":
        assert "1. Red shoes (in front)\n2. Mail\n3. News" in said


@pytest.mark.parametrize("skill, task", [
    ("chrome_read", "read this page"), ("chrome_scroll", "scroll down"), ("chrome_extract", "extract links"), ("chrome_tabs", "list tabs"),
    ("chrome_fill", "fill in name with Ann"), ("chrome_close", "close tab"), ("chrome_automate", "close everything")])
def test_a_closed_window_is_said_in_one_sentence(window, skill, task):
    import codec_cdp
    window.tabs.clear()
    assert _load(skill).run(task) == codec_cdp.NOTHING_OPEN


def test_a_set_of_tabs_opens_only_when_every_address_may(win, monkeypatch):
    monkeypatch.setattr(codec_browser_policy, "check_url", lambda u, who: (True, ""))
    assert _load("chrome_automate").run("research mode").startswith("Opened 3 research tabs")
    assert len(win.asked) == 1 and win.asked[0][0] == "open_in_own_browser" and len(win.asked[0]) == 4
    monkeypatch.setattr(codec_browser_policy, "check_url", lambda u, who: ("news" not in u, "not that page"))
    assert _load("chrome_automate").run("research mode") == "not that page" and len(win.asked) == 1


def test_the_screen_is_read_by_the_connected_model(win, monkeypatch):
    import codec_vision
    kept = []
    win.answers["screenshot"] = lambda path: Path(path).write_bytes(b"picture") and True
    monkeypatch.setattr(codec_vision, "describe_sync", lambda b64, q, **k: kept.append(b64) or "A calendar.")
    run = _load("screenshot_text").run
    assert run("read my screen") == "A calendar." and kept == ["cGljdHVyZQ=="] and not Path(win.asked[0][1]).exists()
    monkeypatch.setattr(codec_vision, "describe_sync", lambda *a, **k: "")
    assert "cannot look at pictures" in run("read my screen")
    win.answers["screenshot"] = False
    assert "locked" in run("read my screen")


# ── files and the clipboard ─────────────────────────────────────────────────

@pytest.fixture
def folders(win, home, monkeypatch):
    monkeypatch.setattr(codec_portable, "is_link", os.path.islink)
    monkeypatch.setattr(codec_winpaths, "known_folder", lambda name: str(home / "OneDrive" / name))
    for name in ("Documents", "Desktop", "Downloads"):
        (home / "OneDrive" / name).mkdir(parents=True)
    (home / "Projects").mkdir()
    return home


def test_a_file_is_found_in_the_users_own_folders(folders):
    deep = folders / "OneDrive" / "Documents" / "2026" / "spring"
    deep.mkdir(parents=True)
    for path in (deep / "Budget Plan.xlsx", folders / "OneDrive" / "Desktop" / "budget.txt", folders / "Projects" / "budget-app",
                 folders / "OneDrive" / "Documents" / ".budget-lock", folders / "budget outside.txt"):
        path.write_text("x")
    (folders / "OneDrive" / "Documents" / ".hidden").mkdir()
    (folders / "OneDrive" / "Documents" / ".hidden" / "budget.txt").write_text("x")
    said = _load("file_search").run("find file budget on my pc")
    head, *paths = said.split("\n")
    assert head == "Found 3 files matching 'budget':"
    assert set(paths) == {f"`{p}`" for p in (deep / "Budget Plan.xlsx", folders / "OneDrive" / "Desktop" / "budget.txt",
                                             folders / "Projects" / "budget-app")}


def test_a_search_that_found_nothing_says_where_it_looked(folders):
    assert _load("file_search").run("find file budget") == (
        "No files found matching 'budget' in Documents, Desktop, Downloads and Projects.")


def test_a_search_stops_at_twelve_files_and_at_its_time_limit(folders, monkeypatch):
    mod = _load("file_search")
    for i in range(20):
        (folders / "Projects" / f"note{i}.txt").write_text("x")
    assert mod._search_windows("note")[1] is False and len(mod._search_windows("note")[0]) == 12
    assert mod._search_windows("note", seconds=-1) == ([], True)
    monkeypatch.setattr(mod, "_search_windows", lambda query: ([], True))
    assert mod.run("find file note").endswith("The search stopped after 5 seconds, before it had looked everywhere.")


def test_a_bracket_in_a_name_is_only_a_bracket(folders):
    (folders / "Projects" / "list [old].txt").write_text("x")
    (folders / "Projects" / "list old.txt").write_text("x")
    assert _load("file_search")._search_windows("[old]") == ([str(folders / "Projects" / "list [old].txt")], False)


@windows_only
def test_a_hidden_file_and_a_folder_behind_a_junction_are_left_out(monkeypatch, tmp_path):
    import _winapi
    import ctypes
    places = {name: tmp_path / name for name in ("Documents", "Desktop", "Downloads")}
    for place in places.values():
        place.mkdir()
    monkeypatch.setattr(codec_winpaths, "known_folder", lambda name: str(places[name]))
    monkeypatch.setattr(os.path, "expanduser", lambda p: str(tmp_path / "nobody"))
    (tmp_path / "far").mkdir()
    for path in (places["Desktop"] / "budget.txt", places["Desktop"] / "budget hidden.txt", tmp_path / "far" / "budget far.txt"):
        path.write_text("x")
    assert ctypes.windll.kernel32.SetFileAttributesW(str(places["Desktop"] / "budget hidden.txt"), 2)
    _winapi.CreateJunction(str(tmp_path / "far"), str(places["Documents"] / "link"))
    assert _load("file_search")._search_windows("budget") == ([str(places["Desktop"] / "budget.txt")], False)


def test_the_clipboard_history_is_the_answer(win, monkeypatch, tmp_path):
    mod = _load("clipboard")
    monkeypatch.setattr(mod, "DB", str(tmp_path / "clipboard.db"))
    monkeypatch.setattr(tempfile, "NamedTemporaryFile", None)   # the Mac's TextEdit window needs one
    assert mod.run("show clipboard").endswith("copied text\n")
    win.answers["clipboard_text"] = ""
    assert "copied text" in mod.run("show clipboard"), "an empty clipboard keeps the history"
    assert os.listdir(tmp_path) == ["clipboard.db"]


def test_the_address_on_the_clipboard_is_read_through_windows(win):
    win.answers["clipboard_text"] = "https://example.com/a"
    assert _load("clipboard_url_fetch")._read_clipboard() == "https://example.com/a"


def test_a_qr_code_opens_as_a_picture(win, monkeypatch, tmp_path):
    pytest.importorskip("qrcode")
    mod = _load("qr_generator")
    monkeypatch.setattr(mod.tempfile, "gettempdir", lambda: str(tmp_path))
    said = mod.run("qr code for https://example.com")
    assert said.startswith("QR code generated for: ") and "\n" not in said
    assert win.asked == [("open_picture", str(tmp_path / "codec_qr.png"))]
    os.remove(tmp_path / "codec_qr.png")
    (tmp_path / "codec_qr.png").mkdir()            # it cannot be written over, as when a viewer holds it open
    mod.run("qr code for https://example.com")
    second = win.asked[-1][1]
    assert second != str(tmp_path / "codec_qr.png") and Path(second).read_bytes().startswith(b"\x89PNG")
    win.answers["open_picture"] = False
    assert "It could not be shown. The picture is here: `" in mod.run("qr code for https://example.com")


# ── this computer ───────────────────────────────────────────────────────────

def test_the_state_of_the_computer(win):
    mod = _load("system_info")
    first, rest = mod.run("system info").split(" | Memory: ")
    assert first == "Uptime: 1d 1h 1m"
    assert re.fullmatch(r"6(\.0)? GB used of 8(\.0)? GB \| Disk: \S+ \S+ used of \S+ \S+ \(\d+% full\) \| CPU: 12%", rest)
    win.answers.update(NOTHING)
    assert mod.run("system info").startswith("Disk: "), "what Windows did not say is left out"


def test_the_network(win, monkeypatch):
    mod = _load("network_info")
    assert mod._own_ipv4() == "" or ipaddress.ip_address(mod._own_ipv4()).version == 4
    monkeypatch.setattr(mod, "_own_ipv4", lambda: "192.0.2.10")
    monkeypatch.setattr(mod.requests, "get", lambda *a, **k: SimpleNamespace(text="203.0.113.7"))
    assert mod.run("my ip") == "Local IP: 192.0.2.10\nPublic IP: 203.0.113.7\nWiFi: Home"
    win.answers["wifi_name"] = ""
    assert "WiFi: no name (not connected, or location access is off in Windows' privacy settings)" in mod.run("my ip")


def _tailscale(monkeypatch, mod, states):
    """Tailscale's program, which prints the next of `states` for each status question."""
    ran = []

    def run(argv, **k):
        ran.append(argv[1:])
        return SimpleNamespace(stdout=states.pop(0) if argv[1] == "status" else "", stderr="", returncode=0)
    monkeypatch.setattr(mod.subprocess, "run", run)
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    return ran


def test_tailscale(win, monkeypatch, tmp_path):
    mod = _load("tailscale")
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    monkeypatch.setattr(mod.shutil, "which", lambda name: None)
    assert mod.run("tailscale status") == "Tailscale is not installed on this PC."
    usual = tmp_path / "Tailscale" / "tailscale.exe"
    usual.parent.mkdir()
    usual.write_bytes(b"x")
    assert mod._cli() == str(usual)
    win.answers["program"] = "C:\\Tailscale\\tailscale.exe"
    assert mod._cli() == "C:\\Tailscale\\tailscale.exe"
    on = json.dumps({"BackendState": "Running", "Peer": {"a": {"Online": True}, "b": {}}})
    ran = _tailscale(monkeypatch, mod, ['{"BackendState": "Stopped"}', on])
    assert mod.run("turn on tailscale") == "Tailscale is on. 1 of 2 other devices online."
    assert ran == [["status", "--json"], ["up"], ["status", "--json"]]
    _tailscale(monkeypatch, mod, ["", ""])
    win.asked.clear()
    assert mod.run("tailscale status") == "Tailscale is not answering. Open the Tailscale app on the PC."
    assert ("start", "Tailscale") in win.asked


def test_the_lights_are_asked_directly_and_never_through_a_relay(win, monkeypatch):
    mod = _load("philips_hue")
    import requests
    sent = []

    def put(url, json=None, timeout=None):
        sent.append((url, json))
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: [{"success": {}}])
    monkeypatch.setattr(mod, "_load_config", lambda: ("192.0.2.5", "made-up"))
    monkeypatch.setattr(mod, "_try_rediscover", lambda: None)
    monkeypatch.setattr(mod.requests, "put", put)
    assert mod.run("turn all lights off") == "Set all lights to off."
    assert sent == [("http://192.0.2.5/api/made-up/groups/0/action", {"on": False})]

    def refused(*a, **k):
        raise requests.ConnectionError("no route")
    monkeypatch.setattr(mod.requests, "put", refused)
    assert mod.run("turn all lights off").startswith("Could not reach Hue Bridge at 192.0.2.5.")


def test_the_lights_setup_text_fits_the_computer(monkeypatch):
    mod = _load("philips_hue")
    monkeypatch.setattr(codec_portable, "WINDOWS", True)
    here = mod._setup_message()
    monkeypatch.setattr(codec_portable, "WINDOWS", False)
    mac = mod._setup_message()
    assert "Invoke-RestMethod -Method Post" in here and "`%USERPROFILE%\\.codec\\config.json`" in here and "curl" not in here
    assert "   curl -X POST http://<bridge-ip>/api -d '{\"devicetype\":\"codec#device\"}'\n" in mac
    assert "4. Save both values in ~/.codec/config.json:\n" in mac


def test_the_health_check_asks_for_what_codec_has_there(win, home, monkeypatch):
    asked = []
    status = {"http://127.0.0.1:8090/api/health": None, "https://models.example.com/v1/models": 401}

    def urlopen(url, timeout=None):
        asked.append(url)
        if status[url]:
            raise HTTPError(url, status[url], "", {}, None)
        return SimpleNamespace(close=lambda: None)
    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    services = [{"name": n, "pm2_env": {"status": s}} for n, s in (
        ("codec-dashboard", "online"), ("codec-observer", "online"), ("codec-autopilot", "errored"), ("codec-telegram", "stopped"))]
    monkeypatch.setattr(codec_win_supervisor, "jlist", lambda: services)
    config = home / "config.json"
    monkeypatch.setattr(codec_config, "CONFIG_PATH", str(config))
    (home / ".codec").mkdir()
    with sqlite3.connect(home / ".codec" / "memory.db") as db:
        db.execute("CREATE TABLE conversations (id INTEGER)")
        db.executemany("INSERT INTO conversations VALUES (?)", [(1,), (2,)])
    db.close()
    run = _load("health_check").run
    assert "[ISSUE] chat_address: not set yet (Settings > Language model)" in run() and len(asked) == 1
    config.write_text('{"llm_base_url": "https://models.example.com/v1/"}')
    assert run() == ("CODEC Health Check: 4/5 services healthy\n\n  [OK] dashboard: OK\n  [OK] chat_address: OK\n"
                     "  [OK] memory_db: OK (2 conversations)\n  [OK] codec-observer: OK\n  [ISSUE] codec-autopilot: errored")
    status["https://models.example.com/v1/models"] = 503
    assert "[ISSUE] chat_address: DOWN (HTTP 503)" in run()
    assert not any(port in " ".join(asked) for port in ("8083", "8084", "8085"))


# ── timers ──────────────────────────────────────────────────────────────────

def test_a_timer_rings_notifies_and_speaks(win, monkeypatch):
    timers = []

    class Timer:
        def __init__(self, seconds, ring, args):
            timers.append((seconds, ring, args))

        def start(self):
            assert self.daemon

    monkeypatch.setattr(threading, "Timer", Timer)
    run = _load("timer").run
    assert run("set a timer for 2 minutes") == "Timer set for 2 minutes."
    assert run("set a timer") is None
    [(seconds, ring, args)] = timers
    assert seconds == 120 and win.asked == []
    ring(*args)
    assert win.asked == [("chime", 2), ("notify", "CODEC", "Timer: 2 minutes is up!"), ("speak", "Your 2 minutes timer is done.")]


def test_a_pomodoro_is_over_when_it_rang_even_without_a_speaker(win, monkeypatch, tmp_path):
    mod = _load("pomodoro")

    class Now:                       # the thread, run at once
        def __init__(self, target, daemon):
            self.start = target
    monkeypatch.setattr(mod, "_STATE_FILE", str(tmp_path / "pomodoro.json"))
    monkeypatch.setattr(mod.threading, "Thread", Now)
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    win.answers.update(NOTHING)
    assert mod.run("start a pomodoro 25") == "Pomodoro started: 25 minutes. I will alert you when it is time for a break."
    assert win.asked == [("chime",), ("notify", "CODEC", "Pomodoro complete! Take a break.")]
    assert mod.run("pomodoro status") == "No pomodoro is running." and not (tmp_path / "pomodoro.json").exists()


# ── what CODEC keeps itself ─────────────────────────────────────────────────

def test_notes_are_codecs_own_and_apple_notes_is_not_there(win, monkeypatch):
    import codec_notes
    saved = []
    monkeypatch.setattr(codec_notes, "create", lambda body, **k: saved.append(body) or {"id": "0" * 12, "title": body})
    run = _load("notes").run
    said = 'Apple Notes is not available on Windows. Say "save a note" in CODEC itself to keep one in Tasks > Notes.'
    assert run("save an apple note: buy lemons") == said and run("show my apple notes") == said and saved == []
    run("save a note: buy lemons")
    assert saved == ["buy lemons"]
    monkeypatch.setenv("CODEC_MCP_TRANSPORT", "http")          # a claude.ai call never reaches the owner's notes
    assert run("save a note: buy pears") == said and saved == ["buy lemons"]


def test_memory_search_lists_what_it_found_in_the_answer(win, monkeypatch):
    mod = _load("memory_search")
    monkeypatch.setattr(mod, "_search_all", lambda query, limit=15, unread=None: [
        {"source": "CHAT", "timestamp": "2026-12-01T09:30:00", "role": "user", "content": "the blue\nfolder"}])
    assert mod.run("search my memory for folder") == (
        "Found 1 results for 'folder' across all CODEC history.\n\n- 2026-12-01 09:30 CHAT, USER: the blue folder")


def test_the_observer_says_what_to_do_there(win, monkeypatch, tmp_path):
    mod = _load("observer_recall")
    monkeypatch.setattr(mod, "_BUFFER_PATH", str(tmp_path / "buffer.json"))
    assert 'Say "service status"' in mod.run("what was I doing")
    (tmp_path / "buffer.json").write_text('{"entries": [{"timestamp": "2026-12-01T09:30:00+00:00"}], "updated": ""}')
    said = mod.run("what was I doing")
    assert "Stop CODEC in the Start menu" in said and not MAC_WORDS.search(said)


def test_the_dashboard_is_asked_at_its_number_not_as_localhost(win, monkeypatch):
    asked = []

    def urlopen(request, timeout=None):
        asked.append(request.full_url)
        return SimpleNamespace(read=lambda: b'{"count": 3}')
    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    monkeypatch.setattr("codec_keychain.get_internal_token", lambda: "made-up")
    assert _load("notification_reader").run("count") == "You have 3 unread notification(s)."
    assert asked == ["http://127.0.0.1:8090/api/notifications/count"]


# ── skills that ask a language model ────────────────────────────────────────

NO_MODEL = "CODEC has no model yet. Enter its server address and its name in Settings, under Language model."


def test_translate_asks_the_model_from_settings(win, model):
    run = _load("translate").run
    assert run("translate hello to french") == "hello -> bonjour"
    model.says = "\u3053\u3093\u306b\u3061\u306f\nkonnichiwa\ngood day"
    said = run("translate hello to japanese")
    assert "\u3053\u3093\u306b\u3061\u306f" in said and "Pronunciation: konnichiwa" in said and "Literal: good day" in said
    assert model.calls == [("https://models.example.com/v1", "some-model")] * 2
    model.config = {"llm_model": "some-model"}
    assert run("translate hello to french") == NO_MODEL and len(model.calls) == 2


def test_facts_are_read_with_the_model_from_settings(win, model, monkeypatch):
    mod = _load("fact_extract")
    model.says = '["The office is in Lyon"]'
    monkeypatch.setattr(mod, "_save", lambda fact, origin="derived": True)
    assert mod.run("Our new office is in Lyon since March.") == "Saved 1/1 facts:\n  1. The office is in Lyon"
    assert model.calls == [("https://models.example.com/v1", "some-model")]
    model.config = {}
    assert mod.run("Our new office is in Lyon since March.") == f"LLM extraction failed: {NO_MODEL}" and len(model.calls) == 1


def test_compare_does_not_call_the_model_from_settings_local(win, monkeypatch):
    mod = _load("compare")
    monkeypatch.setattr(mod, "compare", lambda prompt, blind=False: {"prompt": prompt, "results": [
        {"tier": "local", "ok": True, "response": "Paris", "elapsed_ms": 12, "model": "some-model"}]})
    said = mod.run("compare models: capital of France")
    assert said.startswith("Only one model is connected") and said.endswith("### some-model  (12ms)\nParis")
    assert "`%USERPROFILE%\\.codec\\config.json`" in said and "local" not in said


NEW_SKILL = ('SKILL_NAME = "moon_age"\nSKILL_DESCRIPTION = "Say how old the moon is"\nSKILL_TRIGGERS = ["moon age"]\n\n'
             'def run(task, app="", ctx=""):\n    return "old"\n')


def test_a_new_skill_is_put_up_for_review_and_not_tried_out(win, model, monkeypatch, tmp_path):
    mod = _load("create_skill")
    model.says = NEW_SKILL
    sent = []

    def post(url, json=None, headers=None, timeout=None):
        sent.append((url, json["filename"], headers["x-internal-token"]))
        return SimpleNamespace(status_code=200, json=lambda: {"review_id": "r1"})
    monkeypatch.setattr(mod, "SKILLS_DIR", str(tmp_path))
    monkeypatch.setattr(mod.requests, "post", post)
    monkeypatch.setattr(codec_config, "get_llm_api_key", lambda: "")
    monkeypatch.setattr("codec_keychain.get_internal_token", lambda: "made-up")
    assert "staged for review (ID: r1)" in mod.run("create a skill that says how old the moon is")
    assert sent == [("http://127.0.0.1:8090/api/skill/review", "moon_age.py", "made-up")] and os.listdir(tmp_path) == []


def test_a_forged_skill_says_how_to_get_it_running(win, model, monkeypatch, tmp_path):
    mod = _load("skill_forge")
    model.says = NEW_SKILL
    monkeypatch.setattr(mod, "SKILLS_DIR", str(tmp_path))
    monkeypatch.setattr(codec_config, "get_llm_api_key", lambda: "")
    assert mod.run("forge this into a skill: print('the moon is old')") == (
        f"Skill 'moon_age' forged and saved to `{tmp_path / 'moon_age.py'}`. "
        "Choose Stop CODEC in the Start menu, then open CODEC again to use it.")
    registry = _registry(monkeypatch, tmp_path, True, str(tmp_path))
    assert registry.run("moon_age", "moon age") == "old", "after a restart the skill is there"


# ── on Windows itself ───────────────────────────────────────────────────────

@windows_only
def test_the_reading_skills_work_with_the_real_windows():
    json.loads(_load("active_window").run())
    assert re.search(r"Memory: .+ used of .+ \| Disk: .+% full\)", _load("system_info").run("system info"))
    assert _load("process_manager").run("top processes").startswith("Top ")
    started = time.monotonic()
    assert _load("file_search").run("find file codec-no-such-file").startswith("No files found matching")
    assert time.monotonic() - started < 30
