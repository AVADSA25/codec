"""What codec_win answers on this machine. Prints, asserts nothing."""
import os
import platform
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
import codec_win as w
import codec_winpaths as p

w._NOTE_S = 1
shot = os.path.join(tempfile.mkdtemp(), "s.png")
note = shot + ".txt"
open(note, "w").close()
print(platform.platform(), platform.machine(), sys.version)
for name, call in {
    "active_window": w.active_window, "windows": lambda: [x["app"] + " | " + x["title"] for _, x in w._windows()][:20],
    "set_clipboard": lambda: w.set_clipboard_text("Café\nx"), "clipboard": w.clipboard_text, "notify": lambda: w.notify("CODEC", "test"),
    "chime": w.chime, "speak": lambda: w.speak("test"), "volume": w.volume, "mute": lambda: w.mute(False),
    "brightness": lambda: w.brightness(50), "idle": w.idle_seconds, "memory": w.memory, "uptime": w.uptime_seconds, "cpu": w.cpu_percent,
    "computer": w.computer, "wifi": w.wifi_name, "screenshot": lambda: (w.screenshot(shot), os.path.exists(shot) and os.path.getsize(shot)),
    "processes": w.top_processes, "chrome": lambda: w.program("chrome.exe"), "edge": lambda: w.program("msedge.exe"),
    "start_menu": lambda: [a[0] for a in w._start_menu(0)][:30], "notepad": lambda: w.open_text(note),
    "switch_to": lambda: (time.sleep(4), w.switch_to("notepad"))[1], "front": w.active_window,
    "Documents": lambda: p.known_folder("Documents"), "Desktop": lambda: p.known_folder("Desktop"),
    "Downloads": lambda: p.known_folder("Downloads"), "Startup": lambda: p.known_folder("Startup"),
}.items():
    began = time.monotonic()
    try:
        answer = call()
    except Exception as e:
        answer = f"RAISED {type(e).__name__}: {e}"
    print(f"{name:<16}{time.monotonic() - began:6.2f} s  {answer!r}", flush=True)
