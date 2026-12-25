"""CODEC Skill: fact_extract — pull discrete facts from free text and save them.

Given a blob of text (conversation transcript, meeting notes, email, etc.),
this skill asks the local Qwen LLM to extract atomic facts and persists each
one to CODEC memory via the same CodecMemory backing store used by memory_save.

Usage from Claude:
    fact_extract "had dinner with Juan last night. He's launching a fintech
    called NovaPay in Q3 2026. Wants to partner on KYC flows. His wife Marta
    is expecting in July."

Writes N facts and returns a summary like:
    Saved 4 facts:
      1. Juan is launching NovaPay fintech in Q3 2026
      2. Juan wants to partner on KYC flows
      3. Juan's wife Marta is expecting in July
      4. MF had dinner with Juan last night
"""
SKILL_NAME = "fact_extract"
SKILL_DESCRIPTION = "Extract atomic facts from free text (conversation, notes, transcript) and auto-save each to CODEC memory. Builds a durable knowledge base over time."
SKILL_TRIGGERS = [
    "extract facts", "fact extract", "remember from this",
    "save facts from", "memorize this text", "pull facts",
]
SKILL_MCP_EXPOSE = True

import logging
import os
import sys
import json
import re

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

import codec_portable
from codec_config import QWEN_BASE_URL, QWEN_MODEL
from codec_config_path import config_path  # where config.json is (CODEC_CONFIG_PATH in tests)

_EXTRACT_PROMPT = """You are extracting atomic, durable facts from text for a personal knowledge base.

Rules:
- Output a JSON array of strings, each string ONE self-contained fact
- Each fact must be understandable without the original context
- Resolve pronouns to names
- Omit filler, opinions, and transient details (weather, moods)
- Keep facts concise — under 140 chars
- If no facts, return []

Text:
<<<
{text}
>>>

Return ONLY the JSON array, nothing else."""


def _call_llm(prompt: str) -> str:
    # A-12 (PR-3E-skills-misc): codec_llm.call (retries=3 ~ the old retry_post
    # max_attempts=3; raise_on_error=True so the except still builds the __ERR__
    # sentinel the caller checks for; content→reasoning + <think> strip built in).
    import codec_llm
    base_url, model = QWEN_BASE_URL, QWEN_MODEL
    if codec_portable.WINDOWS:   # the address is entered in Settings while CODEC runs: as it is now, not as it was at start
        import codec_models
        cfg = codec_models._load_config()
        base_url, model = cfg.get("llm_base_url"), cfg.get("llm_model")
        if not (base_url and model):
            return "__ERR__:CODEC has no model yet. Enter its server address and its name in Settings, under Language model."
    try:
        return codec_llm.call(
            [{"role": "user", "content": prompt}],
            base_url=base_url, model=model,
            max_tokens=800, temperature=0.1, timeout=60, retries=3,
            raise_on_error=True,
        )
    except Exception as e:
        return f"__ERR__:{type(e).__name__}:{e}"


def _parse_facts(raw: str) -> list[str]:
    # Strip code fences
    raw = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.MULTILINE).strip()
    # Try to locate the first [...] array
    m = re.search(r"\[.*\]", raw, re.DOTALL)
    if not m:
        return []
    try:
        arr = json.loads(m.group(0))
    except Exception:
        return []
    return [str(x).strip() for x in arr if isinstance(x, (str, int, float)) and str(x).strip()]


def _save(fact: str, origin: str = "derived") -> bool:
    """`origin` (P-021) goes to facts.source; an untrusted or agent fact's memory row gets role
    'untrusted' or 'agent' (P-037: no prompt's memory block reads those rows)."""
    try:
        from codec_memory import CodecMemory
        mem = CodecMemory()
        role = origin if origin in ("untrusted", "agent") else "fact"
        mem.save(session_id="fact_extract", role=role, content=fact)  # the default user id, like every other memory write
        # The structured copy Settings > Learning lists, edits and forgets (UI P3.12). This used to
        # call CodecMemory.store_fact, which does not exist, so no learned fact reached the facts table.
        # The key comes from the text: the same fact learned twice is one fact.
        try:
            import hashlib
            import codec_memory_upgrade as cmu
            key = "learned:" + hashlib.sha1(fact.encode("utf-8")).hexdigest()[:10]
            if not cmu.query_valid_facts(key=key, limit=1):
                cmu.store_fact(key, fact, fact_type="learned", source=origin)
        except Exception as e:
            logging.getLogger("fact_extract").warning("fact saved to memory but not to the facts list: %s", type(e).__name__)
        return True
    except Exception:
        return False


def _saving_on() -> bool:
    """Settings > Memory > "Save facts from text" (config memory.fact_extract, default on).
    Off stops every path: chat, voice, MCP, and auto_memorize, which runs through here."""
    try:
        with open(config_path()) as f:
            mem = json.load(f).get("memory")
        return not (isinstance(mem, dict) and mem.get("fact_extract") is False)
    except (OSError, ValueError, AttributeError):
        return True


def run(task: str, context: str = "") -> str:
    if not _saving_on():
        return "Saving facts is switched off (Settings > Memory > Save facts from text)."
    text = (task or "").strip()
    # Strip common trigger prefixes
    for trig in ("extract facts from", "extract facts", "fact extract",
                 "remember from this", "save facts from", "pull facts from",
                 "memorize this text"):
        if text.lower().startswith(trig):
            text = text[len(trig):].strip(" :,-")
            break

    if context:
        text = (text + "\n\n" + context).strip() if text else context.strip()

    if len(text) < 20:
        return "Give me at least one or two sentences to extract facts from."

    if len(text) > 8000:
        text = text[:8000]

    raw = _call_llm(_EXTRACT_PROMPT.format(text=text))
    if raw.startswith("__ERR__:"):
        return f"LLM extraction failed: {raw[8:]}"

    facts = _parse_facts(raw)
    if not facts:
        return "No durable facts found in this text."

    # P-021: the source text decides the origin (derived from the owner's own text,
    # agent, or untrusted for MCP / a scan hit); each extracted fact is scanned too.
    import codec_fence
    origin = codec_fence.memory_origin("fact_extract", text, codec_fence.DERIVED, context)

    def _origin_of(fact):
        if origin == codec_fence.UNTRUSTED:
            return origin
        return codec_fence.memory_origin("fact_extract", fact, origin, context)

    saved = [f for f in facts if _save(f, _origin_of(f))]
    lines = [f"Saved {len(saved)}/{len(facts)} facts:"]
    for i, f in enumerate(saved, 1):
        lines.append(f"  {i}. {f}")
    return "\n".join(lines)
