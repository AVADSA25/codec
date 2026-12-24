"""Stage 0 measurement: how often a reader or a writer of a shared state file is refused on Windows."""
import collections
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
SECONDS = 8


def reader(path):
    seen = collections.Counter()
    end = time.monotonic() + SECONDS
    while time.monotonic() < end:
        try:
            with open(path, encoding="utf-8") as f:
                json.load(f)
            seen["ok"] += 1
        except Exception as e:
            seen[f"{type(e).__name__} winerror={getattr(e, 'winerror', None)} errno={getattr(e, 'errno', None)}"] += 1
    print(json.dumps(seen))


def writer(path, how):
    seen = collections.Counter()
    slow = 0.0
    if how == "retry":
        import codec_jsonstore  # noqa: F401  (replaces os.replace on Windows)
    end = time.monotonic() + SECONDS
    n = 0
    while time.monotonic() < end:
        n += 1
        tmp = f"{path}.{os.getpid()}.{n}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"n": n, "pad": "x" * 4000}, f)
        t = time.monotonic()
        try:
            os.replace(tmp, path)
            seen["ok"] += 1
        except Exception as e:
            seen[f"{type(e).__name__} winerror={getattr(e, 'winerror', None)}"] += 1
            os.unlink(tmp)
        slow = max(slow, time.monotonic() - t)
    print(json.dumps({**seen, "slowest_s": round(slow, 3)}))


if len(sys.argv) > 1:
    {"reader": lambda: reader(sys.argv[2]), "writer": lambda: writer(sys.argv[2], sys.argv[3])}[sys.argv[1]]()
    sys.exit()

for how in ("plain", "retry"):
    for readers, writers in ((3, 1), (3, 2)):
        path = os.path.join(tempfile.mkdtemp(), "state.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write('{"n": 0}')
        jobs = [(f"reader{i}", ["reader", path]) for i in range(readers)] + [(f"writer{i}", ["writer", path, how]) for i in range(writers)]
        ps = [(n, subprocess.Popen([sys.executable, __file__, *a], stdout=subprocess.PIPE, text=True)) for n, a in jobs]
        print(f"== os.replace {how}, {readers} readers, {writers} writers, {SECONDS} s")
        for n, p in ps:
            print(n, p.communicate()[0].strip(), flush=True)

if sys.platform == "win32":
    import codec_jsonstore
    d = tempfile.mkdtemp()
    p = os.path.join(d, "x.lock")
    fd = os.open(p, os.O_RDWR | os.O_CREAT)
    codec_jsonstore.lock_fd(fd)
    for title, fn in (("truncate a locked file with open(w)", lambda: open(p, "w").close()),
                      ("delete a locked file", lambda: os.unlink(p)),
                      ("rename over a locked file", lambda: (open(p + ".new", "w").close(), os.rename(p + ".new", p)))):
        try:
            fn()
            print(title, "ok")
        except Exception as e:
            print(title, type(e).__name__, e)
