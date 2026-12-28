"""CODEC's hearing on Windows: the address and the answers of whisper_server.py, with whisper.cpp behind it.

    python scripts/win_stt_server.py [--port 8084]

whisper-server.exe does the work, on a free port of this PC. This program starts it, ends it with itself, and turns
other recordings (a Telegram voice message is OGG) into the WAV it reads. docs/WINDOWS-PORT-DESIGN.md.
"""
import argparse
import asyncio
import contextlib
import io
import os
import socket
import subprocess
import sys
import wave

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx
import uvicorn
from fastapi import FastAPI, File, Form, UploadFile
from fastapi.responses import JSONResponse

import codec_models
import codec_win_speech

ENGINE = {"url": "", "proc": None}
WORK_S = 120.0
_TRANSPORT = None                                    # tests swap in an httpx.MockTransport


def as_wav(data: bytes) -> bytes:
    """The recording as WAV. Raises ValueError when it cannot be read."""
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return data
    import soundfile
    try:
        sound, rate = soundfile.read(io.BytesIO(data), dtype="int16", always_2d=True)
    except Exception as e:
        raise ValueError(f"cannot read this audio: {type(e).__name__}") from e
    out = io.BytesIO()
    with wave.open(out, "wb") as w:                  # whisper-server mixes the channels and changes the rate itself
        w.setnchannels(sound.shape[1])
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(sound.tobytes())
    return out.getvalue()


def command(port: int) -> list:
    """Started in the model's folder: whisper.cpp ends at once when the model's path holds a letter like the one in Zoë."""
    return [codec_win_speech.whisper_server(), "-m", os.path.basename(codec_win_speech.WHISPER_MODEL), "--host", "127.0.0.1",
            "--port", str(port), "-t", str(max(2, min(8, (os.cpu_count() or 4) // 2))), "-l", "auto"]


async def _ready() -> bool:
    try:
        async with httpx.AsyncClient(timeout=2, transport=_TRANSPORT) as c:
            return (await c.get(ENGINE["url"] + "/health")).status_code == 200
    except httpx.HTTPError:
        return False


async def _watch(server) -> None:
    """whisper-server ended by itself: end too, and the supervisor starts both again."""
    code = await asyncio.to_thread(ENGINE["proc"].wait)
    print(f"[whisper] whisper-server ended with code {code}", flush=True)
    server.should_exit = True


app = FastAPI()


@app.post("/v1/audio/transcriptions")
async def transcribe(file: UploadFile = File(...), language: str = Form(""), pin_language: str = Form("")):
    try:
        audio = await asyncio.to_thread(as_wav, await file.read())
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=415)
    # As on the Mac: only pin_language names the language, everything else is detected.
    try:
        async with httpx.AsyncClient(timeout=WORK_S, transport=_TRANSPORT) as c:
            r = await c.post(ENGINE["url"] + "/inference", files={"file": ("audio.wav", audio, "audio/wav")},
                             data={"language": pin_language or "auto", "response_format": "json"})
            text = r.json().get("text")
    except (httpx.HTTPError, ValueError, AttributeError):
        text = None
    if not isinstance(text, str):
        return JSONResponse({"error": "whisper could not read this recording"}, status_code=502)
    return {"text": " ".join(text.split())}


@app.get("/health")
async def health():
    if not await _ready():
        return JSONResponse({"status": "loading"}, status_code=503)
    return {"status": "ok", "model": codec_models.default_for("stt")}


async def _serve(port: int) -> None:
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    watcher = asyncio.create_task(_watch(server))
    try:
        await server.serve(sockets=codec_win_speech.sockets(port))
    finally:
        watcher.cancel()


def main(argv: list) -> int:
    args = argparse.ArgumentParser()
    args.add_argument("--port", type=int, default=8084)
    port = args.parse_args(argv).port
    why = codec_win_speech.problem()
    if why:
        print(why, flush=True)
        return 0                                     # nothing to do yet: the supervisor looks again later
    import codec_win
    import codec_win_supervisor
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        inner = s.getsockname()[1]
    ENGINE["url"] = f"http://127.0.0.1:{inner}"
    end_with_me = codec_win_supervisor._job()        # however this program ends, whisper-server ends with it
    ENGINE["proc"] = proc = subprocess.Popen(command(inner), cwd=os.path.dirname(codec_win_speech.WHISPER_MODEL), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                             stderr=subprocess.DEVNULL, creationflags=codec_win.NO_WINDOW)
    end_with_me(proc)
    print(f"[whisper] listening on http://127.0.0.1:{port}, whisper-server is process {proc.pid}", flush=True)
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(_serve(port))
    by_itself = proc.poll() is not None
    proc.kill()
    return 1 if by_itself else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
