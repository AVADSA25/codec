#!/usr/bin/env python3
"""The speech server really speaks with only the packages the app bundles.

Run it with the bundle's own Python (or an environment made from requirements-lock.txt):

  python packaging/macos/verify/speech_server.py --model-dir DIR

DIR holds the Kokoro model pinned in models.json. The server starts the way the app starts it,
on a free port, with no ffmpeg on the PATH and no access to the Hugging Face site, and is asked for
two sentences without naming a format, as most of CODEC's callers do. Each must come back as sound.
--old starts mlx_audio.server directly instead, which must fail (it is the fault this guards against).

Prints SPEECH-SERVER-PASS, or exits 1 with the reason and the end of the server's log.
"""
import argparse
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
with open(os.path.join(REPO, "packaging", "macos", "models.json"), encoding="utf-8") as _f:
    MODEL = next(m["repo"] for m in json.load(_f)["models"] if m["name"] == "kokoro-82m")
# A plain sentence, and one made only of words no dictionary holds (spoken from their spelling).
SENTENCES = ("The quick brown fox jumps over the lazy dog.", "Zorvaneth Quillibrasti.")


def ask(port, model, text):
    body = json.dumps({"model": model, "input": text, "voice": "am_adam"}).encode()
    req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/audio/speech", data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=300) as r:
        return r.read()


def problem_with(audio):
    import numpy as np
    import soundfile as sf
    if not audio:
        return "an empty answer"
    try:
        data, rate = sf.read(io.BytesIO(audio), dtype="float32")
    except Exception as e:
        return f"not audio ({type(e).__name__}, {len(audio)} bytes)"
    seconds, peak = len(data) / rate, float(np.abs(data).max()) if len(data) else 0.0
    if seconds < 0.5 or peak < 0.05:
        return f"silence ({seconds:.2f} s, peak {peak:.3f})"
    return ""


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--model-dir", required=True)
    ap.add_argument("--old", action="store_true")
    a = ap.parse_args()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    start = ["-m", "mlx_audio.server"] if a.old else [os.path.join(REPO, "scripts", "tts_server.py")]
    model = os.path.abspath(a.model_dir) if a.old else MODEL
    with tempfile.TemporaryDirectory() as tmp, open(os.path.join(tmp, "log"), "w+b") as log:
        env = dict(os.environ, PATH="/usr/bin:/bin", HF_HUB_OFFLINE="1", HF_HOME=os.path.join(tmp, "hf"),
                   CODEC_TTS_MODEL_DIR=os.path.abspath(a.model_dir), PYTHONDONTWRITEBYTECODE="1")
        proc = subprocess.Popen([sys.executable, *start, "--host", "127.0.0.1", "--port", str(port)],
                                cwd=tmp, env=env, stdout=log, stderr=subprocess.STDOUT)
        why = "the server did not start in 180 s"
        try:
            end = time.time() + 180
            while time.time() < end:
                if proc.poll() is not None:
                    why = f"the server exited ({proc.returncode})"
                    break
                try:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/models", timeout=5).read()
                    why = ""
                    break
                except OSError:
                    time.sleep(0.5)
            for text in SENTENCES if not why else ():
                try:
                    bad = problem_with(ask(port, model, text))
                except urllib.error.HTTPError as e:
                    bad = f"HTTP {e.code}: {e.read()[:200]!r}"
                except Exception as e:
                    bad = f"{type(e).__name__}: {e}"
                if bad:
                    why = f"{text!r} gave {bad}"
                    break
        finally:
            proc.terminate()
            try:
                proc.wait(15)
            except subprocess.TimeoutExpired:
                proc.kill()
        if why:
            log.seek(0)
            print(f"SPEECH-SERVER FAILED: {why}\n--- the end of its log ---\n"
                  + log.read().decode("utf-8", "replace")[-3000:], file=sys.stderr)
            return 1
    print("SPEECH-SERVER-PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
