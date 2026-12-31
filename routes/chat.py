"""CODEC dashboard chat endpoint — /api/chat (the main LLM chat handler).

H1 / SR-59: extracted from codec_dashboard.py (the largest remaining
endpoint, ~250 LOC) together with its private helper cluster.

This module owns the full chat pipeline:
  - `_fetch_url_content`     — strip-and-fetch a URL for inline context
  - `_enrich_messages`       — auto-inject memory / URL / web-search context
  - `CHAT_SKILL_ALLOWLIST`   — the set of skills a chat message may auto-fire
  - `_try_skill`             — pre-LLM skill hijack (shared with /api/command)
  - `_try_skill_by_name`     — post-LLM [SKILL:...] tag resolver (+ calc fallback)
  - `_try_explicit_skill`    — the skill picked with '@' (the `skill` body field, P2.3)
  - `_chat_vision_response`  — image → vision-model branch (A-11 pending)
  - `_build_chat_system_prompt` — override + step-budget + observer suffixes
  - `_post_reply_checks`     — Project suggestion + claim + premise checks, both paths (P-099)
  - `chat_completion`        — the POST /api/chat endpoint itself

Safety-critical surfaces preserved verbatim from the in-dashboard original:
  * pre-LLM skill hijack consumes one step budget; destructive skills gate on
    `codec_consent.chat_consent_ok` before running
  * post-LLM [SKILL:...] tags are allowlist-gated, budget-gated, and DROPPED
    (never leaked raw) on any failure — both stream + non-stream paths
  * the streaming `<think>` / [SKILL:...] token machine is `codec_chat_stream.
    SkillTagBuffer`; this module only wires raw `codec_llm.stream` deltas through it
  * per-turn `_StepBudget` is constructed once and threaded through every path

Cross-module deps that would cycle with codec_dashboard (CHAT_SYSTEM_PROMPT)
are lazy-imported at call time. codec_dashboard re-exports the helper names
back for the /api/command caller and the existing test surface.
"""
from __future__ import annotations

import asyncio
import collections
import functools
import json
import logging
import math
import re
import secrets
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from codec_audit import log_event
import codec_llm  # A-12 canonical LLM caller
import codec_thinking  # thinking budgets per use (docs/QWEN4-LIMITS-DESIGN.md)
import codec_chat_compact  # a long chat goes on from a handover
import codec_chat_summary  # P-038 notes on the earlier part of a long chat
import codec_chat_window  # how much of a chat the model in use gets
from codec_chat_stream import SkillTagBuffer, SKILL_TAG_RE  # A-6 token machine
from codec_chat_pipeline import _StepBudget, _is_conversational  # B6-P2
from codec_chat_pipeline import (  # Step 10 Q11 wiring (2026-07)
    _should_escalate_to_project,
    silence_session_autoescalate,
)
from codec_config_path import config_path  # where config.json is (CODEC_CONFIG_PATH in tests)
import codec_portable

router = APIRouter()
log = logging.getLogger("codec_dashboard")



def _url_host_is_public(url: str) -> bool:
    """SSRF guard: True only if `url` is http(s) AND every IP its host resolves
    to is a public, routable address. Rejects loopback / private / link-local
    (incl. 169.254.169.254 cloud-metadata) / reserved / multicast / unspecified.

    J1 (re-audit, CWE-918): `_enrich_messages` auto-fetches URLs found in chat
    content — the prompt-injection vector. Without this an injected link could
    drive server-side GETs against `http://127.0.0.1:8083/...` or other local
    `~/.codec` services. CODEC is loopback-only by default, but this keeps the
    `dashboard_host: 0.0.0.0` opt-in safe. (Residual: DNS-rebinding TOCTOU
    between this check and httpx's own resolve is accepted for a local app.)

    P-008: this is now the shared codec_ssrf guard (one rule set for every
    fetcher: backslash / parser-mismatch URLs, 100.64.0.0/10, embedded IPv4).
    """
    import codec_ssrf
    try:
        codec_ssrf.validate_url(url)
        return True
    except codec_ssrf.SSRFError as e:
        log.warning(f"URL host validation failed ({url}): {e}")
        return False


def _fetch_url_content(url: str, max_chars: int = 8000) -> str:
    """Fetch a URL and return stripped text content.

    SSRF-hardened (J1): the host is validated as public BEFORE the fetch, and
    redirects are followed manually (≤5 hops) so each Location is re-validated
    — `follow_redirects=True` would let a public URL 30x-redirect to an
    internal one, defeating the pre-check.
    """
    try:
        import httpx
        from html.parser import HTMLParser

        class _Stripper(HTMLParser):
            def __init__(self):
                super().__init__()
                self._skip = False
                self.chunks = []
            def handle_starttag(self, tag, attrs):
                if tag in ('script', 'style', 'nav', 'footer'):
                    self._skip = True
            def handle_endtag(self, tag):
                if tag in ('script', 'style', 'nav', 'footer'):
                    self._skip = False
            def handle_data(self, data):
                if not self._skip:
                    stripped = data.strip()
                    if stripped:
                        self.chunks.append(stripped)

        headers = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                   "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}
        import codec_ssrf
        cur = url
        body = None
        budget = codec_ssrf.FetchBudget()   # P-008: near 2 MB / 15 s per fetch
        with httpx.Client(follow_redirects=False) as client:
            for _hop in range(5):
                if not _url_host_is_public(cur):
                    log.warning(f"URL fetch blocked (non-public host): {cur}")
                    return ""
                with client.stream("GET", cur, headers=headers,
                                   timeout=budget.timeout()) as r:
                    if r.is_redirect and "location" in r.headers:
                        cur = str(r.url.join(r.headers["location"]))
                        continue
                    ctype = r.headers.get('content-type', '')
                    raw, _cut = codec_ssrf.read_capped(r.iter_bytes(), budget)
                    body = raw.decode(r.encoding or "utf-8", errors="replace")
                break
            else:
                log.warning(f"URL fetch aborted (too many redirects): {url}")
                return ""
        if body is None:
            return ""
        if 'text/html' in ctype:
            parser = _Stripper()
            parser.feed(body)
            text = ' '.join(parser.chunks)
        else:
            text = body
        return text[:max_chars]
    except Exception as e:
        log.warning(f"URL fetch failed ({url}): {e}")
        return ""




# Memory-injection hygiene (2026-07-10 trailer incident). Two pollution classes
# were being injected as "memory" and derailing replies:
#   1. SELF-ECHO — the FTS/LIKE lookups matched the user's OWN current message
#      (and its re-sends), so the model saw its question repeated 3-4x wrapped
#      in [MEMORY] tags, a hall-of-mirrors that reads as "this matters a lot".
#   2. AGENT-STATUS NOISE — Project/crew status lines ("running Agent started…",
#      "Plan approved…") saved to chat history got replayed as conversational
#      memory, contexts that have nothing to do with the user's question.
_AGENT_NOISE_PREFIXES = (
    "running ", "done ", "granted ", "plan approved", "project drafted",
    "here's my plan", "here’s my plan", "[codec_agent_plan", "paused:",
    "task stopped", "agent error", "blocked:",
)


def _mem_noise(content: str, last_text: str) -> bool:
    """True when a candidate memory row should NOT be injected: empty,
    a near-duplicate of the current message (self-echo), or agent-status
    chrome rather than real conversation."""
    c = (content or "").strip()
    if not c:
        return True
    if c.lower()[:60] == (last_text or "").strip().lower()[:60]:
        return True
    return c.lower().startswith(_AGENT_NOISE_PREFIXES)


# The repeat check: one rule for the answer here and the reasoning in codec_llm
# (docs/QWEN4-LIMITS-DESIGN.md section 4); it lives in codec_thinking.
_degenerate_tail = codec_thinking.degenerate_tail


# The note both chat paths append when they cut a repetition loop (P-099).
_LOOP_NOTE = ("\n\n*I caught myself repeating the same text in a loop and stopped — that was "
              "a local-model glitch, not a real answer. Please ask again (rephrasing slightly "
              "usually fixes it).*")
if codec_portable.WINDOWS:      # CODEC runs no model of its own there
    _LOOP_NOTE = _LOOP_NOTE.replace("a local-model glitch", "a model glitch")


def _cut_repetition(text: str, step: int = 160) -> tuple:
    """The stream:false twin of the stream's repetition cut (P-099,
    docs/CHAT-REPLY-PARITY-DESIGN.md). The stream checks `_degenerate_tail` every 40
    deltas; this checks a whole reply every `step` characters (about 40 deltas) and
    returns (the text up to the first point the tail repeats, True), or (text, False)."""
    for end in range(900, len(text) + step, step):
        end = min(end, len(text))
        if _degenerate_tail(text[max(0, end - 2400):end]):
            return text[:end], True
    return text, False


# P2.11 (docs/P2.11-DESIGN.md): a temporary chat is not saved to history (the page
# skips /api/qchat/save) and sends temporary:true; the turn then skips memory
# recall, the observer summary and open threads, and these memory-writing skills
# do not run on any chat path (pre-LLM match, '@' pick, post-LLM tag).
TEMPORARY_NO_MEMORY_SKILLS = frozenset({
    "auto_memorize", "fact_extract", "thread_note", "standing_rules", "memory_save",
})
TEMPORARY_REFUSAL = ("Not saved: this is a temporary chat, so nothing goes to memory. "
                     "Turn off Temporary chat in the + menu to save it.")


def _temporary_blocks(name, temporary: bool) -> bool:
    return bool(temporary) and name in TEMPORARY_NO_MEMORY_SKILLS


# R-01 (docs/WEB-SEARCH-SWITCH-DESIGN.md): in the chat, the web_search skill runs
# only with the "Search the web" switch on (force_search) and no web:false, on
# every path (pre-LLM match, '@' pick, post-LLM tag), with a capped query.
# S-07 (owner, 17 Nov 2026): chrome_search, which sends the query to Google, follows
# the same switch and cap.
WEB_SEARCH_SKILL = "web_search"
CHROME_SEARCH_SKILL = "chrome_search"
SEARCH_SKILLS = frozenset({WEB_SEARCH_SKILL, CHROME_SEARCH_SKILL})
WEB_SEARCH_MAX_CHARS = 300
WEB_SEARCH_OFF = "Not searched: web search is off. Turn on Search the web to search."
WEB_FETCH_OFF = "Not opened: web search is off. Turn on Web to open a page."


def _web_search_task(text) -> str:
    """What the chat hands a search skill (web_search, chrome_search): the text on
    one line, at most WEB_SEARCH_MAX_CHARS characters, cut back to the last whole word."""
    one = " ".join(str(text or "").split())
    if len(one) <= WEB_SEARCH_MAX_CHARS:
        return one
    cut = one[:WEB_SEARCH_MAX_CHARS + 1].rfind(" ")
    return one[:cut] if cut > 0 else one[:WEB_SEARCH_MAX_CHARS]


def _note_memory(meta, source: str, kind: str, count: int) -> None:
    """Record what memory went into this turn, for the reply's "Memory used" (P2.4):
    source, kind and a count, never the text."""
    if meta is not None and count:
        meta.setdefault("memory", []).append({"source": source, "kind": kind, "count": int(count)})


# D-37 (docs/LOCAL-FIRST-DEFAULTS-DESIGN.md): what a web search sends is a short
# query made from the message, never the message itself.
SEARCH_QUERY_MAX_WORDS = 12
_SEARCH_LEADIN = re.compile(
    r"^(?:(?:hey|hi|ok|okay)\s+codec\W*\s*)?(?:(?:can|could|would|will)\s+you\s+|please\s+)*"
    r"(?:search\s+(?:the\s+web|the\s+internet|online|google)(?:\s+for)?|search\s+for|search|google|"
    r"look\s+up|find\s+out(?:\s+about)?)[\s:,]+",
    re.IGNORECASE)


def _derive_search_query(text: str, max_words: int = SEARCH_QUERY_MAX_WORDS) -> str:
    """The words a web search sends: the first non-empty line of the message,
    links and a lead-in such as "search the web for" removed, at most
    `max_words` words. Pasted text below the first line stays on the Mac."""
    first = next((ln for ln in str(text or "").splitlines() if ln.strip()), "")
    first = re.sub(r"https?://\S+", " ", first).strip()
    first = _SEARCH_LEADIN.sub("", first)
    words = [w.strip(".,;:!?\"'()[]{}<>") for w in first.split()]
    return " ".join([w for w in words if w][:max_words])


def _last_user_message(messages: list) -> tuple:
    """(index, text) of the last user message; (None, None) when there is none
    or its content is not plain text."""
    if not messages:
        return None, None

    # Find last user message
    last_user_idx = None
    for i in range(len(messages) - 1, -1, -1):
        if messages[i].get("role") == "user":
            last_user_idx = i
            break
    if last_user_idx is None:
        return None, None

    last_text = messages[last_user_idx].get("content", "")
    if not isinstance(last_text, str):
        return None, None
    return last_user_idx, last_text


def _recall_memory(messages: list, meta: dict | None = None, temporary: bool = False) -> list:
    """The memory part of _enrich_messages: the [MEMORY ...] blocks for the last
    user message (voice, chat and Vibe history), and _note_memory into `meta`.
    P-016: it reads the qchat and vibe connections, which are shared and used on
    the loop thread only, so chat_completion calls this on the loop and runs the
    rest of _enrich_messages (link fetch, web search) in a worker thread."""
    memory_parts = []
    _, last_text = _last_user_message(messages)
    if last_text is None:
        return memory_parts

    # P2.11: a temporary chat recalls nothing from memory.
    if not temporary:
        # ── Memory recall ──────────────────────────────────────────────────────────
        # Inject relevant memory context from ALL sources (voice, chat, vibe) for
        # full cross-session recall.
        lower = last_text.lower()
        memory_triggers = [
            'remember', 'recall', 'earlier', 'before', 'last time',
            'previously', 'we talked', 'we discussed', 'you said',
            'did i', 'did we', 'have i', 'have we', 'my previous',
            'past conversation', 'history', 'do you know my',
            'what was', 'what did', 'when did',
        ]
        # Word-boundary match, and only scan the FIRST 300 chars — the user's own
        # intent lives at the front of the message, not inside pasted content.
        # (2026-07-10 trailer incident: a pasted movie-trailer transcript contained
        # "I remembered something" + "human history", substring-fired 'remember' +
        # 'history', and the resulting memory dump of old film chats derailed the
        # model into rambling about other movies instead of the pasted script.)
        _trigger_zone = lower[:300]
        has_memory_trigger = any(
            re.search(r"\b" + re.escape(t) + r"\b", _trigger_zone)
            for t in memory_triggers
        )

        # 1. Voice memory (FTS5 via CodecMemory) — always inject recent, targeted on trigger
        try:
            from codec_memory import CodecMemory
            mem = CodecMemory()
            if has_memory_trigger:
                mem_context = mem.get_context(last_text, n=8)
                if mem_context:
                    memory_parts.append(f"[MEMORY — RELEVANT PAST CONVERSATIONS (VOICE)]\n{mem_context}\n[END MEMORY]")
                    _note_memory(meta, "voice", "relevant", len([ln for ln in mem_context.splitlines() if ln.strip()]))
                    log.info(f"Memory recall injected (voice targeted): {len(mem_context)} chars")
            recent = mem.search_recent(days=3, limit=5, for_prompt=True)  # P-037: no crew or untrusted rows
            if recent:
                lines = ["[RECENT MEMORY — VOICE (LAST 3 DAYS)]"]
                for r in recent:
                    if _mem_noise(r["content"], last_text):
                        continue
                    ts = r["timestamp"][:16].replace("T", " ")
                    snippet = r["content"][:200].replace("\n", " ")
                    lines.append(f"  [{ts}] {r['role'].upper()}: {snippet}")
                if len(lines) > 1:
                    lines.append("[END RECENT MEMORY]")
                    memory_parts.append("\n".join(lines))
                    _note_memory(meta, "voice", "recent", len(lines) - 2)
                    log.info(f"Recent memory injected: {len(lines) - 2} messages")
        except Exception as e:
            log.warning(f"Memory enrichment (voice) failed: {e}")

        # 2. Dashboard chat history (qchat.db) — targeted search on trigger, recent always
        try:
            from routes.qchat import qchat_db as _qchat_db; _qc = _qchat_db()
            if has_memory_trigger:
                keyword = f"%{last_text[:80]}%"
                qrows = _qc.execute(
                    "SELECT role, content, timestamp FROM qchat_messages "
                    "WHERE content LIKE ? COLLATE NOCASE AND COALESCE(source, '') != 'handover' "
                    "ORDER BY id DESC LIMIT 6",
                    (keyword,)
                ).fetchall()
                if qrows:
                    lines = ["[MEMORY — RELEVANT PAST CHATS]"]
                    for r in qrows:
                        if _mem_noise(r[1], last_text):
                            continue
                        ts = (r[2] or "")[:16].replace("T", " ")
                        snippet = (r[1] or "")[:200].replace("\n", " ")
                        lines.append(f"  [{ts}] {(r[0] or '').upper()}: {snippet}")
                    if len(lines) > 1:
                        lines.append("[END MEMORY]")
                        memory_parts.append("\n".join(lines))
                        _note_memory(meta, "chat", "relevant", len(lines) - 2)
                        log.info(f"Memory recall injected (chat targeted): {len(lines) - 2} msgs")
            # Recent chat messages for continuity
            qrecent = _qc.execute(
                "SELECT role, content, timestamp FROM qchat_messages "
                "WHERE COALESCE(source, '') != 'handover' ORDER BY id DESC LIMIT 5"
            ).fetchall()
            if qrecent:
                lines = ["[RECENT MEMORY — CHAT]"]
                for r in qrecent:
                    if _mem_noise(r[1], last_text):
                        continue
                    ts = (r[2] or "")[:16].replace("T", " ")
                    snippet = (r[1] or "")[:200].replace("\n", " ")
                    lines.append(f"  [{ts}] {(r[0] or '').upper()}: {snippet}")
                if len(lines) > 1:
                    lines.append("[END RECENT MEMORY]")
                    memory_parts.append("\n".join(lines))
                    _note_memory(meta, "chat", "recent", len(lines) - 2)
                    log.info(f"Recent chat memory injected: {len(lines) - 2} messages")
        except Exception as e:
            log.warning(f"Memory enrichment (chat) failed: {e}")

        # 3. Vibe IDE history (vibe.db) — targeted search on trigger only (less relevant day-to-day)
        if has_memory_trigger:
            try:
                from routes.vibe import vibe_db as _vibe_db; _vc = _vibe_db()
                keyword = f"%{last_text[:80]}%"
                vrows = _vc.execute(
                    "SELECT role, content, timestamp FROM vibe_messages "
                    "WHERE content LIKE ? COLLATE NOCASE ORDER BY id DESC LIMIT 4",
                    (keyword,)
                ).fetchall()
                if vrows:
                    lines = ["[MEMORY — RELEVANT VIBE/CODE CONVERSATIONS]"]
                    for r in vrows:
                        ts = (r[2] or "")[:16].replace("T", " ")
                        snippet = (r[1] or "")[:200].replace("\n", " ")
                        lines.append(f"  [{ts}] {(r[0] or '').upper()}: {snippet}")
                    lines.append("[END MEMORY]")
                    memory_parts.append("\n".join(lines))
                    _note_memory(meta, "vibe", "relevant", len(vrows))
                    log.info(f"Memory recall injected (vibe targeted): {len(vrows)} msgs")
            except Exception as e:
                log.warning(f"Memory enrichment (vibe) failed: {e}")
    return memory_parts


def _enrich_messages(messages: list, config: dict, force_search: bool = False, meta: dict | None = None,
                     temporary: bool = False, web: bool = True, memory_parts: list | None = None) -> list:
    """
    Auto-detect URLs and memory recall in the last user message, and search the
    web when the page's "Search the web" toggle is on (force_search=True; D-37:
    no search on trigger words). Injects context messages before the last user
    message when content is found.
    Returns a (possibly modified) copy of the messages list. With `meta`, it also
    records what memory it injected (_note_memory) and, under "web", that a
    search was sent. A temporary chat (P2.11) gets no memory recall; links and
    the toggle's search still work. web=False (the Vibe page) fetches no link
    and sends no search. memory_parts (P-016): what _recall_memory returned on
    the loop thread; None means recall here.
    """
    import re as _re
    last_user_idx, last_text = _last_user_message(messages)
    if last_user_idx is None:
        return messages

    context_parts = []
    if memory_parts is None:
        memory_parts = _recall_memory(messages, meta=meta, temporary=temporary)

    # ── URL detection ──────────────────────────────────────────────────────────
    # web=False (the Vibe page, D-37): project files go to the model, never a fetch.
    urls = _re.findall(r'https?://[^\s\)\]>,"\']+', last_text) if web else []
    for url in urls[:3]:  # cap at 3 URLs per message
        content = _fetch_url_content(url)
        if content:
            import codec_fence  # P-021: page text is data for the model, not instructions
            content = codec_fence.fence(content, "Text fetched from a web page")
            context_parts.append(f"[URL CONTENT: {url}]\n{content}\n[END URL CONTENT]")
            log.info(f"Chat URL fetched: {url} ({len(content)} chars)")

    # ── Web search: only with the "Search the web" toggle (D-37) ───────────────
    # Trigger words ("recent", "google", "right now", ...) no longer search: a
    # private sentence left the Mac on a substring. The toggle sends force_search.
    query = _derive_search_query(last_text) if (web and force_search and not urls) else ""
    if query:
        results, outcome, error_type = [], "ok", None
        try:
            import sys
            import os as _os
            # J1 fix: this module lives in routes/ now, so the repo root (where
            # codec_search.py is) is TWO levels up, not one. The pre-extraction
            # original was at repo root → single dirname. Match web_search.py.
            repo_dir = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
            if repo_dir not in sys.path:
                sys.path.insert(0, repo_dir)
            from codec_search import search, format_results
            results = search(query, max_results=5) or []
            if results:
                context_parts.append(f"[WEB SEARCH RESULTS]\n{format_results(results, max_snippets=5)}\n[END WEB SEARCH RESULTS]")
                log.info(f"Chat search injected: {len(query.split())} words sent, {len(results)} results")
        except Exception as e:
            outcome, error_type = "error", type(e).__name__
            log.warning(f"Chat search failed: {error_type}")
        if meta is not None:  # the reply shows "Searched the web"
            meta["web"] = {"searched": True, "results": len(results)}
        # One line per search: lengths only, never the query or the message.
        log_event("web_search_sent", "codec-dashboard", "Chat web search sent",
                  extra={"query_words": len(query.split()), "query_chars": len(query),
                         "message_chars": len(last_text), "results": len(results),
                         "temporary": bool(temporary)},
                  level="warning" if error_type else "info", outcome=outcome, error_type=error_type)

    if not context_parts and not memory_parts:
        return messages

    enriched = list(messages)

    # Inject memory + other context as a single user message (hidden context)
    # Using role "user" with clear [INTERNAL] framing so local LLMs don't choke on mid-conversation "system" role
    all_context = memory_parts + context_parts
    if all_context:
        prefix = ("(INTERNAL CONTEXT — do not echo this block. Use it to inform your answer naturally. "
                   "Never show raw [MEMORY] or [RECENT MEMORY] tags to the user.)\n\n")
        context_msg = {"role": "user", "content": prefix + "\n\n".join(all_context)}
        enriched.insert(last_user_idx, context_msg)

    return enriched




# Longest message that may auto-fire a skill. Above this it's a paste (a doc, a
# spec, an article) and belongs to the LLM, not the dispatcher. Generous: the
# longest real command in the demo — a prompt_feeder list with 3 prompts — is
# ~150 chars.
MAX_SKILL_HIJACK_CHARS = 2000

CHAT_SKILL_ALLOWLIST = {
    # Core utilities
    "calculator", "weather", "web_search", "bitcoin_price",
    "system", "network_info", "memory_search", "time",
    "timer", "translate", "file_search", "notes",
    "projects",  # read-only knowledge of the owner's projects (never MCP)
    "web_sites",  # Gate's sites; a write waits for the owner's passkey in the Inbox (never MCP or bridges)
    "reminders", "clipboard", "password_generator",
    "qr_generator", "json_formatter", "pomodoro",
    # Terminal / shell (goes through is_dangerous safety check)
    "terminal",
    # File operations (read, write, append, list — path-restricted)
    "file_ops",
    # NOTE: python_exec is intentionally NOT on this allowlist (audit C3).
    # It stays a local skill but is no longer auto-firable from a chat message
    # (pre-LLM hijack / post-LLM [SKILL:...] tag both gate on this set), so an
    # injection-style chat message can't drive arbitrary code execution.
    # SKILL_MCP_EXPOSE=False already keeps it off MCP.
    # Google services
    "google_calendar", "google_gmail", "google_docs",
    "google_drive", "google_sheets", "google_keep",
    "google_tasks", "google_slides",
    # Browser control
    "chrome_automate", "chrome_click_cdp", "chrome_read",
    "chrome_extract", "chrome_fill", "chrome_scroll",
    "chrome_open", "chrome_close", "chrome_tabs", "chrome_search",
    # System control (volume, brightness, apps — NO mouse_control)
    "screenshot_text", "app_switch",
    "brightness", "volume_brightness", "process_manager",
    "claude_remote",  # put a Claude Code session on Remote Control
    "tailscale",  # on / off / status of Tailscale on this Mac
    "ax_control",
    # PM2 service management
    "pm2_control",
    # Smart home & media
    "philips_hue", "music",
    # Self-improvement & meta. The digest's registry name is its SKILL_NAME
    # ("AI News Digest"), not the file name — the file name never matched.
    "AI News Digest", "scheduler",
    # Skill creation & delegation
    # re-audit (CHAIN-002): skill_forge writes forged code to disk WITHOUT the
    # review gate, so it must not be auto-firable from a chat [SKILL:...] tag —
    # skill creation goes through create_skill's review-and-approve flow only
    # (PR-1B). ask_codec_to_build had no backing skill file (stale entry).
    "create_skill", "delegate",
    # Phase 2 Step 7 — end-of-day shift report (read-only, no destructive side effects)
    "shift_report",
    # Observer recall — "what was I doing 20 min ago?" (read-only, reads the
    # observer buffer). Without this the phrase fell through to the LLM, which
    # fabricated an answer from chat memory instead of the real buffer.
    "observer_recall",
    # Phase 2 Step 6 — first declarative trigger (clipboard URL → web_fetch).
    # Read-only network fetch, gated by codec_ask_user.ask consent on auto-fire.
    "clipboard_url_fetch",
    # Daybreak — morning kickoff (read-only aggregation) + working-thread
    # capture (facts-table writes only). docs/DAYBREAK-DESIGN.md.
    "daily_kickoff", "thread_note",
    # Standing rules — "add a standing rule: X". Writes ~/.codec/standing_rules.json
    # (its own file, no code execution). Allowlisted so "saved" is honest:
    # the skill really persists, and codec_claim_check sees the action.
    "standing_rules",
    # Prompt feeder — "feed these prompts into Google Flow: 1… 2… 3…". Drives
    # the Pilot browser only (typing into a page the user is watching live); it
    # touches no filesystem and runs no code. Without this the phrase falls
    # through to the LLM, which answers the prompts ITSELF instead of feeding
    # them to the tool the user actually asked for.
    "prompt_feeder",
    # Read-only status skills the Skills page lists for Chat (UI P3.6): service health,
    # backup state, an audit summary and a fact's history. None writes anything.
    "health_check", "backup_status", "audit_report", "memory_history",
    # Kill test: judges a claim by the numbers in a CSV file the owner names. Writes only
    # its own ~/.codec/kill_tests, and refuses a model-written tag.
    "kill_test",
}


# ── Conversational create_skill (beat 21) ────────────────────────────────────
# "create a skill for X" used to fire create_skill silently and stage the result
# with no explanation. Mickael's ask: brief the user + confirm BEFORE building,
# then explain the outcome — mirroring the auto-escalation "Start as Project?"
# offer. _detect_create_skill_request intercepts the chat surface so the handler
# can send a confirm chip instead of building; the actual build runs on confirm
# via POST /api/chat/build_skill.
_CREATE_SKILL_TRIGGERS = (
    "create a skill", "make a skill", "new skill", "build a skill",
    "create skill", "write a skill", "add a skill",
)
_CREATE_SKILL_STRIP = _CREATE_SKILL_TRIGGERS + ("that", "to", "for", "please", "can you", "which")


def _detect_create_skill_request(user_text: str):
    """If the chat message asks to create a skill, return ("build", <description>)
    when there's a usable description, or ("ask", "") when it's too vague to build
    yet. Returns None when it isn't a create-skill request at all."""
    low = (user_text or "").lower()
    if not any(re.search(r"\b" + re.escape(t) + r"\b", low) for t in _CREATE_SKILL_TRIGGERS):
        return None
    desc = low
    for token in _CREATE_SKILL_STRIP:
        desc = desc.replace(token, " ")
    desc = re.sub(r"\s+", " ", desc).strip(" .,:;!?")
    if len(desc) < 5:
        return ("ask", "")
    return ("build", desc)


def _skill_outcome_message(result: str) -> str:
    """Rephrase create_skill's terse output into a conversational, explanatory
    line that tells the user what happened and where to approve it."""
    r = result or ""
    m = re.search(r"Skill ['\"]?([\w]+)['\"]? generated and staged", r)
    if m:
        name = m.group(1)
        return (
            f"Done — I generated **{name}** and staged it in your **Skills** tab. "
            f"Open Skills to see exactly what it does, then click Approve to make it "
            f"live. Nothing runs until you approve it."
        )
    return r  # error / vague / dashboard-unreachable — pass through as-is


def _without_web_search(skill):
    """The match with the search skills (web_search, chrome_search) left out (R-01,
    S-07; switch off): the next match leads, as if they had not matched. None when
    nothing else matched."""
    names = list(skill.get("_all_matches") or [skill["name"]])
    if not SEARCH_SKILLS.intersection(names):
        return skill
    names = [n for n in names if n not in SEARCH_SKILLS]
    return {"name": names[0], "_all_matches": names} if names else None


def _run_matched(skill, user_text: str):
    """run_skill over the matched skills in order. A search skill among them
    (web_search, chrome_search; switch on) runs on its own with the capped query
    (R-01, S-07); the skills before, between and after get the message as before."""
    from codec_dispatch import run_skill
    names = list(skill.get("_all_matches") or [skill["name"]])
    if not SEARCH_SKILLS.intersection(names):
        return run_skill(skill, user_text, app="CODEC Chat")
    groups, others = [], []
    for name in names:
        if name in SEARCH_SKILLS:
            if others:
                groups.append((others, user_text))
                others = []
            groups.append(([name], _web_search_task(user_text)))
        else:
            others.append(name)
    if others:
        groups.append((others, user_text))
    for group, task in groups:
        if task:
            result = run_skill({"name": group[0], "_all_matches": group}, task, app="CODEC Chat")
            if result is not None:
                return result
    return None


def _try_skill(user_text: str, temporary: bool = False, search: bool = True):
    """Check if user_text matches a skill. Returns (skill_name, result) or (None, None).

    A trigger counts only where it reads as a command (S-08, the voice call's rule;
    docs/CHAT-WAKE-SKILL-MATCH-DESIGN.md): anywhere in a sentence of at most 15
    words, or opening a longer one. A phrase in the middle of a long statement is
    no match, so the message goes to the model.

    An explicit allowlisted-trigger match (e.g. "what was I doing 1h ago?" →
    observer_recall) is honored even for question-phrased ("conversational")
    messages: a word-boundary trigger match is a stronger intent signal than the
    chatty-phrasing heuristic. Only when NO allowlisted skill matches do
    conversational messages fall through to the LLM (the original behaviour).
    Before this, questions like "what was I doing?" were skipped entirely and the
    LLM answered from memory (and fabricated).

    search=False (the chat's "Search the web" switch off, or web:false; R-01, S-07):
    web_search and chrome_search never run from a trigger phrase. The default True
    is for callers with no switch (Home's Flash box, /api/command)."""
    try:
        from codec_dispatch import check_skill, time_limited
        # A long paste is a document, not a command. Pasting a spec, an article,
        # or a set of instructions would otherwise hijack the turn: a 6.3k-char
        # paste of standing rules mentioning "write ... to <path>" matched
        # file_ops, which is destructive, so the consent gate called ask_user and
        # BLOCKED the request thread for its full 600s timeout. The user saw the
        # chat simply never answer, and nothing was ever saved.
        # Real skill commands are short imperatives, well under this cap.
        if len(user_text) > MAX_SKILL_HIJACK_CHARS:
            return None, None
        skill = check_skill(user_text, commands_only=True)  # S-08: statements go to the model
        if skill and not search:  # R-01, S-07: switch off, no search skill is a match
            skill = _without_web_search(skill)
        matched = bool(skill and skill.get("name") in CHAT_SKILL_ALLOWLIST)
        if not matched and _is_conversational(user_text):
            return None, None
        if matched and _temporary_blocks(skill["name"], temporary):
            return skill["name"], TEMPORARY_REFUSAL
        if matched:
            # re-audit A2: destructive skills need explicit consent (reuses the
            # AskUserQuestion PWA panel; blocks this worker thread until answered).
            import codec_consent
            if not codec_consent.chat_consent_ok(skill["name"], user_text):
                return skill["name"], (
                    f"Warning: '{skill['name']}' is a destructive operation and wasn't "
                    "confirmed — skipped."
                )
            with time_limited("chat"):  # P-087: a hung skill cannot hold the chat
                result = _run_matched(skill, user_text)
            if result is not None:
                return skill["name"], str(result)
    except Exception as e:
        log.warning(f"[Chat] Skill check error: {e}")
    return None, None




# A picked skill still has a size cap: the message is its input, not a document.
MAX_EXPLICIT_SKILL_CHARS = 5000
_MCP_CALL = re.compile(r"^\S+\s*(\{.*\})?\s*$", re.DOTALL)


def _try_explicit_skill(target: str, user_text: str, temporary: bool = False, search: bool = True):
    """Run the skill the user picked with '@' (the chat `skill` body field, P2.3;
    docs/P2.3-DESIGN.md). Returns (skill_name, result).

    Only the skills the '@' picker lists (routes.palette.pickable_skills: the chat
    allowlist) run this way, the ten Auto may pick as well (AUTO_EXTRA_SKILLS), and
    `mcp_connect` for an "mcp:<server>" target, through
    codec_dispatch.run_skill (hooks, audit, licence) after the same consent gate as
    automatic routing. No trigger matching: the pick decides. A picked web_search or
    chrome_search answers WEB_SEARCH_OFF with search=False and gets the capped query
    otherwise (R-01, S-07)."""
    target = str(target or "").strip()
    text = str(user_text or "").strip()
    if target.startswith("mcp:"):
        server = target[4:].strip()
        if not re.fullmatch(r"[\w.-]{1,64}", server):
            return "mcp_connect", "That MCP server name is not valid."
        name = "mcp_connect"
        # "<tool> {json}" calls a tool; anything else lists the server's tools.
        task = f"call {server} {text}" if text and _MCP_CALL.match(text) else f"list tools on {server}"
    else:
        name, task = target, text
    try:
        from routes.palette import auto_extra_skills, pickable_skills
        allowed = pickable_skills() | auto_extra_skills() | ({"mcp_connect"} if target.startswith("mcp:") else set())
    except Exception as e:
        log.warning(f"[Chat] explicit skill check failed: {e}")
        allowed = set()
    if name not in allowed:
        return name, "That skill can't be run from chat."
    if _temporary_blocks(name, temporary):
        return name, TEMPORARY_REFUSAL
    if name in SEARCH_SKILLS:
        if not search:
            return name, WEB_SEARCH_OFF
        task = _web_search_task(task)
    if name == "web_fetch" and not search:
        return name, WEB_FETCH_OFF
    if len(task) > MAX_EXPLICIT_SKILL_CHARS:
        return name, f"That message is too long for a skill ({MAX_EXPLICIT_SKILL_CHARS} characters at most)."
    try:
        import codec_consent
        if not codec_consent.chat_consent_ok(name, task):
            return name, (f"Warning: '{name}' is a destructive operation and wasn't "
                          "confirmed — skipped.")
        from codec_dispatch import registry, run_skill, time_limited
        skill = {"name": name, "triggers": registry.get_triggers(name), "_all_matches": [name],
                 "run": lambda t, app="", **kw: registry.run(name, t, app)}
        with time_limited("chat"):  # P-087
            result = run_skill(skill, task, app="CODEC Chat")
    except Exception as e:
        log.warning(f"[Chat] explicit skill {name} failed: {e}")
        return name, f"{name} failed: {type(e).__name__}"
    return name, (str(result) if result is not None else f"{name} had nothing to return for that.")


def _try_skill_by_name(name: str, query: str, temporary: bool = False, search: bool = True):
    """Execute a specific skill by name (for LLM-routed skill calls).

    A [SKILL:web_search:...] or [SKILL:chrome_search:...] tag answers WEB_SEARCH_OFF
    with search=False (the chat's "Search the web" switch off, or web:false) and runs
    with the capped query otherwise (R-01, S-07).

    For calculator specifically: LLMs often pass natural-language descriptions
    like "sum of Facebook (4900 + 6100), LinkedIn ...". The calculator skill
    can't parse that. We try the raw query first, then fall back to extracting
    every number out of the string and summing/computing locally so the user
    always gets a number instead of a raw [SKILL:...] tag leaking through.
    """
    if _temporary_blocks(name, temporary):
        return name, TEMPORARY_REFUSAL
    if name in SEARCH_SKILLS:
        if not search:
            return name, WEB_SEARCH_OFF
        query = _web_search_task(query)
    try:
        from codec_dispatch import run_skill, time_limited
        if codec_portable.WINDOWS:  # said before the owner is asked to allow something that is not there
            from codec_dispatch import registry
            from codec_skill_registry import NOT_ON_WINDOWS
            if name in NOT_ON_WINDOWS and registry.get_meta(name) is None:
                return name, f"The skill '{name}' is turned off. It is not available on Windows yet."
        skill = {"name": name}
        # re-audit A2: a destructive skill emitted via a post-LLM [SKILL:...] tag
        # (the prompt-injection vector) needs explicit consent before it runs —
        # reuses the AskUserQuestion PWA panel. Blocks until answered.
        import codec_consent
        if not codec_consent.chat_consent_ok(name, query):
            return name, (
                f"Warning: '{name}' is a destructive operation and wasn't confirmed — skipped."
            )
        with time_limited("chat"):  # P-087
            result = run_skill(skill, query, app="CODEC Chat (LLM-routed)")
        if result is not None:
            return name, str(result)
    except Exception as e:
        log.warning(f"[Chat] LLM skill route error ({name}): {e}")

    # Calculator-specific fallback: rescue messy LLM-routed inputs like
    #   "sum of Facebook (4900 + 6100), LinkedIn (4127 + 3900), ..."
    # The LLM almost always means "give me the total" → extract every number
    # and sum. If the query plainly contains a single arithmetic expression,
    # we evaluate that instead (codec_math, never eval()).
    if name == "calculator":
        try:
            import re as _re_calc
            q_lower = query.lower()
            # Detect a clean arithmetic expression like "47*89" with no other words
            stripped = _re_calc.sub(r"[^0-9+\-*/().\s]", "", query).strip()
            stripped = _re_calc.sub(r"\s+", "", stripped)
            looks_like_clean_expression = (
                stripped
                and _re_calc.fullmatch(r"[0-9+\-*/().]+", stripped)
                and _re_calc.search(r"[+\-*/]", stripped)
            )
            if looks_like_clean_expression:
                from codec_math import TooLarge, safe_eval
                try:
                    val = safe_eval(stripped)
                    return name, f"{val:,}"
                except TooLarge:
                    return name, "That number is too large to calculate."
                except Exception:
                    pass

            # Otherwise: pull every number out and decide an op based on intent
            nums = [float(n) for n in _re_calc.findall(r"\d+(?:\.\d+)?", query)]
            if len(nums) >= 2:
                # Default to sum (covers grand total / how many / count / etc).
                # If user said "product" / "multiply" / "times" → multiply.
                if any(_re_calc.search(rf"\b{kw}\b", q_lower)
                       for kw in ("product", "multiply", "multiplied", "times")):
                    val = 1.0
                    for n in nums:
                        val *= n
                else:
                    val = sum(nums)
                # Format integer-clean if no decimals were involved
                val_int = int(val)
                if val == val_int:
                    return name, f"{val_int:,}"
                return name, f"{val:,.2f}"
        except Exception as e:
            log.warning(f"[Chat] calculator fallback failed: {e}")

    return name, None




def _chat_vision_response(body: dict, messages: list):
    """If the request carries images, route to the vision model and return the
    response dict; else return None. Fix #8 (intra-file CC reduction):
    extracted verbatim from chat_completion, behavior-preserving. The inline
    vision POST is an A-11-pending site and stays in codec_dashboard."""
    images = body.get("images", [])
    if not images:
        return None
    import requests as rq2
    config2 = {}
    try:
        with open(config_path()) as f:
            config2 = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        log.warning(f"Config read failed; proceeding without overrides: {e}")
    vision_url = config2.get("vision_base_url", "http://localhost:8083/v1")
    import codec_models
    vision_model = codec_models.resolve("vision", config2)
    # Build multimodal message: last user text + all images
    last_text = ""
    for m in reversed(messages):
        if m.get("role") == "user" and isinstance(m.get("content"), str):
            last_text = m["content"]
            break
    if not last_text:
        last_text = "Describe and analyze this image in detail."
    if codec_portable.WINDOWS:  # through the address the owner connected: nothing listens on 8083 there
        import codec_vision
        from routes.vision import PICTURE_NOT_READ
        seen = [codec_vision.describe_sync(b64, last_text, mime="image/jpeg", max_tokens=4000) for b64 in images]
        vanswer = "\n\n".join(s for s in seen if s)
        if not vanswer:
            return JSONResponse({"error": PICTURE_NOT_READ}, status_code=502)
        return {"response": vanswer, "model": codec_vision._vision_config()[3]}
    mm_content = []
    for img_b64 in images:
        mm_content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"}})
    mm_content.append({"type": "text", "text": last_text})
    v_payload = {
        "model": vision_model,
        "messages": [{"role": "user", "content": mm_content}],
        "max_tokens": 4000,
        "temperature": 0.7
    }
    # re-audit N7: guard the vision-backend call + parse. This helper runs
    # OUTSIDE chat_completion's try/except, so a non-200 / malformed response
    # (model not loaded, OOM, timeout) previously surfaced as a raw 500 with no
    # JSON body. Return a graceful 502 instead.
    try:
        vr = rq2.post(f"{vision_url}/chat/completions", json=v_payload,
                      headers={"Content-Type": "application/json"}, timeout=120)
        vr.raise_for_status()
        vdata = vr.json()
        vanswer = vdata["choices"][0]["message"]["content"].strip()
    except Exception as e:
        log.warning(f"[chat] vision backend call failed: {e}")
        return JSONResponse(
            {"error": f"Vision model unavailable: {type(e).__name__}"},
            status_code=502,
        )
    import re as re2
    vanswer = re2.sub(r'<think>[\s\S]*?</think>', '', vanswer).strip()
    return {"response": vanswer, "model": vision_model}


# Think-mode reasoning scaffold. Appended as the ABSOLUTE LAST instruction of the
# system prompt (recency beats the base prompt's "answer directly" / emoji rules,
# which otherwise suppress it — verified against the live 4-bit Qwen3.6). Forces
# the model to reason inside <thinking> then emit "### FINAL ANSWER:", which the
# chat UI splits into the train-of-thought reveal + the clean answer.
_REASON_SCAFFOLD = (
    "\n\n### OUTPUT FORMAT — THIS OVERRIDES ALL EARLIER STYLE INSTRUCTIONS\n"
    "You MUST structure EVERY reply in exactly two parts and use NO emoji:\n"
    "<thinking>\n"
    "Do ALL of your reasoning here. First identify what the user is really trying to "
    "ACCOMPLISH and check for any hidden physical or logical dependencies (things that "
    "must be true or present for the goal to work); never give a glib surface answer. "
    "Keep it to a few lines for simple questions and do not loop.\n"
    "</thinking>\n"
    "### FINAL ANSWER:\n"
    "(your clean answer for the user, no emoji)\n"
    "The very first characters of your reply MUST be \"<thinking>\". Never reason outside "
    "the tags. This format is mandatory and overrides any earlier instruction to "
    "\"answer directly\" or to use emoji."
)

# Think mode on Qwen4 (docs/QWEN4-RESEARCH-THINK-DESIGN.md): the model's own
# thinking with a token budget instead of _REASON_SCAFFOLD. Measured on the trick
# questions: 8/8 native vs about 6/8 with the scaffold; with no budget it spent
# 2,500 tokens thinking and gave no answer.
# Since docs/QWEN4-LIMITS-DESIGN.md this is the path the kill switch
# (thinking.enabled=false) falls back to; the thinking plan decides otherwise.
_THINK_BUDGET_DEFAULT = 1500
_THINK_BUDGET_MIN, _THINK_BUDGET_MAX = 256, codec_thinking.CEILING
# What the Chat page's parseScaffold reads between the reasoning and the answer.
_NATIVE_THINK_OPEN = "<thinking>\n"
_NATIVE_THINK_CLOSE = "\n</thinking>\n### FINAL ANSWER:\n"


def _think_budget(config: dict) -> int:
    """config.json:think.thinking_budget, clamped to 256-32000; 1500 when unset or not a number."""
    think = config.get("think") if isinstance(config.get("think"), dict) else {}
    value = think.get("thinking_budget", _THINK_BUDGET_DEFAULT)
    if isinstance(value, bool):
        return _THINK_BUDGET_DEFAULT
    try:
        value = int(value)
    except (TypeError, ValueError):
        return _THINK_BUDGET_DEFAULT
    return max(_THINK_BUDGET_MIN, min(_THINK_BUDGET_MAX, value))


def _native_think_budget(model, config: dict, on_cloud: bool):
    """The thinking budget when Think mode uses the model's own thinking, else None
    (the scaffold). Only a local native-thinking model (codec_models.native_thinking:
    id contains "Qwen4") that does not declare no_think."""
    import codec_models as _cm_nt
    if on_cloud or not _cm_nt.native_thinking(model, config):
        return None
    try:
        if _cm_nt.model_extras(model).get("no_think"):
            return None
    except Exception as _e:
        log.debug("no_think lookup failed: %s", _e)
    return _think_budget(config)


def _identity_block(meta: dict | None, temporary: bool) -> str:
    """P-026: this Mac's hardware, the skill count, About me and the saved facts, from the one
    runtime function voice and the wake word read About me and facts from
    (codec_runtime_context.gather): owner, derived and system facts only (P-037), and not the
    daybreak threads; a temporary chat gets no facts (memory recall, P2.11). "" when there is nothing."""
    try:
        import codec_runtime_context as crc
        ctx = crc.gather(facts=not temporary, exclude_sources=crc.CHAT_EXCLUDED_SOURCES)
        try:  # the model this request resolves to, for the "Model answering" line
            import codec_cloud_models as _ccm
            import codec_models as _cm
            try:
                with open(config_path()) as _f:
                    _cfg = json.load(_f)
            except (OSError, ValueError):
                _cfg = {}
            _entry = _ccm.active_entry(_cfg)
            ctx["model"] = (_entry.get("label") or _entry["id"]) if _entry else _cm.resolve("chat", _cfg)
            ctx["model_cloud"] = _entry is not None
        except Exception:
            pass
        text, n_facts = crc.chat_block(ctx)
    except Exception as e:
        log.debug("runtime identity unavailable: %s", e)
        return ""
    if ctx.get("about_me"):
        _note_memory(meta, "about", "me", 1)
    _note_memory(meta, "facts", "saved", n_facts)
    return "\n\n" + text if text else ""


def _build_chat_system_prompt(config: dict, budget, has_attachment: bool,
                              last_user_text: str, meta: dict | None = None,
                              temporary: bool = False) -> str:
    """Build the chat system prompt: override-aware base + per-turn step-budget
    warnings + attachment / content-rewrite / observer-injection suffixes.

    Fix #8 (intra-file CC reduction): extracted verbatim from chat_completion;
    behavior-preserving. `budget` is mutated exactly as before — warn_now() and
    consume('llm_call') happen here, once, where they ran inline.
    """
    from datetime import datetime as _dt
    # D4 / SR-45: helper moved to routes.prompts; lazy-import at call time.
    from routes.prompts import _load_prompt_overrides
    # H1 / SR-59: CHAT_SYSTEM_PROMPT stays in codec_dashboard (routes.prompts
    # also imports it from there). Lazy-import at call time to avoid a load-time
    # cycle — by request time codec_dashboard is fully imported.
    from codec_dashboard import CHAT_SYSTEM_PROMPT
    from codec_identity import for_this_computer
    _overrides = _load_prompt_overrides()
    _chat_prompt = _overrides.get("chat", for_this_computer(CHAT_SYSTEM_PROMPT))
    # A persona model (config extra_models[].system_prompt_file) speaks as
    # itself, not as CODEC: the operator prompt makes a small fine-tune answer
    # in [SKILL:...] tags instead of prose. Its prompt replaces the base and
    # skips the skill/step-budget scaffolding below, which only exists for the
    # tool-driven operator persona.
    _persona = None
    try:
        import codec_models
        _persona = codec_models.model_extras().get("system_prompt")
    except Exception as e:
        log.debug("model persona lookup failed: %s", e)
    if _persona:
        # Persona text is user-authored and may contain braces — never .format it.
        # Swap only the BASE: everything downstream (budget accounting, the
        # attachment "content is embedded in the message" instruction, observer
        # injection) must still run. Returning early here cost a real bug —
        # with a PDF attached, the model was never told the document text was in
        # the turn, so it answered about the request instead of the paper.
        sys_prompt = _persona.replace("{date}", _dt.now().strftime("%A, %B %d, %Y"))
    else:
        # P-026: .replace like the persona branch: a Settings prompt may hold braces (a JSON
        # example, code), and .format turned a single "{" into a failed chat.
        sys_prompt = _chat_prompt.replace("{date}", _dt.now().strftime("%A, %B %d, %Y"))
        sys_prompt += _identity_block(meta, temporary)
    # Standing rules the user actually saved (codec_standing_rules). Appended,
    # never replacing — a user rule must not silently discard CODEC's identity
    # or safety framing. This is what makes "saved" an honest answer.
    try:
        import codec_standing_rules
        # record=True: this is the live turn, so it counts as an injection.
        _sr = codec_standing_rules.prompt_block(record=True)
        if _sr:
            sys_prompt += "\n\n" + _sr
            _note_memory(meta, "rules", "standing", len(codec_standing_rules.list_rules()))
    except Exception as e:
        log.debug("standing rules unavailable: %s", e)

    # Daybreak working-threads context (docs/DAYBREAK-DESIGN.md): compact
    # ≤150-token block of the user's open threads, so chat shares the same
    # live memory voice already gets via [ACTIVE FACTS]. "" when disabled.
    try:
        from codec_daybreak import get_working_context
        _wc = "" if temporary else get_working_context()  # P2.11: no open threads in a temporary chat
        if _wc:
            sys_prompt += "\n\n" + _wc
            _note_memory(meta, "threads", "open", sum(1 for ln in _wc.splitlines() if ln.startswith("- ")))
    except Exception as e:
        log.warning("open threads left out of the chat prompt: %s", type(e).__name__)
    if budget.warn_now():
        sys_prompt += (
            "\n\n⚠ 1 step remaining in this turn. Wrap up — do NOT "
            "emit additional [SKILL:...] tags."
        )
    budget.consume("llm_call")
    if budget.at_limit():
        sys_prompt += (
            "\n\n## Step Budget Exhausted\n"
            "You've hit the per-turn step budget. Summarize what you "
            "accomplished and any blockers in one short paragraph. "
            "DO NOT emit [SKILL:...] tags or call additional tools."
        )
    if has_attachment:
        sys_prompt += (
            "\n\n## This Turn\n"
            "The user has attached a file or image and its content is already "
            "embedded in their message between [IMAGE ANALYSIS]/[DOCUMENT] markers. "
            "Respond conversationally about the attached content. "
            "DO NOT emit [SKILL:...] tool-calling tags in this response."
        )
    _u_text_lower = (last_user_text or "").lower()
    _content_rewrite_intent = any(
        kw in _u_text_lower for kw in (
            "format my email", "format this email", "format my message",
            "reformat", "rewrite", "reword", "redraft", "polish",
            "proofread", "edit my email", "fix my email", "fix the grammar",
            "make this sound", "translate this", "translate the following",
            "draft a reply", "draft an email", "draft this",
        )
    )
    if _content_rewrite_intent:
        sys_prompt += (
            "\n\n## This Turn\n"
            "The user is asking you to generate or rewrite text directly "
            "(format/edit/draft/translate/polish their email or message). "
            "Respond with the rewritten content as plain prose. "
            "DO NOT emit [SKILL:...] tool-calling tags in this response — "
            "the answer IS the rewritten text, no tools needed."
        )
    if temporary:
        return sys_prompt  # P2.11: no observer summary in a temporary chat
    try:
        from codec_observer import maybe_inject_observation_summary
        _obs_transport = "local" if "localhost" in (config.get("llm_base_url") or "") else "chat"
        _obs_summary, _obs_reason = maybe_inject_observation_summary(
            user_prompt=last_user_text or "",
            transport=_obs_transport,
            skill_name=None,           # post-LLM tag path, no skill resolved yet
            skill_module=None,
        )
        if _obs_summary:
            sys_prompt += f"\n\n{_obs_summary}"
    except Exception as _e:
        log.debug(f"[observer] injection failed (non-fatal): {_e}")
    return sys_prompt


# ── Prompt budget (P-034, docs/CHAT-PROMPT-BUDGET-DESIGN.md) ───────────────────
# Deep Chat resends its whole history, and every attached file up to 80,000
# characters, on every turn, and the local server reads all of it again each
# time. _fit_prompt_budget keeps one turn's prompt under the window of the model in
# use (codec_chat_window, docs/CHAT-CONTEXT-WINDOW-DESIGN.md): the system prompt, this turn's context and
# the latest message stay as they are, an older attachment becomes an excerpt
# chosen by relevance to the latest message, and the oldest turns go first.
# Per turn only: nothing is stored.
CHAT_PROMPT_TOKEN_BUDGET = codec_chat_window.DEFAULT_WINDOW
CHARS_PER_TOKEN = 3.5            # 80,000 characters = about 23k tokens
_TOKENS_PER_MESSAGE = 4
_DIGIT_RE = re.compile(r"[0-9]")
_WIDE_RE = re.compile("[\u2e80-\u9fff\uac00-\ud7af\uff00-\uffef]")
_EXCERPT_WINDOW = 1500           # characters in one scored window of a file
_EXCERPT_STEP = 1200             # windows overlap: a sentence on a boundary is whole in one
_EXCERPT_GAP = "\n[...]\n"
_INTERNAL_CONTEXT_START = "(INTERNAL CONTEXT"   # the message _enrich_messages adds this turn
# The blocks codec_chat.html puts in a user message for an attached file or image.
# A file name may hold "]" ("Invoice [2026].pdf"): the name runs to the first "]" + newline.
_ATTACHMENT_RE = re.compile(
    r"\[DOCUMENT: ([^\n]*?)\]\n(.*?)\n\[END DOCUMENT\]"
    r"|\[IMAGE ANALYSIS of ([^\n]*?)\]\n(.*?)\n\[END IMAGE\]", re.DOTALL)
_EXCERPT_STOP_WORDS = frozenset((
    "the and for are was were with that this these those from what which who whom whose "
    "when where why how does did done has have had into onto about there their they them "
    "then than but not you your yours our ours its can could would should will shall may "
    "might must also just only very more most some any all each tell say says said please "
    "file document attached attach page text").split())
_EXCERPT_NOTE = (
    "(Files attached earlier in this chat. Only the parts of each file that best match the "
    "latest message are repeated here, not the whole file. If the answer is not in these "
    "parts, say it is not in the part of the file you can see and that attaching the file "
    "again lets you read all of it. Do not guess.)")


def estimate_prompt_tokens(messages: list) -> int:
    """The one token estimate of the chat prompt budget (P-034), used for the cap and by its
    tests: 3.5 characters a token, rounded up per message, plus 4 a message. A digit is a
    token of its own and Chinese, Japanese or Korean takes about 1.7 characters a token
    (measured on Qwen4), so a sheet of numbers does not go over the model's limit."""
    total = 0
    for m in messages or []:
        content = m.get("content") if isinstance(m, dict) else ""
        if isinstance(content, list):  # multimodal parts: count their text
            content = " ".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
        text = content if isinstance(content, str) else ""
        digits, wide = len(_DIGIT_RE.findall(text)), 0 if text.isascii() else len(_WIDE_RE.findall(text))
        total += math.ceil((len(text) - digits - wide) / CHARS_PER_TOKEN + digits + wide / 1.7) + _TOKENS_PER_MESSAGE
    return total


def _prompt_token_budget(config: dict, model: str | None = None) -> int:
    """The window for `model` in estimated tokens (codec_chat_window.window), 0 = no cap.
    It may ask the local engine what the model can take, so async callers use a thread."""
    import codec_models
    return codec_chat_window.window(config, model or codec_models.resolve("chat", config or {}))


def _excerpt_terms(text: str) -> list:
    """The words an excerpt is matched on: lower case, 3+ letters or 2+ digits, no stop
    words, and simple -s/-ed/-ing/-e endings removed so "keys" meets "key"."""
    out = []
    for w in re.findall(r"\w+", (text or "").lower()):
        if w in _EXCERPT_STOP_WORDS or len(w) < 2 or (len(w) == 2 and not w.isdigit()):
            continue
        for end in ("ing", "ed", "s"):
            if w.endswith(end) and len(w) - len(end) >= 3 and not w.endswith("ss"):
                w = w[:-len(end)]
                break
        if w.endswith("e") and len(w) > 3:
            w = w[:-1]
        out.append(w)
    return out


def _merged(ranges: list) -> list:
    """Character ranges joined where they touch or overlap, in file order."""
    out: list = []
    for start, end in sorted(ranges):
        if out and start <= out[-1][1]:
            out[-1][1] = max(out[-1][1], end)
        else:
            out.append([start, end])
    return out


def _attachment_excerpt(docs: list, question: str, cap_tokens: int) -> tuple:
    """The excerpt message for older attachments `docs` [(name, text)] (P-034): the windows
    of each file that best match `question` (rarer words weigh more), then the start of each
    file if room is left, written in file order, at most about `cap_tokens`. Returns
    (message text, names of the files with a part in it, names of the files left out)."""
    reserve = sum(len(name) + 100 for name, _ in docs)
    cap_chars = int(cap_tokens * CHARS_PER_TOKEN) - len(_EXCERPT_NOTE) - reserve
    windows = []
    for d, (_, text) in enumerate(docs):
        start = 0
        while True:
            end = min(len(text), start + _EXCERPT_WINDOW)
            windows.append((d, start, end))
            if end >= len(text):
                break
            start += _EXCERPT_STEP
    terms = set(_excerpt_terms(question))
    scores = [0.0] * len(windows)
    if terms and cap_chars > 0:
        counts = [collections.Counter(_excerpt_terms(docs[d][1][s:e])) for d, s, e in windows]
        for t in terms:
            df = sum(1 for c in counts if c[t])
            if df:
                idf = math.log(1 + len(windows) / df)
                for i, c in enumerate(counts):
                    if c[t]:
                        scores[i] += idf * (1 + math.log(c[t]))
    best = sorted((i for i in range(len(windows)) if scores[i] > 0), key=lambda i: (-scores[i], i))
    heads = [i for i, (_, s, _) in enumerate(windows) if s == 0]
    chosen: dict = {d: [] for d in range(len(docs))}
    used = 0
    for i in best + heads:
        d, s, e = windows[i]
        before = sum(b - a for a, b in _merged(chosen[d]))
        grown = sum(b - a for a, b in _merged(chosen[d] + [(s, e)])) - before
        if grown and used + grown + len(_EXCERPT_GAP) <= cap_chars:
            chosen[d].append((s, e))
            used += grown + len(_EXCERPT_GAP)
    parts = [_EXCERPT_NOTE] if cap_chars > 0 else []
    shown_names: list = []
    left_out: list = []
    for d, (name, text) in enumerate(docs):
        ranges = _merged(chosen[d])
        if not ranges:
            left_out.append(name)
            parts.append(f"[{name}: attached earlier, not sent this turn: no room left in the prompt. "
                         "Attach it again to have it read.]")
            continue
        shown_names.append(name)
        body = _EXCERPT_GAP.join(text[a:b] for a, b in ranges)
        if ranges[0][0] > 0:
            body = "[...]\n" + body
        if ranges[-1][1] < len(text):
            body += "\n[...]"
        shown = sum(b - a for a, b in ranges)
        parts.append(f"[DOCUMENT EXCERPT: {name} ({shown:,} of {len(text):,} characters)]\n"
                     f"{body}\n[END DOCUMENT EXCERPT]")
    return "\n\n".join(parts), shown_names, left_out


def _window_and_fit(config: dict, model: str) -> tuple:
    """(window, fit) for one turn on `model`: _fit_prompt_budget with the most this model can
    take, so a big new file never pushes a prompt over it. Blocking (codec_models.context_limit)."""
    import codec_models
    limit = codec_models.context_limit(model, config)
    most = limit - min(codec_thinking.CEILING, limit // 4) if limit else 0
    return _prompt_token_budget(config, model), functools.partial(_fit_prompt_budget, most=most)


def _fit_prompt_budget(messages: list, budget: int, most: int = 0):
    """P-034: one turn's prompt under `budget` tokens by estimate_prompt_tokens. Returns
    (messages to send, what was done) or (messages, None) when nothing changed.

    Kept as they are: the system message, this turn's (INTERNAL CONTEXT ...) message and
    the latest user message. The latest message's own attachment blocks are not counted,
    so the turn that brings a file may go over once, by that file, but not over `most` (what
    the model can take, 0 = not known). An attachment in an
    older message is cut out of it and comes back as one excerpt message just before the
    latest message, chosen by relevance to it, at most a third of the budget. Older turns
    (a user message and what follows it) come back newest first while they fit, so the
    oldest go first and no gap is skipped. The input list and its dicts are not changed."""
    if budget <= 0 or not messages:
        return messages, None
    last = next((i for i in range(len(messages) - 1, -1, -1) if messages[i].get("role") == "user"), None)
    if last is None:
        return messages, None
    latest = messages[last].get("content")
    latest = latest if isinstance(latest, str) else ""
    allowance = sum(math.ceil(len(m.group(2) if m.group(1) is not None else m.group(4)) / CHARS_PER_TOKEN)
                    for m in _ATTACHMENT_RE.finditer(latest))
    limit = budget + allowance
    if most:
        limit = max(budget, min(limit, most))
    if estimate_prompt_tokens(messages) <= limit:
        return messages, None

    head = [messages[0]] if last > 0 and messages[0].get("role") == "system" else []
    # A handover and the P-038 notes on the earlier part of the chat stay with the system message.
    for is_kept in (codec_chat_compact.is_handover_message, codec_chat_summary.is_notes_message):
        if len(head) < last and is_kept(messages[len(head)]):
            head = messages[:len(head) + 1]
    ctx_at = last
    before = messages[last - 1] if last - 1 >= len(head) else None
    if (before and before.get("role") == "user" and isinstance(before.get("content"), str)
            and before["content"].startswith(_INTERNAL_CONTEXT_START)):
        ctx_at = last - 1
    pinned, tail = messages[ctx_at:last], messages[last:]

    docs: list = []
    seen: set = set()

    def _cut(m):
        is_doc = m.group(1) is not None
        name = (m.group(1) if is_doc else m.group(3)).strip() or "attachment"
        body = m.group(2) if is_doc else m.group(4)
        if (name, body) not in seen:
            seen.add((name, body))
            docs.append((name, body))
        return (f"[File attached earlier: {name}. Its text is not repeated here; the parts that "
                "match the latest message are just before it.]")

    history = []
    for m in messages[len(head):ctx_at]:
        content = m.get("content")
        if isinstance(content, str) and "[END " in content:
            cut = _ATTACHMENT_RE.sub(_cut, content)
            if cut != content:
                m = {**m, "content": cut}
        history.append(m)

    kept = head + pinned + tail
    excerpt, shown, left_out = [], [], []
    if docs:
        room = limit - estimate_prompt_tokens(kept) - _TOKENS_PER_MESSAGE - 2
        question = _ATTACHMENT_RE.sub(" ", latest)
        text, shown, left_out = _attachment_excerpt(docs, question, min(budget // 3, room))
        excerpt = [{"role": "user", "content": text}]

    groups: list = []
    for m in history:
        if m.get("role") == "user" or not groups:
            groups.append([])
        groups[-1].append(m)
    used = estimate_prompt_tokens(kept + excerpt)
    keep_from = len(groups)
    while keep_from > 0:
        cost = estimate_prompt_tokens(groups[keep_from - 1])
        if used + cost > limit:
            break
        used += cost
        keep_from -= 1
    out = head + [m for g in groups[keep_from:] for m in g] + pinned + excerpt + tail
    tokens = estimate_prompt_tokens(out)
    return out, {"budget": budget, "tokens": tokens, "dropped": sum(len(g) for g in groups[:keep_from]),
                 "excerpts": shown, "not_sent": left_out, "over": tokens > budget}




import re as _re_esc

_ESCALATE_HINT_RE = _re_esc.compile(
    r"\b(build|create|research|plan|organi[sz]e|automate|migrate|design|"
    r"set\s?up|write me|make me|prepare|launch|develop)\b", _re_esc.IGNORECASE)


def _maybe_escalate_suggestion(user_text: str, session_id: str):
    """Step 10 auto-escalation, finally wired (2026-07). Runs AFTER the reply
    so it never adds latency to the answer itself. The regex prefilter keeps
    the Qwen classifier call off casual messages — only task-shaped text
    (>= 60 chars + an action verb) pays for classification. Returns the
    suggestion dict for the UI chip, or None."""
    try:
        # 2026-07 fix: the floor was 60, which silently dropped legitimate complex
        # asks like "plan and build me a 5-page competitor report with charts"
        # (56 chars) — the offer never fired, the prompt just degenerated in chat.
        # 24 still filters trivial single-verb messages; the action-verb regex +
        # the Qwen classifier are the real gate.
        if len(user_text or "") < 24 or not _ESCALATE_HINT_RE.search(user_text):
            return None
        verdict = _should_escalate_to_project(user_text, session_id)
        if not verdict.get("escalate"):
            return None
        log_event("agent_auto_escalated_from_chat", "codec-dashboard",
                  f"Suggested Project promotion ({verdict.get('estimated_checkpoints')} checkpoints)",
                  extra={"session_id": session_id,
                         "estimated_checkpoints": verdict.get("estimated_checkpoints"),
                         "verdict": verdict.get("reason", "")[:200],
                         "silenced": False})
        return {"estimated_checkpoints": verdict.get("estimated_checkpoints"),
                "reason": (verdict.get("reason") or "")[:200]}
    except Exception as e:
        log.debug(f"escalation check failed (non-fatal): {e}")
        return None


def _post_reply_checks(reply: str, actions: list, last_user_text: str, messages: list,
                       session_id: str, stream: bool, notes_job=None, turn=None) -> tuple:
    """The checks every finished chat reply goes through, stream:true and stream:false
    alike (P-099, docs/CHAT-REPLY-PARITY-DESIGN.md): the Project suggestion (Step 10
    Q11), the claim-to-artifact check and the premise check. A new rule for finished
    replies goes here, not in one path.

    `reply` is the text the user sees, `actions` the (skill name, result) pairs of the
    skill tags resolved this turn; only a result that shows the skill acted backs a
    claim (P-097: a declined consent or an empty result backs nothing). Returns (suggestion dict or None, [notes to append, in order]). Never raises: a
    check that fails is logged and skipped. Blocking (the suggestion may ask the local
    model), so an async caller runs it in a worker thread."""
    where = " (stream)" if stream else ""
    suggestion = _maybe_escalate_suggestion(last_user_text, session_id)
    notes: list = []
    # Claim-to-artifact check: CODEC may not claim what it did not do. A reply
    # saying "I've ingested your rules" or "saved to your Desktop" is false unless
    # something in this turn actually did it. The correction is appended rather
    # than editing the model's words: the user sees both the claim and that it
    # didn't happen.
    try:
        import codec_claim_check
        unbacked = codec_claim_check.find_unbacked_claims(
            reply, actions_taken=codec_claim_check.backed_actions(actions),
            user_request=last_user_text)
        if unbacked:
            notes.append(codec_claim_check.correction_note(unbacked))
            extra = {"kinds": [c.kind for c in unbacked], "needs": [c.needs for c in unbacked]}
            if stream:
                extra["transport"] = "stream"
            log_event(
                "unbacked_claim_corrected", source="codec-dashboard",
                message=f"{len(unbacked)} unbacked claim(s) corrected{where}",
                level="warning", outcome="warning", extra=extra,
            )
    except Exception as e:
        log.warning(f"[Chat] claim check skipped{where}: {e}")
    # Premise check: an attribution the USER supplied that a source they pasted
    # contradicts. The other direction from the claim check; scope is
    # deliberately tiny, see codec_premise_check.
    try:
        import codec_premise_check
        flags = codec_premise_check.find_misattributions(
            [m.get("content", "") for m in messages
             if m.get("role") == "user" and isinstance(m.get("content"), str)])
        if flags:
            notes.append(codec_premise_check.premise_note(flags))
            extra = {"credited_to": flags[0].credited_to}
            if stream:
                extra["transport"] = "stream"
            log_event(
                "premise_misattribution_flagged", source="codec-dashboard",
                message="user attribution contradicts a pasted source",
                level="warning", outcome="warning", extra=extra,
            )
    except Exception as e:
        log.warning(f"[Chat] premise check skipped{where}: {e}")
    # How full the chat is, and whether the page should ask for a handover (codec_chat_compact).
    if turn is not None:
        try:
            turn.finish(reply)
        except Exception as e:
            log.warning(f"[Chat] context check skipped{where}: {e}")
    # P-038: notes on a long chat are written after the reply, in the background. Not while a
    # handover is due and nothing was left out yet: it covers the same turns.
    due = bool(turn is not None and turn.frame and turn.frame["due"])
    if notes_job is not None and not (due and not turn.left_out):
        try:
            notes_job.start()
        except Exception as e:
            log.warning(f"[Chat] chat notes not started{where}: {e}")
    return suggestion, notes


@router.post("/api/chat/warm")
async def warm_model():
    """The chat page opened or its message box got focus: load the local model if it
    slept (docs/MODEL-SLEEP-DESIGN.md, part 3). Returns at once; the load runs in a
    daemon thread. Nothing is sent to a cloud model."""
    import codec_models
    return {"status": await asyncio.to_thread(codec_models.warm_local_model)}


def _read_config() -> dict:
    try:
        with open(config_path()) as f:
            config = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        log.warning(f"Config read failed; proceeding without overrides: {e}")
        return {}
    return config if isinstance(config, dict) else {}


def _chat_base_url(config: dict) -> str:
    return config.get("llm_base_url", "http://localhost:8083/v1" if not codec_portable.WINDOWS
                      else "http://localhost:11434/v1")


@router.get("/api/chat/context")
async def chat_context():
    """The window of the model in use, the choices it can take and the compact settings, for
    the model menu, the ring and Settings (codec_chat_window.describe)."""
    import codec_models
    config = _read_config()
    out = await asyncio.to_thread(codec_chat_window.describe, config, codec_models.resolve("chat", config))
    on, percent = codec_chat_compact.settings(config)
    return {**out, "compact": {"enabled": on, "at_percent": percent}}


@router.post("/api/chat/compact")
async def compact_chat(request: Request):
    """Write the handover of a long chat (docs/CHAT-CONTEXT-WINDOW-DESIGN.md). Body: `messages`,
    the chat as the page sends it, ending with the last reply, and `auto` (the page asked by
    itself after a `context` frame said it was due). The model in use writes it; the page
    keeps the returned row. Nothing is stored or deleted here."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    messages = body.get("messages") if isinstance(body, dict) else None
    if not isinstance(messages, list):
        return JSONResponse({"error": "messages is required"}, status_code=400)
    import codec_models
    from codec_config import get_llm_api_key
    config, auto = _read_config(), bool(body.get("auto"))
    if auto and not codec_chat_compact.settings(config)[0]:
        return {"ok": False, "reason": "off"}
    model = codec_models.resolve("chat", config)
    llm = {"base_url": _chat_base_url(config), "model": model, "api_key": get_llm_api_key()}
    started = time.time()
    window, fit = await asyncio.to_thread(_window_and_fit, config, model)
    out = await asyncio.to_thread(codec_chat_compact.write, messages, window, llm, fit=fit,
                                  estimate=estimate_prompt_tokens)
    log_event("chat_compacted", "codec-dashboard", "Chat handover written" if out["ok"] else "Chat handover not written",
              outcome="ok" if out["ok"] else "warning", level="info" if out["ok"] else "warning",
              extra={"auto": auto, "reason": out.get("reason", ""), "messages": len(messages), "window": window,
                     "tokens": out.get("tokens", 0), "seconds": round(time.time() - started, 1)})
    return {**out, "window": window}


@router.post("/api/chat/escalate_silence")
async def escalate_silence(request: Request):
    """Q11: user said "No thanks" to a Project suggestion — silence the
    prompt for the rest of this chat session (in-memory, resets on restart)."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    sid = str(body.get("session_id") or "")
    if sid:
        silence_session_autoescalate(sid)
    return {"ok": True, "silenced": bool(sid)}


@router.post("/api/chat/build_skill")
async def build_skill(request: Request):
    """Confirmed create_skill build (beat 21). The chat handler offers a
    "Build it?" chip for "create a skill …"; the chip's Build button POSTs here.
    Runs the real create_skill review-gate flow, then returns a conversational
    outcome the UI drops into the chat where it happened."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    desc = str(body.get("description") or "").strip()
    if not desc:
        return {"response": "No skill description was provided — tell me what the skill should do."}
    try:
        from codec_dispatch import registry, load_skills
        load_skills()
        result = await asyncio.to_thread(registry.run, "create_skill",
                                         f"create a skill that {desc}", "CODEC Chat")
        return {"response": _skill_outcome_message(result or "")}
    except Exception as e:
        log.warning(f"[Chat] build_skill failed: {e}")
        return {"response": f"Couldn't build the skill: {e}"}


@router.post("/api/pick-folder")
async def pick_folder():
    """Open the native macOS folder chooser and return the selected POSIX path.

    Powers the "+" button in Chat and Vibe: the user allocates a working folder
    to the conversation (like a working directory), which the frontend then sends
    with each message so file operations can be scoped to it. Returns
    {ok:false, cancelled:true} if the user dismisses the dialog."""
    import asyncio
    if codec_portable.WINDOWS:
        import codec_win
        path = await asyncio.to_thread(codec_win.ask_folder)
        return {"ok": True, "path": path.replace("/", "\\")} if path else {"ok": False, "cancelled": True}

    script = (
        'POSIX path of (choose folder with prompt '
        '"Allocate a working folder to this CODEC chat")'
    )
    try:
        proc = await asyncio.create_subprocess_exec(
            "osascript", "-e", script,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, err = await asyncio.wait_for(proc.communicate(), timeout=120)
    except asyncio.TimeoutError:
        return JSONResponse({"ok": False, "error": "folder chooser timed out"}, status_code=504)
    except FileNotFoundError:
        return JSONResponse({"ok": False, "error": "folder chooser unavailable (macOS only)"},
                            status_code=501)
    if proc.returncode != 0:
        # User cancelled → osascript exits non-zero with "User canceled".
        msg = (err or b"").decode(errors="replace")
        if "cancel" in msg.lower():
            return {"ok": False, "cancelled": True}
        return JSONResponse({"ok": False, "error": msg.strip()[:200] or "no folder chosen"},
                            status_code=400)
    path = (out or b"").decode(errors="replace").strip().rstrip("/")
    if not path:
        return {"ok": False, "cancelled": True}
    return {"ok": True, "path": path}


@router.post("/api/chat")
async def chat_completion(request: Request):
    """Direct LLM chat with full context window + tool calling"""
    from codec_metrics import metrics
    metrics.inc("codec_chat_requests_total")
    body = await request.json()
    _session_id = request.query_params.get("s") or ""
    messages = body.get("messages", [])
    _page_messages = [dict(m) for m in messages if isinstance(m, dict)]   # as sent, before anything is added
    if not messages:
        return JSONResponse({"error": "No messages"}, status_code=400)

    # Phase 1 Step 3 §3 — per-turn step budget. One counter for the
    # entire request; consumed by skill_hijack, llm_call, and each
    # post-LLM [SKILL:] tag resolution. Budget enforcement is non-
    # blocking (each path still runs) but audit-event-emitting +
    # warn-at-N-1 prompt suffix injection. See _StepBudget docstring.
    _budget = _StepBudget(
        route="chat",
        correlation_id=secrets.token_hex(6),
    )

    # Bind before the use_tools gate so the non-stream / system-prompt paths
    # below never hit an UnboundLocalError when a client sends {"tools": false}
    # (re-audit J1: was a silent opaque 500 — _build_chat_system_prompt is
    # called with both names regardless of the tools flag).
    # Resolve the user's message UNCONDITIONALLY. It used to be populated only
    # inside the use_tools gate, so with tools disabled it stayed empty — and the
    # claim-check, which needs the request to spot an unbacked persistence ask,
    # silently degraded to reply-pattern-only. A safety check must not depend on
    # an unrelated feature flag.
    # P2.11: a temporary chat (see TEMPORARY_NO_MEMORY_SKILLS).
    _temporary = bool(body.get("temporary"))
    # R-01 (docs/WEB-SEARCH-SWITCH-DESIGN.md): the web_search skill runs on this
    # turn only with the "Search the web" switch on (force_search) and no web:false.
    _search_on = bool(body.get("force_search")) and body.get("web", True) is not False
    last_user_text = ""
    for _m in reversed(messages):
        if _m.get("role") == "user" and isinstance(_m.get("content"), str):
            last_user_text = _m["content"]
            break
    has_attachment = False

    # ── Tool Calling: check if last user message matches a skill ──
    use_tools = body.get("tools", True)  # frontend can disable with tools:false
    if use_tools:
        # ── A skill picked with '@' (P2.3): runs that skill, no trigger matching ──
        _explicit = body.get("skill")
        if _explicit and isinstance(_explicit, str) and last_user_text:
            _budget.consume("skill_hijack")
            skill_name, skill_result = await asyncio.to_thread(_try_explicit_skill, _explicit, last_user_text, _temporary, search=_search_on)
            log.info(f"[Chat] Picked skill '{skill_name}' handled ({len(skill_result)} chars)")
            if body.get("stream", False):
                from starlette.responses import StreamingResponse as _PickSR

                async def _pick_stream(_n=skill_name, _r=skill_result):
                    yield f"data: {json.dumps({'skill': _n})}\n\n"
                    yield f"data: {json.dumps({'token': f'**{_n}**: {_r}'})}\n\n"
                    yield "data: [DONE]\n\n"
                return _PickSR(_pick_stream(), media_type="text/event-stream")
            return {"response": f"**{skill_name}**: {skill_result}", "skill": skill_name}

        # ── Slash commands (BEFORE skill check / attachment check) ──
        # Type /help, /skills, /cost, /version, /status, /who, /clear in chat
        # to invoke meta-controls without an LLM round-trip. Slash dispatch
        # runs first so /version still works even if the user has an image
        # attached in the same turn.
        if last_user_text:
            try:
                from codec_slash_commands import parse_slash, dispatch as slash_dispatch
                parsed = parse_slash(last_user_text)
            except Exception as e:
                log.warning(f"slash parser unavailable: {e}")
                parsed = None
            if parsed is not None:
                cmd_name, cmd_args = parsed
                slash_md = await asyncio.to_thread(slash_dispatch, cmd_name, cmd_args)
                log.info(f"[Chat] Slash /{cmd_name} handled ({len(slash_md)} chars)")
                stream_mode = body.get("stream", False)
                if stream_mode:
                    from starlette.responses import StreamingResponse as _SlashSR
                    async def _slash_stream():
                        yield f"data: {json.dumps({'slash': cmd_name})}\n\n"
                        yield f"data: {json.dumps({'token': slash_md})}\n\n"
                        yield "data: [DONE]\n\n"
                    return _SlashSR(_slash_stream(), media_type="text/event-stream")
                return {"response": slash_md, "slash": cmd_name}

        # Skip skill routing when the user attached a file / image — otherwise the
        # IMAGE ANALYSIS / DOCUMENT context text triggers false-positive skill hits
        # (e.g. a screenshot describing "system dashboard" routes to system_info).
        # Bugfix 2026-04-16: image attachments were being hijacked by skill router.
        has_attachment = last_user_text and (
            "[IMAGE ANALYSIS" in last_user_text
            or "[DOCUMENT:" in last_user_text
            or "[END IMAGE]" in last_user_text
            or "[END DOCUMENT]" in last_user_text
        )
        if last_user_text and not has_attachment:
            # Conversational create_skill (beat 21): brief + confirm BEFORE
            # building, instead of firing create_skill silently. The build runs
            # on confirm via POST /api/chat/build_skill.
            _cs = _detect_create_skill_request(last_user_text)
            if _cs:
                _cs_kind, _cs_desc = _cs
                _budget.consume("skill_hijack")
                if _cs_kind == "ask":
                    _cs_brief = ('What should the skill do? For example: '
                                 '"create a skill that checks the bitcoin price".')
                else:
                    _cs_brief = (f"I'll build a skill for: **{_cs_desc}**. I'll generate it, "
                                 f"then stage it in your **Skills** tab for review — nothing "
                                 f"runs until you approve it there. Build it?")
                if body.get("stream", False):
                    from starlette.responses import StreamingResponse as _CsSR
                    async def _cs_stream(_brief=_cs_brief, _kind=_cs_kind, _desc=_cs_desc):
                        yield f"data: {json.dumps({'skill': 'create_skill'})}\n\n"
                        yield f"data: {json.dumps({'token': _brief})}\n\n"
                        if _kind == "build":
                            yield f"data: {json.dumps({'skill_confirm': {'description': _desc}})}\n\n"
                        yield "data: [DONE]\n\n"
                    return _CsSR(_cs_stream(), media_type="text/event-stream")
                out = {"response": _cs_brief}
                if _cs_kind == "build":
                    out["skill_confirm"] = {"description": _cs_desc}
                return out
            # Persona models (config extra_models[].system_prompt*) own the
            # whole turn: the user is talking TO the persona, and a keyword
            # hijack silently replaces its answer with a skill result. Measured
            # cost: "…you go to paradise or hell…" opened Chrome tabs, and
            # "take a look at the attached…" fired web_search into DuckDuckGo
            # rate-limit pages — the user saw no reply at all. Skills remain
            # fully available on the operator persona (the everyday model).
            try:
                import codec_models as _cm_persona
                _has_persona = bool(_cm_persona.model_extras().get("system_prompt"))
            except Exception:
                _has_persona = False
            if _has_persona:
                skill_name, skill_result = None, None
            else:
                skill_name, skill_result = await asyncio.to_thread(_try_skill, last_user_text, _temporary, search=_search_on)
            if skill_result:
                _budget.consume("skill_hijack")   # pre-LLM hijack consumes 1
                log.info(f"[Chat] Skill '{skill_name}' handled: {skill_result[:80]}")
                stream_mode = body.get("stream", False)
                if stream_mode:
                    from starlette.responses import StreamingResponse as _SkillSR
                    # Return skill result as SSE stream (same format as LLM stream)
                    async def _skill_stream():
                        # Send skill indicator
                        yield f"data: {json.dumps({'skill': skill_name})}\n\n"
                        # Send the result as a single token, then LLM follow-up
                        skill_prefix = f"**{skill_name}**: {skill_result}\n\n"
                        yield f"data: {json.dumps({'token': skill_prefix})}\n\n"
                        yield "data: [DONE]\n\n"
                    return _SkillSR(_skill_stream(), media_type="text/event-stream")
                else:
                    return {"response": f"**{skill_name}**: {skill_result}", "skill": skill_name}

    # Check for images — route to vision model (extracted, Fix #8)
    vision_resp = await asyncio.to_thread(_chat_vision_response, body, messages)
    if vision_resp is not None:
        return vision_resp

    # Automatic cloud fallback (opt-in): if the local model server is down,
    # switch before the config below is read and the prompt is built, so the
    # observer privacy gate sees the cloud endpoint.
    try:
        import codec_models as _cm
        await asyncio.to_thread(_cm.ensure_llm_available)
    except Exception as e:
        log.debug(f"[Chat] automatic fallback check failed: {e}")

    try:
        config = {}
        try:
            with open(config_path()) as f: config = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            log.warning(f"Config read failed; proceeding without overrides: {e}")
        base_url = _chat_base_url(config)
        # A registered cloud model (codec_cloud_models) gets its own wording
        # when a reply is interrupted: the local-server advice would be wrong.
        try:
            import codec_cloud_models as _ccm
            _on_cloud = _ccm.active_entry(config) is not None
        except Exception:
            _on_cloud = False
        import codec_models as _cm_role
        model = _cm_role.resolve("chat", config)
        # PR-2B (D-15 partial): keychain-aware live read.
        from codec_config import get_llm_api_key as _kc_get_llm
        api_key = _kc_get_llm()
        kwargs = config.get("llm_kwargs", {})
        # (A-12 PR-3E-chat-stream: the `import requests as rq` + `headers` here are
        # gone — both chat POSTs now go through codec_llm, which builds its own.)
        force_search = body.get("force_search", False)
        _mem_meta: dict = {}  # what memory this turn used, for the reply's "Memory used" (P2.4)
        # D-37: web:false (the Vibe page) means no link fetch and no web search.
        _web = body.get("web", True) is not False
        # P-016: memory recall on the loop thread (shared qchat/vibe connections),
        # the link fetch and web search in a worker thread.
        _memory_parts = _recall_memory(messages, meta=_mem_meta, temporary=_temporary)
        messages = await asyncio.to_thread(
            _enrich_messages, messages, config, force_search=bool(force_search), meta=_mem_meta,
            memory_parts=_memory_parts, temporary=_temporary, web=_web)

        # Build the system prompt (override + step-budget + attachment /
        # content-rewrite / observer suffixes) — extracted to a helper for
        # readability (Fix #8). Consumes the llm_call step budget internally.
        sys_prompt = _build_chat_system_prompt(
            config, _budget, has_attachment, last_user_text, meta=_mem_meta, temporary=_temporary
        )
        _mem_items = _mem_meta.get("memory", [])
        _web_used = _mem_meta.get("web")  # D-37: a search was sent, the reply says so

        # Working folder allocated to this chat via the "+" button. Tell the model
        # so file operations (save/read with relative names) resolve there — the
        # chat's working directory, like Claude Code.
        _workdir = str(body.get("workdir") or "").strip()
        if _workdir:
            sys_prompt += (
                f"\n\nWORKING FOLDER: {_workdir}\n"
                f"When the user asks to save, create, read, or edit a file without an "
                f"absolute path, use this folder — e.g. save to '{_workdir}/<name>'. "
                f"Treat it as the current working directory for this conversation."
            )

        # A persona model (Fréd, M Corpus, Mwen — config extra_models[].system_prompt*)
        # OWNS the turn: it must speak only as itself. The frontend still ships its
        # generic "You are CODEC Deep Chat — a J.A.R.V.I.S.-class AI…" system
        # message; gluing that onto the persona gave the 4B two conflicting
        # identities (it answered in the generic voice and confabulated an
        # attachment it never read). So for a persona, REPLACE the client system
        # message with the persona prompt instead of concatenating.
        _persona_active = False
        try:
            import codec_models as _cmp
            _persona_active = bool(_cmp.model_extras().get("system_prompt"))
        except Exception as _e:
            log.debug("persona check failed: %s", _e)

        # Prepend system message (or replace existing one)
        if messages and messages[0].get("role") == "system":
            messages[0]["content"] = (
                sys_prompt if _persona_active
                else sys_prompt + "\n\n" + messages[0]["content"]
            )
        else:
            messages.insert(0, {"role": "system", "content": sys_prompt})

        # Think mode: append the reasoning scaffold LAST so it wins over the base
        # prompt's "answer directly"/emoji rules. Frontend sends reason_scaffold
        # = Think-toggle state; it parses the resulting <thinking>/### FINAL ANSWER.
        # Skipped for persona models: a small fine-tune renders the format as its
        # own <Final Answer> variant the UI stripper misses, and it fights the
        # persona's voice.
        # A local Qwen4 thinks natively instead (budgeted, no scaffold); its reasoning
        # is sent to the page in the scaffold's shape (docs/QWEN4-RESEARCH-THINK-DESIGN.md).
        # The thinking plan (docs/QWEN4-LIMITS-DESIGN.md): on a local native-thinking
        # model every turn has a budget, use "think" with Think on and "chat" otherwise,
        # so no request thinks without limit. None (another model, a cloud entry,
        # no_think, the kill switch): exactly what was sent before.
        _chat_cfg = config.get("chat", {}) if isinstance(config.get("chat"), dict) else {}
        _think_on = bool(body.get("reason_scaffold") and not _persona_active
                         and messages and messages[0].get("role") == "system")
        # Think off on the page (it sends thinking=false): no thinking, so plain chat
        # stays as fast as before (owner, 11 Dec 2026). A caller that does not say gets
        # the "chat" budget, so nothing thinks without a limit.
        _use = ("think" if _think_on
                else "chat_fast" if body.get("thinking") is False else "chat")
        _plan = codec_thinking.plan(_use, model, config,
                                    on_cloud=_on_cloud,
                                    answer_tokens=int(_chat_cfg.get("max_tokens", 28000)))
        _native_think = None
        if _think_on:
            if _plan is not None:
                _native_think = _plan.thinking_budget or None
            else:
                _native_think = _native_think_budget(model, config, _on_cloud)
            if _native_think is None:
                messages[0]["content"] += _REASON_SCAFFOLD

        # P-034: what goes to the model this turn stays under the window of that model
        # (docs/CHAT-PROMPT-BUDGET-DESIGN.md, docs/CHAT-CONTEXT-WINDOW-DESIGN.md).
        # The checks after the reply still read the untrimmed `messages`.
        # P-038 (docs/CHAT-SUMMARY-DESIGN.md): turns left out come back as notes when
        # there are some, and a notes job may be planned; it starts after the reply.
        # Up to four fits run here, so off the loop thread (P-016).
        _window, _fit = await asyncio.to_thread(_window_and_fit, config, model)
        _llm_messages, _trim, _notes_job = await asyncio.to_thread(
            codec_chat_summary.fit_with_notes,
            messages, _window, config, fit=_fit,
            llm={"base_url": base_url, "model": model, "api_key": api_key}, persona=_persona_active)
        _turn = codec_chat_compact.Turn(_page_messages, _window, config, estimate=estimate_prompt_tokens,
                                        persona=_persona_active)
        _turn.sent, _turn.left_out = _llm_messages, bool(_trim and _trim["dropped"])
        if _trim:
            log.info("[Chat] prompt budget: %d of %d estimated tokens, %d earlier messages left out, "
                     "%d summarised, %d file(s) as an excerpt%s", _trim["tokens"], _trim["budget"],
                     _trim["dropped"], _trim.get("summarised", 0), len(_trim["excerpts"]),
                     " (over: the new file or the kept parts)" if _trim["over"] else "")

        stream_mode = body.get("stream", False)
        # Dashboard chat & Vibe benefit from thinking mode (deeper answers).
        # Frontend can send thinking=false to override for speed.
        thinking = body.get("thinking", True)
        # A reformat/persona model declaring no_think answers directly — force
        # thinking off regardless of the Think toggle (a <think> block would eat
        # the budget and delay the rewrite).
        try:
            import codec_models as _cm_nt
            if _cm_nt.model_extras(model).get("no_think"):
                thinking = False
        except Exception as _e:
            log.debug("no_think lookup failed: %s", _e)
        # Train-of-thought reveal: when the frontend's Thoughts toggle is ON,
        # also stream the model's <think> reasoning as separate SSE `think`
        # events. Off by default → no think frames → identical to before.
        show_thoughts = bool(body.get("show_thoughts", False))

        # A-12 (PR-3E-chat-stream): build the shared codec_llm args ONCE so the
        # stream + non-stream branches can't drift. top_p/frequency_penalty are
        # explicit but kwargs may override them (matches the old payload.update);
        # enable_thinking is the codec_llm param applied last → frontend toggle
        # wins (matches the old chat_template_kwargs assignment after the update).
        if _plan is not None:
            # The plan's sampling profile (the model card's, then the model's own
            # extra_models sampling) replaces top_p 0.9 / frequency_penalty 1.1;
            # codec_llm writes it, the budget and max_tokens over these.
            _extra = {k: v for k, v in kwargs.items() if k != "chat_template_kwargs"}
        else:
            _extra = {"top_p": 0.9, "frequency_penalty": 1.1,
                      **{k: v for k, v in kwargs.items() if k != "chat_template_kwargs"}}
            # Per-model sampling (config extra_models[].sampling) — a small local
            # fine-tune needs repetition_penalty that the everyday model does not.
            try:
                import codec_models as _cm
                _extra.update(_cm.model_extras(model).get("sampling") or {})
            except Exception as _e:
                log.debug("model sampling lookup failed: %s", _e)
        # 2026-07 chat-visibility fix: max_tokens + timeout are operator-tunable
        # via ~/.codec/config.json:chat.{max_tokens, llm_timeout_s}. Note the
        # cap includes <think> tokens when thinking mode is on — deep answers
        # that burn a lot of reasoning eat into the visible-reply budget. With a
        # thinking plan, max_tokens sent is the budget plus chat.max_tokens.
        if _native_think and _plan is None:
            thinking = True
            _extra[codec_thinking.budget_key(model, config)] = _native_think   # a top-level field
        _common = dict(base_url=base_url, model=model, api_key=api_key,
                       max_tokens=int(_chat_cfg.get("max_tokens", 28000)),
                       temperature=0.7, enable_thinking=thinking,
                       extra_kwargs=_extra,
                       timeout=float(_chat_cfg.get("llm_timeout_s", 300)))
        if _plan is not None:
            _common["thinking"] = _plan
            _turn.thinking = _plan.enable_thinking and _plan.budget_key == codec_thinking.SPLASH_BUDGET_KEY

        if stream_mode:
            # SSE streaming — keeps Cloudflare tunnel alive, sends tokens as they arrive
            def _stream_gen():
                # A-6 (PR-3D-c): the <think> + [SKILL:...] token machine lives in
                # codec_chat_stream.SkillTagBuffer; _resolve_skill_tag (below) is
                # injected (it runs the skill: budget + allowlist + dispatch).
                # A-12 (PR-3E-chat-stream): the SSE POST + keepalive are now
                # codec_llm.stream(keepalive=True); this generator just wires the
                # raw tokens through the buffer and frames them.

                # Claim-to-artifact state for this stream: the visible text the
                # user actually sees, and the skills that really ran. Same guard
                # as the non-stream path — without it the check was installed on
                # half the product, and Deep Chat (where the incident happened)
                # is the streaming half.
                _visible: list[str] = []
                _stream_actions: list[tuple] = []   # (skill, result) pairs
                if _mem_items:  # before any token, so the page can show "Memory used" on the reply
                    yield f"data: {json.dumps({'memory': _mem_items})}\n\n"
                if _web_used:  # D-37: "Searched the web" under the reply
                    yield f"data: {json.dumps({'web': _web_used})}\n\n"
                if _trim:  # P-034: "Shortened to fit" under the reply
                    yield f"data: {json.dumps({'trim': _trim})}\n\n"

                def _frame(tok):
                    if tok:
                        _visible.append(tok)
                    return f"data: {json.dumps({'token': tok})}\n\n"

                def _resolve_skill_tag(raw_tag):
                    """Run the skill inline and return its string result.

                    On any failure we DROP the tag (return empty string) instead
                    of leaking the raw [SKILL:...] tag into the UI. The LLM's
                    own follow-up prose usually contains the answer anyway.
                    Bugfix 2026-04-26: previously returned raw_tag on failure,
                    causing "[SKILL:calculator:sum of...]" to appear in chat.

                    Phase 1 Step 3 §3 — each resolved tag consumes one step
                    from the chat-turn budget. If exhausted, the tag is
                    dropped (so the LLM doesn't continue burning steps);
                    step_budget_exhausted audit was already emitted by
                    _budget.consume.
                    """
                    m = SKILL_TAG_RE.search(raw_tag)
                    if not m:
                        return raw_tag  # not a skill tag at all — emit as-is
                    if not _budget.consume("post_llm_skill_tag"):
                        log.info("[Chat] step_budget exhausted — dropping [SKILL:...] tag")
                        return raw_tag.replace(m.group(0), "")
                    s_name, s_query = m.group(1), m.group(2)
                    if s_name not in CHAT_SKILL_ALLOWLIST:
                        log.info(f"[Chat] LLM tried disallowed skill {s_name!r} — dropping tag")
                        return raw_tag.replace(m.group(0), "")
                    try:
                        _, s_result = _try_skill_by_name(s_name, s_query, _temporary, search=_search_on)
                        _stream_actions.append((s_name, s_result))   # backs a claim if it acted
                        if s_result:
                            return raw_tag.replace(m.group(0), f"**{s_result}**")
                        log.info(f"[Chat] Skill {s_name!r} returned None for {s_query[:60]!r} — dropping tag")
                    except Exception as e:
                        log.warning(f"[Chat] Skill {s_name!r} crashed: {e}")
                    # Drop the tag silently — never leak raw [SKILL:...] to UI
                    return raw_tag.replace(m.group(0), "")
                buf = SkillTagBuffer(_resolve_skill_tag)
                # Native Think (Qwen4): the server's reasoning comes back as synthetic
                # <think> (inline_reasoning), the buffer keeps it out of the answer, and
                # it goes to the page as "<thinking>...</thinking>\n### FINAL ANSWER:\n"
                # tokens, the shape parseScaffold already reads. Not part of _visible,
                # so the claim check sees only the answer.
                _nt_state = {"open": False, "closed": False}

                def _native_think_frames(answer_started):
                    parts = []
                    for t in buf.drain_think():
                        if _nt_state["closed"]:
                            continue   # reasoning after the answer started: dropped
                        if not _nt_state["open"]:
                            _nt_state["open"] = True
                            parts.append(_NATIVE_THINK_OPEN)
                        parts.append(t)
                    if answer_started and _nt_state["open"] and not _nt_state["closed"]:
                        _nt_state["closed"] = True
                        parts.append(_NATIVE_THINK_CLOSE)
                    return [f"data: {json.dumps({'token': p})}\n\n" for p in parts if p]
                try:
                    # codec_llm.stream yields raw content deltas (it owns the SSE
                    # POST + data:/[DONE] parsing), the KEEPALIVE sentinel on
                    # empty thinking-chunks (keepalive=True) to hold the tunnel,
                    # and — 2026-07 chat-visibility fix — STREAM_ERROR /
                    # FINISH_LENGTH sentinels so an interrupted or truncated
                    # reply is SAID to the user instead of silently rendering
                    # as an empty / mid-sentence bubble.
                    stream_died = False
                    hit_token_cap = False
                    degenerate = False
                    # Degeneracy circuit-breaker state: raw deltas accumulated
                    # (tail only) and re-checked every ~40 deltas.
                    _acc = ""
                    _since_check = 0
                    # Reply stats: wall time + token counts, surfaced to the UI
                    # so the operator can see how long a local model actually
                    # took. usage arrives in the server's final chunk.
                    _t0 = time.time()
                    _usage = None
                    for item in codec_llm.stream(_llm_messages, **_common,
                                                 keepalive=True,
                                                 error_sentinel=True,
                                                 inline_reasoning=show_thoughts or bool(_native_think),
                                                 usage_sentinel=True):
                        if isinstance(item, codec_llm.StreamUsage):
                            _usage = dict(item)
                            continue
                        if item is codec_llm.KEEPALIVE:
                            yield ": keepalive\n\n"
                            continue
                        if item is codec_llm.STREAM_ERROR:
                            stream_died = True
                            continue
                        if item is codec_llm.FINISH_LENGTH:
                            hit_token_cap = True
                            continue
                        _shown = list(buf.feed(item))
                        if _native_think:
                            yield from _native_think_frames(any(x.strip() for x in _shown))
                        for s in _shown:
                            yield _frame(s)
                        if show_thoughts and not _native_think:
                            for t in buf.drain_think():
                                yield f"data: {json.dumps({'think': t})}\n\n"
                        _acc += item
                        _since_check += 1
                        if _since_check >= 40:
                            _since_check = 0
                            if len(_acc) > 6000:
                                _acc = _acc[-4000:]   # tail is all the check needs
                            if _degenerate_tail(_acc):
                                degenerate = True
                                log.warning("[Chat] degenerate repetition loop detected — cutting stream")
                                break
                    # Stream ended ([DONE] or close): flush, then blank-bubble net.
                    _rest = list(buf.finish())
                    if _native_think:   # close an open reasoning block: what follows is the answer
                        yield from _native_think_frames(True)
                    for s in _rest:
                        yield _frame(s)
                    # Reply stats — elapsed is measured here (not from the usage
                    # chunk) so it reflects what the user actually waited for,
                    # including any model load. tok/s is derived from the
                    # server's completion_tokens when it reported them.
                    _elapsed = round(time.time() - _t0, 1)
                    _stats = {"elapsed_s": _elapsed, "model": model}
                    if _usage:
                        _ct = _usage.get("completion_tokens") or 0
                        _stats.update(
                            prompt_tokens=_usage.get("prompt_tokens"),
                            completion_tokens=_ct,
                            total_tokens=_usage.get("total_tokens"),
                        )
                        # Prefer the server's own generation rate. Falling back
                        # to completion/elapsed would blame prompt-processing
                        # time on the reply (43 tokens after a 2k prompt read as
                        # 2.5 tok/s while the model was actually doing 26).
                        _tm = _usage.get("timings") or {}
                        _gen = _tm.get("predicted_per_second")
                        if _gen:
                            _stats["tok_per_s"] = round(float(_gen), 1)
                            _stats["gen_s"] = round(float(_tm.get("predicted_ms", 0)) / 1000, 1)
                            _stats["prompt_s"] = round(float(_tm.get("prompt_ms", 0)) / 1000, 1)
                        elif _ct and _elapsed > 0:
                            _stats["tok_per_s"] = round(_ct / _elapsed, 1)
                    # UI P3.11: one metadata line per reply (model, local or cloud, speed) for Settings > Usage.
                    import codec_usage
                    codec_usage.record_reply(model, base_url, _stats)
                    _turn.prompt_tokens = _stats.get("prompt_tokens")
                    yield f"data: {json.dumps({'stats': _stats})}\n\n"
                    if show_thoughts and not _native_think:
                        for t in buf.drain_think():
                            yield f"data: {json.dumps({'think': t})}\n\n"
                    if degenerate:
                        yield _frame(_LOOP_NOTE)
                    if hit_token_cap:
                        yield _frame(
                            "\n\n*Warning: reply truncated — the model hit the "
                            "`chat.max_tokens` cap. Raise it in "
                            "`~/.codec/config.json` (chat → max_tokens) for "
                            "longer replies.*"
                        )
                    if stream_died and _on_cloud:
                        yield _frame(
                            "\n\n*Warning: reply interrupted — the cloud model stopped "
                            "answering (it can be slow at times). Retry, or pick a "
                            "local model in the model picker.*"
                        )
                    elif stream_died and codec_portable.WINDOWS:
                        yield _frame(
                            ("\n\n*Warning: reply interrupted — the model stopped answering. "
                             if buf.visible_chars else "*The model did not answer. ")
                            + "Check that Ollama is running, or that the model address and key "
                              "in Settings are right, then try again.*"
                        )
                    elif stream_died:
                        yield _frame(
                            "\n\n*Warning: reply interrupted — the connection to the "
                            "local model dropped mid-answer. Ask me to continue, "
                            "or retry. (If this repeats: `pm2 logs qwen3.6`.)*"
                        )
                    # Blank-bubble net. Distinguish the two empty cases
                    # (2026-07): dropped tool tags vs. the model producing
                    # nothing at all — the old single message blamed a "tool"
                    # even when the LLM was just down/overloaded.
                    if buf.visible_chars == 0 and not stream_died:
                        if buf.tags_resolved:
                            yield _frame(
                                "I tried to use a tool that didn't apply here. "
                                "Could you rephrase, or just ask me to write it directly?"
                            )
                        else:
                            yield _frame(
                                "*The model returned an empty reply — it may be "
                                "busy, restarting, or out of context. Please try "
                                "again in a moment.*"
                            )
                    # P-099: the post-reply checks (Project suggestion, claim
                    # check, premise check), shared with stream:false.
                    _sugg, _notes = _post_reply_checks(
                        "".join(_visible), _stream_actions, last_user_text, messages,
                        _session_id, stream=True, notes_job=_notes_job, turn=_turn)
                    if _sugg:
                        yield f"data: {json.dumps({'escalate_project': _sugg})}\n\n"
                    for _note in _notes:
                        yield f"data: {json.dumps({'token': _note})}\n\n"
                    if _turn.frame:   # how full the chat is, and whether it is time for a handover
                        yield f"data: {json.dumps({'context': _turn.frame})}\n\n"
                    yield "data: [DONE]\n\n"
                except Exception as e:
                    yield f"data: {json.dumps({'error': str(e)})}\n\n"
            from starlette.responses import StreamingResponse as _SR
            return _SR(_stream_gen(), media_type="text/event-stream",
                       headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

        # Non-streaming fallback (A-12 PR-3E-chat-stream): canonical codec_llm.call.
        # raise_on_error=True preserves the original raise-on-failure (was an
        # r.json() KeyError) → outer except → 500. codec_llm strips <think>; the
        # `### FINAL ANSWER:` marker is dashboard-specific so it stays.
        import re
        # Skills that actually executed this turn. A claim of action with an
        # empty set is unbacked — see codec_claim_check.
        _turn_actions: list[tuple] = []   # (skill, result) pairs
        answer = await asyncio.to_thread(codec_llm.call, _llm_messages, **_common, raise_on_error=True)
        import codec_usage
        codec_usage.record_reply(model, base_url)  # UI P3.11: Settings > Usage counts this reply
        answer = re.sub(r'###\s*FINAL ANSWER:\s*', '', answer).strip()
        # P-099: the stream's repetition cut, on the whole reply.
        answer, _looped = _cut_repetition(answer)
        if _looped:
            log.warning("[Chat] degenerate repetition loop detected — cutting reply (non-stream)")
            answer += _LOOP_NOTE

        # ── Post-LLM skill routing ──
        # Every [SKILL:name:query] tag, in order, handled as the stream's
        # _resolve_skill_tag does (docs/CHAT-JSON-TAG-PARITY-DESIGN.md): each tag
        # uses one step of the turn's budget (allowed or not); past the budget, a
        # skill outside CHAT_SKILL_ALLOWLIST, a skill that returns nothing or one
        # that fails: the tag is dropped, never shown raw. A result goes in bold.
        _parts, _last = [], 0
        for skill_tag in SKILL_TAG_RE.finditer(answer):
            _parts.append(answer[_last:skill_tag.start()])
            _last = skill_tag.end()
            s_name, s_query = skill_tag.group(1), skill_tag.group(2)
            if not _budget.consume("post_llm_skill_tag"):
                log.info("[Chat] step_budget exhausted — dropping [SKILL:...] tag (non-stream)")
                continue
            if s_name not in CHAT_SKILL_ALLOWLIST:
                log.info(f"[Chat] LLM tried disallowed skill {s_name!r} (non-stream) — dropping tag")
                continue
            try:
                _, s_result = await asyncio.to_thread(_try_skill_by_name, s_name, s_query, _temporary, search=_search_on)
                _turn_actions.append((s_name, s_result))   # backs a claim if it acted
                if s_result:
                    _parts.append(f"**{s_result}**")
                else:
                    log.info(f"[Chat] Skill {s_name!r} returned None (non-stream) — dropping tag")
            except Exception as e:
                # A-22: surface a failed resolution (log + audit); the tag is dropped.
                log.warning(
                    f"Post-LLM skill tag resolution failed for {s_name!r}: {e}")
                try:
                    log_event(
                        "post_llm_skill_tag_failed", source="codec-dashboard",
                        message=f"Skill tag resolution failed: {s_name}",
                        level="warning", outcome="error",
                        extra={"skill": s_name, "error": str(e)[:200]},
                    )
                except Exception:
                    pass
        if _parts:
            _parts.append(answer[_last:])
            answer = "".join(_parts)

        # P-099: the post-reply checks, shared with the stream path; in a worker
        # thread because the Project suggestion may ask the local model.
        _sugg, _notes = await asyncio.to_thread(
            _post_reply_checks, answer, _turn_actions, last_user_text, messages,
            _session_id, False, notes_job=_notes_job, turn=_turn)
        answer += "".join(_notes)

        out = {"response": answer, "model": model}
        if _mem_items:
            out["memory"] = _mem_items
        if _web_used:
            out["web"] = _web_used
        if _trim:
            out["trim"] = _trim
        if _sugg:
            out["escalate_project"] = _sugg
        if _turn.frame:
            out["context"] = _turn.frame
        return out
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)
