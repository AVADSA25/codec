"""codec_portable and codec_dpapi: the system calls that differ on Windows (docs/WINDOWS-PORT-DESIGN.md)."""
import asyncio
import errno
import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import pytest

import codec_jsonstore
import codec_keychain as kc
import codec_portable as cp

REPO = Path(__file__).resolve().parent.parent
only_windows = pytest.mark.skipif(not cp.WINDOWS, reason="a Windows call")


# ── is that process running ──────────────────────────────────────────────────

@pytest.fixture
def child():
    p = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
    yield p
    if p.poll() is None:
        p.kill()
    p.communicate()


def test_probe_passes_for_a_running_process_and_leaves_it_running(child):
    cp.probe(os.getpid())
    cp.probe(child.pid)
    time.sleep(0.2)
    assert child.poll() is None         # on Windows os.kill(pid, 0) would have ended it


def test_probe_says_when_a_process_has_ended(child):
    child.kill()
    child.wait(10)                      # still held by us here: Windows can open an ended process then
    with pytest.raises(ProcessLookupError) as e:
        cp.probe(child.pid)
    assert e.value.errno == errno.ESRCH


def test_probe_takes_no_number_for_a_process_that_cannot_be_one():
    with pytest.raises(ProcessLookupError):
        cp.probe(1 << 30)


@only_windows
@pytest.mark.parametrize("pid", [0, -1, 1 << 40])
def test_probe_refuses_numbers_windows_does_not_give(pid):
    with pytest.raises(ProcessLookupError):
        cp.probe(pid)


def test_the_start_time_tells_two_processes_apart(child):
    mine, other = cp.started_at(os.getpid()), cp.started_at(child.pid)
    assert mine and other and mine == cp.started_at(os.getpid())
    if cp.WINDOWS:                      # `ps` counts whole seconds
        assert mine != other
    child.kill()
    child.wait(10)
    assert cp.started_at(child.pid) == ""


# ── links ────────────────────────────────────────────────────────────────────

def _folder_link(link, target):
    """A folder link any user can make: a junction on Windows, a symbolic link elsewhere."""
    if cp.WINDOWS:
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link)


def _file_link(link, target):
    try:
        os.symlink(target, link)
    except OSError:
        pytest.skip("this account may not make symbolic links")


def test_a_folder_link_is_seen(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (real / "a.txt").write_text("x", encoding="utf-8")
    _folder_link(tmp_path / "link", real)
    assert cp.is_link(tmp_path / "link")
    assert not cp.is_link(real)
    assert not cp.is_link(real / "a.txt")
    assert not cp.is_link(tmp_path / "missing")


# ── opening a file that must not be a link ───────────────────────────────────

def test_open_nofollow_reads_every_byte(tmp_path):
    data = b"one\r\ntwo\n\x1athree\x00"      # Windows' text mode would drop the \r and stop at \x1a
    (tmp_path / "a.bin").write_bytes(data)
    with os.fdopen(cp.open_nofollow(tmp_path / "a.bin", os.O_RDONLY | cp.NONBLOCK), "rb") as f:
        assert f.read() == data


def test_open_nofollow_refuses_a_link_and_does_not_touch_what_it_names(tmp_path):
    target = tmp_path / "target.txt"
    target.write_text("keep me", encoding="utf-8")
    _file_link(tmp_path / "link.txt", target)
    for flags in (os.O_RDONLY, os.O_WRONLY | os.O_CREAT | os.O_TRUNC):
        with pytest.raises(OSError) as e:
            cp.open_nofollow(tmp_path / "link.txt", flags, 0o600)
        assert e.value.errno == errno.ELOOP
    assert target.read_text(encoding="utf-8") == "keep me"


def test_open_nofollow_says_not_found_when_there_is_no_file(tmp_path):
    with pytest.raises(FileNotFoundError):
        cp.open_nofollow(tmp_path / "none", os.O_RDONLY)


def test_open_nofollow_writes_over_a_longer_file(tmp_path):
    path = tmp_path / "a.txt"
    path.write_bytes(b"a much longer text")
    with os.fdopen(cp.open_nofollow(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
        f.write(b"short\n")
    assert path.read_bytes() == b"short\n"


# ── dates ────────────────────────────────────────────────────────────────────

def test_time_text_has_no_leading_zero():
    assert cp.time_text(datetime(2026, 3, 5, 7, 4), "%-d %B %Y, %-I:%M %p") == "5 March 2026, 7:04 AM"


def test_no_file_uses_the_unix_spelling_directly():
    """`os.kill(pid, 0)` ends a process on Windows, O_NOFOLLOW is not there, and "%-d" is refused."""
    mac_only = {"codec_portable.py", "codec_watchdog.py", "scripts/ui_tars_server.py",
                "codec_log_trim.py", "codec_terminal_text.py"}
    after_a_guard = {"codec_vibe_runner.py"}       # _reap_stale_once returns first on Windows
    bad = []
    for path in sorted(REPO.rglob("*.py")):
        rel = path.relative_to(REPO)
        if rel.parts[0] in {"tests", "packaging"} or any(p.startswith(".") for p in rel.parts) or rel.as_posix() in mac_only:
            continue
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            code = line.split("#")[0]
            if re.search(r"os\.kill\([^()]*(\([^()]*\))?[^()]*,\s*0\)", code) and rel.as_posix() not in after_a_guard:
                bad.append(f"{rel}:{n} os.kill(pid, 0)")
            if "O_NOFOLLOW" in code:
                bad.append(f"{rel}:{n} O_NOFOLLOW")
            if re.search(r"strftime\(.*%-", code):
                bad.append(f"{rel}:{n} strftime")
    # In a test it is worse: Windows sends Ctrl+C to every program at the same console, the other test workers too.
    for path in (REPO / "tests").glob("*.py"):
        if path.name != "test_portable.py" and re.search(r"os\.kill\([^\n]*, 0\)", path.read_text(encoding="utf-8")):
            bad.append(f"tests/{path.name} os.kill(pid, 0)")
    assert bad == []


def test_who_may_read_a_file(tmp_path):
    f = tmp_path / "made-up.json"
    f.write_text("{}")
    if not cp.WINDOWS:
        os.chmod(f, 0o640)
        assert cp.open_to_others(f)
        os.chmod(f, 0o600)
        assert not cp.open_to_others(f)
        return
    assert not cp.open_to_others(f) and not cp.open_to_others(tmp_path), cp._rights(f)
    for who in ("S-1-1-0", "S-1-5-32-545", "S-1-5-11"):          # everyone, users, whoever signed in
        subprocess.run(["icacls", str(f), "/grant", f"*{who}:R"], check=True, capture_output=True)
        assert cp.open_to_others(f), cp._rights(f)
        subprocess.run(["icacls", str(f), "/remove:g", f"*{who}"], check=True, capture_output=True)
        assert not cp.open_to_others(f), cp._rights(f)
    subprocess.run(["icacls", str(f), "/deny", "*S-1-1-0:W"], check=True, capture_output=True)
    assert not cp.open_to_others(f), "a refusal opens nothing"


# ── reading a file that is being replaced ────────────────────────────────────

@only_windows
def test_a_read_waits_while_another_program_holds_the_file(tmp_path):
    """And a file that stays closed to us is an error: a default in its place would be written over it."""
    import ctypes
    path = tmp_path / "state.json"
    codec_jsonstore.atomic_write_json(path, {"keep": 1})
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.restype = ctypes.c_void_p
    k.CloseHandle.argtypes = [ctypes.c_void_p]

    def hold():         # opened for itself alone
        return k.CreateFileW(str(path), 0x80000000, 0, None, 3, 0, None)

    handle = hold()
    threading.Timer(0.3, k.CloseHandle, [handle]).start()
    assert json.loads(path.read_text(encoding="utf-8")) == {"keep": 1}
    handle = hold()
    try:
        with pytest.raises(PermissionError):
            codec_jsonstore.read_modify_write(path, lambda d: {**d, "new": 2})
    finally:
        k.CloseHandle(handle)
    assert codec_jsonstore.read_modify_write(path, lambda d: {**d, "new": 2}) == {"keep": 1, "new": 2}


def test_a_store_that_cannot_be_opened_is_never_written_over(tmp_path, monkeypatch):
    monkeypatch.setattr(kc, "_FALLBACK_KEY_PATH", tmp_path / "secret.key")
    monkeypatch.setattr(kc, "_FALLBACK_STORE_PATH", tmp_path / "secrets.enc.json")
    assert kc._fallback_set("one", "1") and kc._fallback_set("two", "2")
    before = kc._FALLBACK_STORE_PATH.read_bytes()

    def refused(self, *a, **k):
        raise PermissionError(errno.EACCES, "in use")
    with monkeypatch.context() as m:
        m.setattr(Path, "read_text", refused)
        assert kc._fallback_set("three", "3") is False
        assert kc._fallback_delete("one") is False
        assert kc._fallback_get("one") is None
    assert kc._FALLBACK_STORE_PATH.read_bytes() == before
    assert kc._fallback_get("two") == "2"


@pytest.mark.parametrize("damaged", [b'{"one": {"d": "x', b"", b"[]"])
def test_a_damaged_store_is_never_written_over(tmp_path, monkeypatch, damaged):
    """Saving one key used to replace a damaged file by a file with that one key: every other secret was gone, and
    the audit log got a new one, which makes every line before it look forged."""
    monkeypatch.setattr(kc, "is_keychain_available", lambda: False)
    monkeypatch.setattr(kc, "_FALLBACK_KEY_PATH", tmp_path / "secret.key")
    monkeypatch.setattr(kc, "_FALLBACK_STORE_PATH", tmp_path / "secrets.enc.json")
    kc._FALLBACK_STORE_PATH.write_bytes(damaged)
    assert kc._fallback_set("new", "1") is False and kc._fallback_delete("one") is False
    assert kc._fallback_get("one") is None
    assert kc._audit_secret_read() == ("down", None)
    assert kc._FALLBACK_STORE_PATH.read_bytes() == damaged


@only_windows
def test_localhost_is_asked_over_ipv4_first():
    import socket
    found = socket.getaddrinfo("localhost", 8090, type=socket.SOCK_STREAM)
    assert found[0][0] == socket.AF_INET


# ── Windows' own encryption ──────────────────────────────────────────────────

@only_windows
def test_dpapi_gives_back_what_it_took_and_only_under_the_same_name():
    import codec_dpapi
    for data in (b"", b"x", "clé \U0001f511".encode(), os.urandom(20000)):
        blob = codec_dpapi.protect(data, "a.name")
        assert blob != data and codec_dpapi.unprotect(blob, "a.name") == data
    with pytest.raises(OSError):
        codec_dpapi.unprotect(blob, "another.name")
    with pytest.raises(OSError):
        codec_dpapi.unprotect(blob[:-1] + bytes([blob[-1] ^ 1]), "a.name")


@pytest.fixture
def windows_store(tmp_path, monkeypatch):
    """The Windows path of codec_keychain; off Windows with a stand-in for DPAPI that keeps its rules."""
    monkeypatch.setattr(kc, "is_keychain_available", lambda: False)
    monkeypatch.setattr(kc, "_FALLBACK_KEY_PATH", tmp_path / "secret.key")
    monkeypatch.setattr(kc, "_FALLBACK_STORE_PATH", tmp_path / "secrets.enc.json")
    kc._invalidate_negative_cache()
    kc._invalidate_audit_hmac_cache()
    if not cp.WINDOWS:
        import types
        fake = types.ModuleType("codec_dpapi")

        def unprotect(blob, name):
            if not blob.startswith(name.encode() + b"|"):
                raise OSError("The data is invalid")
            return bytes(b ^ 0x5A for b in blob[len(name) + 1:])
        fake.protect = lambda data, name: name.encode() + b"|" + bytes(b ^ 0x5A for b in data)
        fake.unprotect = unprotect
        monkeypatch.setitem(sys.modules, "codec_dpapi", fake)
        monkeypatch.setattr(cp, "WINDOWS", True)
    yield tmp_path / "secrets.enc.json"
    kc._invalidate_negative_cache()
    kc._invalidate_audit_hmac_cache()


def test_secrets_on_windows(windows_store):
    assert kc.store_name() == "dpapi"
    assert kc.keychain_get("llm_api_key") is None
    assert kc.keychain_set("llm_api_key", "sk-tést") and kc.keychain_set("dashboard_token", "tok")
    assert kc.keychain_get("llm_api_key") == "sk-tést" and kc.keychain_get("dashboard_token") == "tok"
    raw = windows_store.read_text(encoding="utf-8")
    assert "sk-t" not in raw and "tok\"" not in raw
    assert not (windows_store.parent / "secret.key").exists()       # Windows keeps the key, not a file
    assert kc.keychain_delete("llm_api_key") and kc.keychain_get("llm_api_key") is None
    assert kc.keychain_get("dashboard_token") == "tok"


def test_a_secret_moved_under_another_name_does_not_open(windows_store):
    kc.keychain_set("llm_api_key", "key")
    kc.keychain_set("dashboard_token", "tok")
    store = json.loads(windows_store.read_text(encoding="utf-8"))
    store["dashboard_token"] = store["llm_api_key"]
    windows_store.write_text(json.dumps(store), encoding="utf-8")
    assert kc.keychain_get("dashboard_token") is None and kc.keychain_get("llm_api_key") == "key"


def test_an_audit_secret_windows_cannot_open_is_kept(windows_store):
    """P-081: a new one would make every line signed with the old one read as tampered."""
    first = kc.get_audit_hmac_secret()
    assert len(first) == 32
    store = json.loads(windows_store.read_text(encoding="utf-8"))
    broken = {**store, kc.KEY_AUDIT_HMAC_SECRET: {"d": "AAAA"}}
    windows_store.write_text(json.dumps(broken), encoding="utf-8")
    kc._invalidate_audit_hmac_cache()
    assert kc.get_audit_hmac_secret() is None
    assert json.loads(windows_store.read_text(encoding="utf-8")) == broken
    windows_store.write_text(json.dumps(store), encoding="utf-8")
    kc._invalidate_audit_hmac_cache()
    assert kc.get_audit_hmac_secret() == first


def test_an_entry_from_the_other_store_does_not_open_on_windows(windows_store):
    windows_store.write_text(json.dumps({"llm_api_key": {"n": "00" * 16, "c": "00"}}), encoding="utf-8")
    assert kc.keychain_get("llm_api_key") is None


def test_connector_sign_ins_on_windows_may_be_longer_than_its_own_store_takes(windows_store):
    pytest.importorskip("key_value.aio.stores.base")
    sys.path.insert(0, str(REPO / "skills"))
    import mcp_connect

    async def go():
        store = mcp_connect._token_store()
        assert type(store).__name__ == "WindowsStore"
        assert await store.get("k", collection="c") is None
        await store.put("k", {"access_token": "t" * 6000}, collection="c")
        assert await mcp_connect._token_store().get("k", collection="c") == {"access_token": "t" * 6000}
        assert await store.get("k", collection="other") is None
        assert await store.delete("k", collection="c") is True
        assert await store.delete("k", collection="c") is False
        assert await store.get("k", collection="c") is None
    asyncio.run(go())
    assert "tttt" not in windows_store.read_text(encoding="utf-8")
