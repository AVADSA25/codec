"""codec_service_watchdog: a dead service is restarted once, everything else is left alone.
PM2 and the network are faked; conftest keeps the watchdog off for every other test."""
from __future__ import annotations

import contextlib
import types

import pytest

import codec_alerts
import codec_models
import codec_service_watchdog as w


@pytest.fixture
def live(monkeypatch, tmp_path):
    """A PM2 fleet whose ports answer as `state[service]` says. `live.calls`: the PM2 commands."""
    s = types.SimpleNamespace(calls=[], alerts=[], state={k: "up" for k in w.SERVICES}, status="online",
                              loading=False, paused=False, switch_free=True, after_restart="up", kind="pm2")
    ports = {"8083": "llm", "8084": "stt", "8085": "tts", "8091": "mcp"}

    def of(url):
        return s.state[next(v for k, v in ports.items() if k in url)]

    def pm2(args, timeout):
        s.calls.append(args)
        if args[0] == "restart":
            service = next(k for k, v in w.SERVICES.items() if v[1] == args[1])
            s.state[service] = s.after_restart
        return types.SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setenv("SERVICE_WATCHDOG_ENABLED", "true")
    monkeypatch.setattr(w, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(w, "STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setattr(w, "LOCK_PATH", str(tmp_path / "lock"))
    monkeypatch.setattr(w, "_pm2_run", pm2)
    monkeypatch.setattr(w, "_pm2_list", lambda: [
        {"name": v[1], "pm2_env": {"status": s.status}} for v in w.SERVICES.values()])
    monkeypatch.setattr(w.time, "sleep", lambda n: None)
    monkeypatch.setattr(codec_alerts, "_load_config", lambda: {})
    monkeypatch.setattr(codec_alerts, "_check_service", lambda url, timeout=5: of(url) == "up")
    monkeypatch.setattr(codec_alerts, "_is_listening", lambda url: of(url) != "down")
    monkeypatch.setattr(codec_alerts, "_model_paused", lambda: s.paused)
    monkeypatch.setattr(codec_alerts, "alert_once", lambda *a: s.alerts.append(a))
    monkeypatch.setattr(codec_alerts, "alert_resolved", lambda *a: None)
    monkeypatch.setattr(codec_models, "_supervisor_kind", lambda cfg: s.kind)
    monkeypatch.setattr(codec_models, "pm2_app_loading", lambda procs, name: s.loading)
    monkeypatch.setattr(codec_models, "_switch_lock",
                        lambda blocking=True: contextlib.nullcontext(s.switch_free))
    return s


def test_ports_are_the_real_ones():
    assert {v[1]: w._url(k, {}) for k, v in w.SERVICES.items()} == {
        "qwen3.6": "http://localhost:8083", "whisper-stt": "http://localhost:8084",
        "kokoro-82m": "http://localhost:8085", "codec-mcp-http": "http://127.0.0.1:8091"}


def test_cloud_or_switched_off_service_is_not_watched():
    assert w._url("llm", {"llm_base_url": "https://api.example.com/v1"}) is None
    assert w._url("tts", {"tts_url": ""}) is None


def test_healthy_fleet_is_left_alone(live):
    for n in range(12):
        w.tick(n, {})
    assert live.calls == []


def test_models_every_60_seconds_and_bridge_every_10(live, monkeypatch):
    seen = []
    monkeypatch.setattr(w, "check", lambda service, url: seen.append(service) or "up")
    for n in range(6):
        w.tick(n, {})
    assert w.TICK_S == 10
    assert seen.count("mcp") == 6 and [seen.count(s) for s in w.MODEL_SERVICES] == [1, 1, 1]


@pytest.mark.parametrize("service", list(w.SERVICES))
def test_dead_service_is_restarted_once(live, service):
    live.state[service] = "down"
    for n in range(0, 12, 6):
        w.tick(n, {})
    assert live.calls == [["restart", w.SERVICES[service][1]]]


def test_restart_writes_a_log_line_with_the_port(live, caplog):
    live.state["stt"] = "down"
    with caplog.at_level("INFO"):
        w.tick(0, {})
    assert "port 8084 (whisper-stt) down: pm2 restart restarted" in caplog.text


@pytest.mark.parametrize("set_up, reason", [
    ({"status": "stopped"}, "stopped_by_owner"), ({"loading": True}, "starting"),
    ({"paused": True}, "paused_for_image_job"), ({"switch_free": False}, "model_switch"),
    ({"kind": "launchd"}, "not_pm2")])
def test_left_alone(live, set_up, reason):
    live.state["llm"] = "down"
    vars(live).update(set_up)
    assert w.restart("llm", "http://localhost:8083", "down") == reason
    assert live.calls == []


def test_slow_model_is_reported_and_never_restarted(live):
    live.state["llm"] = "slow"
    misses = {}
    for n in range(0, 6 * 15, 6):
        w.tick(n, misses)
    assert live.calls == [] and len(live.alerts) == 1


def test_bridge_silent_for_a_minute_is_restarted(live):
    live.state["mcp"] = "slow"
    misses = {}
    for n in range(1, 6):
        w.tick(n, misses)
    assert live.calls == []
    w.tick(7, misses)
    assert live.calls == [["restart", "codec-mcp-http"]]


def test_three_restarts_an_hour_then_an_alert(live):
    live.state["tts"] = live.after_restart = "down"
    results = [w.restart("tts", "http://localhost:8085", "down") for _ in range(5)]
    assert results == ["restarted"] * 3 + ["budget"] * 2
    assert live.alerts and live.alerts[0][1] == "critical"


def test_only_one_process_restarts(live):
    live.state["tts"] = "down"
    with w._one_restart() as mine:
        assert mine and w.restart("tts", "http://localhost:8085", "down") == "restart_in_progress"
    assert live.calls == []


def test_skill_check(live):
    assert w.ensure_up("llm") is None and live.calls == []
    live.state["llm"] = "down"
    assert w.ensure_up("llm") is None   # restarted and back within the 3 s
    assert live.calls == [["restart", "qwen3.6"]]
    live.state["llm"] = live.after_restart = "down"
    assert "is starting again" in w.ensure_up("llm")
    live.paused = True
    assert "image" in w.ensure_up("llm")


def test_skill_check_changes_nothing_without_pm2(live):
    live.state["llm"], live.kind = "down", "launchd"
    assert w.ensure_up("llm") is None


def test_kill_switch(live, monkeypatch):
    live.state["llm"] = "down"
    monkeypatch.setenv("SERVICE_WATCHDOG_ENABLED", "false")
    assert w.ensure_up("llm") is None and live.calls == []
