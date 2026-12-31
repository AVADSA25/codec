"""Stuck memory (docs/MEMORY-STUCK-DESIGN.md): dead programs that hold memory are named as the
cause, and the model launcher waits for room instead of loading the model again and again.
Tool outputs are the ones the stuck Mac gave on 31 Dec 2026; no live port, PM2 or ~/.codec."""
import contextlib
import json
import os
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

import codec_alerts
import codec_config
import codec_heartbeat
import codec_llm
import codec_models
import codec_service_watchdog
from platform_twins import not_on_windows

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "start_model_server.sh"
SPLASH = "unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_M"
RAM = 68719476736
VM_STAT = "Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free: 12000.\nPages wired down: {pages}.\n"
IOREG = '"PerformanceStatistics" = {{"In use system memory (driver)"=0,"Alloc system memory"=14086750208,"In use system memory"={n}}}'
STUCK_PAGES, HEALTHY_PAGES = 2706604, 850000     # 44.3 GB and 13.9 GB locked
STAT = "Ss\nR+\nS\nU\n"
off_windows = not_on_windows("the Mac's memory tools and the Mac's model launcher; CODEC starts no model server there")


# ── The warning ──────────────────────────────────────────────────────────────

@pytest.fixture
def mac(monkeypatch, tmp_path):
    """memory_check on a Mac whose tools answer as `mac.out` says; `mac.alerts` collects."""
    class Mac:
        out = {"sysctl": "vm.swapusage: total = 2048.00M  used = 100.00M  free = 1948.00M",
               "memory_pressure": "System-wide memory free percentage: 25%", "ps": STAT + "?E\n" * 31,
               "vm_stat": VM_STAT.format(pages=STUCK_PAGES), "ioreg": IOREG.format(n=8251539456),
               "footprint": "phys_footprint: 1800000000 B"}
        alerts = []
        app = [{"name": "qwen3.6", "pid": 4242, "pm2_env": {"status": "online"}}]
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"llm_model": SPLASH, "extra_models": [{"id": SPLASH, "size_gb": 23.7}]}))
    monkeypatch.setattr(codec_config, "CONFIG_PATH", str(cfg))
    monkeypatch.setattr(codec_heartbeat, "MEMORY_STATE_PATH", str(tmp_path / "memory_check.json"))
    monkeypatch.setattr(codec_alerts, "ALERTS_SENT_PATH", str(tmp_path / "alerts_sent.json"))
    monkeypatch.setattr(codec_alerts, "send_alert", lambda level, msg, subject=None: Mac.alerts.append(msg))
    monkeypatch.setattr(codec_heartbeat, "_mem_cmd", lambda args: Mac.out.get(os.path.basename(args[0])))
    Mac.alerts.clear()
    return Mac


def test_dead_programs_that_hold_memory_are_named_after_two_readings(mac):
    first = codec_heartbeat.memory_check(mac.app)
    assert (first["stuck"], first["dead_programs"], first["stuck_gb"]) == ("high", 31, 30.1) and mac.alerts == []
    codec_heartbeat.memory_check(mac.app)
    assert mac.alerts == [
        "CODEC ALERT: 31 programs on this Mac closed badly and still hold about 30 GB of memory. "
        "Quitting apps does not free it. Restart the Mac (Apple menu, Restart)."]
    codec_heartbeat.memory_check(mac.app)
    assert len(mac.alerts) == 1, "once, not every half hour"
    mac.out = dict(mac.out, ps=STAT, vm_stat=VM_STAT.format(pages=HEALTHY_PAGES))
    assert codec_heartbeat.memory_check(mac.app)["stuck"] == "ok"
    assert mac.alerts[-1] == "CODEC RECOVERED: the memory held by dead programs is free again."


@pytest.mark.parametrize("change", [
    {"ps": STAT},                                       # locked, but every program is alive
    {"vm_stat": VM_STAT.format(pages=HEALTHY_PAGES)},   # a dead program that holds nothing
    {"ioreg": IOREG.format(n=38_000_000_000)},          # a living program uses it for graphics
    {"vm_stat": None}, {"ioreg": "junk"}, {"ps": None},
])
def test_no_warning_without_both_signs(mac, change):
    mac.out = dict(mac.out, **change)
    for _ in range(3):
        assert codec_heartbeat.memory_check(mac.app)["stuck"] != "high"
    assert mac.alerts == []


def test_an_awake_model_is_not_judged_and_does_not_end_the_warning(mac):
    codec_heartbeat.memory_check(mac.app)
    codec_heartbeat.memory_check(mac.app)
    asleep = mac.out
    mac.out = dict(asleep, footprint="phys_footprint: 26000000000 B")
    awake = codec_heartbeat.memory_check(mac.app)
    assert awake["stuck"] == "unknown" and awake["stuck_gb"] is None and awake["stuck_ticks"] == 2
    assert len(mac.alerts) == 1 and "memory_stuck" in codec_alerts.open_problems()


def test_the_tight_memory_alert_stops_telling_him_to_quit_apps(mac):
    mac.out = dict(mac.out, sysctl="vm.swapusage: total = 12288.00M  used = 11180.00M  free = 1108.00M")
    codec_heartbeat.memory_check(mac.app)
    codec_heartbeat.memory_check(mac.app)
    tight = next(m for m in mac.alerts if "memory is tight" in m)
    assert "only a restart of the Mac gives it back" in tight and "quitting apps you" not in tight


# ── The reload stop: the launcher ────────────────────────────────────────────

@pytest.fixture
def launcher(tmp_path):
    """start_model_server.sh with a fake Mac around it; `run.pages(n)` sets the locked memory."""
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    wait = tmp_path / "model_waiting.json"

    def script(path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\n" + text)
        path.chmod(0o755)

    class Run:
        file = wait

        @staticmethod
        def pages(n):
            (tmp_path / "vm.new").write_text(VM_STAT.format(pages=n))
            os.replace(tmp_path / "vm.new", tmp_path / "vm.txt")

        @staticmethod
        def start(size=23.7, engine="splash", **cfg):
            (tmp_path / "config.json").write_text(json.dumps(
                {"llm_model": SPLASH, "llm_base_url": "http://127.0.0.1:8083/v1",
                 "extra_models": [{"id": SPLASH, "engine": engine, "size_gb": size}], **cfg}))
            return subprocess.Popen(
                ["/bin/bash", str(SCRIPT)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                start_new_session=True,
                # a suite started with `&` ignores SIGINT and would pass that on; PM2 does not
                preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
                env={"HOME": str(tmp_path / "none"), "PATH": f"{bin_}:/usr/bin:/bin",
                     "CODEC_CONFIG": str(tmp_path / "config.json"), "CODEC_MODEL_VENV": str(tmp_path / "venv"),
                     "CODEC_SPLASH_BIN": str(tmp_path / "splash"), "CODEC_MODEL_WAIT_PATH": str(wait),
                     "CODEC_MODEL_WAIT_S": "0.05"})

    script(bin_ / "sysctl", f"echo {RAM}\n")
    script(bin_ / "vm_stat", f'cat "{tmp_path}/vm.txt"\n')
    script(tmp_path / "splash", 'echo "splash started"\n')
    script(tmp_path / "venv" / "bin" / "python", f'[ "$1" = "-" ] && exec "{sys.executable}" -\necho "mlx started"\n')
    Run.pages(STUCK_PAGES)
    return Run


def _until(check, seconds=20):
    end = time.time() + seconds
    while time.time() < end:
        if check():
            return True
        time.sleep(0.05)
    return False


@off_windows
def test_the_launcher_waits_and_starts_by_itself_when_there_is_room(launcher):
    p = launcher.start()
    try:
        assert _until(launcher.file.exists), "it says that it waits"
        assert json.loads(launcher.file.read_text()) == {"room_gb": 24.3, "need_gb": 35.7}
        assert stat.S_IMODE(launcher.file.stat().st_mode) == 0o600
        assert p.poll() is None
        launcher.pages(HEALTHY_PAGES)
        out, err = p.communicate(timeout=20)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(p.pid, signal.SIGKILL)
    assert out == "splash started\n" and err.count("not enough memory, waiting") == 1
    assert not launcher.file.exists()


@off_windows
def test_a_stop_ends_the_wait(launcher):
    p = launcher.start()
    assert _until(launcher.file.exists)
    os.killpg(p.pid, signal.SIGINT)     # what PM2 sends to the process and its children
    out, _ = p.communicate(timeout=10)
    assert p.returncode != 0 and out == ""


@off_windows
@pytest.mark.parametrize("cfg", [{"model_wait_for_room": False}, {"size": None}, {"engine": "mlx"}])
def test_the_launcher_starts_at_once_when_it_must_not_wait(launcher, cfg):
    out, err = launcher.start(**cfg).communicate(timeout=20)
    assert out in ("splash started\n", "mlx started\n") and "waiting" not in err


@off_windows
def test_unreadable_memory_never_holds_the_start(launcher):
    launcher.pages("nonsense")
    out, err = launcher.start().communicate(timeout=20)
    assert out == "splash started\n" and "waiting" not in err


# ── While it waits: what the rest of CODEC does ──────────────────────────────

@pytest.fixture
def waiting(monkeypatch, tmp_path):
    path = tmp_path / "model_waiting.json"
    path.write_text('{"room_gb": 24.3, "need_gb": 35.7}')
    monkeypatch.setenv("CODEC_MODEL_WAIT_PATH", str(path))
    return path


def test_the_waiting_file_counts_only_while_it_is_fresh(waiting):
    assert codec_models.model_waiting() == {"room_gb": 24.3, "need_gb": 35.7}
    assert "needs 36 GB of memory and this Mac can give 24 GB" in codec_models.pause_message()
    old = time.time() - codec_models.WAIT_FRESH_S - 5
    os.utime(waiting, (old, old))
    assert codec_models.model_waiting() is None and codec_models.pause_message() is None
    waiting.write_text("{")
    assert codec_models.model_waiting() is None


def test_nobody_restarts_a_waiting_model_and_a_call_gets_a_sentence(waiting, monkeypatch):
    assert codec_alerts._model_paused() is True          # the heartbeat's service check skips it
    monkeypatch.setattr(codec_models, "_supervisor_kind", lambda cfg: "pm2")
    assert codec_service_watchdog._hold("llm", {}) == "waiting_for_memory"
    assert "not running" in codec_llm._local_paused_msg("http://localhost:8083/v1")
    assert codec_llm._local_paused_msg("https://api.example.com/v1") is None


def test_a_waiting_model_is_not_loading_so_the_cloud_fallback_takes_over(waiting, monkeypatch):
    monkeypatch.setattr(codec_models, "_supervisor_kind", lambda cfg: "pm2")
    monkeypatch.setattr(codec_models, "pm2_app_loading", lambda procs, name: True)
    monkeypatch.setattr(codec_models.shutil, "which", lambda name: "/usr/bin/true")
    monkeypatch.setattr(codec_models.subprocess, "run",
                        lambda *a, **kw: subprocess.CompletedProcess(a, 0, "[]", ""))
    assert codec_models._server_loading({}) is False
    waiting.unlink()
    assert codec_models._server_loading({}) is True


def test_the_wait_is_one_alert_and_one_message_when_it_is_over(waiting, mac):
    mac.out = dict(mac.out, ps=STAT)
    codec_heartbeat.memory_check(mac.app)
    codec_heartbeat.memory_check(mac.app)
    assert len(mac.alerts) == 1 and mac.alerts[0].startswith("CODEC ALERT: The local model is not running")
    waiting.unlink()
    codec_heartbeat.memory_check(mac.app)
    assert mac.alerts[1:] == ["CODEC RECOVERED: the local model has room again and starts."]
