"""Windows' own desktop calls (codec_win.py). What works on text alone runs everywhere; the calls themselves run
on Windows. A machine without a speaker or a screen may answer "not there", but nothing may raise or crash."""
from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import time

import pytest

import codec_portable
import codec_win

windows_only = pytest.mark.skipif(not codec_portable.WINDOWS, reason="Windows' own calls")


@pytest.mark.parametrize("wanted, names, place", [
    ("chrome", ["Microsoft Edge", "Google Chrome"], 1),
    ("Google  Chrome", ["Google Chrome Beta", "google chrome"], 1),       # the same name wins over one that starts with it
    ("word", ["WordPad", "Microsoft Word"], 0),
    ("teams", ["Microsoft Teams (work or school)"], 0),
    ("visual code", ["Visual Studio Code"], 0),
    ("photoshop", ["Photos", "Paint"], -1),
    ("x", ["Xbox"], -1), ("", ["Xbox"], -1), ("chrome", [], -1),
])
def test_which_program_is_meant(wanted, names, place):
    assert codec_win.pick(wanted, names) == place


@pytest.mark.parametrize("url, address", [
    ("https://example.com/a?b=c&d=%20#e", "https://example.com/a?b=c&d=%20#e"),
    (' https://example.com/a b"c^d ', "https://example.com/a%20b%22c%5Ed"),
    ("HTTP://example.com", "HTTP://example.com"),
    ("https://example.com/\u0e44\u0e17\u0e22", "https://example.com/%E0%B9%84%E0%B8%97%E0%B8%A2"),
    ("file:///C:/Windows/System32/calc.exe", ""), ("javascript:alert(1)", ""), ("C:\\Windows\\System32\\calc.exe", ""),
    ("calc.exe", ""), ("\\\\server\\share\\x.exe", ""), ("https://", ""), ("ms-settings:privacy", ""), ("http://[", ""), ("", ""),
])
def test_only_a_web_address_is_opened(url, address):
    assert codec_win.web_address(url) == address


@pytest.mark.skipif(codec_portable.WINDOWS, reason="there these calls work")
def test_off_windows_every_call_says_no_and_nothing_raises(tmp_path):
    w = codec_win
    assert not w.open_url("https://example.com") and not w.open_text("x") and not w.notify("a", "b") and not w.chime()
    assert not w.set_clipboard_text("x") and w.clipboard_text() == "" and w.active_window() == {} and w.switch_to("chrome") == ""
    assert w.volume() is None and not w.mute(True) and w.idle_seconds() == 0.0 and w.memory() == (0, 0) and w.top_processes() == []


@windows_only
def test_an_address_reaches_the_browser_as_one_argument(monkeypatch):
    opened = []
    monkeypatch.setattr(codec_win.os, "startfile", lambda *a: opened.append(a))
    monkeypatch.setattr(codec_win.subprocess, "Popen", lambda argv, **k: opened.append(argv))
    monkeypatch.setattr(codec_win, "program", lambda name: "C:\\b\\" + name if name == "chrome.exe" else "")
    assert codec_win.open_url('https://example.com/" --load-extension=C:\\x')
    assert codec_win.open_url("https://example.com/a b", "Google Chrome")
    assert not codec_win.open_url("https://example.com", "firefox")           # not installed: the caller decides
    assert not codec_win.open_url("https://example.com", "calc")
    assert not codec_win.open_url("C:\\Windows\\System32\\calc.exe")
    assert opened == [("https://example.com/%22%20--load-extension=C:%5Cx",), ["C:\\b\\chrome.exe", "https://example.com/a%20b"]]


@windows_only
def test_only_a_picture_and_a_folder_are_opened_by_windows(monkeypatch, tmp_path):
    opened = []
    monkeypatch.setattr(codec_win.os, "startfile", lambda *a: opened.append(a))
    for name in ("a.png", "a.bat", "a.png.exe"):
        (tmp_path / name).write_bytes(b"x")
    assert codec_win.open_picture(tmp_path / "a.png") and codec_win.open_folder(tmp_path)
    assert not codec_win.open_picture(tmp_path / "a.bat") and not codec_win.open_picture(tmp_path / "a.png.exe")
    assert not codec_win.open_picture(tmp_path / "missing.png") and not codec_win.open_folder(tmp_path / "a.bat")
    assert len(opened) == 2


@windows_only
def test_the_clipboard_gives_back_what_it_took():
    text = "Caf\u00e9 \u0e44\u0e17\u0e22\nsecond line \U0001f600"
    assert codec_win.set_clipboard_text(text) and codec_win.clipboard_text() == text
    assert codec_win.set_clipboard_text("") and codec_win.clipboard_text() == ""


@windows_only
def test_what_a_password_manager_put_on_the_clipboard_is_not_read():
    assert codec_win.set_clipboard_text("made-up-password", private=True)
    there = ctypes.windll.user32.IsClipboardFormatAvailable
    assert there(13) and there(ctypes.windll.user32.RegisterClipboardFormatW("ExcludeClipboardContentFromMonitorProcessing"))
    assert codec_win.clipboard_text() == ""
    assert codec_win.set_clipboard_text("plain") and codec_win.clipboard_text() == "plain"


@windows_only
def test_a_window_is_found_named_and_brought_to_the_front(tmp_path):
    note = tmp_path / "codec-window-test.txt"
    note.write_text("x")
    assert codec_win.open_text(note)
    window = None
    try:
        end = time.monotonic() + 20
        while window is None and time.monotonic() < end:
            window = next((w for _, w in codec_win._windows() if "codec-window-test" in w["title"]), None)
            time.sleep(0.2)
        assert window and window["app"] == "Notepad" and window["path"].casefold().endswith("notepad.exe")
        if codec_win.switch_to("notepad"):                                    # refused where nobody is signed in at a screen
            assert codec_win.active_window()["app"] == "Notepad"
        assert codec_win.switch_to("no such program") == ""
    finally:
        if window:
            subprocess.run(["taskkill", "/F", "/PID", str(window["pid"])], capture_output=True)


@windows_only
def test_what_the_computer_says_about_itself():
    used, total = codec_win.memory()
    assert 0 < used < total and total > 2 ** 30
    assert codec_win.uptime_seconds() > 0 and 0 <= codec_win.idle_seconds() < codec_win.uptime_seconds() + 1
    assert 0 <= codec_win.cpu_percent() <= 100
    assert codec_win.computer()["processor"]
    busy = codec_win.top_processes(3)
    assert len(busy) == 3 and all(p["name"] and 0 <= p["cpu"] <= 100 and p["memory_mb"] >= 0 for p in busy)
    assert codec_win._programs()[os.getpid()].casefold().startswith("python") and codec_win._used(os.getpid())[1] > 2 ** 20
    assert codec_win.program("msedge.exe").casefold().endswith("msedge.exe") and codec_win.program("no-such-program.exe") == ""


@windows_only
def test_a_program_that_works_hard_is_named():
    p = subprocess.Popen([sys.executable, "-c", "while True: pass"])
    try:
        time.sleep(1)
        assert any(row["name"].casefold().startswith("python") and row["cpu"] > 0 for row in codec_win.top_processes(5))
    finally:
        p.kill()


@windows_only
def test_the_start_menu_is_read():
    try:
        names = [name for name, _ in codec_win._start_menu(0)]
    except subprocess.TimeoutExpired:
        pytest.skip("PowerShell did not start in time on this machine")
    assert codec_win.pick("calculator", names) >= 0 or len(names) > 5


@windows_only
def test_sound_screen_and_notices_answer_without_a_crash(tmp_path):
    """In a process of its own: a wrong call into Windows would end the whole test run."""
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import codec_win as w; w._NOTE_S = 1\n"
            "v = w.volume()\n"
            "assert v is None or 0 <= v <= 100\n"
            "assert v is None or w.volume(v) == v\n"
            "for answer in (w.notify('CODEC', 'test'), w.chime(), w.speak('test'), w.mute(False), w.brightness(50),\n"
            "               w.screenshot(sys.argv[2]), w.play_wav(sys.argv[2] + 'none')):\n"
            "    assert isinstance(answer, bool)\n"
            "assert isinstance(w.wifi_name(), str)\n"
            "import time; time.sleep(1.5)\n")
    r = subprocess.run([sys.executable, "-c", code, codec_portable.__file__.rsplit(os.sep, 1)[0], str(tmp_path / "s.png")],
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr[-2000:]
    assert ctypes.sizeof(codec_win._Icon) == 976                              # Windows checks the size before it reads the rest


# ── Stage 2: keys, the line at the bottom of the screen, questions, the icon ─

def _child(code: str, *args, timeout: int = 90):
    """`code` in a process of its own, for the reason above. What it printed."""
    here = codec_portable.__file__.rsplit(os.sep, 1)[0]
    r = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1])\n" + code, here, *args],
                       capture_output=True, text=True, timeout=timeout)
    assert r.returncode == 0, (r.stdout + r.stderr)[-2500:]
    return r.stdout


@windows_only
def test_codecs_keys_are_heard_and_the_program_in_front_does_not_get_them():
    """F8 held and F7 tapped are CODEC's; F9 is not, because nobody takes it; Ctrl+F8 stays the program's."""
    said = _child("""
import threading, time, codec_win as w
from pynput.keyboard import Controller, Key
got = []
threading.Thread(target=lambda: w.follow_keys(lambda k: got.append(('down', k)), lambda k: got.append(('up', k)),
                 lambda k: k in (Key.f7, Key.f8), lambda k: got.append(('tap', k))), daemon=True).start()
time.sleep(2)
def fkeys(): return [(what, k.name) for what, k in list(got) if k in (Key.f7, Key.f8, Key.f9)]
c = Controller()
c.press(Key.f8); time.sleep(.2); c.press(Key.f8); time.sleep(.4); c.release(Key.f8)
c.press(Key.f7); time.sleep(.05); c.release(Key.f7)
c.press(Key.f9); time.sleep(.05); c.release(Key.f9)
time.sleep(.5)
first = fkeys(); got.clear()
with c.pressed(Key.ctrl):
    c.press(Key.f8); time.sleep(.05); c.release(Key.f8)
time.sleep(.5)
print(first); print(fkeys())
""").splitlines()
    if said[0] == "[]":
        pytest.skip("no keyboard reaches a program on this machine")
    assert said[0] == str([("down", "f8"), ("up", "f8"), ("down", "f7"), ("tap", "f7"), ("down", "f9"), ("up", "f9")])
    assert said[1] == "[]", "Ctrl+F8 belongs to the program in front"


@windows_only
def test_a_paste_lands_in_the_field_in_front_while_the_line_is_shown():
    """The text field of another window keeps the keyboard when CODEC's line appears, and Ctrl+V reaches it."""
    said = _child("""
import sys, time, tkinter as tk
sys.path.insert(0, sys.argv[1] + '/scripts')
import codec_paste, codec_win as w, win_ask, threading
root = tk.Tk(); root.title('codec-paste-test'); box = tk.Entry(root, width=60); box.pack()
win_ask.in_front(root); box.focus_force(); root.update()
if w.active_window().get('title') != 'codec-paste-test':
    print('no screen'); sys.exit()
def work():
    pill = w.Pill('Listening', seconds=20); time.sleep(1)
    front.append(w.active_window().get('title')); shown.append(pill.poll())
    w.set_clipboard_text('Gr\\u00fc\\u00dfe, 50% \\u20ac'); codec_paste.paste_clipboard(); time.sleep(.7)
    pill.terminate(); pill.wait(5); shown.append(pill.poll()); root.after(0, root.quit)
front, shown = [], []
threading.Thread(target=work, daemon=True).start()
root.after(30000, root.quit); root.mainloop()
print(ascii([front, shown, box.get()]))
""").strip()
    if said == "no screen":
        pytest.skip("no window comes to the front on this machine")
    assert said == ascii([["codec-paste-test"], [None, 0], "Gr\u00fc\u00dfe, 50% \u20ac"])


@windows_only
def test_one_line_at_a_time_and_it_goes_by_itself():
    _child("""
import time, codec_win as w
first = w.Pill('one', seconds=60); time.sleep(.5)
second = w.Pill('two', '#22c55e', seconds=1)
assert first.wait(5) == 0 and second.poll() is None
assert second.wait(6) == 0
""")


@windows_only
def test_the_question_window_gives_back_what_was_typed():
    said = _child("""
import sys, threading, time, codec_win as w
from pynput.keyboard import Controller, Key
def typist():
    end = time.monotonic() + 30
    while time.monotonic() < end and w.active_window().get('title') != 'CODEC': time.sleep(.2)
    if w.active_window().get('title') != 'CODEC':
        print('no screen', flush=True)
        import os; os._exit(0)
    time.sleep(.5); c = Controller(); c.type('caf\\u00e9 at 9'); c.press(Key.enter); c.release(Key.enter)
threading.Thread(target=typist, daemon=True).start()
print(ascii(w.ask_text('What should CODEC do?')))
""").strip()
    if said == "no screen":
        pytest.skip("no window comes to the front on this machine")
    assert said == ascii("caf\u00e9 at 9")


@windows_only
def test_the_icon_beside_the_clock_starts(tmp_path):
    _child("""
import threading, time, codec_win as w
t = threading.Thread(target=w.tray, args=(sys.argv[2], [('Open CODEC', lambda: None)]), daemon=True)
t.start(); time.sleep(2)
assert t.is_alive(), 'the icon ended'
""", str(tmp_path / "none.ico"))


def test_a_question_goes_in_by_stdin_and_never_on_the_command_line(monkeypatch):
    ran = []
    monkeypatch.setattr(codec_win, "NO_WINDOW", 0)
    monkeypatch.setattr(codec_win, "_quiet", lambda none: lambda f: f)
    monkeypatch.setattr(codec_win.subprocess, "run", lambda cmd, **k: ran.append((cmd, k["input"])) or type("R", (), {"stdout": b"ok\r\n"}))
    assert codec_win._ask("text", 'What? "&calc') == "ok"
    assert ran[0][0][-1] == "text" and ran[0][1] == b'What? "&calc' and "calc" not in " ".join(ran[0][0])


@pytest.mark.parametrize("held", [False, True])
def test_f7_tapped_is_live_dictation_and_held_is_push_to_talk(monkeypatch, held):
    import types
    import importlib.util
    keyboard = types.ModuleType("pynput.keyboard")
    keyboard.Key = type("Key", (), {n: n for n in ("f5", "f7", "cmd_r")})
    pynput = types.ModuleType("pynput")
    pynput.keyboard = keyboard
    for name, mod in {"pynput": pynput, "pynput.keyboard": keyboard, "faster_whisper": None, "pyperclip": types.ModuleType("pyperclip")}.items():
        monkeypatch.setitem(sys.modules, name, mod)
    spec = importlib.util.spec_from_file_location("codec_dictate_keys", os.path.join(os.path.dirname(codec_portable.__file__), "codec_dictate.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    calls, given = [], []
    monkeypatch.setattr(mod, "codec_win", codec_win, raising=False)         # imported on Windows only
    monkeypatch.setattr(codec_win, "follow_keys", lambda *a: given.extend(a))
    monkeypatch.setattr(mod, "on_press", lambda k: calls.append(("press", k)))
    monkeypatch.setattr(mod, "on_release", lambda k: calls.append(("release", k)))
    mod.live_active, mod.cmd_held = False, True
    mod._windows_keys()
    press, release, takes, tap = given
    assert takes("f7") and not takes("f5") and not takes("f8")
    press("f7")
    (release if held else tap)("f7")
    assert calls == [("press", "cmd_r"), ("release", "cmd_r") if held else ("press", "f5")]
    calls.clear()
    mod.live_active = True
    press("f7")
    assert calls == [("press", "f5")], "the next press ends live dictation"


@windows_only
def test_codecs_own_browser_window_is_read_and_used(tmp_path):
    """A real browser: open a page, read it, fill in a field, click, scroll, list the tabs and close the window."""
    _child("""
import http.server, os, sys, threading, time
os.environ['LOCALAPPDATA'] = sys.argv[2]
sys.path.insert(0, os.path.join(sys.argv[1], 'skills'))
import codec_cdp, codec_win
import chrome_click_cdp, chrome_close, chrome_fill, chrome_read, chrome_scroll, chrome_tabs
PAGE = b'''<title>Order page</title><body style="height:9000px"><p id=p>Two tables left</p><input id=guest>
<button onclick="p.textContent='Booked for ' + guest.value">Book now</button>'''
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.send_header('Content-Type', 'text/html'); self.end_headers(); self.wfile.write(PAGE)
    def log_message(self, *a): pass
s = http.server.ThreadingHTTPServer(('127.0.0.1', 0), H)
threading.Thread(target=s.serve_forever, daemon=True).start()
assert chrome_read.run('read') == codec_cdp.NOTHING_OPEN
assert codec_win.open_in_own_browser(f'http://127.0.0.1:{s.server_port}/')
end = time.monotonic() + 45
while time.monotonic() < end and 'Two tables' not in chrome_read.run('read'): time.sleep(.5)
said = chrome_read.run('read this page')
assert 'Order page' in said and 'Two tables left' in said, said
said = chrome_fill.run('fill in guest with ann'); assert said.startswith('Filled'), said
said = chrome_click_cdp.run('click on book now'); time.sleep(.5)
assert 'Booked for ann' in chrome_read.run('read'), said
assert chrome_scroll.run('scroll to bottom') == 'Scrolled to bottom of page'
assert codec_cdp.run_cdp(codec_cdp._quick_eval('window.scrollY')) > 1000
assert 'Order page (in front)' in chrome_tabs.run('list tabs')
assert chrome_close.run('close chrome window') == "Closed CODEC's browser window."
end = time.monotonic() + 20
while time.monotonic() < end and codec_cdp.is_cdp_available(): time.sleep(.3)
assert chrome_tabs.run('list tabs') == codec_cdp.NOTHING_OPEN
""", str(tmp_path))
