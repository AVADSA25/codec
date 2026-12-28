"""The model that runs on a Windows PC itself: what it is, whether this PC can hold it, its files and its server
(docs/WINDOWS-PORT-DESIGN.md, stage 2).

One small model, only when the user asks for it on the connect screen. scripts/win_llm_server.py is its service, on the
address the Mac's model server has.
"""
import json
import os
import time
import urllib.request

import codec_models
import codec_win
import codec_win_speech

LIST = os.path.join(codec_win_speech.REPO, "packaging", "windows", "llm.json")
FOLDER = os.path.expanduser(os.environ.get("CODEC_LLM_DIR") or "~/.codec/llm")
MODEL_ID = "Qwen/Qwen3-VL-4B-Instruct-GGUF"
MODEL, PICTURES = "qwen3-vl-4b.gguf", "qwen3-vl-4b-pictures.gguf"
SERVICE = "qwen3.6"                                   # the name the Mac's model server has everywhere in CODEC
MIN_MEMORY = 15 * 1024 ** 3                           # "16 GB" as Windows counts it, less what the graphics take
PROMPT_TOKENS = 4000                                  # a processor reads some tens of tokens a second
_KEEP = ("llama-server", "llama.dll", "llama-common.dll", "ggml-base.dll", "ggml-cpu", "ggml.dll", "mtmd.dll", "libomp")
TOO_SMALL = "A model of its own needs a PC with 16 GB of memory, and this one has {} GB."
SLOW = ("It runs on this PC and nothing leaves it, but it is slow without a strong graphics card: a minute or more before "
        "the first word is normal. A model address on the internet answers much faster.")


def files() -> list:
    return codec_win_speech.files(LIST)


def missing() -> list:
    return [e for e in files() if not codec_win_speech.there(e, FOLDER, "llama-server.exe")]


def size() -> int:
    return sum(e["size"] for e in files())


def cannot() -> str:
    """Why this PC cannot run the model, in words for the user, or ""."""
    total = codec_win.memory()[1]
    if total < MIN_MEMORY:
        return TOO_SMALL.format(round(total / 1024 ** 3))
    return codec_win_speech.runtime_missing().replace("Speech needs", "It needs")


def fetch() -> None:
    """Download what is missing. A download that was cut goes on where it stopped."""
    for entry in missing():
        codec_win_speech.get(entry, folder=FOLDER, keep=_KEEP, go_on=True)


def chosen(cfg: dict) -> bool:
    """CODEC's chat address, or the one it goes back to after a cloud model, is this server."""
    return any(codec_models.same_server(c.get("llm_base_url"), codec_models.DEFAULT_BASE_URL)
               for c in (cfg, cfg.get("llm_local_restore") or {}))


def command() -> list:
    """Started in the model's folder, as whisper.cpp is: a path with an accented letter never reaches it. Pages of
    other origins get no answer, the model leaves the memory after 15 minutes without a question."""
    program = os.path.join(next(codec_win_speech.target(e, FOLDER) for e in files() if "unpack" in e), "llama-server.exe")
    return [program, "-m", MODEL, "--mmproj", PICTURES, "--alias", MODEL_ID, "--host", "127.0.0.1", "--port", "8083",
            "-c", "16384", "-np", "1", "--cache-ram", "1024", "--jinja", "--sleep-idle-seconds", "900",
            "--offline", "--no-ui", "--no-slots", "--cors-origins", "localhost"]


def up() -> bool:
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open("http://127.0.0.1:8083/health", timeout=3) as r:
            return r.status == 200 and json.loads(r.read()).get("status") == "ok"
    except (OSError, ValueError, AttributeError):
        return False


def start(wait_s: float = 120.0) -> bool:
    """Start the service when it does not answer. True when the model is loaded."""
    if up():
        return True
    import codec_win_supervisor
    if missing() or not codec_win_supervisor.start(SERVICE):
        return False
    end = time.monotonic() + wait_s
    while time.monotonic() < end:
        if up():
            return True
        time.sleep(1)
    return False
