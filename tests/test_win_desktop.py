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
    assert codec_win.set_clipboard_text("made-up-password")
    kind = ctypes.windll.user32.RegisterClipboardFormatW("ExcludeClipboardContentFromMonitorProcessing")
    owner = codec_win._hidden_window()
    assert codec_win._open_clipboard(owner)
    handle = codec_win._api("kernel32", "GlobalAlloc", ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t)(2, 4)
    codec_win._api("user32", "SetClipboardData", ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p)(kind, handle)
    codec_win._close_clipboard()
    codec_win._destroy_window(owner)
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
