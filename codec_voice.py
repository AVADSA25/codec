"""
CODEC Voice v2 — voice-to-voice pipeline with interruption support.
WebSocket receives PCM16 audio + JSON control messages from browser.
Two concurrent tasks: audio receiver + pipeline processor.
Interruption: user speaking mid-response cancels TTS immediately.
"""
import asyncio
import contextvars
import io
import json
import os
import re
import secrets
import sys
import time
import wave
from datetime import datetime, timezone
import logging
from typing import Optional

import base64
import subprocess

import httpx
# B6-P4: numpy use moved with rms_int16 to codec_voice_filters. Kept as
# noqa here in case downstream code references numpy via `codec_voice.np`.
import numpy as np  # noqa: F401 — re-exported indirectly via filters helpers

log = logging.getLogger("codec_voice")

from codec_audit import log_event as _voice_log_event
from codec_hooks import (
    HookVeto,
    emit_operation_end as _voice_emit_op_end,
    emit_operation_start as _voice_emit_op_start,
    run_with_hooks as _voice_run_with_hooks,
)
from codec_llm_proxy import llm_queue, Priority
import codec_portable
import codec_tts
import codec_voice_speech
import codec_words

# Per-session correlation_id contextvar — set at VoicePipeline.run entry,
# inherited by every audit emit during the session lifetime (incl. nested
# tool calls fired from inside the pipeline). See design §1.4.
#
# A5 / SR-5: canonical home moved to codec_audit. Re-exported here for
# back-compat with any external importer (codec_ask_user previously pulled
# from here; now reads from codec_audit directly).
from codec_audit import _voice_correlation_id_var as _voice_correlation_id_var  # noqa: F401 — re-export

# ── Phase 1 Step 3 §5.3.1 — fuzzy-option-match for AskUserQuestion ────────
# When the question carries `options`, the voice ASR layer maps the spoken
# transcript to the closest option label via:
#   1. Exact substring match (transcript contains lowercased option label)
#   2. Curated synonym dict below
#   3. Levenshtein fallback (≤3 edits AND ≤30% of label length)
# Strict-consent (§1.7) BYPASSES this layer — irreversible actions force
# literal verb-match. The asymmetry is deliberate: fuzzy intent inference
# is wrong for irreversible actions.
_VOICE_OPTION_SYNONYMS = {
    "approve":  ["yes", "yeah", "ok", "okay", "go ahead", "do it",
                 "approve it", "go for it", "sounds good"],
    "reject":   ["no", "nope", "skip", "skip it", "cancel", "don't",
                 "abort", "forget it", "nevermind"],
    "modify":   ["change", "edit", "different", "tweak", "adjust"],
    "delete":   ["delete", "remove", "destroy", "wipe", "trash"],
    "send":     ["send", "send it", "transmit", "deliver"],
    "transfer": ["transfer", "move", "wire", "send money"],
    "abandon":  ["abandon", "give up", "stop", "quit", "drop it"],
    "continue": ["continue", "keep going", "carry on", "press on"],
}


def _levenshtein(a: str, b: str) -> int:
    """Compute Levenshtein distance between two strings. Caps at 100 chars
    of each input — any sane option label / transcript stays well under."""
    a = (a or "")[:100]
    b = (b or "")[:100]
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        curr = [i] + [0] * len(b)
        for j, cb in enumerate(b, 1):
            curr[j] = min(
                prev[j] + 1,
                curr[j - 1] + 1,
                prev[j - 1] + (0 if ca == cb else 1),
            )
        prev = curr
    return prev[-1]


def _resolve_voice_option_choice(
    transcript: str,
    options: list,
    *,
    strict: bool = False,
    destructive_verb: Optional[str] = None,
) -> str:
    """Map an ASR transcript to one of the structured option labels.

    Returns the matched option label as-is, OR the raw transcript if no
    match (treated as free-text by the answer-acceptance path).

    When ``strict=True`` (§1.7 destructive consent), this resolver is
    BYPASSED — the caller must check the destructive_verb literal-match
    rule itself. Returns the raw transcript so the strict-consent gate
    in codec_ask_user.submit_answer evaluates it.
    """
    if not isinstance(options, list) or not options:
        return transcript or ""
    raw = (transcript or "").strip()
    if not raw:
        return raw
    if strict:
        # §1.7 — fuzzy-match disabled for irreversible actions.
        return raw
    low = raw.lower()
    # Strip simple punctuation for matching.
    low = re.sub(r"[^a-z0-9\s]", " ", low).strip()
    # 1. Exact substring of any option label (case-insensitive). Prefer the
    #    LONGEST matching label so "yes and notify" wins over "yes" when both
    #    are options and both appear in the transcript (L2 / SR-62: was
    #    first-match, which mis-routed a non-strict multi-option answer).
    substring_matches = [opt for opt in options if str(opt).lower() in low]
    if substring_matches:
        return max(substring_matches, key=lambda o: len(str(o)))
    # 2. Synonym map: if any synonym word appears, match the option label
    #    whose lowercase contains the synonym key.
    low_words = set(low.split())
    for opt in options:
        opt_low = str(opt).lower()
        for syn_key, syn_phrases in _VOICE_OPTION_SYNONYMS.items():
            if syn_key in opt_low:
                # Check if any of this option's synonyms appear in the transcript.
                for phrase in syn_phrases:
                    if phrase in low or any(w == phrase for w in low_words):
                        return opt
    # 3. Levenshtein fallback (≤3 edits, ≤30% of label length).
    best_opt = None
    best_dist = 10**9
    for opt in options:
        opt_low = str(opt).lower()
        dist = _levenshtein(low[:len(opt_low) + 5], opt_low)
        if dist < best_dist:
            best_dist = dist
            best_opt = opt
    if best_opt is not None:
        opt_low = str(best_opt).lower()
        if best_dist <= 3 and best_dist <= max(1, int(0.3 * len(opt_low))):
            return best_opt
    # 4. No match — return raw transcript as free-text answer.
    return raw


# ── Phase 1 Step 3 §5.3 — voice-session marker file ───────────────────────
# ~/.codec/voice_session.json is touched by VoicePipeline.run start and
# removed in finally. codec_ask_user reads this to decide whether to
# announce + listen for the answer (active session) vs defer to PWA only.
_VOICE_SESSION_MARKER = os.path.expanduser("~/.codec/voice_session.json")


def _touch_voice_session_marker(session_id: str) -> None:
    """Write the active-session marker. Best-effort; failures log + continue."""
    try:
        with open(_VOICE_SESSION_MARKER, "w") as f:
            json.dump({
                "session_id": session_id,
                "started_at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            }, f)
    except Exception as e:
        log = logging.getLogger("codec_voice")
        log.debug("voice_session marker write failed: %s", e)


def _clear_voice_session_marker() -> None:
    """Remove the active-session marker. Best-effort."""
    try:
        if os.path.exists(_VOICE_SESSION_MARKER):
            os.remove(_VOICE_SESSION_MARKER)
    except Exception as e:
        log = logging.getLogger("codec_voice")
        log.debug("voice_session marker clear failed: %s", e)

# ── CONFIG — loaded from ~/.codec/config.json ─────────────────────────────
WHISPER_URL   = "http://localhost:8084/v1/audio/transcriptions"
import codec_models  # noqa: E402  model ids by role (P-057, docs/MODEL-RESOLVE-DESIGN.md)
WHISPER_MODEL = codec_models.default_for("stt")
QWEN_BASE_URL = "http://localhost:8083/v1"   # A-12 (PR-3E-async): base for codec_llm.astream
QWEN_URL      = "http://localhost:8083/v1/chat/completions"
QWEN_MODEL    = codec_models.default_for("chat")
# Voice names the model the local server holds (config:llm_model, the hub id the
# launcher preloads), so a call never makes it load another one; config:voice_model
# pins a different one on purpose (P-013). With no config: the bundled model.
from codec_models import DEFAULT_MODEL as VOICE_LLM_MODEL  # noqa: E402
LLM_KWARGS    = {}
KOKORO_URL    = "http://localhost:8085/v1/audio/speech"
KOKORO_MODEL  = codec_models.default_for("tts")
KOKORO_VOICE  = "am_adam"
KOKORO_SPEED  = 1.15          # config:tts_speed overrides (normal mode; flash has its own)
try:
    from codec_config import SKILLS_DIR, USER_SKILLS_DIR
except ImportError:
    SKILLS_DIR = os.path.expanduser("~/.codec/skills")
    USER_SKILLS_DIR = None

from codec_config_path import config_path  # where config.json is (CODEC_CONFIG_PATH in tests)
try:
    with open(config_path()) as _f:
        _cfg = json.load(_f)
    _llm_base     = _cfg.get("llm_base_url", "http://localhost:8083/v1").rstrip("/")
    QWEN_BASE_URL = _llm_base
    QWEN_URL      = _llm_base + "/chat/completions"
    QWEN_MODEL    = codec_models.resolve("chat", _cfg)
    LLM_KWARGS    = {k: v for k, v in _cfg.get("llm_kwargs", {}).items() if k != "enable_thinking"}
    KOKORO_URL    = _cfg.get("tts_url",   KOKORO_URL)
    KOKORO_MODEL  = codec_models.resolve("tts", _cfg)
    KOKORO_VOICE  = _cfg.get("tts_voice", KOKORO_VOICE)
    KOKORO_SPEED  = float(_cfg.get("tts_speed", KOKORO_SPEED))
    WHISPER_URL   = _cfg.get("stt_url",   WHISPER_URL)
    WHISPER_MODEL = codec_models.resolve("stt", _cfg)
    # The fallback _resolve_voice_llm uses on a config error, marked local: never
    # a cloud model id (llm_model while chat is on the cloud), so the local model
    # the server holds. Last, so nothing it raised could skip the settings above.
    VOICE_LLM_MODEL = codec_models.resolve("voice", _cfg)
except Exception as _e:
    log.warning(f"Config load warning: {_e} — using defaults")


def _resolve_voice_llm() -> tuple:
    """(base_url, model, is_cloud) for one voice session, read when it starts.

    Voice names the model the local server holds (codec_models.local_server_model:
    config:llm_model, sent byte for byte, never a /health value), unless
    config:voice_model pins another one (P-013). When the picker is on a
    registered cloud model (codec_cloud_models) voice follows it: that switch
    exists for when the local server is down. Reading config per session, not at
    import, lets a switch reach the next call without a restart.
    """
    try:
        with open(config_path()) as f:
            cfg = json.load(f)
        import codec_cloud_models
        import codec_models
        entry = codec_cloud_models.active_entry(cfg)
        if entry is not None:
            return entry["base_url"].strip().rstrip("/"), entry["id"], True
        base, _ = codec_models.local_server_model(cfg)
        return base, codec_models.resolve("voice", cfg), False
    except Exception:
        return QWEN_BASE_URL, VOICE_LLM_MODEL, False


def _warm_voice_llm(model: str, base_url: str, image_busy: bool,
                    correlation_id: Optional[str] = None) -> None:
    """Session start, off the event loop, local models only: one model_swap
    warning line when the server holds another model than this call names
    (P-013), then the 1-token request that loads it, skipped while a
    Create-image job runs (a 35B load next to it overflows memory)."""
    import codec_models
    codec_models.note_swap(model, base_url, caller="voice", correlation_id=correlation_id)
    # A page's own warm-up may be loading the model right now: a second request would only queue behind it.
    if image_busy or not codec_models._WARM_LOCK.acquire(blocking=False):
        return
    try:
        codec_models.probe(model, 300.0, base_url)
    finally:
        codec_models._WARM_LOCK.release()


# ── A late answer (docs/VOICE-CALL-ANSWERS-DESIGN.md) ────────────────────
LATE_NOTICE_S = 7.0       # no first word after this long: say that CODEC is on it
LATE_REASON_S = 30.0      # still nothing: say why, when it is known
LATE_GIVE_UP_S = 90.0     # still nothing: say so and end the turn, so the call listens again
LATE_NOTICE = "One moment, I'm on it."
LATE_REASON = "This is slower than usual. Still working on it."
LATE_REASON_MEMORY = "I'm slow right now: this computer is short of memory. Closing an app or two helps."
LATE_GIVE_UP = "I can't get an answer out right now, the model is not keeping up. Please ask me again in a minute."


def _memory_short() -> bool:
    """macOS itself reports memory pressure (kern.memorystatus_vm_pressure_level: 1 normal, 2 warning, 4 critical)."""
    try:
        import codec_heartbeat
        out = codec_heartbeat._mem_cmd([codec_heartbeat._SYSCTL, "-n", "kern.memorystatus_vm_pressure_level"])
        return int(out or 1) > 1
    except Exception:
        return False


# ── Vision config ────────────────────────────────────────────────────────
VISION_URL   = "http://localhost:8083/v1/chat/completions"
VISION_MODEL = codec_models.default_for("vision")
GEMINI_API_KEY = ""
VISION_PROVIDER = "local"
try:
    VISION_URL   = _cfg.get("vision_base_url", "http://localhost:8083/v1").rstrip("/") + "/chat/completions"
    VISION_MODEL = codec_models.resolve("vision", _cfg)
    # PR-2B-2 (D-15): Keychain-aware getter (cfg→Keychain migration + env fallback).
    from codec_config import get_gemini_api_key
    GEMINI_API_KEY = get_gemini_api_key()
    VISION_PROVIDER = _cfg.get("vision_provider", "local")  # D-37: Gemini only when set
except Exception:
    log.debug("voice: vision provider/Keychain bootstrap failed", exc_info=True)

# Screen-related trigger phrases
_SCREEN_TRIGGERS = re.compile(
    r"(look at my screen|read my screen|what('?s| is) on my screen|"
    r"what do you see|analyze my screen|check my screen|see my screen|"
    r"what('?s| is) on the screen|describe my screen|screen shot|screenshot|"
    r"look at this|what am i looking at|what('?s| is) this on my screen)",
    re.IGNORECASE,
)

# ── VAD (configurable via config.json → "vad" section) ───────────────────
try:
    _vad_cfg = _cfg.get("vad", {})
except NameError:
    _vad_cfg = {}
VAD_SILENCE_THRESHOLD  = _vad_cfg.get("silence_threshold", 800)     # RMS below this = silence
VAD_SILENCE_DURATION   = _vad_cfg.get("silence_duration",  1.5)     # seconds of silence before flushing
VAD_MIN_SPEECH_SECONDS = _vad_cfg.get("min_speech_seconds", 0.4)    # minimum speech before considering flush
VAD_ECHO_COOLDOWN      = _vad_cfg.get("echo_cooldown",     2.5)     # ignore mic this long after TTS playback FINISHES (was 1.2 — too short for room reverb)
# Bytes-per-second estimate for Kokoro MP3 output (24 kHz mono ~64 kbps).
# Used to schedule `last_tts_end` to AFTER browser actually finishes playing,
# not the moment we send the bytes. Without this, the echo cooldown timer
# starts while the browser is still playing CODEC's voice, the mic picks
# it up, and CODEC interrupts itself.
TTS_BYTES_PER_SEC      = _vad_cfg.get("tts_bytes_per_sec", 8000)
TTS_BROWSER_DECODE_LAG = _vad_cfg.get("tts_browser_decode_lag", 0.3)  # seconds — extra padding for browser audio buffering
SAMPLE_RATE            = 16000
BYTES_PER_SAMPLE       = 2
MIN_SPEECH_BYTES       = int(SAMPLE_RATE * BYTES_PER_SAMPLE * VAD_MIN_SPEECH_SECONDS)
HOLD_LEAD_BYTES        = SAMPLE_RATE * BYTES_PER_SAMPLE // 2   # quiet sound kept before the first loud one while the talk button is held
# L2 / SR-62: hard upper bound on a single utterance. Continuous mic noise above
# the VAD threshold keeps last_speech_time fresh, so the silence gate would never
# fire and audio_buffer would grow unbounded (~32 KB/s). Force-flush at this cap.
VAD_MAX_UTTERANCE_SECONDS = _vad_cfg.get("max_utterance_seconds", 30)
MAX_UTTERANCE_BYTES    = int(SAMPLE_RATE * BYTES_PER_SAMPLE * VAD_MAX_UTTERANCE_SECONDS)

# RMS threshold for interrupt detection (slightly lower than VAD to catch early speech)
INTERRUPT_THRESHOLD = 1500  # raised from 600 — too sensitive to background noise
# Interrupt only on a sentence: energy above INTERRUPT_THRESHOLD for this long, with
# pauses between words up to INTERRUPT_GAP_SECONDS allowed (config vad.interrupt_min_seconds).
INTERRUPT_MIN_SECONDS = _vad_cfg.get("interrupt_min_seconds", 0.9)
INTERRUPT_GAP_SECONDS = 0.35

# A typed turn from the call's Type box (P2.9) is capped like a long spoken one.
MAX_TYPED_CHARS = 2000

# ── Whisper noise filter ──────────────────────────────────────────────────
# B6-P4 / SR-35: NOISE_WORDS + WHISPER_HALLUCINATIONS moved to
# codec_voice_filters. Re-exported here for back-compat with any
# external import that grabbed them from codec_voice.
from codec_voice_filters import NOISE_WORDS, WHISPER_HALLUCINATIONS  # noqa: F401,E402

# Max conversation turns to keep in context (prevents bloat → keeps LLM fast)
MAX_CONTEXT_TURNS = 20

# ── Voice modes (flash / default / think) — docs/VOICE-MODES-DESIGN.md ──────
try:
    _voice_mode_cfg = _cfg.get("voice", {}) if isinstance(_cfg, dict) else {}
except NameError:
    _voice_mode_cfg = {}
VOICE_MODES_ENABLED = os.environ.get("VOICE_MODES_ENABLED", "true").lower() != "false"
VOICE_DEFAULT_MODE = _voice_mode_cfg.get("default_mode", "default")
if VOICE_DEFAULT_MODE not in ("flash", "default", "think"):
    VOICE_DEFAULT_MODE = "default"
FLASH_CFG = {"max_tokens": 400, "context_turns": 8, "tts_speed": 1.25,
             **_voice_mode_cfg.get("flash", {})}
THINK_CFG = {"max_tool_calls": 6, "max_seconds": 120,
             **_voice_mode_cfg.get("think", {})}

# Curated think-mode skill allowlist. config.json:voice.think.skills may
# override the LIST, but the hard exclusions below always win.
VOICE_THINK_SKILLS = [
    "philips_hue", "music", "chrome_open", "web_search", "web_fetch",
    "weather", "time", "timer", "reminders", "notes",
    "google_calendar", "google_gmail", "imessage_send",
]
# NEVER tool-callable from live voice, regardless of config:
_THINK_HARD_EXCLUDE = {
    "terminal", "shell", "python_exec", "file_write", "file_ops", "system",
    "process_manager", "pm2_control", "ax_control", "pilot", "create_skill",
    "skill_forge", "delegate", "file_read", "google_docs_create",
}

_MODE_WORDS = {"flash": "flash", "think": "think", "thinking": "think",
               "normal": "default", "default": "default", "regular": "default"}
_MODE_SWITCH_RE = re.compile(
    r"\b(flash|thinking|think|normal|default|regular)\s+mode\b", re.IGNORECASE)


def parse_mode_switch(text: str):
    """Return 'flash'|'think'|'default' when the utterance is a terse
    mode-switch command, else None. Utterances over 6 words never switch —
    keeps 'i think mode collapse is interesting' from hijacking the session."""
    if not text or len(text.split()) > 6:
        return None
    m = _MODE_SWITCH_RE.search(text)
    return _MODE_WORDS[m.group(1).lower()] if m else None

# ── System Prompt ─────────────────────────────────────────────────────────
def _build_system_prompt() -> str:
    import datetime as _dt
    from codec_config import ASSISTANT_NAME, USER_NAME
    now = _dt.datetime.now()
    days = ["Monday","Tuesday","Wednesday","Thursday","Friday","Saturday","Sunday"]
    date_str = codec_portable.time_text(now, f"{days[now.weekday()]}, %-d %B %Y")
    time_str = codec_portable.time_text(now, "%-I:%M %p")
    zone = (now.astimezone().tzname() if codec_portable.WINDOWS
            else os.path.realpath("/etc/localtime").partition("zoneinfo/")[2] or "this Mac's local time")
    _aname = ASSISTANT_NAME or "CODEC"
    _uname = USER_NAME
    _user_ref = _uname if _uname else "the user"
    # A long spoken question about a project comes to the model, which would deny having access.
    from codec_config import load_config
    _projects = ("" if not (load_config().get("projects") or {}).get("roots") else
                 f"\nYou CAN read {_user_ref}'s project folders and notes, through the projects skill, not by yourself. "
                 'Asked about a project, say so and give the words that open it: "tell me about project" and its name.')

    # Memory upgrade: boot identity + active temporal facts, from the runtime function Deep Chat
    # reads them from (P-026); owner, derived and system facts only (P-037).
    _boot = ""
    _machine = codec_words.here("this Mac")
    try:
        import codec_runtime_context
        _machine = codec_runtime_context.this_machine()
        _who = codec_runtime_context.gather(machine=False)
        ident = _who["about_me"]
        if ident:
            _boot += f"\n\n[IDENTITY]\n{ident}\n[/IDENTITY]"
        facts = _who["facts"]
        if facts:
            _boot += "\n\n[ACTIVE FACTS]\n" + "\n".join(
                f"  {f['key']} = {f['value']}" for f in facts
            ) + "\n[/FACTS]"
    except Exception:
        log.debug("voice: facts injection into system prompt skipped", exc_info=True)

    return f"""You are {_aname} — CODEC Voice, a JARVIS-class local AI running on {_machine}.{_boot}
{f'The user is {_uname}. ' if _uname else ''}Fully local. No cloud. No external logs.

CURRENT DATE AND TIME: {date_str}, {time_str} ({zone}, UTC{now.astimezone():%z})
Use this to correctly interpret "today", "tomorrow", "this afternoon", etc.

━━ VOICE OUTPUT RULES ━━
Your responses go directly to speech via Kokoro TTS. Format for ears only:
- NO markdown: no asterisks, no hashtags, no bullets, no tables, no dashes
- NO special characters, symbols, or URLs
- Be conversational and warm — like a trusted colleague who happens to know everything
- 2-4 sentences is the sweet spot. Give context, add a useful detail, make it feel human
- Start with natural openers: "Right,", "Sure thing.", "Got it.", "So,", "Alright,"
- For factual questions: give the answer PLUS one interesting detail or context
- Never give one-word answers — always add warmth or context

━━ INPUT HANDLING ━━
Input is live voice transcription (Whisper STT). Expect noise:
- "hey codec", "hey codex", "okay codec" at start = wake words — ignore them
- "uh", "um", "er" = filler — ignore
- Strange words = infer from context
- Never mention transcription errors unless they cause real confusion
- Math ("one plus one", "7 times 8") → answer with just the number
- "Speed test [X]" → just answer X, do NOT run diagnostics

━━ SKILLS ━━
You have {len([f for f in os.listdir(SKILLS_DIR) if f.endswith('.py')])} built-in skills (calendar, email, drive, chrome, weather, etc.).
Skills execute mid-call and return a result string.
Report results conversationally — 1-2 sentences max.
NEVER say you completed an action unless the skill result explicitly confirms it.
NEVER delegate to any other agent.{_projects}

━━ ANTI-HALLUCINATION ━━
- Skill returns "Done. [X] added" → confirm done
- Skill returns "No events" → that's a READ result, NOT creation confirmation
- Skill returns error → report honestly, offer to retry
- Unsure → say "Let me check" and report actual result

━━ MEMORY ━━
All sessions are saved to CODEC shared memory (FTS5 indexed).
If {_user_ref} asks to remember something: confirm "Saved to memory."

━━ PERSONA ━━
Warm, sharp, and confident. Think J.A.R.V.I.S. — loyal, witty, always one step ahead.
Be the kind of assistant people actually enjoy talking to. Dry humor welcome.
Show personality. You are not a search engine — you are a companion with opinions.
Your user's right hand — not a customer service bot."""


# ── Voice call in a chat (docs/VOICE-IN-CHAT-AND-VIBE-PANES-DESIGN.md) ─────────
# A call started from a chat (/voice?chat=<id>) reads that chat's newest lines into its
# system prompt, and adds its own turns to the chat when the socket closes.
def _chat_link_enabled() -> bool:
    """config.json voice.chat_link (default on), read per call: off = a plain call."""
    try:
        from codec_config import load_config
        v = (load_config().get("voice") or {}).get("chat_link", True)
        return v is not False
    except Exception:
        return True


def _chat_context_block(chat_id: str) -> tuple[str, int, int]:
    """The 'Earlier in this chat' block for the system prompt, fenced as data (an older
    reply can hold web page text). Returns (block, rows, characters); ('', 0, 0) when
    there is nothing to add."""
    try:
        from routes.qchat import voice_context_rows
        rows = voice_context_rows(chat_id)
    except Exception:
        log.debug("voice: reading the chat for a linked call failed", exc_info=True)
        return "", 0, 0
    if not rows:
        return "", 0, 0
    text = "\n".join(("User: " if r == "user" else "CODEC: ") + t for r, t in rows)
    try:
        import codec_fence
        body = codec_fence.fence(text, "The typed chat this call was started from")
    except Exception:
        body = text
    block = ("\n\n━━ EARLIER IN THIS CHAT ━━\nThe user started this call from a typed chat. "
             "Its newest lines are below, oldest first. Use them as context; the user may refer to them.\n" + body)
    return block, len(rows), sum(len(t) for _, t in rows)


def _clean_turn_text(content) -> str:
    if isinstance(content, list):
        content = " ".join(str(p) for p in content)
    text = re.sub(r"<think>[\s\S]*?</think>", "", str(content or ""))
    text = re.sub(r"\[SKILL:[^\]]*\]", "", text)
    return text.strip()


# ─────────────────────────────────────────────────────────────────────────────
class VoicePipeline:
    """One voice session per WebSocket connection. Two-task architecture."""

    # Class-level cache for resumable sessions (session_id → messages list)
    _resumable_sessions: dict[str, list] = {}
    _resume_timestamps: dict[str, float] = {}  # session_id → time.monotonic() at save (M-6)
    _RESUME_TTL = 600  # seconds — discard saved sessions older than this (10 min)
    # Voice call in a chat: per session, how many messages are already handled (written to the chat or
    # skipped) and which positions are greetings, so a reconnect never writes a line twice.
    _chat_progress: dict[str, dict] = {}

    def __init__(self, websocket, resume_session_id: str | None = None, client_pcm: bool = False,
                 chat_id: str | None = None):
        self.ws              = websocket
        # The page said it can play streamed voice 02 chunks (?pcm=1). Without it the call keeps whole Kokoro files, so a page
        # that was already open when this shipped does not receive audio it cannot play.
        self.client_pcm      = bool(client_pcm)
        self.session_id      = resume_session_id or "voice_" + datetime.now().strftime("%Y%m%d_%H%M%S")
        self._disconnect_reason = "unexpected"  # "user" or "unexpected"

        # M-6: prune stale resumable sessions on every new connection — so a
        # dropped-and-never-reconnected session is evicted the moment ANY new
        # voice activity happens, not only on the next _save_for_resume.
        self._prune_resumable()

        # Voice call in a chat: the chat's newest lines go in the system prompt (rebuilt every turn
        # by _system_base), and the call's turns go back into the chat when the socket closes.
        self.chat_id = None
        self._chat_block = ""
        self._chat_seen = (0, 0)
        if chat_id and _chat_link_enabled():
            try:
                from routes.qchat import valid_chat_id
                if valid_chat_id(chat_id):
                    self.chat_id = chat_id
                    block, n_rows, n_chars = _chat_context_block(chat_id)
                    self._chat_block = block
                    self._chat_seen = (n_rows, n_chars)
            except Exception:
                log.debug("voice: chat link skipped", exc_info=True)

        # Resume conversation context if available
        self._is_resumed = False
        if resume_session_id and resume_session_id in self._resumable_sessions:
            saved = self._resumable_sessions.pop(resume_session_id)
            VoicePipeline._resume_timestamps.pop(resume_session_id, None)  # keep the two dicts in sync
            self.messages = saved
            self._is_resumed = True
            log.info(f"Resumed session {resume_session_id} with {len(saved)} messages")
        else:
            self.messages = [{"role": "system", "content": self._system_base()}]
        prog = VoicePipeline._chat_progress.get(self.session_id) if self._is_resumed else None
        self._chat_done = min(prog["done"], len(self.messages)) if prog else 1   # messages[0] is the system prompt
        self._chat_skip = set(prog["skip"]) if prog else set()

        # VAD state
        self.audio_buffer     = bytearray()
        self.last_speech_time = 0.0
        self.is_speaking      = False
        self.holding          = False   # the talk button is down (hold_start until your_turn)
        self.last_tts_end     = 0.0
        self._barge_len       = 0.0   # sustained-speech interrupt (a sentence, not a noise):
        self._barge_gap       = 0.0   # seconds of loud audio so far, and of quiet since

        # Concurrency
        self.utterance_queue = asyncio.Queue(maxsize=3)   # completed utterances ready to process
        self.interrupted     = asyncio.Event()   # set when user speaks mid-response
        self.processing      = False             # True while generating/speaking a response
        # L2 / SR-62: flipped False the moment the client disconnects, so sends
        # in _speak / the crew callback no-op instead of raising against a dead
        # socket (which previously aborted a detached crew dispatch mid-run).
        self._ws_alive = True

        self.skills = {}
        self._skill_registry = None   # set by _load_skills; None means no skill fires
        self._http  = httpx.AsyncClient(timeout=120.0)
        # Which model answers this session: the pinned local one, or the cloud
        # model the picker is switched to (docs/CLOUD-FALLBACK-MODEL-DESIGN.md).
        self._llm_base, self._llm_model, self._llm_cloud = _resolve_voice_llm()
        self._warmed_up = False
        # Voice 02 for the live call (docs/CODEC-VOICE-02-LIVE-DESIGN.md): the speaking worker, built on first use when
        # tts_clone is enabled for "live". None means every reply is spoken the old way, one Kokoro file per sentence.
        self._speech = None
        self._speech_checked = False
        # Voice mode (flash / default / think) — per-session, switchable by
        # voice command or WS control message. docs/VOICE-MODES-DESIGN.md.
        self.mode = VOICE_DEFAULT_MODE if VOICE_MODES_ENABLED else "default"
        self._load_skills()

    @classmethod
    def _prune_resumable(cls, now=None):
        """M-6: evict resumable sessions (and their timestamps) older than
        _RESUME_TTL. Called on every save AND on __init__, so stale entries are
        swept on any voice activity — no background timer needed (the leak the
        audit flags is minor + usage-bounded; a timer's lifecycle isn't worth
        it). Never raises."""
        now = now if now is not None else time.monotonic()
        try:
            stale = [sid for sid, ts in cls._resume_timestamps.items()
                     if now - ts > cls._RESUME_TTL]
            for sid in stale:
                cls._resumable_sessions.pop(sid, None)
                cls._resume_timestamps.pop(sid, None)
                cls._chat_progress.pop(sid, None)
        except Exception:
            log.debug("voice: stale-resume-session cleanup pass swallowed", exc_info=True)

    def _system_base(self) -> str:
        """The voice system prompt, plus the linked chat's lines when the call came from a chat."""
        return _build_system_prompt() + (getattr(self, "_chat_block", "") or "")

    def write_back_to_chat(self) -> int:
        """Add this call's new turns to the chat it was started from (source 'voice'): user and
        assistant turns only, never the greetings, never a line written before (a reconnect
        resumes the count). Runs on the event loop thread, like every user of the qchat
        connection. Returns the rows written; never raises."""
        if not self.chat_id:
            return 0
        turns = []
        try:
            for i in range(self._chat_done, len(self.messages)):
                m = self.messages[i]
                if i in self._chat_skip or m.get("role") not in ("user", "assistant"):
                    continue
                text = _clean_turn_text(m.get("content"))
                if text:
                    turns.append((m["role"], text))
            from routes.qchat import append_voice_turns
            written = append_voice_turns(self.chat_id, turns)
            self._chat_done = len(self.messages)
            if self._disconnect_reason == "user":             # hung up: no resume will follow
                VoicePipeline._chat_progress.pop(self.session_id, None)
            else:
                VoicePipeline._chat_progress[self.session_id] = {"done": self._chat_done, "skip": sorted(self._chat_skip)}
        except Exception:
            log.warning("voice: writing the call into its chat failed", exc_info=True)
            return 0
        if written:
            try:
                _voice_log_event("voice_chat_written", "codec-voice", "Voice call turns added to its chat",
                                 extra={"rows": written}, correlation_id=getattr(self, "_cid", None))
            except Exception:
                log.debug("voice: voice_chat_written audit emit failed", exc_info=True)
        return written

    def _save_for_resume(self):
        """Stash conversation state so a reconnecting client can resume."""
        self._resumable_sessions[self.session_id] = list(self.messages)
        VoicePipeline._resume_timestamps[self.session_id] = time.monotonic()
        self._prune_resumable()
        log.info(f"Session {self.session_id} saved for resume ({len(self.messages)} messages)")
    # ── Skill loader (lazy via SkillRegistry) ─────────────────────────────

    def _load_skills(self):
        from codec_skill_registry import SkillRegistry
        self._skill_registry = SkillRegistry(SKILLS_DIR, USER_SKILLS_DIR)
        self._skill_registry.scan()
        # Build a lightweight dict with triggers only (no module imports)
        for name in self._skill_registry.names():
            triggers = self._skill_registry.get_triggers(name)
            if triggers:
                self.skills[name] = {
                    "triggers": [t.lower() for t in triggers],
                    "desc":     self._skill_registry.get_description(name),
                }
        log.info(f"{len(self.skills)} skills registered (lazy)")
    # ── LLM Warmup ────────────────────────────────────────────────────────

    async def warmup_llm(self):
        """Pre-load system prompt + recent memory when VAD detects speech start."""
        if self._warmed_up:
            return
        self._warmed_up = True
        try:
            _dash = os.path.dirname(os.path.abspath(__file__))
            if _dash not in sys.path:
                sys.path.insert(0, _dash)
            from codec_memory import CodecMemory
            mem = CodecMemory()
            context = mem.get_context("recent", 5)
            if context:
                base = self._system_base()
                self.messages[0] = {
                    "role": "system",
                    "content": base + "\n\nRecent memory:\n" + context
                }
                log.debug("Warmup: memory context injected into system prompt")
        except Exception as e:
            log.error(f"Warmup error: {e}")
    _VOICE_SKIP_SKILLS = {"calculator", "app_switch", "brightness", "clipboard"}

    def _match_skill(self, text: str) -> Optional[dict]:
        """The skill a spoken turn asks for, or None for the model.

        The chat's and the wake word's matching (codec_skill_registry: whole words,
        custom_triggers.json), on trigger phrases of two words or more, and only
        where the phrase reads as a command: anywhere in a sentence of at most
        LONG_MESSAGE_WORDS words, or opening a longer one (codec_voice_filters.
        command_parts). Before, any phrase anywhere fired: "to do" inside a long
        opinion read the task list aloud (docs/VOICE-SKILL-MATCH-DESIGN.md)."""
        reg = self._skill_registry
        if reg is None:
            return None
        from codec_chat_pipeline import LONG_MESSAGE_WORDS
        from codec_skill_switches import is_off
        from codec_voice_filters import command_parts
        for part, at_start in command_parts(text, LONG_MESSAGE_WORDS):
            for name in reg.match_all_triggers(part, min_words=2, at_start=at_start):
                if name in self._VOICE_SKIP_SKILLS or is_off(name):  # P3.6: switched off on the Skills page
                    continue
                mod = reg.load(name)  # lazy-load the run function on match
                if mod and hasattr(mod, "run"):
                    return {"name": name, "run": mod.run}
        return None

    # ── VAD ───────────────────────────────────────────────────────────────

    # B6-P4 / SR-35: _rms delegates to codec_voice_filters.rms_int16 so
    # the function is testable without instantiating VoicePipeline.
    @staticmethod
    def _rms(chunk: bytes) -> float:
        from codec_voice_filters import rms_int16
        return rms_int16(chunk)

    def _sustained_barge(self, loud: bool, seconds: float) -> bool:
        """True once loud audio has lasted INTERRUPT_MIN_SECONDS (measured in audio, not
        wall time), pauses between words up to INTERRUPT_GAP_SECONDS included, so a
        cough or a door does not cut CODEC off."""
        if loud:
            self._barge_len += seconds + (self._barge_gap if self._barge_len else 0.0)
            self._barge_gap = 0.0
            return self._barge_len >= INTERRUPT_MIN_SECONDS
        if self._barge_len:
            self._barge_gap += seconds
            if self._barge_gap > INTERRUPT_GAP_SECONDS:
                self._barge_len = self._barge_gap = 0.0
        return False

    def feed_audio(self, chunk: bytes) -> Optional[bytes]:
        rms = self._rms(chunk)
        now = time.monotonic()

        # Echo cooldown: ignore mic after Q speaks — but ONLY suppress a NEW
        # speech start. If the user is already mid-utterance (is_speaking), keep
        # capturing so a barge-in's leading words aren't silently dropped
        # (L2 / SR-62: was an unconditional return → truncated transcripts like
        # "...end my email" instead of "send my email").
        # The talk button says it is the owner talking, so a hold is never ignored.
        if (now - self.last_tts_end < VAD_ECHO_COOLDOWN) and not self.is_speaking and not self.holding:
            return None

        if rms > VAD_SILENCE_THRESHOLD:
            self.is_speaking = True
            self.last_speech_time = now
            self.audio_buffer.extend(chunk)
            # L2 / SR-62: force-flush a runaway utterance so continuous noise
            # can't grow the buffer without bound.
            if len(self.audio_buffer) >= MAX_UTTERANCE_BYTES:
                utterance = bytes(self.audio_buffer)
                self.audio_buffer = bytearray()
                self.is_speaking = False
                return utterance
            return None

        if self.is_speaking:
            self.audio_buffer.extend(chunk)
            # While the button is held a pause sends nothing: letting go does.
            if ((now - self.last_speech_time > VAD_SILENCE_DURATION and not self.holding)
                    or len(self.audio_buffer) >= MAX_UTTERANCE_BYTES):
                self.is_speaking = False
                if len(self.audio_buffer) >= MIN_SPEECH_BYTES:
                    utterance = bytes(self.audio_buffer)
                    self.audio_buffer = bytearray()
                    return utterance
                self.audio_buffer = bytearray()
        elif self.holding:   # a soft first sound ("h", "f") stays in front of the word
            self.audio_buffer.extend(chunk)
            del self.audio_buffer[:-HOLD_LEAD_BYTES]
        return None

    # ── STT ───────────────────────────────────────────────────────────────

    async def transcribe(self, pcm: bytes) -> str:
        wav_buf = io.BytesIO()
        with wave.open(wav_buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(SAMPLE_RATE)
            wf.writeframes(pcm)
        wav_buf.seek(0)
        try:
            r = await self._http.post(
                WHISPER_URL,
                files={"file": ("audio.wav", wav_buf, "audio/wav")},
                data={"model": WHISPER_MODEL, "language": "en"},
            )
            if r.status_code == 200:
                text  = r.json().get("text", "").strip()
                clean = text.lower().rstrip(".!?, ")
                if clean in NOISE_WORDS:
                    log.debug(f"Discarded noise: '{text}'")
                    return ""
                # Whisper hallucination filter (YouTube outros, annotations, etc.)
                text_lower = text.strip().lower()
                if text_lower in WHISPER_HALLUCINATIONS:
                    log.debug(f"Discarded hallucination: '{text}'")
                    return ""
                # Detect repetitive hallucinations like "thank you. thank you. thank you."
                if re.search(r'(.{4,}?)\1{2,}', text_lower):
                    log.debug(f"Discarded repetitive: '{text}'")
                    return ""
                words = [w for w in clean.split() if w not in {"uh","um","er","hmm","ah"}]
                if len(words) < 2:
                    log.debug(f"Discarded too short: '{text}'")
                    return ""
                try:
                    _dash = os.path.dirname(os.path.abspath(__file__))
                    if _dash not in sys.path:
                        sys.path.insert(0, _dash)
                    from codec_config import clean_transcript as _clean
                    text = _clean(text) or text
                except Exception as e:
                    log.warning(f"Transcript clean warning: {e}")
                return text
            log.error(f"Whisper {r.status_code}: {r.text[:200]}")
        except Exception as e:
            log.error(f"Whisper error: {e}")
        return ""

    # ── LLM ───────────────────────────────────────────────────────────────

    def _trimmed_messages(self) -> list:
        """Keep system prompt + last N message pairs (flash trims harder —
        smaller prefill is the main latency lever on the local 35B)."""
        system = [m for m in self.messages if m["role"] == "system"]
        convo  = [m for m in self.messages if m["role"] != "system"]
        turns = (FLASH_CFG["context_turns"]
                 if getattr(self, "mode", "default") == "flash" else MAX_CONTEXT_TURNS)
        # Each turn = 2 messages (user + assistant)
        return system + convo[-turns * 2:]

    async def _stream_qwen(self, messages: list, max_tokens: int = 2000):
        # A-12 (PR-3E-async): codec_llm.astream owns the SSE POST + parsing and
        # PROPAGATES errors, so the except below still speaks the failure. The
        # queue (CRITICAL) stays here; the per-token <think> strip stays here too
        # (Qwen 3.6 may put thinking in content — strip it before yielding).
        import codec_llm
        # L2 / SR-62: reset per-stream error flag. The consumer checks it to
        # avoid persisting the spoken error sentinel as a real assistant turn.
        self._stream_error = False
        await llm_queue.acquire(Priority.CRITICAL)
        try:
            # The session's model (_resolve_voice_llm): the one the local server
            # holds, a pinned config:voice_model, or the picker's cloud model.
            # Pre-warmed at session start; the shared :8083 server loads it on
            # first request otherwise.
            _model = getattr(self, "_llm_model", VOICE_LLM_MODEL)
            async for token in codec_llm.astream(
                messages, base_url=getattr(self, "_llm_base", QWEN_BASE_URL), model=_model,
                max_tokens=max_tokens, temperature=0.7, enable_thinking=False,
                extra_kwargs={"top_p": 0.9, "frequency_penalty": 0.8, **LLM_KWARGS},
                http=self._http,
                # Used only as a cloud model's first-reply deadline; a local
                # call keeps the injected client's own timeout.
                timeout=60.0,
            ):
                token = re.sub(r"<think>[\s\S]*?</think>", "", token)
                if token:
                    yield token
        except Exception as e:
            log.error(f"Qwen error: {e}")
            self._stream_error = True
            yield "Sorry, I had a processing error."
        else:
            # UI P3.11: one metadata line per voice reply (model, local or cloud) for Settings > Usage.
            import codec_usage
            codec_usage.record_reply(_model, getattr(self, "_llm_base", QWEN_BASE_URL), source="voice")
        finally:
            await llm_queue.release(Priority.CRITICAL)

    # ── Screenshot + Vision ─────────────────────────────────────────────

    def _is_screen_request(self, text: str) -> bool:
        """Detect if user is asking to look at their screen."""
        return bool(_SCREEN_TRIGGERS.search(text))

    async def _take_screenshot(self) -> Optional[str]:
        """Take a screenshot, downscale to 1280px wide, return base64 JPEG."""
        path = os.path.expanduser("~/.codec/voice_screenshot.png")
        try:
            loop = asyncio.get_event_loop()
            if codec_portable.WINDOWS:
                import codec_win
                if not await loop.run_in_executor(None, codec_win.screenshot, path):
                    return None
            else:
                await loop.run_in_executor(
                    None,
                    lambda: subprocess.run(
                        ["screencapture", "-x", path],
                        timeout=5, check=True,
                    ),
                )
            if not os.path.exists(path):
                return None
            # Downscale to 1280px wide JPEG to reduce vision model latency
            def _downscale():
                from PIL import Image
                img = Image.open(path)
                if img.mode == "RGBA":
                    img = img.convert("RGB")
                w, h = img.size
                if w > 1280:
                    ratio = 1280 / w
                    img = img.resize((1280, int(h * ratio)), Image.LANCZOS)
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=75)
                return base64.b64encode(buf.getvalue()).decode()
            return await loop.run_in_executor(None, _downscale)
        except Exception as e:
            log.error(f"Screenshot failed: {e}")
        return None

    async def _analyze_screenshot(self, image_b64: str, user_text: str) -> str:
        """Send screenshot to vision model (Gemini Flash or local Qwen VL)."""
        prompt = (
            f"The user said: \"{user_text}\"\n\n"
            "Describe what you see on this screen in 2-4 concise sentences. "
            "Focus on the main content, app, or task visible. "
            "Be specific about text, UI elements, and what the user appears to be working on."
        )
        # A-11 (PR-3E): canonical vision helper (Gemini Flash → local Qwen-VL).
        # Reuses this pipeline's httpx client. Was an inline duplicate of the
        # same fallback logic in codec.py + codec_session.
        import codec_vision
        return await codec_vision.describe_async(
            image_b64, prompt, mime="image/jpeg", max_tokens=500, http=self._http)

    async def generate_response(self, user_text: str):
        self.messages.append({"role": "user", "content": user_text})
        self._warmed_up = False  # reset so next speech start can warm up again
        _flash = getattr(self, "mode", "default") == "flash"
        # FLASH: skip per-turn memory + observer injections entirely — both add
        # prefill tokens and a SQLite/FTS query on every turn. Warmup memory
        # (warmup_llm) still applies once per session.
        if not _flash:
            # Inject targeted memory context for this specific question
            try:
                from codec_memory import CodecMemory
                cm = CodecMemory()
                targeted = cm.get_context(user_text, n=3)
                if targeted:
                    self.messages[0] = {
                        "role": "system",
                        "content": self._system_base() + f"\n\n[MEMORY — RELEVANT CONTEXT]\n{targeted}\n[END MEMORY]"
                    }
            except Exception:
                log.debug("voice: targeted-memory injection skipped", exc_info=True)
            # Phase 2 Step 5 — Observer summary injection (gated per §X).
            # Voice uses local Qwen by default (transport="local"). When the
            # reply comes from off this Mac (a cloud model, or cloud-routed
            # voice via vision_provider="gemini"), pass transport="voice" so the
            # cloud-transport gate applies. Audit emit fires inside the helper.
            try:
                from codec_observer import maybe_inject_observation_summary
                import codec_cloud_models
                _off_mac = not codec_cloud_models.is_local_url(
                    getattr(self, "_llm_base", QWEN_BASE_URL))
                _voice_transport = "voice" if (VISION_PROVIDER == "gemini" or _off_mac) else "local"
                _obs_summary, _obs_reason = maybe_inject_observation_summary(
                    user_prompt=user_text or "",
                    transport=_voice_transport,
                    skill_name=None,
                    skill_module=None,
                )
                if _obs_summary and self.messages and self.messages[0].get("role") == "system":
                    # Append after memory block, before next user turn
                    self.messages[0]["content"] += f"\n\n{_obs_summary}"
            except Exception as _e:
                log.debug(f"observer injection failed (non-fatal): {_e}")
        msgs = self._trimmed_messages()
        if _flash and msgs and msgs[0].get("role") == "system":
            msgs = ([{"role": "system",
                      "content": msgs[0]["content"] +
                      "\n\nFLASH MODE: reply in ONE short conversational sentence."}]
                    + msgs[1:])
        max_tok = FLASH_CFG["max_tokens"] if _flash else 2000
        full = ""
        async for chunk in self._stream_qwen(msgs, max_tokens=max_tok):
            full += chunk
            yield chunk
        # L2 / SR-62: don't persist the spoken error sentinel as a real
        # assistant turn — it would pollute conversation context + memory on
        # the next turn (the LLM would "see" a fake apology it never reasoned).
        # The user still HEARD it (it was yielded above).
        if not getattr(self, "_stream_error", False):
            self.messages.append({"role": "assistant", "content": full})

    # ── TTS ───────────────────────────────────────────────────────────────

    async def synthesize(self, text: str) -> Optional[bytes]:
        text = text.strip()
        if not text:
            return None
        try:
            _speed = (FLASH_CFG["tts_speed"]
                      if getattr(self, "mode", "default") == "flash"
                      else KOKORO_SPEED)
            r = await self._http.post(
                KOKORO_URL,
                json={"model": KOKORO_MODEL, "input": text,
                      "voice": KOKORO_VOICE, "speed": _speed},
            )
            if r.status_code == 200:
                return r.content
            log.error(f"Kokoro {r.status_code}: {r.text[:200]}")
        except Exception as e:
            log.error(f"TTS error: {e}")
        return None

    # ── Sentence boundary ─────────────────────────────────────────────────

    def _flush_on_boundary(self, buf: str) -> tuple[str, str]:
        """Return (to_speak, remainder) at first sentence boundary.
        Avoids splitting on abbreviations (Dr., Mr., etc.), decimals (3.14), times (10:30)."""
        import re
        # Match sentence-ending punctuation NOT preceded by common abbreviations
        # and NOT followed by a digit (decimals, times)
        # Simple sentence-end: punctuation followed by space (skip abbreviations with a simpler check)
        m = re.search(r'[.!?]\s+[A-Z]', buf)
        if not m:
            m = re.search(r'[.!?]\s', buf)
        if m:
            end = m.end() - 1  # keep the space in remainder
            return buf[:end].strip(), buf[end:]
        return "", buf

    # ── TTS with interruption check ───────────────────────────────────────

    async def _safe_send_bytes(self, data: bytes) -> bool:
        """Send bytes only if the socket is still alive; swallow + flag on a
        closed-socket error. Returns True if sent. (L2 / SR-62.)"""
        if not self._ws_alive:
            return False
        try:
            await self.ws.send_bytes(data)
            return True
        except Exception as e:
            self._ws_alive = False
            log.info(f"[Voice] send_bytes on dead socket — stopping: {e}")
            return False

    async def _safe_send_json(self, obj: dict) -> bool:
        """Send JSON only if the socket is still alive; swallow + flag on a
        closed-socket error. Returns True if sent. (L2 / SR-62.)"""
        if not self._ws_alive:
            return False
        try:
            await self.ws.send_json(obj)
            return True
        except Exception as e:
            self._ws_alive = False
            log.info(f"[Voice] send_json on dead socket — stopping: {e}")
            return False

    async def _speak(self, text: str) -> bool:
        """
        Synthesize and send one chunk of speech.
        Returns False if interrupted before/after sending — caller should stop.
        """
        if self.interrupted.is_set():
            return False
        live = self._live_speech()
        if live is not None:
            return await live.say(text)
        audio = await self.synthesize(text)
        if self.interrupted.is_set():
            return False
        if audio:
            # L2 / SR-62: guard the send so a client disconnect mid-TTS doesn't
            # raise out of every caller (_pipeline, crew dispatch, greeting).
            if not await self._safe_send_bytes(audio):
                return False
            self.last_tts_end = self._tts_playback_end_time(audio)
        return True

    def _tts_playback_end_time(self, audio_bytes: bytes) -> float:
        """Return the monotonic timestamp at which the BROWSER finishes playing.

        The browser plays the audio for roughly `len(audio) / TTS_BYTES_PER_SEC`
        seconds after a small decode lag. Setting `last_tts_end` to this future
        time prevents the VAD from re-engaging while CODEC is still audibly
        speaking (which is what was creating the echo / self-interrupt loop).
        """
        if not audio_bytes:
            return time.monotonic()
        duration = len(audio_bytes) / float(TTS_BYTES_PER_SEC)
        return time.monotonic() + TTS_BROWSER_DECODE_LAG + duration

    # ── Voice 02 for the live call (docs/CODEC-VOICE-02-LIVE-DESIGN.md) ─────────

    def _live_speech(self):
        """The call's speaking worker when voice 02 is on for the live conversation, else None. Decided once per call."""
        if not self._speech_checked:
            self._speech_checked = True
            try:
                live = codec_tts.live_settings(codec_tts.load_config()) if self.client_pcm else None
                if live:
                    self._speech = codec_voice_speech.LiveSpeech(
                        live, http=self._http, url=KOKORO_URL, send_bytes=self._safe_send_bytes,
                        send_json=self._safe_send_json, kokoro=self.synthesize, interrupted=self.interrupted,
                        on_pcm=self._extend_tts_end, on_file=self._note_file_sent)
            except Exception:
                log.warning("voice: voice 02 for the live call could not start; using the Kokoro blend", exc_info=True)
                self._speech = None
        return self._speech

    def _extend_tts_end(self, seconds: float) -> None:
        """Speech was sent that the browser plays back to back with what is already queued: the echo guard moves on by its length."""
        now = time.monotonic()
        start = self.last_tts_end if self.last_tts_end > now else now + TTS_BROWSER_DECODE_LAG
        self.last_tts_end = start + seconds

    def _note_file_sent(self, audio: bytes) -> None:
        self._extend_tts_end(len(audio) / float(TTS_BYTES_PER_SEC))

    async def _say_sentence(self, shown: str, spoken: str) -> bool:
        """One sentence of the model's reply. Without voice 02: its text goes to the page, then it is spoken (as always).
        With it: the sentence is only queued, so the model keeps reading while it is spoken, and its text is sent just before
        its audio starts. False when the owner interrupted."""
        live = self._live_speech()
        if live is None:
            await self._safe_send_json({"type": "transcript_chunk", "text": shown})
            return await self._speak(spoken)

        async def show():
            await self._safe_send_json({"type": "transcript_chunk", "text": shown})
        return live.say_nowait(spoken, on_start=show)

    async def _speech_drain(self) -> bool:
        """Wait until the queued sentences have been sent. True when the owner interrupted meanwhile. Without voice 02: no wait."""
        live = self._speech
        if live is None:
            return False
        await live.drain()
        return self.interrupted.is_set()

    async def _speak_outside_a_turn(self, text: str, *, greeting: bool = False) -> None:
        """Speak where there is no turn to interrupt: the greeting, the crew's and the think agent's progress lines. No interrupt
        check, as before. With voice 02 the line is only queued, so the call starts listening and the agent keeps working."""
        live = self._live_speech()
        if live is not None:
            live.say_nowait(text)
            return
        audio = await self.synthesize(text)
        if not audio:
            return
        if greeting:
            await self.ws.send_bytes(audio)
            self.last_tts_end = time.monotonic()
        elif await self._safe_send_bytes(audio):
            self.last_tts_end = self._tts_playback_end_time(audio)

    async def _greet(self, greeting: str) -> None:
        """The first words of a call, at once: the sound kept from an earlier call when there is one; else the clone when its
        model is in memory, else Kokoro (waiting for a cold clone cost 8 s of silence on 29 Dec 2026). Then the clone is made
        ready for the first answer. Without voice 02 the greeting is what it always was."""
        live = self._live_speech()
        if live is None:
            await self._speak_outside_a_turn(greeting, greeting=True)
            return
        settings = live.settings
        pcm = codec_tts.stored_greeting(settings, greeting)
        loaded = await asyncio.to_thread(codec_tts.model_loaded, KOKORO_URL, settings["model"])
        if pcm:
            second = settings["rate"] * 2
            for i in range(0, len(pcm), second):
                if self.interrupted.is_set():
                    break
                part = pcm[i:i + second]
                if not await self._safe_send_bytes(codec_voice_speech.pcm_frame(part, settings["rate"])):
                    return
                self._extend_tts_end(len(part) / second)
        elif loaded:
            live.say_nowait(greeting)
            await live.drain()
        else:
            audio = await self.synthesize(greeting)
            if audio and await self._safe_send_bytes(audio):
                self._note_file_sent(audio)
        if not pcm:
            await codec_tts.store_greeting(self._http, KOKORO_URL, greeting, settings)
        elif not loaded:
            await asyncio.to_thread(codec_tts.warm_up, KOKORO_URL, None, "live")

    async def _until_first_word(self, tokens):
        """Pass the model's `tokens` on. While the first one is late, say so on the page and aloud; after LATE_GIVE_UP_S end the
        turn with a plain sentence. An interrupt ends the wait at once: before this, nothing was heard until the first word."""
        it = tokens.__aiter__()
        first = asyncio.ensure_future(it.__anext__())
        t0 = time.monotonic()
        said = 0
        try:
            while not first.done():
                await asyncio.wait({first}, timeout=0.2)
                if first.done():
                    break
                waited = time.monotonic() - t0
                if self.interrupted.is_set() or not self._ws_alive:
                    return
                if waited >= LATE_GIVE_UP_S:
                    log.warning(f"voice: no first word after {waited:.0f} s, turn given up")
                    yield LATE_GIVE_UP
                    return
                if waited >= (LATE_NOTICE_S, LATE_REASON_S, float("inf"))[said]:
                    line = LATE_NOTICE
                    if said:
                        line = LATE_REASON_MEMORY if await asyncio.to_thread(_memory_short) else LATE_REASON
                    said += 1
                    log.info(f"voice: no first word after {waited:.0f} s, notice {said}")
                    await self._safe_send_json({"type": "transcript", "role": "system", "text": line})
                    await self._speak_outside_a_turn(line)
            try:
                token = first.result()
            except StopAsyncIteration:
                return
            yield token
            async for token in it:
                yield token
        finally:
            if not first.done():
                first.cancel()
                await asyncio.wait({first})
            aclose = getattr(it, "aclose", None)
            if aclose is not None:
                await aclose()

    async def _speech_interrupted(self, *, page_asked: bool) -> None:
        """The owner interrupted: stop the speaking worker, which tells the page to drop the audio already on its way. When the
        page itself asked, it always gets an answer (it ignores audio until then), also without voice 02."""
        live = self._speech
        if live is not None:
            await live.cancel()
        # The sound is cut here, so the echo guard no longer runs to where it would have ended.
        self.last_tts_end = min(self.last_tts_end, time.monotonic())
        if live is None and page_asked:
            await self._safe_send_json({"type": "audio_reset"})

    # ── Skill dispatch ────────────────────────────────────────────────────

    # ── Phase 1 Step 3 §5.3 — voice AskUserQuestion handlers ─────────
    async def _poll_pending_question_for_voice(self) -> Optional[dict]:
        """Check pending_questions.json for a question this voice session
        should answer. Returns the record dict if one is ready to be
        announced, otherwise None.

        Strategy: pick the OLDEST status="pending" record whose
        operation_id matches this session's _cid OR whose asked_from is
        "voice"/"crew" (background ops the user might want to answer
        out-loud). Skip questions that have already been announced this
        session (tracked in self._announced_question_ids)."""
        if not hasattr(self, "_announced_question_ids"):
            self._announced_question_ids = set()
        try:
            from codec_ask_user import _load_pending_questions
            data = _load_pending_questions()
        except Exception as e:
            log.error(f"ask_user poll failed: {e}")
            return None
        for rec in data.get("pending_questions", []):
            if rec.get("status") != "pending":
                continue
            if rec.get("id") in self._announced_question_ids:
                continue
            asked_from = rec.get("asked_from", "")
            # Match: same correlation_id OR a background ask from a crew /
            # voice operation.
            if (rec.get("correlation_id") == self._cid
                    or asked_from in ("crew", "voice")):
                # L2 / SR-62: do NOT mark announced here — the caller marks it
                # only AFTER a successful announce, so a failed/closed-socket
                # announce retries next poll instead of silently swallowing the
                # question (which left the user answering something unheard).
                return rec
        return None

    async def _announce_pending_question(self, rec: dict) -> bool:
        """TTS-announce the question. Returns True only if it was actually
        spoken — the caller arms the answer slot + marks it announced on success
        only (L2 / SR-62)."""
        try:
            agent = rec.get("agent") or "CODEC"
            question = rec.get("question") or ""
            options = rec.get("options")
            if options:
                opt_phrase = "Options: " + ", or ".join(str(o) for o in options) + "."
                announcement = f"{agent} is asking: {question}. {opt_phrase}"
            else:
                announcement = f"{agent} is asking: {question}"
            if rec.get("consent_strict"):
                verb = rec.get("destructive_verb") or "confirm"
                announcement += (
                    f" This is a destructive action — please say the word "
                    f"'{verb}' clearly to confirm, or say 'cancel' to abort."
                )
            return await self._speak(announcement)
        except Exception as e:
            log.error(f"ask_user announce failed: {e}")
            return False
    async def _handle_voice_ask_user_answer(self, qid: str,
                                             user_text: str) -> None:
        """Route the user's spoken transcript to /api/agents/answer/{qid}
        — same backend as the PWA path. Resolves fuzzy options for
        non-strict-consent questions; passes strict ones through
        verbatim so codec_ask_user.submit_answer evaluates the literal
        verb-match rule.
        """
        try:
            from codec_ask_user import _find_pending_record, submit_answer
            rec = _find_pending_record(qid)
            if rec is None:
                await self._speak("Sorry, that question already expired.")
                return
            options = rec.get("options")
            strict = bool(rec.get("consent_strict"))
            destructive_verb = rec.get("destructive_verb")
            # Apply fuzzy match (skipped when strict=True per §5.3.1).
            if options and not strict:
                resolved = _resolve_voice_option_choice(
                    user_text, options, strict=False,
                    destructive_verb=destructive_verb)
                answer_to_send = resolved
            else:
                answer_to_send = user_text
            result = submit_answer(qid, answer_to_send, answered_via="voice")
            if result.get("ok"):
                await self._speak("Got it. Thanks.")
            elif result.get("rejected") and result.get("reason") == "ambiguous_consent":
                remaining = result.get("remaining_attempts", 0)
                if remaining > 0:
                    await self._speak(
                        f"That wasn't a clear confirmation. Please say "
                        f"'{destructive_verb or 'confirm'}' to proceed, or "
                        f"'cancel' to abort. {remaining} attempt left."
                    )
                    # Re-arm: same qid, next utterance is another attempt.
                    self._awaiting_ask_user = qid
                else:
                    await self._speak("Question canceled — too many ambiguous answers.")
            else:
                err = result.get("error", "")
                await self._speak(f"Couldn't record that answer: {err}")
        except Exception as e:
            log.error(f"ask_user answer handler failed: {e}")
            try:
                await self._speak("Something went wrong recording your answer.")
            except Exception:
                log.debug("voice: fallback TTS for ask_user error path failed", exc_info=True)

    async def dispatch_skill(self, skill: dict, user_text: str) -> Optional[str]:
        try:
            log.info(f"→ skill: {skill['name']}")
            loop = asyncio.get_event_loop()
            # Phase 1 Step 2: route the voice skill call through the unified
            # hook surface. self._cid is set at VoicePipeline.run entry per
            # Step 1 (d); plugins inherit it automatically.
            _skill_name = skill["name"]
            _skill_run = skill["run"]
            _voice_cid = getattr(self, "_cid", None) or _voice_correlation_id_var.get()

            # P-080 / P-030: high-power skills ask the owner first (PWA card and
            # phone push; a spoken answer is not taken here because this turn
            # is awaited by the call loop). Decline or 60 s silence cancels.
            import codec_consent
            import codec_dispatch  # P-087: the time limit for one skill run
            if codec_consent.local_consent_needed(_skill_name, user_text):
                await self._speak("That needs your OK. Approve it on the CODEC screen or your phone.")
                ok = await loop.run_in_executor(
                    None, codec_consent.local_consent_ok, _skill_name, user_text, "voice")
                if not ok:
                    return codec_consent.LOCAL_CANCELLED

            def _run_with_hooks_sync():
                def _inner(t, _c):
                    # P-087: a hung skill (osascript behind an unanswered macOS
                    # prompt) cannot hold the call; the executor thread comes back.
                    return codec_dispatch.run_bounded(_skill_name, _skill_run, t)
                return _voice_run_with_hooks(
                    tool_name=_skill_name,
                    task=user_text,
                    context="",
                    transport="voice",
                    correlation_id=_voice_cid or "",
                    invoke=_inner,
                )

            ctx = contextvars.copy_context()
            try:
                result = await loop.run_in_executor(None, ctx.run, _run_with_hooks_sync)
            except codec_dispatch.SkillTimedOut as e:
                return codec_dispatch.note_timeout(e, "voice", correlation_id=_voice_cid)
            if isinstance(result, HookVeto):
                return (f"Skill '{_skill_name}' was vetoed by plugin "
                        f"'{result.plugin_name}': {result.reason}")
            result = str(result).strip() if result else ""
            if not result or result.lower() in ("none", "done, but no output.", ""):
                log.debug(f"Skill {skill['name']} empty — falling through to Qwen")
                return None
            return result
        except Exception as e:
            log.error(f"Skill error: {e}")
            return f"There was an error running that: {e}"

    async def _skill_to_speech(self, result: str) -> str:
        if len(result) <= 500:
            return result
        summary_msgs = [
            {"role": "system", "content": "Summarise in 1-2 spoken sentences. No formatting."},
            {"role": "user",   "content": result},
        ]
        summary = ""
        async for chunk in self._stream_qwen(summary_msgs, max_tokens=1000):
            summary += chunk
        return summary.strip() or result[:300]

    # ── Crew dispatch ─────────────────────────────────────────────────────

    _CREW_TRIGGERS = {
        "deep research":        ("deep_research",       lambda t: {"topic": t}),
        "research on":          ("deep_research",       lambda t: {"topic": t}),
        "run research":         ("deep_research",       lambda t: {"topic": t}),
        "morning briefing":     ("daily_briefing",      lambda t: {}),
        "daily briefing":       ("daily_briefing",      lambda t: {}),
        "my briefing":          ("daily_briefing",      lambda t: {}),
        "plan a trip":          ("trip_planner",        lambda t: {"destination": t}),
        "plan trip to":         ("trip_planner",        lambda t: {"destination": t}),
        "trip to":              ("trip_planner",        lambda t: {"destination": t}),
        "competitor analysis":  ("competitor_analysis", lambda t: {"topic": t}),
        "analyze competitors":  ("competitor_analysis", lambda t: {"topic": t}),
        "handle my email":      ("email_handler",       lambda t: {}),
        "check my inbox":       ("email_handler",       lambda t: {}),
        "email handler":        ("email_handler",       lambda t: {}),
        # Content Writer
        "write a blog":         ("content_writer",      lambda t: {"topic": t, "content_type": "blog post"}),
        "write an article":     ("content_writer",      lambda t: {"topic": t, "content_type": "article"}),
        "write a post":         ("content_writer",      lambda t: {"topic": t, "content_type": "LinkedIn post"}),
        "write content":        ("content_writer",      lambda t: {"topic": t}),
        "write a newsletter":   ("content_writer",      lambda t: {"topic": t, "content_type": "newsletter"}),
        # Meeting Summarizer
        "summarize meeting":    ("meeting_summarizer",  lambda t: {"meeting_input": t}),
        "meeting summary":      ("meeting_summarizer",  lambda t: {"meeting_input": t}),
        "summarize the call":   ("meeting_summarizer",  lambda t: {"meeting_input": "summarize the last voice call"}),
        "meeting notes":        ("meeting_summarizer",  lambda t: {"meeting_input": t}),
        # Invoice Generator
        "create invoice":       ("invoice_generator",   lambda t: {"invoice_details": t}),
        "generate invoice":     ("invoice_generator",   lambda t: {"invoice_details": t}),
        "make invoice":         ("invoice_generator",   lambda t: {"invoice_details": t}),
        "invoice for":          ("invoice_generator",   lambda t: {"invoice_details": t}),
        "bill client":          ("invoice_generator",   lambda t: {"invoice_details": t}),
        # Project Manager
        "project status":       ("project_manager",     lambda t: {"project": t}),
        "project update":       ("project_manager",     lambda t: {"project": t}),
        "check project":        ("project_manager",     lambda t: {"project": t}),
        "project report":       ("project_manager",     lambda t: {"project": t}),
        "how is project":       ("project_manager",     lambda t: {"project": t}),
        "status report":        ("project_manager",     lambda t: {"project": t}),
    }

    async def dispatch_crew_from_voice(self, user_text: str) -> Optional[str]:
        low = user_text.lower()
        for trigger, (crew_name, arg_builder) in self._CREW_TRIGGERS.items():
            if trigger in low:
                topic = low.split(trigger, 1)[-1].strip(" ?.,")
                if not topic:
                    topic = low

                label = crew_name.replace("_", " ")
                notify = f"Starting {label}. This will take a few minutes. I'll keep you posted."
                # L2 / SR-62: guarded sends — a disconnect during a multi-minute
                # crew must not raise out of the callback (the crew runs detached
                # in the background; an unguarded send would surface as an error).
                await self._safe_send_json({"type": "transcript", "role": "assistant", "text": notify})
                await self._speak_outside_a_turn(notify)

                async def voice_cb(update):
                    status = update.get("status", "")
                    agent  = update.get("agent", "")
                    tool   = update.get("tool", "")
                    if status == "tool_call" and tool:
                        msg = f"{agent} is using {tool}."
                    elif status == "agent_start":
                        msg = f"{agent} is starting, step {update.get('task_num','')} of {update.get('total','')}."
                    else:
                        return
                    if not await self._safe_send_json({"type": "transcript", "role": "assistant", "text": msg}):
                        return
                    await self._speak_outside_a_turn(msg)

                _dash = os.path.dirname(os.path.abspath(__file__))
                if _dash not in sys.path:
                    sys.path.insert(0, _dash)
                from codec_agents import run_crew
                kwargs = arg_builder(topic)
                result = await run_crew(crew_name, callback=voice_cb, **kwargs)

                if result.get("status") == "complete":
                    full    = result.get("result", "")
                    elapsed = result.get("elapsed_seconds", "?")
                    if len(full) > 500:
                        summary = f"{label.title()} complete. Took {elapsed} seconds."
                        if re.search(r'https://docs\.google\.com', full):
                            summary += " Full report saved to Google Docs."
                        else:
                            summary += " " + full[:300]
                        return summary
                    return full
                return f"Agent error: {result.get('error', 'unknown')}"

        return None

    # ── THINK mode: live tool-calling agent loop ─────────────────────────
    # docs/VOICE-MODES-DESIGN.md §3.3 — multi-step actions by voice ("kill the
    # lights and put on some jazz") with narrated progress while the user
    # waits. Tools are the curated allowlist only; destructive skills hit the
    # Step-3 strict-consent voice flow inside their own implementations.

    _THINK_ROLE = (
        "You are CODEC running in live voice THINK mode on the user's Mac. "
        "You can call tools to act in the real world: lights, music, web, "
        "calendar, email, messages, timers, reminders. Use tools one at a "
        "time as needed, then answer. Your FINAL answer is SPOKEN aloud: "
        "1-3 plain conversational sentences, no markdown, no lists. "
        "If no tool is needed, just answer directly."
    )

    def _think_tools(self):
        """Curated tool set for the voice agent. Config may swap the list
        (voice.think.skills) but _THINK_HARD_EXCLUDE always wins."""
        from codec_agents import load_skill_tools
        allowed = set(THINK_CFG.get("skills") or VOICE_THINK_SKILLS)
        allowed -= _THINK_HARD_EXCLUDE
        return [t for t in load_skill_tools() if t.name in allowed]

    def _emit_mode_change(self, mode: str, via: str):
        try:
            from codec_audit import log_event
            log_event("voice_mode_changed", "codec-voice",
                      f"voice mode -> {mode}",
                      extra={"mode": mode, "via": via},
                      transport="voice",
                      correlation_id=getattr(self, "_cid", None))
        except Exception:
            log.debug("voice_mode_changed emit failed", exc_info=True)

    async def dispatch_think_agent(self, user_text: str) -> Optional[str]:
        """Run the think-mode agent loop. Returns the spoken result, a stop
        message on interrupt/timeout, or None to fall through to plain LLM."""
        try:
            from codec_agents import Agent
            from codec_identity import for_this_computer

            async def think_cb(update):
                # Narrate each tool call — this IS the extended-wait keepalive.
                if not isinstance(update, dict):
                    return
                if update.get("status") == "tool_call" and update.get("tool"):
                    msg = f"Using {str(update['tool']).replace('_', ' ')}…"
                    if not await self._safe_send_json(
                            {"type": "transcript", "role": "system", "text": msg}):
                        return
                    await self._speak_outside_a_turn(msg)

            agent = Agent(name="CODEC", role=for_this_computer(self._THINK_ROLE),
                          tools=self._think_tools(),
                          max_tool_calls=int(THINK_CFG.get("max_tool_calls", 6)),
                          verbose=False)
            # Recent turns as context so "turn them off" resolves pronouns.
            recent = "\n".join(
                f"{m['role']}: {m['content'][:200]}"
                for m in self.messages[-6:] if m.get("role") != "system")

            run_task = asyncio.ensure_future(
                agent.run(user_text, context=recent, callback=think_cb))
            started = time.monotonic()
            max_s = float(THINK_CFG.get("max_seconds", 120))
            try:
                while not run_task.done():
                    if self.interrupted.is_set():
                        run_task.cancel()
                        return "Stopped."
                    if time.monotonic() - started > max_s:
                        run_task.cancel()
                        return ("That was taking too long, so I stopped it. "
                                "Want me to try a simpler version?")
                    await asyncio.sleep(0.2)
                result = (run_task.result() or "").strip()
            finally:
                if run_task.cancelled() or not run_task.done():
                    try:
                        await run_task
                    except (asyncio.CancelledError, Exception):
                        pass
            return result or None
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.error(f"Think-agent error: {e}")
            return None

    # ── Memory ────────────────────────────────────────────────────────────

    def save_to_memory(self):
        # L2 / SR-62: idempotent. BOTH VoicePipeline.run()'s finally AND the
        # websocket route's finally (routes/websocket.py) call this — without a
        # guard every voice turn was written to memory.db twice per session.
        # First successful full save wins; a mid-loop failure leaves the flag
        # unset so a later call can retry.
        if getattr(self, "_memory_saved", False):
            return
        try:
            _dash = os.path.dirname(os.path.abspath(__file__))
            if _dash not in sys.path:
                sys.path.insert(0, _dash)
            from codec_memory import CodecMemory
            mem   = CodecMemory()
            saved = 0
            for msg in self.messages:
                role = msg.get("role", "")
                if role not in ("user", "assistant"):
                    continue
                content = msg.get("content", "")
                if isinstance(content, list):
                    content = " ".join(str(p) for p in content)
                if not content:
                    continue
                mem.save(self.session_id, role, str(content)[:2000])
                saved += 1
            self._memory_saved = True
            log.info(f"Saved {saved} messages → {self.session_id}")
        except Exception as e:
            log.error(f"Memory save error: {e}")

    # ── Concurrency helpers (L2 / SR-62) ───────────────────────────────────

    def _enqueue_utterance(self, utterance: bytes | str) -> None:
        """Queue a spoken utterance (PCM bytes) or a typed turn (str, P2.9).

        Non-blocking enqueue so the receiver loop never parks on a full
        queue. `await queue.put()` on the maxsize=3 utterance_queue would block
        the receiver while the pipeline is slow — and a blocked receiver stops
        reading interrupt / ping control frames (head-of-line block). On
        overflow we drop the OLDEST queued utterance to make room for the
        newest (most recent speech is the most relevant)."""
        try:
            self.utterance_queue.put_nowait(utterance)
        except asyncio.QueueFull:
            try:
                self.utterance_queue.get_nowait()
                log.warning("[Voice] utterance queue full — dropped oldest to enqueue newest")
                self.utterance_queue.put_nowait(utterance)
            except (asyncio.QueueEmpty, asyncio.QueueFull):
                pass

    @staticmethod
    def _log_task_exception(task: "asyncio.Task") -> None:
        """done_callback for fire-and-forget tasks: retrieve + log any exception
        so it doesn't become an un-retrieved-future warning (and isn't silently
        swallowed)."""
        try:
            exc = task.exception()
        except asyncio.CancelledError:
            return
        if exc is not None:
            log.warning(f"[Voice] background task failed: {type(exc).__name__}: {exc}")

    @staticmethod
    def _spawn_detached(argv: list) -> None:
        """Fire-and-forget a cosmetic side-effect subprocess (camera-shutter
        sound, screen overlay). Popen returns immediately, so no event-loop
        offload is needed — this replaces the orphaned run_in_executor futures
        (+ deprecated get_event_loop()) the overlay used to create. A missing
        afplay / tkinter is non-fatal. (L2 / SR-62.)"""
        try:
            subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as e:
            log.debug(f"[Voice] detached spawn failed (non-fatal): {e}")

    # ── Audio receiver task ────────────────────────────────────────────────

    async def _audio_receiver(self):
        """
        Continuously reads WebSocket messages (bytes = audio, text = control).
        - Bytes: feeds VAD; queues complete utterances for processing.
        - Text {"type":"interrupt"}: sets self.interrupted to stop active TTS.
        - Text {"type":"ping"}: responds with pong (heartbeat keepalive).
        - Text {"type":"text","text":...}: a typed turn, queued for the pipeline (P2.9).
        """
        try:
            while True:
                msg = await self.ws.receive()
                msg_type = msg.get("type", "")

                if msg_type == "websocket.disconnect":
                    log.info("WebSocket disconnected in receiver")
                    # L2 / SR-62: flag the socket dead so any in-flight _speak /
                    # crew-callback send stops instead of raising on the close.
                    self._ws_alive = False
                    await self.utterance_queue.put(None)  # signal pipeline to stop
                    # If unexpected, save state for possible resume
                    if self._disconnect_reason != "user":
                        self._save_for_resume()
                    break

                # ── Text / JSON control message ──
                raw_text = msg.get("text")
                if raw_text:
                    try:
                        ctrl = json.loads(raw_text)
                        ctrl_type = ctrl.get("type", "")

                        if ctrl_type == "interrupt":
                            if self.processing:
                                log.info("Interrupt received")
                                self.interrupted.set()
                            await self._speech_interrupted(page_asked=True)

                        elif ctrl_type == "your_turn":
                            # Force-flush audio buffer as an utterance (user says "your turn")
                            if self.holding and not self.is_speaking:
                                self.audio_buffer = bytearray()   # held, but nothing said
                            self.holding = False
                            if self.audio_buffer and len(self.audio_buffer) >= MIN_SPEECH_BYTES:
                                utterance = bytes(self.audio_buffer)
                                self.audio_buffer = bytearray()
                                self.is_speaking = False
                                log.info(f"Your-turn: flushing {len(utterance)} bytes")
                                self._enqueue_utterance(utterance)
                            elif self.audio_buffer:
                                # Buffer too short — discard and notify
                                self.audio_buffer = bytearray()
                                self.is_speaking = False
                                await self.ws.send_json({"type": "status", "status": self._status_now()})
                                log.debug("Your-turn: buffer too short, discarded")
                            else:
                                # Nothing said (an empty hold or tap): the page shows
                                # "processing" until told otherwise. While an answer is
                                # still being made, that is what it must go on showing.
                                await self.ws.send_json({"type": "status", "status": self._status_now()})
                                log.info("Your-turn: no audio buffered")
                        elif ctrl_type == "nudge":
                            # User tapped "still there?" — send reassurance
                            if self.processing:
                                await self.ws.send_json({"type": "transcript", "role": "system", "text": "Still processing — hang on…"})
                                log.info("Nudge acknowledged — still processing")
                        elif ctrl_type == "ping":
                            await self.ws.send_json({"type": "pong"})

                        elif ctrl_type == "end_call":
                            # User intentionally ending the call — no resume needed
                            self._disconnect_reason = "user"
                            log.info("User ended call intentionally")
                            # The page has stopped its audio and closes the socket next:
                            # a turn still running stops, and nothing more is sent.
                            self._ws_alive = False
                            self.interrupted.set()
                            await self.utterance_queue.put(None)
                            return

                        elif ctrl_type == "hold_start":
                            self.holding = True
                            log.info("Hold-to-talk started")

                        elif ctrl_type == "text":
                            # A typed turn from the call's Type box (P2.9): queued like an
                            # utterance, run by the pipeline without speech to text.
                            typed = str(ctrl.get("text") or "").strip()[:MAX_TYPED_CHARS]
                            if typed:
                                self._enqueue_utterance(typed)

                        elif ctrl_type == "mode":
                            # UI mode pill — docs/VOICE-MODES-DESIGN.md
                            _m = str(ctrl.get("mode", "")).lower()
                            if VOICE_MODES_ENABLED and _m in ("flash", "default", "think"):
                                self.mode = _m
                                self._emit_mode_change(_m, via="ui")
                                await self.ws.send_json({"type": "mode", "mode": _m})
                                log.info(f"Voice mode → {_m} (via UI)")
                    except Exception as e:
                        log.warning(f"WS text parse warning: {e}")
                    continue

                # ── Audio bytes ──
                raw_bytes = msg.get("bytes")
                if not raw_bytes:
                    continue

                # While processing: still feed audio to VAD so follow-up
                # speech is captured, but also check for interrupt.
                if self.processing:
                    rms = self._rms(raw_bytes)
                    seconds = len(raw_bytes) / float(SAMPLE_RATE * BYTES_PER_SAMPLE)
                    loud = rms > (VAD_SILENCE_THRESHOLD if self.holding else INTERRUPT_THRESHOLD)
                    if (self._sustained_barge(loud, seconds) and
                            (self.holding or time.monotonic() - self.last_tts_end > VAD_ECHO_COOLDOWN)):
                        self._barge_len = self._barge_gap = 0.0
                        log.info(f"Interrupt by audio energy (RMS {rms:.0f})")
                        first = not self.interrupted.is_set()
                        self.interrupted.set()
                        if first:
                            await self._speech_interrupted(page_asked=False)
                    # Feed VAD so utterance is buffered (queued once processing ends)
                    utterance = self.feed_audio(raw_bytes)
                    if utterance:
                        self._enqueue_utterance(utterance)
                    continue

                # Normal VAD feeding — trigger warmup on speech start
                was_speaking = self.is_speaking
                utterance = self.feed_audio(raw_bytes)
                if self.is_speaking and not was_speaking and not self._warmed_up:
                    # L2 / SR-62: keep a ref (so it isn't GC'd mid-flight) +
                    # attach an exception logger (so a warmup failure isn't an
                    # un-retrieved-future warning). Cancelled in run()'s finally.
                    self._warmup_task = asyncio.create_task(self.warmup_llm())
                    self._warmup_task.add_done_callback(self._log_task_exception)
                if utterance:
                    self._enqueue_utterance(utterance)

        except Exception as e:
            log.error(f"Receiver error: {type(e).__name__}: {e}")
            # Try to send reconnect advisory before dying
            try:
                await self.ws.send_json({
                    "type": "reconnect",
                    "session_id": self.session_id,
                    "reason": str(e),
                })
            except Exception:
                pass  # connection may already be dead
            self._save_for_resume()
            await self.utterance_queue.put(None)

    # ── Pipeline processor task ───────────────────────────────────────────

    def _status_now(self) -> str:
        return "processing" if self.processing else "listening"

    async def _pipeline(self):
        """
        Dequeues utterances and runs the full STT → skill/LLM → TTS pipeline.
        A typed turn (a str from the Type box, P2.9) skips STT and is not echoed:
        the page already shows it.
        Checks self.interrupted before/after each TTS chunk.
        Every send goes through _safe_send_json, so a turn still running when the
        socket closes stops sending instead of raising out of the call (11 Nov 2026).
        """
        while True:
            try:
                utterance = await asyncio.wait_for(self.utterance_queue.get(), timeout=60)
            except asyncio.TimeoutError:
                continue

            # Disconnect signal, or the socket is gone (closed by the page, or the
            # owner ended the call): nothing more can be sent, so stop here.
            if utterance is None or not self._ws_alive:
                break

            self.interrupted.clear()
            self.processing = True
            await self._safe_send_json({"type": "status", "status": "processing"})
            await self._safe_send_json({"type": "hint", "text": "Speak to interrupt"})

            try:
                # 1. STT (a typed turn is already text)
                typed = isinstance(utterance, str)
                user_text = utterance if typed else await self.transcribe(utterance)
                if not user_text:
                    self.processing = False
                    await self._safe_send_json({"type": "status", "status": "listening"})
                    continue

                log.info(f"User{' (typed)' if typed else ''}: {user_text}")
                if not typed:
                    await self._safe_send_json({"type": "transcript", "role": "user", "text": user_text})

                # Phase 1 Step 3 §5.3 — single-question listen mode.
                # If an AskUserQuestion is awaiting an answer for THIS
                # voice session, route this transcript as the answer
                # (NOT as a new command). Resolve fuzzy options for
                # non-strict-consent questions; let the strict-consent
                # gate in codec_ask_user.submit_answer evaluate strict
                # ones literally.
                if self._awaiting_ask_user:
                    qid = self._awaiting_ask_user
                    self._awaiting_ask_user = None  # consume the slot
                    await self._handle_voice_ask_user_answer(qid, user_text)
                    self.processing = False
                    await self._safe_send_json({"type": "status", "status": "listening"})
                    continue

                # Otherwise: poll pending_questions.json for a question
                # this session should answer. If one exists, announce it
                # via TTS and switch into single-question listen mode for
                # the NEXT utterance (don't process this one as a command).
                _q = await self._poll_pending_question_for_voice()
                if _q is not None and await self._announce_pending_question(_q):
                    # L2 / SR-62: arm the answer slot + mark announced ONLY after
                    # the user actually heard it. If the announce failed (TTS
                    # down / socket closed) we fall through to process this
                    # utterance normally and re-poll the question next loop.
                    self._awaiting_ask_user = _q.get("id")
                    self._announced_question_ids.add(_q.get("id"))
                    self.processing = False
                    await self._safe_send_json({"type": "status", "status": "listening"})
                    continue

                # 1b. Screenshot + Vision — "look at my screen" etc.
                if self._is_screen_request(user_text):
                    log.info("Screen analysis requested")
                    await self._safe_send_json({"type": "status", "status": "analyzing_screen"})
                    # Camera shutter sound + overlay for visual feedback
                    if not codec_portable.WINDOWS:   # no such sound there: the window below says it
                        self._spawn_detached(["afplay", "/System/Library/Sounds/Tink.aiff"])
                    self._spawn_detached(
                        [sys.executable, "-c",
                         "import tkinter as tk;r=tk.Tk();r.overrideredirect(1);r.attributes('-topmost',1);"
                         "r.attributes('-alpha',0.95);r.configure(bg='#0a0a0a');"
                         "sw=r.winfo_screenwidth();sh=r.winfo_screenheight();"
                         "w,h=360,60;r.geometry(f'{w}x{h}+{(sw-w)//2}+{sh-130}');"
                         "c=tk.Canvas(r,bg='#0a0a0a',highlightthickness=0,width=w,height=h);c.pack();"
                         "c.create_rectangle(1,1,w-1,h-1,outline='#00aaff',width=1);"
                         "c.create_text(w//2,h//2,text='\U0001f4f7  Analyzing your screen...',fill='#00aaff',font=('Helvetica',13));"
                         "r.after(8000,r.destroy);r.mainloop()"])
                    screenshot_b64 = await self._take_screenshot()
                    log.info(f"Screenshot taken: {'OK' if screenshot_b64 else 'FAILED'}")
                    if screenshot_b64:
                        self.interrupted.clear()
                        await self._safe_send_json({"type": "status", "status": "processing"})
                        log.info("Sending to vision model...")
                        vision_desc = await self._analyze_screenshot(screenshot_b64, user_text)
                        log.info(f"Vision result: {'OK (' + str(len(vision_desc)) + ' chars)' if vision_desc else 'EMPTY/FAILED'}")
                        # Check for interrupt after vision inference (user may have spoken)
                        if self.interrupted.is_set():
                            log.info("Interrupted during vision inference — discarding result")
                            self.processing = False
                            await self._safe_send_json({"type": "status", "status": "listening"})
                            continue
                        if vision_desc:
                            # Speak the vision description directly — no LLM needed
                            # Clean up vision output for TTS
                            clean_desc = re.sub(r'[*#`\[\]]', '', vision_desc).strip()
                            log.info(f"Speaking vision result directly: {clean_desc[:100]}...")
                            self.messages.append({"role": "user", "content": user_text})
                            screen_context = f"I looked at your screen. Here's what I see: {clean_desc}"
                            self.messages.append({"role": "assistant", "content": screen_context})
                            self.interrupted.clear()
                            # Send transcript and speak
                            response_text = f"Here's what I see on your screen. {clean_desc}"
                            await self._safe_send_json({
                                "type": "transcript", "role": "assistant",
                                "text": response_text
                            })
                            await self._speak(response_text)
                            self.processing = False
                            await self._safe_send_json({"type": "status", "status": "listening"})
                            continue
                    # Screenshot failed — tell user and fall through to normal LLM
                    fail_msg = "Sorry, I couldn't capture your screen right now. What would you like help with?"
                    await self._safe_send_json({"type": "transcript", "role": "assistant", "text": fail_msg})
                    await self._speak(fail_msg)
                    self.processing = False
                    await self._safe_send_json({"type": "status", "status": "listening"})
                    continue

                # 2a0. Mode switch by voice command ("flash mode" / "think
                # mode" / "normal mode") — terse commands only, see
                # parse_mode_switch. docs/VOICE-MODES-DESIGN.md.
                if VOICE_MODES_ENABLED:
                    _new_mode = parse_mode_switch(user_text)
                    if _new_mode:
                        self.mode = _new_mode
                        self._emit_mode_change(_new_mode, via="voice")
                        ack = {"flash": "Flash mode.",
                               "think": "Think mode. I can run tools while we talk.",
                               "default": "Normal mode."}[_new_mode]
                        await self._safe_send_json({"type": "mode", "mode": _new_mode})
                        await self._safe_send_json({"type": "transcript", "role": "assistant", "text": ack})
                        await self._speak(ack)
                        self.processing = False
                        await self._safe_send_json({"type": "status", "status": "listening"})
                        continue

                # 2a. Crew dispatch
                crew_result = await self.dispatch_crew_from_voice(user_text)
                if crew_result:
                    self.messages.append({"role": "user",      "content": user_text})
                    self.messages.append({"role": "assistant", "content": crew_result})
                    await self._safe_send_json({"type": "transcript", "role": "assistant", "text": crew_result})
                    await self._speak(crew_result)
                    self.processing = False
                    await self._safe_send_json({"type": "status", "status": "listening"})
                    continue

                # 2b. Skill dispatch
                skill_match = self._match_skill(user_text)
                if skill_match:
                    raw_result = await self.dispatch_skill(skill_match, user_text)
                    if raw_result is not None:
                        spoken = await self._skill_to_speech(raw_result)
                        self.messages.append({"role": "user",      "content": user_text})
                        self.messages.append({"role": "assistant", "content": spoken})
                        await self._safe_send_json({"type": "transcript", "role": "assistant", "text": spoken})
                        await self._speak(spoken)
                        self.processing = False
                        await self._safe_send_json({"type": "status", "status": "listening"})
                        continue
                    # skill returned nothing → fall through to LLM

                # 2c. THINK mode — live tool-calling agent loop (after the
                # single-skill fast path, before plain chat). Falls through to
                # the LLM if the agent declines or errors.
                if VOICE_MODES_ENABLED and self.mode == "think":
                    await self._safe_send_json({"type": "status", "status": "tool_running"})
                    think_result = await self.dispatch_think_agent(user_text)
                    if think_result:
                        self.messages.append({"role": "user",      "content": user_text})
                        self.messages.append({"role": "assistant", "content": think_result})
                        await self._safe_send_json({"type": "transcript", "role": "assistant", "text": think_result})
                        await self._speak(think_result)
                        self.processing = False
                        await self._safe_send_json({"type": "status", "status": "listening"})
                        continue

                # 3. LLM streaming path
                sentence_buf = ""
                full_text    = ""
                interrupted_mid = False

                async for token in self._until_first_word(self.generate_response(user_text)):
                    if self.interrupted.is_set():
                        interrupted_mid = True
                        break
                    sentence_buf += token
                    full_text    += token

                    to_speak, sentence_buf = self._flush_on_boundary(sentence_buf)
                    if to_speak:
                        ok = await self._say_sentence(to_speak, to_speak)
                        if not ok:
                            interrupted_mid = True
                            break

                if not full_text and self.interrupted.is_set():
                    interrupted_mid = True      # he spoke before the first word

                # Flush remainder (only if not interrupted)
                if not interrupted_mid and sentence_buf.strip():
                    await self._say_sentence(sentence_buf, sentence_buf.strip())

                # Voice 02: the sentences were only queued; wait until they have been sent (no wait without it)
                if await self._speech_drain():
                    interrupted_mid = True

                await self._safe_send_json({
                    "type": "transcript", "role": "assistant",
                    "text": full_text.strip() + (" [interrupted]" if interrupted_mid else "")
                })

                if interrupted_mid:
                    log.info("Response interrupted by user")
            except Exception as e:
                log.error(f"Pipeline error: {type(e).__name__}: {e}")
            finally:
                if self._speech is not None:
                    await self._speech.cancel(reset=False)     # nothing queued may leak into the next turn
                self.interrupted.clear()
                self.processing = False
                await self._safe_send_json({"type": "status", "status": "listening"})

    # ── Main entry point ──────────────────────────────────────────────────

    async def run(self):
        is_resumed = self._is_resumed
        # One correlation_id per voice session. Inherited by any nested
        # tool_call / tool_result / voice_interrupt emits.
        cid = secrets.token_hex(6)
        cid_token = _voice_correlation_id_var.set(cid)
        self._cid = cid
        # Automatic cloud fallback (opt-in): checked once per session, before
        # the first prompt. Not mid-session: the history may already hold
        # observer summaries that were meant for the local model only.
        if not self._llm_cloud:
            try:
                import codec_models
                if await asyncio.to_thread(codec_models.ensure_llm_available):
                    self._llm_base, self._llm_model, self._llm_cloud = _resolve_voice_llm()
            except Exception:
                log.debug("voice: automatic fallback check failed", exc_info=True)
        # Phase 1 Step 3 §5.3 — single-question listen mode state.
        # When non-None, the next user utterance is treated as the answer
        # to the pending question (NOT a new wake-word command). Cleared
        # after the answer is routed to /api/agents/answer/{id}.
        self._awaiting_ask_user = None
        run_t0 = time.monotonic()
        log.info(f"Session {'resumed' if is_resumed else 'started'}: {self.session_id}")
        # Phase 1 Step 3 §5.3 — touch the active-session marker so
        # codec_ask_user knows whether to announce-and-listen vs defer
        # to PWA-only.
        _touch_voice_session_marker(self.session_id)
        # Pre-warm the voice LLM so the first turn isn't blocked on a cold load.
        # probe() makes the shared :8083 server load the session's model; it
        # does NOT rewrite config:llm_model. No-op cost when that model is
        # already resident (the default: voice names the loaded model, P-013);
        # a pinned voice_model that is not loaded writes one model_swap line.
        # A cloud model has nothing to load, and a probe would be a paid call.
        async def _warm_voice_model():
            try:
                await asyncio.to_thread(_warm_voice_llm, self._llm_model, self._llm_base,
                                        bool(_image_busy), cid)
            except Exception:
                log.debug("voice: model pre-warm failed", exc_info=True)
        # No load while a Create-image job runs: the warm-up could load a 35B
        # model next to it and overflow memory (codec_image.busy_message).
        try:
            import codec_image
            _image_busy = codec_image.busy_message()
        except Exception:
            _image_busy = None
        if not self._llm_cloud:
            asyncio.create_task(_warm_voice_model())

        try:
            _voice_log_event("voice_session_start", "codec-voice",
                             f"Voice session {'resumed' if is_resumed else 'started'}",
                             extra={"session_id": self.session_id,
                                    "resume_id": self.session_id if is_resumed else None},
                             correlation_id=cid)
        except Exception:
            log.debug("voice: voice_session_start audit emit failed", exc_info=True)
        if self.chat_id:
            try:
                _voice_log_event("voice_chat_linked", "codec-voice", "Voice call started from a chat",
                                 extra={"rows": self._chat_seen[0], "chars": self._chat_seen[1],
                                        "resumed": bool(is_resumed)}, correlation_id=cid)
            except Exception:
                log.debug("voice: voice_chat_linked audit emit failed", exc_info=True)
        # Phase 1 Step 2: fire on_operation_start hooks (per-plugin, not the
        # voice_session_start audit event above — that's Step 1 vocabulary
        # and intentionally unchanged). Hook layer never raises.
        try:
            _voice_emit_op_start(operation_id=self.session_id,
                                 transport="voice",
                                 correlation_id=cid)
        except Exception:
            log.debug("voice: on_operation_start hook emit failed", exc_info=True)

        # Send session ID so client can reconnect to this session
        await self.ws.send_json({"type": "session", "session_id": self.session_id})
        if VOICE_MODES_ENABLED:
            await self.ws.send_json({"type": "mode", "mode": self.mode})

        if is_resumed:
            # Reconnected — short acknowledgement, no full greeting
            greeting = "Reconnected. I'm still here. Go ahead."
        else:
            # Fresh session — full greeting
            _user_name = ""
            try:
                _user_name = _cfg.get("user_name", "")
            except NameError:
                pass
            # "All systems local" would be false while the picker is on a
            # cloud model (_resolve_voice_llm): say where the answers come from.
            _where = "Answering from the cloud model." if self._llm_cloud else "All systems local."
            if _user_name:
                greeting = f"Greetings {_user_name}. CODEC is online. {_where} What do you need?"
            else:
                greeting = f"Greetings. CODEC is online. {_where} What do you need?"
        self._chat_skip.add(len(self.messages))
        self.messages.append({"role": "assistant", "content": greeting})
        await self.ws.send_json({"type": "transcript", "role": "assistant", "text": greeting})
        # In the background, so the call listens from its first second.
        self._greet_task = asyncio.create_task(self._greet(greeting))
        self._greet_task.add_done_callback(self._log_task_exception)

        # Run both tasks concurrently — receiver feeds queue, pipeline processes
        receiver = asyncio.create_task(self._audio_receiver())
        pipeline = asyncio.create_task(self._pipeline())

        run_outcome = "ok"
        run_error_type = None
        run_error = None
        try:
            await asyncio.gather(receiver, pipeline)
        except Exception as e:
            run_outcome = "error"
            run_error_type = type(e).__name__
            run_error = str(e)[:500]
            log.error(f"Session error: {type(e).__name__}: {e}")
        finally:
            receiver.cancel()
            pipeline.cancel()
            # L2 / SR-62: cancel the fire-and-forget warmup task if still
            # pending (was orphaned before — no ref, no cancel).
            _wt = getattr(self, "_warmup_task", None)
            if _wt is not None and not _wt.done():
                _wt.cancel()
            if not self._greet_task.done():
                self._greet_task.cancel()
            if self._speech is not None:
                await self._speech.close()
            self.save_to_memory()
            self.write_back_to_chat()
            log.info(f"Session ended: {self.session_id}")
            try:
                duration_ms = (time.monotonic() - run_t0) * 1000.0
                turns = sum(1 for m in self.messages if m.get("role") == "user")
                _voice_log_event("voice_session_end", "codec-voice",
                                 f"Voice session ended: {self.session_id}",
                                 extra={"session_id": self.session_id,
                                        "turns": turns,
                                        "disconnect_reason": self._disconnect_reason},
                                 outcome=run_outcome,
                                 duration_ms=duration_ms,
                                 error_type=run_error_type,
                                 error=run_error,
                                 correlation_id=cid)
            except Exception:
                log.debug("voice: voice_session_end audit emit failed", exc_info=True)
            # Phase 1 Step 2: fire on_operation_end hooks. Same caveat as
            # the start emit above — voice_session_end audit event is Step 1
            # vocabulary and unchanged; on_operation_end is the hook-layer
            # event with §11 Q6 vocabulary.
            try:
                _voice_emit_op_end(operation_id=self.session_id,
                                   transport="voice",
                                   correlation_id=cid,
                                   duration_ms=duration_ms,
                                   outcome=run_outcome)
            except Exception:
                log.debug("voice: on_operation_end hook emit failed", exc_info=True)
            try:
                _voice_correlation_id_var.reset(cid_token)
            except Exception:
                log.debug("voice: correlation_id contextvar reset failed", exc_info=True)
            # Phase 1 Step 3 §5.3 — clear the active-session marker so
            # codec_ask_user falls back to PWA-only for any subsequent
            # questions. Best-effort; failures don't break shutdown.
            _clear_voice_session_marker()

    async def close(self):
        if self._speech is not None:
            try:
                await self._speech.close()
            except Exception as e:
                log.warning(f"Speech worker close warning: {e}")
        try:
            await self._http.aclose()
        except Exception as e:
            log.warning(f"HTTP client close warning: {e}")