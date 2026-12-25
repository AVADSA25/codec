"""The engine on Windows (docs/WINDOWS-PORT-DESIGN.md, stage 1): the observer, schedules, briefing, autopilot, drafts,
agent messages, images, what a chat is told about the computer, overlays, Telegram and skill proposals.

They run on every system: `pc` switches CODEC to Windows and stands in for Windows' own calls (tested in
test_win_desktop.py). A test marked windows_only makes the real call.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import codec_agent_messaging
import codec_autopilot
import codec_briefing
import codec_image
import codec_keychain
import codec_observer
import codec_overlays
import codec_portable
import codec_runtime_context
import codec_scheduler
import codec_self_improve
import codec_telegram
import codec_watcher
import codec_win
import codec_winpaths
from platform_twins import windows_only


@pytest.fixture
def pc(monkeypatch):
    """CODEC on Windows. What it would show, say and play is written down, and it may not start a program."""
    did = SimpleNamespace(notes=[], spoken=[], chimes=[], programs=[], voice=True,
                          window={"app": "Notepad", "title": "plan.txt - Notepad", "pid": 42, "path": "C:\\Windows\\notepad.exe"})

    def no_program(cmd, *a, **k):
        did.programs.append(cmd)
        raise OSError("no program may start here")
    monkeypatch.setattr(codec_keychain, "get_audit_hmac_secret", lambda: None)      # signing a line may start `security`
    monkeypatch.setattr(subprocess, "run", no_program)
    monkeypatch.setattr(subprocess, "Popen", no_program)
    monkeypatch.setattr(codec_portable, "WINDOWS", True)
    for name, stand_in in {
            "notify": lambda title, text: did.notes.append((title, text)) or True,
            "speak": lambda text: did.spoken.append(text) or did.voice,
            "chime": lambda times=1: did.chimes.append(times) or True,
            "active_window": lambda: did.window, "clipboard_text": lambda: "copied text", "idle_seconds": lambda: 7.0,
            "computer": lambda: {"model": "Example Laptop 4", "processor": "Example CPU"},
            "memory": lambda: (3 * 2 ** 30, 8 * 2 ** 30)}.items():
        monkeypatch.setattr(codec_win, name, stand_in)
    yield did
    assert did.programs == []


# ── The observer ─────────────────────────────────────────────────────────────

def test_a_poll_reads_windows_and_not_the_screen(pc, monkeypatch, tmp_path):
    for name in ("Documents", "Downloads", "Desktop"):
        (tmp_path / name).mkdir()
    (tmp_path / "Documents" / "plan.txt").write_text("x")
    monkeypatch.setattr(codec_winpaths, "known_folder", lambda name: str(tmp_path / name))
    monkeypatch.setattr(codec_observer, "_get_screenshot_ocr", lambda *a: pc.programs.append("a look at the screen"))
    seen = codec_observer.poll(buffer=codec_observer.RingBuffer(maxlen=5),
                               cfg=dict(codec_observer._DEFAULT_CONFIG, ocr_enabled=True), emit_audit=False)
    assert seen["active_window"] == {"app": "Notepad", "title": "plan.txt - Notepad", "pid": 42}, "never the program's path"
    assert seen["clipboard"]["preview"] == "copied text" and seen["idle_seconds"] == 7.0
    assert [os.path.basename(f["path"]) for f in seen["recent_files"]] == ["plan.txt"]
    assert seen["ocr_skipped"] is True and seen["screenshot_ocr"] == ""
    pc.window = {}                                                            # nothing in front, or a locked screen
    assert codec_observer._get_active_window() == {}


@pytest.mark.parametrize("windows", [True, False])
def test_the_mirror_of_the_last_session_goes_before_the_first_look(monkeypatch, tmp_path, windows):
    """Windows ends a service at sign-out without a word, so its clean-up may never have run."""
    import codec_lifecycle

    class Stop(Exception):
        pass

    def stop(_seconds):
        raise Stop
    mirror, there = tmp_path / "observer_buffer.json", []
    mirror.write_text("{}")
    monkeypatch.setattr(codec_portable, "WINDOWS", windows)
    monkeypatch.setenv("OBSERVER_ENABLED", "true")
    monkeypatch.setattr(codec_lifecycle, "install_handlers", lambda *a, **k: None)
    monkeypatch.setattr(codec_observer, "_BUFFER_DISK_PATH", mirror)
    monkeypatch.setattr(codec_observer, "_GLOBAL_BUFFER", codec_observer.RingBuffer(maxlen=5))
    monkeypatch.setattr(codec_observer, "_load_config", lambda: dict(codec_observer._DEFAULT_CONFIG))
    monkeypatch.setattr(codec_observer, "_idle_seconds", lambda: 0.0)
    monkeypatch.setattr(codec_observer, "_maybe_fire_shift_report", lambda idle: None)
    monkeypatch.setattr(codec_observer, "poll", lambda cfg=None: there.append(mirror.exists()))
    monkeypatch.setattr(codec_observer, "time", SimpleNamespace(sleep=stop, monotonic=time.monotonic))
    with pytest.raises(Stop):
        codec_observer.run_daemon()
    assert there == [not windows]


@pytest.mark.parametrize("windows, clock, fires", [
    (True, (17, 59), False), (True, (18, 0), True), (True, (18, 4), True), (True, (23, 0), True),
    (False, (17, 59), False), (False, (18, 0), True), (False, (18, 4), False)])
def test_the_evening_report_survives_a_look_every_five_minutes(monkeypatch, windows, clock, fires):
    import codec_dispatch

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 1, 5, *clock)
    ran = []
    skill = SimpleNamespace(_enabled=lambda: True, already_fired_today=lambda: False,
                            _load_config=lambda: {"daily_at_hour": 18, "daily_at_minute": 0, "idle_minutes": 30})
    monkeypatch.setattr(codec_portable, "WINDOWS", windows)
    monkeypatch.setattr(codec_dispatch, "feature_module", lambda name: skill)
    monkeypatch.setattr(codec_dispatch, "run_feature", lambda *a: ran.append(a))
    monkeypatch.setattr(codec_observer, "datetime", Clock)
    codec_observer._maybe_fire_shift_report(0.0)
    assert ran == ([("shift_report", "shift report [trigger=time]", "shift_report")] if fires else [])


@windows_only
def test_a_real_poll_on_windows():
    seen = codec_observer.poll(buffer=codec_observer.RingBuffer(maxlen=5), cfg=dict(codec_observer._DEFAULT_CONFIG),
                               emit_audit=False)
    assert seen["idle_seconds"] >= 0 and seen["ocr_skipped"] is True
    assert set(seen["active_window"]) in (set(), {"app", "title", "pid"})


# ── Schedules and the briefing ───────────────────────────────────────────────

def test_a_finished_schedule_shows_a_windows_notification(pc, monkeypatch):
    import codec_jsonstore

    def not_here(path):
        raise OSError("the owner's notices are not touched")
    monkeypatch.setattr(codec_jsonstore, "file_lock", not_here)
    codec_scheduler._notify("Morning news", "Three things happened.")
    codec_scheduler._notify("Morning news", "https://docs.google.com/document/d/made-up\n\nA long text")
    assert pc.notes == [("CODEC: Morning news", "Three things happened."),
                        ("CODEC: Morning news", "The report is ready. Open CODEC to read it.")]


def test_a_result_is_spoken_by_windows_and_never_into_a_call(pc, monkeypatch, tmp_path):
    call = tmp_path / "voice_session.json"
    monkeypatch.setattr(codec_scheduler, "VOICE_SESSION_PATH", str(call))
    codec_scheduler._speak_on_mac("The report is **ready**.")
    assert [" ".join(s.split()) for s in pc.spoken] == ["The report is ready ."]
    call.write_text("{}")
    codec_scheduler._speak_on_mac("Not now.")
    assert len(pc.spoken) == 1


def test_a_scheduled_prompt_names_the_right_computer_and_model(pc, monkeypatch):
    import codec_config
    import codec_llm
    asked = []
    monkeypatch.setattr(codec_scheduler, "_config", lambda: {"llm_base_url": "https://models.example/v1", "llm_model": "made-up"})
    monkeypatch.setattr(codec_config, "get_llm_api_key", lambda: "")
    monkeypatch.setattr(codec_llm, "call", lambda messages, **k: asked.append((messages, k)) or "Done.")
    assert codec_scheduler._run_prompt({"prompt": "Say done"}) == (True, "Done.")
    system = asked[0][0][0]["content"]
    assert system.startswith("You are CODEC, running a scheduled task for the owner on their PC. Answer") and "Mac" not in system
    assert asked[0][1]["base_url"] == "https://models.example/v1"
    monkeypatch.setattr(codec_llm, "call", lambda *a, **k: "")
    assert codec_scheduler._run_prompt({"prompt": "x"}) == (False, "The model returned an empty answer.")
    ok, why = codec_scheduler._run_skill_job({"skill": "no_such_skill"})
    assert not ok and why == "'no_such_skill' cannot run on a schedule (it changes things on the PC or needs you each time)."


@pytest.fixture
def reader(monkeypatch, tmp_path):
    (tmp_path / "audit.log").write_text("")
    monkeypatch.setattr(codec_briefing, "_audit_path", lambda: str(tmp_path / "audit.log"))
    monkeypatch.setattr(codec_briefing, "VOICE_SESSION_PATH", str(tmp_path / "voice_session.json"))


def test_the_briefing_is_read_out_by_windows_and_can_be_stopped(pc, reader, monkeypatch):
    assert codec_briefing.speak("Good morning. Two meetings today.") == "done"
    assert pc.chimes == [1] and pc.spoken == ["Good morning.", "Two meetings today."]
    pc.spoken.clear()
    monkeypatch.setattr(codec_win, "speak", lambda text: pc.spoken.append(text) or codec_briefing._SPEAKING["stop"].set() or True)
    assert codec_briefing.speak("One. Two. Three.") == "stopped" and pc.spoken == ["One."]
    assert codec_briefing._SPEAKING["on"] is False


def test_without_a_voice_the_briefing_ends_at_once(pc, reader):
    pc.voice = False
    assert codec_briefing.speak("One. Two. Three.") == "no voice" and pc.spoken == ["One."]
    assert codec_briefing._free_gb() is None, "a small PC must not wait for memory that a Mac has"


# ── Autopilot, drafts, agent messages, images ────────────────────────────────

@pytest.mark.parametrize("windows, zone", [(True, None), (False, timezone.utc)])
def test_autopilot_uses_local_time_when_windows_knows_no_time_zones(monkeypatch, windows, zone):
    zones, fired = [], []

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            zones.append(tz)
            return cls(2026, 1, 5, 9, 30)
    monkeypatch.setattr(codec_portable, "WINDOWS", windows)
    monkeypatch.setattr(codec_autopilot, "datetime", Clock)
    monkeypatch.setattr(codec_autopilot, "_fire", lambda trig, registry: fired.append(trig["name"]))
    monkeypatch.setattr(codec_autopilot, "_save_state", lambda state: None)
    codec_autopilot._tick({"enabled": True, "timezone": "Nowhere/Nothing", "triggers": [{"name": "a", "at": "09:00"}]}, {}, None)
    assert zones == [zone] and fired == ["a"]


def test_autopilot_speaks_through_windows(pc):
    codec_autopilot._speak("x" * 600)
    assert pc.spoken == ["x" * 500]


def test_a_draft_is_refused_and_never_taken(pc, monkeypatch, tmp_path, capsys):
    task = tmp_path / "draft_task.json"
    task.write_text('{"task": "reply to this"}')
    monkeypatch.setattr(codec_watcher, "TASK_FILE", str(task))
    assert codec_watcher.claim_draft() is None and task.exists()
    codec_watcher.handle_draft("reply to this", "", "")
    assert "Drafts are not available on Windows yet." in capsys.readouterr().out


@windows_only
def test_the_draft_program_ends_with_a_reason():
    out = subprocess.run([sys.executable, codec_watcher.__file__], capture_output=True, text=True, timeout=120)
    assert out.returncode == 1 and "Drafts are not available on Windows yet." in out.stderr


def test_an_agent_reports_through_a_windows_notification(pc, monkeypatch):
    asked = []
    monkeypatch.setattr(codec_agent_messaging, "_channel_config", lambda key: asked.append(key) or "")
    codec_agent_messaging._dispatch_to_channel("macos", "a1", "Website", "The first page is ready.", "agent_update")
    codec_agent_messaging._dispatch_to_channel("imessage", "a1", "Website", "The first page is ready.", "agent_update")
    assert pc.notes == [("Website", "The first page is ready.")] and asked == []


def test_images_say_they_are_not_there_yet(pc):
    assert codec_image.unavailable_reason() == "Creating images is not available on Windows yet."
    assert codec_image.free_memory_gb() == 0.0


# ── What the chat is told about this computer ────────────────────────────────

def test_the_chat_knows_it_runs_on_a_windows_pc(pc):
    hardware = codec_runtime_context._probe_hardware()
    assert hardware == "Example Laptop 4, Example CPU, 8 GB memory"
    text, facts = codec_runtime_context.chat_block({"hardware": hardware, "skills": 3, "model": "made-up-model"})
    assert text == ("## This PC\nSystem: Windows 11, not macOS.\n"
                    "Hardware: Example Laptop 4, Example CPU, 8 GB memory (read from this PC).\n"
                    "Skills: 3 installed and switched on.\n"
                    "Model answering: made-up-model (at the model address set in CODEC).") and facts == 0
    assert "(cloud, chosen in Settings)" in codec_runtime_context.chat_block({"model": "m", "model_cloud": True})[0]
    assert codec_runtime_context.chat_block({}) == ("", 0)


def test_hardware_windows_will_not_name_is_left_out(pc, monkeypatch):
    monkeypatch.setattr(codec_win, "computer", lambda: {})
    monkeypatch.setattr(codec_win, "memory", lambda: (0, 0))
    assert codec_runtime_context._probe_hardware() == ""


@windows_only
def test_the_real_hardware_of_a_windows_pc():
    assert re.search(r"\d+ GB memory$", codec_runtime_context._probe_hardware())


# ── Overlays ─────────────────────────────────────────────────────────────────

def test_overlays_become_notifications_or_nothing(pc, monkeypatch):
    monkeypatch.setattr(codec_overlays, "_emit", lambda event: pc.programs.append(event))    # nobody reads that file there
    assert codec_overlays._swift_alive() is False
    codec_overlays.show_overlay("Saved", "#E8711A", 2500)
    codec_overlays.show_recording_overlay("F18")
    codec_overlays.show_live_overlay()
    codec_overlays.show_refining_overlay()
    codec_overlays.show_processing_overlay()
    codec_overlays.show_toggle_overlay(True, "F18 voice")
    codec_overlays.show_toggle_overlay(False)
    assert pc.notes == [("CODEC", "Saved"), ("CODEC", "CODEC is on. F18 voice"), ("CODEC", "CODEC is off.")]
    end = time.monotonic() + 5
    while len(pc.chimes) < 2 and time.monotonic() < end:                      # a thread each plays it
        time.sleep(0.01)
    assert pc.chimes == [1, 1], "on and off make a sound, as on the Mac"


# ── Telegram ─────────────────────────────────────────────────────────────────

class _Bot:
    """Only answers: a message about a voice note must not fetch the recording first."""

    def __init__(self):
        self.sent = []

    def send_message(self, chat_id, text, reply_to=None):
        self.sent.append(text)


def _telegram(message, **settings):
    bot = _Bot()
    codec_telegram.process_message(bot, {"message": {"chat": {"id": 5}, "message_id": 1, "from": {}, **message}},
                                   {"allowed_chat_ids": [5], **settings}, {})
    return bot.sent


def test_a_voice_message_gets_a_plain_answer(pc, monkeypatch):
    say = ["Voice messages are not available on Windows yet. Please write to me instead."]
    assert _telegram({"voice": {"file_id": "v"}}) == say and _telegram({"audio": {"file_id": "a"}}) == say
    assert _telegram({"voice": {"file_id": "v"}}, require_trigger=True) == [], "it may not be meant for CODEC"
    assert _telegram({"voice": {"file_id": "v"}}, allowed_chat_ids=[6]) == [], "a stranger gets no answer"
    assert "I can handle text and photos." in _telegram({"text": "/start"})[0]
    monkeypatch.setattr(codec_telegram, "load_config", lambda: pytest.fail("a voice note needs the Mac's voice server"))
    assert codec_telegram._generate_voice_briefing("Good morning.", 5) is None


def test_a_photo_goes_to_the_model_the_owner_chose(pc, monkeypatch, tmp_path):
    import codec_vision
    asked = []
    monkeypatch.setattr(codec_vision, "describe_sync", lambda b64, prompt, **k: asked.append((b64, prompt, k["mime"])) or "A cat.")
    monkeypatch.setattr(codec_telegram.requests, "post", lambda *a, **k: pytest.fail("no model server of CODEC's own runs there"))
    photo = tmp_path / "p.jpg"
    photo.write_bytes(b"jpg")
    assert codec_telegram.process_image(str(photo), {}, "What is it?") == "A cat."
    assert asked == [("anBn", "What is it?", "image/jpeg")]
    monkeypatch.setattr(codec_vision, "describe_sync", lambda *a, **k: "")
    assert codec_telegram.process_image(str(photo), {}) is None


@pytest.mark.parametrize("windows", [True, False])
def test_the_long_wait_for_messages_does_not_hold_up_a_stop(monkeypatch, windows):
    """Windows does not wake a wait on the network for Ctrl+C, so there it happens in a thread of its own."""
    monkeypatch.setattr(codec_portable, "WINDOWS", windows)
    waits = []

    def get_updates(timeout):
        waits.append((timeout, threading.current_thread() is threading.main_thread()))
        return [{"update_id": 1}]
    assert codec_telegram._next_updates(SimpleNamespace(get_updates=get_updates)) == [{"update_id": 1}]
    assert waits == [(30, not windows)]


# ── Skill proposals ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("name, file", [
    ("weather_plus", "weather_plus"), ("re:mind", "re_mind"), ("..\\..\\x", "________x"), ("C:/x/y", "C__x_y"),
    ("con", "skill_con"), ("COM1", "skill_COM1"), ("what? now", "what__now")])
def test_a_proposal_gets_a_name_windows_takes_for_a_file(pc, monkeypatch, name, file):
    import codec_llm
    monkeypatch.setattr(codec_llm, "call", lambda *a, **k: f"```python\nSKILL_NAME = {name!r}\n```")
    got, code, _ = codec_self_improve._draft_skill({"kind": "missing_tool", "tool": "x"})
    assert got == file and name.replace("\\", "\\\\") in code, "only the file is renamed, never the code"
    assert codec_winpaths.problem(got + ".py") == ""


def test_a_proposal_does_not_send_a_windows_user_to_the_terminal(pc, monkeypatch, tmp_path):
    codec_self_improve._write_proposal(tmp_path, "weather_plus", "x = 1\n", {"kind": "missing_tool", "tool": "w"}, True, "")
    text = (tmp_path / "weather_plus.md").read_text(encoding="utf-8")
    assert "Open Settings > Learning in CODEC" in text and "terminal" not in text and "python3" not in text
    for name, stand_in in {"_PROPOSALS_ROOT": tmp_path, "_load_audit_for": lambda day: [{}], "_existing_skill_names": set,
                           "_find_gaps": lambda records, known: [{"kind": "missing_tool", "tool": "w"}],
                           "_draft_skill": lambda gap: ("weather_plus", "x = 1", ""), "_si_log_event": lambda *a, **k: None}.items():
        monkeypatch.setattr(codec_self_improve, name, stand_in)
    said = codec_self_improve.run_once("2026-01-05")
    assert "weather_plus" in said and said.endswith("Review them in Settings > Learning.") and "python3" not in said
