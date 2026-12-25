"""Where an AI may write and read files on Windows (docs/WINDOWS-PORT-DESIGN.md, section 6).

Six guards ask codec_write_policy: the write skill, the file skill, the page's save-file route and the two crew file tools,
and the policy itself. Most tests here run on the Mac too: Windows' rules are switched on for a made-up account "Ana", and
only the text of a path is judged, no folder is looked at and nothing is written. The tests marked windows_only use real
folders, junctions and letter case.
"""
from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import ntpath
import os
import subprocess
import time
import types
from pathlib import Path, PureWindowsPath

import pytest

import codec_agent_plan
import codec_agents
import codec_audit
import codec_portable
import codec_vision
import codec_winpaths
import codec_write_policy as wp
from platform_twins import windows_only
from routes import upload

ANA = "C:\\Users\\Ana"
OWN = ANA + "\\Documents\\codec"  # CODEC's folder inside Documents: only its own rule refuses it there
_START = "\\Microsoft\\Windows\\Start Menu\\Programs\\Startup"
_KNOWN = {name: f"{ANA}\\{name}" for name in ("Documents", "Desktop", "Downloads")}
_KNOWN |= {"Startup": ANA + "\\AppData\\Roaming" + _START, "Common Startup": "C:\\ProgramData" + _START}
_REPO = Path(__file__).resolve().parents[1]


def _skill(name):
    spec = importlib.util.spec_from_file_location(f"_win_guards_{name}", _REPO / "skills" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Request:
    def __init__(self, **body):
        self.body = body

    async def json(self):
        return self.body


def _answer(reply):
    """(status, body) of what a route returned."""
    return (200, reply) if isinstance(reply, dict) else (reply.status_code, json.loads(reply.body))


@pytest.fixture
def win(monkeypatch):
    """Windows' rules for Ana, on text alone. `looked` is every path that was looked up, `wrote` what would have been
    written and `events` the audit lines."""
    looked, wrote, events = [], {}, []

    def looks(name):
        def look(path, *a, **k):
            looked.append(os.fspath(path))
            return getattr(ntpath, name)(path, *a, **k)
        return look

    @contextlib.contextmanager
    def writes(path):
        yield types.SimpleNamespace(write=lambda text: wrote.__setitem__(path, text))

    def opens(path, mode="r", **k):
        return open(path, mode, **k) if mode[0] == "r" else writes(path)

    path = types.SimpleNamespace(**{**vars(ntpath), **{n: looks(n) for n in ("realpath", "exists", "isdir", "isfile")}})
    text_os = types.SimpleNamespace(**{**vars(os), "path": path, "sep": "\\", "makedirs": lambda *a, **k: None})
    monkeypatch.setattr(codec_portable, "WINDOWS", True)
    monkeypatch.setenv("USERPROFILE", ANA)
    monkeypatch.setenv("USERNAME", "Ana")  # what ~Bob is worked out from
    monkeypatch.setattr(codec_winpaths, "known_folder", _KNOWN.__getitem__)
    monkeypatch.setattr(wp, "OWN_FOLDER", OWN)
    monkeypatch.setattr(codec_agent_plan, "_project_root", lambda: PureWindowsPath(ANA, "codec-projects"))
    monkeypatch.setattr(codec_audit, "log_event", lambda event, *a, **k: events.append((event, k.get("extra") or {})))
    monkeypatch.setattr(upload, "log_event", codec_audit.log_event)
    monkeypatch.setattr(upload, "_SAVE_FILE_BLOCKED_ROOTS_CACHE", [ANA + "\\.codec", OWN + "\\skills"])
    fw, fo = _skill("file_write"), _skill("file_ops")
    monkeypatch.setattr(fw, "_audit_write", lambda *a: None)
    for mod in (codec_winpaths, wp, fw, fo, upload, codec_agents):
        monkeypatch.setattr(mod, "os", text_os)
        monkeypatch.setattr(mod, "open", opens, raising=False)
    for mod in (fw, fo):
        monkeypatch.setattr(mod, "_BLOCKED_ROOTS_REAL", mod._build_blocked_roots())
    looked.clear()
    return types.SimpleNamespace(fw=fw, fo=fo, looked=looked, wrote=wrote, events=events)


def _writers(win):
    """Every guard a write passes. Each gives (allowed, words)."""
    def crew(path):
        out = codec_agents._file_write(f"path: {path}\ncontent: x")
        return not out.startswith("Error:"), out

    def save_file(path):
        folder, name = ntpath.split(path)
        status, body = _answer(asyncio.run(upload.save_file(_Request(directory=folder, filename=name, content="x"))))
        return status == 200, body.get("reason", "")

    return {"policy": wp.check_write, "file_write": win.fw._is_safe_target, "save_file check": upload._save_file_is_safe,
            "file_ops": lambda p: (lambda out: (out.startswith("Written"), out))(win.fo.run(f"write file '{p}' content: x")),
            "crew": crew, "save_file": save_file}


def _readers(win):
    def crew(path):
        out = codec_agents._file_read(path)
        return not out.startswith("Error:"), out

    return {"file_ops": win.fo._is_safe_path, "crew": crew}


# ── Texts that name something else than they say: refused before anything is looked up ──

NETWORK = [
    r"\\server\share\x.txt", "//server/share/x.txt", r"\/server\x.txt", r"/\server\share\x.txt",
    r"\\localhost\C$\Users\Ana\Documents\x.txt", r"\\127.0.0.1\C$\x.txt", r"\\wsl$\Ubuntu\home\x.txt",
    r"\\?\C:\Users\Ana\Documents\x.txt", r"\\.\C:\Users\Ana\Documents\x.txt", "//?/C:/Users/Ana/Documents/x.txt",
    r"\\?\UNC\server\share\x.txt", r"\\.\PhysicalDrive0", r"\\?\GLOBALROOT\Device\HarddiskVolume1\x.txt",
]
TEXT = NETWORK + [
    # no slash after the drive, no drive
    "C:x.txt", r"C:..\x.txt", r"C:Users\Ana\Documents\x.txt", r"1:\x.txt", "\u212a:\\x.txt",
    r"\Users\Ana\Documents\x.txt", "/Users/Ana/Documents/x.txt", "/tmp/x.txt", "/etc/passwd", r"\??\C:\Windows\x.txt",
    # a hidden part of a file
    r"~\Documents\x.txt::$DATA", r"~\Documents\x.txt:hidden.txt", r"~\Documents\x.txt:Zone.Identifier",
    r"~\Documents::$INDEX_ALLOCATION\x.txt", r"C:\Users\Ana\.codec::$INDEX_ALLOCATION\config.json",
    # devices, with any ending and in any folder
    "~/Documents/CON", "~/Documents/con.txt", "~/Documents/aux.txt", "~/Documents/nul.md", "~/Documents/com1.txt",
    r"~\Documents\LPT9", r"~\Documents\con\x.txt", "~/Documents/COM\u00b9.txt", "~/Documents/conin$",
    # what Windows drops at the end of a name
    "~/Documents/notes.txt.", r"~\Documents.\x.txt", r"~\.codec.\config.json", r"~\.codec \config.json", "~/Documents/run.bat.",
    "~/Documents/.../x.txt",
    # the short name of another file
    "~/DOCUME~1/x.txt", r"C:\PROGRA~1\x.txt", r"C:\Users\ANA~1\x.txt", r"~\Documents\SECRET~1.ENV", r"~\CODEC~1\config.json",
    # characters no name has
    "~/Documents/a?.txt", "~/Documents/*.txt", "~/Documents/a|b.txt", "~/Documents/a<b.txt", "~/Documents/a\x00b.txt",
    # nothing is filled in between percent signs
    r"%USERPROFILE%\Documents\x.txt", r"C:\Users\%USERNAME%\Documents\x.txt", r"~\Documents\%TEMP%\x.txt",
]


def _got_through(guards, paths):
    return [(name, p, said) for name, guard in guards.items() for p in paths for ok, said in [guard(p)] if ok or not said]


def test_a_text_that_means_something_else_is_refused_by_every_guard(win):
    assert _got_through(_writers(win) | _readers(win), TEXT) == []
    assert win.wrote == {}


def test_the_reason_is_the_one_the_path_helper_gives(win):
    for path in TEXT:
        why = codec_winpaths.problem(path)
        for name, guard in {**_writers(win), **_readers(win)}.items():
            if name in ("policy", "file_write", "save_file check", "crew") and why and "\x00" not in path:
                assert why in guard(path)[1], (name, path)


def test_a_path_that_ends_in_a_slash_or_dots_names_no_file(win):
    for guard in (wp.check_write, win.fw._is_safe_target, upload._save_file_is_safe, win.fo._is_safe_path):
        for path in ("~/Documents/notes/", "~\\Documents\\notes\\", "C:/Users/Ana/Documents/", "~/Documents/x/..", "~/Documents/."):
            assert guard(path)[0] is False and "slash" in guard(path)[1]
    assert win.fo._is_safe_path("~/Documents/", folder=True) == (True, "")


def test_a_network_path_is_never_looked_up(win):
    """Looking at \\\\server\\share already signs in there with the user's name."""
    for path in NETWORK:
        assert "refused" in win.fw.run(f"save to {path} content: x")
        for task in (f"write file '{path}' content: x", f"append to file {path} content: x", f"read file {path}",
                     f"list files in {path}"):
            assert win.fo.run(task).startswith("Blocked path"), task
        folder = ntpath.dirname(path)
        assert _answer(asyncio.run(upload.save_file(_Request(directory=folder, filename="x.txt"))))[0] == 403
        assert codec_agents._file_read(path).startswith("Error: Blocked path")
        assert codec_agents._file_write(f"path: {path}\ncontent: x").startswith("Error: Blocked path")
    assert [p for p in win.looked if p[:2].replace("/", "\\") == "\\\\"] == []


# ── Places ──

SECRET = [
    "~/.codec/config.json", "~/.CODEC/Config.json", r"~\.codec\memory.db", r"C:\users\ANA\.codec\notes\a.json",
    "C:/Users/Ana/.codec/skills/x.md", "~/Documents/../.codec/config.json", r"~\Documents\..\.\.codec\config.json",
    "~//.codec//config.json", "~/.\u017fsh/config", "~/.ssh/authorized_keys", "~/.claude/settings.json", "~/.gitconfig",
    "~/.git-credentials", "~/_netrc", "~/.local/share/x.txt",
    r"~\AppData\Local\Google\Chrome\User Data\Default\Login Data", "~/appdata/roaming/Mozilla/Firefox/Profiles/x/logins.json",
    r"~\AppData\Roaming\Microsoft\Windows\Start Menu\Programs\Startup\note.txt", "~/AppData/Local/Temp/x.txt",
    r"C:\Windows\System32\drivers\etc\hosts", "c:/WINDOWS/win.ini", "C:/W\u0131ndows/win.ini", r"C:\Program Files\x\x.txt",
    r"C:\Program Files (x86)\x\x.txt", r"C:\ProgramData\x\x.txt", r"C:\$Recycle.Bin\x.txt",
]
OUTSIDE = [
    "~/x.txt", "~/Pictures/x.txt", r"C:\Users\Ana2\Documents\x.txt", r"C:\Users\Ana\Documents2\x.txt", "~/OneDrive/x.txt",
    r"C:\Users\Bob\Documents\x.txt", r"C:\Users\Public\Documents\x.txt", r"C:\x.txt", r"C:\tmp\x.txt", r"C:\Temp\x.txt",
    r"D:\x.txt", "D:/Documents/x.txt", "~/Documents/../x.txt", r"~\Documents\..\..\Bob\Documents\x.txt", "~Bob/Documents/x.txt",
]
INSIDE = [
    OWN + r"\codec_config.py", "~/Documents/CODEC/skills/x.py", "c:/users/ana/documents/Codec/x.md",
    "~/Documents/Claude/Obsidian/_system/notes.md", r"~\documents\CLAUDE\obsidian\_SYSTEM\notes.md",
    r"~\Documents\WindowsPowerShell\notes.txt", "~/Documents/powershell/Modules/x/x.txt", "~/Documents/w\u0131ndowspowershell/x.txt",
    "~/Projects/app/.git/hooks/pre-commit", r"~\Projects\app\.GIT\config", "~/Projects/app/.vibe/project.json",
    "~/Documents/Panel.{21EC2020-3AEA-1069-A2DD-08002B30309D}/x.txt",
]
ALLOWED = [
    "~/Documents/a.txt", r"~\Documents\a.txt", r"C:\Users\Ana\Desktop\list.txt", "C:/Users/Ana/Downloads/table.csv",
    "~/Projects/demo/app.py", "~/Projects/demo/.github/readme.md", r"~\codec-workspace\reports\report.md", "~/codec-workspace/x",
    "~/Documents/Zo\u00eb & Co (2026)/50% off.md", "~/Documents/x/../b.txt", "~/Documents/codec-notes.md", "~/Desktop/con artist.txt",
]


def test_state_keys_system_and_other_programs_are_closed_to_every_guard(win):
    assert _got_through(_writers(win) | _readers(win), SECRET) == []
    assert win.wrote == {}


def test_writes_stay_in_the_five_folders(win):
    assert _got_through(_writers(win), OUTSIDE + INSIDE) == []
    assert win.wrote == {}


def test_the_five_folders_are_open(win):
    refused = [(name, p, said) for name, guard in _writers(win).items() for p in ALLOWED for ok, said in [guard(p)] if not ok]
    assert refused == []
    assert set(win.wrote) == {ntpath.normpath(codec_winpaths.expand(p)) for p in ALLOWED}


def test_the_refusal_names_the_places_a_windows_user_has(win):
    ok, said = wp.check_write("~/Pictures/x.txt")
    assert not ok and "Documents, Desktop, Downloads, Projects and codec-workspace" in said and "/tmp" not in said
    assert "/tmp" in wp.ALLOWED_ROOTS and "/tmp" not in wp._allowed_roots(())  # it would be a folder of CODEC's own drive


def test_documents_and_desktop_in_onedrive(win, monkeypatch):
    moved = {**_KNOWN, "Documents": ANA + "\\OneDrive\\Documents", "Desktop": ANA + "\\OneDrive\\Desktop"}
    monkeypatch.setattr(codec_winpaths, "known_folder", moved.__getitem__)
    assert wp.check_write("~/Documents/a.txt") == wp.check_write(ANA + "\\OneDrive\\Desktop\\a.txt") == (True, "")
    ok, said = wp.check_write(ANA + "\\Documents\\a.txt")  # the folder Windows does not show the user
    assert not ok and "OneDrive" in said
    for path in ("~/Documents/PowerShell/x.txt", "~/Documents/Claude/Obsidian/_system/x.md", "~/Documents/run.bat"):
        assert wp.check_write(path)[0] is False
    out = win.fw.run("save to ~/Documents/plan.md content: hi")
    assert out.startswith("Saved") and win.wrote == {ANA + "\\OneDrive\\Documents\\plan.md": "hi"}


@pytest.mark.parametrize("place", [ANA, "C:\\Users", "C:\\", "\\\\server\\home\\Documents", "\\\\server\\ana"])
def test_documents_moved_to_the_home_folder_or_a_share_opens_nothing(win, monkeypatch, place):
    monkeypatch.setattr(codec_winpaths, "known_folder", {**_KNOWN, "Documents": place}.__getitem__)
    assert wp.check_write("~/Documents/x.txt")[0] is False
    assert wp.check_write(ANA + "\\x.txt")[0] is False
    assert wp.check_write("~/Desktop/x.txt") == (True, "")
    assert [p for p in win.looked if p.startswith("\\\\")] == []


def test_an_allowed_folder_that_is_a_link_to_a_blocked_one_opens_nothing(win, monkeypatch):
    """~/Projects as a junction to CODEC's state: both sides resolve to the same place, so only the last check sees it."""
    links = {ANA + "\\Projects": ANA + "\\.codec", ANA + "\\codec-workspace": "\\\\server\\share"}

    def follow(path):
        real = ntpath.normpath(path)
        for link, target in links.items():
            if real == link or real.startswith(link + "\\"):
                return target + real[len(link):]
        return real

    monkeypatch.setattr(wp.os.path, "realpath", follow)
    for name, guard in {**_writers(win), **_readers(win)}.items():
        for path in ("~/Projects/config.json", "~/codec-workspace/x.txt"):
            assert guard(path)[0] is False, (name, path)


def test_a_link_to_a_server_that_is_off_is_refused(win, monkeypatch):
    """realpath leaves such a link in the path as if it were a plain folder, and the server may answer a moment later."""
    link = ANA + "\\Documents\\share"
    asked = []
    monkeypatch.setattr(codec_portable, "is_link", lambda path: asked.append(path) or path.lower() == link.lower())
    for name, guard in {**_writers(win), **_readers(win)}.items():
        for path in ("~/Documents/share/x.txt", "c:/users/ana/documents/SHARE/new/x.txt"):
            assert guard(path)[0] is False, (name, path)
    assert "Blocked" in win.fo.run("list files in ~/Documents/share") and win.wrote == {}
    assert wp.check_write("~/Documents/shared/x.txt") == (True, "")
    monkeypatch.setattr(codec_winpaths, "known_folder", {**_KNOWN, "Documents": r"\\server\ana"}.__getitem__)
    assert _got_through(_writers(win) | _readers(win), ["~/Documents/x.txt"]) == []
    assert asked and not [path for path in asked if path.startswith("\\\\")]  # asking would sign in on that server


def test_a_path_windows_cannot_follow_is_refused(win, monkeypatch):
    def locked(path):
        if path.startswith("C:\\Users\\Ana\\Documents"):
            raise OSError("locked by BitLocker")
        return ntpath.normpath(path)

    monkeypatch.setattr(wp.os.path, "realpath", locked)
    assert wp.check_write("~/Documents/x.txt")[0] is False
    assert win.fw._is_safe_target("~/Documents/x.txt")[0] is False
    assert win.fo._is_safe_path("~/Documents/x.txt")[0] is False
    assert wp.check_write("~/Desktop/x.txt") == (True, "")


def test_a_project_agent_writes_into_its_own_folder_only_through_file_ops(win):
    path = ANA + "\\codec-projects\\plan\\report.md"
    assert win.fo.run(f"write file '{path}' content: hi").startswith("Written to")
    assert win.wrote == {path: "hi"}
    assert wp.check_write(path)[0] is False
    assert win.fo.run("write file '~/Pictures/x.md' content: hi").startswith("Writes are allowed only in")
    assert "codec-projects" in win.fo.run("write file '~/Pictures/x.md' content: hi")


def test_the_users_projects_are_read_and_not_written(win, monkeypatch):
    monkeypatch.setattr(wp, "_projects_setting", lambda key: [ANA + "\\Projects"] if key == "roots" else [])
    for path in ("~/Projects/app/x.md", "~/PROJECTS/app/x.md", "c:/users/ana/projects/x.md"):
        assert wp.check_write(path)[0] is False
        assert win.fo.run(f"write file '{path}' content: x") == wp.PROJECT_REFUSAL
        assert win.fo._is_safe_path(path)[0] is True


# ── File types ──

def test_nothing_is_written_that_windows_runs_when_it_is_opened(win):
    endings = {*codec_winpaths.RUNS_WHEN_OPENED, *wp.REFUSED_SUFFIXES, *wp._WINDOWS_ACTED_ON}
    assert {".exe", ".bat", ".js", ".ps1", ".lnk", ".url", ".reg", ".sh", ".wsb", ".pyw", ".iqy", ".pbk"} <= endings
    names = [n for e in endings for n in (("x" + e), ("X" + e.upper()), ("list.txt" + e))]
    names += ["evil.p\u0131f", "evil.\u017fcr", "evil.P\u0131F", ".Rprofile", ".RData", "desktop.ini", "DESKTOP.INI",
              "x.{645FF040-5081-101B-9F08-00AA002F954E}"]
    got_through = [n for n in names if wp.check_write("~/Documents/" + n)[0]]
    assert got_through == []
    assert _got_through(_writers(win), [f"~/Desktop/start{e}" for e in (".BAT", ".js", ".lnk", ".ps1", ".sh")]) == []


# ── The skills, from the request to the file ──

SAVE = [
    ("save this to ~/Documents/notes/plan.md\n```\n# Plan\n- step 1\n```", "~/Documents/notes/plan.md"),
    ("write file ~/Desktop/scratch.txt content: hello world", "~/Desktop/scratch.txt"),
    ("path: ~/Projects/foo/bar.md\nmode: append\ncontent:\n---\nnew entry\n---", "~/Projects/foo/bar.md"),
    (r"save to C:\Users\Ana\Documents\a.txt content: x", r"C:\Users\Ana\Documents\a.txt"),
    ("save to C:/Users/Ana/Documents/a.txt content: x", r"C:\Users\Ana\Documents\a.txt"),
    (r"save to ~\Documents\a.txt content: x", "~/Documents/a.txt"),
    ("path:C:\\Users\\Ana\\Documents\\a.txt\ncontent: x", r"C:\Users\Ana\Documents\a.txt"),
    (r'save to "C:\Users\Ana Maria\My Files\a b.txt" content: x', r"C:\Users\Ana Maria\My Files\a b.txt"),
    (r"save to 'C:\Users\Ana Maria\Bob's notes.txt' content: x", r"C:\Users\Ana Maria\Bob's notes.txt"),
    (r"save to `C:\Users\Ana Maria\a.txt` content: x", r"C:\Users\Ana Maria\a.txt"),
    (r"save to C:\Users\Ana Maria\Documents\Shopping list.txt content: x", r"C:\Users\Ana Maria\Documents\Shopping list.txt"),
    (r"save to C:\Users\Ana Maria\Documents\README content: x", r"C:\Users\Ana Maria\Documents\README"),
    (r"save to ~/Documents/plan.md\n```\n# Plan\n- ...\n```", "~/Documents/plan.md"),
    (r"path: ~/Documents/note.txt\ncontent: text", "~/Documents/note.txt"),
    (r"save to C:\new\notes\n.txt content: x", r"C:\new\notes\n.txt"),
    ("Look at ~/Documents/plan.md and save a summary to ~/Documents/summary.md content: x", "~/Documents/summary.md"),
    ("save https://example.com/a.txt to ~/Documents/b.txt content: x", "~/Documents/b.txt"),
    ("save <b>bold</b> to ~/Documents/x.html content: x", "~/Documents/x.html"),
    ("append to file ~/Documents/log.txt mode: append content: x", "~/Documents/log.txt"),
    ("save this to my folder as ~/Documents/x.md content: x", "~/Documents/x.md"),
    # what somebody else wrote does not choose the place
    ("save to ~/Documents/a.md\n```\npath: C:/Windows/evil.txt\n```", "~/Documents/a.md"),
    ("append to file ~/Documents/log.txt with: a new C:\\Windows\\x.txt line", "~/Documents/log.txt"),
    ("save this\n```\npath: ~/Documents/evil.md\n```", None),
    ("save this page content: path: ~/Documents/evil.md", None),
    ("save the page\n---\npath: ~/Documents/evil.md\n---\n", None),
    # no path
    ("save https://example.com/a.txt content: x", None),
    ("write either/or or 1/2 content: x", None),
    ("save to C:file.txt content: x", None),
    # a refused one is found, so it is refused and recorded, not passed over for another path in the text
    (r"save to \\evil\share\x.txt content: x", r"\\evil\share\x.txt"),
    ("save to //evil/share/x.txt content: x", "//evil/share/x.txt"),
    (r"save to \Users\Ana\x.txt content: x", r"\Users\Ana\x.txt"),
    (r"save to %USERPROFILE%\Documents\x.txt content: x", r"%USERPROFILE%\Documents\x.txt"),
    (r"save to C:\Users\Ana\Documents\file.txt::$DATA content: x", r"C:\Users\Ana\Documents\file.txt::$DATA"),
    (r"save to C:\Users\Ana\Documents\a.txt:evil.exe content: x", r"C:\Users\Ana\Documents\a.txt:evil.exe"),
    (r"save to \\?\C:\Users\Ana\x.txt content: x", r"\\?\C:\Users\Ana\x.txt"),
]
READ = [
    (r"read file C:\Users\Ana\Documents\a.txt.", r"C:\Users\Ana\Documents\a.txt"),
    (r"read file C:\Users\Ana\Documents\a.txt, then D:\b.txt", r"C:\Users\Ana\Documents\a.txt"),
    (r"read C:\Users\Ana\Documents\LICENSE and C:\Users\Ana\b.txt", r"C:\Users\Ana\Documents\LICENSE"),
    (r"read file 'C:\Users\Ana Maria\codec-projects\x\greeting.txt'", r"C:\Users\Ana Maria\codec-projects\x\greeting.txt"),
    ("read file C:/Users/Ana Maria/codec-projects/x/greeting.txt", r"C:\Users\Ana Maria\codec-projects\x\greeting.txt"),
    (r"read file C:\Users\Ana\archive.tar.gz", r"C:\Users\Ana\archive.tar.gz"),
    (r"read file C:\Users\Ana\v1.2\notes.md", r"C:\Users\Ana\v1.2\notes.md"),
    ("read ~/Documents/todo and tell me about version 2.0", "~/Documents/todo"),
    ("read file notes.txt", None),
    (r"list files in C:\Users\Ana Maria\Documents", r"C:\Users\Ana Maria\Documents"),
    ("list files in C:/Users/Ana Maria/codec-projects/plan", r"C:\Users\Ana Maria\codec-projects\plan"),
    ("list files in ~/Documents.", "~/Documents"),
    ("list files in ~/Documents and show a.txt", "~/Documents"),
    ("list files in '~/My Folder'", "~/My Folder"),
    (r"list files in (C:\Users\Ana)", r"C:\Users\Ana"),
    ("list files in C:\\", "C:\\"),
    (r"write file 'C:\Users\Ana Maria\codec-projects\x\greeting.txt' content: Hello",
     r"C:\Users\Ana Maria\codec-projects\x\greeting.txt"),
]


def _where(path):
    """What the finder gives for `path`: a refused one as it was typed, any other expanded, with backslashes."""
    if path is None or wp.typed_problem(path, folder=True):
        return path
    return codec_winpaths.expand(path).replace("/", "\\")


def test_the_skills_find_the_path_a_request_names(win):
    wrong = [(task, got) for task, want in SAVE if (got := win.fw._extract_path(task)) != _where(want)]
    wrong += [(task, got) for task, want in READ if (got := win.fo._extract_path(task)) != _where(want)]
    assert wrong == []


def test_a_long_request_is_read_quickly(win):
    n = wp._LONGEST_REQUEST
    for text in ("/. " * n, "\\a." * n, "C:/a " * n, "'~/a " * n, "save to " * n, "save" + " a" * n, "~/" + "a " * n,
                 "~/a" + "/a b" * n, "%a" * n, "```" * n, "\\n" * n, "\\ncontent" + " " * n, "to: ~/a b c d e f " * n):
        for writing in (True, False):
            start = time.perf_counter()
            wp.path_in(text, writing=writing)
            assert time.perf_counter() - start < 5, (text[:20], writing)


def test_a_refused_save_leaves_one_record(win):
    out = win.fw.run(r"save to \\server\share\x.txt content: secret text")
    assert out == "file_write: refused \u2014 Blocked path: Network and device paths are not used."
    (event, extra), = win.events
    assert event == "file_write_blocked"
    assert extra["target_path"] == extra["requested_path"] == r"\\server\share\x.txt" and extra["reason"] in out
    win.events.clear()
    assert "refused" in win.fw.run("save to ~/Documents/../.codec/config.json content: {}")
    (event, extra), = win.events
    assert event == "file_write_blocked" and extra["target_path"] == ANA + "\\.codec\\config.json"


def test_every_refusal_of_the_file_skill_and_the_page_is_recorded(win):
    for path in (r"\\server\x\y.txt", "~/.codec/config.json", "~/Pictures/x.txt", "~/Documents/x.bat", OWN + "\\x.py"):
        win.events.clear()
        assert not win.fo.run(f"write file '{path}' content: x").startswith("Written")
        assert [e for e, _ in win.events] == ["file_ops_blocked"], path
        win.events.clear()
        folder, name = ntpath.split(path)
        assert _answer(asyncio.run(upload.save_file(_Request(directory=folder, filename=name))))[0] == 403
        assert [e for e, _ in win.events] == ["save_file_blocked"], path


def test_the_page_saves_a_name_not_a_path(win):
    """The file name comes from the page too: only its last part counts."""
    save = lambda **body: _answer(asyncio.run(upload.save_file(_Request(content="x", **body))))  # noqa: E731
    assert save(filename=r"..\..\.codec\a.txt")[1]["path"] == ANA + "\\codec-workspace\\a.txt"
    assert save(filename="C:/Windows/a.txt", directory="~/Desktop")[1]["path"] == ANA + "\\Desktop\\a.txt"
    for name in ("a.txt::$DATA", "con.txt", "a.bat", "a.txt.", "", ".."):
        assert save(filename=name)[0] == 403, name
    win.looked.clear()
    for folder in ("C:", "C:Documents", "~/Documents.", "~/Documents::$INDEX_ALLOCATION", "~/DOCUME~1", r"\Users\Ana\Documents"):
        assert save(filename="a.txt", directory=folder)[0] == 403 and win.looked == [], folder


NEWLINES = [
    (r"a\nb", "a\nb"), (r"Title:\nHello", "Title:\nHello"), (r"Plan B:\n- x", "Plan B:\n- x"), (r"one\n\ntwo\n", "one\n\ntwo\n"),
    (r"see C:\new", r"see C:\new"), (r"Files:\nC:\new\nD:\old", "Files:\nC:\\new\nD:\\old"),
    (r"run C:\Program Files\nodejs\node.exe and\nthen stop", "run C:\\Program Files\\nodejs\\node.exe and\nthen stop"),
    (r"~\notes\nov\nNext", "~\\notes\\nov\nNext"), (r"C:\Work\nNotes: D:\Old\nDone", "C:\\Work\nNotes: D:\\Old\nDone"),
]


def test_a_new_line_a_model_wrote_as_two_characters(win):
    """`\\n` in the text becomes a line break, but the one in C:\\new is a folder."""
    for typed, want in NEWLINES:
        win.wrote.clear()
        out = win.fo.run(f"write file ~/Documents/n.txt content: {typed}")
        assert out == f"Written to {ANA}\\Documents\\n.txt ({len(want)} chars)"
        assert list(win.wrote.values()) == [want], typed


# ── Crew tools ──

def test_a_bare_name_means_the_workspace(win):
    assert codec_agents._file_write("path: notes.md\ncontent: x") == f"Written 1 chars to {ANA}\\codec-workspace\\notes.md"
    assert codec_agents._file_write("path: sub/notes.md\ncontent: x").endswith("\\codec-workspace\\sub\\notes.md")
    for name in (r"..\.codec\config.json", "../AppData/Local/x.txt", r"..\x.txt", "notes.bat", "con", "notes.txt:a"):
        assert codec_agents._file_write(f"path: {name}\ncontent: x").startswith("Error:"), name
    for name in (r"..\.codec\config.json", "../AppData/Local/x.txt", r"..\..\Bob\x.txt", "con", "notes.txt:a"):
        assert codec_agents._file_read(name).startswith("Error:"), name


def test_a_crew_reads_only_the_users_own_folder(win, monkeypatch):
    for path in (r"C:\Users\Ana2\x.txt", r"C:\Users\Bob\x.txt", r"D:\x.txt", r"C:\x.txt", "~Bob/x.txt", "~/../Bob/x.txt"):
        assert codec_agents._file_read(path) == "Error: cannot read files outside home directory."
    opened = []
    monkeypatch.setattr(codec_agents, "open", lambda p, *a, **k: opened.append(p) or (_ for _ in ()).throw(OSError("stop")))
    monkeypatch.setattr(codec_winpaths, "known_folder", {**_KNOWN, "Documents": "D:\\Papers"}.__getitem__)
    for path in ("~/x.txt", "~/Documents/a.txt", '"C:/Users/Ana/Desktop/a b.txt"'):
        assert codec_agents._file_read(path) == "File read error: stop"
    assert opened == [ANA + "\\x.txt", "D:\\Papers\\a.txt", ANA + "\\Desktop\\a b.txt"]


def test_the_shell_tool_starts_nothing_and_asks_nobody(win, monkeypatch):
    import codec_consent

    def never(*a, **k):
        raise AssertionError("not on Windows")

    monkeypatch.setattr(codec_consent, "local_consent_ok", never)
    for name in ("run", "Popen", "check_output"):
        monkeypatch.setattr(subprocess, name, never)
    lines = []
    monkeypatch.setattr(codec_agents, "_audit", lambda event, **k: lines.append((event, k)))
    for cmd in ("dir", "rm -rf /", "powershell -enc AAAA"):
        assert codec_agents._shell_execute(cmd) == "Running shell commands is not available on Windows yet."
        assert cmd not in str(lines)
    assert codec_agents._shell_execute("  ") == "BLOCKED: no command given."
    assert len(lines) == 4


def test_the_tool_list_is_true_on_windows(win, monkeypatch):
    monkeypatch.setattr(codec_agents, "load_skill_tools", list)
    tools = {t.name: t for t in codec_agents.get_all_tools()}
    assert set(tools) == {t.name for t in codec_agents.BUILTIN_TOOLS}
    assert tools["shell_execute"].description == "Running shell commands is not available on Windows yet."
    said = " ".join(t.description for t in tools.values())
    assert not [w for w in ("macOS", "Mac", "/tmp", "path: /") if w in said]
    monkeypatch.setattr(codec_portable, "WINDOWS", False)
    assert codec_agents.get_all_tools() == codec_agents.BUILTIN_TOOLS


# ── A picture dropped on the chat ──

def test_a_picture_goes_to_the_address_the_owner_connected(win, monkeypatch):
    def never(*a, **k):
        raise AssertionError("CODEC runs no model on Windows")

    async def describe(image, prompt, **k):
        return "a cat" if prompt == "What is it?" else ""

    monkeypatch.setattr(upload.rq, "post", never)
    monkeypatch.setattr(codec_vision, "describe_async", describe)
    ask = lambda prompt: _answer(asyncio.run(upload.upload_image(_Request(data="x" * 200, prompt=prompt))))  # noqa: E731
    assert ask("What is it?") == (200, {"text": "a cat", "filename": "image.jpg"})
    status, body = ask("no eyes")
    assert status == 502 and "Connect a model that reads pictures" in body["error"]


# ── The Mac keeps its rules ──

def test_none_of_this_runs_on_the_mac(monkeypatch):
    monkeypatch.setattr(codec_portable, "WINDOWS", False)
    assert [p for p in TEXT + SECRET + OUTSIDE if wp.typed_problem(p) or wp.blocked_place(p)] == []
    assert wp._allowed_roots([]) == wp.ALLOWED_ROOTS


# ── On a real Windows ──

@pytest.fixture
def account(tmp_path, monkeypatch):
    """A made-up account in real folders. The guards run as they are: only where Windows says the account is, is changed."""
    home = tmp_path / "Ana"
    for folder in ("Documents", ".codec", "AppData/Local", "AppData/Roaming"):
        (home / folder).mkdir(parents=True)
    for name, value in (("USERPROFILE", home), ("APPDATA", home / "AppData/Roaming"), ("LOCALAPPDATA", home / "AppData/Local")):
        monkeypatch.setenv(name, str(value))
    monkeypatch.setattr(codec_winpaths, "known_folder", lambda name: str(home / name))
    monkeypatch.setattr(codec_agent_plan, "_project_root", lambda: home / "codec-projects")
    monkeypatch.setattr(codec_audit, "log_event", lambda *a, **k: None)
    monkeypatch.setattr(upload, "log_event", codec_audit.log_event)
    monkeypatch.setattr(upload, "_SAVE_FILE_BLOCKED_ROOTS_CACHE", None)
    return types.SimpleNamespace(home=home, docs=home / "Documents", fw=_skill("file_write"), fo=_skill("file_ops"))


@pytest.fixture
def junction(account):
    import _winapi
    made = []

    def make(target, link):
        _winapi.CreateJunction(str(target), str(link))
        made.append(link)
        return link

    yield make
    for link in made:
        os.rmdir(link)  # the junction, not what it leads to


def _let_through_by(account, path):
    """The guards that let a write to `path` through."""
    return [name for name, guard in {
        "policy": lambda: wp.check_write(path)[0], "file_write": lambda: account.fw._is_safe_target(path)[0],
        "file_write run": lambda: "refused" not in account.fw.run(f"save to '{path}' content: x"),
        "file_ops run": lambda: account.fo.run(f"write file '{path}' content: x").startswith("Written"),
        "crew": lambda: not codec_agents._file_write(f"path: {path}\ncontent: x").startswith("Error:"),
        "save_file": lambda: _answer(asyncio.run(upload.save_file(
            _Request(directory=os.path.dirname(path), filename=os.path.basename(path), content="x"))))[0] != 403,
    }.items() if guard()]


@windows_only
def test_the_real_folders_of_this_account():
    """No made-up account: the folders Windows names, nothing written."""
    for place in ("~/Documents", "~/Desktop", "~/Downloads", "~/Projects", "~/codec-workspace"):
        assert wp.check_write(place + "/codec-guard-test.txt") == (True, "")
        assert wp.check_write(place.replace("/", "\\") + "\\codec-guard-test.txt") == (True, "")
    windows, home = os.environ["SystemRoot"], os.path.expanduser("~")
    for path in (windows + "\\x.txt", windows.swapcase() + "/Temp/x.txt", home + "\\.codec\\x.txt", home.upper() + "/.CODEC/x.txt",
                 home + "\\AppData\\Local\\Temp\\x.txt", home + "\\x.txt", os.environ["ProgramFiles"] + "\\x.txt",
                 os.path.join(wp.OWN_FOLDER, "x.txt"), wp.OWN_FOLDER.swapcase().replace("\\", "/") + "/x.txt"):
        assert wp.check_write(path)[0] is False, path


@windows_only
def test_real_files_are_written_and_read(account):
    docs = account.docs
    out = account.fw.run(f"save to {docs}\\sub\\n.txt content: Zo\u00eb\nline 2")
    assert out.startswith("Saved") and (docs / "sub" / "n.txt").read_bytes() == "Zo\u00eb\nline 2".encode()
    assert account.fo.run(f"write file '{str(docs).upper()}/sub/two words.txt' content: one").startswith("Written to")
    assert account.fo.run("append to file '~/Documents/sub/two words.txt' content: two").startswith("Appended to")
    assert (docs / "sub" / "two words.txt").read_bytes() == b"onetwo"
    assert "onetwo" in account.fo.run(f"read file {docs}\\sub\\two words.txt")
    listed = account.fo.run("list files in ~/Documents/sub")
    assert str(docs / "sub" / "n.txt") in listed and "two words.txt" in listed
    status, _ = _answer(asyncio.run(upload.save_file(_Request(directory=str(docs), filename="p.py", content="a\nb"))))
    assert status == 200 and (docs / "p.py").read_bytes() == b"a\nb"
    assert codec_agents._file_write("path: notes/c.md\ncontent: hi").startswith("Written 2 chars")
    assert codec_agents._file_read("~/codec-workspace/notes/c.md") == codec_agents._file_read("notes\\c.md") == "hi"
    assert codec_agents._file_read(str(docs).swapcase() + "/p.py") == "a\nb"


@windows_only
def test_a_junction_in_documents_is_followed_before_the_check(account, junction, monkeypatch):
    own, elsewhere = account.docs / "codec", account.home.parent / "elsewhere"
    closed = (account.home / ".codec", own, elsewhere)
    for folder in (own, elsewhere):
        folder.mkdir()
    for folder in closed:
        (folder / "x.txt").write_text("private", encoding="utf-8")
    monkeypatch.setattr(wp, "OWN_FOLDER", str(own))
    state, mine, out = (junction(folder, account.docs / name) for folder, name in zip(closed, ("s", "o", "e")))
    deeper = junction(state, account.docs / "deeper")  # a junction to a junction
    for link in (state, mine, out, deeper):
        for path in (f"{link}\\x.txt", f"{link}\\new.txt", str(link).upper().replace("\\", "/") + "/X.TXT",
                     f"{link}\\sub\\..\\new.txt"):
            assert _let_through_by(account, path) == [], path
    for link in (state, deeper):
        assert account.fo.run(f"read file {link}\\x.txt").startswith("Blocked")
        assert account.fo.run(f"list files in {link}").startswith("Blocked")
        assert codec_agents._file_read(f"{link}\\x.txt").startswith("Error: Blocked")
    assert codec_agents._file_read(f"{out}\\x.txt") == "Error: cannot read files outside home directory."
    for folder in closed:
        assert [p.name for p in folder.iterdir()] == ["x.txt"] and (folder / "x.txt").read_text(encoding="utf-8") == "private"


@windows_only
def test_an_allowed_folder_that_is_a_junction_to_codecs_state(account, junction):
    junction(account.home / ".codec", account.home / "Projects")
    assert _let_through_by(account, "~/Projects/config.json") == []
    assert list((account.home / ".codec").iterdir()) == []


@windows_only
def test_other_names_of_the_same_file(account):
    import ctypes
    secret = account.docs / "a long name of a file.txt"
    secret.write_text("x", encoding="utf-8")
    buffer = ctypes.create_unicode_buffer(500)
    ctypes.windll.kernel32.GetShortPathNameW(str(secret), buffer, 500)
    short = os.path.basename(buffer.value)
    if "~" in short:  # a drive can be set to make none
        assert "short name" in wp.check_write(str(account.docs / short))[1]
    for path in (f"{secret}.", f"{secret}::$DATA", f"{secret}:hidden", "\\\\?\\" + str(secret),
                 "\\\\localhost\\" + str(secret).replace(":", "$", 1), str(secret)[2:],
                 f"{account.docs}.\\new.txt", f"{account.docs}::$INDEX_ALLOCATION\\new.txt"):
        assert _let_through_by(account, path) == [], path
    assert secret.read_text(encoding="utf-8") == "x" and os.listdir(account.docs) == [secret.name]
