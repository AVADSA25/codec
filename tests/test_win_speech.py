"""CODEC's voice and hearing on Windows (docs/WINDOWS-PORT-DESIGN.md, stage 2). No download, no model, no speaker."""
import hashlib
import io
import json
import re
import shutil
import subprocess
import sys
import wave
import zipfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
import codec_config  # noqa: E402
import codec_win  # noqa: E402
import codec_win_speech as speech  # noqa: E402
import win_stt_server as stt  # noqa: E402
import win_tts_server as tts  # noqa: E402


def _wav(seconds=0.1, rate=16000, channels=1) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x01\x00" * int(seconds * rate) * channels)
    return out.getvalue()


# ── the files ────────────────────────────────────────────────────────────────

class _Web:
    """requests.get for one body."""
    def __init__(self, body):
        self.body = body

    def get(self, url, **k):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def raise_for_status(self):
        pass

    def iter_content(self, size):
        yield self.body


def _entry(body, **more):
    return {"what": "x", "url": "https://example.com/x", "size": len(body), "sha256": hashlib.sha256(body).hexdigest(),
            **more}


def test_every_file_is_pinned_to_one_published_version():
    entries = json.loads((REPO / "packaging/windows/speech.json").read_text(encoding="utf-8"))["files"]
    assert entries
    for e in entries:
        assert re.fullmatch(r"[0-9a-f]{64}", e["sha256"]) and e["size"] > 1000, e
        assert re.match(r"https://huggingface\.co/[\w./-]+/resolve/[0-9a-f]{40}/|"
                        r"https://github\.com/ggml-org/whisper\.cpp/releases/download/b?v?[\d.]+/", e["url"]), e["url"]


@pytest.mark.parametrize("change", [lambda b: b[:-1], lambda b: b + b"x", lambda b: b"X" + b[1:]])
def test_a_changed_file_is_never_used(tmp_path, monkeypatch, change):
    body = b"model" * 100
    monkeypatch.setattr(speech, "target", lambda *a: str(tmp_path / "speech" / "m.bin"))
    speech.get(_entry(body), _Web(body))
    assert (tmp_path / "speech" / "m.bin").read_bytes() == body
    (tmp_path / "speech" / "m.bin").unlink()
    with pytest.raises(ValueError):
        speech.get(_entry(body), _Web(change(body)))
    assert list((tmp_path / "speech").iterdir()) == []


def test_only_the_program_and_its_libraries_come_out_of_the_archive(tmp_path, monkeypatch):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name in ("Release/whisper-server.exe", "Release/whisper.dll", "Release/ggml-cpu.dll", "../../ggml-evil.dll",
                     "Release/whisper-cli.exe", "Release/ggml.txt"):
            z.writestr(name, name)
    body = out.getvalue()
    monkeypatch.setattr(speech, "target", lambda *a: str(tmp_path / "speech" / "whisper"))
    speech.get(_entry(body, unpack=True), _Web(body))
    assert sorted(p.name for p in (tmp_path / "speech" / "whisper").iterdir()) == [
        "ggml-cpu.dll", "ggml-evil.dll", "whisper-server.exe", "whisper.dll"]
    assert sorted(p.name for p in tmp_path.rglob("*") if p.is_file()) == [
        "ggml-cpu.dll", "ggml-evil.dll", "whisper-server.exe", "whisper.dll"]


@pytest.mark.parametrize("server", [stt, tts])
def test_a_server_without_its_files_says_why_and_ends_quietly(server, monkeypatch, capsys):
    monkeypatch.setattr(speech, "missing", lambda: [{"what": "the voice"}])
    assert server.main([]) == 0
    assert "start install.ps1 again" in capsys.readouterr().out


# ── hearing ──────────────────────────────────────────────────────────────────

@pytest.fixture
def whisper(monkeypatch):
    seen = SimpleNamespace(bodies=[], answer=httpx.Response(200, json={"text": " Hello\n there. "}))

    def answer(request):
        seen.bodies.append(request.read())
        return seen.answer
    monkeypatch.setitem(stt.ENGINE, "url", "http://inner")
    monkeypatch.setattr(stt, "_TRANSPORT", httpx.MockTransport(answer))
    seen.client = TestClient(stt.app)
    seen.send = lambda audio, **form: seen.client.post("/v1/audio/transcriptions", files={"file": ("a", audio, "audio/wav")},
                                                       data=form)
    return seen


def test_a_recording_becomes_one_line_of_text(whisper):
    r = whisper.send(_wav(), language="en", model="any")
    assert r.status_code == 200 and r.json() == {"text": "Hello there."}
    assert b'name="language"\r\n\r\nauto' in whisper.bodies[0], "as on the Mac: only pin_language names the language"
    whisper.send(_wav(), pin_language="en")
    assert b'name="language"\r\n\r\nen' in whisper.bodies[1]


@pytest.mark.parametrize("kind", ["VORBIS", "OPUS"])                   # Telegram's voice messages are OPUS
def test_other_sound_files_are_changed_to_wav_first(whisper, kind):
    import soundfile
    out = io.BytesIO()
    soundfile.write(out, np.zeros((4800, 2), dtype="float32"), 48000, format="OGG", subtype=kind)
    assert whisper.send(out.getvalue()).status_code == 200
    assert b"RIFF" in whisper.bodies[0] and b"OggS" not in whisper.bodies[0]


def test_what_cannot_be_read_or_heard_is_an_error_never_text(whisper):
    assert whisper.send(b"\x1aE\xdf\xa3" + bytes(900)).status_code == 415 and whisper.bodies == []
    whisper.answer = httpx.Response(200, json={"error": "failed to process audio"})
    assert whisper.send(_wav()).status_code == 502
    whisper.answer = httpx.Response(500, text="no")
    assert whisper.send(_wav()).status_code == 502
    assert whisper.client.get("/health").status_code == 503


# ── the voice ────────────────────────────────────────────────────────────────

@pytest.fixture
def voice(monkeypatch, tmp_path):
    for name in ("am_adam", "af_bella"):
        (tmp_path / f"{name}.bin").write_bytes(b"v")
    monkeypatch.setattr(speech, "VOICES", str(tmp_path))
    asked = []

    def speak(text, name, speed, kind):
        asked.append((name, speed, kind))
        return tts.encoded(np.zeros(tts.RATE, dtype="float32"), kind) if text != "..." else b""
    monkeypatch.setitem(tts.ENGINE, "kokoro", SimpleNamespace(speak=speak))
    return SimpleNamespace(asked=asked, say=lambda **j: TestClient(tts.app).post("/v1/audio/speech", json=j))


def test_speech_is_mp3_as_from_the_macs_server_or_wav_when_asked(voice):
    r = voice.say(input="Hello.", voice="af_bella", speed=1.1)
    assert r.headers["content-type"] == "audio/mpeg" and r.content[:4] != b"RIFF"
    r = voice.say(input="Hello.", response_format="wav")
    assert r.headers["content-type"] == "audio/wav" and wave.open(io.BytesIO(r.content)).getframerate() == tts.RATE
    assert voice.asked == [("af_bella", 1.1, "mp3"), ("am_adam", 1.0, "wav")]


def test_a_second_of_mp3_has_the_size_the_voice_call_counts_with():
    import codec_voice
    sound = np.sin(np.arange(tts.RATE * 5) / 20) * 0.3 + np.random.default_rng(1).normal(0, 0.02, tts.RATE * 5)
    size = len(tts.encoded(sound.astype("float32"), "mp3")) / 5
    assert abs(size - 8000) < 800, codec_voice.TTS_BYTES_PER_SEC


@pytest.mark.parametrize("name", ["../../secret", "C:\\x", "nobody", None])
def test_a_voice_that_is_not_there_is_never_a_path(voice, name):
    assert voice.say(input="Hello.", voice=name).status_code == 200
    assert voice.asked == [("am_adam", 1.0, "mp3")]


def test_limits_of_the_voice(voice):
    assert voice.say(input=" ").status_code == 400
    assert voice.say(input="a" * (tts.MAX_CHARS + 1)).status_code == 413
    assert voice.say(input="...").status_code == 422
    voice.say(input="Hello.", speed=90)
    voice.say(input="Hello.", speed=0.01)
    assert [a[1] for a in voice.asked[-2:]] == [2.0, 0.5]


def test_long_text_is_spoken_in_sentences_and_nothing_is_lost():
    text = "One two three. " * 60 + "a" * 700
    parts = tts.pieces(text)
    assert len(parts) > 3 and "".join("".join(parts).split()) == "".join(text.split())


# ── codec_win.speak ──────────────────────────────────────────────────────────

def test_codecs_voice_is_first_and_windows_own_voice_is_the_fallback(monkeypatch):
    import requests
    played, own = [], []
    monkeypatch.setattr(codec_config, "TTS_ENGINE", "kokoro")
    monkeypatch.setattr(codec_win, "play_wav", lambda path: played.append(Path(path).read_bytes()) or True)
    monkeypatch.setattr(codec_win, "_windows_voice", lambda text: own.append(text) or True)
    monkeypatch.setattr(requests, "post", lambda *a, **k: SimpleNamespace(status_code=200, content=_wav()))
    assert codec_win.speak("Hello.") is True and played == [_wav()] and own == []
    monkeypatch.setattr(requests, "post", lambda *a, **k: SimpleNamespace(status_code=500, content=b"no"))
    assert codec_win.speak("One.") is True

    def refused(*a, **k):
        raise requests.ConnectionError("nothing there")
    monkeypatch.setattr(requests, "post", refused)
    assert codec_win.speak("Two.") is True
    monkeypatch.setattr(codec_config, "TTS_ENGINE", "disabled")
    monkeypatch.setattr(requests, "post", lambda *a, **k: pytest.fail("the voice is off"))
    codec_win.speak("Three.")
    assert own == ["One.", "Two.", "Three."] and len(played) == 1


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_the_page_sends_its_recording_as_a_wav_whisper_can_read():
    shell = (REPO / "static" / "codec-shell.js").read_text(encoding="utf-8")
    made = shell[shell.index("  function dictWav(blob) {"):shell.index("  function dictUpload(")]
    out = subprocess.run(["node", "-e", """
        globalThis.OfflineAudioContext = class { decodeAudioData() { return Promise.resolve({length: 1600, numberOfChannels: 2,
            getChannelData: function (c) { return new Float32Array(1600).fill(c ? 1 : 0); }}); } };
        """ + made + """
        dictWav(new Blob(['x'])).then(function (b) { return b.arrayBuffer(); })
            .then(function (a) { process.stdout.write(Buffer.from(a).toString('hex')); });"""],
                         capture_output=True, text=True, timeout=30, check=True).stdout
    with wave.open(io.BytesIO(bytes.fromhex(out))) as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()) == (1, 2, 16000, 1600)
        assert set(np.frombuffer(w.readframes(1600), dtype="<i2")) == {16383}, "both channels mixed"
