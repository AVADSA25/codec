"""skills/claude_remote.py: find a Claude Code session by name and ask for Remote Control.
The app's records, the running processes and the app itself are faked."""
from __future__ import annotations

import importlib.util
import json
import os
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent


def _id(n):
    return f"local_{n:08d}-0000-0000-0000-000000000000"


@pytest.fixture
def mac(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("_skill_claude_remote", REPO / "skills" / "claude_remote.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    (tmp_path / "records").mkdir()
    (tmp_path / "live").mkdir()
    monkeypatch.setattr(mod, "RECORDS", str(tmp_path / "records" / "local_*.json"))
    monkeypatch.setattr(mod, "LIVE", str(tmp_path / "live" / "*.json"))
    monkeypatch.setattr(mod, "STATE", str(tmp_path / "state.json"))
    monkeypatch.setattr(mod, "WAIT_S", 0.05)
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    mod.opened = []
    monkeypatch.setattr(mod, "_open", mod.opened.append)

    def session(n, title, days=0, **extra):
        record = {"sessionId": _id(n), "title": title, "lastActivityAt": (time.time() - days * 86400 - n) * 1000}
        (tmp_path / "records" / f"{_id(n)}.json").write_text(json.dumps({**record, **extra}))

    def connect(n, pid=None):
        (tmp_path / "live" / f"{n}.json").write_text(json.dumps(
            {"pid": pid or os.getpid(), "hostSessionId": _id(n), "bridgeSessionId": "b"}))
    mod.session, mod.connect = session, connect
    return mod


def _requests(mod):
    return list(mod._read(mod.STATE).get("requests") or {})


def test_asks_for_the_named_session_and_reports_it_on(mac, monkeypatch):
    mac.session(1, "Image & video generation")
    mac.session(2, "Newsletter")
    monkeypatch.setattr(mac, "_open", lambda sid: mac.connect(1))   # the keeper turns it on
    said = mac.run("put the image and video session on remote control")
    assert said == "Image & video generation is on Remote Control. You can open it on your phone."
    assert _requests(mac) == [_id(1)]


def test_says_so_when_it_did_not_come_on(mac):
    mac.session(1, "Newsletter")
    assert "not on yet" in mac.run("turn on remote control for the newsletter")
    assert mac.opened == [_id(1)]


def test_already_on(mac):
    mac.session(1, "Newsletter")
    mac.connect(1)
    assert "already on" in mac.run("newsletter on remote control")
    assert mac.opened == [] and _requests(mac) == []


def test_a_link_of_a_dead_process_does_not_count(mac):
    mac.session(1, "Newsletter")
    mac.connect(1, pid=2 ** 22 + 1)
    assert mac._connected() == set()


def test_names(mac):
    mac.session(1, "Website")
    mac.session(2, "Website", days=2)
    mac.session(3, "Menu spring")
    mac.session(4, "Menu autumn")
    mac.session(5, "Brochure", previousTitles=["Leaflet print"])
    mac.session(6, "Old plan", isArchived=True)
    mac.session(7, "CODEC")

    def found(said):
        return [d["sessionId"] for d in mac._find(said, mac._sessions())]
    assert found("put my website session on remote control") == [_id(1)]      # newest of two
    assert found("menu on remote control") == [_id(3), _id(4)]                # asks which
    assert found("put the leaflet session on remote control") == [_id(5)]     # an earlier name
    assert found("put old plan on remote control") == []                      # archived
    assert found("hey codec, put the menu spring one on remote control")[0] == _id(3)
    assert found("put the codec session on remote control") == [_id(7)]
    assert found("enable remote control") == []
    assert mac.run("menu on remote control") == "Which one: Menu spring, or Menu autumn?"


def test_never_turns_it_off_and_ignores_other_talk(mac):
    mac.session(1, "Newsletter")
    assert "only turn Remote Control on" in mac.run("turn off remote control for the newsletter")
    assert mac.run("what is the weather") is None
    assert _requests(mac) == []


def test_due_lists_requests_then_sessions_that_lost_it(mac):
    mac.session(1, "Asked for")
    mac.session(2, "Lost it", remoteControlUserEnabled=True)
    mac.session(3, "Still on", remoteControlUserEnabled=True)
    mac.connect(3)
    mac.session(4, "Too old", days=8, remoteControlUserEnabled=True)
    mac.session(5, "From the phone", remoteControlUserEnabled=True, remoteControlSpawn=True)
    mac.session(6, "Scheduled run", remoteControlUserEnabled=True, scheduledTaskId="t")
    mac.session(7, "Turned off by the owner", remoteControlUserEnabled=False)
    mac._request(_id(1))
    assert [(r["title"], r["why"]) for r in mac.due()] == [("Asked for", "asked"), ("Lost it", "was_on")]
    mac.connect(1)
    mac.due()
    assert _requests(mac) == []   # served


def test_start_opens_only_a_session_that_is_not_running(mac, monkeypatch):
    mac.session(1, "Newsletter")
    assert mac.start(_id(1)) is False and mac.opened == [_id(1)]
    mac.connect(1)
    assert mac.start(_id(1)) is True and mac.opened == [_id(1)]
    assert mac.start("local_x; rm") is False and mac.opened == [_id(1)]


def test_old_request_is_dropped(mac):
    mac.session(1, "Newsletter")
    mac._request(_id(1))
    assert mac.due(now=time.time() + 2 * 86400) == []


def test_wait_hands_a_refused_request_over_once(mac, monkeypatch):
    mac.session(1, "Newsletter")
    mac._request(_id(1))
    assert [r["title"] for r in mac.wait()] == ["Newsletter"]

    def a_newer_waiter(_s):   # wait() went to sleep: the open request did not end it again
        with open(mac.STATE) as f:
            state = json.load(f)
        with open(mac.STATE, "w") as f:
            json.dump(dict(state, watcher=-1), f)
    monkeypatch.setattr(mac.time, "sleep", a_newer_waiter)
    assert mac.wait() == []
    assert [r["why"] for r in mac.due()] == ["asked"]   # still open for the next keeper run
    mac._request(_id(1))                                 # asked again: served again
    assert [r["title"] for r in mac.wait()] == ["Newsletter"]


def test_wait_returns_the_request_and_yields_to_a_newer_waiter(mac, monkeypatch):
    mac.session(1, "Newsletter")
    mac._request(_id(1))
    assert [r["title"] for r in mac.wait()] == ["Newsletter"]
    mac.connect(1)

    def newer(_s):
        mac._change(lambda state: {**state, "watcher": -1})
    monkeypatch.setattr(mac.time, "sleep", newer)
    assert mac.wait() == []


def test_stays_on_this_mac(mac):
    from routes.chat import CHAT_SKILL_ALLOWLIST
    assert mac.SKILL_MCP_EXPOSE is False and "claude_remote" in CHAT_SKILL_ALLOWLIST
