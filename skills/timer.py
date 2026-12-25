"""CODEC Skill: Timer via Apple Clock app"""
SKILL_NAME = "timer"
SKILL_DESCRIPTION = "Set timers using the Apple Clock app"
SKILL_MCP_EXPOSE = True
SKILL_TRIGGERS = ["set a timer", "timer for", "remind me in", "alarm in",
                   "set timer", "minute timer", "minutes timer", "second timer", "countdown",
                   "timer", "start a timer", "wake me", "alert me in"]
import subprocess
import re

import codec_portable


def _ring_on_windows(display):
    import codec_win
    codec_win.chime(2)
    codec_win.notify("CODEC", f"Timer: {display} is up!")
    codec_win.speak(f"Your {display} timer is done.")


def run(task, app="", ctx=""):
    low = task.lower()
    seconds = 0
    h = re.search(r'(\d+)\s*hours?', low)
    if h: seconds += int(h.group(1)) * 3600
    m = re.search(r'(\d+)\s*(?:minutes?|min)', low)
    if m: seconds += int(m.group(1)) * 60
    s = re.search(r'(\d+)\s*(?:seconds?|sec)', low)
    if s: seconds += int(s.group(1))
    if seconds == 0:
        n = re.search(r'(\d+)', low)
        if n: seconds = int(n.group(1)) * 60
    if seconds == 0: return None

    if seconds >= 3600:
        display = f"{seconds//3600}h {(seconds%3600)//60}m"
    elif seconds >= 60:
        display = f"{seconds//60} minutes"
    else:
        display = f"{seconds} seconds"

    if codec_portable.WINDOWS:
        import threading
        t = threading.Timer(seconds, _ring_on_windows, (display,))
        t.daemon = True
        t.start()
        return f"Timer set for {display}."

    # Open the macOS Clock app and switch to the Timers tab so the user
    # visually sees their timer running. The actual countdown is still
    # driven by the local threading.Timer below (works even if Clock app
    # launch fails). Clock app on macOS Ventura+ lives at /System/Applications/Clock.app
    try:
        subprocess.Popen(["open", "-a", "Clock"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        # Brief delay so Clock finishes launching before we click the Timers tab
        import threading as _th
        def _focus_timers_tab():
            import time as _t; _t.sleep(0.8)
            # AppleScript: click the "Timers" toolbar item. If it fails silently
            # (tab already active, Clock not yet ready), we don't surface it.
            subprocess.run(["osascript", "-e", '''
                tell application "Clock" to activate
                tell application "System Events"
                    tell process "Clock"
                        try
                            click radio button "Timers" of tab group 1 of window 1
                        end try
                    end tell
                end tell
            '''], capture_output=True, timeout=4)
        _th.Thread(target=_focus_timers_tab, daemon=True).start()
    except Exception:
        pass

    # Fallback: also set a local timer with sound alert
    import threading
    import tempfile
    def fire():
        subprocess.run(["afplay", "/System/Library/Sounds/Glass.aiff"], timeout=5)
        import time; time.sleep(0.5)
        subprocess.run(["afplay", "/System/Library/Sounds/Glass.aiff"], timeout=5)
        subprocess.run(["osascript", "-e",
            f'display notification "Timer: {display} is up!" with title "CODEC" sound name "Glass"'], timeout=5)
        try:
            import json
            try:
                from codec_config_path import config_path
                _c = json.load(open(config_path()))
            except Exception:
                _c = {}
            import codec_models
            import codec_service_watchdog
            import codec_tts
            codec_service_watchdog.ensure_up("tts")
            spoken = codec_tts.speak(_c.get("tts_url", "http://localhost:8085/v1/audio/speech"),
                f"Your {display} timer is done.", "speak",
                {"model": codec_models.resolve("tts", _c),
                 "voice": _c.get("tts_voice", "am_adam"),
                 "speed": float(_c.get("tts_speed", 1.0))},
                cfg=_c, timeout=20)
            if spoken.audio:
                tmp = tempfile.NamedTemporaryFile(suffix=".mp3", delete=False)
                tmp.write(spoken.audio); tmp.close()
                subprocess.Popen(["afplay", tmp.name])
        except Exception:
            pass

    t = threading.Timer(seconds, fire)
    t.daemon = True
    t.start()
    print(f"[Timer] Set for {seconds}s ({display})")
    return f"Timer set for {display}."
