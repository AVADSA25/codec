"""CODEC Cortex API routes.

C3 / SR-38: extracted from codec_dashboard.py. Cortex is the live
neural architecture map UI; these endpoints feed it with per-service
health, skill list, PM2 logs, and restart actions.
"""
from __future__ import annotations

import asyncio
import json
import subprocess
import time

from fastapi import APIRouter

import codec_portable
from codec_audit import log_event

router = APIRouter()

# ── Windows: CODEC's own supervisor instead of PM2 ───────────────────────────
_WINDOWS_NODES = {"codec": "dispatch", "codec-mcp-http": "mcp", "codec-agent-runner": "project",  # the map's names for these
                  "whisper-stt": "whisper", "kokoro-82m": "kokoro"}
_ANSWERED = {}  # model address outside this PC: when it last answered; asked again after 10 minutes, not every 15 s
_NO_SERVICE = "CODEC has no service of its own for this on Windows."


def _address_state(url: str) -> str:
    """'ok' when the owner's model address answers, 'err' when it does not, 'off' when there is none."""
    import codec_alerts
    import codec_models
    if not url:
        return "off"
    if codec_models.same_server(url, codec_models.DEFAULT_BASE_URL):
        import codec_win_llm
        return "off" if codec_win_llm.missing() else "ok" if codec_win_llm.up() else "err"
    outside = not codec_alerts._is_local_url(url)
    if outside and time.monotonic() - _ANSWERED.get(url, -600) < 600:
        return "ok"
    if not codec_alerts._check_service(url.rstrip("/") + "/models", timeout=3):
        return "err"
    if outside:
        _ANSWERED[url] = time.monotonic()
    return "ok"


def _windows_health() -> dict:
    """The same answer there: the owner's model address and the services CODEC's supervisor runs. 'off' is a part
    that is not there or was stopped, so the map does not call it down."""
    import codec_alerts
    import codec_config
    import codec_models
    import codec_win_supervisor
    cfg = codec_config.load_config()
    chat, pictures = (str(cfg.get(k) or "") for k in ("llm_base_url", "vision_base_url"))
    if (not pictures or codec_models.same_server(pictures, codec_models.DEFAULT_BASE_URL)) and (
            cfg.get("vision_model") or not codec_alerts._is_local_url(chat)
            or codec_models.same_server(chat, codec_models.DEFAULT_BASE_URL)):
        pictures = chat  # as codec_vision: a chat model on this PC gets pictures only with vision_model set
    state = {url: _address_state(url) for url in {chat, pictures}}
    results = {"qwen": state[chat], "vision": state[pictures], "whisper": "off", "kokoro": "off"}
    running = {p["name"]: p["pm2_env"]["status"] for p in codec_win_supervisor.jlist()}
    for s in codec_win_supervisor.services():
        if s["name"] == "qwen3.6":                    # "qwen" above says it
            continue
        status = running.get(s["name"], "stopped")
        nid = _WINDOWS_NODES.get(s["name"], s["name"].replace("codec-", "").replace("-", "_"))
        results[nid] = "ok" if status == "online" else "off" if status == "stopped" else "err"
    results["dashboard"] = "ok"
    return results


def _windows_log(name: str) -> str:
    import codec_win_supervisor
    if name not in [s["name"] for s in codec_win_supervisor.services()]:
        return _NO_SERVICE
    try:
        return codec_win_supervisor.tail(name, 30)
    except FileNotFoundError:
        return "No log yet."


def _windows_restart(service: str, name: str) -> dict:
    import codec_win_supervisor
    try:
        if name not in [s["name"] for s in codec_win_supervisor.services()]:
            return {"ok": False, "error": _NO_SERVICE}
        if not codec_win_supervisor.restart(name):
            return {"ok": False, "error": f"{name} did not start again. Choose Stop CODEC in the Start menu, then open CODEC again."}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    log_event("service_restart", "codec-dashboard",
              f"Service restart: {service}",
              extra={"service": service})
    return {"ok": True, "service": service, "pm2_name": name, "action": "restarted"}


@router.get("/api/cortex/health")
async def cortex_health():
    """Proxy health checks for CORTEX visualization."""
    if codec_portable.WINDOWS:
        import codec_supervisor
        if await asyncio.to_thread(codec_supervisor.kind) == "windows":
            return await asyncio.to_thread(_windows_health)
    import httpx
    checks = [
        {"id": "qwen", "port": 8083, "path": "/v1/models"},
        {"id": "vision", "port": 8083, "path": "/v1/models"},
        {"id": "whisper", "port": 8084, "path": "/"},
        {"id": "kokoro", "port": 8085, "path": "/v1/models"},
    ]
    results = {}
    async with httpx.AsyncClient(timeout=3.0) as client:
        for c in checks:
            try:
                r = await client.get(f"http://localhost:{c['port']}{c['path']}")
                results[c["id"]] = "ok" if r.status_code in (200, 404) else "err"
            except Exception:
                results[c["id"]] = "err"
    # Also check PM2 processes (P-032: or the LaunchAgents, in PM2's shape, on a launchd Mac)
    try:
        import codec_supervisor
        if await asyncio.to_thread(codec_supervisor.kind) == "launchd":
            procs = await asyncio.to_thread(codec_supervisor.launchd_jlist)
        else:
            out = await asyncio.to_thread(
                subprocess.check_output,
                ["/opt/homebrew/bin/pm2", "jlist"], timeout=5, stderr=subprocess.DEVNULL
            )
            procs = json.loads(out)
        pm2_map = {p["name"]: p["pm2_env"]["status"] for p in procs}
        for name, status in pm2_map.items():
            if "codec" in name.lower() or name in ("qwen3.6", "whisper-stt", "kokoro-82m"):
                nid = name.replace("codec-", "").replace("-", "_")
                if nid not in results:
                    results[nid] = "ok" if status == "online" else "err"
    except Exception:
        pass
    results["dashboard"] = "ok"
    return results


@router.get("/api/cortex/skills")
async def cortex_skills():
    """Return all loaded skills for CORTEX visualization.

    A-4: reads from the canonical codec_dispatch registry (lazy AST scan +
    custom_triggers overlay) instead of the legacy codec_core.loaded_skills.
    P2.15: also the crew count, for Cortex's live text."""
    from codec_agents import CREW_REGISTRY
    from codec_dispatch import registry
    if not registry.names():
        registry.scan()
    result = [
        {"name": name, "triggers": registry.get_triggers(name)}
        for name in registry.names()
    ]
    result.sort(key=lambda x: x["name"])
    return {"skills": result, "count": len(result), "crew_count": len(CREW_REGISTRY)}


@router.get("/api/cortex/logs/{service}")
async def cortex_logs(service: str):
    """Return last 30 lines of PM2 logs for a service."""
    # Map CORTEX node IDs to PM2 process names
    PM2_MAP = {
        "qwen": "qwen3.6", "vision": "qwen3.6", "whisper": "whisper-stt",
        "kokoro": "kokoro-82m", "dashboard": "codec-dashboard", "dispatch": "open-codec",
        "heartbeat": "codec-heartbeat", "watcher": "codec-hotkey",
        "f18": "open-codec", "f16": "open-codec", "f13": "open-codec",
        "wake": "open-codec", "screenshot": "open-codec", "document": "open-codec",
    }
    pm2_name = PM2_MAP.get(service, f"codec-{service}")
    if codec_portable.WINDOWS and pm2_name == "open-codec":
        pm2_name = "codec"
    try:
        if codec_portable.WINDOWS:
            return {"service": service, "pm2_name": pm2_name, "logs": await asyncio.to_thread(_windows_log, pm2_name)}
        result = (await asyncio.to_thread(
            subprocess.check_output,
            ["/opt/homebrew/bin/pm2", "logs", pm2_name, "--lines", "30", "--nostream"],
            timeout=5, stderr=subprocess.STDOUT
        )).decode("utf-8", errors="replace")
        return {"service": service, "pm2_name": pm2_name, "logs": result}
    except Exception as e:
        return {"service": service, "pm2_name": pm2_name, "logs": f"Error: {e}"}


@router.post("/api/cortex/restart/{service}")
async def cortex_restart(service: str):
    """Restart a PM2 service from CORTEX."""
    PM2_MAP = {
        "qwen": "qwen3.6", "vision": "qwen3.6", "whisper": "whisper-stt",
        "kokoro": "kokoro-82m", "dashboard": "codec-dashboard", "dispatch": "open-codec",
        "heartbeat": "codec-heartbeat", "watcher": "codec-hotkey",
    }
    pm2_name = PM2_MAP.get(service)
    if not pm2_name:
        return {"ok": False, "error": f"Unknown service: {service}"}
    if codec_portable.WINDOWS:
        return await asyncio.to_thread(_windows_restart, service, "codec" if pm2_name == "open-codec" else pm2_name)
    try:
        await asyncio.to_thread(
            subprocess.check_output,
            ["/opt/homebrew/bin/pm2", "restart", pm2_name],
            timeout=10, stderr=subprocess.STDOUT
        )
        log_event("service_restart", "codec-dashboard",
                  f"Service restart: {service}",
                  extra={"service": service})
        return {"ok": True, "service": service, "pm2_name": pm2_name, "action": "restarted"}
    except Exception as e:
        return {"ok": False, "error": str(e)}
