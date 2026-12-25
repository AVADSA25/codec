"""Windows' own desktop calls. On the Mac, CODEC uses osascript, open, pbpaste, afplay and say for these.

A caller keeps its Mac code and asks here inside `if codec_portable.WINDOWS:`. The module can be imported
anywhere, its calls work on Windows only. Standard library only (Pillow for the one screenshot).
Nothing here raises: a call that does not work answers False, None, "", {} or [], and logs the error's
type, never a title, an address or a text. A value that comes from outside goes to a program as one
argument or as an environment variable, never as a part of a command line or of a PowerShell script.
docs/WINDOWS-PORT-DESIGN.md
"""
from __future__ import annotations

import ctypes
import functools
import json
import logging
import ntpath
import os
import re
import subprocess
import tempfile
import threading
import time
import urllib.parse
import uuid
from ctypes import wintypes

log = logging.getLogger("codec.win")

NO_WINDOW = 0x08000000                       # CREATE_NO_WINDOW: a helper program opens no black window
BROWSERS = {"chrome": "chrome.exe", "google chrome": "chrome.exe", "edge": "msedge.exe", "microsoft edge": "msedge.exe",
            "firefox": "firefox.exe", "brave": "brave.exe", "brave browser": "brave.exe"}
_NOTE_S = 8                                  # how long a notification's icon stays, so Windows can show it


def _quiet(default):
    """A call that fails answers `default` (called when it is a type) and logs why, without any content."""
    def wrap(fn):
        @functools.wraps(fn)
        def call(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except Exception as e:
                log.warning("%s did not work: %s", fn.__name__, type(e).__name__)
                return default() if callable(default) else default
        return call
    return wrap


@functools.lru_cache(maxsize=None)
def _api(dll: str, name: str, restype, *argtypes):
    fn = getattr(ctypes.WinDLL(dll, use_last_error=True), name)
    fn.restype, fn.argtypes = restype, argtypes
    return fn


def _powershell(script: str, *, timeout: float = 30, **values) -> str:
    """The output of one of the fixed scripts below. `values` reach it as $env:CODEC_<NAME>."""
    program = os.path.join(os.environ.get("SystemRoot", "C:\\Windows"), "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    env = {**os.environ, **{f"CODEC_{k.upper()}": str(v) for k, v in values.items()}}
    r = subprocess.run([program, "-NoProfile", "-NonInteractive", "-Command",
                        "$ErrorActionPreference='Stop'; [Console]::OutputEncoding=[Text.Encoding]::UTF8; " + script],
                       capture_output=True, timeout=timeout, env=env, creationflags=NO_WINDOW)
    if r.returncode:
        raise RuntimeError("PowerShell")
    return r.stdout.decode("utf-8", "replace").strip()


# ── Open something ───────────────────────────────────────────────────────────

def web_address(url: str) -> str:
    """`url` with everything but a web address's own characters written as %XX, or "" when it is no web address."""
    url = url.strip()
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return ""
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return ""
    return urllib.parse.quote(url, safe=":/?#[]@!$&'()*+,;=%-._~")


@_quiet("")
def program(name: str) -> str:
    """Where an installed program is, by file name ("chrome.exe"), from Windows' own list. "" when it is not there."""
    import winreg
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            path = winreg.QueryValue(hive, "SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\App Paths\\" + ntpath.basename(name))
        except OSError:
            continue
        path = os.path.expandvars(path.strip('"'))
        if os.path.isfile(path):
            return path
    return ""


@_quiet(False)
def open_url(url: str, browser: str = "") -> bool:
    """Open a web address in the user's browser, or in the named one (a key of BROWSERS) when it is installed."""
    address = web_address(url)
    if not address:
        return False
    if browser:
        path = program(BROWSERS.get(browser.casefold(), ""))
        if not path:
            return False
        subprocess.Popen([path, address], close_fds=True)
    else:
        os.startfile(address)
    return True


@_quiet(False)
def open_text(path) -> bool:
    """Show a text file in Notepad, whatever its name ends with: it is never run."""
    subprocess.Popen([os.path.join(os.environ.get("SystemRoot", "C:\\Windows"), "System32", "notepad.exe"), os.path.abspath(path)],
                     close_fds=True)
    return True


@_quiet(False)
def open_picture(path) -> bool:
    """Show a picture in the user's picture viewer. Only a file that is one by its name: others could be programs."""
    if os.path.splitext(path)[1].casefold() not in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp") or not os.path.isfile(path):
        return False
    os.startfile(os.path.abspath(path))
    return True


@_quiet(False)
def open_folder(path) -> bool:
    """Show a folder in File Explorer."""
    if not os.path.isdir(path):
        return False
    os.startfile(os.path.abspath(path), "explore")
    return True


# ── Windows and programs ─────────────────────────────────────────────────────

@_quiet("")
def _path_of(pid: int) -> str:
    handle = _api("kernel32", "OpenProcess", wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)(0x1000, False, pid)
    if not handle:
        return ""
    try:
        size = wintypes.DWORD(32768)
        text = ctypes.create_unicode_buffer(size.value)
        ask = _api("kernel32", "QueryFullProcessImageNameW", wintypes.BOOL, wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                   ctypes.POINTER(wintypes.DWORD))
        return text.value if ask(handle, 0, text, ctypes.byref(size)) else ""
    finally:
        _api("kernel32", "CloseHandle", wintypes.BOOL, wintypes.HANDLE)(handle)


@functools.lru_cache(maxsize=256)
def _app_name(path: str) -> str:
    """The name a program gives itself ("Google Chrome"), else its file name without .exe."""
    plain = ntpath.splitext(ntpath.basename(path))[0]
    try:
        size = _api("version", "GetFileVersionInfoSizeW", wintypes.DWORD, wintypes.LPCWSTR, ctypes.c_void_p)(path, None)
        data = ctypes.create_string_buffer(size)
        read = _api("version", "GetFileVersionInfoW", wintypes.BOOL, wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p)
        find = _api("version", "VerQueryValueW", wintypes.BOOL, ctypes.c_void_p, wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p),
                    ctypes.POINTER(wintypes.UINT))
        where, length = ctypes.c_void_p(), wintypes.UINT()
        if not size or not read(path, 0, size, data) or not find(data, "\\VarFileInfo\\Translation", ctypes.byref(where), ctypes.byref(length)):
            return plain
        language, page = ctypes.cast(where, ctypes.POINTER(wintypes.WORD))[0:2]
        key = f"\\StringFileInfo\\{language:04x}{page:04x}\\FileDescription"
        if find(data, key, ctypes.byref(where), ctypes.byref(length)) and length.value:
            return ctypes.wstring_at(where).strip() or plain
    except (OSError, ValueError):
        pass
    return plain


def _window(hwnd) -> dict:
    title = ctypes.create_unicode_buffer(1024)
    _api("user32", "GetWindowTextW", ctypes.c_int, wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)(hwnd, title, 1024)
    pid = wintypes.DWORD()
    _api("user32", "GetWindowThreadProcessId", wintypes.DWORD, wintypes.HWND, ctypes.POINTER(wintypes.DWORD))(hwnd, ctypes.byref(pid))
    path = _path_of(pid.value)
    return {"app": _app_name(path) if path else "", "title": title.value, "pid": pid.value, "path": path}


@_quiet(dict)
def active_window() -> dict:
    """{"app", "title", "pid", "path"} of the window in front, {} when there is none."""
    hwnd = _api("user32", "GetForegroundWindow", wintypes.HWND)()
    return _window(hwnd) if hwnd else {}


def _windows() -> list:
    """(handle, window) for every window with a title that the user can see, the front one first."""
    found = []
    cloaked = _api("dwmapi", "DwmGetWindowAttribute", ctypes.c_long, wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD)
    visible = _api("user32", "IsWindowVisible", wintypes.BOOL, wintypes.HWND)
    each = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def look(hwnd, _):
        hidden = wintypes.DWORD()
        cloaked(hwnd, 14, ctypes.byref(hidden), 4)      # DWMWA_CLOAKED: a Store program that sleeps in the background
        if visible(hwnd) and not hidden.value:
            window = _window(hwnd)
            if window["title"]:
                found.append((hwnd, window))
        return True
    _api("user32", "EnumWindows", wintypes.BOOL, each, wintypes.LPARAM)(each(look), 0)
    return found


def pick(wanted: str, names: list) -> int:
    """The place in `names` of the one meant by `wanted`: the same, one that starts with it, one with all its words. -1: none."""
    want = " ".join(wanted.casefold().split())
    if len(want) < 2:
        return -1
    low = [" ".join(n.casefold().split()) for n in names]
    words = set(want.split())
    for fits in (lambda n: n == want, lambda n: n.startswith(want), lambda n: words <= set(re.split(r"[^\w]+", n))):
        for i, name in enumerate(low):
            if fits(name):
                return i
    return -1


@_quiet("")
def switch_to(name: str) -> str:
    """Bring a program that has a window to the front. The program's name, or "" when none fits."""
    windows = _windows()
    i = pick(name, [w["app"] for _, w in windows])
    if i < 0:
        return ""
    hwnd, window = windows[i]
    if _api("user32", "IsIconic", wintypes.BOOL, wintypes.HWND)(hwnd):
        _api("user32", "ShowWindow", wintypes.BOOL, wintypes.HWND, ctypes.c_int)(hwnd, 9)          # SW_RESTORE
    front = _api("user32", "GetForegroundWindow", wintypes.HWND)
    _api("user32", "SetForegroundWindow", wintypes.BOOL, wintypes.HWND)(hwnd)
    if front() != hwnd:       # Windows only lets the program in front do that; this one acts like Alt+Tab
        _api("user32", "SwitchToThisWindow", None, wintypes.HWND, wintypes.BOOL)(hwnd, True)
        time.sleep(0.2)
    return window["app"] if front() == hwnd else ""


@functools.lru_cache(maxsize=1)
def _start_menu(minute: int) -> list:
    apps = json.loads(_powershell("ConvertTo-Json -Compress -InputObject @(Get-StartApps | Select-Object Name, AppID)") or "[]")
    return [(a["Name"], a["AppID"]) for a in apps]


@_quiet("")
def start(name: str) -> str:
    """Start a program of the Start menu by its name. The name it has there, or "" when none fits."""
    apps = _start_menu(int(time.monotonic() // 300))
    i = pick(name, [a[0] for a in apps])
    if i < 0:
        return ""
    os.startfile("shell:AppsFolder\\" + apps[i][1])       # the id comes from Windows' list, not from `name`
    return apps[i][0]


class _Program(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("pid", wintypes.DWORD), ("heap", ctypes.c_size_t),
                ("module", wintypes.DWORD), ("threads", wintypes.DWORD), ("parent", wintypes.DWORD), ("priority", wintypes.LONG),
                ("flags", wintypes.DWORD), ("name", wintypes.WCHAR * 260)]


def _programs() -> dict:
    """{pid: file name} of everything that runs."""
    close = _api("kernel32", "CloseHandle", wintypes.BOOL, wintypes.HANDLE)
    found, row, step = {}, _Program(dwSize=ctypes.sizeof(_Program)), "Process32FirstW"
    shot = _api("kernel32", "CreateToolhelp32Snapshot", wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD)(2, 0)
    try:
        while _api("kernel32", step, wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(_Program))(shot, ctypes.byref(row)):
            found[row.pid], step = row.name, "Process32NextW"
    finally:
        close(shot)
    return found


def _used(pid: int):
    """(processor time so far in 100 ns, memory in bytes), None for a process Windows keeps to itself."""
    handle = _api("kernel32", "OpenProcess", wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)(0x1000, False, pid)
    if not handle:
        return None
    try:
        times = [ctypes.c_ulonglong() for _ in range(4)]                       # started, ended, in Windows, in the program
        _api("kernel32", "GetProcessTimes", wintypes.BOOL, wintypes.HANDLE, *[ctypes.POINTER(ctypes.c_ulonglong)] * 4)(
            handle, *[ctypes.byref(t) for t in times])
        memory = (ctypes.c_size_t * 9)(ctypes.sizeof(ctypes.c_size_t) * 9)      # PROCESS_MEMORY_COUNTERS: its size first
        _api("kernel32", "K32GetProcessMemoryInfo", wintypes.BOOL, wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD)(
            handle, memory, ctypes.sizeof(memory))
        return times[2].value + times[3].value, memory[2]
    finally:
        _api("kernel32", "CloseHandle", wintypes.BOOL, wintypes.HANDLE)(handle)


@_quiet(list)
def top_processes(count: int = 5) -> list:
    """[{"name", "cpu", "memory_mb"}]: the busiest programs over half a second, each with all its processes, `cpu` in
    percent of the whole computer."""
    before, began, rows = {pid: _used(pid) for pid in _programs()}, time.monotonic(), {}
    time.sleep(0.5)
    whole = (time.monotonic() - began) * 1e7 * (os.cpu_count() or 1)
    for pid, name in _programs().items():
        now = _used(pid) if pid else None                                       # 0: what Windows calls the idle time
        if now and before.get(pid):
            row = rows.setdefault(ntpath.splitext(name)[0], [0, 0])
            row[0] += max(0, now[0] - before[pid][0])
            row[1] += now[1]
    busy = sorted(rows.items(), key=lambda r: (-r[1][0], -r[1][1]))[:count]
    return [{"name": n, "cpu": round(100 * time_used / whole, 1), "memory_mb": memory >> 20} for n, (time_used, memory) in busy]


# ── Clipboard ────────────────────────────────────────────────────────────────

def _open_clipboard(owner=None) -> bool:
    opened = _api("user32", "OpenClipboard", wintypes.BOOL, wintypes.HWND)
    for _ in range(10):                      # another program may hold it for a moment
        if opened(owner):
            return True
        time.sleep(0.02)
    return False


def _private_kind() -> int:
    """The mark for what no other program may keep."""
    return _api("user32", "RegisterClipboardFormatW", wintypes.UINT, wintypes.LPCWSTR)("ExcludeClipboardContentFromMonitorProcessing")


def _close_clipboard() -> None:
    _api("user32", "CloseClipboard", wintypes.BOOL)()


@_quiet("")
def clipboard_text() -> str:
    """The text on the clipboard. What a password manager marked as not for other programs is left out."""
    there = _api("user32", "IsClipboardFormatAvailable", wintypes.BOOL, wintypes.UINT)
    if there(_private_kind()) or not there(13) or not _open_clipboard():          # 13: CF_UNICODETEXT
        return ""
    try:
        handle = _api("user32", "GetClipboardData", wintypes.HANDLE, wintypes.UINT)(13)
        where = _api("kernel32", "GlobalLock", ctypes.c_void_p, wintypes.HANDLE)(handle) if handle else None
        if not where:
            return ""
        try:
            return ctypes.wstring_at(where).replace("\r\n", "\n")
        finally:
            _api("kernel32", "GlobalUnlock", wintypes.BOOL, wintypes.HANDLE)(handle)
    finally:
        _close_clipboard()


@_quiet(False)
def set_clipboard_text(text: str, private: bool = False) -> bool:
    """Put a text on the clipboard. A private one, such as a password, stays out of Windows' clipboard history and
    is not copied to the user's other devices."""
    data = ctypes.create_unicode_buffer(text.replace("\r\n", "\n").replace("\n", "\r\n"))
    owner = _hidden_window()                 # without an owner Windows does not take the data
    try:
        if not _open_clipboard(owner):
            return False
        try:
            _api("user32", "EmptyClipboard", wintypes.BOOL)()
            alloc = _api("kernel32", "GlobalAlloc", wintypes.HANDLE, wintypes.UINT, ctypes.c_size_t)
            put = _api("user32", "SetClipboardData", wintypes.HANDLE, wintypes.UINT, wintypes.HANDLE)
            if private and not put(_private_kind(), alloc(2, 4)):       # any data in this format is the mark
                return False
            handle = alloc(2, ctypes.sizeof(data))
            where = _api("kernel32", "GlobalLock", ctypes.c_void_p, wintypes.HANDLE)(handle)
            if not where:
                return False
            ctypes.memmove(where, data, ctypes.sizeof(data))
            _api("kernel32", "GlobalUnlock", wintypes.BOOL, wintypes.HANDLE)(handle)
            return bool(put(13, handle))
        finally:
            _close_clipboard()
    finally:
        _destroy_window(owner)


# ── Notifications and sound ──────────────────────────────────────────────────

def _hidden_window():
    make = _api("user32", "CreateWindowExW", wintypes.HWND, wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p)
    return make(0, "STATIC", "CODEC", 0, 0, 0, 0, 0, None, None, None, None)      # STATIC: a window kind Windows brings


def _destroy_window(hwnd) -> None:
    if hwnd:
        _api("user32", "DestroyWindow", wintypes.BOOL, wintypes.HWND)(hwnd)


class _Icon(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("hWnd", wintypes.HWND), ("uID", wintypes.UINT), ("uFlags", wintypes.UINT),
                ("uCallbackMessage", wintypes.UINT), ("hIcon", wintypes.HANDLE), ("szTip", wintypes.WCHAR * 128),
                ("dwState", wintypes.DWORD), ("dwStateMask", wintypes.DWORD), ("szInfo", wintypes.WCHAR * 256),
                ("uVersion", wintypes.UINT), ("szInfoTitle", wintypes.WCHAR * 64), ("dwInfoFlags", wintypes.DWORD),
                ("guidItem", ctypes.c_byte * 16), ("hBalloonIcon", wintypes.HANDLE)]


@_quiet(False)
def notify(title: str, text: str) -> bool:
    """Show a Windows notification. It goes through an icon beside the clock that leaves again after a few seconds."""
    shown, done = [], threading.Event()

    def show():
        window = tell = None
        try:
            window = _hidden_window()
            tell = _api("shell32", "Shell_NotifyIconW", wintypes.BOOL, wintypes.DWORD, ctypes.POINTER(_Icon))
            icon = _Icon(cbSize=ctypes.sizeof(_Icon), hWnd=window, uID=1, uFlags=0x2 | 0x4 | 0x10, szTip="CODEC", dwInfoFlags=1,
                         szInfo=(text or " ")[:255], szInfoTitle=(title or "CODEC")[:63])
            icon.hIcon = _api("user32", "LoadIconW", wintypes.HANDLE, wintypes.HINSTANCE, ctypes.c_void_p)(None, 32512)
            if tell(0, ctypes.byref(icon)):
                shown.append(True)
                done.set()
                time.sleep(_NOTE_S)
                tell(2, ctypes.byref(icon))
        except Exception as e:
            log.warning("a notification did not work: %s", type(e).__name__)
        finally:
            _destroy_window(window)
            done.set()
    threading.Thread(target=show, name="codec-notification", daemon=True).start()
    done.wait(3)
    return bool(shown)


@_quiet(False)
def chime(times: int = 1) -> bool:
    """Windows' own notification sound."""
    import winsound
    for _ in range(times):
        winsound.PlaySound("SystemNotification", winsound.SND_ALIAS)
    return True


@_quiet(False)
def play_wav(path) -> bool:
    """Play a WAV file and wait for its end. Windows' own player takes no other kind."""
    import winsound
    winsound.PlaySound(os.fspath(path), winsound.SND_FILENAME | winsound.SND_NODEFAULT)
    return True


# ── COM, for the voice and the volume ────────────────────────────────────────

def _guid(text: str):
    return (ctypes.c_byte * 16).from_buffer_copy(uuid.UUID(text).bytes_le)


def _call(this, slot: int, *args) -> None:
    """Call entry `slot` of a COM object. Raises OSError when it answers an error."""
    table = ctypes.cast(this, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    code = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *[type(a) for a in args])(table[slot])(this, *args)
    if code < 0:
        raise OSError(code & 0xFFFFFFFF, "COM")


def _release(*objects) -> None:
    for this in objects:
        if this:
            _call(this, 2)


def _create(class_id: str, interface: str):
    _api("ole32", "CoInitializeEx", ctypes.c_long, ctypes.c_void_p, wintypes.DWORD)(None, 0)
    this = ctypes.c_void_p()
    make = _api("ole32", "CoCreateInstance", ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p))
    code = make(_guid(class_id), None, 23, _guid(interface), ctypes.byref(this))
    if code < 0:
        raise OSError(code & 0xFFFFFFFF, "COM")
    return this


@_quiet(False)
def _codec_voice(text: str) -> bool:
    """Say a text in CODEC's own voice (scripts/win_tts_server.py). False when that is off, busy or not answering."""
    import requests

    from codec_config import KOKORO_MODEL, KOKORO_URL, TTS_ENGINE, TTS_SPEED, TTS_VOICE
    if TTS_ENGINE == "disabled" or not KOKORO_URL:
        return False
    r = requests.post(KOKORO_URL, timeout=(3, 60), json={"model": KOKORO_MODEL, "input": text, "voice": TTS_VOICE,
                                                         "speed": TTS_SPEED, "response_format": "wav"})
    if r.status_code != 200 or r.content[:4] != b"RIFF":
        return False
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "said.wav")
        with open(path, "wb") as f:
            f.write(r.content)
        return play_wav(path)


def speak(text: str) -> bool:
    """Say a text and wait for its end: in CODEC's own voice, or in Windows' when that does not answer."""
    return _codec_voice(text) or _windows_voice(text)


@_quiet(False)
def _windows_voice(text: str) -> bool:
    voice = _create("96749377-3391-11D2-9EE3-00C04F797396", "6C44DF74-72B9-4992-A1EC-EF996E0422D4")
    try:
        _call(voice, 20, ctypes.c_wchar_p(text), wintypes.DWORD(16), ctypes.c_void_p())      # 16: plain text, never markup
    finally:
        _release(voice)
    return True


def _with_speaker(use):
    devices = device = level = ctypes.c_void_p()
    try:
        devices = _create("BCDE0395-E52F-467C-8E3D-C4579291692E", "A95664D2-9614-4F35-A746-DE8DB63617E6")
        device, level = ctypes.c_void_p(), ctypes.c_void_p()
        _call(devices, 4, wintypes.DWORD(0), wintypes.DWORD(1), ctypes.pointer(device))
        _call(device, 3, ctypes.pointer(_guid("5CDF2C82-841E-4546-9722-0CF74078229A")), wintypes.DWORD(23), ctypes.c_void_p(),
              ctypes.pointer(level))
        return use(level)
    finally:
        _release(level, device, devices)


@_quiet(None)
def volume(percent: int | None = None) -> int | None:
    """The speaker's volume in percent, after setting it when `percent` is given. None: no speaker."""
    def use(level):
        if percent is not None:
            _call(level, 7, ctypes.c_float(max(0, min(100, percent)) / 100), ctypes.c_void_p())
        now = ctypes.c_float()
        _call(level, 9, ctypes.pointer(now))
        return round(now.value * 100)
    return _with_speaker(use)


@_quiet(False)
def mute(on: bool) -> bool:
    """Turn the speaker's sound off or on again. False: no speaker."""
    _with_speaker(lambda level: _call(level, 14, wintypes.BOOL(on), ctypes.c_void_p()))
    return True


@_quiet(False)
def brightness(percent: int) -> bool:
    """Set the built-in screen's brightness. False: a screen that does not let a program do it (most outside screens)."""
    _powershell("$m = Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods; "
                "$m | Invoke-CimMethod -MethodName WmiSetBrightness -Arguments @{Timeout=[uint32]1; Brightness=[byte]$env:CODEC_PERCENT} | Out-Null",
                percent=max(0, min(100, int(percent))))
    return True


# ── The computer ─────────────────────────────────────────────────────────────

class _LastInput(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


@_quiet(0.0)
def idle_seconds() -> float:
    """Seconds since the last key or mouse move, 0.0 when Windows does not say."""
    last = _LastInput(cbSize=ctypes.sizeof(_LastInput))
    if not _api("user32", "GetLastInputInfo", wintypes.BOOL, ctypes.POINTER(_LastInput))(ctypes.byref(last)):
        return 0.0
    return ((_api("kernel32", "GetTickCount", wintypes.DWORD)() - last.dwTime) & 0xFFFFFFFF) / 1000


class _Memory(ctypes.Structure):
    _fields_ = [("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD)] + [
        (n, ctypes.c_ulonglong) for n in ("total", "free", "total_page", "free_page", "total_virtual", "free_virtual", "extended")]


@_quiet((0, 0))
def memory() -> tuple:
    """(used, total) memory in bytes."""
    m = _Memory(dwLength=ctypes.sizeof(_Memory))
    _api("kernel32", "GlobalMemoryStatusEx", wintypes.BOOL, ctypes.POINTER(_Memory))(ctypes.byref(m))
    return m.total - m.free, m.total


@_quiet(0.0)
def uptime_seconds() -> float:
    return _api("kernel32", "GetTickCount64", ctypes.c_ulonglong)() / 1000


@_quiet(None)
def cpu_percent(over_s: float = 0.3) -> float | None:
    """How busy the processor is over a short moment, in percent."""
    ask = _api("kernel32", "GetSystemTimes", wintypes.BOOL, *[ctypes.POINTER(ctypes.c_ulonglong)] * 3)

    def times():
        idle, kernel, user = ctypes.c_ulonglong(), ctypes.c_ulonglong(), ctypes.c_ulonglong()
        ask(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user))
        return idle.value, kernel.value + user.value           # `kernel` counts the idle time too
    idle, total = times()
    time.sleep(over_s)
    idle_now, total_now = times()
    return round(100 * (1 - (idle_now - idle) / (total_now - total)), 1) if total_now > total else None


@_quiet(dict)
def computer() -> dict:
    """{"model", "processor"} as the maker wrote them."""
    import winreg
    out = {}
    for name, key, value in (("model", "SystemProductName", "BIOS"), ("processor", "ProcessorNameString", "CentralProcessor\\0")):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, "HARDWARE\\DESCRIPTION\\System\\" + value) as k:
                out[name] = " ".join(str(winreg.QueryValueEx(k, key)[0]).split())
        except OSError:
            out[name] = ""
    return out


@_quiet("")
def wifi_name() -> str:
    """The Wi-Fi network's name. "": none, or Windows wants the location permission for it."""
    r = subprocess.run(["netsh", "wlan", "show", "interfaces"], capture_output=True, timeout=5, creationflags=NO_WINDOW)
    found = re.search(r"^\s*SSID\s*:\s*(\S.*?)\s*$", r.stdout.decode("oem", "replace"), re.M)
    return found.group(1) if found else ""


@_quiet(False)
def screenshot(path) -> bool:
    """Save a picture of the main screen."""
    from PIL import ImageGrab
    ImageGrab.grab().save(path)
    return True
