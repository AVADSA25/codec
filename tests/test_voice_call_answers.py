"""A voice call that answers, or says why not (docs/VOICE-CALL-ANSWERS-DESIGN.md): the greeting comes at once in the call's own
voice, the call listens from its first second, a late model is announced, and the page never says "Listening" during a turn."""
from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

import codec_tts
import codec_voice
from test_voice_live_pipeline import KOKORO, SECOND, Call, FakeTTS, isolated, live_on  # noqa: F401  (isolated is a fixture)

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def quick(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEC_TTS_STATE_DIR", str(tmp_path / "state"))
    (tmp_path / "state").mkdir()
    monkeypatch.setattr(codec_tts, "warm_up", lambda *a, **k: True)
    monkeypatch.setattr(codec_voice, "_memory_short", lambda: False)


def model(monkeypatch, loaded):
    monkeypatch.setattr(codec_tts, "model_loaded", lambda *a, **k: loaded)


def slow_model(call, seconds, words=("Here is the answer.",)):
    closed = []

    async def reply(text):
        try:
            await asyncio.sleep(seconds)
            for w in words:
                yield w
        finally:
            closed.append(True)
    call.p.generate_response = reply
    return closed


# ── the greeting ────────────────────────────────────────────────────────────

def test_a_cold_clone_never_holds_up_the_greeting(isolated, monkeypatch):  # noqa: F811
    live_on(isolated)
    model(monkeypatch, False)

    async def go():
        c = Call(isolated, monkeypatch, tts=FakeTTS(lambda text: [0.3, SECOND, SECOND]))
        t0 = time.monotonic()
        task = asyncio.create_task(c.p._greet("Greetings."))
        while not c.frames("file"):
            await asyncio.sleep(0.01)
        first = time.monotonic() - t0
        await task
        return c, first
    c, first = asyncio.run(go())
    assert first < 0.25 and c.frames("file") == [KOKORO] and c.frames("pcm") == []
    assert c.tts.requests == ["Greetings."], "then the clone says it once, unheard, and the sound is kept"


def test_the_kept_greeting_is_played_at_once_without_asking_the_speech_server(isolated, monkeypatch):  # noqa: F811
    live_on(isolated)
    model(monkeypatch, True)

    async def go():
        first = Call(isolated, monkeypatch, tts=FakeTTS(lambda text: [SECOND, SECOND, SECOND[:100]]))
        await first.p._greet("Greetings.")
        second = Call(isolated, monkeypatch)
        await second.p._greet("Greetings.")
        other = Call(isolated, monkeypatch)
        await other.p._greet("Greetings, somebody else.")
        return first, second, other
    first, second, other = asyncio.run(go())
    assert first.tts.requests == ["Greetings.", "Greetings."]
    assert second.tts.requests == [] and second.frames("file") == []
    assert b"".join(f[8:] for f in second.frames("pcm")) == SECOND + SECOND + SECOND[:100]
    ahead = second.p.last_tts_end - time.monotonic()
    assert 1.0 < ahead < 2.5, "the echo guard covers the two seconds of sound"
    assert other.tts.requests, "another sentence is not taken from the first one's sound"


def test_another_clip_is_another_voice(isolated, monkeypatch, tmp_path):  # noqa: F811
    live_on(isolated)
    live = codec_tts.live_settings(isolated["cfg"])
    path = codec_tts._greeting_path(live, "Hi.")
    other = tmp_path / "other.wav"
    other.write_bytes(Path(live["ref_audio"]).read_bytes() + b"\0")
    assert codec_tts._greeting_path(dict(live, ref_audio=str(other)), "Hi.") != path


def test_a_clone_that_fails_keeps_nothing(isolated, monkeypatch):  # noqa: F811
    live_on(isolated)
    model(monkeypatch, False)

    async def go():
        c = Call(isolated, monkeypatch, tts=FakeTTS(lambda text: [SECOND, codec_tts.CloneBroke("timeout")]))
        await c.p._greet("Greetings.")
        return c
    c = asyncio.run(go())
    assert c.frames("file") == [KOKORO]
    assert codec_tts.stored_greeting(c.p._live_speech().settings, "Greetings.") is None


def test_the_call_listens_while_the_greeting_is_still_being_made(isolated, monkeypatch):  # noqa: F811
    live_on(isolated)
    model(monkeypatch, False)
    monkeypatch.setattr(codec_voice, "_warm_voice_llm", lambda *a, **k: None)

    async def go():
        c = Call(isolated, monkeypatch)

        async def slow_kokoro(text):
            await asyncio.sleep(0.5)
            return KOKORO
        c.p.synthesize = slow_kokoro
        c.p.save_to_memory = c.p.write_back_to_chat = lambda: None
        asked = []

        async def receive():
            asked.append(time.monotonic())
            await asyncio.sleep(0.05)
            return {"type": "websocket.disconnect"}
        c.ws.receive = receive
        t0 = time.monotonic()
        await asyncio.wait_for(c.p.run(), 20)
        return asked[0] - t0
    assert asyncio.run(go()) < 0.4


# ── a late model ────────────────────────────────────────────────────────────

def lines(c):
    return [m["text"] for m in c.jsons("transcript") if m["role"] == "system"]


def test_a_late_answer_is_announced_once_and_then_given(isolated, monkeypatch):  # noqa: F811
    live_on(isolated)
    monkeypatch.setattr(codec_voice, "LATE_NOTICE_S", 0.3)

    async def go():
        c = Call(isolated, monkeypatch)
        slow_model(c, 0.9)
        await c.turn()
        return c
    c = asyncio.run(go())
    assert lines(c) == [codec_voice.LATE_NOTICE]
    assert c.tts.requests == [codec_voice.LATE_NOTICE, "Here is the answer."], "said aloud, then the answer"
    assert c.jsons("transcript")[-1] == {"type": "transcript", "role": "assistant", "text": "Here is the answer."}


def test_the_second_notice_names_memory_only_when_the_mac_says_so(isolated, monkeypatch):  # noqa: F811
    monkeypatch.setattr(codec_voice, "LATE_NOTICE_S", 0.1)
    monkeypatch.setattr(codec_voice, "LATE_REASON_S", 0.4)
    for short, line in ((True, codec_voice.LATE_REASON_MEMORY), (False, codec_voice.LATE_REASON)):
        monkeypatch.setattr(codec_voice, "_memory_short", lambda short=short: short)

        async def go():
            c = Call(isolated, monkeypatch)
            slow_model(c, 1.2)
            await c.turn()
            return c
        assert lines(asyncio.run(go())) == [codec_voice.LATE_NOTICE, line]


def test_a_model_that_never_answers_ends_the_turn_with_a_sentence(isolated, monkeypatch):  # noqa: F811
    monkeypatch.setattr(codec_voice, "LATE_GIVE_UP_S", 0.5)

    async def go():
        c = Call(isolated, monkeypatch)
        closed = slow_model(c, 60)
        await c.turn()
        return c, closed
    c, closed = asyncio.run(go())
    assert closed == [True], "the request to the model is closed"
    assert c.jsons("transcript")[-1]["text"] == codec_voice.LATE_GIVE_UP
    assert c.jsons("status")[-1]["status"] == "listening"


def test_an_interrupt_ends_the_wait_for_the_first_word(isolated, monkeypatch):  # noqa: F811
    async def go():
        c = Call(isolated, monkeypatch)
        closed = slow_model(c, 60)
        turn = asyncio.create_task(c.turn())
        await asyncio.sleep(0.3)
        t0 = time.monotonic()
        c.p.interrupted.set()
        await turn
        return c, closed, time.monotonic() - t0
    c, closed, took = asyncio.run(go())
    assert closed == [True] and took < 1.0
    assert c.frames("file") == [] and c.jsons("transcript")[-1]["text"].endswith("[interrupted]")


def test_a_quick_answer_brings_no_notice(isolated, monkeypatch):  # noqa: F811
    async def go():
        c = Call(isolated, monkeypatch)
        await c.turn()
        return c
    assert lines(asyncio.run(go())) == []


def test_memory_pressure_is_read_from_macos(monkeypatch):
    import codec_heartbeat
    monkeypatch.undo()
    for out, short in (("1\n", False), ("2\n", True), ("4\n", True), (None, False), ("?", False)):
        monkeypatch.setattr(codec_heartbeat, "_mem_cmd", lambda args, out=out: out)
        assert codec_voice._memory_short() is short


def test_a_warm_up_that_is_already_running_is_not_doubled(monkeypatch):
    import codec_models
    probes = []
    monkeypatch.setattr(codec_models, "note_swap", lambda *a, **k: None)
    monkeypatch.setattr(codec_models, "probe", lambda *a, **k: probes.append(a))
    codec_voice._warm_voice_llm("m", "http://127.0.0.1:1/v1", False)
    with codec_models._WARM_LOCK:
        codec_voice._warm_voice_llm("m", "http://127.0.0.1:1/v1", False)
    codec_voice._warm_voice_llm("m", "http://127.0.0.1:1/v1", False)
    assert len(probes) == 2


# ── what the page shows ─────────────────────────────────────────────────────

@pytest.mark.parametrize("processing,shown", [(True, "processing"), (False, "listening")])
def test_an_empty_hold_tells_the_page_what_the_call_is_really_doing(isolated, monkeypatch, processing, shown):  # noqa: F811
    async def go():
        c = Call(isolated, monkeypatch)
        c.p.processing = processing
        c.ws.receive = AsyncMock(side_effect=[{"type": "websocket.receive", "text": json.dumps({"type": "your_turn"})},
                                              {"type": "websocket.disconnect"}])
        await c.p._audio_receiver()
        return c
    assert [m["status"] for m in asyncio.run(go()).jsons("status")] == [shown]


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_the_page_goes_back_to_working_not_listening_after_a_spoken_notice():
    page = (REPO / "codec_voice.html").read_text(encoding="utf-8")
    play = re.search(r"function onPlayState\(on\) \{.*?\n    \}\n", page, re.S).group(0)
    status = re.search(r"busySince = msg\.status === .*?;", page).group(0)
    js = f"""
      var busySince = 0, isPlaying = false, isInCall = true, levelRaf = 1, outAnalyser = null, seen = [];
      function setState(s) {{ seen.push(s); }} function setLevel() {{}}
      {play}
      function say(s) {{ var msg = {{status: s}}; {status} }}
      say('processing'); onPlayState(true); onPlayState(false);
      say('listening'); onPlayState(true); onPlayState(false);
      console.log(seen.join(' '));"""
    out = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=20)
    assert out.stdout.split() == ["speaking", "processing", "speaking", "listening"], out.stderr


def test_the_auto_page_wakes_the_model_when_it_opens():
    assert "fetch('/api/chat/warm', { method: 'POST'" in (REPO / "static/auto.js").read_text(encoding="utf-8")


def test_the_model_knows_it_can_read_projects_only_where_they_are_set(monkeypatch):
    import codec_config
    for cfg, told in (({"projects": {"roots": ["~/Projects"]}}, True), ({}, False), ({"projects": {}}, False)):
        monkeypatch.setattr(codec_config, "load_config", lambda cfg=cfg: cfg)
        assert ('"tell me about project"' in codec_voice._build_system_prompt()) is told
