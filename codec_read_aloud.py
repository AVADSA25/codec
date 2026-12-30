"""Read Aloud (the right-click Quick Action): a text of any length, piece by piece, to its end.

Read Aloud again on the same text stops it; on another text it stops and the new text is read. The one that reads
writes its process number and a hash of the text to `~/.codec/read_aloud`; a newer one replaces or removes that file,
and the reader stops when the file is no longer its own.
"""
from __future__ import annotations

import hashlib
import os
import subprocess
import tempfile
import time

import codec_models
import codec_portable
import codec_tts

STATE_PATH = os.path.expanduser("~/.codec/read_aloud")
PIECE_CHARS = 1500      # about 90 s of speech; the next piece is made while this one plays


def pieces(text: str) -> list:
    """Whole sentences joined up to PIECE_CHARS. The first piece is short, so the voice starts soon."""
    out, limit = [], 400
    for sentence in codec_tts.split_for_speech(text, 400):
        if out and len(out[-1]) + len(sentence) < limit:
            out[-1] += " " + sentence
        else:
            limit = PIECE_CHARS if out else 400
            out.append(sentence)
    return out


def _state() -> str:
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def _reading(state: str) -> str:
    """The hash of the text that is being read now, "" when nobody reads."""
    pid, _, digest = state.partition(" ")
    try:
        codec_portable.probe(int(pid))
    except (ValueError, OSError):
        return ""
    return digest


def _drop() -> None:
    try:
        os.unlink(STATE_PATH)
    except OSError:
        pass


def _play(path: str, mine) -> None:
    player = subprocess.Popen(["afplay", path])
    try:
        while player.poll() is None and mine():
            time.sleep(0.2)
    finally:
        if player.poll() is None:
            player.terminate()
        player.wait()


def read(text: str, cfg: dict, *, play=_play) -> str:
    """Reads `text`. Answers "done", "stopped" (also when this call was the stop), or "unavailable"."""
    digest = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()
    if _reading(_state()) == digest:
        _drop()
        return "stopped"
    me = f"{os.getpid()} {digest}"
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    with open(os.open(STATE_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        f.write(me)

    def mine() -> bool:
        return _state() == me

    from concurrent.futures import ThreadPoolExecutor
    url = cfg.get("tts_url", "http://localhost:8085/v1/audio/speech")
    voice = {"model": codec_models.resolve("tts", cfg), "voice": cfg.get("tts_voice", "am_adam"),
             "speed": float(cfg.get("tts_speed", 1.0))}

    def speak(piece):
        return codec_tts.speak(url, piece, "speak", voice, cfg=cfg, timeout=60).audio

    todo = pieces(text)
    try:
        with ThreadPoolExecutor(1) as ahead:
            coming = ahead.submit(speak, todo[0]) if todo else None
            for i in range(len(todo)):
                audio = coming.result()
                if not mine():
                    return "stopped"
                if not audio:
                    return "unavailable"
                coming = ahead.submit(speak, todo[i + 1]) if i + 1 < len(todo) else None
                with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as f:
                    f.write(audio)
                try:
                    play(f.name, mine)
                finally:
                    os.unlink(f.name)
        return "done" if mine() else "stopped"
    finally:
        if mine():
            _drop()
