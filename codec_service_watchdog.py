"""CODEC service watchdog: is each local service answering, and if it is dead, restart it.

PM2 already restarts a service whose process exits. It cannot see a process that is still
there but no longer serves its port, or one it gave up on ("errored"). This daemon (PM2 app
`codec-service-watchdog`) closes that gap: the three model services every 60 s, the MCP
bridge (codec-mcp-http) every 10 s. Design: docs/SERVICE-WATCHDOG-DESIGN.md.

Skills use the same check through `ensure_up(service)`: TCP check, restart if dead, wait 3 s,
check once more.

A service is restarted only when its port refuses connections. One that accepts them but is
slow is BUSY (a model reading a long prompt), and a restart there would kill the answer in
progress. The one exception is the MCP bridge, whose event loop is never busy: 60 s of
silence there means it hangs.

Never touched: an app the owner stopped, one still starting, the model server while an image
job has it paused, a model switch runs or chat uses a cloud model, and UI-TARS (port 8087),
which starts on demand and stops itself.

Kill switch: SERVICE_WATCHDOG_ENABLED=false (checks and restarts nothing).
"""
import contextlib
import json
import logging
import os
import shutil
import subprocess
import time
import urllib.parse
from typing import Optional

import codec_alerts
import codec_jsonstore
import codec_portable

log = logging.getLogger("codec_service_watchdog")

STATE_DIR = os.environ.get("CODEC_SERVICE_WATCHDOG_DIR") or os.path.expanduser("~/.codec")
STATE_PATH = os.path.join(STATE_DIR, "service_watchdog.json")   # when each app was restarted
LOCK_PATH = os.path.join(STATE_DIR, "service_watchdog.lock")    # one restart at a time, all processes

TICK_S = 10            # the MCP bridge is checked every tick
MODEL_EVERY = 6        # the model services every 6th tick: 60 s
MAX_RESTARTS_PER_HOUR = 3
BRIDGE_HUNG_TICKS = 6  # 60 s without an answer on an open port
SLOW_ALERT_TICKS = 10  # a model service slow for 10 checks (10 min): tell the owner, restart nothing
SKILL_RETRY_S = 3

# service -> (name for people, PM2 app, config key of its URL, default URL, path to ask)
SERVICES = {
    "llm": ("The local model", "qwen3.6", "llm_base_url", "http://localhost:8083/v1", "/health"),
    "stt": ("Speech recognition", "whisper-stt", "stt_url", "http://localhost:8084", "/"),
    "tts": ("The voice", "kokoro-82m", "tts_url", "http://localhost:8085", "/v1/models"),
    "mcp": ("The MCP bridge", "codec-mcp-http", None, "http://127.0.0.1:8091", "/metrics"),
}
MODEL_SERVICES = ("llm", "stt", "tts")


def enabled() -> bool:
    if codec_portable.WINDOWS:
        import codec_models
        if codec_models._supervisor_kind(None) == "windows":
            return False  # no model or voice server of CODEC's own there, and its supervisor restarts the rest
    return os.environ.get("SERVICE_WATCHDOG_ENABLED", "true").lower() != "false"


def _url(service: str, cfg: dict) -> Optional[str]:
    """The service's base URL from config.json, or None when it is switched off ("") or
    not on this Mac."""
    _, _, key, default, _ = SERVICES[service]
    raw = str(cfg.get(key, default) if key else default)
    if not codec_alerts._is_local_url(raw):
        return None
    parsed = urllib.parse.urlparse(raw)
    return f"{parsed.scheme}://{parsed.hostname}:{parsed.port or 80}"


def check(service: str, url: str) -> str:
    """"up", "slow" (accepts connections, no answer in 5 s) or "down" (refuses them)."""
    if codec_alerts._check_service(url + SERVICES[service][4]):
        return "up"
    return "slow" if codec_alerts._is_listening(url) else "down"


# ── Restart ─────────────────────────────────────────────────────────────

def _pm2() -> str:
    return shutil.which("pm2") or "/opt/homebrew/bin/pm2"


def _pm2_run(args: list, timeout: int) -> Optional[subprocess.CompletedProcess]:
    env = dict(os.environ)
    env["PATH"] = "/opt/homebrew/opt/node@22/bin:/opt/homebrew/bin:" + env.get("PATH", "")
    try:
        return subprocess.run([_pm2(), *args], capture_output=True, text=True, timeout=timeout, env=env)
    except (OSError, subprocess.SubprocessError):
        return None


def _pm2_list() -> list:
    r = _pm2_run(["jlist"], 20)
    try:
        procs = json.loads(r.stdout) if r else []
    except ValueError:
        procs = []
    return procs if isinstance(procs, list) else []


def _hold(service: str, cfg: dict) -> str:
    """Why this service must be left alone right now, or ""."""
    import codec_models
    app = SERVICES[service][1]
    if codec_models._supervisor_kind(cfg) != "pm2":
        return "not_pm2"
    if service == "llm" and codec_models.model_waiting() is not None:
        return "waiting_for_memory"
    if service == "llm" and codec_alerts._model_paused():
        return "paused_for_image_job"
    procs = _pm2_list()
    proc = next((p for p in procs if isinstance(p, dict) and p.get("name") == app), None)
    if proc is None:
        return "not_in_pm2"
    if (proc.get("pm2_env") or {}).get("status") in ("stopped", "stopping"):
        return "stopped_by_owner"
    if codec_models.pm2_app_loading(procs, app):
        return "starting"
    return ""


@contextlib.contextmanager
def _one_restart():
    """Yields False when another process is already restarting something."""
    os.makedirs(STATE_DIR, exist_ok=True)
    fd = os.open(LOCK_PATH, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            codec_jsonstore.lock_fd(fd, blocking=False)
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        os.close(fd)


def _take_budget(app: str, now: float) -> bool:
    """Count one restart of `app`; False when it already had its three this hour."""
    taken = {"ok": False}

    def _mutate(state):
        state = state if isinstance(state, dict) else {}
        recent = [t for t in state.get(app, []) if now - t < 3600]
        if len(recent) < MAX_RESTARTS_PER_HOUR:
            recent.append(now)
            taken["ok"] = True
        state[app] = recent
        return state

    codec_jsonstore.read_modify_write(STATE_PATH, _mutate)
    return taken["ok"]


def restart(service: str, url: str, why: str, cfg: Optional[dict] = None) -> str:
    """Restart a dead service through PM2. Returns "restarted", "failed" or why it was left
    alone. Writes one log line and one audit line for every attempt."""
    import codec_models
    cfg = codec_alerts._load_config() if cfg is None else cfg
    title, app = SERVICES[service][:2]
    with _one_restart() as mine:
        if not mine:
            return "restart_in_progress"
        # A model switch stops and starts the same app; it holds this lock while it does.
        switch = codec_models._switch_lock(blocking=False) if service == "llm" else contextlib.nullcontext(True)
        with switch as free:
            reason = _hold(service, cfg) if free else "model_switch"
            if not reason and why == "down" and codec_alerts._is_listening(url):
                reason = "back"   # it came back while we waited for the lock
            if not reason and not _take_budget(app, time.time()):
                reason = "budget"
                codec_alerts.alert_once(
                    f"watchdog:{app}", "critical",
                    f"CODEC ALERT: {title} ({app}) keeps failing: {MAX_RESTARTS_PER_HOUR} restarts "
                    "in an hour did not fix it. It needs a look.")
            if reason:
                log.info("port %s (%s) %s, left alone: %s", urllib.parse.urlparse(url).port, app, why, reason)
                return reason
            r = _pm2_run(["restart", app], 60)
    result = "restarted" if r is not None and r.returncode == 0 else "failed"
    log.warning("port %s (%s) %s: pm2 restart %s", urllib.parse.urlparse(url).port, app, why, result)
    try:
        from codec_audit import log_event
        log_event("service_watchdog_restart", "codec-service-watchdog", f"{app} {why}: {result}",
                  level="warning", outcome="ok" if result == "restarted" else "error",
                  extra={"app": app, "port": urllib.parse.urlparse(url).port, "why": why, "result": result})
    except Exception:
        log.exception("audit line not written")
    return result


# ── For skills ──────────────────────────────────────────────────────────

def ensure_up(service: str) -> Optional[str]:
    """Call this before a skill uses a local service. None: go ahead. Otherwise one sentence
    for the owner. A dead service is restarted and checked once more after 3 s."""
    if not enabled():
        return None
    try:
        cfg = codec_alerts._load_config()
        url = _url(service, cfg)
        if url is None or codec_alerts._is_listening(url):
            return None
        result = restart(service, url, "down", cfg)
        if result == "waiting_for_memory":
            import codec_models
            return codec_models.waiting_message()
        time.sleep(SKILL_RETRY_S)
        if codec_alerts._is_listening(url):
            return None
    except Exception:
        log.exception("service check failed")
        return None   # a broken check never blocks the skill
    if result in ("not_pm2", "not_in_pm2"):
        return None   # not ours to restart: the skill says what it always said
    title = SERVICES[service][0]
    if result == "paused_for_image_job":
        return f"{title} is paused while an image is being made. Try again when it is done."
    if result in ("restarted", "starting", "restart_in_progress", "model_switch"):
        return f"{title} was down and is starting again. Try again in about 30 seconds."
    return f"{title} is not running and could not be restarted."


# ── Daemon ──────────────────────────────────────────────────────────────

def tick(n: int, misses: dict, cfg: Optional[dict] = None) -> None:
    """One round, every TICK_S. `misses` holds the checks each service has failed in a row."""
    cfg = codec_alerts._load_config() if cfg is None else cfg
    due = ["mcp"] + (list(MODEL_SERVICES) if n % MODEL_EVERY == 0 else [])
    for service in due:
        url = _url(service, cfg)
        if url is None:
            continue
        title, app = SERVICES[service][:2]
        state = check(service, url)
        if state == "up":
            if misses.pop(service, 0):
                log.info("port %s (%s) answers again", urllib.parse.urlparse(url).port, app)
            codec_alerts.alert_resolved(f"watchdog:{app}", f"CODEC RECOVERED: {title} ({app}) answers again.")
            continue
        misses[service] = misses.get(service, 0) + 1
        if state == "down":
            restart(service, url, "down", cfg)
        elif service == "mcp":
            if misses[service] >= BRIDGE_HUNG_TICKS:
                restart(service, url, "hung", cfg)
                misses[service] = 0
        elif misses[service] == SLOW_ALERT_TICKS:
            codec_alerts.alert_once(
                f"watchdog:{app}", "warning",
                f"CODEC: {title} ({app}) has not answered for {SLOW_ALERT_TICKS} minutes but its port "
                "is open, so it was not restarted.")


def run_daemon() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    if codec_portable.WINDOWS and not enabled():
        log.info("watching nothing: on Windows CODEC's own supervisor starts a service again when it ends")
        return
    log.info("watching %s", ", ".join(f"{s[1]}" for s in SERVICES.values()) if enabled() else "nothing: switched off")
    n, misses = 0, {}
    while True:
        started = time.monotonic()
        if enabled():
            try:
                tick(n, misses)
            except Exception:
                log.exception("round failed")
        n += 1
        time.sleep(max(1.0, TICK_S - (time.monotonic() - started)))


if __name__ == "__main__":
    run_daemon()
