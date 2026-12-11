"""The speech server's launcher and its spelling table (docs/BUYER-SPEECH-SERVER-DESIGN.md).

That it really speaks is checked in CI's macOS job: packaging/macos/verify/speech_server.py.
"""
import asyncio
import importlib.util
import json
import re
import sys
import types
from pathlib import Path

import pytest

import codec_letter_sounds as ls

REPO = Path(__file__).resolve().parent.parent
# Kokoro's own symbols (config.json "vocab"); a symbol that is not here is dropped in silence.
KOKORO = set("AIOQSTWYᵊabcdefhijklmnopqrstuvwxyzɑɐɒæβɔɕçɖðʤəɚɛɜɟɡɥɨɪʝɯɰŋɳɲɴøɸθœɹɾɻʁɽʂʃʈʧʊʋʌɣɤχʎʒʔˈˌːʰʲᵻ")


@pytest.fixture
def launcher():
    spec = importlib.util.spec_from_file_location("tts_server", REPO / "scripts" / "tts_server.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("word", ["Mikkel", "Siobhán", "Nguyễn", "Łukasz", "Søren", "xx", "Xiomara", "c", "ee", "Straße"])
def test_every_word_gets_sounds_kokoro_knows(word):
    said = ls.sounds(word)
    assert said and set(said) <= KOKORO


def test_every_symbol_in_the_table_is_one_kokoro_knows():
    assert set("".join(ls.SOUNDS.values()) + "".join(ls._SOFT.values()) + "".join(ls._LAST.values())) <= KOKORO


@pytest.mark.parametrize("word", ["", None, "42", "東京", "---", "🙂"])
def test_a_word_with_no_latin_letter_gives_nothing_and_never_raises(word):
    assert ls.sounds(word) == ""


def test_the_stand_in_answers_misaki_and_only_when_espeak_is_missing(launcher, monkeypatch):
    misaki = types.ModuleType("misaki")
    misaki.__path__ = []                                      # a package with no espeak in it
    monkeypatch.setitem(sys.modules, "misaki", misaki)
    monkeypatch.delitem(sys.modules, "misaki.espeak", raising=False)
    try:
        assert launcher.install_stand_in() is True
        fallback = sys.modules["misaki.espeak"].EspeakFallback(british=False)
        assert fallback(types.SimpleNamespace(text="Mikkel")) == (ls.sounds("Mikkel"), 2)
        assert fallback(types.SimpleNamespace(text="東京")) == (None, None)
        with pytest.raises(RuntimeError, match="English only"):
            sys.modules["misaki.espeak"].EspeakG2P(language="fr-fr")
    finally:
        sys.modules.pop("misaki.espeak", None)
    real = types.ModuleType("misaki.espeak")
    monkeypatch.setitem(sys.modules, "misaki.espeak", real)
    assert launcher.install_stand_in() is False and sys.modules["misaki.espeak"] is real


def test_the_apps_own_model_is_used_only_when_it_is_complete(launcher, tmp_path):
    name = "mlx-community/Kokoro-82M-bf16"
    assert launcher.local_model(name, str(tmp_path / "none")) == name
    (tmp_path / "config.json").write_text("{}")
    (tmp_path / "kokoro-v1_0.pth").write_bytes(b"x")          # the older app's download
    assert launcher.local_model(name, str(tmp_path)) == name
    (tmp_path / "kokoro-v1_0.safetensors").write_bytes(b"x")
    assert launcher.local_model(name, str(tmp_path)) == str(tmp_path)
    other = "mlx-community/Qwen3-TTS-12Hz-1.7B-Base-bf16"     # voice 02: never replaced
    assert launcher.local_model(other, str(tmp_path)) == other


def _through(launcher, body, ffmpeg=None, path="/v1/audio/speech"):
    """What the server behind the layer receives: (body, content-length)."""
    got = {}

    async def app(scope, receive, send):
        data, more = b"", True
        while more:
            m = await receive()
            data, more = data + m["body"], m.get("more_body", False)
        got["body"], got["length"] = data, dict(scope["headers"]).get(b"content-length")

    half = len(body) // 2
    queue = [{"type": "http.request", "body": body[:half], "more_body": True},
             {"type": "http.request", "body": body[half:], "more_body": False}]

    async def receive():
        return queue.pop(0)

    scope = {"type": "http", "method": "POST", "path": path,
             "headers": [(b"content-length", str(len(body)).encode())]}
    asyncio.run(launcher.WavWithoutFfmpeg(app, which=lambda _: ffmpeg)(scope, receive, None))
    return got["body"], got["length"]


@pytest.mark.parametrize("asked", [None, "mp3", "flac", "opus"])
def test_without_ffmpeg_a_format_that_needs_it_becomes_wav(launcher, asked):
    body = {"model": "m", "input": "héllo"} | ({"response_format": asked} if asked else {})
    sent, length = _through(launcher, json.dumps(body).encode())
    assert json.loads(sent) == {"model": "m", "input": "héllo", "response_format": "wav"}
    assert int(length) == len(sent)


@pytest.mark.parametrize("raw,kw", [
    (b'{"input": "a", "response_format": "wav"}', {}),
    (b'{"input": "a", "response_format": "pcm", "stream": true}', {}),       # the live voice
    (b'{"input": "a"}', {"ffmpeg": "/opt/homebrew/bin/ffmpeg"}),             # the Studio
    (b'{"input": "a"}', {"path": "/v1/audio/transcriptions"}),
    (b"not json", {}),
])
def test_every_other_request_goes_through_unchanged(launcher, raw, kw):
    assert _through(launcher, raw, **kw) == (raw, str(len(raw)).encode())


def test_the_arguments_reach_the_server_as_they_are(launcher, monkeypatch):
    server = types.ModuleType("mlx_audio.server")
    seen = {}
    server.load_model = lambda name: name
    server.app = types.SimpleNamespace(add_middleware=lambda layer: seen.update(layer=layer))
    server.main = lambda: seen.update(argv=list(sys.argv))
    package = types.ModuleType("mlx_audio")
    package.server = server
    monkeypatch.setitem(sys.modules, "mlx_audio", package)
    monkeypatch.setitem(sys.modules, "mlx_audio.server", server)
    monkeypatch.setattr(launcher, "install_stand_in", lambda: False)
    monkeypatch.setattr(sys, "argv", ["pytest"])
    monkeypatch.setattr(sys, "path", list(sys.path))
    args = ["--host", "127.0.0.1", "--port", "8085", "--log-dir", "x"]
    launcher.main(args)
    assert seen["argv"] == ["mlx_audio.server", *args] and seen["layer"] is launcher.WavWithoutFfmpeg


def test_the_app_ships_the_launcher_and_starts_the_server_with_it():
    assert "scripts/tts_server.py --host 127.0.0.1 --port 8085" in (REPO / "ecosystem.config.js").read_text()
    assert 'cp "$REPO/scripts/tts_server.py"' in (REPO / "packaging/macos/build_app.sh").read_text()
    models = json.loads((REPO / "packaging/macos/models.json").read_text())["models"]
    import codec_models
    repo = next(m["repo"] for m in models if m["name"] == "kokoro-82m")
    assert repo == codec_models.default_for("tts"), "the app downloads another voice model than CODEC asks for"
    launcher = (REPO / "scripts/tts_server.py").read_text()
    assert re.search(r'^KOKORO = "(.+?)"', launcher, re.M).group(1) == repo.rsplit("/", 1)[-1]
