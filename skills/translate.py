"""CODEC Skill: Translate (any language via Qwen)"""
import os
import shlex
import subprocess

import codec_applescript
import codec_portable
import codec_terminal_text


def _is_remote_transport() -> bool:
    """True for claude.ai / MCP HTTP path. Local voice path returns the
    TTS-friendly pronunciation; MCP returns the full translation body
    (native script + pronunciation + literal) so the calling LLM has
    everything."""
    return os.environ.get("CODEC_MCP_TRANSPORT", "stdio").lower() == "http"


SKILL_NAME = "translate"
SKILL_DESCRIPTION = "Translate text between any languages"
SKILL_MCP_EXPOSE = True
SKILL_TRIGGERS = ["translate", "in french", "in english", "en francais", "en anglais",
                   "in spanish", "in japanese", "in german", "in italian", "in portuguese",
                   "in chinese", "in arabic", "in russian", "in korean", "in dutch",
                   "to french", "to english", "to spanish", "to japanese", "to german",
                   "to italian", "to portuguese", "to chinese", "to arabic", "to russian",
                   "to korean", "to dutch",
                   "how do you say", "comment dit-on", "what does", "mean in"]

# Languages that use non-Latin scripts — TTS can't speak these
_NON_LATIN = {"japanese", "chinese", "arabic", "russian", "korean", "hindi",
              "thai", "vietnamese", "hebrew", "persian", "ukrainian", "greek"}

_BAR = "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
_HEADER = f"\n{_BAR}\n  CODEC TRANSLATION\n{_BAR}\n\n"
_FOOTER = f"\n\n{_BAR}\n\nPress any key to close...\n"


def _show_in_terminal(title, body):
    """Open a terminal window showing the translation result. The request
    and the model's reply go in a private file that Terminal prints with cat
    (S-01): the AppleScript and the shell command hold only the quoted file
    and folder paths."""
    try:
        folder, path = codec_terminal_text.write_private(body, _HEADER, _FOOTER)
    except OSError:
        return
    qfile = codec_applescript.escape(shlex.quote(path))
    qdir = codec_applescript.escape(shlex.quote(folder))
    script = f'''
tell application "Terminal"
    activate
    do script "clear && cat {qfile}; rm -f {qfile}; rmdir {qdir}; read -n 1"
end tell'''
    try:
        subprocess.Popen(["osascript", "-e", script],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        codec_terminal_text.remove(folder)


def run(task, app="", ctx=""):
    import re
    low = task.lower()
    # Detect target language from "to <language>" or "in <language>"
    lang_match = re.search(r'(?:to|in)\s+(french|english|spanish|japanese|german|italian|portuguese|chinese|arabic|russian|korean|dutch|hindi|turkish|polish|swedish|norwegian|danish|finnish|greek|czech|thai|vietnamese|indonesian|malay|hebrew|persian|ukrainian|romanian|hungarian|catalan)', low)
    if lang_match:
        target = lang_match.group(1).capitalize()
        target_lower = lang_match.group(1)
    elif "in french" in low or "en francais" in low or "to french" in low:
        target = "French"
        target_lower = "french"
    elif "in english" in low or "en anglais" in low or "to english" in low:
        target = "English"
        target_lower = "english"
    else:
        target = "French"  # default
        target_lower = "french"

    is_non_latin = target_lower in _NON_LATIN

    # Extract the text to translate — remove command words
    text = task
    for remove in ["translate", "to " + target_lower, "in " + target_lower,
                    "in french", "in english", "to french", "to english",
                    "en francais", "en anglais", "how do you say", "comment dit-on",
                    "please", "can you", "for me", "hey codec", "codec"]:
        text = re.sub(r'(?i)\b' + re.escape(remove) + r'\b', '', text)
    text = re.sub(r'^\s*[,.\-\s]+|[,.\-\s]+\s*$', '', text).strip().strip('"').strip("'").strip()
    if not text:
        return None

    # For non-Latin scripts: ask for translation + romanization + pronunciation guide
    if is_non_latin:
        prompt = (
            f"Translate to {target}. Reply in EXACTLY this format, nothing else:\n"
            f"Line 1: The translation in {target} script\n"
            f"Line 2: Romanized pronunciation (how to read it in Latin letters)\n"
            f"Line 3: Literal word-by-word meaning\n"
            f"No labels, no explanations. Just the three lines."
        )
    else:
        prompt = f"Translate to {target}. Reply ONLY with the translation in {target}. Nothing else."

    import codec_service_watchdog
    down = codec_service_watchdog.ensure_up("llm")
    if down:
        return down
    try:
        # A-12 (PR-3E-skills-misc): codec_llm.call (never-raise → "" → the final
        # "Translation failed." fallback below). codec_llm strips <think>.
        import codec_llm
        import codec_models
        base_url, model = "http://localhost:8083/v1", codec_models.local_server_model()[1]   # what the server holds (P-057)
        if codec_portable.WINDOWS:   # no model server of CODEC's own there: what the chat uses
            cfg = codec_models._load_config()
            base_url, model = cfg.get("llm_base_url"), cfg.get("llm_model")
            if not (base_url and model):
                return "CODEC has no model yet. Enter its server address and its name in Settings, under Language model."
        result = codec_llm.call(
            [
                {"role": "system", "content": "You are a translator. You ONLY output what is asked. NEVER explain. NEVER add notes."},
                {"role": "user", "content": prompt + "\n\nText: " + text},
            ],
            base_url=base_url,
            model=model,
            max_tokens=300, temperature=0.3, timeout=30,
        )
        if result:
            if is_non_latin:
                # Parse the 3-line response
                lines = [l.strip() for l in result.split('\n') if l.strip()]
                native_script = lines[0] if len(lines) > 0 else result
                romanized = lines[1] if len(lines) > 1 else ""
                literal = lines[2] if len(lines) > 2 else ""

                # Show full result in terminal window (with proper characters)
                body_parts = [f"  {text}  →  {target}"]
                body_parts.append("")
                body_parts.append(f"  {native_script}")
                if romanized:
                    body_parts.append(f"  Pronunciation: {romanized}")
                if literal:
                    body_parts.append(f"  Literal: {literal}")

                if _is_remote_transport() or codec_portable.WINDOWS:
                    # claude.ai / MCP: return the full translation body
                    # joined with REAL newlines so the LLM sees it as
                    # actual multiline text. No Terminal popup.
                    return "\n".join(body_parts)

                # Local path: show full body in Terminal (it goes in a private
                # file that Terminal prints, so real newlines), return
                # TTS-friendly pronunciation so voice mode can speak it.
                _show_in_terminal(f"{target} Translation", "\n".join(body_parts))
                if romanized:
                    return f"In {target}, {text} is pronounced: {romanized}"
                else:
                    return f"Translation shown in terminal. {target} script cannot be spoken."
            else:
                return f"{text} -> {result}"
    except Exception:
        pass
    return "Translation failed."
