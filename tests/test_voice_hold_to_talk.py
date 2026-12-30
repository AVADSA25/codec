"""Hold the circle to talk: every word from the press to the release reaches CODEC, also right after (or while) it speaks.
Before, the server ignored the microphone until 2.5 s after CODEC's last word, and the page started the hold 200 ms late."""
import asyncio
import json
import re
import shutil
import subprocess
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

import codec_voice
from test_voice_live_pipeline import Call, isolated  # noqa: F401

REPO = Path(__file__).resolve().parents[1]
LOUD = b"\x00\x20" * 4096      # 256 ms, as the page sends it
SOFT = b"\x32\x00" * 4096      # under the speech threshold
MS = 4096 / 16.0


def text(kind):
    return {"type": "websocket.receive", "text": json.dumps({"type": kind})}


def sound(chunk):
    return {"type": "websocket.receive", "bytes": chunk}


def run(isolated, monkeypatch, *frames, **state):  # noqa: F811
    """The microphone loop over these frames; the sentences it queued."""
    async def go():
        c = Call(isolated, monkeypatch)
        c.p._warmed_up = True
        for k, v in state.items():
            setattr(c.p, k, v)
        c.ws.receive = AsyncMock(side_effect=[*frames, {"type": "websocket.disconnect"}])
        await c.p._audio_receiver()
        said = []
        while not c.p.utterance_queue.empty():
            said.append(c.p.utterance_queue.get_nowait())
        return c, said[:-1]      # the last one is the hang-up
    return asyncio.run(go())


def just_spoke():
    return {"last_tts_end": time.monotonic() + 1.0}      # and for 2.5 s after that the microphone is ignored


def test_a_hold_right_after_codec_spoke_keeps_every_word(isolated, monkeypatch):  # noqa: F811
    frames = [text("hold_start"), sound(SOFT), sound(LOUD), sound(LOUD), text("your_turn")]
    _, said = run(isolated, monkeypatch, *frames, **just_spoke())
    assert said == [SOFT + LOUD + LOUD]


def test_without_the_hold_the_echo_guard_is_what_it_was(isolated, monkeypatch):  # noqa: F811
    _, said = run(isolated, monkeypatch, sound(LOUD), sound(LOUD), text("your_turn"), **just_spoke())
    assert said == []


def test_the_guard_is_back_after_letting_go(isolated, monkeypatch):  # noqa: F811
    frames = [text("hold_start"), sound(LOUD), sound(LOUD), text("your_turn"), sound(LOUD), sound(LOUD), text("your_turn")]
    c, said = run(isolated, monkeypatch, *frames, **just_spoke())
    assert said == [LOUD + LOUD] and c.p.holding is False


def test_a_pause_while_holding_does_not_send(isolated, monkeypatch):  # noqa: F811
    monkeypatch.setattr(codec_voice, "VAD_SILENCE_DURATION", -1.0)      # any quiet piece would end a sentence
    frames = [sound(LOUD), sound(LOUD), sound(SOFT), sound(LOUD)]
    _, said = run(isolated, monkeypatch, text("hold_start"), *frames, text("your_turn"))
    assert said == [LOUD + LOUD + SOFT + LOUD]
    _, said = run(isolated, monkeypatch, *frames)
    assert said == [LOUD + LOUD + SOFT], "hands free, the pause still sends"


def test_a_silent_hold_sends_nothing_and_says_listening(isolated, monkeypatch):  # noqa: F811
    c, said = run(isolated, monkeypatch, text("hold_start"), *[sound(SOFT)] * 40, text("your_turn"))
    assert said == [] and not c.p.audio_buffer
    assert [m["status"] for m in c.jsons("status")] == ["listening"]


def test_talking_in_a_hold_stops_an_answer_on_its_way(isolated, monkeypatch):  # noqa: F811
    normal = b"\xbc\x04" * 4096      # 1212: speech, but not loud enough to interrupt hands free
    talk = [sound(normal)] * (int(codec_voice.INTERRUPT_MIN_SECONDS * 1000 / MS) + 1)
    c, _ = run(isolated, monkeypatch, text("hold_start"), *talk, processing=True, **just_spoke())
    assert c.p.interrupted.is_set()
    c, _ = run(isolated, monkeypatch, *talk, processing=True, **just_spoke())
    assert not c.p.interrupted.is_set()
    c, _ = run(isolated, monkeypatch, text("hold_start"), talk[0], text("your_turn"), processing=True, **just_spoke())
    assert not c.p.interrupted.is_set(), "a tap does not throw an answer away"


def test_cutting_codec_off_ends_the_echo_guard_there(isolated, monkeypatch):  # noqa: F811
    c, _ = run(isolated, monkeypatch, text("interrupt"), last_tts_end=time.monotonic() + 20)
    assert c.p.last_tts_end <= time.monotonic(), "it waited for the end of sound that was never played"


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_the_page_counts_from_the_press_and_sends_after_the_last_sound():
    page = (REPO / "codec_voice.html").read_text(encoding="utf-8")
    hold = re.search(r"\(function\(\) \{\s+var avatar = document\.getElementById\('avatarWrap'\);.*?\n    \}\)\(\);", page, re.S).group(0)
    js = """
      var log = [], on = {}, timers = [], isInCall = true, isHolding = false, isPlaying = false, navigator = {};
      var WebSocket = {OPEN: 1}, ws = {readyState: 1, send: function (m) { log.push(JSON.parse(m).type); }};
      var el = {classList: {add: function () {}, remove: function () {}}, addEventListener: function (k, f) { on[k] = f; }};
      var document = {getElementById: function () { return el; }}, window = {addEventListener: function (k, f) { on[k] = f; }};
      function setTimeout(f, ms) { timers.push([f, ms]); return timers.length; }
      function clearTimeout(i) { if (i) timers[i - 1] = null; }
      function tick() { var t = timers; timers = []; t.forEach(function (x) { if (x) x[0](); }); }
      function applyMute() { log.push(isHolding ? 'mic' : 'mic-as-set'); }
      function setState(s) { log.push(s); }
      function stopSpeaking() { log.push('interrupt'); isPlaying = false; }
      var ev = {preventDefault: function () {}};
      function show(name) { console.log(name + ': ' + log.join(' ')); log = []; }
      HOLD
      isPlaying = true; on.mousedown(ev); show('press');
      on.mouseup(ev); show('let go'); console.log('wait: ' + timers[0][1]); tick(); show('sent');
      on.mouseleave(ev); tick(); show('leave');
      on.mousedown(ev); on.mouseup(ev); on.mousedown(ev); tick(); show('again');
      on.blur(); tick(); show('blur');
      isInCall = false; on.mousedown(ev); show('no call');""".replace("HOLD", hold)
    out = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=20)
    assert [s.rstrip() for s in out.stdout.splitlines()] == [
        "press: interrupt mic hold_start",
        "let go: processing",
        "wait: 300",
        "sent: your_turn mic-as-set",
        "leave:",
        "again: mic hold_start processing your_turn mic-as-set mic hold_start",
        "blur: processing your_turn mic-as-set",
        "no call:"], out.stderr
    assert int(re.search(r"tail = setTimeout\(release, (\d+)\)", hold).group(1)) > MS
