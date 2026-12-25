"""CODEC Skill: Clipboard URL Auto-Fetch.

First real declarative `SKILL_OBSERVATION_TRIGGER` shipped after Phase 2
Step 6 (Trigger System). Demonstrates the full pipeline:

  codec_observer.poll() → snapshot["clipboard"]["preview"]
        → codec_triggers.evaluate() matches `clipboard_pattern`
        → require_confirmation=True → codec_ask_user.ask("Fetch?")
        → user yes → codec_dispatch.run_skill(...) → this skill's run()
        → audit emit: trigger_fired

Runtime behavior:
  - Trigger fires when an HTTP/HTTPS URL appears in clipboard.
  - 600 s cooldown per (skill, trigger) prevents repeated fires
    when the user keeps the same URL on clipboard.
  - Consent gate via codec_ask_user.ask is non-destructive
    (read-only fetch, no side effects beyond the network request).
  - On approval, this skill reads pbpaste at runtime to get the
    current URL (handles the case where clipboard changed between
    trigger fire and skill execution), then delegates to the
    existing `web_fetch` skill.
  - Output truncated to 2000 chars to keep the notification readable.

Manual paths (chat / voice / MCP) ALSO work — the skill reads the
clipboard or extracts a URL from the user's task string. So you can
say "fetch the link I just copied" or "summarize https://..." and the
same code path handles it.
"""
SKILL_NAME = "clipboard_url_fetch"
SKILL_DESCRIPTION = (
    "Fetch and return the content of an HTTP/HTTPS URL on the clipboard. "
    "Auto-triggers when a URL is copied (with consent prompt)."
)
SKILL_TRIGGERS = [
    "fetch clipboard url", "fetch the link", "fetch this url",
    "summarize clipboard", "summarize this link", "what's at this url",
    "what's at this link", "open this url",
]
SKILL_MCP_EXPOSE = False  # local-only; no value over MCP since clipboard isn't shared

# ──────────────────────────────────────────────────────────────────────────────
# Phase 2 Step 6 declarative trigger — MUTED BY DEFAULT via runtime config.
#
# The trigger is declared but suppressed by `~/.codec/triggers.json`'s
# `muted_skills` list (default contents include `clipboard_url_fetch`) —
# see docs/PHASE2-STEP6-TRIGGER-MUTE.md.
#
# Why muted: auto-firing on every URL copied to clipboard was too noisy in
# practice — users copy several URLs per minute while working, and
# `require_confirmation: True` produced one ask_user notification per fresh
# URL despite the 10-min cooldown. The trigger was firing every ~7 min,
# blocking the agent runner queue and burying real notifications.
#
# To re-enable: remove `clipboard_url_fetch` from `muted_skills` in
# `~/.codec/triggers.json` (no code edit needed). Manual paths always work
# regardless of mute state.
# ──────────────────────────────────────────────────────────────────────────────
SKILL_OBSERVATION_TRIGGER = {
    "type": "clipboard_pattern",
    "pattern": r"https?://[^\s<>'\"]+",
    "cooldown_seconds": 600,        # 10-min per-trigger cooldown
    "require_confirmation": True,   # ask user before fetch
    "destructive": False,           # read-only operation
}


import re
import subprocess

import codec_portable


_URL_RE = re.compile(r"https?://[^\s<>'\"]+")


def _read_clipboard() -> str:
    """Read the system clipboard via `pbpaste` (macOS).

    Returns empty string on any failure (no pbpaste, timeout, non-zero
    exit, or non-text content). The skill handles empty-clipboard
    gracefully by falling back to URLs in the task string.
    """
    if codec_portable.WINDOWS:
        import codec_win
        return codec_win.clipboard_text()
    try:
        result = subprocess.run(
            ["pbpaste"], capture_output=True, text=True, timeout=2
        )
        if result.returncode == 0:
            return result.stdout
    except (FileNotFoundError, subprocess.TimeoutExpired, Exception):
        pass
    return ""


def _extract_url(text: str) -> str | None:
    """Extract the first HTTP/HTTPS URL from `text`. Returns None if none."""
    if not text:
        return None
    m = _URL_RE.search(text)
    if not m:
        return None
    # Strip common trailing punctuation that's almost never part of a URL.
    return m.group(0).rstrip(").,;'\"")


def run(task: str = "", context: str = "") -> str:
    """Fetch the URL from clipboard (or task text), return truncated content.

    Parameters
    ----------
    task: str
        For trigger auto-fires this is the rendered context string from
        codec_triggers._render_task. For chat / voice / MCP invocations
        this is the user's natural-language request, possibly containing
        a URL inline.
    context: str
        Unused; accepted for skill-API uniformity.

    Returns
    -------
    str
        Either an error message ("...: no URL...") or
        f"Fetched {url}:\n\n{content...}" where content is truncated
        to 2000 chars with a tail summary.
    """
    # Try clipboard first (the trigger path), then fall back to URL in task.
    text = _read_clipboard()
    url = _extract_url(text)
    if not url:
        url = _extract_url(task)
    if not url:
        return "clipboard_url_fetch: no URL in clipboard or task"

    # Delegate to the web_fetch skill for the actual HTTP work, through the registry's load
    # gate and the owner's skill switch (codec_dispatch.feature_module), never a bare import
    # after a sys.path insert (that skipped both and let a file shadow a module of that name).
    try:
        import codec_dispatch
        web_fetch = codec_dispatch.feature_module("web_fetch")
    except Exception:
        web_fetch = None
    if web_fetch is None or not hasattr(web_fetch, "run"):
        return f"clipboard_url_fetch: web_fetch skill not available; URL was {url}"
    try:
        content = web_fetch.run(url)
    except Exception as e:
        return f"clipboard_url_fetch: web_fetch failed for {url}: {e}"

    if not isinstance(content, str):
        content = str(content)

    full_len = len(content)
    if full_len > 2000:
        content = content[:2000] + f"\n... [truncated, full length: {full_len} chars]"
        if content.startswith("[DATA "):
            # P-021: the cut took web_fetch's fence footer off; close the fence again.
            import codec_fence
            content = codec_fence.fence(content)

    return f"Fetched {url}:\n\n{content}"
