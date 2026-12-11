"""Start CODEC's speech server, mlx_audio.server, so that it also works in the paid app
(docs/BUYER-SPEECH-SERVER-DESIGN.md).

The paid app ships no GPL code and no ffmpeg. Four things are put right before the server starts;
on a Mac that has the packages (the Studio) the first two change nothing:

  - espeak (GPL) missing: Kokoro cannot start without misaki's espeak module, so a stand-in takes its
    place and sounds out unknown words with codec_letter_sounds. English only.
  - ffmpeg missing: a request for mp3, the server's default, gets 200 and an empty file. It gets wav.
  - the voice model the app downloaded to ~/.codec/models/kokoro-82m is used when it is there.
  - the server makes a "logs" folder where it runs, which in the app is inside the signed bundle: it
    goes to the temp folder.

Arguments are mlx_audio.server's own. Standard library and codec_letter_sounds, apart from mlx_audio.
"""
import importlib
import json
import os
import shutil
import sys
import tempfile
import types

KOKORO = "Kokoro-82M-bf16"     # the last part of the id CODEC asks for (codec_models)
MODEL_DIR = "~/.codec/models/kokoro-82m"
SPEECH_PATH = "/v1/audio/speech"
NO_FFMPEG_NEEDED = ("wav", "pcm")


def stand_in():
    """A misaki.espeak module without espeak."""
    import codec_letter_sounds

    class EspeakFallback:
        def __init__(self, british=False, **_):
            pass

        def __call__(self, token):
            said = codec_letter_sounds.sounds(token.text)
            return (said, 2) if said else (None, None)     # 2: misaki's rating for a guess

    class EspeakG2P:
        def __init__(self, language="", **_):
            raise RuntimeError(f"this Mac speaks English only; {language} needs espeak, which is not installed")

    module = types.ModuleType("misaki.espeak")
    module.EspeakFallback, module.EspeakG2P = EspeakFallback, EspeakG2P
    return module


def install_stand_in():
    """True when the stand-in was needed and is in place."""
    try:
        importlib.import_module("misaki.espeak")
        return False
    except ImportError:
        pass
    try:
        misaki = importlib.import_module("misaki")
    except ImportError:
        print("tts_server: misaki is not installed, so Kokoro cannot speak", file=sys.stderr)
        return False
    misaki.espeak = sys.modules["misaki.espeak"] = stand_in()
    return True


def local_model(name, folder=None):
    """The app's own copy of the Kokoro model when it is complete, else the name unchanged."""
    folder = os.path.expanduser(folder or os.environ.get("CODEC_TTS_MODEL_DIR") or MODEL_DIR)
    if str(name).rsplit("/", 1)[-1] == KOKORO and os.path.isfile(os.path.join(folder, "config.json")) \
            and any(f.endswith(".safetensors") for f in os.listdir(folder)):
        return folder
    return name


class WavWithoutFfmpeg:
    """ASGI layer: a speech request in a format that needs ffmpeg asks for wav instead."""

    def __init__(self, app, which=shutil.which):
        self.app, self.which = app, which

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or scope.get("method") != "POST" \
                or scope.get("path") != SPEECH_PATH or self.which("ffmpeg"):
            return await self.app(scope, receive, send)
        body, more = b"", True
        while more:
            message = await receive()
            if message["type"] != "http.request":          # the caller hung up
                return None
            body += message.get("body", b"")
            more = message.get("more_body", False)
        try:
            wanted = json.loads(body)
            if isinstance(wanted, dict) and wanted.get("response_format") not in NO_FFMPEG_NEEDED:
                body = json.dumps({**wanted, "response_format": "wav"}).encode()
        except ValueError:
            pass                                           # the server answers a bad request itself
        headers = [(k, v) for k, v in scope["headers"] if k.lower() != b"content-length"]
        scope = {**scope, "headers": headers + [(b"content-length", str(len(body)).encode())]}
        sent = False

        async def replay():
            nonlocal sent
            if sent:
                return await receive()
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}

        return await self.app(scope, replay, send)


def main(argv):
    sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))   # codec_letter_sounds
    if install_stand_in():
        print("tts_server: no espeak, unknown words are read by their spelling", file=sys.stderr)
    if not any(a == "--log-dir" or a.startswith("--log-dir=") for a in argv):
        argv = [*argv, "--log-dir", os.path.join(tempfile.gettempdir(), "codec-tts")]
    from mlx_audio import server                           # uvicorn serves this same module
    load = server.load_model
    server.load_model = lambda name: load(local_model(name))
    server.app.add_middleware(WavWithoutFfmpeg)
    sys.argv = ["mlx_audio.server", *argv]
    server.main()


if __name__ == "__main__":
    main(sys.argv[1:])
