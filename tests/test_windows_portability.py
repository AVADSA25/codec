"""The pieces that let one code base run on macOS, Linux and Windows (docs/WINDOWS-PORT-DESIGN.md, stage 0)."""
import ast
import errno
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

import codec_jsonstore

REPO = Path(__file__).resolve().parent.parent
WINDOWS = sys.platform == "win32"

# Modules that do not exist on Windows. A top-level import of one stops the whole file from loading there.
NOT_ON_WINDOWS = {"fcntl", "resource", "pwd", "grp", "termios", "tty", "pty", "posix", "syslog", "crypt", "readline",
                  "curses", "objc", "AppKit", "Quartz", "Foundation", "AVFoundation", "CoreMedia", "mlx", "mlx_whisper"}
MAC_ONLY_PROGRAMS = {"request_mic.py", "whisper_server.py"}      # never started on Windows


def _engine_files():
    for path in sorted(REPO.rglob("*.py")):
        rel = path.relative_to(REPO)
        if rel.parts[0] in {"tests", "packaging"} or any(p.startswith(".") for p in rel.parts):
            continue
        yield rel


def _unguarded_imports(tree):
    """Names imported while the module loads, outside a `try` that catches ImportError (or Exception)."""
    def caught(node):
        names = {n.id for h in node.handlers for n in ast.walk(h.type or ast.Name(id="Exception")) if isinstance(n, ast.Name)}
        return names & {"ImportError", "ModuleNotFoundError", "Exception", "BaseException"}

    def walk(nodes):
        for node in nodes:
            if isinstance(node, ast.Import):
                yield from (a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and not node.level:
                yield (node.module or "").split(".")[0]
            elif isinstance(node, ast.Try):
                if not caught(node):
                    yield from walk(node.body)
                yield from walk(node.orelse + node.finalbody)
            elif isinstance(node, (ast.If, ast.With, ast.For, ast.While)):
                yield from walk(node.body + getattr(node, "orelse", []))
    return set(walk(tree.body))


def test_no_file_needs_a_module_that_windows_does_not_have():
    bad = {}
    for rel in _engine_files():
        found = _unguarded_imports(ast.parse((REPO / rel).read_text(encoding="utf-8"))) & NOT_ON_WINDOWS
        if found and rel.as_posix() not in MAC_ONLY_PROGRAMS:
            bad[rel.as_posix()] = sorted(found)
    assert bad == {}


def test_git_never_changes_line_endings():
    assert "* -text" in (REPO / ".gitattributes").read_text(encoding="utf-8").splitlines()


# ── the lock ─────────────────────────────────────────────────────────────────

HOLDER = textwrap.dedent("""
    import os, sys, time
    sys.path.insert(0, sys.argv[1])
    import codec_jsonstore as js
    fd = os.open(sys.argv[2], os.O_RDWR | os.O_CREAT, 0o600)
    js.lock_fd(fd)
    print("held", flush=True)
    sys.stdin.readline()
    if sys.argv[3] == "unlock":
        js.unlock_fd(fd)
        print("free", flush=True)
        sys.stdin.readline()
""")


def _holder(path, how="close"):
    p = subprocess.Popen([sys.executable, "-c", HOLDER, str(REPO), str(path), how],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert p.stdout.readline().strip() == "held"
    return p


@pytest.mark.parametrize("how", ["close", "unlock"])
def test_the_lock_is_held_across_processes_until_it_is_given_back(tmp_path, how):
    path = tmp_path / "x.lock"
    p = _holder(path, how)
    fd = os.open(path, os.O_RDWR)
    try:
        with pytest.raises(BlockingIOError):        # an OSError: every caller that catches OSError still does
            codec_jsonstore.lock_fd(fd, blocking=False)
        p.stdin.write("\n")
        p.stdin.flush()
        if how == "unlock":
            assert p.stdout.readline().strip() == "free"
        else:
            p.wait(10)
        codec_jsonstore.lock_fd(fd, blocking=False)
    finally:
        os.close(fd)
        p.stdin.close()
        p.wait(10)
        p.stdout.close()


def test_a_blocking_lock_waits_for_the_other_process(tmp_path):
    path = tmp_path / "state.json"
    p = _holder(str(path) + ".lock")
    import threading
    threading.Timer(0.6, lambda: (p.stdin.write("\n"), p.stdin.flush())).start()
    t0 = time.monotonic()
    with codec_jsonstore.file_lock(path):
        waited = time.monotonic() - t0
    assert 0.3 < waited < 10
    p.stdin.close()
    p.wait(10)
    p.stdout.close()


def test_a_locked_file_can_still_be_read(tmp_path):
    path = tmp_path / "x.lock"
    path.write_text("still here", encoding="utf-8")
    p = _holder(path)
    try:
        assert path.read_text(encoding="utf-8") == "still here"
    finally:
        p.communicate("\n", timeout=10)


WRITER = textwrap.dedent("""
    import sys
    sys.path.insert(0, sys.argv[1])
    import codec_jsonstore as js
    for _ in range(int(sys.argv[3])):
        js.read_modify_write(sys.argv[2], lambda d: {**d, "n": d.get("n", 0) + 1})
""")


def test_no_update_is_lost_between_processes(tmp_path):
    path = tmp_path / "count.json"
    ps = [subprocess.Popen([sys.executable, "-c", WRITER, str(REPO), str(path), "40"]) for _ in range(4)]
    assert [p.wait(120) for p in ps] == [0] * 4
    assert codec_jsonstore.read_modify_write(path, lambda d: d) == {"n": 160}


# ── replacing a file that another program is reading ─────────────────────────

@pytest.mark.skipif(not WINDOWS, reason="only Windows refuses to replace an open file")
def test_replace_waits_for_a_reader_and_gives_up_after_a_while(tmp_path, monkeypatch):
    path = tmp_path / "a.json"
    codec_jsonstore.atomic_write_json(path, {"v": 1})
    reader = open(path, encoding="utf-8")
    import threading
    threading.Timer(0.3, reader.close).start()
    codec_jsonstore.atomic_write_json(path, {"v": 2})
    assert '"v": 2' in path.read_text(encoding="utf-8")
    monkeypatch.setattr(codec_jsonstore, "_REPLACE_WAIT_S", 0.1)
    with open(path, encoding="utf-8"), pytest.raises(PermissionError):
        codec_jsonstore.atomic_write_json(path, {"v": 3})
    assert [p.name for p in tmp_path.iterdir()] == ["a.json"]       # the unfinished copy is gone


# ── features that need Unix process limits refuse, and say so ────────────────

def test_regex_search_refuses_without_process_limits(monkeypatch):
    import codec_vibe_agent_search as vs
    monkeypatch.setattr(vs, "resource", None)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("a child was started"))
    with pytest.raises(vs.RegexFailed):
        vs.run_regex("a+", "lines", [("a.txt", "aaa")], 10)


def test_vibe_run_refuses_without_process_limits(monkeypatch):
    import codec_vibe_runner as vr
    monkeypatch.setattr(vr, "resource", None)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("a command was started"))
    with pytest.raises(vr.VibeError) as e:
        vr.start_run("0123456789ab", "python3 -m http.server")
    assert e.value.status == 501


def test_python_exec_refuses_without_process_limits(monkeypatch):
    sys.path.insert(0, str(REPO / "skills"))
    import python_exec
    monkeypatch.setattr(python_exec, "resource", None)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("code was run"))
    assert "not available on Windows" in python_exec.run("run python ```print(1)```")


def test_the_lock_error_is_the_one_callers_catch():
    assert issubclass(BlockingIOError, OSError) and BlockingIOError(errno.EWOULDBLOCK, "x").errno == errno.EWOULDBLOCK
