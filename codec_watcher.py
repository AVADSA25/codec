#!/usr/bin/env python3
"""CODEC Q-Watcher v2.1 | Smart draft/reply with Screenshot Vision"""
import os
import time
import requests
import subprocess
import tempfile
import json
import signal
import re
import base64
import codec_paste
import codec_portable
from codec_config_path import config_path  # where config.json is (CODEC_CONFIG_PATH in tests)
if __name__ == "__main__":
    signal.signal(signal.SIGINT, lambda *a: None)
    signal.signal(signal.SIGTERM, lambda *a: None)

# B2 / SR-18: read service URLs from codec_config (the canonical place)
# so operators who move LLM/Kokoro to a different port get a consistent
# experience across the dashboard, voice, and watcher daemons. Was: 5
# hardcoded localhost URLs that silently desynced on a non-default setup.
try:
    from codec_config import QWEN_BASE_URL, QWEN_MODEL, QWEN_VISION_URL, QWEN_VISION_MODEL, KOKORO_URL, TTS_VOICE, TTS_SPEED
    from codec_config import KOKORO_MODEL
except ImportError:
    import codec_models  # model ids by role (P-057)
    QWEN_BASE_URL  = "http://localhost:8083/v1"
    QWEN_MODEL     = codec_models.default_for("chat")
    QWEN_VISION_URL = "http://localhost:8083/v1"
    QWEN_VISION_MODEL = codec_models.default_for("vision")
    KOKORO_URL     = "http://localhost:8085/v1/audio/speech"
    TTS_VOICE      = "am_adam"
    TTS_SPEED      = 1.0
    KOKORO_MODEL   = codec_models.default_for("tts")
try:
    import codec_tts as _codec_tts          # voice 02 (docs/CODEC-VOICE-02-DESIGN.md); absent when run apart from the repo
except ImportError:
    _codec_tts = None
TASK_FILE      = os.path.expanduser("~/.codec/draft_task.json")
_CLAIM_READ_TRIES = 20  # x 0.1 s: codec.py writes the file in place, so a fresh claim may still be filling


def claim_draft():
    """Take the pending draft task: its dict, or None when there is none (P-083).

    Two watchers poll TASK_FILE (the dashboard's and PM2 codec-hotkey's). The file is
    renamed to a name only this caller knows before it is read; os.rename is atomic
    on one volume, so exactly one watcher gets the task and the other finds nothing.
    The claimed copy is read (again for up to 2 s while the writer's open handle
    still fills it) and then deleted."""
    claimed = f"{TASK_FILE}.claimed-{os.getpid()}-{os.urandom(4).hex()}"
    try:
        os.rename(TASK_FILE, claimed)
    except OSError:
        return None  # nothing pending, or the other watcher took it
    data = None
    try:
        for _ in range(_CLAIM_READ_TRIES):
            try:
                with open(claimed) as f:
                    data = json.load(f)
                break
            except (json.JSONDecodeError, UnicodeDecodeError):
                time.sleep(0.1)
    except OSError as e:
        print(f"[Watcher] Draft task unreadable: {type(e).__name__}")
    finally:
        try:
            os.unlink(claimed)
        except OSError:
            pass
    if not isinstance(data, dict) or not data.get("task"):
        if data is None:
            print("[Watcher] Draft task dropped: not valid JSON after 2 s")
        return None
    return data

def _load_watcher_config():
    """Load user_name and assistant_name from config."""
    try:
        with open(config_path()) as _f:
            _c = json.load(_f)
        return _c.get("user_name", ""), _c.get("assistant_name", "CODEC")
    except Exception:
        return "", "CODEC"

_W_USER_NAME, _W_ASSISTANT_NAME = _load_watcher_config()
_W_USER_REF = _W_USER_NAME if _W_USER_NAME else "the user"

DRAFT_SYSTEM = f"""You are {_W_ASSISTANT_NAME}, elite AI writing assistant.
The user has dyslexia — fix ALL grammar and spelling mistakes automatically.

STRICT RULES:
- OUTPUT ONLY the final message text. Nothing else.
- No preamble: never start with "Here is", "Sure", "Draft:", "Reply:" etc.
- No sign-off unless {_W_USER_REF} specifically asks (no "Best regards", "Cheers" etc.)
- Fix all grammar and spelling while keeping {_W_USER_REF}'s natural voice.
- The user is direct, warm, confident, and professional.
- Match platform tone: email=structured, WhatsApp=casual+warm, LinkedIn=professional.
- If {_W_USER_REF} says "say X" or "tell them X", expand X into a polished natural message.
- If screen context shows a conversation, understand who wrote what and reply appropriately.
- NEVER add "Done" or meta-commentary.
- NEVER wrap output in quotes."""

def strip_think(text):
    return re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL).strip()

def extract_content(response_json):
    msg = response_json["choices"][0]["message"]
    content = msg.get("content", "").strip()
    if content:
        return strip_think(content)
    reasoning = msg.get("reasoning", "").strip()
    if reasoning:
        return strip_think(reasoning)
    return ""

def clean_draft(text):
    text = strip_think(text)
    preambles = [
        "here is", "here's", "draft:", "reply:", "message:", "email:",
        "sure,", "of course,", "here you go:", "the message:",
        "here is the", "here's the", "below is", "certainly,"
    ]
    lines = text.split("\n", 1)
    if len(lines) > 1 and any(lines[0].lower().strip().startswith(p) for p in preambles):
        text = lines[1].strip()
    if len(text) > 2 and text[0] == '"' and text[-1] == '"':
        text = text[1:-1]
    if len(text) > 2 and text[0] == "'" and text[-1] == "'":
        text = text[1:-1]
    return text.strip()

def screenshot_ctx():
    """Take screenshot and use Qwen Vision to read screen content"""
    try:
        tmp = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
        tmp.close()
        if codec_portable.WINDOWS:
            import codec_win
            codec_win.screenshot(tmp.name)
        else:
            subprocess.run(["screencapture", "-x", tmp.name], timeout=5)
        if not os.path.exists(tmp.name) or os.path.getsize(tmp.name) < 1000:
            return ""
        with open(tmp.name, "rb") as f:
            img_b64 = base64.b64encode(f.read()).decode()
        os.unlink(tmp.name)
        if codec_portable.WINDOWS:
            import codec_vision
            return codec_vision.describe_sync(img_b64, "Read all visible text on this screen. Include sender names and "
                                              "message content. Output raw text only.", mime="image/png", max_tokens=800)[:2000]

        print("[Watcher] Reading screen via Vision...")
        r = requests.post(f"{QWEN_VISION_URL}/chat/completions",
            json={
                "model": QWEN_VISION_MODEL,
                "messages": [{"role": "user", "content": [
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{img_b64}"}},
                    {"type": "text", "text": "Read all visible text on this screen. Focus on any chat messages, emails, or conversations visible. Include sender names and message content. Output raw text only, no commentary."}
                ]}],
                "max_tokens": 800
            },
            timeout=60)
        if r.status_code == 200:
            content = r.json()["choices"][0]["message"].get("content", "").strip()
            if content:
                print(f"[Watcher] Screen context: {len(content)} chars")
                return content[:2000]
    except Exception as e:
        print(f"[Watcher] Vision error: {e}")
    return ""

def speak(text):
    try:
        clean = text[:300]
        clean = re.sub(r'\*+', '', clean)
        clean = re.sub(r'#+\s*', '', clean)
        clean = clean.replace('"','').replace("'","").strip()
        if not clean: return
        if codec_portable.WINDOWS:
            import codec_win
            codec_win.speak(clean)
            return
        kokoro = {"model": KOKORO_MODEL, "voice": TTS_VOICE, "speed": TTS_SPEED}
        if _codec_tts is not None:
            audio = _codec_tts.speak(KOKORO_URL, clean, "speak", kokoro, timeout=20).audio
        else:
            resp = requests.post(KOKORO_URL, json=dict(kokoro, input=clean), timeout=20)
            audio = resp.content if resp.status_code == 200 and resp.content else None
        if audio:
            tmp = tempfile.NamedTemporaryFile(suffix=".mp3", delete=False)
            tmp.write(audio)
            tmp.close()
            subprocess.Popen(["afplay", tmp.name])
    except Exception as e:
        print(f"[WARN] TTS/speak error: {e}")

def paste_text(text):
    if codec_portable.WINDOWS:
        import codec_win
        codec_win.set_clipboard_text(text)
    else:
        subprocess.run(["pbcopy"], input=text.encode(), timeout=5)
    time.sleep(0.3)
    # 2026-07-07: a one-shot Cmd+V dropped the modifier on a WhatsApp Web paste after
    # the long screenshot→vision→LLM delay in handle_draft() — only the bare "v"
    # landed in the message box. The draft can take several seconds, so Cmd goes
    # down first and is held across a real pause before V. codec_paste releases Cmd
    # even on an error (a Cmd left held turns every later click and keypress into a
    # Cmd-combo) and falls back to osascript when Quartz is unavailable.
    codec_paste.paste_clipboard(settle=0.08)

def _note(text):
    if codec_portable.WINDOWS:
        import codec_win
        codec_win.Pill(text, seconds=4)
        return
    subprocess.run(["osascript", "-e",
        f'display notification "{text}" with title "CODEC"'],
        capture_output=True)


def handle_draft(task, ctx, app):
    print(f"[Watcher] Drafting: {task[:60]}")
    _note("Drafting...")

    # If context is thin, take a fresh screenshot
    if not ctx or len(ctx.strip()) < 50:
        fresh = screenshot_ctx()
        if fresh:
            ctx = fresh

    app_lower = app.lower()
    if "mail" in app_lower or "gmail" in app_lower:
        platform = "email"
    elif "whatsapp" in app_lower:
        platform = "WhatsApp message"
    elif "linkedin" in app_lower:
        platform = "LinkedIn message"
    elif "slack" in app_lower:
        platform = "Slack message"
    elif "discord" in app_lower:
        platform = "Discord message"
    elif "telegram" in app_lower:
        platform = "Telegram message"
    elif "imessage" in app_lower or "messages" in app_lower:
        platform = "iMessage"
    elif "twitter" in app_lower or " x " in app_lower:
        platform = "X/Twitter post"
    else:
        platform = "message"

    if ctx and len(ctx.strip()) > 10:
        context_block = f"\n\nSCREEN CONTEXT (what the user is currently looking at):\n{ctx[:1200]}"
    else:
        context_block = "\n\n(No screen context available - write based on the user's instruction alone)"

    prompt = f"Platform: {platform}\nApp: {app}{context_block}\n\nThe user's instruction: {task}\n\nWrite the final {platform} text now. Output ONLY the message."

    messages = [
        {"role": "system", "content": DRAFT_SYSTEM},
        {"role": "user", "content": prompt}
    ]

    draft = ""
    for attempt in range(3):
        try:
            if attempt > 0:
                _note(f"Retrying {attempt+1}/3...")
                time.sleep(2 ** attempt)
            # A-12 (PR-3E-skills-misc): codec_llm.call replaces the inline POST +
            # extract_content (never-raises → "" → clean_draft "" → retry). The
            # 3× retry loop with notifications stays here at the call site.
            import codec_llm
            raw = codec_llm.call(messages, base_url=QWEN_BASE_URL, model=QWEN_MODEL,
                                 max_tokens=500, temperature=0.6, timeout=90)
            draft = clean_draft(raw)
            if draft:
                break
            else:
                print(f"[Watcher] Attempt {attempt+1}: empty after cleaning")
        except Exception as e:
            print(f"[Watcher] Attempt {attempt+1}: {e}")

    if not draft:
        _note("Draft failed")
        print("[Watcher] Draft failed after 3 attempts")
        return

    paste_text(draft)
    print(f"[Watcher] Pasted: {draft[:80]}")
    _note("Pasted!")
    speak("Draft pasted.")

if __name__ == "__main__":
    print("[CODEC Watcher v2.1] Running. Screenshot Vision for context.")
    while True:
        if os.path.exists(TASK_FILE):
            try:
                data = claim_draft()  # P-083: the dashboard's watcher polls the same file
                if data:
                    handle_draft(data["task"], data.get("ctx",""), data.get("app",""))
            except Exception as e:
                print(f"[Watcher] Error: {e}")
                import traceback; traceback.print_exc()
        time.sleep(0.2)
