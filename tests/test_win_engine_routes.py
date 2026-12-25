"""The engine's routes and PDF text on Windows (docs/WINDOWS-PORT-DESIGN.md, stage 1): Projects' files and grants, status,
webcam, screenshot, clipboard, updates, PDFs.

They run on every system: `pc` switches CODEC to Windows and no program may start. A test marked windows_only makes the
real call.
"""
from __future__ import annotations

import base64
import importlib
import os
import re
import subprocess
import sys
import threading
import urllib.request
import zlib
from types import SimpleNamespace

import pytest

import codec_agent_plan
import codec_keychain
import codec_pdftext
import codec_portable
import codec_update
import codec_win
import codec_win_supervisor
import codec_winpaths
from platform_twins import windows_only

pytest.importorskip("fastapi")


@pytest.fixture
def pc(monkeypatch):
    programs = []

    def no_program(cmd, *a, **k):
        programs.append(cmd)
        raise OSError("no program may start here")
    monkeypatch.setattr(codec_keychain, "get_audit_hmac_secret", lambda: None)      # signing a line may start `security`
    monkeypatch.setattr(subprocess, "run", no_program)
    monkeypatch.setattr(subprocess, "Popen", no_program)
    monkeypatch.setattr(codec_portable, "WINDOWS", True)
    if os.name != "nt":                                                       # what tells a junction is Windows' own
        monkeypatch.setattr(codec_portable, "is_link", os.path.islink)
    yield programs
    assert programs == []


def _client(name):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    app = FastAPI()
    app.include_router(importlib.import_module("routes." + name).router)
    return TestClient(app)


# ── Projects: grants, files, the folder ──────────────────────────────────────

ENV = {"SystemDrive": "C:", "SystemRoot": "C:\\Windows", "ProgramFiles": "C:\\Program Files", "ProgramData": "C:\\ProgramData",
       "USERPROFILE": "C:\\Users\\me", "APPDATA": "C:\\Users\\me\\AppData\\Roaming",
       "LOCALAPPDATA": "C:\\Users\\me\\AppData\\Local"}


@pytest.fixture
def users_me(pc, monkeypatch):
    """A PC whose user is C:\\Users\\me."""
    roots = codec_winpaths.blocked_roots(ENV)
    monkeypatch.setattr(codec_winpaths, "blocked_roots", lambda env=None: roots)
    monkeypatch.setattr(codec_winpaths, "expand", lambda p: re.sub(r"\A~(?=[\\/]|\Z)", lambda _: "C:\\Users\\me", os.fspath(p)))


@pytest.mark.parametrize("value", [
    "", " ", "..", "C:\\Users\\me\\..\\other", "~/Documents/../../x", "C:\\", "C:/", "c:\\", "D:\\", "D:\\**", "C:\\Users",
    "C:\\Users\\", "C:\\Users\\me", "c:/users/ME", "C:\\Users\\other", "~", "~/", "~/**", "~\\**", "**", "*", "C:\\Windows",
    "C:\\Windows\\x", "c:/windows/system32/**", "C:\\Program Files\\x", "C:\\ProgramData\\x", "~/AppData/x",
    "C:\\Users\\me\\AppData\\Roaming\\x", "C:\\Users\\me\\App*\\**", "~/.codec/config.json", "~\\.CODEC\\skills\\**",
    "~/.ssh/config", "\\Users\\me\\x", "/tmp/x", "C:x", "\\\\server\\share\\x", "\\\\?\\C:\\Windows\\x", "%APPDATA%\\x",
    "~other/x", "con", "a.txt:x"])
def test_a_project_is_never_granted_the_inside_of_windows(users_me, value):
    from routes import agents
    assert agents._grant_path_unsafe(value) is True


@pytest.mark.parametrize("value", [
    "~/Documents/report.md", "~\\Documents\\report.md", "C:\\Users\\me\\Documents\\x.md", "C:\\Users\\me\\Projects\\*.py",
    "D:\\work\\x", "D:/work/**", "C:\\work", "~/codec-projects/site/**"])
def test_a_folder_of_the_owner_can_be_granted(users_me, value):
    from routes import agents
    assert agents._grant_path_unsafe(value) is False


@pytest.fixture
def project(pc, monkeypatch, tmp_path):
    from routes import agents
    import codec_audit
    root = tmp_path / "codec-projects"
    folder = root / "site"
    (folder / "css").mkdir(parents=True)
    (folder / "index.html").write_text("x")
    (folder / "css" / "site.css").write_text("x")
    away = tmp_path / "away"
    away.mkdir()
    (away / "private.txt").write_text("x")
    monkeypatch.setattr(codec_agent_plan, "_AGENTS_DIR", tmp_path / "agents")
    monkeypatch.setattr(codec_agent_plan, "_PROJECT_ROOT", root)
    monkeypatch.setattr(codec_audit, "_AUDIT_LOG", tmp_path / "audit.log")

    def use(project_dir):
        codec_agent_plan.save_manifest("a1", {"agent_id": "a1", "title": "Site", "project_dir": str(project_dir)})
    use(folder)
    return SimpleNamespace(root=root, folder=folder, away=away, use=use, agents=agents,
                           files=lambda: {f["rel_path"].replace("\\", "/") for f in agents.list_agent_files("a1")["files"]},
                           artifacts=lambda: {f["name"] for f in agents.get_artifacts("a1")["files"]})


def test_only_the_files_of_the_project_are_listed(project):
    assert project.files() == {"index.html", "css/site.css"} and project.artifacts() == {"index.html"}
    project.use(project.away)
    assert project.files() == project.artifacts() == set(), "a folder outside the projects folder is not looked into"
    project.use(str(project.folder) + os.sep + ".." + os.sep + ".." + os.sep + "away")
    assert project.files() == project.artifacts() == set()
    project.use(str(project.root) + "-old")
    os.mkdir(str(project.root) + "-old")
    assert not project.agents._project_dir_confined(str(project.root) + "-old"), "a neighbour with a longer name"


def _links_are_left_out(project, link):
    link(project.away, project.folder / "linked")
    assert project.files() == {"index.html", "css/site.css"} and "linked" not in project.artifacts()
    link(project.away, project.root / "all of it")
    project.use(project.root / "all of it")
    assert project.files() == project.artifacts() == set()
    assert project.agents.open_folder("a1").status_code == 400


def test_a_link_does_not_lead_out_of_a_project(project):
    try:
        os.symlink(project.away / "private.txt", project.folder / "private.txt")
    except OSError:
        pytest.skip("this account may not make symbolic links")
    assert project.artifacts() == {"index.html"}
    _links_are_left_out(project, lambda target, link: os.symlink(target, link, target_is_directory=True))


@windows_only
def test_a_junction_does_not_lead_out_of_a_project(project):
    import _winapi
    _links_are_left_out(project, lambda target, link: _winapi.CreateJunction(str(target), str(link)))


def test_a_projects_folder_set_in_the_settings_counts(project, monkeypatch, tmp_path):
    monkeypatch.setattr(codec_agent_plan, "_project_root", lambda: tmp_path / "away")
    project.use(project.away)
    assert project.files() == {"private.txt"}, "the folder is the one the owner chose"


def test_the_folder_of_a_project_opens_in_explorer(project, monkeypatch):
    opened = []
    monkeypatch.setattr(codec_win, "open_folder", lambda path: opened.append(path) or len(opened) == 1)
    assert project.agents.open_folder("a1") == {"ok": True, "opened": str(project.folder)}
    failed = project.agents.open_folder("a1")
    assert failed.status_code == 500 and b"Windows could not open the folder. It is here: " in failed.body
    project.use(project.away)
    assert project.agents.open_folder("a1").status_code == 400 and opened == [str(project.folder)] * 2


@pytest.mark.parametrize("name, file", [("con", None), ("NUL", None), ("com1", None), ("Site helper", "site_helper.json")])
def test_an_agent_cannot_be_named_like_a_device(pc, monkeypatch, tmp_path, name, file):
    from routes import agents
    monkeypatch.setattr(agents, "_AGENTS_DIR", str(tmp_path))
    monkeypatch.setattr(codec_agent_plan, "_AGENTS_DIR", tmp_path)
    answer = _client("agents").post("/api/agents/custom/save", json={"name": name, "tools": []})
    assert answer.status_code == (200 if file else 400) and [p.name for p in tmp_path.glob("*.json")] == ([file] if file else [])
    assert file or answer.json()["error"].endswith(" Choose another name.")


# ── Status, camera, screen, clipboard, updates ───────────────────────────────

@pytest.mark.parametrize("services, alive", [([], False), (["stopped"], False), (["stopped", "online"], True)])
def test_the_status_page_asks_the_supervisor(pc, monkeypatch, services, alive):
    monkeypatch.setattr(codec_win_supervisor, "jlist", lambda: [{"name": "x", "pm2_env": {"status": s}} for s in services])
    assert _client("health").get("/api/status").json()["alive"] is alive


def test_the_phone_is_told_that_the_pc_is_off(pc):
    page = _client("health").get("/sw.js")
    assert "Your PC is not reachable" in page.text and "Your Mac" not in page.text
    assert page.headers["content-type"].startswith("text/javascript") and page.headers["service-worker-allowed"] == "/"
    assert page.headers["cache-control"] == "no-cache"


@pytest.mark.parametrize("method, path, says", [
    ("get", "/api/webcam/snapshot", "The webcam is not available on Windows yet."),
    ("get", "/api/webcam/stream", "The webcam is not available on Windows yet."),
    ("post", "/api/webcam", "The webcam is not available on Windows yet."),
    ("get", "/api/screenshot", "Screenshots are not available on Windows yet.")])
def test_the_camera_and_the_screen_say_that_they_are_not_there_yet(pc, monkeypatch, method, path, says):
    monkeypatch.setitem(sys.modules, "codec_webcam", None)                    # the Mac's camera code is not loaded
    answer = getattr(_client("media"), method)(path)
    assert answer.status_code == 500 and answer.json() == {"error": says}


def test_the_clipboard_is_the_one_of_windows(pc, monkeypatch):
    held = []
    monkeypatch.setattr(codec_win, "clipboard_text", lambda: "x" * 3000)
    monkeypatch.setattr(codec_win, "set_clipboard_text", lambda text: held.append(text) or text != "held by another program")
    media = _client("media")
    assert media.get("/api/clipboard").json() == {"content": "x" * 2000}
    assert media.post("/api/clipboard", json={"text": "caf\u00e9"}).json() == {"status": "copied"} and held == ["caf\u00e9"]
    refused = media.post("/api/clipboard", json={"text": "held by another program"})
    assert refused.status_code == 500 and refused.json() == {"error": "The text could not be copied. Try again."}


def test_an_update_comes_through_install_ps1_and_never_from_the_mac_feed(pc, monkeypatch, tmp_path):
    asked = []
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: asked.append(a))
    update = _client("update")
    assert update.get("/api/update/check").json() == {"update_available": False, "current": codec_update._current_version()}
    answer = update.post("/api/update/download")
    assert answer.status_code == 400 and answer.json() == {"ok": False, "error": codec_update.ON_WINDOWS}
    assert "install.ps1" in codec_update.ON_WINDOWS
    with pytest.raises(ValueError, match="install.ps1"):
        codec_update.download_and_verify(SimpleNamespace(url="https://updates.example/CODEC.dmg"), dest_dir=tmp_path)
    assert asked == [] and list(tmp_path.iterdir()) == []


# ── PDF text ─────────────────────────────────────────────────────────────────

def _pdf(*pages):
    """A small PDF with one line of text for each page."""
    objects = [b"<</Type/Catalog/Pages 2 0 R>>",
               b"<</Type/Pages/Count %d/Kids[%s]>>" % (len(pages), b" ".join(b"%d 0 R" % (4 + 2 * i) for i in range(len(pages)))),
               b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"]
    for i, line in enumerate(pages):
        text = b"BT /F1 18 Tf 20 100 Td (%s) Tj ET" % line
        objects += [b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 200]/Contents %d 0 R/Resources<</Font<</F1 3 0 R>>>>>>" % (5 + 2 * i),
                    b"<</Length %d>>stream\n%s\nendstream" % (len(text), text)]
    out, at = b"%PDF-1.4\n", []
    for n, body in enumerate(objects, 1):
        at.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (n, body)
    table = b"".join(b"%010d 00000 n \n" % a for a in at)
    return out + b"xref\n0 %d\n0000000000 65535 f \n%strailer\n<</Root 1 0 R/Size %d>>\nstartxref\n%d\n%%%%EOF\n" % (
        len(at) + 1, table, len(at) + 1, len(out))


# An empty page behind a password, made for this test.
LOCKED = zlib.decompress(base64.b85decode(
    "c-n=LL2KMF5QXpl6}s#((MThWR$zQ+l7&!8mQB;kl7lRbg3DqDuM0_keYGxBp%kivK;OK1jNWYax4SEKZ5ky&O#Sz!ZROYZSC%(n38(2r?!yb8g)Y@Y"
    "*EKw*i%9<^UPbcrkj_WED4*rc^kZCvsxA1BmU7KpWUIUU!f6Pfrne)MCjtl!@LUZ{HP{WOg=hJ=gfWFV$!|i*gV6G!^*S?TW2_0uL{G+$$BY=k#on51"
    "w=P9itZ7@6o+AfR;DX{z2q|^)sr8@}MM%^;7ZPXhVo=d3HXdOcNn!7m>vc%P*(ntu_NJJi^WGpqC->sY)WP3o&J76Fz@H<?TC^gI68i`4#qa7UO2U;}"
    "Q#n?yz*cTPa0itya~MuMUs5|vQ`yKG_2cl9g_U<>oZnv;VODs5du$O<p+-c576~10(UT%gNQNv?_kYD@W#=W#%ldD$w%Kg%9(K(y%>A7d"))


def test_a_pdf_is_read_with_a_page_mark_between_two_pages(pc, tmp_path):
    pytest.importorskip("pypdfium2")
    file = tmp_path / "-a report.pdf"
    file.write_bytes(_pdf(b"Page one", b"Page two", b"Page three"))
    assert codec_pdftext.extract_text(str(file)) == "Page one\fPage two\fPage three"
    assert codec_pdftext.extract_text(str(file), max_pages=2) == "Page one\fPage two"
    file.unlink()                                                             # nothing holds it open


@pytest.mark.parametrize("data, says", [
    (LOCKED, "This PDF is password-protected."), (b"", "This file is not a readable PDF."),
    (b"not a pdf", "This file is not a readable PDF."), (_pdf(b"cut")[:200], "This file is not a readable PDF."),
    (None, "This file is not a readable PDF.")])
def test_a_pdf_that_cannot_be_read_says_why(pc, tmp_path, data, says):
    pytest.importorskip("pypdfium2")
    if data is not None:
        (tmp_path / "x.pdf").write_bytes(data)
    with pytest.raises(codec_pdftext.PdfTextError) as e:
        codec_pdftext.extract_text(str(tmp_path / "x.pdf"))
    assert str(e.value) == says


def test_without_the_package_the_reader_says_what_to_do(pc, monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "pypdfium2", None)
    with pytest.raises(codec_pdftext.PdfTextError, match=r"Run install\.ps1 again"):
        codec_pdftext.extract_text(str(tmp_path / "x.pdf"))


def test_every_page_is_closed_and_only_one_pdf_is_read_at_a_time(pc, monkeypatch, tmp_path):
    log, busy, together = [], threading.Lock(), []

    class PdfiumError(RuntimeError):
        pass

    class Part:
        def __init__(self, name, text=""):
            self.name, self.text = name, text

        def get_textpage(self):
            return Part("text of " + self.name, self.name)

        def get_text_range(self):
            if self.text == "page 1":
                raise PdfiumError("broken page")
            return self.text + "\r\nline"

        def close(self):
            log.append(self.name)

    class PdfDocument(Part):
        def __init__(self, data):
            super().__init__("document")
            together.append(busy.acquire(blocking=False))
            self.pages = int(data)

        def __len__(self):
            return self.pages

        def __getitem__(self, i):
            return Part(f"page {i}")

        def close(self):
            super().close()
            busy.release()
    monkeypatch.setitem(sys.modules, "pypdfium2", SimpleNamespace(PdfDocument=PdfDocument, PdfiumError=PdfiumError))
    (tmp_path / "one.pdf").write_text("1")
    (tmp_path / "two.pdf").write_text("2")
    assert codec_pdftext.extract_text(str(tmp_path / "one.pdf")) == "page 0\nline"
    assert log == ["text of page 0", "page 0", "document"]
    log.clear()
    with pytest.raises(codec_pdftext.PdfTextError, match="not a readable PDF"):
        codec_pdftext.extract_text(str(tmp_path / "two.pdf"))
    assert log == ["text of page 0", "page 0", "text of page 1", "page 1", "document"], "closed after a broken page too"
    threads = [threading.Thread(target=codec_pdftext.extract_text, args=(str(tmp_path / "one.pdf"),)) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert together == [True] * 10
