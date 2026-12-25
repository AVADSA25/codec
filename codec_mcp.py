"""CODEC MCP Server — Exposes all CODEC skills as MCP tools

Uses SkillRegistry for lazy loading: skill metadata is parsed via AST
at startup so MCP tool listings work immediately, but the actual module
import only happens when a tool is first invoked.
"""
from fastmcp import FastMCP
import os
import sys
import json
import logging
import secrets
import time

log = logging.getLogger("codec_mcp")

# Per-tool timeout (seconds). Prevents one hung skill from blocking the server.
SKILL_TIMEOUT_SEC = int(os.environ.get("CODEC_SKILL_TIMEOUT", "30"))

import codec_portable
from codec_audit import audit as _audit
from codec_concurrency import run_with_timeout
from codec_hooks import HookVeto, run_with_hooks


def _new_correlation_id() -> str:
    """6-byte hex correlation_id, one per top-level tool_fn invocation."""
    return secrets.token_hex(6)


class _SkillLoadError(Exception):
    """Sentinel raised inside the invoke closure when registry.load returns
    None or the loaded module has no run(). Caught one level up so the
    existing tool_result outcome=error path fires unchanged."""

# --- Input validation constants ---
MCP_MAX_TASK_LENGTH = 5_000
MCP_MAX_CONTEXT_LENGTH = 10_000


def _validate_mcp_input(tool_name: str, task: str, context: str = "") -> str | None:
    """Validate MCP tool call inputs. Returns error string or None."""
    if not isinstance(task, str):
        return f"[MCP] Validation error: 'task' must be a string, got {type(task).__name__}"
    if not isinstance(context, str):
        return f"[MCP] Validation error: 'context' must be a string, got {type(context).__name__}"
    if len(task) > MCP_MAX_TASK_LENGTH:
        return (
            f"[MCP] Validation error: 'task' exceeds max length "
            f"({len(task)} > {MCP_MAX_TASK_LENGTH})"
        )
    if len(context) > MCP_MAX_CONTEXT_LENGTH:
        return (
            f"[MCP] Validation error: 'context' exceeds max length "
            f"({len(context)} > {MCP_MAX_CONTEXT_LENGTH})"
        )
    return None


# Consolidate sys.path setup (done once, not scattered)
_REPO_DIR = os.path.dirname(os.path.abspath(__file__))
if _REPO_DIR not in sys.path:
    sys.path.insert(0, _REPO_DIR)

from codec_config import MCP_DEFAULT_ALLOW, MCP_ALLOWED_TOOLS, MCP_BLOCKED_TOOLS, SKILLS_DIR, USER_SKILLS_DIR
if SKILLS_DIR not in sys.path:
    sys.path.insert(0, SKILLS_DIR)
from codec_skill_registry import SkillRegistry

# Compatibility shim: expose _tools as a dict-like object for introspection
class _ToolsProxy:
    """Proxy that makes len(mcp._tools) work across FastMCP versions."""
    def __init__(self, server):
        self._server = server
    def __len__(self):
        return len([k for k in self._server._local_provider._components if k.startswith("tool:")])
    def __iter__(self):
        return iter([k for k in self._server._local_provider._components if k.startswith("tool:")])


# Global registry for MCP skill tools
_mcp_registry = SkillRegistry(SKILLS_DIR, USER_SKILLS_DIR)


def build_mcp(auth=None):
    """Build and fully configure a FastMCP server (skills + memory tools).

    Args:
        auth: optional FastMCP AuthProvider. When None, MCP runs unauthenticated
              at the protocol layer (suitable for stdio with client-side trust).

    Returns:
        FastMCP instance with all allowed skill tools and memory tools registered.
    """
    m = FastMCP(
        "CODEC",
        instructions=("Voice-controlled computer agent with 50+ skills" if not codec_portable.WINDOWS
                      else "CODEC, a computer agent on the owner's Windows PC: its skills are the tools"),
        auth=auth,
    )
    m._tools = _ToolsProxy(m)
    _load_skill_tools_into(m)
    _register_memory_tools(m)
    _register_job_tool(m)
    return m


def _register_blocked_stub(mcp, registry_name: str, skill_name: str):
    """Register a stub for a blocked skill so HTTP call attempts are audited.

    Without this stub, a remote client calling a blocked tool gets
    "method not found" with no audit trail. The stub emits
    `mcp_http_blocked` and returns an explicit denial.
    """
    blocked_label = skill_name

    def blocked_fn(task: str = "", context: str = "") -> str:
        cid = _new_correlation_id()
        _audit(blocked_label, event="mcp_http_blocked",
               outcome="denied", error_type="HTTPBlocked",
               transport="http",
               extra={"reason": "http_blocked", "registry_name": registry_name},
               correlation_id=cid)
        return (f"Skill '{blocked_label}' is not available over HTTP transport "
                f"(in mcp_blocked_tools). Use the local Claude Desktop / Code "
                f"client if you need this skill.")

    blocked_fn.__name__ = blocked_label
    blocked_fn.__doc__ = f"[BLOCKED on HTTP] {blocked_label} is not available over remote transport."
    try:
        mcp.tool()(blocked_fn)
    except Exception as e:
        # Tool registration failure shouldn't break startup. Just log.
        print(f"[MCP] Could not register blocked-stub for {blocked_label}: {e}",
              file=sys.stderr)


def _load_skill_tools_into(mcp):
    """Register all allowed skills as MCP tools using lazy loading.

    Metadata is extracted via AST (no module import). The actual import
    is deferred to the first time each tool is called.
    """
    _mcp_registry.scan()

    for name in _mcp_registry.names():
        meta = _mcp_registry.get_meta(name)
        if meta is None:
            continue

        # Per-skill opt-out always wins
        mcp_expose = meta.get("SKILL_MCP_EXPOSE", None)
        if mcp_expose is False:
            continue

        skill_name = meta.get("SKILL_NAME", name)

        # Hard blocklist — skills that arbitrary-execute code or could damage system
        if skill_name in MCP_BLOCKED_TOOLS or name in MCP_BLOCKED_TOOLS:
            print(f"[MCP] Block {name}: in mcp_blocked_tools", file=sys.stderr)
            # On HTTP/remote transport, register a stub so call-time attempts
            # are audited (not silently dropped as method-not-found). Stdio
            # clients have their own approval dialog and don't need the stub.
            if os.environ.get("CODEC_MCP_TRANSPORT", "stdio").lower() == "http":
                _register_blocked_stub(mcp, name, skill_name)
            continue

        # Sanitize tool name to MCP spec (A-Z a-z 0-9 _ - .)
        # `registry_key` preserves the ORIGINAL SKILL_NAME for registry.load()
        # lookups; `skill_name` becomes the sanitized MCP-facing name.
        import re as _re
        registry_key = skill_name  # unsanitized — registry._paths is keyed by this
        safe_name = _re.sub(r'[^A-Za-z0-9_.-]', '_', skill_name).strip('_')
        if safe_name != skill_name:
            print(f"[MCP] Sanitize tool name '{skill_name}' -> '{safe_name}'", file=sys.stderr)
            skill_name = safe_name

        # Determine whether this skill is allowed via MCP
        if MCP_DEFAULT_ALLOW:
            # Opt-out mode: expose unless the skill explicitly sets SKILL_MCP_EXPOSE = False (handled above)
            pass
        else:
            # Opt-in mode (default): only expose if explicitly allowed or skill sets SKILL_MCP_EXPOSE = True
            if mcp_expose is True:
                pass  # skill explicitly opted in
            elif skill_name in MCP_ALLOWED_TOOLS or name in MCP_ALLOWED_TOOLS:
                pass  # listed in config allowlist
            else:
                print(f"[MCP] Skip {name}: not in mcp_allowed_tools (opt-in mode)", file=sys.stderr)
                continue

        skill_desc = meta.get("SKILL_DESCRIPTION", f"CODEC skill: {name}")

        # Create a closure with lazy loading, timeout, and audit
        def make_tool(registry, sname, rkey, sdesc):
            def tool_fn(task: str, context: str = "") -> str:
                """Execute this CODEC skill with the given task"""
                t0 = time.time()
                tlen = len(task) if isinstance(task, str) else 0
                clen = len(context) if isinstance(context, str) else 0
                cid = _new_correlation_id()

                err = _validate_mcp_input(sname, task, context)
                if err is not None:
                    _audit(sname, event="validation",
                           task_len=tlen, context_len=clen,
                           duration_ms=(time.time()-t0)*1000,
                           outcome="validation", error_type="ValidationError",
                           correlation_id=cid)
                    return err

                # P3.6: a skill switched off on the Skills page does not run over MCP either.
                try:
                    import codec_skill_switches
                    if codec_skill_switches.is_off(rkey):
                        _audit(sname, event="denied",
                               task_len=tlen, context_len=clen,
                               duration_ms=(time.time()-t0)*1000,
                               outcome="denied", error_type="SkillSwitchedOff",
                               correlation_id=cid)
                        return codec_skill_switches.off_message(rkey)
                except ImportError:
                    pass

                # re-audit B1: hard-refuse destructive / high-power skills over
                # MCP — claude.ai (the caller) can't consent at the operator
                # tier. Most are already in _HTTP_BLOCKED (refused earlier); this
                # covers the full destructive set (file_ops, file_write,
                # imessage_send, pilot, …) + any skill declaring SKILL_DESTRUCTIVE.
                try:
                    import codec_consent
                    if codec_consent.gate_enabled() and not codec_consent.mcp_allowed(rkey, registry=registry):
                        _audit(sname, event="denied",
                               task_len=tlen, context_len=clen,
                               duration_ms=(time.time()-t0)*1000,
                               outcome="denied", error_type="DestructiveBlockedMCP",
                               correlation_id=cid)
                        return codec_consent.mcp_refuse_message(rkey)
                except ImportError:
                    pass  # consent module unavailable — fall through (other guards remain)

                # 2026-09 MCP blast-radius audit: over HTTP (claude.ai) the
                # side-effect skills in codec_config._HTTP_CONSENT_REQUIRED run
                # only after the owner approves this call in the PWA. Stdio
                # (local Claude Desktop / Code, own approval dialog) unchanged.
                # No ImportError fallback here: this gate fails closed.
                if os.environ.get("CODEC_MCP_TRANSPORT", "stdio").lower() == "http":
                    import codec_consent
                    if (codec_consent.gate_enabled()
                            and (codec_consent.mcp_http_consent_required(rkey)
                                 or codec_consent.mcp_http_consent_required(sname))
                            and not codec_consent.mcp_http_consent_ok(rkey, task)):
                        _audit(sname, event="denied",
                               task_len=tlen, context_len=clen,
                               duration_ms=(time.time()-t0)*1000,
                               outcome="denied", error_type="OwnerConsentDenied",
                               transport="http",
                               correlation_id=cid)
                        return codec_consent.mcp_http_consent_refuse_message(rkey)

                # Phase 1 Step 2: refactor per design §3.3 path 5. The
                # threadpool/timeout/result block becomes the `invoke` closure
                # passed to run_with_hooks. The invoke closure RAISES on skill
                # error (instead of returning errmsg) so on_error hooks can
                # observe the exception cleanly.
                _transport = os.environ.get("CODEC_MCP_TRANSPORT", "stdio")

                def _invoke(t: str, c: str) -> str:
                    def _run_inner():
                        mod = registry.load(rkey)
                        if mod is None or not hasattr(mod, "run"):
                            raise _SkillLoadError("load_failed")
                        # P-021: memory writes made during an MCP call are untrusted.
                        import codec_fence
                        with codec_fence.caller("mcp"):
                            return mod.run(t, c)
                    # C4 fix: run_with_timeout actually bounds wall-clock time.
                    # The old `with ThreadPoolExecutor() as ex` exit blocked on
                    # shutdown(wait=True), so a hung skill defeated the timeout.
                    # It raises TimeoutError (== concurrent.futures.TimeoutError
                    # on py3.11+), caught by the except clause below.
                    return run_with_timeout(_run_inner, SKILL_TIMEOUT_SEC)

                import concurrent.futures
                try:
                    result = run_with_hooks(
                        tool_name=sname,
                        task=task,
                        context=context,
                        transport=_transport,
                        correlation_id=cid,
                        invoke=_invoke,
                    )
                except concurrent.futures.TimeoutError:
                    _audit(sname, event="timeout",
                           task_len=tlen, context_len=clen,
                           duration_ms=(time.time()-t0)*1000,
                           outcome="timeout", error_type="Timeout",
                           correlation_id=cid)
                    return f"Skill '{sname}' timed out after {SKILL_TIMEOUT_SEC}s."
                except _SkillLoadError:
                    _audit(sname, event="tool_result",
                           task_len=tlen, context_len=clen,
                           duration_ms=(time.time()-t0)*1000, outcome="error",
                           error_type="LoadFailed",
                           correlation_id=cid)
                    return f"Skill '{sname}' could not be loaded."
                except Exception as e:
                    _audit(sname, event="tool_result",
                           task_len=tlen, context_len=clen,
                           duration_ms=(time.time()-t0)*1000, outcome="error",
                           error_type=type(e).__name__,
                           correlation_id=cid)
                    return f"Skill '{sname}' failed: {type(e).__name__}: {str(e)[:200]}"

                dur_ms = (time.time()-t0)*1000

                # HookVeto handling per §4 — replaces tool_result on vetoed
                # calls. tool_vetoed audit was already emitted from inside
                # run_with_hooks; we just translate the sentinel to the
                # client-facing string the MCP client receives.
                if isinstance(result, HookVeto):
                    return (f"Skill '{sname}' was vetoed by plugin "
                            f"'{result.plugin_name}': {result.reason}")

                _audit(sname, event="tool_result",
                       task_len=tlen, context_len=clen,
                       duration_ms=dur_ms, outcome="ok",
                       correlation_id=cid)
                return result
            tool_fn.__name__ = sname
            tool_fn.__doc__ = sdesc
            return tool_fn

        mcp.tool()(make_tool(_mcp_registry, skill_name, registry_key, skill_desc))
    # scan once at module load is fine; keep here for callers who pass fresh mcp


def _register_memory_tools(mcp):
    @mcp.tool()
    def search_memory(query: str, limit: int = 10) -> str:
        """Search CODEC's conversation memory using FTS5 full-text search"""
        t0 = time.time()
        cid = _new_correlation_id()
        err = _validate_mcp_input("search_memory", query)
        if err is not None:
            _audit("search_memory", event="validation",
                   task_len=len(query or ""),
                   duration_ms=(time.time()-t0)*1000, outcome="validation",
                   correlation_id=cid)
            return err
        try:
            from codec_memory import CodecMemory
            mem = CodecMemory()
            results = mem.search(query, limit)
            _audit("search_memory", event="tool_result",
                   task_len=len(query),
                   duration_ms=(time.time()-t0)*1000, outcome="ok",
                   correlation_id=cid)
            return json.dumps(results, indent=2)
        except Exception as e:
            _audit("search_memory", event="tool_result",
                   task_len=len(query or ""),
                   duration_ms=(time.time()-t0)*1000, outcome="error",
                   error_type=type(e).__name__,
                   correlation_id=cid)
            return f"search_memory failed: {type(e).__name__}: {e}"

    @mcp.tool()
    def get_recent_memory(days: int = 7) -> str:
        """Get recent conversations from CODEC memory"""
        t0 = time.time()
        cid = _new_correlation_id()
        try:
            from codec_memory import CodecMemory
            mem = CodecMemory()
            results = mem.search_recent(days=days, limit=20)
            _audit("get_recent_memory", event="tool_result",
                   duration_ms=(time.time()-t0)*1000,
                   outcome="ok", extra={"days": days},
                   correlation_id=cid)
            return json.dumps(results, indent=2)
        except Exception as e:
            _audit("get_recent_memory", event="tool_result",
                   duration_ms=(time.time()-t0)*1000,
                   outcome="error", error_type=type(e).__name__,
                   correlation_id=cid)
            return f"get_recent_memory failed: {type(e).__name__}: {e}"


def _register_job_tool(mcp):
    """`codec_job`: ask CODEC for a crew, an image, a Vibe build or a Project (docs/AUTO-EVERYTHING-DESIGN.md, part 2).
    Not registered unless the owner switched it on. This tool only passes the request to the dashboard
    (routes/claude_jobs.py), which asks the owner and holds every rule."""
    from codec_config import claude_jobs_enabled
    if not claude_jobs_enabled():
        return

    def _named(fn):  # Claude reads the docstring: it names the computer CODEC runs on
        if codec_portable.WINDOWS:
            fn.__doc__ = fn.__doc__.replace("the owner's Mac", "the owner's PC")
        return fn

    @mcp.tool()
    @_named
    def codec_job(action: str, request: str = "", name: str = "", job: str = "") -> str:
        """Start a long job on the owner's Mac, or look at one you started.

        action: "crew" (a team of agents; name = one of deep_research, daily_briefing, trip_planner,
        competitor_analysis, email_handler, social_media, code_review, data_analysis, content_writer,
        meeting_summarizer, invoice_generator, project_manager), "image" (one picture from request), "vibe" (a small
        app or page built in a new project), "project" (a plan of many steps the owner approves), or "status"
        (job = the id you got).
        request: what to do, at most 1,500 characters. The owner sees all of it.

        A start answers at once: the owner must press Allow in CODEC first, within 10 minutes. Ask again with
        "status" after a minute or more. Start a job only when the owner asked for it."""
        t0, cid = time.time(), _new_correlation_id()

        def done(outcome, text, error_type=None):
            _audit("codec_job", event="tool_result", task_len=len(request or ""), duration_ms=(time.time()-t0)*1000,
                   outcome=outcome, correlation_id=cid, **({"error_type": error_type} if error_type else {}))
            return text
        try:
            import requests
            from urllib.parse import quote
            from codec_keychain import get_internal_token
            url, headers = "http://127.0.0.1:8090/api/claude/jobs", {"x-internal-token": get_internal_token() or ""}
            if action == "status":
                r = requests.get(f"{url}/{quote(str(job), safe='')}", headers=headers, timeout=20)
            else:
                r = requests.post(url, json={"action": action, "request": request, "name": name},
                                  headers=headers, timeout=20)
            body = r.json()
        except Exception as e:
            return done("error", "CODEC's dashboard did not answer. Tell the owner.", type(e).__name__)
        got = body.get("job")
        if r.status_code != 200 or not isinstance(got, dict):
            return done("error", str(body.get("error") or f"CODEC refused ({r.status_code})."), "Refused")
        lines = [f"Job {got['id']} ({got['action']}{' ' + got['name'] if got['name'] else ''}): {got['state']}"]
        if got.get("last"):
            lines.append(got["last"])
        if got.get("link"):
            lines.append(f"In CODEC: {got['link']}")
        if got.get("result"):
            from codec_fence import fence
            lines.append(fence(got["result"], "What the crew wrote"))
        return done("ok", "\n".join(lines))


# Default instance for stdio transport (no auth — client-side trust via approval UI)
mcp = build_mcp()

# Back-compat alias
def load_skill_tools():
    _load_skill_tools_into(mcp)


if __name__ == "__main__":
    print(f"[MCP] CODEC MCP Server starting with {len(mcp._tools)} tools", file=sys.stderr)
    mcp.run(transport="stdio")
