"""CODEC Skill: Compare one prompt across model tiers (labeled or blind)."""
import re

import codec_portable
from codec_compare import compare

SKILL_NAME = "compare"
SKILL_DESCRIPTION = (
    "Send one prompt to multiple model tiers at once — the local Qwen, the "
    "cloud tiers (via AVA), and any model Cookbook is currently serving — and "
    "show their answers side by side. Add 'blind' to hide which model is which."
)
SKILL_TAGS = ["compare", "models", "eval", "llm", "cookbook"]
SKILL_TRIGGERS = [
    "compare models", "blind compare", "compare across models", "ask all models",
    "compare llms", "model compare", "compare prompt",
]
SKILL_MCP_EXPOSE = True  # query skill (no process/file mutation; same cost profile as chat)

# Longest-first so "compare across models" wins over "compare".
_PREFIXES = (
    "blind compare across models", "compare across models", "blind compare",
    "compare models", "ask all models", "compare llms", "model compare",
    "compare prompt", "compare",
)


def _extract_prompt(task: str) -> str:
    t = (task or "").strip()
    low = t.lower()
    for p in sorted(_PREFIXES, key=len, reverse=True):
        if low.startswith(p):
            t = t[len(p):].strip(" :->\n\t")
            break
    # drop a leading 'blind' keyword if it leaked into the prompt
    return re.sub(r"^blind\s+", "", t, flags=re.I).strip()


def run(task, app="", ctx=""):
    blind = bool(re.search(r"\bblind\b", (task or "").lower()))
    prompt = _extract_prompt(task)
    if not prompt:
        return ("What should I compare? e.g. "
                "'compare models: explain quantum tunneling in one paragraph' "
                "(prefix with 'blind' to hide the model identities).")

    res = compare(prompt, blind=blind)
    results = res.get("results", [])
    if not results:
        return f"No model endpoints available to compare ({res.get('note', 'none configured')})."

    # Graceful degrade: with no cloud license only the local tier answers, and
    # "Compared 1 model" reads like the feature is broken. Say what's actually
    # happening — there's nothing to compare against yet — and how to unlock it.
    # Never in blind mode: blind deliberately hides identities, and a
    # "you need a license" line would defeat the point.
    if not blind and len(results) == 1 and results[0].get("tier") == "local":
        r = results[0]
        body = r.get("response", "") if r.get("ok") else f"✗ {r.get('error', 'failed')}"
        if codec_portable.WINDOWS:   # "local" is the address from Settings there, which can be a public one
            return (
                "Only one model is connected, so there's nothing to compare it against yet. With an AVA license, set "
                "\"compare\": {\"cloud_tiers\": true} in `%USERPROFILE%\\.codec\\config.json` (paid cloud calls) and "
                "the same prompt lines up side by side against the AVA cloud tiers.\n\n"
                f"### {r.get('model') or 'your model'}  ({r.get('elapsed_ms')}ms)\n{body}"
            )
        return (
            "Only the local model is available on this machine, so there's "
            "nothing to compare it against yet. With an AVA license, set "
            "\"compare\": {\"cloud_tiers\": true} in ~/.codec/config.json (paid "
            "cloud calls) and the same prompt lines up side by side against the "
            "AVA cloud tiers.\n\n"
            f"### local  ({r.get('elapsed_ms')}ms)\n{body}"
        )

    head = (f"Compared {len(results)} model{'s' if len(results) != 1 else ''}"
            + (" — blind" if blind else "") + f" on: {res['prompt']}")
    lines = [head]
    for r in results:
        label = r.get("display") or r.get("label")
        meta = f"{r.get('elapsed_ms')}ms" + ("" if blind else f", {r.get('tier')}")
        if r.get("ok"):
            lines.append(f"\n### {label}  ({meta})\n{r.get('response', '')}")
        else:
            lines.append(f"\n### {label}  — ✗ {r.get('error', 'failed')} ({meta})")
    if blind and res.get("mapping"):
        key = "   ".join(f"{k} = {v}" for k, v in res["mapping"].items())
        lines.append(f"\n— Key (judge the answers first, then peek) —\n{key}")
    return "\n".join(lines)
