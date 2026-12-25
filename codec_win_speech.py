"""The speech programs and models on Windows: where they are, and how they get there (docs/WINDOWS-PORT-DESIGN.md).

    python codec_win_speech.py fetch     download what is missing; install.ps1 runs this
    python codec_win_speech.py check     say what is missing, change nothing

The files are listed in packaging/windows/speech.json with their size and SHA-256. A file gets its name only after
both are right, so a server never opens half a download or a changed one.
"""
import hashlib
import json
import os
import platform
import shutil
import socket
import sys
import zipfile

REPO = os.path.dirname(os.path.abspath(__file__))
LIST = os.path.join(REPO, "packaging", "windows", "speech.json")
FOLDER = os.path.expanduser(os.environ.get("CODEC_SPEECH_DIR") or "~/.codec/speech")
VOICES = os.path.join(FOLDER, "voices")
WHISPER_MODEL = os.path.join(FOLDER, "whisper-small.bin")
KOKORO_MODEL = os.path.join(FOLDER, "kokoro.onnx")
KOKORO_SOUNDS = os.path.join(FOLDER, "kokoro-sounds.json")
_KEEP = ("whisper-server.exe", "whisper.dll", "ggml", "libomp")   # of the 38 programs in whisper.cpp's ZIP
RUNTIME = ("msvcp140.dll", "msvcp140_1.dll")       # Python brings the rest of Microsoft's C++ files, not these
RUNTIME_MISSING = ("Speech needs Microsoft's Visual C++ files, which this PC does not have. Install them from "
                   "https://aka.ms/vs/17/release/vc_redist.{}.exe and start install.ps1 again.")


def machine() -> str:
    return "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "x64"


def files() -> list:
    """The files this PC needs."""
    with open(LIST, encoding="utf-8") as f:
        return [e for e in json.load(f)["files"] if e.get("machine", machine()) == machine()]


def target(entry: dict) -> str:
    return os.path.join(FOLDER, *(entry.get("to") or entry["unpack"]).split("/"))


def whisper_server() -> str:
    return os.path.join(next(target(e) for e in files() if "unpack" in e), "whisper-server.exe")


def _there(entry: dict) -> bool:
    path = target(entry)
    if "unpack" in entry:
        return os.path.isfile(os.path.join(path, "whisper-server.exe"))
    return os.path.isfile(path) and os.path.getsize(path) == entry["size"]


def missing() -> list:
    return [e for e in files() if not _there(e)]


def runtime_missing() -> str:
    """What to tell the user when Microsoft's C++ files are not on this PC, else ""."""
    import ctypes
    try:
        for name in RUNTIME:
            ctypes.WinDLL(name)
    except OSError:
        return RUNTIME_MISSING.format(machine())
    return ""


def problem() -> str:
    """Why speech cannot start, in words for the user, or ""."""
    if missing():
        return "Speech is not completely on this PC yet: start install.ps1 again."
    return runtime_missing()


def _unpack(archive: str, folder: str) -> None:
    new = folder + ".new"
    shutil.rmtree(new, ignore_errors=True)
    os.makedirs(new)
    with zipfile.ZipFile(archive) as z:
        for item in z.infolist():
            name = item.filename.rsplit("/", 1)[-1]          # never a path from the archive
            if name.startswith(_KEEP) and name.endswith((".dll", ".exe")):
                with z.open(item) as src, open(os.path.join(new, name), "wb") as out:
                    shutil.copyfileobj(src, out)
    shutil.rmtree(folder, ignore_errors=True)
    os.rename(new, folder)


def get(entry: dict, http=None) -> None:
    """Download one file and check it. Raises ValueError when it is not the file that was pinned."""
    if http is None:
        import requests as http
    path = target(entry)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    part, digest, size = path + ".part", hashlib.sha256(), 0
    try:
        with http.get(entry["url"], stream=True, timeout=60) as r, open(part, "wb") as out:
            r.raise_for_status()
            for chunk in r.iter_content(1 << 20):
                size += len(chunk)
                if size > entry["size"]:
                    break
                digest.update(chunk)
                out.write(chunk)
        if size != entry["size"] or digest.hexdigest() != entry["sha256"]:
            raise ValueError("this is not the file CODEC expects, so it was not used")
        if "unpack" in entry:
            _unpack(part, path)
        else:
            os.replace(part, path)
    finally:
        if os.path.exists(part):
            os.unlink(part)


def fetch(http=None) -> bool:
    """Download everything that is missing. True when all of it is there."""
    todo, fine = missing(), True
    if todo:
        print(f"Downloading CODEC's voice and its hearing ({sum(e['size'] for e in todo) // 1_000_000} MB) ...", flush=True)
    for entry in todo:
        try:
            get(entry, http)
        except (OSError, ValueError, zipfile.BadZipFile) as e:   # requests' errors are OSErrors
            fine = False
            print(f"{entry['what']}: {e}", flush=True)
    return fine


def sockets(port: int) -> list:
    """This PC's two own addresses. CODEC asks "localhost", and Windows tries ::1 first: with nothing there, each
    request would wait two seconds before it tries 127.0.0.1."""
    found = []
    for family, host in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        s = socket.socket(family, socket.SOCK_STREAM)
        try:
            s.bind((host, port))
        except OSError:
            s.close()
            if family == socket.AF_INET:
                raise
            continue                                 # a PC with IPv6 switched off
        found.append(s)
    return found


def main(argv: list) -> int:
    if argv == ["fetch"]:
        fetch()
    elif argv != ["check"]:
        print(__doc__)
        return 2
    said = problem()
    print(said or "Speech is ready.")
    return 1 if said else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
