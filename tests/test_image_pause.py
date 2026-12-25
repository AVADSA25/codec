"""Create image next to a large local model (docs/IMAGE-JOB-MEMORY-DESIGN.md).

Part 1: the runner loads in two stages (a fake diffusers/torch/PIL stands in, so no model
and no GPU). Part 2: a short-memory job pauses the PM2 model server and starts it again on
every exit path. Every pm2 call here is a fake; a real pm2 or launchctl call fails the test.
Config, marker, lock and job folders are temp files; HOME is never faked.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import codec_agent_plan  # noqa: E402
import codec_alerts  # noqa: E402
import codec_audit  # noqa: E402
import codec_config  # noqa: E402
import codec_heartbeat  # noqa: E402
import codec_image  # noqa: E402
import codec_llm  # noqa: E402
import codec_model_guard  # noqa: E402
import codec_models  # noqa: E402
from codec_jsonstore import lock_fd, unlock_fd  # noqa: E402
from platform_twins import WINDOWS, not_on_windows  # noqa: E402

FAKE_RUNNER = r'''
import base64, json, os, sys, time
job = json.loads(sys.stdin.read())
out = job["out_dir"]
json.dump(job, open(os.path.join(out, "spec.json"), "w"))
print(json.dumps({"stage": "loading"}), flush=True)
mode = os.environ.get("FAKE_MODE", "ok")
if mode == "hang":
    time.sleep(60)
if mode == "crash":
    sys.stderr.write("RuntimeError: MPS backend out of memory\n"); sys.exit(1)
print(json.dumps({"stage": "memory", "part": 1, "gb": 18.2}), flush=True)
print(json.dumps({"stage": "loaded", "seconds": 0.1}), flush=True)
png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
for k in range(job["count"]):
    name = "%02d.png" % (k + 1)
    open(os.path.join(out, name), "wb").write(png)
    print(json.dumps({"stage": "image", "file": name, "seconds": 0.1, "width": 1, "height": 1}), flush=True)
print(json.dumps({"stage": "memory", "part": 2, "gb": 17.4}), flush=True)
print(json.dumps({"stage": "done"}), flush=True)
'''


@pytest.fixture(autouse=True)
def no_real_pm2(monkeypatch):
    real_run = subprocess.run

    def guarded(args, *a, **kw):
        argv0 = str(args[0] if isinstance(args, (list, tuple)) else args)
        if os.path.basename(argv0) in ("pm2", "launchctl"):
            raise AssertionError(f"a test tried to run the real {argv0}: {args}")
        return real_run(args, *a, **kw)

    monkeypatch.setattr(subprocess, "run", guarded)
    monkeypatch.setattr(codec_models.shutil, "which", lambda _n: None)


def _paths(tmp_path, monkeypatch):
    """Temp config, job folders, lock, marker and hold paths; the pause switched on."""
    model = tmp_path / "model"
    model.mkdir()
    (model / "model_index.json").write_text("{}")
    runner = tmp_path / "fake_runner.py"
    runner.write_text(FAKE_RUNNER)
    cfg_path = tmp_path / "config.json"
    image_cfg = {"python": sys.executable, "model_path": str(model), "steps": 3}
    cfg_path.write_text(json.dumps({"image": image_cfg}))
    monkeypatch.setattr(codec_config, "CONFIG_PATH", str(cfg_path))
    monkeypatch.setattr(codec_image, "IMAGES_DIR", str(tmp_path / "images"))
    monkeypatch.setattr(codec_image, "LOCK_PATH", str(tmp_path / "image_job.lock"))
    monkeypatch.setattr(codec_image, "RUNNER", str(runner))
    monkeypatch.setattr(codec_image, "_HOLD_POLL_S", 0.02)
    monkeypatch.setattr(codec_image, "_Q", codec_image.ImageQueue())
    monkeypatch.setattr(codec_models, "_SWITCH_LOCK_PATH", str(tmp_path / "model_switch.lock"))
    monkeypatch.setenv("CODEC_MODEL_PAUSE_PATH", str(tmp_path / "model_paused.json"))
    monkeypatch.setenv("IMAGE_PAUSE_ENABLED", "true")
    monkeypatch.delenv("FAKE_MODE", raising=False)
    # Holds: nothing going on unless a test says so.
    monkeypatch.setattr(codec_model_guard, "VOICE_MARKER", str(tmp_path / "voice_session.json"))
    agents = tmp_path / "agents"
    agents.mkdir()
    monkeypatch.setattr(codec_agent_plan, "_AGENTS_DIR", agents)
    monkeypatch.delitem(sys.modules, "codec_vibe_agent", raising=False)
    return cfg_path, image_cfg, agents


@pytest.fixture
def rig(tmp_path, monkeypatch):
    if WINDOWS:
        pytest.skip("creating images is off there; tests/test_win_engine.py checks the refusal")
    cfg_path, image_cfg, agents = _paths(tmp_path, monkeypatch)
    calls, lines, alerts = [], [], []
    mem = {"free": 14.6}

    def fake_pause():
        assert os.path.exists(codec_models.pause_path()), "the marker is written before the stop"
        calls.append("stop")
        mem["free"] = 49.0
        return True, "qwen3.6 stopped", 1.2

    def fake_restart():
        calls.append("start")
        mem["free"] = 14.6
        return True, "qwen3.6 stop-then-start, serving in 40.0s"

    monkeypatch.setattr(codec_image, "free_memory_gb", lambda: mem["free"])
    monkeypatch.setattr(codec_models, "pause_local_server", fake_pause)
    monkeypatch.setattr(codec_models, "restart_for_switch", fake_restart)
    monkeypatch.setattr(codec_models, "local_server_online", lambda cfg=None: True)
    # A model server without the sleep, unless a test says otherwise (never the live one).
    monkeypatch.setattr(codec_models, "sleep_local_model", lambda cfg=None, timeout=45.0: ("unsupported", 0.0))
    monkeypatch.setattr(codec_audit, "audit", lambda **kw: lines.append(kw))
    monkeypatch.setattr(codec_alerts, "alert_once", lambda key, level, msg, **kw: alerts.append(key))

    def set_cfg(**extra):
        data = {"image": dict(image_cfg, **extra.pop("image", {}))}
        data.update(extra)
        cfg_path.write_text(json.dumps(data))

    return SimpleNamespace(tmp=tmp_path, calls=calls, lines=lines, alerts=alerts, mem=mem,
                           set_cfg=set_cfg, agents=agents)


def _wait(job_id, states=("done", "failed", "refused", "cancelled"), timeout=20.0):
    end = time.time() + timeout
    while time.time() < end:
        job = codec_image.get(job_id)
        if job and job["state"] in states:
            return job
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} stuck in {codec_image.get(job_id)}")


def _settled(rig, n_starts=1, timeout=10.0):
    """The resume runs after the job's final state is set, and writes its audit line and its alert
    last, after the marker is gone: wait for all of it."""
    end = time.time() + timeout
    while time.time() < end:
        resumed = _events(rig, "model_server_resumed")
        if (rig.calls.count("start") >= n_starts and not os.path.exists(codec_models.pause_path())
                and len(resumed) >= n_starts
                and (resumed[-1]["extra"]["result"] != "failed" or rig.alerts)):
            return
        time.sleep(0.02)
    raise AssertionError(f"no resume: {rig.calls}")


def _events(rig, name):
    return [ln for ln in rig.lines if ln.get("event") == name]


# ── Part 2: the pause ─────────────────────────────────────────────────────────


def test_enough_memory_runs_without_a_pause(rig):
    rig.mem["free"] = 30.0     # over the staged floor of 22
    job = _wait(codec_image.submit("a red boat")["id"])
    assert job["state"] == "done" and rig.calls == []
    gen = _events(rig, "image_generated")[-1]["extra"]
    assert gen["paused"] is False and gen["peak_gb"] == 18.2


def test_staged_floor_and_rollback_floor(rig):
    assert codec_image.settings()["min_free_gb"] == codec_image.MIN_FREE_GB_STAGED == 22
    rig.set_cfg(image={"staged": False})
    assert codec_image.settings()["min_free_gb"] == codec_image.MIN_FREE_GB_ONE_SHOT == 36
    rig.set_cfg(image={"min_free_gb": 25})
    assert codec_image.settings()["min_free_gb"] == 25


def test_short_memory_pauses_then_resumes_with_the_note(rig):
    job = _wait(codec_image.submit("a castle", size=512)["id"])
    _settled(rig)
    assert job["state"] == "done", job
    assert rig.calls == ["stop", "start"]
    # 512 px, nothing on disk: 30 s load + 50 s per image + 60 s restart = 140 s -> 3 minutes.
    assert job["note"] == "Pausing the local model for about 3 minutes to make the image."
    paused = _events(rig, "model_server_paused")[-1]
    assert paused["source"] == "codec-models" and paused["outcome"] == "ok"
    assert set(paused["extra"]) == {"job", "free_gb_before", "free_gb_after", "stop_s", "supervisor"}
    assert paused["extra"]["free_gb_before"] == 14.6 and paused["extra"]["free_gb_after"] == 49.0
    resumed = _events(rig, "model_server_resumed")[-1]["extra"]
    assert resumed["result"] == "ok" and resumed["reason"] == "job_end"
    assert set(resumed) == {"result", "reason", "paused_s", "start_s"}
    assert _events(rig, "image_generated")[-1]["extra"]["paused"] is True
    assert not os.path.exists(codec_models.pause_path())
    spec = json.load(open(os.path.join(codec_image._find_dir(job["id"]), "spec.json")))
    assert spec["staged"] is True


@not_on_windows("no PM2 and no Create image there")
def test_real_stop_then_restart_for_switch_pm2_calls_in_order(tmp_path, monkeypatch):
    """With codec_models' own pause_local_server and restart_for_switch (fake pm2 only):
    exactly the stop, then restart_server's calls (its stop of a stopped app, then restart)."""
    _paths(tmp_path, monkeypatch)
    monkeypatch.setattr(codec_audit, "audit", lambda **kw: None)
    monkeypatch.setattr(codec_models, "_supervisor_kind", lambda cfg=None: "pm2")
    monkeypatch.setattr(codec_models.shutil, "which", lambda _n: "/usr/bin/pm2")
    state, pm2_calls = {"up": True}, []
    real_run = subprocess.run

    def fake_run(args, *a, **kw):
        if not (isinstance(args, list) and args and args[0] == "/usr/bin/pm2"):
            assert os.path.basename(str(args[0])) not in ("pm2", "launchctl")
            return real_run(args, *a, **kw)
        if args[1:] == ["jlist"]:
            procs = ([{"name": "qwen3.6", "pid": 222, "pm2_env": {"status": "online"}}]
                     if state["up"] else [{"name": "qwen3.6", "pm2_env": {"status": "stopped"}}])
            return SimpleNamespace(returncode=0, stdout=json.dumps(procs), stderr="")
        pm2_calls.append(args[1:])
        state["up"] = args[1] == "restart"
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(codec_models, "_is_listening", lambda h, p, **kw: state["up"])
    monkeypatch.setattr(codec_image, "free_memory_gb", lambda: 14.6 if state["up"] else 49.0)
    job = _wait(codec_image.submit("a lighthouse")["id"])
    end = time.time() + 10
    while time.time() < end and (os.path.exists(codec_models.pause_path()) or not state["up"]):
        time.sleep(0.02)
    assert job["state"] == "done", job
    assert pm2_calls == [["stop", "qwen3.6"], ["stop", "qwen3.6"],
                         ["restart", "qwen3.6", "--update-env"]]
    assert state["up"] and not os.path.exists(codec_models.pause_path())


@pytest.mark.parametrize("how", ["crash", "hang_cancel", "timeout", "exception"])
def test_the_model_comes_back_on_every_exit_path(rig, monkeypatch, how):
    if how == "crash":
        monkeypatch.setenv("FAKE_MODE", "crash")
    elif how in ("hang_cancel", "timeout"):
        monkeypatch.setenv("FAKE_MODE", "hang")
    if how == "timeout":
        rig.set_cfg(image={"job_timeout_s": 1})
    if how == "exception":
        def boom(*a, **kw):
            raise RuntimeError("unexpected")
        monkeypatch.setattr(codec_image.subprocess, "Popen", boom)
    job_id = codec_image.submit("a tower")["id"]
    if how == "hang_cancel":
        _wait(job_id, states=("running",))
        time.sleep(0.2)
        codec_image.cancel(job_id)
    job = _wait(job_id)
    _settled(rig)
    expect = {"crash": "failed", "hang_cancel": "cancelled", "timeout": "failed",
              "exception": "failed"}[how]
    assert job["state"] == expect, job
    assert rig.calls == ["stop", "start"]
    assert not os.path.exists(codec_models.pause_path())


def test_cancel_while_waiting_on_a_hold_stops_nothing(rig):
    open(codec_model_guard.VOICE_MARKER, "w").close()
    job_id = codec_image.submit("a bridge")["id"]
    end = time.time() + 5
    while (codec_image.get(job_id) or {}).get("stage") != "waiting" and time.time() < end:
        time.sleep(0.02)
    codec_image.cancel(job_id)
    assert _wait(job_id)["state"] == "cancelled"
    time.sleep(0.2)
    assert rig.calls == []


@pytest.mark.parametrize("setup, reason", [
    (lambda r: r.set_cfg(supervisor="launchd"), "launchd"),
    (lambda r: r.set_cfg(llm_base_url="https://api.example.com/v1"), "cloud"),
    (lambda r: os.environ.__setitem__("IMAGE_PAUSE_ENABLED", "false"), "kill switch"),
    (lambda r: r.set_cfg(image={"pause_local_model": False}), "config off"),
])
def test_refused_as_today_where_a_pause_is_not_allowed(rig, setup, reason):
    setup(rig)
    job = _wait(codec_image.submit("a castle")["id"])
    assert job["state"] == "refused" and "Not enough free memory" in job["error"], reason
    assert "Switch chat to MiMo" in job["error"]
    time.sleep(0.1)
    assert rig.calls == [] and not os.path.exists(codec_models.pause_path())


def test_a_server_that_is_already_off_is_not_paused(rig, monkeypatch):
    monkeypatch.setattr(codec_models, "local_server_online", lambda cfg=None: False)
    job = _wait(codec_image.submit("a castle")["id"])
    assert job["state"] == "refused" and rig.calls == []


def test_still_short_after_the_pause_refuses_and_resumes(rig, monkeypatch):
    def weak_pause():
        rig.calls.append("stop")
        return True, "stopped", 0.5      # free memory stays at 14.6
    monkeypatch.setattr(codec_models, "pause_local_server", weak_pause)
    job = _wait(codec_image.submit("a castle")["id"])
    _settled(rig)
    assert job["state"] == "refused" and "even with the local model paused" in job["error"]
    assert rig.calls == ["stop", "start"]


def test_a_failed_stop_refuses_and_still_starts_the_server(rig, monkeypatch):
    def bad_pause():
        rig.calls.append("stop")
        return False, "did not release", 30.0
    monkeypatch.setattr(codec_models, "pause_local_server", bad_pause)
    job = _wait(codec_image.submit("a castle")["id"])
    _settled(rig)
    assert job["state"] == "refused" and "could not be paused" in job["error"]
    assert rig.calls == ["stop", "start"]
    assert _events(rig, "model_server_paused")[-1]["outcome"] == "error"


def test_a_failed_resume_alerts_once_and_drops_the_marker(rig, monkeypatch):
    def bad_restart():
        rig.calls.append("start")
        return False, "never opened"
    monkeypatch.setattr(codec_models, "restart_for_switch", bad_restart)
    _wait(codec_image.submit("a castle")["id"])
    _settled(rig)
    assert rig.alerts == ["model_pause_resume_failed"]
    assert _events(rig, "model_server_resumed")[-1]["extra"]["result"] == "failed"


def _vibe_running(rig):
    mod = ModuleType("codec_vibe_agent")
    mod.live_run = lambda: {"project": "p", "run": "r1", "status": "running"}
    sys.modules["codec_vibe_agent"] = mod


def _agent_running(rig):
    d = rig.agents / "a1"
    d.mkdir()
    (d / "manifest.json").write_text(json.dumps({"status": "running"}))


@pytest.mark.parametrize("start_hold, reason, name", [
    (lambda r: open(codec_model_guard.VOICE_MARKER, "w").close(), "voice_call", "a voice call"),
    (_vibe_running, "vibe_run", "a Vibe agent run"),
    (_agent_running, "agent_run", "a Project agent"),
])
def test_a_hold_never_stops_the_model_and_refuses_at_pause_wait_s(rig, start_hold, reason, name):
    rig.set_cfg(image={"pause_wait_s": 0.3})
    start_hold(rig)
    try:
        job = _wait(codec_image.submit("a castle")["id"])
    finally:
        sys.modules.pop("codec_vibe_agent", None)
    assert job["state"] == "refused" and f"{name} was still going" in job["error"], job
    assert rig.calls == [] and not os.path.exists(codec_models.pause_path())
    held = _events(rig, "image_pause_held")
    assert len(held) == 1 and held[0]["extra"]["reason"] == reason
    assert set(held[0]["extra"]) == {"reason", "waited_s"}


def test_a_hold_that_ends_lets_the_job_pause_and_run(rig):
    open(codec_model_guard.VOICE_MARKER, "w").close()
    job_id = codec_image.submit("a castle")["id"]
    end = time.time() + 5
    while (codec_image.get(job_id) or {}).get("stage") != "waiting" and time.time() < end:
        time.sleep(0.02)
    assert codec_image.get(job_id)["note"].startswith("Waiting for the voice call to end")
    os.remove(codec_model_guard.VOICE_MARKER)
    job = _wait(job_id)
    _settled(rig)
    assert job["state"] == "done" and rig.calls == ["stop", "start"]
    assert [h["extra"]["reason"] for h in _events(rig, "image_pause_held")] == ["voice_call"]


def test_a_busy_switch_lock_waits_then_pauses(rig):
    fd = os.open(codec_models._SWITCH_LOCK_PATH, os.O_RDWR | os.O_CREAT, 0o600)
    lock_fd(fd)
    try:
        job_id = codec_image.submit("a castle")["id"]
        end = time.time() + 5
        while (codec_image.get(job_id) or {}).get("stage") != "waiting" and time.time() < end:
            time.sleep(0.02)
        assert "model switch" in codec_image.get(job_id)["note"] and rig.calls == []
    finally:
        unlock_fd(fd)
        os.close(fd)
    assert _wait(job_id)["state"] == "done"
    _settled(rig)
    assert rig.calls == ["stop", "start"]
    assert [h["extra"]["reason"] for h in _events(rig, "image_pause_held")] == ["switch_busy"]


def test_the_estimate_uses_finished_jobs_and_the_last_restart(rig):
    day = Path(codec_image.IMAGES_DIR) / "2026-12-10" / "aaaaaaaaaaaa"
    day.mkdir(parents=True)
    (day / "job.json").write_text(json.dumps({"state": "done", "size": 768, "count": 2,
                                              "load_seconds": 20, "seconds": 220}))
    # (220 - 20) / 2 = 100 s per image; 20 + 100 + 60 = 180 s -> 3 minutes.
    assert codec_image._estimate_minutes({"size": 768, "count": 1}) == 3
    (Path(codec_image.IMAGES_DIR) / codec_image.PAUSE_STATS).write_text(json.dumps({"resume_s": 130}))
    assert codec_image._estimate_minutes({"size": 768, "count": 1}) == 5   # 250 s
    assert codec_image._estimate_minutes({"size": 1024, "count": 1}) == 8  # 30 + 300 + 130 = 460 s


# ── While paused: who reads the marker ─────────────────────────────────────────


def _marker(pid=None, until_in=600.0):
    m = {"pid": os.getpid() if pid is None else pid, "job": "abc", "since": time.time(),
         "minutes": 4, "until": time.time() + until_in}
    with open(codec_models.pause_path(), "w") as f:
        json.dump(m, f)


def _dead_pid():
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


@pytest.fixture
def marker_env(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEC_MODEL_PAUSE_PATH", str(tmp_path / "model_paused.json"))
    return tmp_path


def test_marker_live_and_stale(marker_env):
    assert codec_models.pause_live() is False
    _marker()
    assert codec_models.pause_live() is True
    assert "paused for about 4 minutes" in codec_models.pause_message()
    _marker(until_in=-1)
    assert codec_models.pause_live() is False and codec_models.pause_message() is None
    _marker(pid=_dead_pid())
    assert codec_models.pause_live() is False


def test_busy_message_covers_the_gap_before_the_runner(marker_env, monkeypatch):
    monkeypatch.setattr(codec_image, "LOCK_PATH", str(marker_env / "image_job.lock"))
    assert codec_image.busy_message() is None
    _marker()
    assert "paused" in codec_image.busy_message()


@not_on_windows("no model server of CODEC's to watch there; tests/test_win_service_callers.py checks that")
def test_codec_alerts_skips_the_model_under_a_live_marker_only(marker_env, monkeypatch):
    monkeypatch.setattr(codec_config, "CONFIG_PATH", str(marker_env / "config.json"))
    monkeypatch.setattr(codec_alerts, "ALERT_STATE_PATH", str(marker_env / "alert_state.json"))
    monkeypatch.setattr(codec_alerts, "ALERTS_SENT_PATH", str(marker_env / "alerts_sent.json"))
    monkeypatch.setattr(codec_alerts, "time", SimpleNamespace(time=time.time, sleep=lambda s: None))
    monkeypatch.setattr(codec_alerts, "_check_service", lambda url, timeout=5: ":8083" not in url)
    monkeypatch.setattr(codec_alerts, "_is_listening", lambda url, timeout=2: False)
    monkeypatch.setattr(codec_alerts, "alert_once", lambda *a, **kw: True)
    monkeypatch.setattr(codec_alerts, "alert_resolved", lambda *a, **kw: True)
    restarts = []
    monkeypatch.setattr(codec_alerts, "_try_restart", lambda name: restarts.append(name) or True)

    _marker()
    codec_alerts.check_services_and_alert(procs=[], now_ts=time.time())
    assert restarts == []
    fails = json.load(open(codec_alerts.ALERT_STATE_PATH))["consecutive_failures"]
    assert "LLM (Qwen)" not in fails or fails["LLM (Qwen)"] == 0

    _marker(until_in=-1)    # stale: counts as absent
    codec_alerts.check_services_and_alert(procs=[], now_ts=time.time())
    assert restarts == ["qwen3.6"]


@not_on_windows("no model server of CODEC's to watch there; tests/test_win_service_callers.py checks that")
def test_health_check_skips_the_model_under_a_live_marker(marker_env, monkeypatch):
    seen = []
    monkeypatch.setattr(codec_heartbeat, "_check_one_service",
                        lambda name, url, starting=False: seen.append(name) or (name, "ok"))
    _marker()
    codec_heartbeat.check_system_health(procs=[])
    assert "LLM/Vision" not in seen and "Whisper" in seen
    seen.clear()
    _marker(pid=_dead_pid())
    codec_heartbeat.check_system_health(procs=[])
    assert "LLM/Vision" in seen


def test_no_cloud_fallback_under_a_live_marker(marker_env, monkeypatch):
    entry = {"id": "cloud-x", "base_url": "https://api.example.com/v1", "label": "X"}
    monkeypatch.setattr(codec_models, "_load_config", lambda: {"llm_base_url": "http://localhost:8083/v1"})
    monkeypatch.setattr(codec_models, "_fallback_entry", lambda cfg: entry)
    monkeypatch.setattr(codec_models.codec_cloud_models, "active_entry", lambda cfg=None: None)
    monkeypatch.setattr(codec_models.codec_cloud_models, "block_message", lambda e: None)
    monkeypatch.setattr(codec_models, "_is_listening", lambda *a, **kw: False)
    monkeypatch.setattr(codec_models, "_server_loading", lambda cfg: False)
    monkeypatch.setattr(codec_models, "_SWITCH_LOCK_PATH", str(marker_env / "model_switch.lock"))
    switched = []
    monkeypatch.setattr(codec_models, "_set_active_unlocked",
                        lambda mid, verify=True: switched.append(mid) or {"ok": True, "changed": True})
    monkeypatch.setattr(codec_models, "_set_auto_flag", lambda v: None)
    monkeypatch.setattr(codec_models, "_fallback_alert", lambda *a, **kw: None)
    _marker()
    assert codec_models.ensure_llm_available() is None and switched == []
    _marker(until_in=-1)
    assert codec_models.ensure_llm_available() == "switched to X" and switched == ["cloud-x"]


def test_a_local_llm_call_gets_the_pause_line(marker_env, monkeypatch):
    import requests
    posted = []

    def fake_post(url, *a, **kw):
        posted.append(url)
        return SimpleNamespace(status_code=200, json=lambda: {
            "choices": [{"message": {"content": "hello"}}]}, text="")

    monkeypatch.setattr(requests, "post", fake_post)
    monkeypatch.setattr(codec_llm, "_cloud_blocked_msg", lambda base_url: None)
    monkeypatch.setattr(codec_llm, "_cloud_route", lambda base_url, model: None)
    _marker()
    msg = [{"role": "user", "content": "hi"}]
    out = codec_llm.call(msg, base_url="http://localhost:8083/v1", model="m")
    assert "paused" in out and posted == []
    assert codec_llm.call(msg, base_url="https://api.example.com/v1", model="m") == "hello"
    _marker(until_in=-1)
    assert codec_llm.call(msg, base_url="http://localhost:8083/v1", model="m") == "hello"


def test_startup_recovery_restarts_once_for_a_dead_owner(marker_env, monkeypatch):
    monkeypatch.setattr(codec_models, "_SWITCH_LOCK_PATH", str(marker_env / "model_switch.lock"))
    monkeypatch.setattr(codec_models, "_load_config", lambda: {})
    starts, lines = [], []
    monkeypatch.setattr(codec_models, "restart_for_switch", lambda: starts.append(1) or (True, "ok"))
    monkeypatch.setattr(codec_audit, "audit", lambda **kw: lines.append(kw))
    assert codec_models.recover_pause_at_start() is None and starts == []
    _marker()                                  # owner alive: not ours to touch
    assert codec_models.recover_pause_at_start() is None and starts == []
    _marker(pid=_dead_pid())
    assert codec_models.recover_pause_at_start().startswith("model pause recovered: ok")
    assert starts == [1] and not os.path.exists(codec_models.pause_path())
    assert lines[-1]["event"] == "model_server_resumed"
    assert lines[-1]["extra"]["reason"] == "startup_recovery"
    assert codec_models.recover_pause_at_start() is None and starts == [1]


def test_pause_local_server_refuses_on_launchd_and_without_pm2(marker_env, monkeypatch):
    monkeypatch.setattr(codec_models, "_load_config", lambda: {})
    monkeypatch.setattr(codec_models, "_supervisor_kind", lambda cfg=None: "launchd")
    assert codec_models.pause_local_server()[0] is False
    monkeypatch.setattr(codec_models, "_supervisor_kind", lambda cfg=None: "pm2")
    assert codec_models.pause_local_server()[:2] == (False, "pm2 not on PATH")


def test_the_guard_and_the_image_job_share_one_hold_check(tmp_path, monkeypatch):
    monkeypatch.setattr(codec_model_guard, "VOICE_MARKER", str(tmp_path / "v.json"))
    monkeypatch.setattr(codec_agent_plan, "_AGENTS_DIR", tmp_path)
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "manifest.json").write_text(json.dumps({"status": "running"}))
    open(codec_model_guard.VOICE_MARKER, "w").close()
    assert codec_model_guard.work_holds() == ["voice_call"]
    assert codec_model_guard.work_holds(agents=True) == ["voice_call", "agent_run"]
    assert codec_model_guard.holds({"procs": [], "app": "qwen3.6"}, {}, time.time()) == ["voice_call"]
    assert codec_image._work_holds() == ["voice_call", "agent_run"]


# ── Part 1: the staged runner (fake torch / diffusers / PIL) ─────────────────────

FAKES = {
    "torch/__init__.py": """
import json, os
bfloat16 = "bf16"
def _log(*e):
    with open(os.environ["FAKE_LOG"], "a") as f:
        f.write(json.dumps(list(e)) + "\\n")
class device:
    def __init__(self, name): self.name = name
class _NoGrad:
    def __enter__(self): _log("no_grad"); return self
    def __exit__(self, *a): return False
def no_grad(): return _NoGrad()
class Generator:
    def __init__(self, dev): pass
    def manual_seed(self, s): return self
class mps:
    @staticmethod
    def driver_allocated_memory():
        return int(float(os.environ.get("FAKE_GB", "1")) * 1e9)
    @staticmethod
    def empty_cache():
        _log("empty_cache")
""",
    "PIL/__init__.py": "",
    "PIL/Image.py": """
import builtins
class Image:
    def __init__(self, mode="RGB", size=(640, 480)): self.mode, self.size = mode, size
    width = property(lambda self: self.size[0]); height = property(lambda self: self.size[1])
    def convert(self, mode): return Image(mode, self.size)
    def save(self, path):
        builtins.open(path, "wb").write(b"\\x89PNG\\r\\n\\x1a\\n")
def open(path): return Image()
""",
    "diffusers/__init__.py": "from .pipelines.qwenimage21.pipeline_qwenimage21 import QwenImage21Pipeline\n",
    "diffusers/pipelines/__init__.py": "",
    "diffusers/pipelines/qwenimage21/__init__.py": "",
    "diffusers/pipelines/qwenimage21/pipeline_qwenimage21.py": """
import os
from torch import _log
from PIL.Image import Image
def calculate_dimensions(area, ratio):
    return 512, 384, None
class _Proc:
    def resize(self, img, width, height):
        _log("resize", img.mode, width, height); return Image(img.mode, (width, height))
class _VAE:
    def enable_tiling(self): _log("vae_tiling")
class QwenImage21Pipeline:
    def __init__(self, parts):
        self.parts = parts
        self.image_processor = _Proc()
        self.vae = _VAE() if "vae" in parts else None
    @classmethod
    def from_pretrained(cls, path, **kw):
        parts = [p for p in ("text_encoder", "transformer", "vae") if p not in kw]
        _log("load", parts, sorted(k for k in kw if k != "dtype"))
        if "text_encoder" not in parts:
            os.environ["FAKE_GB"] = "16.0"
        return cls(parts)
    def to(self, dev): return self
    def __del__(self):
        _log("free", self.parts)
    def encode_prompt(self, prompt=None, image=None, device=None, num_images_per_prompt=1, **kw):
        assert "text_encoder" in self.parts, "encode without a text encoder"
        _log("encode", prompt, None if image is None else [i.size for i in image])
        os.environ["FAKE_GB"] = "18.5"
        return ("embeds", None, "pad_mask")
    def __call__(self, prompt=None, image=None, num_inference_steps=1, output_resolution=512,
                 generator=None, callback_on_step_end=None, width=None, height=None):
        if "text_encoder" in self.parts:
            _log("call_one_shot")
        else:
            assert "transformer" in self.parts
            got = self.encode_prompt(prompt=prompt, image=image)
            _log("call", got, image is not None)
            os.environ["FAKE_GB"] = "17.1"
        for s in range(num_inference_steps):
            callback_on_step_end(self, s, 0, {})
        class R: pass
        r = R(); r.images = [Image("RGB", (width or 512, height or 512))]
        return r
""",
}


def _run_runner(tmp_path, **spec_extra):
    fake = tmp_path / "fake_site"
    for rel, body in FAKES.items():
        p = fake / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(body))
    out = tmp_path / "out"
    out.mkdir(exist_ok=True)
    log = tmp_path / "log.jsonl"
    if log.exists():
        log.unlink()
    spec = {"model_path": "/nonexistent", "out_dir": str(out), "prompt": "a red boat",
            "refs": [], "size": 512, "steps": 2, "count": 2, "seed": 7, "rgba": False}
    spec.update(spec_extra)
    env = dict(os.environ, PYTHONPATH=str(fake), FAKE_LOG=str(log), FAKE_GB="0.5")
    r = subprocess.run([sys.executable, str(REPO / "scripts" / "qwen_image_run.py")],
                       input=json.dumps(spec), capture_output=True, text=True, env=env, timeout=60)
    assert r.returncode == 0, r.stderr
    events = [json.loads(x) for x in r.stdout.splitlines() if x.strip()]
    trace = [json.loads(x) for x in log.read_text().splitlines()]
    return events, trace


def test_runner_staged_frees_the_text_encoder_before_the_transformer_loads(tmp_path):
    events, trace = _run_runner(tmp_path)
    kinds = [t[0] for t in trace]
    first_load = trace[kinds.index("load")]
    assert first_load[1] == ["text_encoder"] and first_load[2] == ["transformer", "vae"]
    free_te = next(i for i, t in enumerate(trace) if t[0] == "free" and t[1] == ["text_encoder"])
    second_load = next(i for i, t in enumerate(trace) if t[0] == "load" and i > kinds.index("load"))
    assert trace[second_load][1] == ["transformer", "vae"] and trace[second_load][2] == ["text_encoder"]
    assert kinds.index("no_grad") < kinds.index("encode")
    assert kinds.index("encode") < free_te < kinds.index("empty_cache") < second_load
    assert kinds.count("encode") == 1, "one real encoding; each image gets the saved tuple"
    assert [t[1] for t in trace if t[0] == "call"] == [["embeds", None, "pad_mask"]] * 2
    assert "vae_tiling" not in kinds
    mem = [e for e in events if e["stage"] == "memory"]
    assert [(m["part"], m["gb"]) for m in mem] == [(1, 18.5), (2, 17.1)]
    order = [e["stage"] for e in events if e["stage"] in ("memory", "loaded", "done")]
    assert order == ["memory", "loaded", "memory", "done"]
    assert [e["file"] for e in events if e["stage"] == "image"] == ["01.png", "02.png"]


def test_runner_staged_encodes_references_once_and_tiles_at_1024(tmp_path):
    ref = tmp_path / "ref1.png"
    ref.write_bytes(b"x")
    _events_, trace = _run_runner(tmp_path, refs=[str(ref)], size=1024, count=1)
    resize = [t for t in trace if t[0] == "resize"]
    assert resize == [["resize", "RGBA", 512, 384]], "the pipeline's own resize, RGBA first"
    enc = [t for t in trace if t[0] == "encode"][0]
    assert enc[2] == [[512, 384]]
    assert "vae_tiling" in [t[0] for t in trace]


def test_runner_one_shot_when_staged_is_off(tmp_path):
    events, trace = _run_runner(tmp_path, staged=False, count=1)
    loads = [t for t in trace if t[0] == "load"]
    assert loads == [["load", ["text_encoder", "transformer", "vae"], []]]
    assert "call_one_shot" in [t[0] for t in trace]
    assert not [e for e in events if e["stage"] == "memory"]


# ── Model sleep before a job (docs/MODEL-SLEEP-DESIGN.md, part 2) ────────────────


def _fake_sleep(rig, monkeypatch, status="unloaded"):
    asked = []

    def fake(cfg=None, timeout=45.0):
        marker = codec_models.read_pause() or {}
        asked.append(marker.get("kind"))
        if status in ("unloaded", "not_loaded"):
            rig.mem["free"] = 49.0
        return status, 0.1
    monkeypatch.setattr(codec_models, "sleep_local_model", fake)
    return asked


@pytest.mark.parametrize("status", ["unloaded", "not_loaded"])
def test_a_slept_model_needs_no_stop_and_no_start(rig, monkeypatch, status):
    asked = _fake_sleep(rig, monkeypatch, status)
    job = _wait(codec_image.submit("a castle")["id"])
    end = time.time() + 5
    while os.path.exists(codec_models.pause_path()) and time.time() < end:
        time.sleep(0.02)
    assert job["state"] == "done", job
    assert asked == ["slept"], "the marker is written before the sleep"
    assert rig.calls == [] and not os.path.exists(codec_models.pause_path())
    slept = _events(rig, "model_server_slept")[-1]
    assert slept["outcome"] == "ok" and slept["extra"]["status"] == status
    assert set(slept["extra"]) == {"job", "status", "sleep_s"}


def test_memory_that_comes_back_late_after_the_sleep_is_waited_for(rig, monkeypatch):
    # 22 Dec 2026: Splash said "unloaded" 0.1 s after the ask and macOS still showed 18 GB free.
    asked, reads = _fake_sleep(rig, monkeypatch), []

    def late():
        reads.append(1)
        return 49.0 if asked and len(reads) > 3 else 18.0
    monkeypatch.setattr(codec_image, "free_memory_gb", late)
    assert _wait(codec_image.submit("a castle")["id"])["state"] == "done"
    assert rig.calls == [], "no stop and no start of the model server"


@pytest.mark.parametrize("status", ["unsupported", "busy", "unreachable", "error"])
def test_no_sleep_falls_back_to_the_pause(rig, monkeypatch, status):
    _fake_sleep(rig, monkeypatch, status)
    job = _wait(codec_image.submit("a castle")["id"])
    _settled(rig)
    assert job["state"] == "done" and rig.calls == ["stop", "start"]
    assert _events(rig, "model_server_slept")[-1]["outcome"] == "error"


def test_no_sleep_during_a_hold_or_when_switched_off(rig, monkeypatch):
    asked = _fake_sleep(rig, monkeypatch)
    rig.mem["free"] = 30.0
    open(codec_model_guard.VOICE_MARKER, "w").close()
    try:
        assert _wait(codec_image.submit("a castle")["id"])["state"] == "done"
    finally:
        os.remove(codec_model_guard.VOICE_MARKER)
    rig.set_cfg(image={"sleep_local_model": False})
    assert _wait(codec_image.submit("a castle")["id"])["state"] == "done"
    monkeypatch.setenv("IMAGE_PAUSE_ENABLED", "false")
    rig.set_cfg()
    assert _wait(codec_image.submit("a castle")["id"])["state"] == "done"
    assert asked == [] and not os.path.exists(codec_models.pause_path())


def test_a_slept_marker_of_a_dead_owner_is_cleared_without_a_restart(marker_env, monkeypatch):
    starts = []
    monkeypatch.setattr(codec_models, "restart_for_switch", lambda: starts.append(1) or (True, "ok"))
    m = {"pid": _dead_pid(), "job": "abc", "kind": "slept", "since": time.time(),
         "minutes": 2, "until": time.time() + 600}
    with open(codec_models.pause_path(), "w") as f:
        json.dump(m, f)
    assert codec_models.recover_pause_at_start() == "model sleep marker cleared"
    assert starts == [] and not os.path.exists(codec_models.pause_path())


def test_sleep_local_model_reads_the_server_answer(monkeypatch):
    import http.server
    import threading
    answers = {"code": 200, "body": b'{"status": "unloaded"}'}
    seen = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append(self.path)
            self.rfile.read(int(self.headers.get("Content-Length") or 0))  # unread body: RST
            self.send_response(answers["code"])
            self.send_header("Content-Length", str(len(answers["body"])))
            self.end_headers()
            self.wfile.write(answers["body"])

        def log_message(self, *a):
            pass
    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{srv.server_port}/v1"
        cfg = {"llm_base_url": base, "llm_model": "m/x"}
        monkeypatch.setattr(codec_models, "local_server_model", lambda c=None: (base, "m/x"))
        assert codec_models.sleep_local_model(cfg)[0] == "unloaded"
        assert seen == ["/codec/sleep"]
        answers["body"] = b'{"status": "weird"}'
        assert codec_models.sleep_local_model(cfg)[0] == "error"
        answers.update(code=404, body=b"{}")
        assert codec_models.sleep_local_model(cfg)[0] == "unsupported"
    finally:
        srv.shutdown()
        srv.server_close()
    monkeypatch.setattr(codec_models, "local_server_model",
                        lambda c=None: ("https://api.example.com/v1", "m/x"))
    assert codec_models.sleep_local_model({})[0] == "not_local"
