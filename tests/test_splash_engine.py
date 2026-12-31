"""A model served by Splash instead of mlx_vlm (docs/SPLASH-ENGINE-DESIGN.md): the launcher's
choice, the thinking limit's field name, sleep, the loaded check and the memory reading.
Nothing here starts Splash; its answers are the ones a real 1.8.2 server gave."""
import http.server
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from platform_twins import not_on_windows

import codec_heartbeat
import codec_models
import codec_thinking

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "start_model_server.sh"
SPLASH = "unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_M"
MLX = "lmstudio-community/Qwen4-35B-A3B-MLX-4bit"
ENTRY = {"id": SPLASH, "engine": "splash", "size_gb": 23.7}
off_windows = not_on_windows("the launcher of the Mac's model server, a bash script; on Windows CODEC starts no model server of its own")


def _cfg(model=SPLASH, base="http://127.0.0.1:8083/v1"):
    return {"llm_model": model, "llm_base_url": base, "extra_models": [ENTRY]}


# ── Launcher ─────────────────────────────────────────────────────────────────

def _launch(tmp_path, model, dry=True, **env):
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps(_cfg(model)))
    py = tmp_path / "venv" / "bin" / "python"
    py.parent.mkdir(parents=True, exist_ok=True)
    # Only the config read (`python -`) is real: a server start prints its arguments instead.
    py.write_text(f'#!/bin/sh\n[ "$1" = "-" ] && exec "{sys.executable}" -\necho "mlx $@"\n')
    py.chmod(0o755)
    for tool, says in (("sysctl", 68719476736), ("vm_stat", "nothing")):   # not this Mac's memory
        (tmp_path / tool).write_text(f"#!/bin/sh\necho {says}\n")
        (tmp_path / tool).chmod(0o755)
    fake = tmp_path / "splash-m1"
    if not fake.exists():
        fake.write_text('#!/bin/sh\necho "splash $@"\n')
        fake.chmod(0o755)
    return subprocess.run(
        ["/bin/bash", str(SCRIPT)], capture_output=True, text=True, timeout=30,
        env={"HOME": os.environ.get("HOME", "/tmp"), "PATH": f"{tmp_path}:/usr/bin:/bin", "CODEC_CONFIG": str(cfg),
             "CODEC_MODEL_WAIT_PATH": str(tmp_path / "model_waiting.json"),
             "CODEC_MODEL_VENV": str(tmp_path / "venv"), "CODEC_SPLASH_BIN": str(fake),
             **({"CODEC_LAUNCHER_DRY_RUN": "1"} if dry else {}), **env})


@off_windows
def test_launcher_starts_splash_for_its_own_entry_only(tmp_path):
    p = _launch(tmp_path, SPLASH, dry=False, MODEL_IDLE_UNLOAD_MIN="15")
    assert p.returncode == 0, p.stderr
    assert p.stdout.split()[:2] == ["splash", "serve"]
    for part in (f"--model {SPLASH}", "--host 127.0.0.1 --port 8083", "--max-cache-disk 0",
                 "--offline", "--idle-release 15m", "--default-reasoning-effort none"):
        assert part in p.stdout
    assert "--language-only" not in p.stdout      # the chat and the skills send pictures
    other = _launch(tmp_path, MLX, dry=False)
    assert other.stdout.startswith("mlx ") and f"--model {MLX}" in other.stdout


@off_windows
@pytest.mark.parametrize("value", ["", "0", "x"])
def test_launcher_without_a_sleep_setting_never_releases(tmp_path, value):
    assert "idle=off" in _launch(tmp_path, SPLASH, MODEL_IDLE_UNLOAD_MIN=value).stderr


@off_windows
def test_launcher_fails_when_splash_is_missing(tmp_path):
    """mlx_vlm cannot serve this id, so the start fails and the switch goes back."""
    p = _launch(tmp_path, SPLASH, CODEC_SPLASH_BIN=str(tmp_path / "none"))
    assert p.returncode == 1 and "not installed" in p.stderr


# ── The thinking limit ───────────────────────────────────────────────────────

def test_splash_gets_the_budget_under_the_name_it_reads():
    for model, key, other in ((SPLASH, "thinking_token_budget", "thinking_budget"),
                              (MLX, "thinking_budget", "thinking_token_budget")):
        payload = {"messages": []}
        codec_thinking.plan("think", model, _cfg(model)).apply(payload)
        assert payload[key] > 0 and other not in payload


def test_second_call_sends_no_budget():
    payload = {}
    codec_thinking.plan("think", SPLASH, _cfg()).second().apply(payload)
    assert not {"thinking_budget", "thinking_token_budget"} & set(payload)


# ── Sleep and the loaded check ───────────────────────────────────────────────

@pytest.fixture
def server(monkeypatch):
    class H(http.server.BaseHTTPRequestHandler):
        def _answer(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            srv.seen.append(self.path)
            code = srv.codes.pop(0) if srv.codes else 200
            body = json.dumps(srv.body).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        do_GET = do_POST = _answer

        def log_message(self, *a):
            pass
    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    srv.seen, srv.codes, srv.body = [], [], {}
    srv.cfg = _cfg(base=f"http://127.0.0.1:{srv.server_port}/v1")
    monkeypatch.setattr(codec_models, "_load_config", lambda: srv.cfg)
    monkeypatch.setattr(codec_models, "SPLASH_BUSY_RETRY_S", 0.0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


def test_sleep_waits_for_a_busy_splash(server, monkeypatch):
    server.codes = [409, 503, 200]
    assert codec_models.sleep_local_model()[0] == "unloaded"
    assert server.seen == ["/v1/memory/release"] * 3
    monkeypatch.setattr(codec_models, "SPLASH_BUSY_WAIT_S", 0.0)
    server.codes = [409]
    assert codec_models.sleep_local_model()[0] == "busy"
    server.codes = [500]
    assert codec_models.sleep_local_model()[0] == "error"


def test_loaded_check_reads_splash_status(server):
    for released, want in ((False, SPLASH), (True, None)):
        server.body = {"weights": {"released": released}}
        assert codec_models.health_model() == want
    assert set(server.seen) == {"/status"}
    server.body = {}
    assert codec_models.health_model() is None


# ── Memory ───────────────────────────────────────────────────────────────────

def test_footprint_counts_the_engine_child(monkeypatch):
    sizes = {"10": 300, "11": 25_000}

    def cmd(args):
        if args[0] == codec_heartbeat._PGREP:
            return "11\n"
        n = sizes.get(args[2])
        return None if n is None else f"    phys_footprint: {n} B\n"
    monkeypatch.setattr(codec_heartbeat, "_mem_cmd", cmd)
    assert codec_heartbeat.footprint_bytes(10) == 25_300
    del sizes["11"]
    assert codec_heartbeat.footprint_bytes(10) is None
