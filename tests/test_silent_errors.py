"""Errors that used to be hidden (23 Dec 2026): a failed safety check that let the action through,
a "saved" that was not saved, an empty result that was really a file that could not be read."""
import asyncio
import json
import os
import runpy
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from platform_twins import WINDOWS

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "skills"))


def _boom(*a, **k):
    raise RuntimeError("test")


# ── a check that fails must not let the action through ──

def test_destructive_check_that_fails_counts_as_destructive():
    import codec_consent
    assert codec_consent.is_destructive_skill("my_skill", registry=SimpleNamespace(get_destructive=_boom)) is True


def test_vibe_check_that_fails_holds_the_restart(monkeypatch, tmp_path):
    import codec_model_guard as g
    monkeypatch.setattr(g, "VOICE_MARKER", str(tmp_path / "none"))
    monkeypatch.setitem(sys.modules, "codec_vibe_agent", SimpleNamespace(live_run=_boom))
    assert g.work_holds() == ["vibe_run"]
    monkeypatch.setitem(sys.modules, "codec_vibe_agent", SimpleNamespace(live_run=lambda: None))
    assert g.work_holds() == []


def test_damaged_config_does_not_switch_two_step_login_off(monkeypatch, tmp_path):
    import routes._shared as shared
    cfg = tmp_path / "config.json"
    monkeypatch.setattr(shared, "config_path", lambda: str(cfg))
    monkeypatch.setattr(shared, "_totp_last_read", False)
    assert shared._is_totp_enabled() is False            # no file: never set up
    cfg.write_text(json.dumps({"totp_secret": "TESTSECRET"}))
    assert shared._is_totp_enabled() is True
    cfg.write_text("{damaged")
    assert shared._is_totp_enabled() is True
    cfg.write_text(json.dumps({"totp_secret": "TESTSECRET", "totp_disabled": True}))
    assert shared._is_totp_enabled() is False


def test_two_step_login_off_is_not_reported_when_settings_cannot_be_read(monkeypatch, tmp_path):
    pytest.importorskip("pyotp")
    import routes.auth as auth
    cfg = tmp_path / "config.json"
    cfg.write_text("{damaged")
    monkeypatch.setattr(auth, "config_path", lambda: str(cfg))
    monkeypatch.setattr(auth, "_verify_biometric_session", lambda r: True)

    async def body():
        return {"code": "123456"}
    r = asyncio.run(auth.totp_disable(SimpleNamespace(json=body)))
    assert r.status_code == 500


def test_unreadable_protected_list_restarts_nothing(monkeypatch, tmp_path):
    import pm2_control
    cfg = tmp_path / "config.json"
    cfg.write_text("{damaged")
    monkeypatch.setattr(pm2_control, "config_path", lambda: str(cfg))
    monkeypatch.setattr(pm2_control.subprocess, "run", _boom)
    assert "can't read your list" in pm2_control.run("restart my-service")
    cfg.write_text(json.dumps({"pm2_protected_services": ["my-service"]}))
    assert "protected service" in pm2_control.run("restart my-service")


# ── "saved" is said only when it is saved ──

def test_provider_key_that_is_not_saved_is_an_error(monkeypatch, tmp_path):
    import codec_keychain
    import codec_setup
    cfg = tmp_path / "config.json"
    cfg.write_text("{}")
    monkeypatch.setattr(codec_setup, "config_path", lambda: str(cfg))
    monkeypatch.setattr(codec_keychain, "keychain_set", lambda k, v: False)
    r = codec_setup.set_provider("custom", base_url="http://127.0.0.1:1/v1", model="m", api_key="test-key")
    store = "protected storage of Windows" if WINDOWS else "Keychain"
    assert r["ok"] is False and store in r["error"] and "test-key" not in r["error"]
    assert cfg.read_text() == "{}"


@pytest.mark.parametrize("code,said", [(0, "Saved to Apple Notes"), (1, "Apple Notes failed")])
def test_save_quick_action_tells_the_truth(monkeypatch, tmp_path, code, said):
    import codec_overlays
    shown, real, long_text = [], os.path.expanduser, "my text " * 1000 + "the end"
    scripts = []
    monkeypatch.setattr(os.path, "expanduser",
                        lambda p: str(tmp_path / "saved_notes.txt") if p == "~/.codec/saved_notes.txt" else real(p))
    monkeypatch.setattr(codec_overlays, "show_overlay", lambda text, **k: shown.append(text))
    monkeypatch.setattr(sys, "argv", ["codec_textassist.py", "save"])
    monkeypatch.setattr(subprocess, "run", lambda cmd, **k: scripts.append(cmd[-1]) or SimpleNamespace(
        stdout=long_text, returncode=0 if cmd[0] == "pbpaste" else code))
    with pytest.raises(SystemExit):
        runpy.run_path(str(REPO / "codec_textassist.py"))
    assert said in shown[-1]
    # The whole selection, in both places (it used to stop at 2,000 characters).
    assert long_text in (tmp_path / "saved_notes.txt").read_text()
    assert any("make new note" in s and long_text in s for s in scripts)


def test_memory_save_says_when_the_fact_was_not_filed(monkeypatch):
    import codec_memory
    import codec_memory_upgrade
    import memory_save
    monkeypatch.setattr(codec_memory, "CodecMemory", lambda: SimpleNamespace(save=lambda *a, **k: 7))
    monkeypatch.setattr(codec_memory_upgrade, "store_fact", _boom)
    out = memory_save.run("remember that the test colour is blue")
    assert "id=7" in out and "not in the facts list" in out


def test_change_never_writes_over_an_entity_file_it_cannot_read(monkeypatch, tmp_path):
    import codec_memory_upgrade as cmu
    path = tmp_path / "entity_map.json"
    path.write_text('{"Test Company": "TC",}')          # a comma too many, typed by hand
    monkeypatch.setattr(cmu, "ENTITY_MAP_PATH", str(path))
    for change in (lambda: cmu.add_entity("A", "B"), lambda: cmu.remove_entity("A")):
        with pytest.raises(ValueError):
            change()
    assert path.read_text() == '{"Test Company": "TC",}'
    path.write_text('{"Test Company": "TC"}')
    assert cmu.add_entity("A", "B") == {"Test Company": "TC", "A": "B"}


# ── "nothing" is said only when there is nothing ──

def test_memory_search_names_the_store_it_could_not_read(monkeypatch, tmp_path):
    import codec_memory
    import memory_search
    monkeypatch.setattr(codec_memory, "CodecMemory", _boom)
    monkeypatch.setattr(memory_search, "QCHAT_DB", str(tmp_path / "none.db"))
    broken = tmp_path / "vibe.db"
    broken.write_text("this is not a database, only text that is long enough")
    monkeypatch.setattr(memory_search, "VIBE_DB", str(broken))
    out = memory_search.run("search memory for blue boats")
    assert out.startswith("Nothing found") and "could not read: voice, vibe" in out


def test_large_memory_database_reaches_the_owner(monkeypatch, tmp_path):
    import codec_alerts
    import codec_heartbeat as hb
    import sqlite3
    db = tmp_path / "memory.db"
    with sqlite3.connect(db) as con:
        con.execute("CREATE TABLE conversations (id INTEGER PRIMARY KEY, session_id TEXT, timestamp TEXT)")
    monkeypatch.setattr(hb, "DB_PATH", str(db))
    sent = []
    monkeypatch.setattr(codec_alerts, "alert_once", lambda key, level, msg, **k: sent.append((key, level)))
    monkeypatch.setattr(codec_alerts, "alert_resolved", lambda key, msg: sent.append((key, "resolved")))
    hb.check_memory_stats()
    monkeypatch.setattr(hb.os.path, "getsize", lambda p: 101 * 1024 * 1024)
    hb.check_memory_stats()
    assert sent == [("memory_db_large", "resolved"), ("memory_db_large", "warning")]
