"""Windows: everything that asks about CODEC's services (docs/WINDOWS-PORT-DESIGN.md, sections 4 to 6).

The heartbeat, the owner alerts, the model switch, the model guard, the service watchdog, the Cookbook, the service and
model skills and the Cortex and Connections pages ask CODEC's own supervisor there. They start no program of the Mac and
say in one sentence what is not there yet.

The supervisor and the desktop helper are stand-ins, so these tests run on the Mac and on Windows, end no service and
read nothing under ~/.codec. The one at the end reads the real computer and runs on Windows only.
"""
from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import logging
import os
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import codec_alerts
import codec_audit
import codec_cloud_models
import codec_config
import codec_heartbeat
import codec_model_guard
import codec_models
import codec_portable
import codec_service_watchdog
import codec_win
import codec_win_supervisor
from codec_cookbook import offer, probe, serve
from platform_twins import windows_only
from routes import connections, cortex
from routes import models as models_route

REPO = Path(__file__).resolve().parent.parent
DASHBOARD = "http://localhost:8090/api/health"
OLLAMA = "http://127.0.0.1:11434/v1"
OUTSIDE = "https://models.example.com/v1"
NO_COOKBOOK = "Starting local models from the Cookbook is not available on Windows yet."


def _load(path):
    """A private copy of a module, as it ships."""
    spec = importlib.util.spec_from_file_location("_win_callers_" + Path(path).stem, REPO / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _app(name, status="online", restarts=0, up_s=3600):
    return {"name": name, "pid": 4242, "pm2_env": {"status": status, "autorestart": True, "restart_time": restarts,
                                                   "pm_uptime": int((time.time() - up_s) * 1000)}}


def _client(module):
    app = FastAPI()
    app.include_router(module.router)
    return TestClient(app)


@pytest.fixture
def pc(monkeypatch, tmp_path):
    """CODEC on Windows, on a computer where the owner also installed PM2 himself.

    No program may be started. The code under test catches a failed start, so every try is written down here and
    looked at when the test is over."""
    w = SimpleNamespace(apps=[], logs={}, asked_logs=[], restarted=[], restart_works=True, notices=[], events=[],
                        programs=[], probes=[], answers=set())
    config = tmp_path / "config.json"

    def setup(**values):
        config.write_text(json.dumps(values), encoding="utf-8")

    def tail(name, lines=30):
        w.asked_logs.append(name)
        if name not in w.logs:
            raise FileNotFoundError(name)
        return "\n".join(w.logs[name].splitlines()[-lines:])

    def started(*args, **kwargs):
        w.programs.append(args or kwargs)
        raise FileNotFoundError(2, "not on this computer")

    def answers(url, timeout=5):
        w.probes.append(url)
        return url in w.answers

    w.setup, w.config = setup, lambda: json.loads(config.read_text(encoding="utf-8"))
    monkeypatch.setattr(codec_portable, "WINDOWS", True)
    monkeypatch.setattr(codec_config, "CONFIG_PATH", str(config))
    expanduser = os.path.expanduser
    monkeypatch.setattr(os.path, "expanduser",
                        lambda p: str(tmp_path / "home" / p[2:]) if str(p).startswith("~/") else expanduser(p))
    monkeypatch.setattr(codec_win_supervisor, "jlist", lambda: list(w.apps))
    monkeypatch.setattr(codec_win_supervisor, "restart",
                        lambda name, wait_s=30.0: w.restarted.append(name) or w.restart_works)
    monkeypatch.setattr(codec_win_supervisor, "tail", tail)
    for name in ("stop", "start"):
        monkeypatch.setattr(codec_win_supervisor, name, lambda *a, **k: pytest.fail("nothing here stops or starts a service"))
    monkeypatch.setattr(codec_win, "notify", lambda title, text: w.notices.append((title, text)) or True)
    monkeypatch.setattr(codec_win, "memory", lambda: (6 * 2 ** 30, 16 * 2 ** 30))
    monkeypatch.setattr(codec_win, "computer", lambda: {"model": "Laptop", "processor": "Some CPU"})
    for name in ("run", "Popen", "check_output"):
        monkeypatch.setattr(subprocess, name, started)
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: str(tmp_path / f"{name}.cmd"))
    shipped = _load("codec_alerts.py")      # conftest switches the banner and the restart off in the shared module
    for name in ("_send_macos_notification", "_try_restart"):
        monkeypatch.setattr(codec_alerts, name, getattr(shipped, name))
    monkeypatch.setattr(codec_alerts, "ALERT_STATE_PATH", str(tmp_path / "alert_state.json"))
    monkeypatch.setattr(codec_alerts, "ALERTS_SENT_PATH", str(tmp_path / "alerts_sent.json"))
    monkeypatch.setattr(codec_alerts, "_check_service", answers)
    monkeypatch.setattr(codec_alerts, "_is_listening", lambda url, timeout=2: url in w.answers)
    monkeypatch.setattr(codec_alerts.time, "sleep", lambda s: None)
    monkeypatch.setattr(codec_heartbeat, "_RESTART_STATE_PATH", str(tmp_path / "restarts.json"))
    monkeypatch.setattr(codec_heartbeat, "MEMORY_STATE_PATH", str(tmp_path / "memory.json"))
    monkeypatch.setattr(codec_heartbeat, "_AUTO_PULL_LOG", str(tmp_path / "auto_pull.log"))
    monkeypatch.setattr(codec_models, "HF_CACHE", str(tmp_path / "hub"))
    monkeypatch.setattr(codec_models, "_SWITCH_LOCK_PATH", str(tmp_path / "switch.lock"))
    monkeypatch.setattr(codec_models, "_image_busy", lambda: None)
    monkeypatch.setattr(cortex, "_ANSWERED", {})
    for module, name in ((codec_audit, "log_event"), (codec_audit, "audit"), (codec_heartbeat, "log_event"),
                         (cortex, "log_event")):
        monkeypatch.setattr(module, name, lambda *a, **k: w.events.append(a[0] if a else k.get("event")))
    monkeypatch.setenv("MODEL_GUARD_ENABLED", "true")
    monkeypatch.setenv("SERVICE_WATCHDOG_ENABLED", "true")
    for cached in (probe.chip, probe.unified_total_gb):
        cached.cache_clear()
    yield w
    for cached in (probe.chip, probe.unified_total_gb):
        cached.cache_clear()
    assert w.programs == [], "a program of the Mac was started"


# ── the heartbeat ────────────────────────────────────────────────────────────

def test_the_heartbeat_reads_the_supervisors_list(pc):
    pc.apps = [_app("codec-dashboard"), _app("codec-telegram", "stopped")]
    assert codec_heartbeat._pm2_jlist() == pc.apps
    assert codec_heartbeat._logs_hint("codec-telegram") == r"its log ~\.codec\logs\codec-telegram.log"


def test_the_health_check_asks_only_for_what_runs_there(pc, monkeypatch):
    asked = []
    monkeypatch.setattr(codec_heartbeat.requests, "get",
                        lambda url, timeout: asked.append(url) or SimpleNamespace(status_code=200))
    codec_heartbeat.check_system_health([_app("codec-dashboard"), _app("codec-observer")])
    assert asked == ["http://localhost:8090/"]
    codec_heartbeat.check_system_health([_app("qwen3.6")])      # a later stage: a model server CODEC runs itself
    assert sorted(asked[1:]) == ["http://localhost:8083/v1/models", "http://localhost:8090/"]
    assert pc.events == [], "no service_down for a server that is not there"


def test_a_crash_loop_is_one_alert_in_plain_words(pc):
    check = codec_heartbeat.check_pm2_restart_storms
    assert check([_app("codec-telegram", restarts=1), _app("codec-observer", restarts=1)]) == []
    procs = [_app("codec-telegram", restarts=21), _app("codec-observer", "errored", restarts=21)]
    assert check(procs) == [("codec-telegram", 20)], "check_errored_codec_apps speaks for the errored one"
    assert pc.notices == [("CODEC Alert", "CODEC ALERT: codec-telegram restarted 20 times since the last check (21 in "
                           r"all). It probably keeps crashing: check its log ~\.codec\logs\codec-telegram.log.")]


def test_a_service_that_gave_up_is_back_only_when_it_stays(pc):
    check = codec_heartbeat.check_errored_codec_apps
    assert check([_app("codec-observer", "errored")]) == ["codec-observer"]
    assert check([_app("codec-observer", "errored")]) == ["codec-observer"]
    assert pc.notices == [("CODEC Alert", "CODEC ALERT: codec-observer keeps crashing. CODEC tries it again every 5 "
                           r"minutes. It needs a look (its log ~\.codec\logs\codec-observer.log).")]
    check([_app("codec-observer", up_s=20)])
    assert len(pc.notices) == 1, "20 seconds may be one of the tries"
    check([_app("codec-observer", up_s=1200)])
    assert pc.notices[1:] == [("CODEC Alert", "CODEC RECOVERED: codec-observer is running again.")]


def test_the_daily_line_names_nothing_that_is_not_there(pc, tmp_path):
    apps = [_app("codec-dashboard"), _app("codec-observer", "errored"), _app("codec-telegram", "stopped")]
    line = codec_heartbeat.daily_status_text(apps)
    assert ": 1/2 apps online, " in line and "auto-pull" not in line and line.endswith("no open problems.")
    (tmp_path / "auto_pull.log").write_text("2026-12-01 06:00 outcome=up_to_date\n", encoding="utf-8")
    assert "auto-pull " in codec_heartbeat.daily_status_text(apps), "who runs the script there still sees it"


def test_the_memory_check_has_no_figure_and_no_alert(pc):
    for _ in range(3):
        reading = codec_heartbeat.memory_check([_app("qwen3.6")])
    assert (reading["level"], reading["swap"], reading["model_footprint"], reading["free_pct"]) == (
        "unknown", "unknown", "unknown", None)
    assert codec_heartbeat.memory_status()["level"] == "unknown" and pc.notices == []


def test_an_alert_the_owner_set_up_is_a_windows_notification(pc, tmp_path):
    pc.setup(heartbeat_alerts=[{"type": "disk_usage", "name": "Disk", "threshold_pct": 0}])
    (tmp_path / "home" / ".codec").mkdir(parents=True)
    text, = codec_heartbeat.check_alerts()
    assert text.startswith("Disk: ") and pc.notices == [("CODEC Alert", text)]
    inbox = json.loads((tmp_path / "home" / ".codec" / "notifications.json").read_text(encoding="utf-8"))
    assert [n["body"] for n in inbox] == [text]


# ── the owner alerts ─────────────────────────────────────────────────────────

def test_no_alert_and_no_restart_for_servers_that_are_not_there(pc):
    pc.answers = {DASHBOARD}
    pc.apps = [_app("codec-dashboard"), _app("codec-observer")]
    for _ in range(3):
        codec_alerts.check_services_and_alert(pc.apps)
    assert set(pc.probes) == {DASHBOARD}, "no model, speech or voice server"
    assert (pc.notices, pc.restarted) == ([], [])
    pc.setup(llm_base_url=OUTSIDE, llm_model="big")
    codec_alerts.check_services_and_alert(pc.apps)
    assert set(pc.probes) == {DASHBOARD}, "an address outside is not CODEC's to watch"


def test_a_model_program_that_is_off_is_one_plain_alert_and_no_restart(pc):
    pc.setup(llm_base_url=OLLAMA + "/", llm_model="qwen3:8b")
    pc.answers = {DASHBOARD}
    for _ in range(3):
        codec_alerts.check_services_and_alert([_app("codec-dashboard")])
    assert pc.notices == [("CODEC Alert", "CODEC ALERT: the program that runs your chat model on this PC (for example "
                           "Ollama) does not answer. CODEC cannot use that model until you start it again.")]
    assert pc.restarted == [] and OLLAMA + "/models" in pc.probes
    pc.answers.add(OLLAMA + "/models")
    codec_alerts.check_services_and_alert([_app("codec-dashboard")])
    assert len(pc.notices) == 2 and "CODEC RECOVERED: Chat model is back online." in pc.notices[1][1]


def test_the_dashboard_is_still_watched_and_restarted(pc):
    codec_alerts.check_services_and_alert([_app("codec-dashboard")])
    assert pc.restarted == ["codec-dashboard"] and pc.notices == []
    codec_alerts.check_services_and_alert([_app("codec-dashboard")])
    assert pc.restarted == ["codec-dashboard"], "at most one restart in 5 minutes"
    assert len(pc.notices) == 1 and "Dashboard is not responding" in pc.notices[0][1]


# ── choosing a model ─────────────────────────────────────────────────────────

def test_another_model_of_the_same_server_needs_no_restart(pc, monkeypatch):
    pc.setup(llm_base_url=OLLAMA, llm_model="qwen3:8b", extra_models=[{"id": "gemma3:12b", "label": "Gemma"}])
    asked = []

    def urlopen(req, timeout=None):
        asked.append((req.full_url, json.loads(req.data)["model"]))
        return io.BytesIO(b"{}")
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    answer = codec_models.set_active("gemma3:12b")
    assert answer["ok"] and answer["changed"] and answer["restarted"] is False
    assert asked == [(OLLAMA + "/chat/completions", "gemma3:12b")] and pc.config()["llm_model"] == "gemma3:12b"


def test_a_switch_that_fails_goes_back_to_the_model_that_answers(pc, monkeypatch):
    pc.setup(llm_base_url=OLLAMA, llm_model="qwen3:8b", extra_models=[{"id": "gemma3:12b"}])

    def urlopen(req, timeout=None):
        if json.loads(req.data)["model"] != "qwen3:8b":
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", None, io.BytesIO(b"model not found"))
        return io.BytesIO(b"{}")
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    answer = codec_models.set_active("gemma3:12b")
    assert answer["ok"] is False and answer["reverted"] is True and "model not found" in answer["error"]
    assert answer["active"] == pc.config()["llm_model"] == "qwen3:8b"


def test_a_mac_model_is_refused_before_anything_changes(pc):
    pc.setup(llm_base_url=OLLAMA, llm_model="qwen3:8b", extra_models=[
        {"id": "mlx-community/Some-Model-4bit"}, {"id": "someone/other", "engine": "splash"}])
    before = pc.config()
    for mac_model in ("mlx-community/Some-Model-4bit", "someone/other"):
        assert codec_models.set_active(mac_model) == {
            "ok": False, "active": "qwen3:8b",
            "error": "This model runs only on a Mac: enter the server address and the name of another model in "
                     "Settings, under Language model."}
    assert pc.config() == before


def test_a_mac_model_is_refused_on_the_way_back_from_a_cloud_model_too(pc):
    pc.setup(llm_base_url=OUTSIDE, llm_model="cloud-pro", llm_local_restore={"llm_base_url": OLLAMA, "llm_model": "qwen3:8b"},
             extra_models=[{"id": "cloud-pro", "base_url": OUTSIDE}, {"id": "mlx-community/Some-Model-4bit"}])
    before = pc.config()
    answer = codec_models.set_active("mlx-community/Some-Model-4bit")
    assert answer["ok"] is False and "runs only on a Mac" in answer["error"]
    assert pc.config() == before


def test_a_mac_on_the_network_may_serve_a_mac_model(pc, monkeypatch):
    mac = "http://192.0.2.10:8083/v1"
    pc.setup(llm_base_url=mac, llm_model="mlx-community/One-4bit", extra_models=[{"id": "mlx-community/Two-4bit"}])
    monkeypatch.setattr(codec_cloud_models, "probe", lambda entry, timeout: (True, entry["base_url"] + " answered"))
    answer = codec_models.set_active("mlx-community/Two-4bit")
    assert answer["ok"] and answer["restarted"] is False and answer["detail"] == mac + " answered"
    assert pc.config()["llm_model"] == "mlx-community/Two-4bit"


def test_the_owners_own_address_is_asked_with_its_key(pc, monkeypatch):
    pc.setup(llm_base_url=OUTSIDE, llm_model="big", extra_models=[{"id": "small"}])
    asked = []
    monkeypatch.setattr(codec_cloud_models, "probe",
                        lambda entry, timeout: asked.append((entry, timeout)) or (True, "answered in 0.4s"))
    assert codec_models.set_active("small")["ok"]
    assert asked == [({"id": "small", "base_url": OUTSIDE}, 30.0)]


def test_nothing_is_in_use_before_the_owner_names_a_model(pc):
    pc.setup()
    assert codec_models.list_models() == {"active": "", "models": []}
    pc.setup(llm_base_url=OLLAMA, llm_model="C:\\models\\some-model-7b.gguf")
    model, = codec_models.list_models()["models"]
    assert (model["label"], model["active"]) == ("some model 7b.gguf", True)
    assert codec_models.research_model("35b") == codec_models.research_model("27b") == "C:\\models\\some-model-7b.gguf"
    with pytest.raises(KeyError):
        codec_models.research_model("70b")


def test_there_is_no_model_server_to_restart_pause_or_wait_for(pc, monkeypatch):
    pc.setup(llm_base_url=OLLAMA, llm_model="qwen3:8b")
    assert codec_models.restart_for_switch()[0] is False
    assert codec_models.pause_local_server() == (False, "windows: CODEC runs no model server of its own there", 0.0)
    assert codec_models.local_server_online() is False and codec_models._server_loading({}) is False

    def not_found(req, timeout=None):       # what Ollama answers to /codec/sleep
        raise urllib.error.HTTPError(req.full_url, 404, "not found", {}, None)
    monkeypatch.setattr(urllib.request, "urlopen", not_found)
    assert codec_models.sleep_local_model()[0] == "unsupported"


# ── the two watchers of the Mac's model server ───────────────────────────────

def test_the_model_guard_says_it_has_nothing_to_guard(pc, monkeypatch, caplog):
    monkeypatch.setattr(codec_model_guard, "FIRST_TICK_DELAY_S", 0)
    caplog.set_level(logging.INFO, logger="codec_model_guard")
    state = {"running": False}
    asyncio.run(asyncio.wait_for(codec_model_guard.run_loop(state), 20))
    note = "CODEC runs no model server of its own on Windows yet, so there is nothing to guard."
    assert state == {"running": False, "note": note} and codec_model_guard.status() == {"note": note}
    assert caplog.text.count(note) == 1, "one line, not one a minute"


def test_the_service_watchdog_does_nothing(pc):
    assert codec_service_watchdog.enabled() is False
    assert [codec_service_watchdog.ensure_up(s) for s in ("llm", "stt", "tts")] == [None, None, None]
    codec_service_watchdog.run_daemon()     # comes back at once
    assert pc.probes == []


# ── the Cookbook ─────────────────────────────────────────────────────────────

def test_the_cookbook_starts_nothing_and_says_so(pc):
    pc.setup(llm_base_url=OLLAMA, llm_model="qwen3:8b")
    entry = {"id": "some-model", "hf_repo": "org/some-model", "size_gb": 1}
    assert serve.launch(entry) == {"status": "error", "reason": NO_COOKBOOK}
    client = _client(models_route)
    fit = client.get("/api/models/fit").json()
    assert (fit["best"], fit["others"], fit["upgrade"], fit["active"]) == (None, [], False, "qwen3:8b")
    assert fit["unavailable"] == NO_COOKBOOK and 17 < fit["ram_gb"] < 17.3
    for path in ("/api/models/fit/download", "/api/models/fit/use"):
        r = client.post(path, json={"id": "qwen3-30b-a3b"})
        assert (r.status_code, r.json()) == (409, {"ok": False, "error": NO_COOKBOOK})


def test_the_offer_has_the_same_fields_as_on_the_mac(pc, monkeypatch):
    windows = offer.build(total_gb=64, resident_gb=0, entries=[])
    monkeypatch.setattr(probe, "unavailable", lambda: "")
    mac = offer.build(total_gb=64, resident_gb=0, entries=[])
    assert list(windows) == [*mac, "unavailable"]


@pytest.mark.parametrize("name, task", [("download", "cookbook download qwen3-30b-a3b"), ("list", "cookbook list"),
                                        ("recommend", "cookbook recommend"), ("serve", "cookbook serve qwen3-30b-a3b"),
                                        ("stop", "cookbook stop 8110 confirm")])
def test_a_cookbook_skill_answers_with_the_sentence(pc, name, task):
    assert _load(f"skills/cookbook_{name}.py").run(task) == NO_COOKBOOK


def test_the_scan_still_reads_the_computer(pc, monkeypatch):
    scan = _load("skills/cookbook_scan.py")
    assert scan.run("cookbook scan") == f"This PC: Some CPU, 16.0 GB of memory, 10.0 GB free.\n{NO_COOKBOOK}"
    monkeypatch.setattr(codec_win, "memory", lambda: (0, 0))
    monkeypatch.setattr(codec_win, "computer", dict)
    for cached in (probe.chip, probe.unified_total_gb):
        cached.cache_clear()
    assert scan.run("cookbook scan") == f"This PC: processor unknown, memory unknown.\n{NO_COOKBOOK}"


# ── the skills ───────────────────────────────────────────────────────────────

def test_the_service_skill_lists_restarts_and_reads_logs(pc):
    skill = _load("skills/pm2_control.py")
    pc.apps = [_app("codec-dashboard"), _app("codec-telegram", "errored", 7), _app("codec-observer", "stopped")]
    pc.logs = {"codec-telegram": "\n".join(f"line {n}" for n in range(40))}
    assert skill.run("service status") == ("CODEC's services (3):\n  [G] codec-dashboard — online | restarts: 0\n"
                                           "  [R] codec-telegram — errored | restarts: 7\n"
                                           "  [Y] codec-observer — stopped | restarts: 0")
    assert skill.run("restart codec-telegram") == "Restarted 'codec-telegram'."
    pc.restart_works = False
    assert skill.run("restart codec-telegram") == (
        "'codec-telegram' did not start again. To see why, ask for its log: logs codec-telegram")
    assert skill.run("logs codec-telegram").splitlines() == [f"line {n}" for n in range(25, 40)]
    assert skill.run("logs codec-observer") == "No logs."
    assert pc.restarted == ["codec-telegram"] * 2


@pytest.mark.parametrize("task", ["restart codec-dashboard", "restart codec-mcp-http", "restart codec-autopilot"])
def test_a_protected_service_is_never_restarted_from_a_sentence(pc, task):
    pc.setup(pm2_protected_services=["codec-autopilot"])
    pc.apps = [_app("codec-dashboard")]
    answer = _load("skills/pm2_control.py").run(task)
    assert "protected service" in answer and "pm2" not in answer.lower()
    assert "choose Stop CODEC in the Start menu, then open CODEC again" in answer and pc.restarted == []


@pytest.mark.parametrize("task", ["restart all", "restart ..\\codec-telegram", "restart qwen3.6",
                                  "logs ..\\..\\config.json", "logs codec-watchdog", "show the logs"])
def test_only_a_service_of_codec_is_touched(pc, task):
    pc.apps = [_app("codec-dashboard")]
    answer = _load("skills/pm2_control.py").run(task)
    assert (pc.restarted, pc.asked_logs) == ([], []) and "pm2" not in answer.lower()


def test_the_service_skill_when_codec_runs_without_its_supervisor(pc):
    skill = _load("skills/pm2_control.py")
    answers = {skill.run("list services"), skill.run("restart codec-telegram")}
    assert answers == {"CODEC's services are not running in the background. Open CODEC from the Start menu to start them."}
    assert pc.restarted == []


def test_the_model_skill_points_to_the_settings(pc):
    skill = _load("skills/model_switch.py")
    pc.setup()
    assert skill.run("which model are you using") == (
        "CODEC has no model yet. Enter its server address and its name in Settings, under Language model.")
    pc.setup(llm_base_url=OLLAMA, llm_model="qwen3:8b")
    answer = skill.run("which model are you using")
    assert answer.startswith("Currently using qwen3:8b.\n\nAvailable:\n")
    assert "enter its server address and its name in Settings" in skill.run("switch to the coding model")


# ── the Cortex page ──────────────────────────────────────────────────────────

def test_cortex_shows_the_model_address_and_the_supervisors_services(pc, monkeypatch):
    client, now = _client(cortex), [5.0]        # a computer that started 5 seconds ago
    monkeypatch.setattr(cortex, "time", SimpleNamespace(monotonic=lambda: now[0]))
    pc.setup(llm_base_url=OUTSIDE, llm_model="big")
    pc.answers = {OUTSIDE + "/models"}
    pc.apps = [_app("codec-dashboard"), _app("codec-mcp-http"), _app("codec-agent-runner", "errored"),
               _app("codec-autopilot", "waiting restart"), _app("codec-telegram", "stopped"), _app("whisper-stt")]
    health = {"qwen": "ok", "vision": "ok", "whisper": "ok", "kokoro": "off", "dashboard": "ok", "mcp": "ok",
              "project": "err", "autopilot": "err", "telegram": "off", "observer": "off", "dispatch": "off", "dictate": "off"}
    for now[0] in (5.0, 20.0, 600.0):
        assert client.get("/api/cortex/health").json() == health
    assert pc.probes == [OUTSIDE + "/models"], "the page asks every 15 seconds: the address outside does not hear of it"
    now[0] = 606.0
    client.get("/api/cortex/health")
    assert len(pc.probes) == 2
    pc.answers, now[0] = set(), 1300.0
    for _ in range(2):
        assert client.get("/api/cortex/health").json()["qwen"] == "err"
    assert len(pc.probes) == 4, "one that does not answer is asked each time"


@pytest.mark.parametrize("config, chat, pictures", [
    ({}, "off", "off"),
    ({"llm_base_url": "http://localhost:8083/v1", "vision_base_url": "http://localhost:8083/v1"}, "off", "off"),
    ({"llm_base_url": OLLAMA}, "ok", "off"),        # it gets pictures only when the owner names a model for them
    ({"llm_base_url": OLLAMA, "vision_model": "llava"}, "ok", "ok"),
    ({"llm_base_url": OUTSIDE, "vision_base_url": "http://localhost:8083/v1"}, "ok", "ok"),
    ({"llm_base_url": OUTSIDE, "vision_base_url": "https://pictures.example.com/v1"}, "ok", "err"),
])
def test_cortex_knows_which_model_answers(pc, config, chat, pictures):
    pc.setup(**config)
    pc.answers = {OLLAMA + "/models", OUTSIDE + "/models"}
    health = _client(cortex).get("/api/cortex/health").json()
    assert (health["qwen"], health["vision"]) == (chat, pictures)
    assert not [u for u in pc.probes if ":8083" in u]


def test_cortex_logs_and_restart(pc):
    client = _client(cortex)
    none = "CODEC has no service of its own for this on Windows."
    assert client.get("/api/cortex/logs/dashboard").json() == {
        "service": "dashboard", "pm2_name": "codec-dashboard", "logs": "No log yet."}
    pc.logs = {"codec-dashboard": "one\ntwo"}
    assert client.get("/api/cortex/logs/dashboard").json()["logs"] == "one\ntwo"
    assert client.get("/api/cortex/logs/qwen").json()["logs"] == none
    assert client.post("/api/cortex/restart/qwen").json() == {"ok": False, "error": none}
    assert pc.restarted == [] and "service_restart" not in pc.events
    assert client.post("/api/cortex/restart/dashboard").json() == {
        "ok": True, "service": "dashboard", "pm2_name": "codec-dashboard", "action": "restarted"}
    assert pc.events.count("service_restart") == 1
    pc.restart_works = False
    assert client.post("/api/cortex/restart/dashboard").json() == {
        "ok": False, "error": "codec-dashboard did not start again. Choose Stop CODEC in the Start menu, then open CODEC again."}
    assert pc.asked_logs == ["codec-dashboard"] * 2 and pc.events.count("service_restart") == 1


# ── the Connections page ─────────────────────────────────────────────────────

def test_connections_has_no_imessage_and_no_macos_permissions(pc, monkeypatch, tmp_path):
    monkeypatch.setattr(connections, "MESSAGES_DB", str(tmp_path / "chat.db"))
    monkeypatch.setattr(connections, "IMESSAGE_HEALTH", str(tmp_path / "imessage_health.json"))
    monkeypatch.setattr(connections, "_telegram_token", lambda cfg: "made-up")
    pc.setup(telegram={"allowed_chat_ids": [7]}, imessage={"allowed_senders": ["+15550100"]})
    pc.apps = [_app("codec-telegram")]
    client = _client(connections)
    d = client.get("/api/connections/bridges").json()
    assert d["telegram"] == {"token": True, "running": "online", "allowed": 1, "alerts_chat": False, "can_test": True}
    im = d["imessage"]
    assert (im["running"], im["enabled"], im["allowed"], im["recipients"], im["can_test"]) == (None, False, 0, [], False)
    r = client.post("/api/connections/bridges/test", json={"bridge": "imessage", "to": 0})
    assert (r.status_code, r.json()) == (409, {"error": "iMessage works only on a Mac."})
    assert client.get("/api/connections/permissions").json() == {"items": [], "note": ""}


def test_the_google_sign_in_says_pc(pc, monkeypatch, tmp_path):
    monkeypatch.setattr(connections, "GOOGLE_CREDS", str(tmp_path / "google_credentials.json"))
    monkeypatch.setattr(connections, "_reauth_running", lambda: False)
    client, url = _client(connections), "/api/connections/google/reconnect"
    r = client.post(url, headers={"cf-connecting-ip": "203.0.113.9"})
    assert (r.status_code, r.json()["error"]) == (
        403, "Reconnect works only on the PC itself: Google's sign-in comes back to the PC.")
    r = client.post(url)
    assert (r.status_code, r.json()["error"]) == (
        409, "There is no Google client file (google_credentials.json, in the folder .codec in your user folder).")
    monkeypatch.setattr(connections, "_reauth_running", lambda: True)
    assert client.post(url).json()["error"] == "A Google sign-in is already open on the PC."


# ── with a real server, and on the real computer ─────────────────────────────

def test_a_model_server_on_this_computer_is_seen_and_missed(monkeypatch):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200 if self.path == "/v1/models" else 404)
            self.end_headers()

        def log_message(self, *args):
            pass
    server = HTTPServer(("127.0.0.1", 0), Handler)
    address = f"http://127.0.0.1:{server.server_port}/v1"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        assert cortex._address_state(address) == "ok"
    finally:
        server.shutdown()
        server.server_close()
    assert cortex._address_state(address) == "err"


@windows_only
def test_the_cookbook_reads_this_computer():
    probe.chip.cache_clear()
    probe.unified_total_gb.cache_clear()
    assert probe.chip()
    assert 1 < probe.unified_total_gb() and 0 < probe.vm_free_gb() < probe.unified_total_gb()
    assert probe.pm2_jlist() == [] and probe.unavailable() == NO_COOKBOOK
