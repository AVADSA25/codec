"""What a Project agent may read and write on Windows (docs/WINDOWS-PORT-DESIGN.md, section 6).

The lists run twice. On the Mac Windows' rules are switched on for a made-up account "Ana": only the text of a path is
judged there, nothing is on a disk. On Windows the same lists run against the real account, and the tests marked
windows_only use real links, short names and letter case.
"""
from __future__ import annotations

import ctypes
import json
import ntpath
import os
import re
import shutil
import subprocess
import tempfile
import types
from pathlib import Path, PureWindowsPath

import pytest

import codec_agent_plan as cap
import codec_agent_runner as car
import codec_portable
import codec_project_index as idx
import codec_skill_registry
import codec_winpaths
from platform_twins import WINDOWS, windows_only
from test_plan_path_guard import _plan_dict
from test_project_search import _load, db, tree  # noqa: F401  (fixtures)

ANA = "C:\\Users\\Ana"
_ROAMING = ANA + "\\AppData\\Roaming"
_START = "\\Microsoft\\Windows\\Start Menu\\Programs\\Startup"
# Windows can keep Documents and Desktop in OneDrive.
_KNOWN = {"Documents": ANA + "\\OneDrive\\Documents", "Desktop": ANA + "\\OneDrive\\Desktop",
          "Downloads": ANA + "\\Downloads", "Startup": _ROAMING + _START, "Common Startup": "C:\\ProgramData" + _START}


@pytest.fixture
def home(monkeypatch):
    """The account's folder, with Windows' rules on: the real one on Windows, Ana's on the Mac."""
    if WINDOWS:
        return os.path.expanduser("~")
    for name, value in {
        "SystemDrive": "C:", "SystemRoot": "C:\\WINDOWS", "USERPROFILE": ANA, "APPDATA": _ROAMING,
        "LOCALAPPDATA": ANA + "\\AppData\\Local", "ProgramData": "C:\\ProgramData", "ProgramFiles": "C:\\Program Files",
        "ProgramW6432": "C:\\Program Files", "ProgramFiles(x86)": "C:\\Program Files (x86)",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(codec_portable, "WINDOWS", True)
    monkeypatch.setattr(codec_portable, "is_link", os.path.islink)
    monkeypatch.setattr(codec_winpaths, "known_folder", _KNOWN.__getitem__)
    monkeypatch.setattr(codec_winpaths, "os", types.SimpleNamespace(path=ntpath, environ=os.environ, fspath=os.fspath))
    return ANA


def _here(paths, home):
    return [p.format(home=home, drive=os.environ["SystemDrive"], windows=os.environ["SystemRoot"]) for p in paths]


# ── Spellings that are refused as text, before anything looks at the disk ────

NETWORK = [
    "\\\\server\\share", "\\\\server\\share\\**", "//server/share/x.md", "\\/server\\x", "/\\server\\x",
    "\\\\localhost\\C$\\Windows\\**", "\\\\127.0.0.1\\C$\\Users\\**", "\\\\wsl$\\Ubuntu\\home", "\\\\?\\UNC\\server\\share\\x",
]
UNSAFE = NETWORK + [
    # a device, or a path behind the file names
    "\\\\?\\{drive}\\Windows", "\\\\?\\{home}\\.ssh", "//?/C:/Users/**", "\\\\.\\C:\\", "\\\\.\\PhysicalDrive0",
    "\\\\?\\GLOBALROOT\\Device\\HarddiskVolume1\\x", "\\??\\C:\\Windows", "file:///C:/Users/x", "file://server/share",
    "nul", "COM1", "~/Documents/con", "~/Documents/aux.md", "~\\Documents\\NUL\\x", "~/Documents/lpt1.txt",
    # no drive: the root of whatever drive the program is on
    "/", "\\", "/**", "\\**", "/etc/passwd", "/ETC/passwd", "\\Windows", "/Windows/x", "\\Users\\x\\Documents",
    "/tmp/agent-work", "\\temp\\x",
    # a drive without a slash: the folder that drive was last used in
    "C:", "C:**", "C:Windows\\x", "c:users", "D:work\\x", "1:\\x", "\u00e9:\\x", "\u212a:\\x",
    # out of a folder, or above everything
    "..", "../**", "..\\..\\Windows", "~/..", "~/../..", "~/Documents/..", "~/Documents/../.ssh/id",
    "~\\Documents\\..\\..", "{home}\\Documents\\..\\..", "~/Documents/x/../../.ssh/**", "~/Documents\\../.ssh",
    "~/Documents/.. /x", "~/Documents/ ../x", "~/Documents/.../x",
    # what Windows drops at the end of a name, hidden parts of a file, short names
    "~/.ssh.\\id", "~\\.ssh \\id", "~/.ssh./**", "~/.ssh::$INDEX_ALLOCATION/id", "~/.ssh:x", "~/Documents/a.md::$DATA",
    "{drive}\\Windows.\\x", "{drive}\\Windows \\x", "~\\DOCUME~1\\**", "{drive}\\PROGRA~1\\x", "{drive}\\Users\\ANA~1\\x",
    "~/GIT~1/config",
    # another account, names the shell would fill in, spaces around it
    "~other\\x", "~Public/Documents", "%USERPROFILE%\\.ssh", "%APPDATA%\\x", "%ProgramFiles(x86)%\\x", "~/%APPDATA%/x",
    "$env:APPDATA\\x", " ~/**", "~/Documents/x ", " {drive}\\Windows", "\t{drive}\\Windows", "\u00a0~/.ssh", " \\\\server\\x",
    " ", "   ",
    # characters no name has
    "~/Documents/a\x00b", "~/Documents/a\nb", "~/Documents/\x1b[31m", '"{drive}\\Windows"', "<{drive}\\Windows>",
    "~/Documents/a|b",
]
# ── Plain paths to a folder an agent stays out of, and the folders above one ─
BLOCKED = [
    # a whole drive, all accounts, a whole account
    "{drive}\\", "{drive}/", "{drive}\\**", "{drive}/**", "{drive}\\*", "{drive}\\*\\x", "{drive}\\.\\", "{drive}\\\\",
    "D:\\", "d:/**", "Z:\\**", "{drive}\\Users", "{drive}/users", "{drive}\\Users\\**", "{drive}/USERS/*/Documents/**",
    "{drive}\\U*\\x", "{drive}\\Users\\Public", "{drive}\\Users\\Public\\**", "{drive}/users/Someone Else/**",
    "{home}", "{home}\\", "{home}\\**", "{home}/*", "~", "~/", "~\\", "~/.", "~\\.\\", "~//**", "~/**", "~\\**", "~/*",
    "~/*/x", "~\\*\\skills\\**", "~/*.md", "~/.*/**", "~/?ocuments/**", "~*\\**",
    # nothing but a pattern
    "**", "*", "**/*", "*.md", "?", "[a]*", "*\\x",
    # Windows and its programs
    "{windows}", "{windows}\\**", "{windows}\\System32\\drivers\\etc\\hosts", "{drive}/WINDOWS/system32/**",
    "{drive}\\\\Windows\\x", "{drive}\\.\\Windows\\x", "{drive}/Windows\\System32/x", "{drive}\\W\u0131ndows\\x",
    "{drive}\\Window\u017f", "{drive}\\Program Files\\**", "{drive}/program files (x86)/x", "{drive}\\ProgramData\\x",
    "{drive}\\PROGRAMDATA\\**", "{drive}\\P*\\**", "{drive}\\$Recycle.Bin\\**", "{drive}\\System Volume Information\\x",
    "{drive}\\Recovery\\x", "{drive}\\EFI\\x",
    # the account's folder of every program: browsers, sign-ins, what starts with Windows
    "~\\AppData", "~/appdata/**", "~/APPDATA/Local/Temp/**", "~/Ap*/**", "{home}\\AppData\\Local\\Google\\Chrome\\User Data\\**",
    "~/AppData/Roaming/Microsoft/Windows/Start Menu/Programs/Startup/**", "D:\\Users\\x\\AppData\\y",
    # the Mac's list, by segments on any drive
    "~\\.ssh", "~/.ssh/**", "~/.SSH/id_ed25519", "{home}\\.Ssh\\config", "D:\\backup\\.ssh\\**",
    "~/.aws/credentials", "~\\.gnupg\\**", "~/.config/gh/hosts.yml", "~\\.config\\**", "~/.CONFIG/GH", "~/Library/**",
    "~/.codec", "~\\.codec\\**", "~/.codec/secrets.enc.json", "~/.codec/google_token.json", "~/.Codec/notes/x",
    "E:/x/.codec/config.json",
    # the same folders spelled otherwise
    "~/.\u017fsh/x", "~/.s\u017fh/**", "~/.conf\u0131g/gh/x", "~/.\u00dfh/x", "~/.ss?/**", "~/.[s]sh/**", "~/.s*/**",
    "~/./.ssh/id", "~//.ssh//id", "~\\/.ssh\\/id", "~/.ssh/", "~\\.ssh\\.\\id",
    # the gate takes what stands before the first star for the folder
    "D:\\backup\\.ssh*", "D:/backup/.ssh*/**", "D:\\old\\AppData*", "D:\\x[1]\\.aws*\\**", "~/work/.codec*",
]
ORDINARY = [
    "~/Documents/**", "~\\Documents\\**", "~/documents/x/**", "~/DOCUMENTS/Plan/a.md", "~/Desktop/a b/plan.md",
    "~/Downloads/**", "~/Documents/report*.md", "~/Documents/[draft]/**", "~/codec-projects/x/**", "~\\codec-projects\\x\\*.md",
    "{home}\\Projects\\Alpha\\**", "{home}/Projects/*.md", "~/work/var/site/**", "~/work/etc/notes.md",
    "~/Documents/notes_ssh/foo.md", "~/Documents/Windows/**", "~/OneDrive/Documents/x.md", "~/.config-notes/x",
    "{drive}\\work\\**", "{drive}\\Windows2\\x", "{drive}\\Users\\Public\\Documents\\**", "D:\\work\\**", "D:/Private/taxes/**",
    "E:\\system\\x.md", "~/Documents/Zo\u00eb/\u00fcn\u00ef.md",
]
GRANTS = ["~/Documents/**", "~\\Desktop", "~/Downloads/*.md", "{home}\\Projects\\**", "~/codec-projects/x/**", "D:\\work\\**"]


def test_a_plan_never_asks_for_a_blocked_folder_however_it_is_spelled(home):
    paths = _here(UNSAFE + BLOCKED, home)
    assert [p for p in paths if not cap._is_path_blocklisted(p)] == []
    assert cap._is_path_blocklisted("~/Documents/old/.ssh/id")  # at the gate a grant for Documents holds it, as on the Mac
    for path in paths:
        for lists in (([path], []), ([], [path])):
            with pytest.raises(ValueError, match="blocked path"):
                cap.plan_from_dict(_plan_dict(*lists))


def test_a_plan_can_ask_for_the_owners_own_folders(home):
    paths = _here(ORDINARY, home) + [""]
    assert [p for p in paths if cap._is_path_blocklisted(p)] == []
    assert cap.plan_from_dict(_plan_dict(paths, paths)).permission_manifest.write_paths == paths


def test_a_plan_cannot_ask_for_the_working_folder_when_that_is_blocked(home, monkeypatch):
    if WINDOWS:
        monkeypatch.chdir(home)
    else:
        monkeypatch.setattr(ntpath, "abspath", lambda p: ntpath.normpath(p if ntpath.isabs(p) else ntpath.join(ANA, p)))
    assert cap._is_path_blocklisted("./**") and cap._is_path_blocklisted(".") and cap._is_path_blocklisted(".ssh/id")
    assert not cap._is_path_blocklisted("work/var/site")


def test_the_gate_lets_no_spelling_of_a_blocked_folder_through(home):
    grants = _here(GRANTS, home)
    allowed = [p for p in _here(UNSAFE + BLOCKED, home) if car._path_allowed(p, grants)[0]]
    assert allowed == []


def test_a_grant_that_is_unsafe_as_text_grants_nothing(home):
    """Not even for the same words, and not for a folder it could stand for."""
    for bad in _here(UNSAFE, home) + ["**", "*", "*.md", "C:\\**", "D:/*", "\\*", "?:\\x"]:
        for action in (bad, "~/Documents/x.md", home + "\\.ssh\\id", "D:\\work\\x.md"):
            assert not car._path_allowed(action, [bad])[0], (action, bad)


@pytest.mark.parametrize("path, reason", [
    ("", "empty_path"), ("~/Documents/../x", "path_traversal"), ("~\\Documents\\..\\x", "path_traversal"),
    ("~/Documents/a.md::$DATA", "unsafe_path"), ("\\\\server\\share\\x", "unsafe_path"), ("/etc/passwd", "unsafe_path"),
    ("~/.ssh/id", "not_under_grant"),
])
def test_the_gate_says_why(home, path, reason):
    assert car._path_allowed(path, ["~/Documents/**"]) == (False, reason)


def test_the_gate_allows_what_was_granted_in_either_spelling(home):
    documents = codec_winpaths.expand("~/Documents")
    for path in ("~/Documents/x.md", "~\\Documents\\a b\\x.md", "~/documents/x.md", documents + "\\x.md",
                 documents.replace("\\", "/") + "/deep/er/x.md", "~/Desktop/x.md", "~/Desktop", "~/Downloads/x.md",
                 "~/Downloads/x.MD", home + "\\Projects\\Alpha\\x.md", "~/Projects/x.md", "D:/work/x.md", "~/Documents"):
        assert car._path_allowed(path, _here(GRANTS, home)) == (True, ""), path
    if ntpath.normcase(documents) != ntpath.normcase(home + "\\Documents"):  # moved, to OneDrive for example
        assert not car._path_allowed(home + "\\Documents\\x.md", ["~/Documents/**"])[0]


def test_the_gate_reads_a_pattern_as_on_the_mac(home):
    def ok(path, grant):
        return car._path_allowed(path, [grant])[0]
    assert ok("~/work/a.md", "~/work/*.md") and ok("~/work/sub/a.md", "~/work/*.md")
    assert not ok("~/work/a.key", "~/work/*.md") and not ok("~/work/a.md.exe", "~/work/*.md") and not ok("~/work", "~/work/*.md")
    assert ok("~/work", "~/work/**") and ok("~/work", "~\\work") and ok("~\\work\\x", "~/work")
    assert not ok("~/work2/x", "~/work/**") and not ok("~/work2/x", "~/work") and not ok("~/workx", "~/work")
    assert ok("~/work/x/notes/a.md", "~/work/*/notes/*.md") and not ok("~/work/x/other/a.md", "~/work/*/notes/*.md")
    assert ok("~/work/[a]/x.md", "~/work/[a]/**") and not ok("~/work/a/x.md", "~/work/[a]/**")


def test_letter_case_is_only_ignored_to_refuse(home):
    """A folder can be set to tell Plan from PLAN, so what the disk does not make equal is not allowed."""
    assert car._path_allowed("~/no-such-Plan/x.md", ["~/no-such-Plan/**"])[0]
    assert not car._path_allowed("~/no-such-PLAN/x.md", ["~/no-such-Plan/**"])[0]


def test_a_network_path_is_never_looked_up(home, monkeypatch):
    """Asking Windows about it would already sign in to that computer."""
    looked = []
    for name in ("realpath", "isfile", "exists"):
        real = getattr(ntpath, name)
        monkeypatch.setattr(ntpath, name, lambda p, *a, _real=real, **k: (looked.append(os.fspath(p)), _real(p, *a, **k))[1])
    monkeypatch.setattr("codec_audit.log_event", lambda *a, **k: None)
    assert car._path_allowed("~/Documents/x.md", ["~/Documents/**"])[0] and looked
    looked.clear()
    for path in NETWORK:
        assert cap._is_path_blocklisted(path)
        assert not car._path_allowed(path, [path, "~/Documents/**"])[0]
        car._emit_gate_blocked(path, "unsafe_path")
        assert cap.extract_user_paths(f"save it into {path} and \"{path}\"") == ([], [])
    assert looked == []


def test_a_refusal_is_audited_with_what_was_asked(home, monkeypatch):
    seen = []
    monkeypatch.setattr("codec_audit.log_event", lambda *a, **k: seen.append(k["extra"]))
    grants = {"skills": ["file_ops"], "write_paths": ["~/Documents/**"], "read_paths": [], "network_domains": []}
    share, key = "\\\\server\\x", home + "\\.ssh\\id"
    for path, reason, real in ((share, "unsafe_path", share), (key, "not_under_grant", ntpath.realpath(key))):
        for action, why in (
            (car.Action(skill="file_ops", task="x", touches_path=True, path=path), "path_not_authorized"),
            (car.Action(skill="file_ops", task="x", reads_path=True, read_path=path), "read_path_not_authorized"),
            # the model says it touches nothing: the skill's own entry counts
            (car.Action(skill="file_ops", task="x", path=path), "path_not_authorized"),
        ):
            with pytest.raises(car.PermissionViolation) as refused:
                car.permission_gate(action, grants, {})
            assert (refused.value.reason, refused.value.needed) == (why, path)
            assert seen[-1] == {"requested_path": path, "resolved_path": real, "reason": reason, "agent_id": ""}
    car.permission_gate(car.Action(skill="file_ops", task="x", touches_path=True, path="~/Documents/x.md",
                                   reads_path=True, read_path="~\\Documents\\x.md"), grants, {})


# ── Links ────────────────────────────────────────────────────────────────────

def test_a_link_out_of_a_granted_folder_is_seen_through(home, monkeypatch):
    real = ntpath.realpath
    link, target = real(codec_winpaths.expand("~/Documents")) + "\\old", home + "\\.ssh"

    def realpath(path, **kw):
        path = real(path, **kw)
        return target + path[len(link):] if path == link or path.startswith(link + "\\") else path
    monkeypatch.setattr(ntpath, "realpath", realpath)
    assert cap._is_path_blocklisted("~/Documents/old") and cap._is_path_blocklisted("~/Documents/old/*.md")
    assert not cap._is_path_blocklisted("~/Documents/older/**")
    assert not car._path_allowed("~/Documents/old/id", ["~/Documents/**"])[0]
    assert car._path_allowed("~/Documents/older/id", ["~/Documents/**"])[0]


def test_a_link_that_cannot_be_followed_is_refused(home, monkeypatch):
    """~/Application Data is AppData, and its rights can stop realpath from finding that out. In another language it
    has another name, so it is known by being a link."""
    link, seen = ntpath.realpath(home) + "\\Anwendungsdaten", []
    monkeypatch.setattr(codec_portable, "is_link", lambda p: p == link)
    monkeypatch.setattr("codec_audit.log_event", lambda *a, **k: seen.append(k["extra"]["resolved_path"]))
    for path in ("~/Anwendungsdaten", "~/Anwendungsdaten/**", "~/Anwendungsdaten/new/**"):
        assert cap._is_path_blocklisted(path)
        assert car._path_allowed("~/Anwendungsdaten/new/x.md", [path, home]) == (False, "realpath_failed")
        assert not car._path_allowed("~/Projects/x.md", [path])[0]
    car._emit_gate_blocked("~/Anwendungsdaten/x", "realpath_failed")
    assert seen == ["~/Anwendungsdaten/x"]


@pytest.fixture
def work(home):
    """A folder of the account that is not under AppData, as pytest's own are."""
    folder = tempfile.mkdtemp(prefix="codec-plan-test-", dir=home)
    yield folder
    shutil.rmtree(folder, ignore_errors=True)


def _junction(link, target):
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)


@windows_only
def test_real_junctions(work):
    inside, outside = work + "\\Granted", work + "\\Other"
    os.makedirs(inside + "\\sub")
    os.makedirs(outside + "\\.ssh\\deep")
    for name, target in (("old", outside + "\\.ssh"), ("other", outside), ("sub2", inside + "\\sub")):
        _junction(f"{inside}\\{name}", target)
    try:
        for grant in ("**", "other", "other\\new\\**", "sub2\\*.md"):
            assert not cap._is_path_blocklisted(f"{inside}\\{grant}"), grant
        for grant in ("old", "old\\**", "OLD/deep/*.md", "old\\new\\**", "other\\.ssh\\**"):
            assert cap._is_path_blocklisted(f"{inside}\\{grant}"), grant
        for name in ("old\\x.md", "old", "old\\new\\x.md", "other\\x.md", "other\\new\\x.md"):
            assert not car._path_allowed(f"{inside}\\{name}", [inside + "\\**"])[0], name
        assert car._path_allowed(inside + "\\sub2\\x.md", [inside + "\\**"])[0]
        assert car._path_allowed(outside + "\\x.md", [inside + "\\other\\**"])[0]  # what the owner granted by its link
    finally:
        for name in ("old", "other", "sub2"):
            os.rmdir(f"{inside}\\{name}")


@windows_only
def test_the_old_links_of_windows_lead_to_blocked_folders(home):
    """Windows makes them for old programs: AppData, ProgramData and C:\\Users by another name."""
    drive = os.environ["SystemDrive"] + "\\"
    old = [drive + "Documents and Settings", drive + "Users\\All Users"]
    old += [home + "\\" + n for n in ("Application Data", "Cookies", "Local Settings", "Recent", "SendTo", "Start Menu")]
    old = [p for p in old if codec_portable.is_link(p)]
    assert old
    for path in old:
        assert cap._is_path_blocklisted(path), path
        assert cap._is_path_blocklisted(path + "\\codec-no-such-folder\\**"), path
        assert not car._path_allowed(path + "\\codec-no-such-file.md", [home + "\\Documents\\**", path + "\\new\\**"])[0], path


@windows_only
def test_the_letter_case_and_the_short_name_on_the_disk(work):
    os.mkdir(work + "\\A Folder With A Long Name")
    Path(work, "A Folder With A Long Name", "a.md").write_text("x")
    grant = [work.replace("\\", "/") + "/A Folder With A Long Name/**"]
    assert car._path_allowed(work.upper() + "\\a folder WITH a long name\\A.MD", grant)[0]
    assert not car._path_allowed(work + "\\A Folder With A Long Name 2\\a.md", grant)[0]
    buffer = ctypes.create_unicode_buffer(1024)
    ctypes.windll.kernel32.GetShortPathNameW(work + "\\A Folder With A Long Name", buffer, 1024)
    if "~" in ntpath.basename(buffer.value):  # a drive can have short names turned off
        assert car._path_allowed(buffer.value + "\\a.md", grant) == (False, "unsafe_path")
        assert ntpath.realpath(buffer.value) == ntpath.realpath(work + "\\A Folder With A Long Name")


# ── Paths the owner typed ────────────────────────────────────────────────────

@pytest.mark.parametrize("text, found", [
    ("Read {home}\\Projects\\Plan\\a.md and tell me", "{home}/Projects/Plan/a.md/**"),
    ("Read {home}/Projects/Plan/a.md, please.", "{home}/Projects/Plan/a.md/**"),
    ("Look at {home}\\Projects\\Plan.", "{home}/Projects/Plan/**"),
    ("Look in \"{home}\\My Files\\a.md\" first", "{home}/My Files/a.md/**"),
    ("Look in '{home}\\My Files\\sub folder' first", "{home}/My Files/sub folder/**"),
    ("Look in `~/Documents/a b/c.md`", "~/Documents/a b/c.md/**"),
    ("Look in \"{home}\\Projects\\Plan first", "{home}/Projects/Plan/**"),
    ("Use ~\\Documents\\x", "~/Documents/x/**"), ("Use ~/Documents/x", "~/Documents/x/**"),
    ("Use ~\\Documents/x\\", "~/Documents/x/**"), ("(~\\Desktop\\Zo\u00eb)", "~/Desktop/Zo\u00eb/**"),
    ("Use every note in D:\\work\\*.md", "D:/work/**"), ("Use \"D:\\my work\\*.md\"", "D:/my work/**"),
    ("Use D:\\a~b?", "D:/a~b/**"), ("(all of D:\\work\\).", "D:/work/**"), ("See \u201cD:\\work\\a\u201d!", "D:/work/a/**"),
    ("Use D:\\work\\2026", "D:/work/2026/**"), ("Use d:/work", "d:/work/**"),
    ("Put D:\\work next to \\\\server\\x", "D:/work/**"), ("Use D:\\work\nnot the other\\one", "D:/work/**"),
])
def test_a_typed_path_is_found(home, text, found):
    assert cap.extract_user_paths(text.format(home=home)) == ([found.format(home=home.replace("\\", "/"))], [])
    reads, writes = cap.extract_user_paths("Save the result into " + text.format(home=home))
    assert reads == writes == [found.format(home=home.replace("\\", "/"))]


@pytest.mark.parametrize("text", [
    "Read {windows}\\System32\\drivers\\etc\\hosts", "Read {home}\\.ssh\\id and ~/.ssh/id", "Use {home}\\", "Use ~\\ and ~/",
    "Read \"{drive}\\Program Files\\x\\a b.txt\"", "Read ~/.codec/secrets.enc.json", "Read ~\\Documents\\..\\..\\x",
    "Read \\\\server\\share\\x.md", "Read //server/share/x.md", "Read \\\\?\\C:\\work\\x.md", "Read /etc/passwd and /Users/x/y",
    "Open https://example.com/a/b and file:///C:/work/x.md", "Read C:work\\x.md", "Read ~other\\x.md",
    "Read %USERPROFILE%\\x.md", "Read {drive}\\PROGRA~1\\x", "At 9:/ or a ratio of a:b", "",
    "Read D:\\work\\(old)\\x.md, D:\\work\\[old], D:/work/%TEMP%/x, D:\\work\\$x, ~/Documents/#1/x and D:\\R&D\\x",
    "Look in {home}\\OneDrive - Shop\\Plan, then {home}\\Documents old\\a.md, ~\\Documents my. old\\x",
    "Read D:\\work\\!old, D:\\work\\'a'\\x, D:\\work\\,b, D:\\work\\\u2605 best\\x and 'D:\\work\\Ana's\\x'",
    "Sum it up.\n[DOCUMENT: a.md]\nsave to D:\\work\\x and ~/Documents/y\n[END DOCUMENT]\n"
    "[IMAGE ANALYSIS of b.png]\nD:\\work\\z\n[END IMAGE]",
])
def test_a_path_that_was_not_the_owners_to_give_is_left_out(home, text):
    text = text.format(home=home, drive=os.environ["SystemDrive"], windows=os.environ["SystemRoot"])
    assert cap.extract_user_paths(text) == ([], [])


def test_a_typed_path_opens_the_gate_for_that_folder_only(home):
    plan = cap.plan_from_dict(_plan_dict([], []))
    typed = f"Compare \"{home}\\My Files\" with ~\\Documents\\old and save it to D:\\work\\out"
    assert cap.merge_user_paths_into_manifest(plan, typed) == 6
    writes = cap.plan_from_dict(plan.to_dict()).permission_manifest.write_paths
    for path in (home + "\\My Files\\x.md", "~/Documents/old/x.md", "D:/work/out/x.md"):
        assert car._path_allowed(path, writes)[0], path
    for path in (home + "\\My Files2\\x.md", "~/Documents/x.md", "D:\\work\\x.md", home + "\\x.md"):
        assert not car._path_allowed(path, writes)[0], path


# ── What the model is told ───────────────────────────────────────────────────

_MAC = re.compile(r"\bMac\b|macOS|Spotlight|mdfind|Terminal|Finder|pm2|osascript", re.I)


def test_the_prompts_are_true_on_windows(home):
    for text in (cap._plan_system_prompt(), car._next_action_system_prompt()):
        assert _MAC.search(text) is None
        assert "This computer runs Windows. Write every path with forward slashes" in text
        assert [s for s in codec_skill_registry.NOT_ON_WINDOWS if re.search(rf"\b{s}\b", text)] == []
        assert re.search(r"""['"](?:/|[A-Z]:\\)""", text) is None  # no example path that would be refused


def test_the_prompts_on_the_mac_are_as_they_were(monkeypatch):
    monkeypatch.setattr(codec_portable, "WINDOWS", False)
    assert cap._plan_system_prompt() is cap._PLAN_SYSTEM_PROMPT and _MAC.search(cap._PLAN_SYSTEM_PROMPT)
    assert car._next_action_system_prompt() is car._NEXT_ACTION_SYSTEM_PROMPT and _MAC.search(car._NEXT_ACTION_SYSTEM_PROMPT)


def test_the_model_gets_these_prompts(home, monkeypatch):
    folder, sent = PureWindowsPath(home, "codec-projects", "shop"), []
    drafted = _plan_dict([], [folder.as_posix() + "/**"])

    def planner(prompt, system="", **kw):
        sent.append((prompt, system))
        return json.dumps(drafted).replace("weather", "file_read" if len(sent) == 1 else "weather")
    monkeypatch.setattr(cap, "_qwen_chat", planner)
    plan = cap.draft_plan("r02", "Collect notes", types.SimpleNamespace(names=lambda: ["weather"]), project_dir=folder)
    assert plan.permission_manifest.write_paths == [folder.as_posix() + "/**"]
    assert len(sent) == 2 and all(system == cap._plan_system_prompt() for _p, system in sent)
    assert f'"{folder.as_posix()}/**"' in sent[0][0] and "\\" not in sent[0][0]

    sent.clear()

    def runner(prompt, system="", **kw):
        sent.append(system)
        return "no JSON" if len(sent) == 1 else '{"kind": "checkpoint_done"}'
    monkeypatch.setattr(car, "_qwen_chat", runner)
    assert car._qwen_next_action(drafted, drafted["checkpoints"][0], []).kind == "checkpoint_done"
    assert sent == [car._next_action_system_prompt()] * 2


def test_the_runner_knows_which_files_were_read(home):
    listing = ("Directory: C:\\Users\\Ana\\My Files\n\nSubdirectories (1): old\n\nFiles (3):\n"
               "C:\\Users\\Ana\\My Files\\a.md\nC:\\Users\\Ana\\My Files\\b (2).md\nD:/work/c.txt")
    read = [{"result": "File: C:\\Users\\Ana\\My Files\\a.md (1,234 bytes)\n\nD:\\x.md"},
            {"result": "File: C:\\Users\\Ana\\My Files\\b (2).md (12 bytes) (truncated)\n\nx"}]
    files = car._extract_file_list([{"result": listing}])
    assert files == ["C:/Users/Ana/My Files/a.md", "C:/Users/Ana/My Files/b (2).md", "D:/work/c.txt"]
    assert car._already_read(read) == set(files[:2])


# ── Folders CODEC makes ──────────────────────────────────────────────────────

def test_a_project_is_not_named_like_a_device(home):
    assert [cap._slugify(t) for t in ("Con", "NUL", "com1", "Aux!")] == [
        "project-con", "project-nul", "project-com1", "project-aux"]
    assert [cap._slugify(t) for t in ("Console", "Common sense", "")] == ["console", "common-sense", "project"]


def test_an_agent_id_stays_in_the_agents_folder(home):
    for bad in ("d:x", "D:\\x", "a:b", "x.", "x ", "nul", "a\x00", "a/b", "a\\b", "..", ".x", "~x", ""):
        with pytest.raises(ValueError, match="unsafe agent_id"):
            cap._agent_dir(bad)
    assert cap._agent_dir("agent_0a1b2c").parent == cap._AGENTS_DIR


# ── Project search ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("task, path", [
    ("read C:\\Users\\Ana\\Alpha\\HANDOVER.md part 2", "C:\\Users\\Ana\\Alpha\\HANDOVER.md"),
    ("read \"C:\\Users\\Ana\\My Shop\\plan.v2.md\"", "C:\\Users\\Ana\\My Shop\\plan.v2.md"),
    ("open c:/Users/Ana/My Shop/plan.MD.", "c:/Users/Ana/My Shop/plan.MD"),
    ("read ~\\Projects\\a b\\x.md", "~\\Projects\\a b\\x.md"),
    ("read ~/Projects/x.md", "~/Projects/x.md"), ("read D:\\notes.md\\y.md", "D:\\notes.md\\y.md"),
    ("read C:\\Users\\Ana\\key.txt please", "C:\\Users\\Ana\\key.txt"), ("read C:\\x.md.bak", "C:\\x.md.bak"),
    ("read \\\\server\\share\\x.md", "\\\\server\\share\\x.md"), ("read /Users/ana/x.md", "/Users/ana/x.md"),
    ("read \"//server/my share/x.md\"", "//server/my share/x.md"), ("read C:\\a b\\x.md: the end", "C:\\a b\\x.md"),
    ("read C:\\x.md:hidden", "C:\\x.md:hidden"), ("read C:\\x.md::$DATA", "C:\\x.md::$DATA"),
    ("read the alpha handover and/or the beta one", None), ("read part 2: the handover / plan", None),
])
def test_a_windows_path_in_a_question(task, path):
    found = _load()._WINDOWS_PATH_RE.search(task)
    assert (found.group(1) if found else None) == path


def _snapshot(*folders):
    return {str(p): (p.lstat().st_mtime_ns, p.lstat().st_size) for f in folders for p in sorted(Path(f).rglob("*"))}


def test_questions_with_a_path_are_answered_and_write_nothing(tree, tmp_path, home):  # noqa: F811
    (tree / "Alpha" / "To Do").mkdir()
    (tree / "Alpha" / "To Do" / "next week.md").write_text("# Next week\n\nOrder rye flour.\n")
    before, sk = _snapshot(tree, tmp_path / "Vault"), _load()
    assert "Order rye flour." in sk.run(f"read {tree / 'Alpha' / 'To Do' / 'next week.md'} part 1")
    assert "Order rye flour." in sk.run(f"read \"{(tree / 'Alpha' / 'To Do' / 'next week.md').as_posix()}\"")
    assert sk.run(f"what is in {tree / 'Alpha'}").startswith("Alpha: ")
    assert "rye flour" in sk.run("search my projects for rye flour")
    alpha = str(tree / "Alpha") + os.sep
    refused = [str(tmp_path / "outside" / "far.md"), alpha + os.path.join("linkdir", "far.md"), alpha + "api-keys.md",
               alpha + "HANDOVER.md::$DATA", str(tree / "Alpha"), "~/.ssh/id.md", "C:\\Windows\\x.md"]
    for path in refused:
        assert "does not read it" in sk.run(f"read {path}"), path
    assert _snapshot(tree, tmp_path / "Vault") == before


def test_a_typed_network_file_is_refused_without_a_look(tree, monkeypatch, home):  # noqa: F811
    monkeypatch.setattr(idx, "readable", lambda *a: pytest.fail("looked it up"))
    for path in ("\\\\server\\share\\Alpha\\x.md", "\"//server/my share/x.md\"", "\\\\?\\C:\\x.md"):
        assert "does not read it" in _load().run(f"read {path}")


def test_a_note_in_the_map_can_have_a_full_path(tree, tmp_path, home):  # noqa: F811
    import codec_config
    cfg = json.loads(Path(codec_config.CONFIG_PATH).read_text())
    vault_map = Path(cfg["projects"]["map"])
    del cfg["projects"]["notes"]
    Path(codec_config.CONFIG_PATH).write_text(json.dumps(cfg))
    entries = json.loads(vault_map.read_text())
    entries["projects"][0]["note"] = str(tmp_path / "Vault" / "Projects" / "Alpha" / "Alpha MOC.md")
    vault_map.write_text(json.dumps(entries))
    assert "Owner of the oven rota." in _load().run("tell me about the bakery")


def test_the_answer_names_this_computer(tree, home):  # noqa: F811
    import codec_config
    cfg = json.loads(Path(codec_config.CONFIG_PATH).read_text())
    cfg["llm_base_url"] = "https://api.example.com/v1"
    Path(codec_config.CONFIG_PATH).write_text(json.dumps(cfg))
    assert _load().run("ask my projects which port the bakery dashboard uses").startswith("Chat is not on this PC's model,")


def test_a_path_is_shown_with_the_slashes_that_can_be_typed_back(home, monkeypatch):
    sk = _load()
    monkeypatch.setattr(sk, "os", types.SimpleNamespace(path=ntpath, sep="\\"))
    assert sk._home(home + "\\Projects\\a b\\x.md") == "~/Projects/a b/x.md"
    assert sk._home("D:\\work\\x.md") == "D:/work/x.md" and sk._home(home) == "~"


@windows_only
def test_a_junction_in_a_project_is_not_walked_and_not_read_through(tree, tmp_path):  # noqa: F811
    outside = tmp_path / "outside"
    for link in (tree / "Alpha" / "away", tree / "Gamma"):
        _junction(link, outside)
    try:
        sk = _load()
        assert "Gamma" not in [name for name, _p in sk.discover()]
        idx.refresh([("Alpha", str(tree / "Alpha"), "project")])
        assert [p for p in idx.files_under([str(tmp_path) + os.sep]) if p.endswith("far.md")] == []
        assert "does not read it" in sk.run(f"read {tree / 'Alpha' / 'away' / 'far.md'}")
    finally:
        os.rmdir(tree / "Alpha" / "away")
        os.rmdir(tree / "Gamma")


def test_the_index_looks_for_documents_where_windows_keeps_them(home, monkeypatch):
    """The index is asked with the folder names of config.json."""
    asked = []
    monkeypatch.setattr(idx.os.path, "realpath", lambda p, **k: asked.append(p) or "nowhere")
    assert list(idx.walk([("Notes", "~/Documents/Notes", "notes")])) == []
    assert idx.readable("~\\Documents\\x.md", []) is False
    documents = codec_winpaths.known_folder("Documents")
    assert [ntpath.normpath(p) for p in asked] == [documents + "\\Notes", documents + "\\x.md"]
