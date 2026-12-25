"""codec_winpaths: a path text that can name another file is refused, and the folders CODEC stays out of on
Windows are found however they are spelled. Text only, so the Mac runs these too."""
import os
import subprocess
import sys

import pytest

import codec_winpaths as w

WINDOWS = sys.platform == "win32"

HOME = "C:\\Users\\Ana"
ENV = {
    "SystemDrive": "C:", "SystemRoot": "C:\\WINDOWS", "USERPROFILE": HOME,
    "ProgramFiles": "C:\\Program Files", "ProgramFiles(x86)": "C:\\Program Files (x86)",
    "ProgramData": "C:\\ProgramData", "APPDATA": HOME + "\\AppData\\Roaming", "LOCALAPPDATA": HOME + "\\AppData\\Local",
}


@pytest.mark.parametrize("path", [
    "C:\\Users\\Ana\\Documents\\plan.md", "c:/Users/Ana/Documents/plan.md", "~/Documents/plan.md", "~\\Desktop\\a b.txt",
    "notes/2026/plan v1.2.md", "..\\up\\one.txt", "./here.txt", "Zoë/ünï.txt", "console.log", "com10.txt", "nullable.py",
    "a~b.txt", "~", "[draft] plan (2).md", ".gitignore", "C:\\",
])
def test_a_plain_path_is_accepted(path):
    assert w.problem(path) == ""


@pytest.mark.parametrize("path", [
    "", "   ", "a\x00b.txt", "a\nb.txt", "\x1b[31m.txt",
    # another computer, or a device behind the file names
    "\\\\server\\share\\x.txt", "//server/share/x.txt", "\\/server\\share", "\\\\?\\C:\\Users\\Ana\\.ssh\\id",
    "\\\\.\\PhysicalDrive0", "\\\\?\\UNC\\server\\share\\x", "\\\\localhost\\C$\\Windows\\x.txt",
    # relative to wherever that drive was last used
    "C:plan.md", "C:", "1:\\x", "é:\\x",
    # a hidden part of a file
    "plan.md:hidden", "index.html::$DATA", "C:\\Users\\Ana\\plan.md:zone.identifier", "folder::$INDEX_ALLOCATION\\x",
    "a<b.txt", "a>b", "a|b", 'a"b', "a?b", "a*b",
    # Windows drops these at the end, so the name means another file
    "secret.env.", "secret.env ", "C:\\Users\\Ana\\.ssh.\\id", "docs \\x.txt", "...", "a/.. /b",
    "nul", "NUL.txt", "x\\con", "docs/aux.md", "COM1", "lpt9.log", "com¹", "CONIN$", "con .txt", "prn.tar.gz",
    # short names
    "GIT~1\\config", "PROGRA~1", "C:\\Users\\Ana\\SECRET~1.ENV", "creden~1.jso", "A~12.TX",
])
def test_a_path_that_can_mean_another_file_is_refused(path):
    assert w.problem(path)


def test_a_permission_pattern_keeps_its_wildcards():
    assert w.problem("~/Documents/**", glob=True) == ""
    assert w.problem("C:\\Users\\Ana\\Projects\\*.md", glob=True) == ""
    assert w.problem("~/Documents/**")
    assert w.problem("C:**", glob=True) and w.problem("~/a:b/**", glob=True) and w.problem("\\\\s\\x\\**", glob=True)


@pytest.mark.parametrize("path, root", [
    ("C:\\Windows\\System32\\x.dll", "C:\\WINDOWS"), ("c:/windows/x", "C:\\Windows"), ("C:\\Windows", "c:\\windows\\"),
    ("\\\\?\\C:\\Windows\\x", "C:\\Windows"), ("C:\\Users\\..\\Windows\\x", "C:\\Windows"), ("D:\\x", "D:\\"),
    ("C:\\Users\\Zoe\u0308\\x", "C:\\Users\\Zo\u00eb"),
])
def test_inside_however_it_is_spelled(path, root):
    assert w.under(path, root)


@pytest.mark.parametrize("path, root", [
    ("C:\\Windows2\\x", "C:\\Windows"), ("D:\\Windows\\x", "C:\\Windows"), ("C:\\Windows\\..\\Users", "C:\\Windows"),
    ("C:\\", "C:\\Windows"),
])
def test_next_to_a_folder_is_not_inside_it(path, root):
    assert not w.under(path, root)


@pytest.mark.parametrize("path", [
    "C:\\Windows\\System32\\drivers\\etc\\hosts", "C:\\Program Files\\Git\\bin\\x", "C:\\Program Files (x86)\\x",
    "C:\\ProgramData\\Microsoft\\Windows\\Start Menu\\Programs\\StartUp\\x.txt",
    HOME + "\\AppData\\Roaming\\Microsoft\\Windows\\Start Menu\\Programs\\Startup\\x.txt",
    HOME + "\\AppData\\Local\\Google\\Chrome\\User Data\\Default\\Login Data",
    HOME + "\\AppData\\Roaming\\Mozilla\\Firefox\\Profiles\\x\\logins.json",
    HOME + "\\AppData\\Roaming\\Microsoft\\Credentials\\x", HOME + "\\AppData\\LocalLow\\x",
    "C:\\$Recycle.Bin\\x", "C:\\System Volume Information\\x",
])
def test_the_folders_codec_stays_out_of(path):
    assert any(w.under(path, root) for root in w.blocked_roots(ENV))


def test_the_users_own_folders_are_not_blocked():
    for path in (HOME + "\\Documents\\x.md", HOME + "\\Desktop\\x.md", HOME + "\\Projects\\Windows\\x.md", "D:\\work\\x.md"):
        assert not any(w.under(path, root) for root in w.blocked_roots(ENV))


def test_an_empty_environment_still_blocks_the_system():
    roots = w.blocked_roots({})
    for path in ("C:\\Windows\\x", "C:\\Program Files\\x", "C:\\ProgramData\\x"):
        assert any(w.under(path, root) for root in roots)


@pytest.mark.skipif(WINDOWS, reason="the Mac's home folder")
def test_on_the_mac_expand_is_expanduser():
    for path in ("~/Documents/x.md", "~", "/tmp/x", "a/b", "~/desktop/x"):
        assert w.expand(path) == os.path.expanduser(path)
    assert w.known_folder("Documents") == os.path.expanduser("~/Documents")


@pytest.mark.parametrize("path", ["~/Document\u017f/a.txt", "~/De\u017fktop/a", "~/Download\u017f"])
def test_a_look_alike_of_a_known_folder_is_a_plain_name(monkeypatch, path):
    monkeypatch.setattr(w.codec_portable, "WINDOWS", True)          # the long s: casefold() makes an s of it
    assert w.expand(path) == os.path.expanduser(path)


@pytest.mark.skipif(not WINDOWS, reason="Windows' own folders")
def test_documents_are_asked_from_windows():
    ask = "[Environment]::GetFolderPath('MyDocuments'); [Environment]::GetFolderPath('Desktop'); [Environment]::GetFolderPath('Startup')"
    said = subprocess.run(["powershell", "-NoProfile", "-Command", ask], capture_output=True, text=True).stdout.split("\n")
    documents, desktop, startup = (line.strip() for line in said[:3])
    assert os.path.normcase(w.known_folder("Documents")) == os.path.normcase(documents)
    assert os.path.normcase(w.expand("~/documents/a/b.md")) == os.path.normcase(os.path.join(documents, "a/b.md"))
    assert os.path.normcase(w.expand("~\\Desktop")) == os.path.normcase(desktop)
    assert w.expand("~/Documents2/x") == os.path.expanduser("~/Documents2/x")
    assert any(w.under(startup + "\\x.txt", root) for root in w.blocked_roots())


@pytest.mark.skipif(not WINDOWS, reason="Windows only")
def test_a_blocked_folder_is_found_through_a_junction(tmp_path):
    """A junction needs no rights, so it is the link a guard must see through."""
    link = tmp_path / "looks-harmless"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), os.environ["SystemRoot"]], check=True, capture_output=True)
    real = os.path.realpath(link / "x.txt")
    assert any(w.under(real, root) for root in w.blocked_roots())
