"""CODEC Skill: Save a note/fact to CODEC memory (searchable via FTS5)"""
SKILL_NAME = "memory_save"
SKILL_DESCRIPTION = "Save a fact or note to CODEC's searchable memory (FTS5)"
SKILL_TRIGGERS = [
    "remember that", "save to memory", "memorize", "note to memory",
    "store in memory", "remember this", "save note",
    "log that", "record that",
]
SKILL_MCP_EXPOSE = True

import os
import sys
import re
from datetime import datetime

_REPO = os.path.expanduser("~/codec-repo")
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

_VERBS = (
    "remember that", "save to memory", "store in memory",
    "note to memory", "remember this", "save note",
    "record that", "log that", "memorize",
)


def _extract(task: str) -> str:
    t = task.strip()
    low = t.lower()
    for v in sorted(_VERBS, key=len, reverse=True):
        m = re.match(r'^\s*' + re.escape(v) + r'\b', low)
        if m:
            t = t[m.end():].strip()
            break
    t = re.sub(r'^\s*[:,\-]+\s*', '', t).strip()
    return t.strip('"\'').strip()


def run(task, app="", ctx=""):
    content = _extract(task)
    if not content or len(content) < 2:
        return "What should I remember? (e.g. 'remember that MF prefers espresso after 3pm')"
    try:
        # P-021: origin of this write (owner / agent / untrusted for MCP or a scan hit).
        import codec_fence
        origin = codec_fence.memory_origin("memory_save", content, codec_fence.OWNER, app)
        from codec_memory import CodecMemory
        mem = CodecMemory()
        session_id = f"claude-mcp-{datetime.now().strftime('%Y%m%d')}"
        # P-037: an agent's save is role "agent", so no prompt's memory block reads it back.
        role = origin if origin in (codec_fence.UNTRUSTED, codec_fence.AGENT) else "fact"
        row_id = mem.save(session_id, role=role, content=content, user_id="default")
        # Also try temporal-fact path if available
        note = ""
        try:
            from codec_memory_upgrade import store_fact
            # Heuristic: if content looks like "X = Y" or "X is Y", store as fact
            m = re.match(r'^(.+?)(?:\s*=\s*|\s+(?:is|are|equals)\b:?\s+)(.+)$', content, re.IGNORECASE)
            if m:
                store_fact(m.group(1).strip(), m.group(2).strip(), source=origin)
        except Exception as e:
            note = f"\nIt is not in the facts list (Settings > Memory): {type(e).__name__}."
        return f"✅ Saved to memory (id={row_id}): {content[:100]}{note}"
    except Exception as e:
        return f"Memory save failed: {type(e).__name__}: {e}"
