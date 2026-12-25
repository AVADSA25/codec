"""codec_consent — strict-consent gate for the chat + MCP skill paths.

Re-audit (red-team CHAIN-001/002/006): the Step-3 consent gate
(docs/PHASE1-STEP3-DESIGN.md §1.7) was wired ONLY into codec_agent_runner. The
chat ([SKILL:] tag + pre-LLM hijack → codec_dispatch.run_skill) and MCP
(codec_mcp.tool_fn) paths could reach high-power skills with only the
`is_dangerous` heuristic / path blocklists. This module is the shared
classifier + per-transport policy:

  - MCP  → hard-refuse destructive skills (claude.ai can't consent at the
           operator tier; consistent with the _HTTP_BLOCKED principle).
           Over HTTP only, the side-effect skills in
           codec_config._HTTP_CONSENT_REQUIRED additionally wait for the owner
           to approve each call in the PWA (mcp_http_consent_ok).
  - chat → require explicit confirmation (the handler returns consent_required;
           the user confirms; re-dispatch carries a token).
  - voice/agent → existing ask_user announce-and-listen (unchanged).

A skill is "destructive" if it declares `SKILL_DESTRUCTIVE = True`
(registry-AST-extracted — the extensible per-skill path, Decision C), OR is in
`codec_config._HTTP_BLOCKED`, OR is one of the known high-power built-ins below
(so coverage doesn't depend on regenerating the hash-pinned skill manifest).

Kill switch: `CONSENT_GATE_ENABLED=false`.
"""
import logging
import os

__all__ = ["gate_enabled", "is_destructive_skill", "chat_consent_ok",
           "mcp_refuse_message", "mcp_allowed", "mcp_http_consent_required",
           "mcp_http_consent_ok", "mcp_http_consent_refuse_message",
           "local_consent_needed", "local_consent_ok", "LOCAL_CANCELLED"]

log = logging.getLogger("codec_consent")

# How long a remote MCP call waits for the owner's PWA approval before it is
# refused. Short on purpose: the claude.ai request is held open while we wait.
MCP_HTTP_CONSENT_TIMEOUT_SEC = int(os.environ.get("CODEC_MCP_CONSENT_TIMEOUT", "120"))

# Known high-power built-ins that are destructive but NOT in _HTTP_BLOCKED.
# (terminal / python_exec / process_manager / pm2_control / ax_control are
# already covered by the _HTTP_BLOCKED backstop.)
_DESTRUCTIVE_BUILTINS = frozenset({
    "file_ops",       # write/append/delete to the filesystem
    "file_write",     # writes files
    "imessage_send",  # sends messages as the user
    "pilot",          # drives a real browser session
    "skill_forge",    # writes a skill to disk (no review gate)
})

# Destructive skills that are nonetheless SAFE to expose over MCP because they
# self-guard. `file_write` is write-only (no read/delete/list), blocks the
# system tree + credential files + all of ~/.codec, restricts writes to $HOME
# or /tmp, caps size at 500 KB, and audits every write to ~/.codec/file_write.log.
# It was purpose-built for remote (claude.ai) callers — the blanket MCP refusal
# contradicted its own design and broke the Claude→CODEC→save-a-file flow.
# Allowing it here is the "scoped-safe write" the operator wants, WITHOUT opening
# delete/move (file_ops), shells (terminal/python_exec), messaging
# (imessage_send) or browser control (pilot), which all remain refused over MCP.
_MCP_SELF_GUARDED = frozenset({"file_write"})

# P-030 / P-080 (owner decision D-17, Oct 2026): skills that act on the owner's
# browser or screen. They ask once per call on the local paths (chat, voice
# call, wake word) but are NOT destructive in the MCP sense: adding them to
# _DESTRUCTIVE_BUILTINS would make mcp_allowed refuse them, while over HTTP MCP
# they already ask per call through codec_config._HTTP_CONSENT_REQUIRED.
#
# P-030 part 2 (same decision): "shell_execute" is the crew / custom-agent
# built-in tool, not a skill. codec_agents._shell_execute calls
# local_consent_ok(asked_from="crew") only for the commands
# codec_config.is_dangerous flags; every other command runs in the sandbox
# without asking. No skill has that name, so chat, voice and MCP are unchanged.
_LOCAL_CONSENT_REQUIRED = frozenset({"chrome_fill", "chrome_click_cdp", "mouse_control",
                                     "shell_execute"})

# The wake word and the voice call wait this long for the owner's OK (PWA card
# or phone push), then cancel: a wake command must not hold the listener for
# ask()'s 600 s default.
LOCAL_CONSENT_TIMEOUT_SEC = 60
LOCAL_CANCELLED = "Cancelled: that needs your OK on the CODEC screen or your phone."


def gate_enabled() -> bool:
    """Consent gate on by default; CONSENT_GATE_ENABLED=false disables it."""
    return os.environ.get("CONSENT_GATE_ENABLED", "true").lower() != "false"


def is_destructive_skill(tool_name, registry=None) -> bool:
    """True if `tool_name` is a high-power/destructive skill needing consent
    (chat) or refusal (MCP). Never raises: a check that fails counts as destructive."""
    if not tool_name:
        return False
    # 1) per-skill SKILL_DESTRUCTIVE flag (extensible — user skills opt in)
    try:
        reg = registry
        if reg is None:
            from codec_dispatch import registry as reg  # the singleton
        if reg is not None and reg.get_destructive(tool_name):
            return True
    except Exception as e:
        log.warning("destructive check for %s failed (%s): treated as destructive", tool_name, type(e).__name__)
        return True
    # 2) _HTTP_BLOCKED backstop (terminal, python_exec, process_manager, …)
    try:
        from codec_config import _HTTP_BLOCKED
        if tool_name in _HTTP_BLOCKED:
            return True
    except Exception:
        return True
    # 3) known high-power built-ins
    return tool_name in _DESTRUCTIVE_BUILTINS


CONSENT_SHOWN_CHARS = 1500


def _shown(text) -> str:
    """What the owner sees of a request: up to CONSENT_SHOWN_CHARS, and how much more there is."""
    text = str(text or "")
    more = len(text) - CONSENT_SHOWN_CHARS
    return text if more <= 0 else f"{text[:CONSENT_SHOWN_CHARS]} [... {more} more characters not shown]"


def chat_consent_ok(tool_name, query, *, registry=None) -> bool:
    """Chat path (A2): a destructive skill requires explicit consent via the
    existing AskUserQuestion PWA panel (Phase 1 Step 3 §1.7 — literal verb-match;
    generic yes/ok rejected). Returns True if the skill may run (non-destructive,
    gate disabled, or consent granted); False if blocked (declined / timeout /
    ask_user unavailable). BLOCKS the worker thread on ask_user until answered —
    the chat handler invokes this via asyncio.to_thread, so the event loop isn't
    blocked. Fail-closed: any error → False (a destructive skill never
    auto-runs)."""
    if not gate_enabled() or not (is_destructive_skill(tool_name, registry=registry)
                                  or tool_name in _LOCAL_CONSENT_REQUIRED):
        return True
    try:
        import codec_ask_user
        answer = codec_ask_user.ask(
            f"CODEC wants to run the '{tool_name}' skill — a destructive / "
            f"high-power operation — for: {_shown(query)}",
            destructive=True,
            asked_from="chat",
            tool_name=tool_name,
        )
        return answer not in (
            codec_ask_user.TIMEOUT_SENTINEL,
            codec_ask_user.DISABLED_SENTINEL,
        )
    except Exception:
        return False


def _file_ops_reads_only(task, registry=None) -> bool:
    """file_ops list and read do not ask; write and append do. Uses the
    skill's own parser; any error counts as a write (fail closed)."""
    try:
        reg = registry
        if reg is None:
            from codec_dispatch import registry as reg
        mod = reg.load("file_ops")
        if mod is None and not reg.names():   # a process that never scanned
            reg.scan()
            mod = reg.load("file_ops")
        return mod._parse_action(task or "")[0] in ("list", "read")
    except Exception:
        return False


def local_consent_needed(tool_name, task="", registry=None) -> bool:
    """Does a wake-word or voice-call run of this skill need the owner's OK?"""
    if tool_name in _LOCAL_CONSENT_REQUIRED:
        return True
    if not is_destructive_skill(tool_name, registry=registry):
        return False
    if tool_name == "file_ops":
        return not _file_ops_reads_only(task, registry=registry)
    return True


def _audit_local(tool_name, asked_from, decision, task):
    try:
        from codec_audit import log_event
        log_event("local_consent_decision", "codec-consent",
                  f"{asked_from} consent for {tool_name}: {decision}",
                  tool=tool_name, level="info" if decision == "allowed" else "warning",
                  extra={"asked_from": asked_from, "decision": decision,
                         "task_chars": len(task or "")})
    except Exception:
        pass


def local_consent_ok(tool_name, task, asked_from, *, registry=None,
                     timeout=LOCAL_CONSENT_TIMEOUT_SEC) -> bool:
    """Wake word and voice call (P-080) and the browser/screen skills (P-030):
    ask the owner through the PWA card (and a phone push) before a high-power
    skill runs. True when it may run (no consent needed, gate disabled, or the
    owner answered with the verb); False on decline, timeout or any error.
    Blocks the calling thread for at most `timeout` seconds."""
    if not gate_enabled() or not local_consent_needed(tool_name, task, registry=registry):
        return True
    try:
        import codec_ask_user
        answer = codec_ask_user.ask(
            f"CODEC heard a request to run '{tool_name}' ({asked_from}): "
            f"{(task or '')[:200]}",
            destructive=True,
            asked_from=asked_from,
            tool_name=tool_name,
            timeout=timeout,
        )
        ok = answer not in (codec_ask_user.TIMEOUT_SENTINEL,
                            codec_ask_user.DISABLED_SENTINEL)
    except Exception:
        ok = False
    _audit_local(tool_name, asked_from, "allowed" if ok else "refused", task)
    return ok


def mcp_allowed(tool_name, registry=None) -> bool:
    """May this skill run over MCP (remote claude.ai caller)?

    Non-destructive skills always may. A destructive skill may ONLY if it
    self-guards (see _MCP_SELF_GUARDED) — currently just file_write, which
    enforces its own path safety + audit. Everything else destructive is refused.
    Never raises; fail-closed (any error → not allowed)."""
    try:
        if not is_destructive_skill(tool_name, registry=registry):
            return True
        return tool_name in _MCP_SELF_GUARDED
    except Exception:
        return False


def mcp_refuse_message(tool_name) -> str:
    return (
        f"Skill '{tool_name}' is a destructive/high-power operation and is not "
        "permitted over MCP. Run it locally (chat or voice), where the operator "
        "can confirm it."
    )


def mcp_http_consent_required(tool_name) -> bool:
    """Does this skill need the owner's per-call approval over HTTP MCP?
    Fail-closed: if the list can't be read, every call needs approval."""
    try:
        from codec_config import _HTTP_CONSENT_REQUIRED
    except Exception:
        return True
    return tool_name in _HTTP_CONSENT_REQUIRED


def mcp_http_consent_ok(tool_name, task="") -> bool:
    """HTTP MCP (remote claude.ai caller): ask the owner to approve this call.

    Uses the Step 3 AskUserQuestion strict-consent path: the question shows in
    the PWA (notifications.json, type="question") with an "Allow <tool>" button
    and a "Decline" button. ask() polls pending_questions.json, so an answer the
    dashboard writes reaches this (codec-mcp-http) process. Only the Allow
    button (or a reply that is exactly "allow") approves; decline, timeout
    (MCP_HTTP_CONSENT_TIMEOUT_SEC), ask_user disabled, or any error → False.
    Blocks the calling worker thread (FastMCP runs sync tools in a threadpool).
    """
    allow = f"Allow {tool_name}"
    try:
        import codec_ask_user
        import codec_words
        answer = codec_ask_user.ask(
            f"claude.ai (remote MCP) wants to run the '{tool_name}' skill on "
            f"{codec_words.here('this Mac')} for: {(task or '')[:200]}",
            options=[allow, "Decline"],
            timeout=MCP_HTTP_CONSENT_TIMEOUT_SEC,
            destructive=True,
            destructive_verb="allow",
            asked_from="mcp",
            tool_name=tool_name,
        )
    except Exception:
        return False
    # ask()'s strict mode accepts any reply containing the verb ("don't allow"
    # included), so approve only on the exact button label or the bare verb.
    return isinstance(answer, str) and answer.strip().lower() in (allow.lower(), "allow")


def mcp_http_consent_refuse_message(tool_name) -> str:
    return (
        f"Skill '{tool_name}' was not run: over remote MCP it needs the owner's "
        "approval in the CODEC dashboard for each call, and none was given "
        f"(declined or no answer within {MCP_HTTP_CONSENT_TIMEOUT_SEC}s)."
    )
