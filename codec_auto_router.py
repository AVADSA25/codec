"""Auto mode router (docs/AUTO-MODE-DESIGN.md).

route(text, history, web) decides how CODEC handles one message typed in Auto mode:
a plain answer, one skill, one crew or a new Project. It only decides; it runs
nothing. The page runs the decision through the existing endpoints, and anything
with a side effect waits for the owner's click on an approval card.

Steps: a whole-command trigger match decides on its own (the chat's S-08 rule);
otherwise the best 8 skills by word score go to the local model as native tools,
with run_crew and start_project, and the model calls one or answers ANSWER. The
approval class comes from this module, never from the model.
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Iterable, List, Optional

log = logging.getLogger("codec_auto_router")

SHORTLIST_SIZE = 8
MAX_TEXT_CHARS = 2000
MAX_TURN_CHARS = 1000
MAX_TURNS = 6
MAX_TASK_CHARS = 2000
TIMEOUT_S = 45.0
MAX_TOKENS = 400

SEARCH_SKILLS = frozenset({"web_search", "chrome_search"})
NEVER_ROUTED = frozenset({"create_skill"})   # skill creation keeps its own review flow

# Skills that only read or compute: they run without a card. Anything not listed
# here (a skill added later included) asks first. web_search is here because the
# page's Web switch, off by default, is the owner's consent for it.
READ_ONLY = frozenset({
    "AI News Digest", "audit_report", "backup_status", "bitcoin_price", "calculator",
    "chrome_extract", "chrome_read", "daily_kickoff", "file_search", "health_check",
    "json_formatter", "memory_history", "memory_search", "network_info", "observer_recall",
    "password_generator", "projects", "system", "time", "translate", "weather", "web_search",
})

CREW_TOOL = "run_crew"
PROJECT_TOOL = "start_project"

SYSTEM_PROMPT = (
    "You are CODEC's router. Decide how to handle the owner's latest message.\n"
    "- When the owner asks CODEC to do something on this Mac or in their accounts (play, pause, turn on "
    "or off, dim, set, remind, add, save, open, read, check, find, send, draft), call the one tool that "
    "does it. Write `task` as a short command that keeps the owner's own words, names and numbers.\n"
    "- Call run_crew only for a long research, writing or report job that matches one of its crews.\n"
    "- Call start_project only when the owner asks for a project of many steps that runs for a long time.\n"
    "- For general knowledge, conversation, explanations, advice, opinions and writing, and anything the "
    "tools do not do, call no tool and reply with the single word ANSWER."
)

_STOP = frozenset((
    "the and for with that this from what when where which your you are can could would should will "
    "have has had was were been please about into then than them they their there here just like want "
    "need make some any all get got let its it's our out how why who also very really my me "
    "show tell give find check do does did not now today codec mac".split()))
_WORD = re.compile(r"[a-z0-9]{3,}")
_TOOL_NAME_BAD = re.compile(r"[^A-Za-z0-9_-]")


@dataclass
class Decision:
    kind: str                      # answer | skill | crew | project
    name: str = ""                 # skill or crew name; "" for answer and project
    label: str = ""                # what the page shows ("weather", "crew deep_research", ...)
    task: str = ""                 # the skill task, crew topic or project description
    title: str = ""                # project title
    args: Dict[str, str] = field(default_factory=dict)   # crew arguments
    approval: str = "none"         # none | confirm | strict
    shortlist: List[str] = field(default_factory=list)
    source: str = "model"          # trigger | model | fallback

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


# ── candidates ──────────────────────────────────────────────────────────────

def _registry():
    from codec_dispatch import registry
    if not registry.names():
        registry.scan()
    return registry


def candidate_skills(web: bool) -> List[str]:
    """The skills Auto may route to: the '@' picker's list (chat allowlist, switched-off skills
    left out), without the search skills when the Web switch is off (R-01, S-07)."""
    from routes.palette import pickable_skills
    names = set(pickable_skills()) - NEVER_ROUTED
    if not web:
        names -= SEARCH_SKILLS
    return sorted(names)


def crews() -> Dict[str, Dict[str, Any]]:
    try:
        from codec_agents import CREW_REGISTRY
    except Exception as e:  # crews are optional; routing still works without them
        log.warning("auto router: crews unavailable: %s", type(e).__name__)
        return {}
    return {n: {"description": str(r.get("description") or ""), "args": list(r.get("args") or [])}
            for n, r in CREW_REGISTRY.items()}


def approval_for(name: str) -> str:
    """none / confirm / strict for one skill, decided here, never by the model."""
    try:
        import codec_consent
        if codec_consent.is_destructive_skill(name) or name in codec_consent._LOCAL_CONSENT_REQUIRED:
            return "strict"   # the existing consent gate asks; the page shows its question inline
    except Exception:
        return "confirm"      # fail safe: ask
    return "none" if name in READ_ONLY else "confirm"


# ── shortlist ───────────────────────────────────────────────────────────────

def _stem(w: str) -> str:
    return w[:-1] if len(w) > 4 and w.endswith("s") and not w.endswith("ss") else w


def _words(text: str) -> set:
    return {_stem(w) for w in _WORD.findall((text or "").lower()) if w not in _STOP}


def _has_phrase(low_text: str, phrase: str) -> bool:
    phrase = (phrase or "").strip().lower()
    return bool(phrase) and re.search(r"\b" + re.escape(phrase) + r"\b", low_text) is not None


def score(text: str, name: str, triggers: Iterable[str], description: str) -> int:
    words, low = _words(text), (text or "").lower()
    triggers = list(triggers)
    s = 3 * sum(1 for t in triggers if _has_phrase(low, t))
    s += len(words & _words(" ".join(triggers)))
    s += 2 * len(words & _words(name.replace("_", " ")))
    s += len(words & _words(description))
    return s


def shortlist(text: str, names: Iterable[str], size: int = SHORTLIST_SIZE) -> List[str]:
    reg = _registry()
    scored = []
    for n in names:
        s = score(text, n, reg.get_triggers(n) or [], reg.get_description(n) or "")
        if s > 0:
            scored.append((-s, n))
    return [n for _, n in sorted(scored)[:size]]


# ── model call ──────────────────────────────────────────────────────────────

def tool_name(skill: str) -> str:
    return _TOOL_NAME_BAD.sub("_", skill)[:64]


def build_tools(skills: List[str], crew_map: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    reg = _registry()
    tools = []
    for n in skills:
        tools.append({"type": "function", "function": {
            "name": tool_name(n),
            "description": (reg.get_description(n) or n)[:400],
            "parameters": {"type": "object", "properties": {
                "task": {"type": "string", "description": "What to do, as a short command"}},
                "required": ["task"]}}})
    if crew_map:
        lines = "; ".join(f"{n}: {c['description']}" for n, c in sorted(crew_map.items()))
        tools.append({"type": "function", "function": {
            "name": CREW_TOOL,
            "description": ("Start a crew of agents for a long job (minutes). Crews: " + lines)[:1500],
            "parameters": {"type": "object", "properties": {
                "crew": {"type": "string", "enum": sorted(crew_map)},
                "topic": {"type": "string", "description": "The subject or input for the crew"}},
                "required": ["crew", "topic"]}}})
    tools.append({"type": "function", "function": {
        "name": PROJECT_TOOL,
        "description": "Start a Project: a plan of many steps CODEC carries out over hours, after the "
                       "owner approves the plan.",
        "parameters": {"type": "object", "properties": {
            "title": {"type": "string", "description": "Short project title"},
            "description": {"type": "string", "description": "What the project must achieve"}},
            "required": ["title", "description"]}}})
    return tools


def _clean_history(history: Any) -> List[Dict[str, str]]:
    out = []
    for m in (history if isinstance(history, list) else [])[-MAX_TURNS:]:
        if isinstance(m, dict) and m.get("role") in ("user", "assistant") and isinstance(m.get("content"), str):
            out.append({"role": m["role"], "content": m["content"][:MAX_TURN_CHARS]})
    return out


def _llm_target(cfg: Dict[str, Any]):
    import codec_cloud_models as ccm
    import codec_models
    base = cfg.get("llm_base_url") or ccm.DEFAULT_LOCAL_BASE_URL
    model = codec_models.resolve("chat", cfg)
    base, model = ccm.local_only(base, model, cfg)   # a chat switched to the cloud does not move the router
    key = ""
    if not ccm.is_local_url(base):
        from codec_config import get_llm_api_key
        key = get_llm_api_key() or ""
    return base, model, key


def _llm_stream(messages, **kw):
    """The one place the router talks to a model (tests replace it)."""
    import codec_llm
    return codec_llm.stream(messages, **kw)


def ask_model(text: str, history: List[Dict[str, str]], tools: List[Dict[str, Any]],
              cfg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The first tool call the model makes, or None (it answered in text, or failed)."""
    import codec_llm
    import codec_thinking
    base, model, key = _llm_target(cfg)
    plan = codec_thinking.plan("exact", model, cfg)   # thinking off; our own sampling and length
    messages = [{"role": "system", "content": SYSTEM_PROMPT}] + history + [{"role": "user", "content": text}]
    calls = None
    for item in _llm_stream(messages, base_url=base, model=model, api_key=key, max_tokens=MAX_TOKENS,
                            temperature=0.1, timeout=TIMEOUT_S, thinking=plan, tools=tools,
                            error_sentinel=True):
        if item is codec_llm.STREAM_ERROR:
            raise RuntimeError("model stream failed")
        if isinstance(item, codec_llm.ToolCalls):
            calls = item
    for c in calls or []:
        if isinstance(c, dict) and c.get("name") and isinstance(c.get("arguments"), dict):
            return c
    return None


# ── decision ────────────────────────────────────────────────────────────────

def _clip(s: Any, n: int = MAX_TASK_CHARS) -> str:
    return " ".join(str(s or "").split())[:n]


def skill_decision(name: str, task: str, short: List[str], source: str) -> Decision:
    return Decision(kind="skill", name=name, label=name, task=_clip(task), approval=approval_for(name),
                    shortlist=short, source=source)


def from_call(call: Dict[str, Any], text: str, short: List[str],
              crew_map: Dict[str, Dict[str, Any]]) -> Decision:
    """Turn one tool call into a decision; anything that does not check out is a plain answer."""
    name, args = call.get("name"), call.get("arguments") or {}
    by_tool = {tool_name(n): n for n in short}
    if name in by_tool:
        return skill_decision(by_tool[name], args.get("task") or text, short, "model")
    if name == CREW_TOOL and args.get("crew") in crew_map:
        crew = args["crew"]
        topic = _clip(args.get("topic") or text)
        needed = crew_map[crew]["args"]
        crew_args = {a: (topic if i == 0 else "") for i, a in enumerate(needed)}
        return Decision(kind="crew", name=crew, label=f"crew {crew}", task=topic, args=crew_args,
                        approval="confirm", shortlist=short, source="model")
    if name == PROJECT_TOOL:
        title = _clip(args.get("title") or text, 80)
        return Decision(kind="project", label="Project", title=title, task=_clip(args.get("description") or text),
                        approval="confirm", shortlist=short, source="model")
    return Decision(kind="answer", label="CODEC", shortlist=short, source="model")


def trigger_matches(text: str, allowed: set) -> List[str]:
    """The allowed skills whose trigger reads as a command in the text (S-08), in match order."""
    from codec_dispatch import check_skill
    hit = check_skill(text, commands_only=True)
    if not hit:
        return []
    return [n for n in (hit.get("_all_matches") or [hit.get("name")]) if n in allowed]


def route(text: str, history: Any = None, web: bool = False, cfg: Optional[Dict[str, Any]] = None) -> Decision:
    text = (text or "").strip()[:MAX_TEXT_CHARS]
    if cfg is None:
        from codec_config import load_config
        cfg = load_config()
    allowed = candidate_skills(web)
    try:
        hits = trigger_matches(text, set(allowed))
    except Exception as e:
        log.warning("auto router: trigger match failed: %s", type(e).__name__)
        hits = []
    if len(hits) == 1 and approval_for(hits[0]) == "none":   # one clear read-only command: no model call
        return skill_decision(hits[0], text, hits, "trigger")
    # a trigger on a skill that acts, or several triggers: the model chooses, those skills first on its list
    short = (hits + [n for n in shortlist(text, allowed) if n not in hits])[:SHORTLIST_SIZE]
    crew_map = crews()
    try:
        call = ask_model(text, _clean_history(history), build_tools(short, crew_map), cfg)
    except Exception as e:
        log.warning("auto router: model call failed: %s", type(e).__name__)
        return Decision(kind="answer", label="CODEC", shortlist=short, source="fallback")
    if call is None:
        return Decision(kind="answer", label="CODEC", shortlist=short, source="model")
    return from_call(call, text, short, crew_map)


def route_timed(text: str, history: Any = None, web: bool = False) -> tuple:
    t0 = time.monotonic()
    d = route(text, history, web)
    return d, int((time.monotonic() - t0) * 1000)
