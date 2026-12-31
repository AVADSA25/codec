"""CODEC Alerting — dispatch alerts via Telegram, Email, Slack when components fail.

Configure in ~/.codec/config.json:
  "alerts": {
    "telegram": {"chat_id": "..."},   # bot token: the CODEC bot's Keychain slot
    "email": {"enabled": false, "smtp_host": "smtp.gmail.com", "smtp_port": 587,
              "from": "codec@you.com", "to": "you@you.com", "password": "app-password"},
    "slack": {"enabled": false, "webhook_url": "https://hooks.slack.com/..."},
    "extra_services": {
      "AVA Gateway": "http://127.0.0.1:4000/health/liveliness",
      "Postgres": "tcp://127.0.0.1:5433"
    }
  }

`extra_services` (2026-07 log review) extends the built-in CODEC probe set
with user infrastructure. Values are `http(s)://` URLs (any HTTP response
counts as up) or `tcp://host:port` (a successful connect counts as up).
Extra services get the same consecutive-failure alerting + recovery
notifications as built-ins but are NEVER auto-restarted — monitoring is
strictly read-only for them.

Remote alerts (27 Sep 2026 audit, item 6): with `alerts.telegram.chat_id` set,
alerts reach the owner's phone through the CODEC Telegram bot. The token comes
from the Keychain (`get_telegram_bot_token()`); a plaintext
`alerts.telegram.bot_token` is still honoured for older configs. Outbound only:
the bot's `telegram.allowed_chat_ids` stays empty, so it accepts no commands.
`alert_once` / `alert_resolved` send an ongoing problem once, repeat it at most
every 6 h, and send one message when it clears. Messages carry service names
and states only, never user data.
"""
import copy
import json
import logging
import os
import smtplib
import socket
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from email.mime.text import MIMEText
from typing import Optional

log = logging.getLogger("codec_alerts")

import codec_portable
from codec_config_path import config_path  # where config.json is (CODEC_CONFIG_PATH in tests)
ALERT_STATE_PATH = os.path.expanduser("~/.codec/alert_state.json")
# Which problems have alerted and when; shared by every process that runs the
# heartbeat (codec-heartbeat and the dashboard), so writes go through a lock.
ALERTS_SENT_PATH = os.path.expanduser("~/.codec/alerts_sent.json")
REPEAT_EVERY_S = 6 * 3600


def _load_config() -> dict:
    try:
        with open(config_path()) as f:
            return json.load(f)
    except Exception:
        return {}


def _load_state() -> dict:
    try:
        with open(ALERT_STATE_PATH) as f:
            return json.load(f)
    except Exception:
        return {}


def _save_state(state: dict, base: Optional[dict] = None):
    # Fix #9 Phase 1: atomic write (tmp+fsync+replace) so a crash mid-write
    # can't truncate the alert state.
    # P-083: under the file's lock (read_modify_write). With `base`, the state
    # this run loaded, only what this run changed is written over the file as it
    # is now, so codec_heartbeat.check_alerts' keys written meanwhile survive.
    import codec_jsonstore

    def _mutate(current):
        return state if base is None else codec_jsonstore.merge_changes(current, base, state)

    codec_jsonstore.read_modify_write(ALERT_STATE_PATH, _mutate)


# ── Alert Channels ──────────────────────────────────────────────────────

def _send_telegram(bot_token: str, chat_id: str, message: str) -> bool:
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    # Plain text: an alert quoting an error with "<" or "&" must not be
    # rejected by Telegram's HTML parser.
    data = json.dumps({"chat_id": chat_id, "text": message[:4000]}).encode()
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=10)
        return True
    except Exception as e:
        log.warning("Telegram alert failed: %s", e)
        return False


def _send_email(cfg: dict, subject: str, body: str) -> bool:
    try:
        msg = MIMEText(body)
        msg["Subject"] = subject
        msg["From"] = cfg["from"]
        msg["To"] = cfg["to"]
        with smtplib.SMTP(cfg["smtp_host"], cfg.get("smtp_port", 587)) as s:
            s.starttls()
            s.login(cfg["from"], cfg["password"])
            s.send_message(msg)
        return True
    except Exception as e:
        log.warning("Email alert failed: %s", e)
        return False


def _send_slack(webhook_url: str, message: str) -> bool:
    data = json.dumps({"text": message}).encode()
    req = urllib.request.Request(webhook_url, data=data, headers={"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=10)
        return True
    except Exception as e:
        log.warning("Slack alert failed: %s", e)
        return False


def _applescript_text(text: str) -> str:
    """Quote text for an AppleScript string literal: alert text can quote git
    or Python errors, and a stray double quote must not end the literal."""
    return " ".join(text.split()).replace("\\", "\\\\").replace('"', '\\"')


def _send_macos_notification(message: str):
    if codec_portable.WINDOWS:
        import codec_win
        codec_win.notify("CODEC Alert", message)
        return
    try:
        subprocess.run(
            ["osascript", "-e", f'display notification "{_applescript_text(message[:120])}" with title "CODEC Alert" sound name "Glass"'],
            capture_output=True, timeout=5,
        )
    except Exception:
        pass


def _telegram_target(alerts_cfg: dict):
    """(bot_token, chat_id) for owner alerts, or None when not configured."""
    tg = alerts_cfg.get("telegram") or {}
    chat_id = str(tg.get("chat_id") or "").strip()
    if not chat_id or tg.get("enabled") is False:
        return None
    token = tg.get("bot_token") or ""
    if not token:
        try:
            from codec_config import get_telegram_bot_token
            token = get_telegram_bot_token() or ""
        except Exception:
            token = ""
    return (token, chat_id) if token else None


def send_alert(level: str, message: str, subject: Optional[str] = None):
    """Dispatch alert to all configured channels.

    level: "critical", "warning", "info", "recovery"
    message: alert body text
    subject: optional email subject (defaults to "CODEC Alert: {level}")
    """
    cfg = _load_config()
    alerts_cfg = cfg.get("alerts", {})
    subject = subject or f"CODEC Alert: {level.upper()}"

    # Always send macOS notification
    _send_macos_notification(message)

    # Telegram
    target = _telegram_target(alerts_cfg)
    if target:
        _send_telegram(target[0], target[1], message)

    # Email
    em = alerts_cfg.get("email", {})
    if em.get("enabled") and em.get("from") and em.get("to"):
        _send_email(em, subject, message)

    # Slack
    sl = alerts_cfg.get("slack", {})
    if sl.get("enabled") and sl.get("webhook_url"):
        _send_slack(sl["webhook_url"], message)

    log.info("Alert dispatched [%s]: %s", level, message[:100])


def alert_once(key: str, level: str, message: str, *, repeat_s: int = REPEAT_EVERY_S,
               now: Optional[float] = None) -> bool:
    """Alert about an ongoing problem, at most once every `repeat_s` (6 h).
    `key` names the problem (e.g. "down:Dashboard"). Returns True if sent."""
    import codec_jsonstore
    now = time.time() if now is None else now
    decided = {"send": False}

    def _mutate(state):
        state = state if isinstance(state, dict) else {}
        problems = state.setdefault("problems", {})
        entry = problems.get(key) or {}
        if now - float(entry.get("last_sent", 0)) >= repeat_s:
            problems[key] = {"since": entry.get("since", now), "last_sent": now}
            decided["send"] = True
        return state

    codec_jsonstore.read_modify_write(ALERTS_SENT_PATH, _mutate)
    if decided["send"]:
        send_alert(level, message)
    return decided["send"]


def alert_resolved(key: str, message: str) -> bool:
    """If `key` alerted before, send one recovery message and forget it."""
    import codec_jsonstore
    decided = {"send": False}

    def _mutate(state):
        state = state if isinstance(state, dict) else {}
        decided["send"] = state.setdefault("problems", {}).pop(key, None) is not None
        return state

    codec_jsonstore.read_modify_write(ALERTS_SENT_PATH, _mutate)
    if decided["send"]:
        send_alert("recovery", message)
    return decided["send"]


def open_problems() -> list:
    """Keys of the problems that have alerted and not cleared yet."""
    try:
        with open(ALERTS_SENT_PATH) as f:
            return sorted((json.load(f).get("problems") or {}).keys())
    except Exception:
        return []


def _is_local_url(url: str) -> bool:
    host = (urllib.parse.urlparse(url or "").hostname or "").lower()
    return host in ("localhost", "127.0.0.1", "::1")


# ── Service Monitoring ──────────────────────────────────────────────────

# Both run on the local model server; skipped while chat uses a cloud model.
_LOCAL_MODEL_SERVICES = ("LLM (Qwen)", "Vision")
_CHAT_PROGRAM = "Chat model"  # Windows: the owner's own model program (Ollama) at the chat address

_SERVICES = {
    "LLM (Qwen)": "http://localhost:{llm_port}/v1/models",
    "Whisper STT": "http://localhost:{stt_port}/",
    "Kokoro TTS": "http://localhost:{tts_port}/v1/models",
    "Dashboard": "http://localhost:{dashboard_port}/api/health",
    "Vision": "http://localhost:{vision_port}/v1/models",
}


# Gateway errors: a proxy or tunnel (Cloudflare) answered because the service
# behind it did not. From a remote URL they mean the service is down.
_GATEWAY_DOWN = {502, 503, 504} | set(range(520, 531))


def _check_service(url: str, timeout: int = 5) -> bool:
    """Probe one service. `http(s)://` → GET (any HTTP response = up, except
    a gateway error from a remote URL); `tcp://host:port` → bare connect
    (for non-HTTP services like Postgres)."""
    if url.startswith("tcp://"):
        try:
            hostport = url[len("tcp://"):].rstrip("/")
            host, _, port = hostport.rpartition(":")
            with socket.create_connection((host or "127.0.0.1", int(port)),
                                          timeout=timeout):
                return True
        except Exception:
            return False
    try:
        # Cloudflare's browser check answers 403 (error 1010) to urllib's
        # default "Python-urllib" agent without asking the service at all.
        req = urllib.request.Request(url, method="GET", headers={"User-Agent": "CODEC-alerts/1.0"})
        urllib.request.urlopen(req, timeout=timeout)
        return True
    except urllib.error.HTTPError as e:
        # 4xx/5xx means the service is up, unless a gateway answered for it.
        return _is_local_url(url) or e.code not in _GATEWAY_DOWN
    except Exception:
        return False


def _is_listening(url: str, timeout: int = 2) -> bool:
    """Is something still accepting TCP connections on this URL's port?

    Distinguishes BUSY from DEAD. A single-threaded model server doing a large
    prefill (an 11k-token prompt at ~800 tok/s blocks for ~14s) cannot answer an
    HTTP probe inside `_check_service`'s 5s timeout — but its socket is still
    bound and accepting. A crashed process is not.

    Without this, one slow probe made the heartbeat auto-restart the model
    MID-GENERATION, which killed the user's in-flight chat request: the reply
    came back as reasoning-with-no-answer. Long prompts were self-destructing.
    """
    try:
        parsed = urllib.parse.urlparse(url if "//" in url else "//" + url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except Exception:
        return False


def _try_restart(service_pm2_name: str) -> bool:
    """Attempt to restart a service via PM2. Returns True if restart command succeeded."""
    try:
        if codec_portable.WINDOWS:
            import codec_win_supervisor
            return codec_win_supervisor.restart(service_pm2_name)
        env = os.environ.copy()
        env["PATH"] = "/opt/homebrew/opt/node@22/bin:/opt/homebrew/bin:" + env.get("PATH", "")
        subprocess.run(
            ["/opt/homebrew/bin/pm2", "restart", service_pm2_name],
            capture_output=True, timeout=15, env=env,
        )
        time.sleep(5)  # Wait for service to come up
        return True
    except Exception:
        return False


# PM2 name mapping for auto-restart. Only built-in CODEC services appear
# here — extra_services entries are intentionally absent (never restarted).
# 2026-07 log review: the old names "qwen35b" / "qwen-vision" didn't match
# any live PM2 process (the real one is "qwen3.6"), so LLM/Vision
# auto-restart had been silently no-op'ing.
_PM2_NAMES = {
    "LLM (Qwen)": "qwen3.6",
    "Whisper STT": "whisper-stt",
    "Kokoro TTS": "kokoro-82m",
    "Dashboard": "codec-dashboard",
    "Vision": "qwen3.6",
}


def _model_paused() -> bool:
    """The local model server is off on purpose: an image job paused it, or its launcher waits
    for memory (codec_models.pause_live, model_waiting)."""
    try:
        import codec_models
        return codec_models.pause_live() or codec_models.model_waiting() is not None
    except Exception:
        return False


def _starting(procs, name: str, now_ts: float) -> bool:
    """Is this built-in service's PM2 app still in its 5-minute start grace?
    The rule is codec_models.pm2_app_loading, applied to the heartbeat's own
    `pm2 jlist` list (P-059). No list, no PM2 app, or any error: False."""
    pm2_name = _PM2_NAMES.get(name)
    if not pm2_name or not procs:
        return False
    try:
        import codec_models
        return codec_models.pm2_app_loading(procs, pm2_name, now_ts)
    except Exception:
        return False


def check_services_and_alert(procs=None, now_ts: Optional[float] = None):
    """Check all services, attempt restart on failure, send alerts.

    Uses consecutive failure counting — alert fires after 2 consecutive failures.

    `procs` is the `pm2 jlist` list the heartbeat already holds: a built-in
    whose PM2 app started under 5 min ago is still loading, so its failed
    probe is neither counted nor restarted (P-059). Without it every failed
    probe counts, as before. `now_ts` (epoch seconds) is the clock, for tests.
    """
    cfg = _load_config()
    state = _load_state()
    base = copy.deepcopy(state)  # P-083: what this run loaded, for _save_state's merge
    now_ts = time.time() if now_ts is None else now_ts
    now = datetime.fromtimestamp(now_ts).isoformat()

    # On an automatic cloud fallback (codec_models.ensure_llm_available) the
    # local server is down by accident, not on purpose: keep probing it at its
    # own address, and keep restarting a crashed one, so CODEC can switch back.
    auto_fallback = isinstance(cfg.get("llm_auto_fallback_active"), dict)
    llm_url = cfg.get("llm_base_url", "http://localhost:8083")
    if auto_fallback:
        llm_url = (cfg.get("llm_local_restore") or {}).get("llm_base_url") or "http://localhost:8083/v1"

    # Resolve ports from config
    ports = {
        "llm_port": llm_url.split(":")[-1].split("/")[0],
        "stt_port": cfg.get("stt_url", "http://localhost:8084").split(":")[-1].split("/")[0],
        "tts_port": cfg.get("tts_url", "http://localhost:8085").split(":")[-1].split("/")[0],
        "dashboard_port": cfg.get("dashboard_port", 8090),
        "vision_port": cfg.get("vision_base_url", "http://localhost:8083").split(":")[-1].split("/")[0],
    }

    failures = state.get("consecutive_failures", {})
    state.get("last_alert", {})

    # Built-ins (port-templated) + user extras (literal URLs, read-only).
    all_services = {name: url_tpl.format(**ports)
                    for name, url_tpl in _SERVICES.items()}
    if codec_portable.WINDOWS and procs is not None:
        # Only what the list shows is watched, CODEC's own model server only while chat uses it,
        # and the owner's model program when the chat address is on this PC.
        ours = {p.get("name") for p in procs} | {"codec-dashboard"}
        all_services = {n: url for n, url in all_services.items() if _PM2_NAMES.get(n) in ours}
        if ports["llm_port"] == "8083":
            all_services.pop("Vision", None)         # the same server: one alert is enough
        else:                                        # its service has nothing to do and says so by ending
            for name in _LOCAL_MODEL_SERVICES:
                all_services.pop(name, None)
        if _is_local_url(llm_url) and ports["llm_port"] != "8083":
            all_services[_CHAT_PROGRAM] = llm_url.rstrip("/") + "/models"
    extras = cfg.get("alerts", {}).get("extra_services", {}) or {}
    for name, url in extras.items():
        all_services.setdefault(str(name), str(url))

    # While CODEC answers from a cloud model picked by hand, the local model
    # server (chat + vision on one process) is off on purpose: do not probe or
    # alert on it.
    if not auto_fallback and not _is_local_url(cfg.get("llm_base_url", "http://localhost:8083")):
        for name in _LOCAL_MODEL_SERVICES:
            if all_services.pop(name, None) is not None:
                failures[name] = 0
                alert_resolved(f"down:{name}", f"CODEC: {name} is no longer checked while chat uses the cloud model.")

    # A service taken off the watch list (an extra_services entry removed) is never probed
    # again, so its open alert and counters stayed for good (SENTORA, 29 Oct to 25 Nov 2026):
    # forget them and close its alert with one message.
    for name in [n for n in failures if n not in all_services]:
        failures.pop(name)
    for key in [k for k in state if k.startswith("down_since_") and k[len("down_since_"):] not in all_services]:
        del state[key]
    for key in open_problems():
        kind, _, name = key.partition(":")
        if kind == "down" and name not in all_services:
            alert_resolved(key, f"CODEC: {name} is no longer checked.")

    # Dedupe probes by resolved URL — LLM and Vision usually share one
    # qwen process on :8083; probing it twice double-counted every blip.
    _probe_cache: dict = {}

    # An image job paused the local model server on purpose (docs/IMAGE-JOB-MEMORY-DESIGN.md):
    # while its marker is live (owner alive, not past its time) the server is neither
    # counted down nor restarted; the job starts it again itself. A stale marker counts
    # as absent, so a pause that went wrong is caught here as before.
    model_paused = _model_paused()

    for name, url in all_services.items():
        if model_paused and name in _LOCAL_MODEL_SERVICES:
            log.info("%s is off on purpose (image job, or no memory for it): not checked", name)
            continue
        if url not in _probe_cache:
            _probe_cache[url] = _check_service(url)
        up = _probe_cache[url]

        if up:
            prev_fails = failures.get(name, 0)
            if prev_fails >= 2:
                # Recovery — was down, now up (one message, only if it alerted)
                downtime = state.get(f"down_since_{name}", "unknown")
                alert_resolved(
                    f"down:{name}",
                    f"CODEC RECOVERED: {name} is back online. Was down since {downtime}.",
                )
            failures[name] = 0
            if f"down_since_{name}" in state:
                del state[f"down_since_{name}"]
        else:
            # STARTING IS NOT DOWN (P-059). The model server binds its port only
            # once its model is loaded; restarting it there threw the load away
            # and began a second one. Inside its PM2 app's first 5 minutes a
            # failed probe is not counted and restarts nothing. After that the
            # rule below is unchanged: one failed probe restarts the app.
            if _starting(procs, name, now_ts):
                log.info("%s not answering yet; its PM2 app started under 5 min ago, "
                         "so this probe is not counted and nothing is restarted", name)
                continue

            failures[name] = failures.get(name, 0) + 1

            if failures[name] == 1:
                state[f"down_since_{name}"] = now

            # BUSY IS NOT DOWN. If the port still accepts connections, the
            # process is alive and merely too busy to answer inside the probe
            # timeout — the normal state for a model server mid-prefill on a
            # long prompt. Restarting it there killed the user's in-flight
            # request and returned an empty answer. Never restart on that;
            # a genuinely crashed process stops listening and still recovers.
            if _is_listening(url):
                failures[name] = 0
                if f"down_since_{name}" in state:
                    del state[f"down_since_{name}"]
                log.info(
                    "%s slow to answer but still listening — treating as busy, "
                    "not restarting", name,
                )
                continue

            if failures[name] == 1:
                # First failure — try auto-restart (with cooldown to prevent
                # restart loops). extra_services never appear in _PM2_NAMES,
                # so they can never be restarted from here. Cooldown is keyed
                # by PM2 process name (not display name) so two entries
                # sharing one process (LLM + Vision → qwen3.6) can't
                # double-restart it in a single pass.
                pm2_name = _PM2_NAMES.get(name)
                last_restart_key = f"last_restart_{pm2_name}"
                last_restart = state.get(last_restart_key, "")
                cooldown_ok = True
                if last_restart:
                    try:
                        elapsed = (datetime.fromisoformat(now) - datetime.fromisoformat(last_restart)).total_seconds()
                        if elapsed < 300:  # 5-minute cooldown between restarts
                            cooldown_ok = False
                            log.info("Skipping auto-restart for %s — last restart was %ds ago (cooldown 300s)", name, int(elapsed))
                    except Exception:
                        pass
                if pm2_name and cooldown_ok:
                    log.info("Auto-restarting %s (%s)...", name, pm2_name)
                    state[last_restart_key] = now
                    _try_restart(pm2_name)
                    time.sleep(15)  # Vision model needs ~15s to load
                    # Re-check after restart
                    if _check_service(url):
                        failures[name] = 0
                        _probe_cache[url] = True  # later names on this URL see the recovery
                        log.info("%s auto-restarted successfully", name)
                        alert_resolved(f"down:{name}", f"CODEC RECOVERED: {name} auto-restarted successfully.")
                        continue

            if codec_portable.WINDOWS and failures[name] >= 2 and name == _CHAT_PROGRAM:
                alert_once(
                    f"down:{name}",
                    "critical",
                    "CODEC ALERT: the program that runs your chat model on this PC (for example Ollama) does not "
                    "answer. CODEC cannot use that model until you start it again.",
                )
            elif failures[name] >= 2:
                # 2 consecutive failures — alert (then at most every 6 h)
                alert_once(
                    f"down:{name}",
                    "critical",
                    f"CODEC ALERT: {name} is not responding.\n"
                    f"Down since: {state.get(f'down_since_{name}', 'unknown')}\n"
                    f"Auto-restart attempted. Manual intervention needed.",
                )

    # Disk space check
    try:
        import shutil
        usage = shutil.disk_usage("/")
        free_gb = usage.free / (1024 ** 3)
        if free_gb < 0.5:
            alert_once("disk_low", "critical", f"CODEC ALERT: Disk space critically low — only {free_gb:.1f} GB free!")
        else:
            alert_resolved("disk_low", f"CODEC RECOVERED: disk space is back to {free_gb:.1f} GB free.")
    except Exception as e:
        log.warning("Disk space check failed: %s", type(e).__name__)

    state["consecutive_failures"] = failures
    state["last_check"] = now
    _save_state(state, base=base)
