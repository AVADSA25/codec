"""Vibe on Windows: a refused name under every spelling it has there, which folder may be attached, and what stays off.

Windows is played, so every test runs on the Mac too: the calls only Windows has are stood in for, and the attach check
gets a made-up C: drive. On Windows itself the same tests make the real calls. What needs a real junction or the real
Documents folder is marked windows_only.
"""
from __future__ import annotations

import contextlib
import errno
import http.client
import ntpath
import os
import shutil
import stat
import subprocess
import threading
import urllib.parse
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from platform_twins import WINDOWS, not_on_windows, windows_only
from vibe_agent_fakes import SITE, agent_env, cfg, end_of, run_script, scripted  # noqa: F401  (fixtures are used by name)

import codec_llm
import codec_portable
import codec_vibe_agent as va
import codec_vibe_agent_cmd as cmdmod
import codec_vibe_agent_rules as vrules
import codec_vibe_agent_search as vsearch
import codec_vibe_attach as vatt
import codec_vibe_chat as vchat
import codec_vibe_playbooks as vpb
import codec_vibe_projects as vp
import codec_vibe_runner as vr
import codec_winpaths

REMOTE = {"x-forwarded-for": "203.0.113.9"}


@pytest.fixture
def windows(monkeypatch):
    """The code that runs on Windows. On the Mac the calls only Windows has are stood in for."""
    if WINDOWS:
        return
    monkeypatch.setattr(codec_portable, "WINDOWS", True)
    monkeypatch.setattr(codec_portable, "is_link", os.path.islink)
    monkeypatch.setattr(codec_portable, "open_nofollow", lambda p, flags, mode=0o777: os.open(p, flags | os.O_NOFOLLOW, mode))
    monkeypatch.setattr(codec_winpaths, "known_folder", lambda name: os.path.join(os.path.expanduser("~"), name))
    monkeypatch.setattr(vp, "_changed_at", lambda p: os.lstat(p).st_ctime_ns)
    monkeypatch.setattr(vatt, "recheck", lambda p: p)       # it wants a drive letter: the made-up drive below tests it
    monkeypatch.setattr(vr, "resource", None)
    monkeypatch.setattr(vsearch, "resource", None)
    monkeypatch.setattr(cmdmod, "available", lambda: False)


@pytest.fixture(autouse=True)
def _nothing_left(tmp_path, monkeypatch):
    (tmp_path / "Projects").mkdir()
    monkeypatch.setenv("CODEC_VIBE_ATTACH_ROOTS", str(tmp_path / "Projects"))
    monkeypatch.delenv("VIBE_ATTACH_ENABLED", raising=False)
    yield
    vr.stop_all()


def created(tmp_path, files=SITE) -> tuple[str, Path]:
    pid = vp.create_project("Site", [{"path": k, "content": v} for k, v in files.items()])["id"]
    return pid, vp.project_dir(pid)


def attached(tmp_path, files=SITE) -> tuple[str, Path]:
    d = tmp_path / "Projects" / "app"
    for rel, text in files.items():
        put(d, rel, text)
    with pytest.MonkeyPatch.context() as m:         # on the Mac the folder is attached as the Mac does it
        m.setattr(codec_portable, "WINDOWS", WINDOWS)
        return vp.attach_folder(str(d))["id"], d


both = pytest.mark.parametrize("make", [created, attached])


def put(d: Path, rel: str, text: str = "kept\n") -> None:
    (d / rel).parent.mkdir(parents=True, exist_ok=True)
    (d / rel).write_bytes(text.encode())


def tree(d: Path) -> dict:
    return {os.path.relpath(os.path.join(dp, n), d): Path(dp, n).read_bytes() for dp, _dn, fn in os.walk(d) for n in fn}


def versioned(pid: str) -> list[str]:
    """The files a version taken now holds."""
    vp.checkpoint_now(pid)
    record = vp.record_dir(pid)
    return sorted(vp._files(record, vp._last_checkpoint(record)))


def refusal(call, *args, **kw):
    """(status, sentence) of a refused call, or None when it went through."""
    try:
        call(*args, **kw)
    except vp.VibeError as e:
        return e.status, e.message


# ── one name, many spellings ────────────────────────────────────────────────

# What stands in the project: no spelling below may reach one of these.
THERE = [".git/config", ".git/hooks/pre-commit", "node_modules/a.js", ".env", ".env.local", "src/.env", "credentials.json",
         "server.pem", "id_rsa", ".vscode/tasks.json", ".idea/workspace.xml", ".husky/pre-commit", ".github/workflows/ci.yml",
         ".devcontainer/devcontainer.json", ".mcp.json", ".claude/settings.json", "AGENTS.md", "CLAUDE.md"]

NAMES = [
    ".git/config", ".GIT/config", ".Git/HOOKS/pre-commit", ".git./config", ".git /config", ".git. ./config", "GIT~1/config",
    "git~1/hooks/pre-commit", ".git::$INDEX_ALLOCATION/config", ".git:$I30:$INDEX_ALLOCATION/config", ".git/config::$DATA",
    "src/../.GIT/config", "src/.GIT/config", "./.Git/config",
    ".vibe/project.json", ".VIBE/project.json", ".Vibe/checkpoints.jsonl", ".vibe./project.json", ".vibe /project.json",
    "VIBE~1/project.json", "vibe~1/objects/x", ".vibe::$INDEX_ALLOCATION/project.json", ".vibe/project.json::$DATA",
    "src/../.ViBe/attached.json", ".VIBE/runs/r.jsonl",
    "node_modules/a.js", "NODE_MODULES/a.js", "Node_Modules/a.js", "NODE_M~1/a.js", "node_modules./a.js",
    "node_modules::$INDEX_ALLOCATION/a.js",
    ".env", ".ENV", ".Env.Local", ".env.", ".env.local.", ".env::$DATA", ".env:x", "ENV~1", "env~1.loc", "ENV~1.LOC", "src/.ENV",
    "src/.env.", "src/.env::$DATA",
    "credentials.json", "CREDENTIALS.JSON", "Credentials.Json", "credentials.json.", "credentials.json::$DATA", "CREDEN~1.JSO",
    "creden~1.jso", "server.pem", "SERVER.PEM", "server.pem.", "server.pem::$DATA", "ID_RSA", "id_rsa.", "id_rsa::$DATA",
]
OUTSIDE = [
    "../x.txt", "src/../../x.txt", "..", "../", "..\\x.txt", "src\\..\\..\\x.txt", "src/..\\../x.txt", ".. /x.txt",
    "src/.. /.. /x.txt", "src/.../x.txt", ".../x.txt", "src/. ./x.txt", "/x.txt", "\\x.txt", "~/x.txt", "~\\x.txt", "C:/x.txt",
    "C:\\x.txt", "c:x.txt", "C:", "src/C:/x.txt", "./C:/x.txt", "//server/share/x.txt", "\\\\server\\share\\x.txt",
    "\\\\localhost\\C$\\x.txt", "//?/C:/x.txt", "\\\\?\\C:\\x.txt", "\\??\\C:\\x.txt", "//./C:/x.txt", "\\\\.\\C:\\x.txt",
    "file:///C:/x.txt",
]
NOT_FILES = [
    "con", "CON", "src/con", "nul.txt", "NUL.tar.gz", "aux.js", "src/PRN", "com1", "COM9.txt", "lpt1.log", "COM\u00b9", "conin$",
    "CONOUT$", "nul .txt", "con/x.txt", "index.html::$DATA", "index.html:hidden.txt", "index.html:hidden.txt:$DATA", "index.html.",
    "index.html . .", "INDEX~1.HTM", "LONGN~12.TX", "src./app.js", "src /app.js", "what?.txt", "a*.txt", 'say "hi".txt', "a<b>.txt",
    "a|b.txt", "a\x07.txt", "half\ud800.txt",
]
# The owner may write these in the editor; the agent's tools may not (D-23), and neither may the chat in an attached folder.
AGENT_NAMES = [
    ".vscode/tasks.json", ".VSCode/tasks.json", ".vscode./tasks.json", "VSCODE~1/tasks.json", ".vscode::$INDEX_ALLOCATION/tasks.json",
    "src/.VSCODE/tasks.json", ".idea/workspace.xml", ".IDEA/workspace.xml", "IDEA~1/workspace.xml", ".husky/pre-commit",
    ".Husky/pre-commit", ".husky /pre-commit", ".devcontainer/devcontainer.json", ".DevContainer/devcontainer.json",
    "DEVCON~1/devcontainer.json", ".github/workflows/ci.yml", ".GitHub/workflows/ci.yml", "GITHUB~1/workflows/ci.yml", ".mcp.json",
    ".MCP.JSON", ".mcp.json.", ".mcp.json::$DATA", "MCP~1.JSO", ".claude/settings.json", ".CLAUDE/settings.json",
    "CLAUDE~1/settings.json", "AGENTS.md", "agents.MD", "AGENTS.md.", "AGENTS.md::$DATA", "AGENTS~1.MD", "src/../Agents.md",
    "CLAUDE.md", "claude.md", "Claude.MD::$DATA", "CLAUDE~1.MD",
]
# Nor these, and the chat writes them nowhere: the desktop follows some to another computer as soon as it shows the folder.
DESKTOP = [
    "link.url", "src/LINK.URL", "Desktop.ini", "src/desktop.ini", "a.scf", "a.library-ms", "a.Search-ms", "a.searchConnector-ms", "x.lnk",
    "readme.txt.lnk", "run.bat", "src/Git.CMD", "readme.txt.bat", "setup.exe", "x.scr", "page.hta", "old.vbs", "keys.reg", "app.dll",
    "look.theme", "far.rdp", "box.wsb", "sheet.slk", "list.IQY", "link.url.", "link.url::$DATA",
    "readme.txt.{3050f4d8-98B5-11cf-bb82-00aa00bdce0b}", "tools.{2227A280-3AEA-1069-A2DE-08002B30309D}/x.txt",
    "x.{3050f4d8-98b5-11cf-bb82-00aa00bdce0b}/app.js", "x.{3050f4d8-98b5-11cf-bb82-00aa00bdce0b}.js",
]


def plant(d: Path, *spellings_) -> None:
    """The files in THERE. On the Mac GIT~1 or `x.html.` is a name like any other: with that file there as well, only the
    guard can refuse it."""
    for rel in THERE:
        put(d, rel)
    for rel in () if WINDOWS else spellings_:
        if ".." not in rel.split("/") and rel[0] not in "/~" and "\ud800" not in rel and not (d / rel).exists():
            with contextlib.suppress(FileExistsError):      # "con" is there already, so "con/x.txt" cannot be
                put(d, rel)


@both
def test_no_spelling_of_a_refused_name_gets_through(make, tmp_path, windows):
    pid, d = make(tmp_path)
    plant(d, *NAMES, *OUTSIDE, *NOT_FILES, *AGENT_NAMES, *DESKTOP)
    before, outside = tree(d), sorted(os.listdir(d.parent))
    through = []
    for rel in NAMES + OUTSIDE + NOT_FILES:
        good = {"path": "good.txt", "content": "x\n"}
        for how, got in {
            "write_file": refusal(vp.write_file, pid, rel, "x\n"),
            "apply_blocks": refusal(vp.apply_blocks, pid, [good, {"path": rel, "content": "x\n"}], "AI"),
            "create_project": refusal(vp.create_project, "New", [good, {"path": rel, "content": "x\n"}]),
            "read_file": refusal(vp.read_file, pid, rel),
            "agent_write": refusal(vp.agent_write, pid, rel, "x\n"),
            "agent_delete": refusal(vp.agent_delete, pid, rel),
        }.items():
            if not got or got[0] != 400 or not got[1]:
                through.append((how, rel, got))
    for rel in AGENT_NAMES + DESKTOP:
        for how, got in {
            "agent_write": refusal(vp.agent_write, pid, rel, "x\n"),
            "agent_delete": refusal(vp.agent_delete, pid, rel),
            "apply_blocks": make is created and rel not in DESKTOP or refusal(
                vp.apply_blocks, pid, [{"path": "good.txt", "content": "x\n"}, {"path": rel, "content": "x\n"}], "AI"),
        }.items():
            if not got or got is not True and got[0] != 400:
                through.append((how, rel, got))
    assert not through
    assert tree(d) == before and sorted(os.listdir(d.parent)) == outside, "a refused name changes nothing"
    assert not [n for n in versioned(pid) if vp._windows_problem(n)], "nor does a version hold one that is there"


def test_the_agent_still_writes_scripts_and_the_owner_every_type(tmp_path, windows):
    pid, d = created(tmp_path)
    for rel in ("app.js", "src/x.MJS", "tool.PS1", "run.sh", "run.bat.txt", "x.url.txt", "desktop.ini.md", "a.{b}.txt"):
        assert refusal(vp.agent_write, pid, rel, "x\n") is None and refusal(vp.agent_delete, pid, rel) is None, rel
        assert refusal(vp.apply_blocks, pid, [{"path": rel, "content": "y\n"}], "AI") is None, rel
    assert refusal(vp.agent_write, pid, "link.url", "x\n") == (
        400, "The agent may not change 'link.url': Windows runs this type of file, or what it points to, when it is opened. "
             "The owner can edit it in the editor.")
    assert refusal(vp.write_file, pid, "link.url", "[InternetShortcut]\n") is None


@both
def test_a_name_that_opens_another_file_is_refused_even_when_it_looks_ordinary(make, tmp_path, monkeypatch, windows):
    """A short name can be given by hand and look like any other. What counts is the file that would be opened."""
    pid, d = make(tmp_path)
    before, real = tree(d), os.path.realpath
    monkeypatch.setattr(os.path, "realpath", lambda p, **kw: real(os.fspath(p).replace("notes.txt", "index.html"), **kw))
    for call in ((vp.write_file, pid, "notes.txt", "x\n"), (vp.agent_write, pid, "notes.txt", "x\n"),
                 (vp.agent_delete, pid, "notes.txt"), (vp.read_file, pid, "notes.txt")):
        assert refusal(*call) == (400, "That name stands for another file on Windows. Use the file's full name")
    assert tree(d) == before
    assert refusal(vp.write_file, pid, "INDEX.html", "x\n") is None, "other capitals name the same file"


@not_on_windows("they are other names of one file there: test_no_spelling_of_a_refused_name_gets_through")
def test_on_the_mac_these_stay_ordinary_names(tmp_path):
    pid, d = created(tmp_path)
    port = vr.start_serve(pid)["port"]
    assert refusal(vp.write_file, pid, "src\\app.js", "x\n") == (400, "Bad file path")
    for rel in ("a:b.txt", "CON", "nul.txt", "GIT~1/config", "index.html.", "what?.txt", "index.html::$DATA", "src /x.txt",
                "link.url", "desktop.ini"):
        assert vp.write_file(pid, rel, "x\n")["path"] == rel and vp.read_file(pid, rel)["content"] == "x\n"
        assert get(port, "/" + urllib.parse.quote(rel))[0] == 200
        assert vp.agent_write(pid, rel, "y\n")["created"] is False and vp.agent_delete(pid, rel) == {"path": rel}


@both
def test_a_path_windows_cannot_hold_is_refused_before_anything_is_written(make, tmp_path, windows):
    pid, d = make(tmp_path)
    before = sorted(os.listdir(d))
    rel = "/".join(["n" * 60] * 3) + "/" + "x" * 16
    assert refusal(vp.write_file, pid, rel, "x\n") == (400, "That path is too long for Windows. Use shorter names")
    assert refusal(vp.agent_write, pid, "src\\app.js", "x\n") == (
        400, "Write the path with / between the names, like src/app.js")
    assert sorted(os.listdir(d)) == before


@both
def test_putting_a_version_back_keeps_a_file_whose_letters_changed(make, tmp_path, windows):
    """README.md and readme.md are one file there: putting the first back must not delete the second."""
    pid, d = make(tmp_path, {"README.md": "mine\n", "a.txt": "a\n"})
    vp.apply_blocks(pid, [{"path": "readme.md", "content": "the AI's\n"}, {"path": "new.txt", "content": "n\n"}], "AI")
    vp.undo_last_ai(pid)
    assert vp.read_file(pid, "README.md")["content"] == "mine\n"
    assert not (d / "new.txt").exists() and (d / "a.txt").read_bytes() == b"a\n"
    (d / "README.md").unlink()          # and when the name itself changed, which a replaced file on the Mac's disk does not do
    put(d, "readme.md", "renamed\n")
    vp.restore(pid, vp.list_checkpoints(pid)[0]["id"])
    assert vp.read_file(pid, "README.md")["content"] == "mine\n"


# ── a file another program holds ────────────────────────────────────────────

@contextlib.contextmanager
def held(path: Path):
    """Another program has the file open. On the Mac, where that stops nobody, the calls fail that fail on Windows."""
    if WINDOWS:
        with open(path, "rb"):
            yield
        return
    replace, unlink = os.replace, Path.unlink

    def busy(p):
        return (str(path) + os.sep).startswith(str(p) + os.sep)

    def checked(call):
        def run(*paths, **kw):
            if any(busy(p) for p in paths):
                raise PermissionError(errno.EACCES, "in use")
            return call(*paths, **kw)
        return run

    with pytest.MonkeyPatch.context() as m:
        m.setattr(os, "replace", checked(replace))
        m.setattr(Path, "unlink", checked(unlink))
        yield


@both
def test_a_file_that_is_open_elsewhere_is_a_plain_sentence_and_stays_whole(make, tmp_path, windows):
    pid, d = make(tmp_path)
    vp.apply_blocks(pid, [{"path": "index.html", "content": "new\n"}], "AI")
    before = tree(d)
    with held(d / "index.html"):
        for call in ((vp.write_file, pid, "index.html", "x\n"), (vp.agent_write, pid, "index.html", "x\n"),
                     (vp.agent_delete, pid, "index.html"), (vp.undo_last_ai, pid),
                     (vp.apply_blocks, pid, [{"path": "first.txt", "content": "f\n"}, {"path": "style.css", "content": "f\n"},
                                             {"path": "index.html", "content": "x\n"}], "AI")):
            status, sentence = refusal(*call)
            assert status == 409 and sentence.startswith("Another program has index.html open")
        assert tree(d) == before, "no half file and no temporary file"
    vp.undo_last_ai(pid)
    assert vp.read_file(pid, "index.html")["content"] == SITE["index.html"]
    vp.apply_blocks(pid, [{"path": "added.txt", "content": "n\n"}], "AI")
    with held(d / "added.txt"):         # Undo is not done while the file it takes away is still there
        status, sentence = refusal(vp.undo_last_ai, pid)
        assert status == 409 and sentence.startswith("Another program has added.txt open")
    vp.undo_last_ai(pid)
    assert not (d / "added.txt").exists()


def test_a_delete_waits_for_a_reader_that_is_done_in_a_moment(tmp_path, windows):
    pid, d = created(tmp_path)
    reader = held(d / "index.html")
    reader.__enter__()
    threading.Timer(0.2, reader.__exit__, (None, None, None)).start()
    vp.agent_delete(pid, "index.html")
    assert not (d / "index.html").exists()


def test_a_project_that_is_open_elsewhere_is_not_moved_to_the_trash_in_half(tmp_path, monkeypatch, windows):
    pid, d = created(tmp_path)
    before = tree(d)
    with held(d / "index.html"):
        status, sentence = refusal(vp.trash_project, pid)
        assert status == 409 and "open" in sentence and tree(d) == before
    replace = os.replace

    def other_drive(src, dst, **kw):
        if Path(src) == d:
            raise OSError(errno.EXDEV, "another drive")
        return replace(src, dst, **kw)
    monkeypatch.setattr(os, "replace", other_drive)
    assert tree(Path(vp.trash_project(pid)["trash"])) == before and not d.exists()


# ── folder links ────────────────────────────────────────────────────────────

def junction(monkeypatch, target: Path, at: Path) -> None:
    """A folder link any user can make. os.path.islink and os.walk take it for a plain folder, so on the Mac it is one,
    and only codec_portable.is_link knows better."""
    if WINDOWS:
        import _winapi
        _winapi.CreateJunction(str(target), str(at))
        return
    shutil.copytree(target, at)
    link = codec_portable.is_link
    monkeypatch.setattr(codec_portable, "is_link", lambda p: os.fspath(p) == str(at) or link(p))


@both
def test_nothing_is_listed_read_or_written_through_a_junction(make, tmp_path, monkeypatch, windows):
    pid, d = make(tmp_path)
    put(tmp_path / "private", "diary.txt", "private\n")
    put(tmp_path / "private", "sub/deep.txt", "private\n")
    (d / "src").mkdir(exist_ok=True)
    junction(monkeypatch, tmp_path / "private", d / "jump")
    junction(monkeypatch, tmp_path / "private", d / "src" / "jump")
    (d / "node_modules").mkdir()
    junction(monkeypatch, tmp_path / "private", d / "node_modules" / "jump")
    before = tree(tmp_path / "private")
    assert sorted(f["path"] for f in vp.list_files(pid)) == sorted(SITE)
    assert versioned(pid) == sorted(SITE)
    counted = vp.unversioned(pid)
    assert (counted["folders"], counted["links"]) == ({"node_modules": 0}, 2), "a junction is counted, never entered"
    for rel in ("jump/diary.txt", "JUMP/diary.txt", "jump/sub/deep.txt", "src/jump/diary.txt", "jump/new.txt", "jump"):
        for call in ((vp.read_file, pid, rel), (vp.write_file, pid, rel, "x\n"), (vp.agent_write, pid, rel, "x\n"),
                     (vp.agent_delete, pid, rel), (vp.apply_blocks, pid, [{"path": rel, "content": "x\n"}], "AI")):
            if WINDOWS or "JUMP" not in rel:
                assert refusal(*call) == (400, "Links are not allowed inside a project"), (call[0].__name__, rel)
    assert tree(tmp_path / "private") == before
    if WINDOWS:         # the server asks realpath, which a copy on the Mac cannot answer for
        port = vr.start_serve(pid)["port"]
        assert [get(port, p)[0] for p in ("/jump/diary.txt", "/JUMP/diary.txt", "/src/jump/sub/deep.txt", "/jump/")] == [404] * 4


# ── Show ────────────────────────────────────────────────────────────────────

def get(port: int, path: str) -> tuple:
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        c.request("GET", path)
        r = c.getresponse()
        return r.status, dict(r.getheaders()), r.read()
    finally:
        c.close()


def spellings(rel: str) -> list[str]:
    """The ways one name can be written in an address."""
    full = "".join(f"%{b:02x}" for b in rel.encode())
    return ["/" + urllib.parse.quote(rel), "/" + urllib.parse.quote(rel, safe="/:$~*|\"<>"), "/" + full, "//" + urllib.parse.quote(rel),
            "/src/%2e%2e/" + urllib.parse.quote(rel), "/" + urllib.parse.quote(rel) + "/", "/" + urllib.parse.quote(rel) + "?v=1"]


@both
def test_show_gives_no_file_away_under_another_name(make, tmp_path, windows):
    pid, d = make(tmp_path)
    sendable = [r for r in NAMES + OUTSIDE + NOT_FILES if r.isprintable() and "\ud800" not in r]
    plant(d, *sendable)
    put(d, "src/page.html", "page\n")
    port = vr.start_serve(pid)["port"]
    assert get(port, "/index.html")[0] == 200 and get(port, "/src/page.html")[2] == b"page\n"
    given = []
    # A created project never holds a file that looks like a secret (Vibe writes none), so only its other names count.
    plain = {"credentials.json", "server.pem", "id_rsa", "node_modules/a.js"} if make is created else {"node_modules/a.js"}
    for rel in sendable:
        if rel.casefold() in plain or rel in ("..", "../"):
            continue
        for path in spellings(rel):
            status, _headers, body = get(port, path)
            if status not in (400, 404) or b"kept" in body:
                given.append((path, status, body[:40]))
    assert not given
    assert [get(port, p)[2] for p in ("/..", "/../", "/%2e%2e/", "/%2e%2e%2f%2e%2e")] == [get(port, "/")[2]] * 4, "the top is the project"


def test_show_names_the_type_of_a_script_itself(tmp_path, monkeypatch, windows):
    """A program can register .js as text/plain on Windows, and with nosniff the browser would not run it."""
    pid, _d = created(tmp_path, {**SITE, "data.unknown": "x\n"})
    monkeypatch.setattr(vr.mimetypes, "guess_type", lambda *a, **k: ("text/plain", None))
    port = vr.start_serve(pid)["port"]
    assert get(port, "/app.js")[1]["Content-Type"] in ("text/javascript; charset=utf-8", "application/javascript; charset=utf-8")
    assert get(port, "/style.css")[1]["Content-Type"] == "text/css; charset=utf-8"
    assert get(port, "/data.unknown")[1]["Content-Type"] == "text/plain; charset=utf-8", "the computer knows the rest"


def test_show_does_not_follow_a_start_page_that_leads_out(tmp_path, windows):
    pid, d = created(tmp_path, {"a.txt": "a\n", "src/b.txt": "b\n"})
    put(tmp_path, "private.txt", "private\n")
    try:
        os.symlink(tmp_path / "private.txt", d / "index.html")
        os.symlink(tmp_path / "private.txt", d / "src" / "index.html")
    except OSError:
        pytest.skip("this account may not make a file link, so nobody can plant one with it either")
    port = vr.start_serve(pid)["port"]
    assert [get(port, p)[0] for p in ("/", "/src/", "/index.html")] == [404] * 3 and get(port, "/a.txt")[0] == 200


def test_the_preview_takes_no_port_that_another_program_has(windows):
    """SO_REUSEADDR means something else on Windows: with it the preview would sit down on a port that is in use."""
    import socket
    server = vr._Server(("127.0.0.1", 0), vr.http.server.BaseHTTPRequestHandler)
    server.server_close()
    assert not server.allow_reuse_address
    with socket.create_server(("127.0.0.1", 0)) as other, pytest.raises(OSError):
        vr._Server(other.getsockname(), vr.http.server.BaseHTTPRequestHandler)


# ── which folder may be attached: a made-up drive ───────────────────────────

ME = "C:\\Users\\me"
DOCS = ME + "\\OneDrive\\Documents"         # where Windows moved it
FOLDERS = [
    ME + "\\Projects\\app\\sub", ME + "\\Projects\\App Two", ME + "\\Projects\\codec\\routes", DOCS + "\\site", ME + "\\Desktop\\demo",
    DOCS + "\\WindowsPowerShell\\Modules\\x", DOCS + "\\PowerShell", DOCS + "\\Claude\\Obsidian\\_system\\bin", ME + "\\Downloads\\zip",
    ME + "\\Documents\\old", ME + "\\Music\\app", ME + "\\codec-workspace\\mine", ME + "\\codec-workspace\\vibe\\p1", ME + "\\.codec\\trash\\vibe",
    ME + "\\AppData\\Local\\Temp\\x", ME + "\\AppData\\Roaming\\Microsoft\\Windows\\Start Menu\\Programs\\Startup",
    "C:\\Users\\other\\Projects\\app", "C:\\Windows\\System32", "C:\\Program Files\\Git", "C:\\ProgramData\\docs\\site", "D:\\work\\app",
]
LINKS = {ME + "\\Projects\\jump": "C:\\Windows", ME + "\\Projects\\near": ME + "\\Projects\\app"}
FILES = [ME + "\\Projects\\app\\page.html"]


class Drive:
    """codec_vibe_attach's `os` for a computer that does not exist: names in any letter case find the folder as the disk
    spells it, links are followed, and the part that does not exist stays as it was typed."""
    sep, pathsep = "\\", ";"

    def __init__(self):
        self.asked, self.names, self.links = [], {}, {k.casefold(): v for k, v in LINKS.items()}
        for p in FOLDERS + FILES + list(LINKS):
            while len(p) > 3:
                self.names.setdefault(p.casefold(), p)
                p = ntpath.dirname(p)
        self.environ = {"SystemDrive": "C:", "SystemRoot": "C:\\Windows", "USERPROFILE": ME, "ProgramData": "C:\\ProgramData",
                        "APPDATA": ME + "\\AppData\\Roaming", "LOCALAPPDATA": ME + "\\AppData\\Local"}
        self.path = SimpleNamespace(realpath=self.realpath, lexists=lambda p: self._find(p) is not None,
                                    expanduser=lambda p: ME + p[1:] if p[:2] in ("~", "~\\", "~/") else p,
                                    **{n: getattr(ntpath, n) for n in ("join", "normpath", "isabs", "splitdrive", "dirname")})

    fspath = staticmethod(os.fspath)

    def _find(self, path):
        self.asked.append(path)
        return path if len(path) == 3 else self.names.get(path.casefold())

    def realpath(self, path, **_kw):
        self.asked.append(path)
        path = ntpath.normpath(path)
        if path[:2].upper() == "Z:":        # a network drive with a letter
            return "\\\\server\\share" + path[2:]
        if path[:2].upper() == "L:":        # a locked drive
            raise OSError("locked")
        done, parts = path[:3].upper(), path[3:].split("\\") if path[3:] else []
        for i, part in enumerate(parts):
            step = ntpath.join(done, part)
            if step.casefold() not in self.names:
                return ntpath.join(done, *parts[i:])
            done = self.realpath(self.links[step.casefold()]) if step.casefold() in self.links else self.names[step.casefold()]
        return done

    def is_link(self, path):
        self.asked.append(path)
        with contextlib.suppress(OSError):          # the real one answers no as well when it may not look
            return ntpath.join(self.realpath(ntpath.dirname(path)), ntpath.basename(path)).casefold() in self.links
        return False

    def listdir(self, path):
        real = self.realpath(path)
        return [ntpath.basename(p) for p in self.names.values() if ntpath.dirname(p) == real]

    def lstat(self, path):
        if self._find(path) is None:
            raise FileNotFoundError(path)
        return SimpleNamespace(st_mode=stat.S_IFREG if path in FILES else stat.S_IFDIR)


@pytest.fixture
def drive(monkeypatch):
    d = Drive()
    folders = {"Documents": DOCS, "Desktop": ME + "\\Desktop", "Downloads": ME + "\\Downloads", "Common Startup": "C:\\ProgramData\\Startup",
               "Startup": ME + "\\AppData\\Roaming\\Microsoft\\Windows\\Start Menu\\Programs\\Startup"}
    monkeypatch.setattr(codec_portable, "WINDOWS", True)
    monkeypatch.setattr(codec_portable, "is_link", d.is_link)
    monkeypatch.setattr(vatt, "os", d)
    monkeypatch.setattr(codec_winpaths, "os", d)
    monkeypatch.setattr(codec_winpaths, "known_folder", folders.__getitem__)
    monkeypatch.setattr(vatt, "_code_folder", lambda: ME + "\\Projects\\codec")
    monkeypatch.setattr(vp, "vibe_root", lambda: ME + "\\codec-workspace\\vibe")
    monkeypatch.setattr(vp, "trash_root", lambda: ME + "\\.codec\\trash\\vibe")
    d.folders = folders
    return d


APP = ME + "\\Projects\\app"


@pytest.mark.parametrize("typed, real", [
    (APP, APP), ("~\\Projects\\app", APP), ("~/Projects/app", APP), ("C:/Users/me/Projects/app", APP), ("C:/Users\\me/Projects\\app", APP),
    ("c:\\users\\ME\\projects\\APP", APP), ('"C:\\Users\\me\\Projects\\app"', APP), ("  " + APP + "  ", APP), (APP + "\\", APP),
    ("C:\\Users\\me\\Projects\\.\\x\\..\\app", APP), ("~/projects/app two", ME + "\\Projects\\App Two"), ("~/Documents/site", DOCS + "\\site"),
    ("~\\documents\\SITE", DOCS + "\\site"), (DOCS + "\\site", DOCS + "\\site"), ("~/Desktop/demo", ME + "\\Desktop\\demo"),
    ("~/Downloads/zip", ME + "\\Downloads\\zip"), ("~/codec-workspace/mine", ME + "\\codec-workspace\\mine"), (APP + "\\sub", APP + "\\sub"),
])
def test_a_folder_is_attached_the_way_people_write_it_there(drive, typed, real):
    assert vatt.check_folder(typed) == real and vatt.recheck(real) == real


REFUSED = {
    # a text that names another place than it says, or a device
    "\\\\server\\share\\app": "Network and device", "//server/share/app": "Network and device", "\\/server/share/app": "Network and device",
    "\\\\localhost\\C$\\Users\\me\\Projects\\app": "Network and device", "\\\\?\\C:\\Users\\me\\Projects\\app": "Network and device",
    "\\\\.\\C:\\Users\\me\\Projects\\app": "Network and device", "//?/C:/Users/me/Projects/app": "Network and device",
    '"\\\\server\\share\\app"': "Network and device", "Z:\\app": "Network and device", "C:Users\\me\\Projects\\app": "slash after the drive",
    APP + "::$INDEX_ALLOCATION": "colon", APP + ":x": "colon", "C:\\Users\\me\\PROJEC~1\\app": "short name", "~\\PROJEC~1\\app": "short name",
    APP + ".": "last character", "C:\\Users\\me\\Projects \\app": "last character", "C:\\Users\\me\\Projects.\\app": "last character",
    "C:\\Users\\me\\Projects\\con": "device", "C:\\Users\\me\\Projects\\nul.app": "device", "C:\\Users\\me\\Projects\\a*": "characters",
    "C:\\Users\\me\\Projects\\\ud800": "characters", APP + "\x01": "control character", "C:\\" + "x" * 1000: "too long",
    # not a full path
    "": "for example C:\\Users\\you", "   ": "for example C:\\Users\\you", "app": "drive letter", "Projects\\app": "drive letter",
    "..\\Projects\\app": "drive letter", "\\Users\\me\\Projects\\app": "drive letter", "/Users/me/Projects/app": "drive letter",
    "%USERPROFILE%\\Projects\\app": "drive letter", "~other\\Projects\\app": "drive letter",
    # not there, not a folder, reached through a link
    "C:\\Users\\me\\Projects\\none": "no folder at that path", "E:\\app": "no folder at that path", APP + "\\page.html": "not a folder",
    "C:\\Users\\me\\Projects\\jump": "is a link", "C:\\users\\me\\projects\\JUMP": "is a link", "C:\\Users\\me\\Projects\\near": "is a link",
    "C:\\Users\\me\\Projects\\jump\\System32": "goes through a link", "~/Projects/near/sub": "goes through a link",
    # the home folder, a whole top folder, another place
    ME: "home folder", "c:\\USERS\\ME\\": "home folder", "~": "home folder", "~\\": "home folder", "C:\\Users": "home folder", "C:\\": "home folder",
    "C:\\Users\\me\\Projects": "whole top folder", "~/projects": "whole top folder", "~/Documents": "whole top folder", DOCS: "whole top folder",
    ME + "\\Music\\app": "only folders inside", "C:\\Users\\other\\Projects\\app": "only folders inside", "D:\\work\\app": "only folders inside",
    ME + "\\Documents\\old": "only folders inside", ME + "\\OneDrive": "only folders inside", "C:\\Windows\\System32": "only folders inside",
    "C:\\Program Files\\Git": "only folders inside", ME + "\\.codec\\trash": "only folders inside", "~/AppData/Local/Temp/x": "only folders inside",
    "~/Projects/../.codec/trash": "only folders inside", "~/Projects/../../other/Projects/app": "only folders inside",
    # CODEC's own places, and where scripts run by themselves
    "~/Projects/codec": "the folder CODEC runs from", "~/projects/CODEC/Routes": "the folder CODEC runs from",
    "~/codec-workspace/vibe": "the Vibe folder", "~/codec-workspace/VIBE/p1": "the Vibe folder", "~/Documents/WindowsPowerShell": "PowerShell",
    "~/documents/windowspowershell/modules": "PowerShell", "~/Documents/POWERSHELL": "PowerShell",
    "~/Documents/Claude": "holds the Obsidian _system folder (this PC", "~/Documents/claude/obsidian/_SYSTEM/bin": "inside the Obsidian _system",
}


def test_what_may_not_be_attached_says_why(drive):
    wrong = {}
    for typed, words in REFUSED.items():
        drive.asked.clear()
        try:
            wrong[typed] = vatt.check_folder(typed)
        except vatt.Refused as e:
            if words not in str(e) or "Mac" in str(e):
                wrong[typed] = str(e)
        if words == "Network and device" and typed != "Z:\\app" and drive.asked:
            wrong[typed] = f"looked up: {drive.asked}"          # looking it up already signs in on that server
    assert not wrong


def test_places_that_are_moved_or_swapped_later_stop_opening(drive):
    drive.folders["Documents"] = "C:\\ProgramData\\docs"
    with pytest.raises(vatt.Refused, match="a folder Windows or its programs keep their files in"):
        vatt.check_folder("~/Documents/site")
    drive.folders["Documents"] = ME             # then "inside Documents" would be anywhere in the home folder
    with pytest.raises(vatt.Refused, match="only folders inside"):
        vatt.check_folder(ME + "\\Music\\app")
    assert vatt.check_folder(APP) == APP
    drive.links[APP.casefold()] = "C:\\Windows"
    with pytest.raises(vatt.Refused, match="is a link"):
        vatt.recheck(APP)
    del drive.links[APP.casefold()]
    drive.names = {k: v for k, v in drive.names.items() if not k.startswith(APP.casefold())}
    with pytest.raises(vatt.Refused, match="is missing"):
        vatt.recheck(APP)


def test_two_attached_folders_never_overlap_in_any_letters(drive):
    assert vatt.check_folder(APP, others=[APP, ME + "\\Projects\\App Two"]) == APP
    for typed, other, words in ((APP + "\\SUB", APP.upper(), "inside a folder that is already attached"),
                                (APP.lower(), (APP + "\\sub").upper(), "holds a folder that is already attached")):
        with pytest.raises(vatt.Refused, match=words):
            vatt.check_folder(typed, others=[other])


def test_a_server_that_is_off_or_a_locked_drive_stops_no_other_folder(drive):
    drive.folders.update(Documents="\\\\server\\home\\Documents", Downloads="L:\\Downloads")
    drive.environ["APPDATA"] = "\\\\server\\home\\AppData"
    assert vatt.check_folder(APP) == APP
    assert not [p for p in drive.asked if p.startswith("\\\\")], "a server that is off takes a minute to answer"
    for typed, words in (("~/Documents/site", "Network and device"), ("~/Downloads/zip", "cannot be read"), ("L:\\app", "cannot be read")):
        with pytest.raises(vatt.Refused, match=words):
            vatt.check_folder(typed)


@windows_only
def test_a_real_junction_is_never_attached_nor_opened_later(tmp_path, monkeypatch):
    pid, d = attached(tmp_path)
    put(tmp_path / "Projects" / "other", "sub/x.txt")
    junction(monkeypatch, tmp_path / "Projects" / "other", tmp_path / "Projects" / "jump")
    for typed, words in ((tmp_path / "Projects" / "jump", "is a link"), (tmp_path / "Projects" / "jump" / "sub", "goes through a link"),
                         (str(tmp_path / "Projects" / "JUMP").replace("\\", "/"), "is a link"), ("\\\\localhost\\" + str(d).replace(":", "$"), "Network")):
        status, sentence = refusal(vp.attach_folder, str(typed))
        assert status == 400 and words in sentence
    os.replace(d, tmp_path / "Projects" / "app-was")
    junction(monkeypatch, tmp_path / "Projects" / "other", d)
    assert "link" in refusal(vp.write_file, pid, "sub/x.txt", "x\n")[1] and "link" in refusal(vr.start_serve, pid)[1]
    assert tree(tmp_path / "Projects" / "other") == {"sub\\x.txt": b"kept\n"}


@windows_only
def test_the_places_are_this_accounts_real_folders(monkeypatch):
    monkeypatch.delenv("CODEC_VIBE_ATTACH_ROOTS")
    documents = codec_winpaths.known_folder("Documents")
    assert os.path.realpath(documents) in vatt.roots() and len(vatt.roots()) == len(vatt.ROOTS)
    top = "whole top folder" if os.path.isdir(documents) else "no folder at that path"
    for typed, words in ((documents, top), ("~/Documents", top), ("~", "home folder"), (os.environ["SystemRoot"], "only folders inside"),
                         (os.environ["SystemDrive"] + "\\", "home folder")):
        with pytest.raises(vatt.Refused, match=words):
            vatt.check_folder(typed)
    names = ("SystemRoot", "ProgramFiles", "ProgramData", "APPDATA", "LOCALAPPDATA")
    assert {os.path.realpath(os.environ[n]) for n in names} <= {p for p, _why in vatt.protected()}


# ── what stays off, and says so ─────────────────────────────────────────────

def client():
    import routes.vibe_agent
    import routes.vibe_exec
    import routes.vibe_playbooks
    import routes.vibe_projects
    import routes.vibe_runner
    app = FastAPI()
    for module in (routes.vibe_exec, routes.vibe_projects, routes.vibe_runner, routes.vibe_agent, routes.vibe_playbooks):
        app.include_router(module.router)
    return TestClient(app)


def test_no_command_starts_and_each_place_says_so(tmp_path, monkeypatch, windows):
    import asyncio
    pid, d = created(tmp_path)
    started = []

    def start(*a, **k):
        started.append(a)
        raise OSError("a program was started")
    monkeypatch.setattr(subprocess, "Popen", start)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    c = client()
    for language in ("python", "javascript", "typescript", "bash", "go", "rust", "swift", "ruby", "html", "cobol", ""):
        r = c.post("/api/run_code", json={"code": "print(1)", "language": language})
        assert (r.status_code, r.json()) == (501, {"error": "Running code is not available on Windows yet."})
    r = c.post(f"/api/vibe/projects/{pid}/run", json={"command": "npm start"})
    assert (r.status_code, r.json()["error"]) == (501, "Running a command is not available on Windows yet. Show the project instead")
    assert c.post(f"/api/vibe/projects/{pid}/serve").json()["kind"] == "serve", "Show works"
    with pytest.raises(vsearch.RegexFailed, match="cannot start here. Search plain text instead"):
        vsearch.run_regex("a+", "lines", [("a.txt", "aaa")], 5)
    with pytest.raises(cmdmod.Refused, match="no command was run"):
        cmdmod.run(d, vp.vibe_root(), "npm test")
    monkeypatch.setattr(vrules, "locate", lambda *a: ("missing", ""))
    with pytest.raises(vrules.RuleRefused, match="does not run commands on Windows yet"):
        vrules.check_rule("git status *", project=d)
    assert started == []


def test_a_request_from_elsewhere_is_told_about_this_pc(tmp_path, monkeypatch, windows):
    pid, _d = attached(tmp_path)
    c = client()
    for method, path in (("post", "/api/run_code"), ("post", "/api/vibe/projects/attach"), ("delete", f"/api/vibe/projects/{pid}"),
                         ("post", f"/api/vibe/projects/{pid}/serve"), ("post", f"/api/vibe/projects/{pid}/run"), ("get", "/api/vibe/doctor"),
                         ("get", f"/api/vibe/projects/{pid}/agent/commands"), ("post", "/api/vibe/playbooks/approve")):
        r = c.request(method, path, headers=REMOTE, json={"command": "npm start"})
        assert r.status_code == 403 and "this PC" in r.json()["error"] and "Mac" not in r.json()["error"], path
    monkeypatch.setattr(va, "_live", lambda pid, run: SimpleNamespace(can_run=False))
    assert refusal(va.approve_run, pid, "r1", "a1", "once") == (403, "Commands can only be approved for a run started at this PC")


NOTE = "Commands do not run on Windows yet: the agent reads and changes files, but cannot run or test them."


def notes(view) -> int:
    return sum(e["type"] == "note" and e["text"] == NOTE for e in view["events"])


def test_the_agent_works_without_commands_and_says_so_once(tmp_path, scripted, windows):  # noqa: F811
    pid, d = created(tmp_path, {**SITE, "src/deep/a.txt": "one\n"})
    view, model = run_script(pid, [
        "Look.\n@@ list_files\n", "Look.\n@@ read_file src/deep/a.txt\n", "Look.\n@@ read_file src\\deep\\a.txt\n",
        "Look.\n@@ search --regex \"o+e\"\n", "Write.\n@@ write_file src/deep/b.txt\n<<<<<<< CONTENT\ntwo\n>>>>>>> END\n", "Done.\n@@ finish\nAdded a file.\n",
    ], scripted, can_run=True)
    assert notes(view) == 1
    assert view["status"] == "done" and (d / "src" / "deep" / "b.txt").read_bytes() == b"two\n"
    asked = "\n".join(m["content"] for m in model.calls[-1])
    assert "src/deep/a.txt" in model.calls[0][-1]["content"] and "src\\deep" not in model.calls[0][-1]["content"], "one form for paths"
    assert "The regex search cannot start here" in asked and "run_check" not in model.calls[0][0]["content"]
    # a plan changes nothing, and a run started elsewhere never could run a command
    assert notes(run_script(pid, ["@@ finish\nPlan.\n"], scripted, can_run=True, mode="plan")[0]) == 0
    assert notes(run_script(pid, ["@@ finish\nDone.\n"], scripted, can_run=False)[0]) == 0


@not_on_windows("test_the_agent_works_without_commands_and_says_so_once is its twin")
def test_the_mac_run_card_has_no_such_note(tmp_path, scripted):  # noqa: F811
    pid, _d = created(tmp_path)
    assert notes(run_script(pid, ["@@ finish\nDone.\n"], scripted, can_run=True)[0]) == 0


# ── what the page and the model are told about the computer ─────────────────

def test_the_run_card_names_a_public_address_and_not_local(cfg, windows, monkeypatch):  # noqa: F811
    for base, label in (("https://models.example.com/v1", "models.example.com"), ("http://127.0.0.1:11434/v1", "Local"),
                        ("http://localhost:11434/v1", "Local"), ("http://192.168.1.20:11434/v1", "Local"),
                        ("http://[::1", "Local")):      # a slip in the settings: no crash
        cfg.update(llm_base_url=base, llm_model="some-model")
        assert va._resolve_llm("local").label == label and va.models_info()["local"]["label"] == label
    if not WINDOWS:
        monkeypatch.setattr(codec_portable, "WINDOWS", False)
        cfg.update(llm_base_url="https://models.example.com/v1")
        assert va.models_info()["local"]["label"] == "Local"


def test_a_silent_model_is_explained_the_way_it_is_set_up_there(tmp_path, scripted, windows):  # noqa: F811
    pid, _d = created(tmp_path)
    view, _model = run_script(pid, [codec_llm.STREAM_ERROR] * va.MODEL_RETRIES, scripted)
    assert end_of(view)["report"] == ("The model did not answer. Check that Ollama is running, or that the model address and "
                                      "key in Settings are right, then try again.")


def test_the_chat_speaks_of_this_pc_and_leaves_the_owners_text_alone(windows):
    text = vchat.build_system_prompt(True, "C:\\Users\\me\\this Mac\\app")
    assert "The owner chose this folder on their PC: C:\\Users\\me\\this Mac\\app\n" in text
    with pytest.raises(vchat.ChatError) as e:
        vchat.resolve_llm("local", False, {"llm_base_url": "https://models.example.com/v1", "llm_model": "some-model"})
    assert e.value.status == 409 and "models.example.com" in e.value.message and "Ollama on this PC" in e.value.message
    assert "Mac" not in e.value.message


def test_the_playbook_store_is_closed_in_any_letters(tmp_path, monkeypatch, windows):
    monkeypatch.setattr(vpb, "OWNER_DIR", tmp_path / "Vibe-Playbooks")
    monkeypatch.setattr(vpb, "APPROVALS_PATH", tmp_path / "approved.json")
    for name in ("Vibe-Playbooks", "vibe-playbooks/new/PLAYBOOK.md", "VIBE-PLAYBOOKS/x", "approved.json", "APPROVED.JSON", "Approved.json.tmp"):
        assert vpb.is_protected(tmp_path / name), name
    for name in ("vibe-playbooks-2/x", "approvedxjson", "mine/approved.json"):
        assert not vpb.is_protected(tmp_path / name), name
