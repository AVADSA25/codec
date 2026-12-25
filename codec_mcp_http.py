"""CODEC MCP Server — HTTP transport with OAuth 2.1 for remote Claude access.

Exposes the same 50+ skills as `codec_mcp.py` but over streamable-http with
MCP-spec-compliant OAuth 2.1 (Dynamic Client Registration + Authorization Code
flow). Claude.ai custom connectors only accept OAuth; this unlocks them.

Architecture:
    claude.ai  →  Cloudflare tunnel  →  FastAPI :8091 (OAuth + MCP)  →  skills

Adds:
  - Token-bucket rate limiter on /mcp (per client IP, default 60/min)
  - Deep /health endpoint (memory DB, Kokoro TTS, Qwen LLM reachability)
  - /metrics endpoint (JSON counters: requests, errors, avg latency)

Run:   pm2 start ecosystem.config.js --only codec-mcp-http
Env:   CODEC_MCP_HTTP_PORT       (default 8091)
       CODEC_MCP_HTTP_HOST       (default 127.0.0.1)
       CODEC_MCP_PUBLIC_BASE_URL (default https://codec-mcp.avadigital.ai;
                                 codec-mcp.lucyvpa.com still serves the same
                                 backend as a fallback but the OAuth metadata
                                 the well-known endpoints advertise comes from
                                 this var)
       CODEC_MCP_RATE_PER_MIN    (default 60)
"""
import json
import os
import sys
import logging
import time
import threading
from collections import defaultdict, deque

_REPO_DIR = os.path.dirname(os.path.abspath(__file__))
if _REPO_DIR not in sys.path:
    sys.path.insert(0, _REPO_DIR)

# Mark transport BEFORE importing codec_config so the strict HTTP blocklist
# applies (python_exec, file_ops, ax_control excluded from HTTP reach).
os.environ["CODEC_MCP_TRANSPORT"] = "http"

from codec_oauth_provider import PersistentOAuthProvider
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions

from codec_mcp import build_mcp  # side-effect-free factory
import codec_portable
import uvicorn

log = logging.getLogger("codec_mcp_http")
logging.basicConfig(level=logging.INFO, format="[codec-mcp-http] %(message)s")


# ---------- Rate limiter (per-IP sliding window) ----------
_RATE_LOCK = threading.Lock()
_RATE_WINDOW: dict[str, deque] = defaultdict(deque)
_RATE_LIMIT = int(os.environ.get("CODEC_MCP_RATE_PER_MIN", "60"))
# H-5 (PR-4G-2): periodic idle-IP eviction bookkeeping.
_RATE_LAST_EVICT = 0.0
_RATE_EVICT_INTERVAL = 60  # at most one O(N) sweep per minute


def _rate_check(ip: str) -> bool:
    """Return True if under limit, False if rate-limited."""
    global _RATE_LAST_EVICT
    now = time.time()
    cutoff = now - 60
    with _RATE_LOCK:
        q = _RATE_WINDOW[ip]
        while q and q[0] < cutoff:
            q.popleft()
        # H-5: evict IPs idle for >60s so _RATE_WINDOW can't grow unbounded as
        # claude.ai rotates source IPs. A silent IP is never re-checked (its
        # deque never drains to empty), so we evict on "newest entry stale"
        # (dq[-1] < cutoff) OR empty. Gated to once/_RATE_EVICT_INTERVAL so the
        # O(N) sweep isn't paid per request; the current ip is skipped (it's
        # about to append below).
        if now - _RATE_LAST_EVICT > _RATE_EVICT_INTERVAL:
            for stale_ip in [k for k, dq in _RATE_WINDOW.items()
                             if k != ip and (not dq or dq[-1] < cutoff)]:
                del _RATE_WINDOW[stale_ip]
            _RATE_LAST_EVICT = now
        if len(q) >= _RATE_LIMIT:
            return False
        q.append(now)
        return True


# ---------- Metrics ----------
_METRICS = {
    "started_at": time.time(),
    "requests_total": 0,
    "requests_error": 0,
    "rate_limited": 0,
    "latency_ms_sum": 0.0,
}
_METRICS_LOCK = threading.Lock()


# ---------- OAuth state availability (for /health) ----------
# Legacy plaintext path. Since PR-2B the provider keeps state in Keychain and
# only writes this file when a Keychain write fails, so its absence is normal.
_OAUTH_STATE_FILE = os.path.expanduser("~/.codec/oauth_state.json")
_OAUTH_CHECK_TTL = 30.0  # /health is public via the tunnel: cap Keychain reads
_OAUTH_CHECK_CACHE: dict = {"ts": 0.0, "value": None}
_OAUTH_CHECK_LOCK = threading.Lock()


def _oauth_state_status(provider=None, state_file: str = _OAUTH_STATE_FILE) -> tuple[str, str]:
    """Report whether OAuth state is available, never the state itself.

    Mirrors PersistentOAuthProvider._load precedence: Keychain (or the
    encrypted fallback store codec_keychain uses when Keychain is
    unavailable), then the legacy plaintext file. If neither is readable
    (e.g. Keychain locked) but the running provider already holds registered
    clients in memory, OAuth still works, so that also counts.

    Returns (status, store): status is "ok" / "corrupt" / "missing"; store is
    "keychain" / "dpapi" / "fallback" / "legacy_file" / "memory" / "none".
    """
    blob, store = None, "none"
    try:
        import codec_keychain
        blob = codec_keychain.get_oauth_state()
        store = codec_keychain.store_name()
    except Exception:
        blob = None
    corrupt = False
    if blob:
        try:
            if isinstance(json.loads(blob), dict):
                return "ok", store
        except ValueError:
            pass
        corrupt = True
    if os.path.exists(state_file):
        return "ok", "legacy_file"
    if provider is not None and getattr(provider, "clients", None):
        return "ok", "memory"
    return ("corrupt", store) if corrupt else ("missing", "none")


def _oauth_state_status_cached(provider=None) -> tuple[str, str]:
    now = time.time()
    with _OAUTH_CHECK_LOCK:
        cached = _OAUTH_CHECK_CACHE["value"]
        if cached is not None and now - _OAUTH_CHECK_CACHE["ts"] < _OAUTH_CHECK_TTL:
            return cached
    value = _oauth_state_status(provider)
    with _OAUTH_CHECK_LOCK:
        _OAUTH_CHECK_CACHE["value"] = value
        _OAUTH_CHECK_CACHE["ts"] = now
    return value


def main():
    port = int(os.environ.get("CODEC_MCP_HTTP_PORT", "8091"))
    host = os.environ.get("CODEC_MCP_HTTP_HOST", "127.0.0.1")
    public_base = os.environ.get(
        "CODEC_MCP_PUBLIC_BASE_URL", "https://codec-mcp.avadigital.ai"
    )

    auth = PersistentOAuthProvider(
        base_url=public_base,
        client_registration_options=ClientRegistrationOptions(enabled=True),
        revocation_options=RevocationOptions(enabled=True),
    )

    mcp = build_mcp(auth=auth)
    app = mcp.http_app(path="/mcp", transport="streamable-http")

    # ---------- Middleware: rate limit + metrics ----------
    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    class RateAndMetricsMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            # Only rate-limit the MCP tool path; leave OAuth + health alone. The routed path, never
            # the URL's path: that one is rebuilt from the Host header, so a crafted Host such as
            # `[::1]/x` moved /mcp off the prefix and skipped the limit (same bypass as #397).
            if request.scope["path"].startswith("/mcp"):
                # Prefer CF-Connecting-IP (set by Cloudflare tunnel)
                ip = (request.headers.get("cf-connecting-ip")
                      or request.headers.get("x-forwarded-for", "").split(",")[0].strip()
                      or (request.client.host if request.client else "unknown"))
                if not _rate_check(ip):
                    with _METRICS_LOCK:
                        _METRICS["rate_limited"] += 1
                    return JSONResponse(
                        {"error": "rate_limited",
                         "error_description": f"Max {_RATE_LIMIT} req/min per IP"},
                        status_code=429,
                    )
            t0 = time.time()
            try:
                resp = await call_next(request)
                with _METRICS_LOCK:
                    _METRICS["requests_total"] += 1
                    _METRICS["latency_ms_sum"] += (time.time() - t0) * 1000
                    if resp.status_code >= 500:
                        _METRICS["requests_error"] += 1
                return resp
            except Exception:
                with _METRICS_LOCK:
                    _METRICS["requests_total"] += 1
                    _METRICS["requests_error"] += 1
                raise

    app.add_middleware(RateAndMetricsMiddleware)

    # ---------- /health — deep check ----------
    import httpx
    from codec_config import KOKORO_URL, DB_PATH

    async def _health(_req):
        checks = {}
        # Memory DB writable?
        try:
            import sqlite3
            conn = sqlite3.connect(DB_PATH, timeout=2)
            conn.execute("SELECT 1")
            conn.close()
            checks["memory_db"] = "ok"
        except Exception as e:
            checks["memory_db"] = f"error: {type(e).__name__}"

        # OAuth state readable (Keychain / fallback / legacy file / in memory)?
        # Off the event loop: the Keychain read is a `security` subprocess.
        import asyncio
        oauth_status, oauth_store = await asyncio.to_thread(_oauth_state_status_cached, auth)
        checks["oauth_state"] = oauth_status
        checks["oauth_state_store"] = oauth_store

        # Kokoro TTS
        if codec_portable.WINDOWS:  # no speech server there: do not wait for one
            checks["kokoro_tts"] = "not on Windows"
        else:
            try:
                async with httpx.AsyncClient(timeout=2.0) as c:
                    r = await c.get(KOKORO_URL.replace("/v1/audio/speech", "/health"))
                    checks["kokoro_tts"] = "ok" if r.status_code < 500 else f"http_{r.status_code}"
            except Exception:
                checks["kokoro_tts"] = "unreachable"

        # Qwen LLM
        from codec_config import QWEN_BASE_URL  # here: on Windows it changes while CODEC runs
        try:
            async with httpx.AsyncClient(timeout=2.0) as c:
                r = await c.get(QWEN_BASE_URL.replace("/v1", "/health"))
                checks["qwen_llm"] = "ok" if r.status_code < 500 else f"http_{r.status_code}"
        except Exception:
            checks["qwen_llm"] = "unreachable"

        critical_ok = checks["memory_db"] == "ok" and checks["oauth_state"] == "ok"
        status_code = 200 if critical_ok else 503
        return JSONResponse(
            {"status": "healthy" if critical_ok else "degraded",
             "uptime_sec": int(time.time() - _METRICS["started_at"]),
             "checks": checks},
            status_code=status_code,
        )

    # ---------- /metrics ----------
    async def _metrics(_req):
        with _METRICS_LOCK:
            snap = dict(_METRICS)
        total = max(snap["requests_total"], 1)
        snap["uptime_sec"] = int(time.time() - snap["started_at"])
        snap["avg_latency_ms"] = round(snap["latency_ms_sum"] / total, 2)
        snap["error_rate"] = round(snap["requests_error"] / total, 4)
        return JSONResponse(snap)

    # Owner gate: /authorize parks requests and redirects here for the PIN.
    from codec_mcp_consent import build_consent_routes
    app.router.routes.extend(build_consent_routes(auth))

    app.router.routes.append(Route("/health", _health, methods=["GET"]))
    app.router.routes.append(Route("/metrics", _metrics, methods=["GET"]))

    tool_count = len(mcp._tools)
    log.info("CODEC MCP HTTP (OAuth 2.1) starting on %s:%s", host, port)
    log.info("Public base: %s", public_base)
    log.info("Tools exposed: %d", tool_count)
    # Observability (beat-24 follow-up): log the skills dir the registry
    # ACTUALLY scanned, plus repo + cwd. A daemon accidentally running from a
    # worktree, an .app bundle, or a stale cwd loads a different create_skill.py
    # than the maintained repo copy — this line makes that mismatch obvious at
    # a glance instead of via a multi-session "which file loads?" hunt.
    from codec_mcp import _mcp_registry as _reg
    log.info("Skills dir (scanned): %s  |  repo: %s  |  cwd: %s",
             getattr(_reg, "skills_dir", "?"), _REPO_DIR, os.getcwd())
    log.info("Rate limit: %d req/min per IP", _RATE_LIMIT)
    log.info("OAuth metadata: %s/.well-known/oauth-authorization-server", public_base)
    log.info("Consent (PIN):  %s/oauth/consent", public_base)
    log.info("MCP endpoint:   %s/mcp", public_base)
    log.info("Health:         %s/health", public_base)
    log.info("Metrics:        %s/metrics", public_base)

    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
