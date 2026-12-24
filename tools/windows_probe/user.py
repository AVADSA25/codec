"""What a normal Windows user without administrator rights gets on GitHub's machine (temporary, windows-probe.yml).

Run through packaging/windows/verify/as_user.ps1. Prints; never fails on an answer.
"""
import ctypes
import os
import subprocess
import sys
import time
import winreg

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

import codec_dpapi
import codec_portable
import codec_win
import codec_winpaths


def show(name, value):
    print(f"{name:<34}{value!r}", flush=True)


show("python", sys.version)
show("administrator", bool(ctypes.windll.shell32.IsUserAnAdmin()))
for name in ("USERNAME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "LOCALAPPDATA", "TEMP", "SYSTEMROOT", "GITHUB_ACTIONS",
             "PYTHONUTF8"):
    show(name, os.environ.get(name))
show("home", os.path.expanduser("~"))
show("stdout encoding", sys.stdout.encoding)
for name in ("Documents", "Desktop", "Downloads", "Startup"):
    show(name, codec_winpaths.known_folder(name))

print("\n== rights of new folders and files")
home = os.path.expanduser("~")
for title, make in (("makedirs 0700", lambda p: os.makedirs(p, 0o700)), ("makedirs", os.makedirs)):
    folder = os.path.join(home, "probe " + title)
    try:
        make(folder)
    except OSError as e:
        show(title, e)
        continue
    with open(os.path.join(folder, "a.txt"), "w") as f:
        f.write("x")
    show(title, codec_portable.open_to_others(folder))
    show(title + ", a file in it", codec_portable.open_to_others(f.name))
    print(subprocess.run(["icacls", folder], capture_output=True, text=True).stdout)

print("== secrets, registry, desktop")
show("dpapi", codec_dpapi.unprotect(codec_dpapi.protect(b"made up", "probe"), "probe"))
with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run") as key:
    winreg.SetValueEx(key, "CODEC-probe", 0, winreg.REG_SZ, "x")
    show("Run key", winreg.QueryValueEx(key, "CODEC-probe")[0])
    winreg.DeleteValue(key, "CODEC-probe")
show("active window", codec_win.active_window())
show("clipboard", (codec_win.set_clipboard_text("made up"), codec_win.clipboard_text()))
show("idle", codec_win.idle_seconds())
show("browser", codec_win.program("msedge.exe"))

print("\n== a program that outlives the one that started it")
mark = os.path.join(home, "probe-alive.txt")
code = f"import time, pathlib; time.sleep(20); pathlib.Path({mark!r}).write_text('still here')"
subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                 stderr=subprocess.DEVNULL, creationflags=subprocess.DETACHED_PROCESS)
print("started; the next step looks for", mark, "from", time.strftime("%H:%M:%S"))
