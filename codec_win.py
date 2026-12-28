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
import sys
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


def open_app_window(url: str) -> bool:
    """Open one of CODEC's pages in a window of its own, without tabs or an address line. Edge comes with Windows; without
    it or Chrome, a tab in the user's browser."""
    path = program("msedge.exe") or program("chrome.exe")
    try:
        if path and web_address(url):
            subprocess.Popen([path, f"--app={web_address(url)}"], close_fds=True)
            return True
    except OSError as e:
        log.warning("the window did not open: %s", type(e).__name__)
    return open_url(url)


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


def _own_browser() -> tuple:
    """Chrome or Edge, and the folder CODEC's window keeps its own sign-ins in. The browsers refuse remote control of the
    user's everyday window, and CODEC should not have those sign-ins. No file tool of CODEC may open AppData."""
    path = program("chrome.exe") or program("msedge.exe")
    name = "Chrome" if ntpath.basename(path).casefold() == "chrome.exe" else "Edge"
    return path, os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~\\AppData\\Local"), "CODEC", "Browser", name)


@_quiet(False)
def open_in_own_browser(*urls: str) -> bool:
    """Open web addresses as tabs in CODEC's own browser window, the one it can read, click and scroll."""
    path, folder = _own_browser()
    addresses = [web_address(u) for u in urls]
    if not path or not addresses or not all(addresses):
        return False
    os.makedirs(folder, exist_ok=True)
    # Port 0: the browser picks a free one and writes it into its folder.
    subprocess.Popen([path, f"--user-data-dir={folder}", "--remote-debugging-port=0", "--no-first-run",
                      "--no-default-browser-check", *addresses], close_fds=True)
    return True


@_quiet("")
def own_browser_address() -> str:
    """Where CODEC's browser window takes commands, "" while it is closed. The browser holds `lockfile` while it runs."""
    folder = _own_browser()[1]
    if not os.path.exists(os.path.join(folder, "lockfile")):
        return ""
    with open(os.path.join(folder, "DevToolsActivePort"), encoding="ascii") as f:
        return f"http://127.0.0.1:{int(f.readline())}"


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
def beep(start: bool) -> bool:
    """A short high sound when CODEC starts to listen, a low one when it stops."""
    import winsound
    winsound.Beep(880 if start else 520, 90)
    return True


@_quiet(False)
def play_wav(path) -> bool:
    """Play a WAV file and wait for its end. Windows' own player takes no other kind."""
    import winsound
    winsound.PlaySound(os.fspath(path), winsound.SND_FILENAME | winsound.SND_NODEFAULT)
    return True


# ── The line at the bottom of the screen ─────────────────────────────────────

class _WindowClass(ctypes.Structure):
    _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", ctypes.c_void_p), ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HANDLE), ("hCursor", wintypes.HANDLE),
                ("hbrBackground", wintypes.HANDLE), ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]


class _Paint(ctypes.Structure):
    _fields_ = [("hdc", wintypes.HDC), ("fErase", wintypes.BOOL), ("rcPaint", wintypes.RECT), ("fRestore", wintypes.BOOL),
                ("fIncUpdate", wintypes.BOOL), ("rgbReserved", ctypes.c_byte * 32)]


def _colorref(color: str) -> int:
    return int(color[5:7] + color[3:5] + color[1:3], 16)      # Windows wants blue, green, red


def _window_kind(name: str, answer):
    """Register a window kind whose messages go to answer(hwnd, message, w, l). Keep the result as long as the window."""
    pointer = ctypes.c_ssize_t
    default = _api("user32", "DefWindowProcW", pointer, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

    def proc(hwnd, message, w, l):
        try:
            said = answer(hwnd, message, w, l)
        except Exception as e:
            log.warning("a window did not work: %s", type(e).__name__)
            said = None
        return default(hwnd, message, w, l) if said is None else said
    kept = ctypes.WINFUNCTYPE(pointer, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)(proc)
    here = _api("kernel32", "GetModuleHandleW", wintypes.HMODULE, wintypes.LPCWSTR)(None)
    kind = _WindowClass(lpfnWndProc=ctypes.cast(kept, ctypes.c_void_p).value, hInstance=here, lpszClassName=name)
    if not _api("user32", "RegisterClassW", wintypes.ATOM, ctypes.POINTER(_WindowClass))(ctypes.byref(kind)):
        raise ctypes.WinError(ctypes.get_last_error())
    return kept


def _messages(until=lambda: False, wait_ms: int = 50) -> None:
    """Handle this thread's window messages until WM_QUIT or until() is true."""
    message = wintypes.MSG()
    ref = ctypes.byref(message)
    pointer = ctypes.POINTER(wintypes.MSG)
    peek = _api("user32", "PeekMessageW", wintypes.BOOL, pointer, wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT)
    translate = _api("user32", "TranslateMessage", wintypes.BOOL, pointer)
    dispatch = _api("user32", "DispatchMessageW", ctypes.c_ssize_t, pointer)
    wait = _api("user32", "MsgWaitForMultipleObjects", wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.BOOL, wintypes.DWORD, wintypes.DWORD)
    while not until():
        while peek(ref, None, 0, 0, 1):                       # PM_REMOVE
            if message.message == 0x0012:                     # WM_QUIT
                return
            translate(ref)
            dispatch(ref)
        wait(0, None, False, wait_ms, 0x04FF)                 # QS_ALLINPUT


class Pill:
    """One line of text at the bottom of the screen, over every other window. It never takes the keyboard, so what is
    typed or pasted still goes to the program in front. It answers terminate(), wait() and poll() like the overlay
    programs of the Mac."""
    _now = None                  # one line at a time, a new one takes the place of the old
    _turn = threading.Lock()

    def __init__(self, text: str, color: str = "#E8711A", seconds: float = 0):
        self.text, self.color, self._end = text, color, threading.Event()
        self._until = time.monotonic() + seconds if seconds else None
        with Pill._turn:
            before, Pill._now = Pill._now, self
        if before:
            before.terminate()
        self._thread = threading.Thread(target=self._show, name="codec-pill", daemon=True)
        self._thread.start()

    def terminate(self):
        self._end.set()

    kill = terminate

    def poll(self):
        return None if self._thread.is_alive() else 0

    def wait(self, timeout=None):
        self._thread.join(timeout)
        return self.poll()

    def _over(self) -> bool:
        return self._end.is_set() or (self._until is not None and time.monotonic() > self._until)

    @_quiet(None)
    def _show(self):
        user, gdi = functools.partial(_api, "user32"), functools.partial(_api, "gdi32")
        aware = user("SetThreadDpiAwarenessContext", ctypes.c_void_p, ctypes.c_void_p)
        aware(ctypes.c_void_p(-4))                            # real pixels, so the text is sharp on a small bright screen
        scale = user("GetDpiForSystem", wintypes.UINT)() / 96
        metric = user("GetSystemMetrics", ctypes.c_int, ctypes.c_int)
        wide, high = round(520 * scale), round(56 * scale)
        left, top = (metric(0) - wide) // 2, metric(1) - high - round(74 * scale)
        brush = gdi("CreateSolidBrush", wintypes.HANDLE, wintypes.DWORD)
        fill = user("FillRect", ctypes.c_int, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.HANDLE)
        delete = gdi("DeleteObject", wintypes.BOOL, wintypes.HANDLE)
        font = gdi("CreateFontW", wintypes.HANDLE, *[ctypes.c_int] * 5, *[wintypes.DWORD] * 8, wintypes.LPCWSTR)(
            -round(15 * scale), 0, 0, 0, 500, 0, 0, 0, 1, 0, 0, 5, 0, "Segoe UI")
        edge, inside = brush(_colorref(self.color)), brush(_colorref("#0a0a0a"))
        paint = ctypes.POINTER(_Paint)

        def answer(hwnd, message, w, l):
            if message != 0x000F:                             # WM_PAINT
                return None
            what = _Paint()
            hdc = user("BeginPaint", wintypes.HDC, wintypes.HWND, paint)(hwnd, ctypes.byref(what))
            line = max(1, round(scale))
            fill(hdc, ctypes.byref(wintypes.RECT(0, 0, wide, high)), edge)
            fill(hdc, ctypes.byref(wintypes.RECT(line, line, wide - line, high - line)), inside)
            gdi("SelectObject", wintypes.HANDLE, wintypes.HDC, wintypes.HANDLE)(hdc, font)
            gdi("SetBkMode", ctypes.c_int, wintypes.HDC, ctypes.c_int)(hdc, 1)
            gdi("SetTextColor", wintypes.DWORD, wintypes.HDC, wintypes.DWORD)(hdc, _colorref("#eeeeee"))
            user("DrawTextW", ctypes.c_int, wintypes.HDC, wintypes.LPCWSTR, ctypes.c_int, ctypes.POINTER(wintypes.RECT), wintypes.UINT)(
                hdc, self.text, -1, ctypes.byref(wintypes.RECT(line * 12, 0, wide - line * 12, high)),
                0x1 | 0x4 | 0x20 | 0x800 | 0x8000)            # middle, one line, no & marks, "..." when it is too long
            user("EndPaint", wintypes.BOOL, wintypes.HWND, paint)(hwnd, ctypes.byref(what))
            return 0

        name = f"CodecPill{uuid.uuid4().hex}"
        kept = _window_kind(name, answer)
        here = _api("kernel32", "GetModuleHandleW", wintypes.HMODULE, wintypes.LPCWSTR)(None)
        make = user("CreateWindowExW", wintypes.HWND, wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p)
        # On top, not in the taskbar, never active, and the mouse goes through it
        hwnd = make(0x8 | 0x80 | 0x08000000 | 0x80000 | 0x20, name, "CODEC", 0x80000000, left, top, wide, high, None, None, here, None)
        try:
            user("SetLayeredWindowAttributes", wintypes.BOOL, wintypes.HWND, wintypes.DWORD, ctypes.c_ubyte, wintypes.DWORD)(hwnd, 0, 243, 2)
            user("ShowWindow", wintypes.BOOL, wintypes.HWND, ctypes.c_int)(hwnd, 4)                # SW_SHOWNOACTIVATE
            _messages(self._over)
        finally:
            _destroy_window(hwnd)
            user("UnregisterClassW", wintypes.BOOL, wintypes.LPCWSTR, wintypes.HINSTANCE)(name, here)
            for thing in (font, edge, inside):
                delete(thing)
            del kept


# ── The icon beside the clock ────────────────────────────────────────────────

@_quiet(None)
def tray(icon_file: str, items: list) -> None:
    """CODEC's icon beside the clock, until the program ends. `items` are (words, call): a click makes the first call,
    a right click shows them all. Runs in the thread that calls it."""
    user = functools.partial(_api, "user32")
    ours, again = 0x8001, user("RegisterWindowMessageW", wintypes.UINT, wintypes.LPCWSTR)("TaskbarCreated")
    tell = _api("shell32", "Shell_NotifyIconW", wintypes.BOOL, wintypes.DWORD, ctypes.POINTER(_Icon))
    picture = user("LoadImageW", wintypes.HANDLE, wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT)(
        None, icon_file, 1, 0, 0, 0x10 | 0x40) or user("LoadIconW", wintypes.HANDLE, wintypes.HINSTANCE, ctypes.c_void_p)(None, 32512)
    icon = _Icon(cbSize=ctypes.sizeof(_Icon), uID=1, uFlags=0x1 | 0x2 | 0x4, uCallbackMessage=ours, hIcon=picture, szTip="CODEC")

    def call(i):
        threading.Thread(target=items[i][1], name="codec-tray-call", daemon=True).start()

    def menu(hwnd):
        shown = user("CreatePopupMenu", wintypes.HMENU)()
        for i, (words, _) in enumerate(items):
            user("AppendMenuW", wintypes.BOOL, wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR)(shown, 0, i + 1, words)
        where = wintypes.POINT()
        user("GetCursorPos", wintypes.BOOL, ctypes.POINTER(wintypes.POINT))(ctypes.byref(where))
        user("SetForegroundWindow", wintypes.BOOL, wintypes.HWND)(hwnd)      # without it the menu stays when one clicks beside it
        chosen = user("TrackPopupMenu", ctypes.c_int, wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                      wintypes.HWND, ctypes.c_void_p)(shown, 0x100 | 0x80 | 0x2, where.x, where.y, 0, hwnd, None)
        user("DestroyMenu", wintypes.BOOL, wintypes.HMENU)(shown)
        if chosen:
            call(chosen - 1)

    def answer(hwnd, message, w, l):
        if message == again:                                  # Windows' taskbar started anew and forgot every icon
            tell(0, ctypes.byref(icon))
        elif message == ours and l == 0x0202:                 # the left button went up
            call(0)
        elif message == ours and l == 0x0205:                 # the right one
            menu(hwnd)
        else:
            return None
        return 0

    name = f"CodecTray{uuid.uuid4().hex}"
    kept = _window_kind(name, answer)
    here = _api("kernel32", "GetModuleHandleW", wintypes.HMODULE, wintypes.LPCWSTR)(None)
    icon.hWnd = user("CreateWindowExW", wintypes.HWND, wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                     ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p)(
        0x80, name, "CODEC", 0x80000000, 0, 0, 0, 0, None, None, here, None)
    for _ in range(60):                                       # at sign-in the taskbar can come after CODEC
        if tell(0, ctypes.byref(icon)):
            break
        time.sleep(1)
    try:
        _messages(wait_ms=5000)
    finally:
        tell(2, ctypes.byref(icon))
        del kept


# ── Keys ─────────────────────────────────────────────────────────────────────

TAP_S = 0.3                                  # a key let go sooner than this was tapped, not held


def follow_keys(on_press, on_release, takes, on_tap=None) -> None:
    """Call on_press(key) and on_release(key) for every key until the listener ends, with pynput's keys.
    A function key for which takes(key) is true is CODEC's: the program in front does not get it, and it counts once
    however long it is held; one that was only tapped goes to on_tap when there is one. With Ctrl, Alt, Shift or the Windows key it stays the program's.
    The calls run in a thread of their own: Windows drops a listener that does not answer within a moment."""
    import queue

    from pynput import keyboard
    keys = {k.value.vk: k for k in keyboard.Key if re.fullmatch(r"f\d+", k.name)}
    is_down = _api("user32", "GetAsyncKeyState", ctypes.c_short, ctypes.c_int)
    held, theirs, events = {}, set(), queue.Queue()

    def work():
        while True:
            call, key = events.get()
            try:
                call(key)
            except Exception as e:
                log.warning("a key did not work: %s", type(e).__name__)

    def decide(message, data):
        key = keys.get(data.vkCode)
        if key is None:
            return True
        if message in (0x0100, 0x0104):                                            # WM_KEYDOWN, WM_SYSKEYDOWN
            if data.vkCode not in held:
                if not takes(key):
                    return True
                if any(is_down(k) & 0x8000 for k in (0x10, 0x11, 0x12, 0x5B, 0x5C)):    # Shift, Ctrl, Alt, Windows
                    theirs.add(data.vkCode)
                    return False
                held[data.vkCode] = time.monotonic()
                events.put((on_press, key))
        elif data.vkCode in theirs:
            theirs.discard(data.vkCode)
            return False
        elif data.vkCode in held:
            tapped = time.monotonic() - held.pop(data.vkCode) < TAP_S
            events.put((on_tap if on_tap and tapped else on_release, key))
        else:
            return True
        listener.suppress_event()

    threading.Thread(target=work, name="codec-keys", daemon=True).start()
    listener = keyboard.Listener(on_press=lambda k: events.put((on_press, k)), on_release=lambda k: events.put((on_release, k)),
                                 win32_event_filter=decide)
    with listener:
        listener.join()


# ── Ask the user ─────────────────────────────────────────────────────────────

def _ask(kind: str, text: str) -> str:
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts", "win_ask.py")
    r = subprocess.run([sys.executable, script, kind], input=text.encode(), capture_output=True, timeout=180, creationflags=NO_WINDOW)
    return r.stdout.decode("utf-8", "replace").strip()


@_quiet("")
def ask_text(text: str = "What should CODEC do?") -> str:
    """What the user types in a small window. "" when it is closed."""
    return _ask("text", text)


@_quiet("")
def ask_folder(text: str = "Choose a working folder for this chat") -> str:
    """The folder the user picks. "" when none."""
    return _ask("folder", text)


@_quiet("")
def ask_file(text: str = "Select a document for CODEC") -> str:
    """The file the user picks. "" when none."""
    return _ask("file", text)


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
