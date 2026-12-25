"""P-009: the suite stays off the owner's Keychain, ~/.codec and home folders.

Design: docs/TEST-LIVE-STATE-DESIGN.md. The helpers live in tests/live_state_guard.py
and are installed by tests/conftest.py at import time. Nothing here writes the
owner's files: the guard tests use a temp root, and the live-path tests open
the real files without O_CREAT or read-only, expecting the guard to refuse.
"""
from __future__ import annotations

import base64
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

import live_state_guard as lsg
from platform_twins import assert_private, not_on_windows, windows_only

mac_keychain = not_on_windows("the Mac's `security` program: Windows keeps the secrets in a file, "
                              "see test_windows_secret_lands_encrypted_in_the_temp_store")
LIVE = os.path.realpath(os.path.expanduser("~/.codec"))


def _under_live(path) -> bool:
    real = os.path.realpath(str(path))
    return real == LIVE or real.startswith(LIVE + os.sep)


# ── Fake `security` ──────────────────────────────────────────────────────────


@mac_keychain
def test_fake_security_answers_like_the_tool(tmp_path):
    fake = str(lsg.write_fake_security(tmp_path))
    item = ["-s", "ai.avadigital.codec._test_p009.k", "-a", "codec-test"]

    def run(*args):
        return subprocess.run([fake, *args], capture_output=True, text=True)

    assert run("find-generic-password", *item, "-w").returncode == 44
    assert run("add-generic-password", *item, "-w", "v1").returncode == 0
    assert run("add-generic-password", *item, "-w", "v2").returncode == 45  # no -U: kept
    r = run("find-generic-password", *item, "-w")
    assert (r.returncode, r.stdout) == (0, "v1\n")
    assert run("add-generic-password", *item, "-w", "v3", "-U").returncode == 0
    assert run("find-generic-password", *item, "-w").stdout == "v3\n"
    (tmp_path / "locked").write_text("")
    assert run("find-generic-password", *item, "-w").returncode == 51
    (tmp_path / "locked").unlink()
    assert run("delete-generic-password", *item).returncode == 0
    assert run("delete-generic-password", *item).returncode == 44
    assert json.loads((tmp_path / "items.json").read_text()) == {}


def test_keychain_is_pointed_at_the_fake():
    import codec_keychain as kc
    assert kc._SECURITY_BIN != lsg.REAL_SECURITY
    assert Path(kc._SECURITY_BIN).name == "security"
    for p in (kc._SECURITY_BIN, kc._FALLBACK_KEY_PATH, kc._FALLBACK_STORE_PATH):
        assert not _under_live(p), "codec_keychain still points at the owner's files"


@pytest.mark.skipif(sys.platform != "darwin", reason="the Keychain path runs on macOS only")
def test_keychain_roundtrip_lands_in_the_fake(monkeypatch):
    import codec_keychain as kc
    monkeypatch.setattr(kc, "_SERVICE_PREFIX", "ai.avadigital.codec._test_p009")
    kc._invalidate_negative_cache()
    assert kc.is_keychain_available()
    assert kc.keychain_set("roundtrip", "fake-only")
    store = json.loads((Path(kc._SECURITY_BIN).parent / "items.json").read_text())
    assert any(k.startswith("ai.avadigital.codec._test_p009.roundtrip|") for k in store)
    assert kc.keychain_get("roundtrip") == "fake-only"
    assert kc.keychain_delete("roundtrip")
    assert kc.keychain_get("roundtrip") is None


@windows_only
def test_windows_secret_lands_encrypted_in_the_temp_store():
    """Its own key, not another prefix: the prefix opens the entries, and the audit secret of this run is one of them."""
    import codec_keychain as kc
    key = "_test_p009_roundtrip"
    store = kc._FALLBACK_STORE_PATH
    assert kc.store_name() == "dpapi" and not _under_live(store)
    assert kc.keychain_set(key, "fake-only")
    assert b"fake-only" not in base64.b64decode(json.loads(store.read_text())[key]["d"])
    assert_private(store)
    assert kc.keychain_get(key) == "fake-only"
    assert kc.keychain_delete(key)
    assert kc.keychain_get(key) is None and key not in json.loads(store.read_text())


# ── Redirected notification paths ────────────────────────────────────────────


def test_notification_paths_are_temp():
    import codec_agent_messaging as cam
    import codec_ask_user as cau
    import codec_daybreak
    import codec_watchdog
    import routes._shared as shared
    for p in (cau.PENDING_QUESTIONS_PATH, cau.NOTIFICATIONS_PATH, cam._CODEC_DIR,
              cam._AGENTS_DIR, cam._NOTIFICATIONS_PATH, codec_watchdog.NOTIFICATIONS_PATH,
              codec_daybreak._NOTIFICATIONS_PATH, shared.NOTIFICATIONS_PATH):
        assert not _under_live(p), "a notifications path still points at the owner's ~/.codec"


def test_overlay_and_licence_paths_are_temp():
    import codec_license
    import codec_overlays
    for p in (codec_overlays._EVENTS, codec_license.CONFIG_PATH, codec_license.PUBKEY_CACHE,
              codec_license.GRACE_STATE_PATH):
        assert not _under_live(p), "an overlay or licence path still points at the owner's ~/.codec"
    assert not codec_license.CONFIG_PATH.exists()  # the suite's licence check reads {}: "oss"


def test_a_fresh_codec_license_still_uses_the_temp_folder(monkeypatch):
    """Running the module's code again (what a reload does) keeps the temp paths (CODEC_LICENSE_DIR).

    Executed from this checkout's file under another name, not importlib.reload: a reload finds
    the file again on sys.path, where skills put ~/codec-repo first."""
    import importlib.util
    import codec_license
    spec = importlib.util.spec_from_file_location("_codec_license_fresh", codec_license.__file__)
    fresh = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, fresh)  # @dataclass looks the module up there
    spec.loader.exec_module(fresh)
    for p in (fresh.CONFIG_PATH, fresh.PUBKEY_CACHE, fresh.GRACE_STATE_PATH):
        assert not _under_live(p), "codec_license's own paths point at the owner's ~/.codec again"
    assert fresh.CODEC_HOME == codec_license.CODEC_HOME


def test_a_real_skill_run_writes_its_overlay_line_to_temp(monkeypatch):
    """The unpatched run_skill: licence gate, skill, skill_fired line (12 Nov 2026 leak)."""
    from types import SimpleNamespace
    import codec_dispatch
    import codec_hooks
    import codec_license
    import codec_overlays
    codec_license._invalidate_caches()
    monkeypatch.setattr(codec_hooks, "_registry", SimpleNamespace(for_hook=lambda hook, tool: []))
    monkeypatch.setattr(codec_dispatch, "_skill_off", lambda n: False)
    monkeypatch.setattr(codec_dispatch.registry, "run", lambda name, task, app="": "4")
    before = Path(codec_overlays._EVENTS).read_text() if os.path.exists(codec_overlays._EVENTS) else ""
    assert codec_dispatch.run_skill({"name": "calculator"}, "calculate 2 + 2") == "4"
    assert codec_license.license_state().mode == "oss"
    new = Path(codec_overlays._EVENTS).read_text()[len(before):]
    assert new == '{"type":"skill_fired","name":"calculator"}\n'


def test_the_licence_cache_and_grace_state_go_to_temp(monkeypatch):
    """A fetched public key and a good check's grace time land in the temp folder."""
    import codec_license
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    pem = rsa.generate_private_key(public_exponent=65537, key_size=2048).public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)

    class _Reply:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def read(self): return pem

    monkeypatch.setattr(codec_license.urllib.request, "urlopen", lambda req, timeout: _Reply())
    written = [p for p in (codec_license.PUBKEY_CACHE, codec_license.GRACE_STATE_PATH) if not p.exists()]
    try:
        codec_license._invalidate_caches()
        assert codec_license._fetch_pubkey({}) == pem
        assert codec_license.PUBKEY_CACHE.read_bytes() == pem
        codec_license._write_grace(123.0, "pro", "2027-01-01")
        assert json.loads(codec_license.GRACE_STATE_PATH.read_text())["last_good_ts"] == 123.0
    finally:  # later licence tests start from the same empty temp folder
        codec_license._invalidate_caches()
        for p in written:
            p.unlink(missing_ok=True)


# ── Guard on a temp root (runs everywhere, CI included) ──────────────────────


def test_guard_refuses_the_protected_names_and_nothing_else(tmp_path):
    g = lsg.Guard(tmp_path)
    for name in ("notifications.json", "notifications.json.lock", "notifications.tmp",
                 "pending_questions.json", "audit.log", "audit.log.1", "memory.db",
                 "memory.db-wal", "shift_report_state.json", "qchat.db", "qchat.db.bak-voice",
                 "vibe.db", "vibe.db-wal", "vibe.db.pre-v4-20261104-073552.bak",
                 "overlay_events.jsonl", "license_pubkey.pem", ".license_state.json",
                 "config.json", "config.json.tmp", "config.json.lock", "Config.JSON",
                 "secrets.enc.json", "secrets.enc.json.lock", "supervisor_commands.json", "supervisor.lock"):
        assert g.protected(tmp_path / name), name
    for name in ("notes", "memory.dbx/../x", "reply_stats.jsonl", "vibe_playbooks_approved.json",
                 "overlay_mark.png", "overlay_input_ab12.json", "config.yaml", "mcp_servers.json"):
        assert g.protected(tmp_path / name) is None, name
    assert g.protected(tmp_path / "sub" / "notifications.json") is None  # other folder
    with pytest.raises(lsg.LiveStateRefused):
        g.check_path("open for write", str(tmp_path / "audit.log"))
    assert g.hits == [("open for write", "audit.log")]
    with g.expected():
        with pytest.raises(lsg.LiveStateRefused):
            g.check_path("delete", tmp_path / "memory.db")
    assert g.hits == [("open for write", "audit.log")]


@mac_keychain
def test_guard_knows_the_real_security_program(tmp_path):
    g = lsg.Guard(tmp_path)
    fake = str(lsg.write_fake_security(tmp_path / "kc"))
    g.check_command([fake, "find-generic-password"])  # the fake is fine
    g.check_command(["/usr/bin/sqlite3", "x"])
    for argv in (["/usr/bin/security", "-h"], "/usr/bin/security -h"):
        with pytest.raises(lsg.LiveStateRefused):
            g.check_command(argv)
    assert lsg.Guard(tmp_path, allow_real_keychain=True).check_command(["/usr/bin/security"]) is None


# ── Installed guard on the owner's real paths (his Mac only) ─────────────────

# Keyed on the folder, not on lsg.ACTIVE: if conftest stopped installing the
# guard, this must fail on the owner's Mac, not skip.
needs_owner_home = pytest.mark.skipif(not lsg.OWNER_HOME_EXISTED,
                                      reason="no owner ~/.codec before this run (CI)")


@needs_owner_home
def test_installed_guard_refuses_live_path_opens():
    guard = lsg.ACTIVE
    assert guard is not None, "tests/conftest.py did not install the live-state guard"
    for name in ("notifications.json", "pending_questions.json", "audit.log",
                 "overlay_events.jsonl", "license_pubkey.pem", ".license_state.json", "config.json"):
        with guard.expected(), pytest.raises(lsg.LiveStateRefused):
            # No O_CREAT and no write: even an unguarded open would change nothing.
            fd = os.open(os.path.join(LIVE, name), os.O_WRONLY | os.O_APPEND)
            os.close(fd)
        with guard.expected(), pytest.raises(lsg.LiveStateRefused):
            # "r+", not "a": a missing file is not created even if the guard failed.
            open(os.path.join(LIVE, name), "r+").close()
    with guard.expected(), pytest.raises(lsg.LiveStateRefused):
        sqlite3.connect(f"file:{os.path.join(LIVE, 'memory.db')}?mode=ro", uri=True).close()
    with guard.expected(), pytest.raises(lsg.LiveStateRefused):
        os.replace(os.path.join(LIVE, "no-such-p009-file"), os.path.join(LIVE, "notifications.json"))
    # Reading stays allowed.
    with open(os.devnull) as f:
        f.read()


@needs_owner_home
@mac_keychain
def test_installed_guard_refuses_the_real_security_program():
    guard = lsg.ACTIVE
    assert guard is not None, "tests/conftest.py did not install the live-state guard"
    if guard.allow_real_keychain:
        pytest.skip("CODEC_REAL_KEYCHAIN_TESTS=1 lets it run")
    with guard.expected(), pytest.raises(lsg.LiveStateRefused):
        subprocess.run(["/usr/bin/security", "-h"], capture_output=True)


def test_a_swallowed_refusal_is_still_reported(tmp_path):
    """conftest's `_live_state_untouched` fails a test on any unreported refusal."""
    g = lsg.Guard(tmp_path)
    try:
        g.check_path("open for write", tmp_path / "notifications.json")
    except PermissionError:
        pass  # the code under test swallowed it
    assert g.unreported() == [("open for write", "notifications.")]
    assert g.unreported() == []


# ── Watch-list (read-only, counts only) ──────────────────────────────────────


def _home(tmp_path) -> Path:
    home = tmp_path / "home"
    (home / ".codec" / "agents").mkdir(parents=True)
    for d in ("Documents", "Desktop", "Downloads"):
        (home / d).mkdir()
    return home


def _write_notifs(home, entries):
    (home / ".codec" / "notifications.json").write_text(json.dumps(entries))


def test_watch_list_is_quiet_when_nothing_changes(tmp_path):
    home = _home(tmp_path)
    _write_notifs(home, [{"id": "a", "type": "shift_report", "trigger_kind": "manual"}])
    snap = lsg.watch_snapshot(home)
    assert lsg.watch_changes(snap, lsg.watch_snapshot(home)) == []


def test_watch_list_reports_each_hazard_by_count_only(tmp_path):
    home = _home(tmp_path)
    old_manual = {"id": "m0", "type": "shift_report", "trigger_kind": "manual"}
    _write_notifs(home, [old_manual])
    (home / ".codec" / "shift_report_state.json").write_text('{"last_trigger_kind": "idle"}')
    before = lsg.watch_snapshot(home)

    (home / "Documents" / "plan.md").write_text("x")
    agent = home / ".codec" / "agents" / "test_agent"
    agent.mkdir()
    (agent / "messages.jsonl").write_text("{}\n")
    _write_notifs(home, [
        {"id": "m1", "type": "shift_report", "trigger_kind": "manual"},
        {"type": "agent_update", "agent_id": "test_agent", "title": "x"},
        old_manual,
    ])
    (home / ".codec" / "shift_report_state.json").write_text('{"last_trigger_kind": "manual"}')
    changes = lsg.watch_changes(before, lsg.watch_snapshot(home))

    text = " | ".join(changes)
    assert len(changes) == 5, text
    assert "1 of 3 watched files" in text
    assert "test agent folder" in text
    assert "1 new or changed manual shift report" in text
    assert "1 new or changed test-named" in text
    assert "shift report state changed" in text
    for name in ("plan.md", "scratch.md", "note.txt", str(home)):
        assert name not in text, "the message names a file"


def test_watch_list_ignores_live_daemon_changes(tmp_path):
    home = _home(tmp_path)
    old = [{"id": f"m{i}", "type": "shift_report", "trigger_kind": "manual"} for i in range(3)]
    _write_notifs(home, old)
    (home / ".codec" / "shift_report_state.json").write_text('{"last_trigger_kind": "manual"}')
    before = lsg.watch_snapshot(home)
    # The observer fires the idle report (and updates the state), and a live
    # service trims the oldest entries: neither is a test's doing.
    _write_notifs(home, [{"id": "i1", "type": "shift_report", "trigger_kind": "idle"},
                         {"id": "t1", "type": "task_report"}] + old[:1])
    (home / ".codec" / "shift_report_state.json").write_text('{"last_trigger_kind": "idle"}')
    assert lsg.watch_changes(before, lsg.watch_snapshot(home)) == []


def test_watch_list_ignores_the_owner_reading_his_inbox(tmp_path):
    """Marking entries read (and the inbox giving an id-less banner an id) is the
    owner's doing, not a test's: the run must not fail on it."""
    home = _home(tmp_path)
    manual = {"id": "m0", "type": "shift_report", "trigger_kind": "manual", "read": False}
    banner = {"type": "agent_update", "agent_id": "test_agent", "title": "x", "_post_ts": 1.0}
    _write_notifs(home, [manual, banner])
    before = lsg.watch_snapshot(home)
    _write_notifs(home, [dict(manual, read=True), dict(banner, id="auto_1", read=True)])
    assert lsg.watch_changes(before, lsg.watch_snapshot(home)) == []


# ── config.json reads (docs/TEST-CONFIG-ISOLATION-DESIGN.md) ─────────────────


def test_the_suite_config_is_temp_and_missing():
    import codec_config
    assert not _under_live(os.environ["CODEC_CONFIG_PATH"])
    assert not _under_live(codec_config.CONFIG_PATH)
    assert not os.path.exists(codec_config.CONFIG_PATH)  # each test starts with none


def test_guard_refuses_config_reads_and_only_those(tmp_path):
    g = lsg.Guard(tmp_path)
    for name in ("config.json", "config.json.bak"):
        with pytest.raises(lsg.LiveStateRefused):
            g.check_read("open for read", tmp_path / name)
    assert g.hits == [("open for read", "config.json")] * 2
    for name in ("notifications.json", "audit.log", "memory.db", "mcp_servers.json", "config.yaml"):
        assert g.check_read("open for read", tmp_path / name) is None, name
    assert g.check_read("open for read", tmp_path / "sub" / "config.json") is None  # other folder


@needs_owner_home
def test_installed_guard_refuses_reading_the_live_config():
    guard = lsg.ACTIVE
    assert guard is not None, "tests/conftest.py did not install the live-state guard"
    live = os.path.join(LIVE, "config.json")
    with guard.expected(), pytest.raises(lsg.LiveStateRefused):
        os.close(os.open(live, os.O_RDONLY))
    with guard.expected(), pytest.raises(lsg.LiveStateRefused):
        open(live).close()
    with guard.expected(), pytest.raises(lsg.LiveStateRefused):
        Path(live).read_text()
