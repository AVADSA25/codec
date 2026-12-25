"""CODEC's voice on Windows: Kokoro on the processor, at the address and with the answers of the Mac's voice server.

    python scripts/win_tts_server.py [--port 8085]

misaki turns English into sounds, codec_letter_sounds covers the words it does not know (espeak is GPL and stays
out), and onnxruntime speaks them. The answer is MP3, or WAV when the caller asks for it. docs/WINDOWS-PORT-DESIGN.md.
"""
import argparse
import asyncio
import contextlib
import io
import json
import os
import re
import sys
import threading
import time

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import uvicorn
from fastapi import FastAPI
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

import codec_models
import codec_win_speech

RATE = 24000
MAX_SOUNDS = 508                                     # Kokoro reads 510 at a time, two of them mark start and end
MAX_CHARS = 5000
DEFAULT_VOICE = "am_adam"
_PIECE = 280                                         # characters: about 20 seconds of speech


def pieces(text: str) -> list:
    """The text in parts of whole sentences, short enough for the model."""
    out, now = [], ""
    for sentence in re.split(r"(?<=[.!?:;])\s+|\n+", text.strip()):
        while len(sentence) > _PIECE:                # one endless sentence: cut at a comma or a space
            cut = max(sentence.rfind(", ", 0, _PIECE) + 1, sentence.rfind(" ", 0, _PIECE)) or _PIECE
            out, now = out + [now] * bool(now) + [sentence[:cut].strip()], ""
            sentence = sentence[cut:].strip()
        if now and len(now) + len(sentence) >= _PIECE:
            out, now = out + [now], ""
        now = f"{now} {sentence}".strip()
    return [p for p in out + [now] if p]


def encoded(sound, kind: str) -> bytes:
    """MP3 at 64 kbit/s, as codec_voice.TTS_BYTES_PER_SEC counts on, or WAV."""
    import soundfile
    out = io.BytesIO()
    if kind == "wav":
        soundfile.write(out, sound, RATE, format="WAV", subtype="PCM_16")
    else:
        soundfile.write(out, sound, RATE, format="MP3", bitrate_mode="CONSTANT", compression_level=0.6)
    return out.getvalue()


class Kokoro:
    """The model, one sentence at a time. Everything heavy is loaded here, once."""

    def __init__(self):
        import numpy
        import onnxruntime
        from misaki import en

        from tts_server import stand_in
        options = onnxruntime.SessionOptions()
        options.log_severity_level = 3
        self.np = numpy
        self.model = onnxruntime.InferenceSession(codec_win_speech.KOKORO_MODEL, options,
                                                  providers=["CPUExecutionProvider"])
        with open(codec_win_speech.KOKORO_SOUNDS, encoding="utf-8") as f:
            self.ids = json.load(f)["model"]["vocab"]
        guess = stand_in().EspeakFallback
        self.read = {"a": en.G2P(trf=False, british=False, fallback=guess(british=False), unk=""),
                     "b": en.G2P(trf=False, british=True, fallback=guess(british=True), unk="")}
        self.styles, self.lock = {}, threading.Lock()

    def style(self, voice: str):
        if voice not in self.styles:
            path = os.path.join(codec_win_speech.VOICES, voice + ".bin")
            self.styles[voice] = self.np.fromfile(path, dtype=self.np.float32).reshape(-1, 1, 256)
        return self.styles[voice]

    def sounds(self, text: str, voice: str) -> list:
        said, _ = self.read["b" if voice[:1] == "b" else "a"](text)
        ids = [self.ids[c] for c in said or "" if c in self.ids]
        return [ids[i:i + MAX_SOUNDS] for i in range(0, len(ids), MAX_SOUNDS)]

    def speak(self, text: str, voice: str, speed: float, kind: str = "wav") -> bytes:
        """The text as MP3 or WAV, or b"" when nothing in it can be said."""
        np, parts = self.np, []
        with self.lock:
            style = self.style(voice)
            for piece in pieces(text):
                for ids in self.sounds(piece, voice):
                    sound = self.model.run(None, {"input_ids": np.array([[0, *ids, 0]], dtype=np.int64),
                                                  "style": style[min(len(ids), len(style) - 1)],
                                                  "speed": np.array([speed], dtype=np.float32)})[0]
                    parts.append(np.asarray(sound).reshape(-1))
        if not parts:
            return b""
        return encoded(np.clip(np.concatenate(parts), -1, 1), kind)


ENGINE = {"kokoro": None}
app = FastAPI()


class Wanted(BaseModel):
    input: str
    model: str = ""
    voice: str | None = None
    speed: float | None = 1.0
    response_format: str | None = "mp3"


def voices() -> list:
    try:
        return sorted(f[:-4] for f in os.listdir(codec_win_speech.VOICES) if f.endswith(".bin"))
    except OSError:
        return []


@app.post("/v1/audio/speech")
async def speech(wanted: Wanted):
    if not wanted.input.strip():
        return JSONResponse({"error": "no text"}, status_code=400)
    if len(wanted.input) > MAX_CHARS:
        return JSONResponse({"error": f"at most {MAX_CHARS} characters"}, status_code=413)
    voice = wanted.voice if wanted.voice in voices() else DEFAULT_VOICE    # only names from the folder become a path
    speed = min(2.0, max(0.5, wanted.speed or 1.0))
    kind = "wav" if wanted.response_format == "wav" else "mp3"
    audio = await asyncio.to_thread(ENGINE["kokoro"].speak, wanted.input, voice, speed, kind)
    if not audio:
        return JSONResponse({"error": "nothing to say in this text"}, status_code=422)
    return Response(audio, media_type="audio/wav" if kind == "wav" else "audio/mpeg")


@app.get("/v1/models")
async def models():
    return {"object": "list", "data": [{"id": codec_models.default_for("tts"), "object": "model"}]}


@app.get("/health")
async def health():
    return {"status": "ok"}


def main(argv: list) -> int:
    args = argparse.ArgumentParser()
    args.add_argument("--port", type=int, default=8085)
    port = args.parse_args(argv).port
    why = codec_win_speech.problem()
    if why:
        print(why, flush=True)
        return 0                                     # nothing to do yet: the supervisor looks again later
    began = time.monotonic()
    ENGINE["kokoro"] = Kokoro()
    ENGINE["kokoro"].speak("Ready.", DEFAULT_VOICE, 1.0)
    print(f"[voice] loaded in {time.monotonic() - began:.1f} s, listening on http://127.0.0.1:{port}", flush=True)
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    with contextlib.suppress(KeyboardInterrupt):         # how the supervisor ends a service
        asyncio.run(server.serve(sockets=codec_win_speech.sockets(port)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
