"""Auto mode router (docs/AUTO-MODE-DESIGN.md, docs/AUTO-EVERYTHING-DESIGN.md).

route(text, history, web, files) decides how CODEC handles one message typed in Auto
mode: a plain answer, one skill, one crew, a new Project, an image, a Vibe build, or
the page a closed function is on. It only decides; it runs nothing. The page runs the decision through the existing endpoints, and anything
with a side effect waits for the owner's click on an approval card.

Steps: a whole-command trigger match decides on its own (the chat's S-08 rule);
otherwise the best 8 skills by word score go to the local model as native tools,
with run_crew, start_project, create_image, build_app and show_page, and the model
calls one or answers ANSWER. The approval class comes from this module, never from
the model. With a file attached no skill is offered (a skill takes one short line and
would miss the file), and the model sees the file names only, never their text.
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Iterable, List, Optional

import codec_words

log = logging.getLogger("codec_auto_router")

SHORTLIST_SIZE = 8
MAX_TEXT_CHARS = 2000
MAX_TURN_CHARS = 1000
MAX_TURNS = 6
MAX_TASK_CHARS = 2000
MAX_FILES = 5
MAX_FILE_NAME_CHARS = 80
TIMEOUT_S = 45.0
MAX_SAID_CHARS = 400        # text before a tool call; more than this is an answer
MAX_TOKENS = 900   # room for a file_write or build_app argument; a normal call is under 60

SEARCH_SKILLS = frozenset({"web_search", "chrome_search"})
TEXT_SKILLS = frozenset({"json_formatter", "translate"})   # they work on a text: with a file, on the file's, which only the chat has
WEB_SKILLS = SEARCH_SKILLS | {"web_fetch"}   # only with the page's Web switch on
NEVER_ROUTED = frozenset({"create_skill"})   # skill creation keeps its own review flow

# Skills that only read or compute: they run without a card. Anything not listed
# here (a skill added later included) asks first. web_search and web_fetch are here
# because the page's Web switch, off by default, is the owner's consent for them.
READ_ONLY = frozenset({
    "AI News Digest", "active_window", "audit_report", "audit_verify", "backup_status",
    "bitcoin_price", "calculator", "chrome_extract", "chrome_read", "daily_kickoff",
    "file_search", "health_check", "json_formatter", "memory_history", "memory_search",
    "network_info", "notification_reader", "observer_recall", "password_generator",
    "projects", "system", "time", "translate", "weather", "web_fetch", "web_search",
})

CREW_TOOL = "run_crew"
PROJECT_TOOL = "start_project"
IMAGE_TOOL = "create_image"
VIBE_TOOL = "build_app"
PAGE_TOOL = "show_page"

# Functions Auto does not run, and the page that has them: where, link, what the model reads.
PAGES = {
    "models": ("Settings > Language model", "/#settings", "change, download or serve the AI model CODEC runs on"),
    "compare": ("Chat, in the menu under a reply (Compare models)", "/chat", "compare the answers of two AI models"),
    "skills": ("the Skills page", "/#skills", "create, approve or switch off a CODEC skill or plugin"),
    "connectors": ("Chat: type @ and pick the server", "/chat", "use a connected MCP server"),
}

SYSTEM_PROMPT = (
    "You are CODEC's router. Decide how to handle the owner's latest message.\n"
    "- When the owner asks CODEC to do something on this Mac or in their accounts (play, pause, turn on "
    "or off, dim, set, remind, add, save, open, read, check, find, send, draft), call the one tool that "
    "does it. Write `task` as a short command that keeps the owner's own words, names and numbers. Never "
    "ask back: the tool does that.\n"
    "- Call run_crew only for a long research, writing or report job that matches one of its crews.\n"
    "- Call start_project only when the owner asks for a project of many steps that runs for a long time.\n"
    "- Call create_image only when the owner wants a picture made or a photo changed. A question about a "
    "photo is ANSWER.\n"
    "- Call build_app only when the owner wants code written or changed: a web page, a small app, a game, a "
    "script. A question about code is ANSWER.\n"
    "- Call show_page only for the functions it lists.\n"
    "- [Attached: ...] names files that go along with the message. The tools cannot read them: to read, sum up, "
    "translate or check them is ANSWER.\n"
    "- For general knowledge, conversation, explanations, advice, opinions and writing, and anything the "
    "tools do not do, call no tool and reply with the single word ANSWER."
)

_STOP = frozenset((
    "the and for with that this from what when where which your you are can could would should will "
    "have has had was were been please about into then than them they their there here just like want "
    "need make some any all get got let its it's our out how why who also very really my me "
    "show tell give find check do does did not now today codec mac".split()))
_WORD = re.compile(r"[a-z0-9]{3,}")
_URL = re.compile(r"https?://", re.IGNORECASE)
# Trigger phrases that also open ordinary questions ("what does a contract need?" is no translation): alone, they
# do not skip the model.
WEAK_TRIGGERS = frozenset({"what does"})
_TOOL_NAME_BAD = re.compile(r"[^A-Za-z0-9_-]")


@dataclass
class Decision:
    kind: str                      # answer | skill | crew | project | image | vibe | page
    name: str = ""                 # skill, crew or page name; "" for the others
    label: str = ""                # what the page shows ("weather", "crew deep_research", ...)
    task: str = ""                 # the skill task, crew topic, project description, image prompt or Vibe goal
    title: str = ""                # project or Vibe title
    args: Dict[str, str] = field(default_factory=dict)   # crew arguments; a page's link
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
    left out) and AUTO_EXTRA_SKILLS, without the web skills when the Web switch is off (R-01, S-07)."""
    from routes.palette import auto_extra_skills, pickable_skills
    names = (set(pickable_skills()) | auto_extra_skills()) - NEVER_ROUTED
    if not web:
        names -= WEB_SKILLS
    return sorted(names)


def native_tools() -> set:
    """The tools besides skills, crews and Projects that this Mac can run now."""
    out = {PAGE_TOOL}
    try:
        import codec_image
        if not codec_image.unavailable_reason():
            out.add(IMAGE_TOOL)
    except Exception as e:
        log.warning("auto router: images unavailable: %s", type(e).__name__)
    try:
        import codec_vibe_agent
        import codec_vibe_projects
        if codec_vibe_projects.enabled() and codec_vibe_agent.enabled():
            out.add(VIBE_TOOL)
    except Exception as e:
        log.warning("auto router: Vibe unavailable: %s", type(e).__name__)
    return out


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


def _tool(name: str, description: str, props: Dict[str, Any]) -> Dict[str, Any]:
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": props, "required": list(props)}}}


def build_tools(skills: List[str], crew_map: Dict[str, Dict[str, Any]], native: set) -> List[Dict[str, Any]]:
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
    if IMAGE_TOOL in native:
        tools.append(_tool(IMAGE_TOOL, "Make a picture, drawing, logo or illustration, or change an attached photo.", {
            "prompt": {"type": "string", "description": "What the picture shows, with every detail the owner gave"}}))
    if VIBE_TOOL in native:
        tools.append(_tool(VIBE_TOOL, "Write or change code: a web page, a small app, a game, a script.", {
            "title": {"type": "string", "description": "Short name of the app"},
            "goal": {"type": "string", "description": "What to build, with every detail the owner gave"}}))
    if PAGE_TOOL in native:
        lines = "; ".join(f"{n}: {what}" for n, (_where, _href, what) in PAGES.items())
        tools.append(_tool(PAGE_TOOL, "Show the owner the page for a function you cannot run yourself. " + lines, {
            "page": {"type": "string", "enum": list(PAGES)}}))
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
    messages = [{"role": "system", "content": codec_words.here(SYSTEM_PROMPT)}] + history + [{"role": "user", "content": text}]
    for _ in range(2):
        calls, said = None, ""
        for item in _llm_stream(messages, base_url=base, model=model, api_key=key, max_tokens=MAX_TOKENS,
                                temperature=0.1, timeout=TIMEOUT_S, thinking=plan, tools=tools,
                                error_sentinel=True):
            if item is codec_llm.STREAM_ERROR:
                raise RuntimeError("model stream failed")
            if isinstance(item, codec_llm.ToolCalls):
                calls = item
            elif isinstance(item, str):
                said += item
                if len(said) > MAX_SAID_CHARS:   # it is writing the answer itself: the chat does that
                    break
        for c in calls or []:
            if isinstance(c, dict) and c.get("name") and isinstance(c.get("arguments"), dict):
                return c
        if len(said) > MAX_SAID_CHARS or "ANSWER" in said:
            return None
        # "I'll start that for you." and no call: neither a tool nor ANSWER, so ask once more
    return None


# ── decision ────────────────────────────────────────────────────────────────

def _clip(s: Any, n: int = MAX_TASK_CHARS) -> str:
    return " ".join(str(s or "").split())[:n]


def _lines(s: Any) -> str:
    """Capped, with its line breaks: a file's content, a message or a build goal needs them."""
    return str(s or "").strip()[:MAX_TASK_CHARS]


def skill_decision(name: str, task: str, short: List[str], source: str) -> Decision:
    return Decision(kind="skill", name=name, label=name, task=_lines(task), approval=approval_for(name),
                    shortlist=short, source=source)


def from_call(call: Dict[str, Any], text: str, short: List[str],
              crew_map: Dict[str, Dict[str, Any]], native: set) -> Decision:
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
    if name == IMAGE_TOOL and name in native:
        return Decision(kind="image", label="Create image", task=_clip(args.get("prompt") or text),
                        approval="confirm", shortlist=short, source="model")
    if name == VIBE_TOOL and name in native:
        return Decision(kind="vibe", label="Vibe", title=_clip(args.get("title") or text, 80),
                        task=_lines(args.get("goal") or text), approval="confirm", shortlist=short, source="model")
    if name == PAGE_TOOL and args.get("page") in PAGES:
        where, href, _what = PAGES[args["page"]]
        return Decision(kind="page", name=args["page"], label=where, args={"href": href}, shortlist=short,
                        source="model")
    return Decision(kind="answer", label="CODEC", shortlist=short, source="model")


def trigger_matches(text: str, allowed: set) -> List[str]:
    """The allowed skills whose trigger reads as a command in the text (S-08), in match order."""
    from codec_dispatch import check_skill
    hit = check_skill(text, commands_only=True)
    if not hit:
        return []
    return [n for n in (hit.get("_all_matches") or [hit.get("name")]) if n in allowed]


def _only_weak(text: str, name: str) -> bool:
    found = {t.lower() for t in (_registry().get_triggers(name) or []) if _has_phrase(text.lower(), t)}
    return bool(found) and found <= WEAK_TRIGGERS


def file_names(files: Any) -> List[str]:
    """The attached files' names for the model: at most MAX_FILES, one line each, no brackets."""
    names = [_clip(re.sub(r"[\[\]\x00-\x1f]", " ", f), MAX_FILE_NAME_CHARS)
             for f in (files if isinstance(files, list) else []) if isinstance(f, str)]
    return [n for n in names if n][:MAX_FILES]


def route(text: str, history: Any = None, web: bool = False, cfg: Optional[Dict[str, Any]] = None,
          files: Any = None, asked: bool = False) -> Decision:
    """`files`: names of the attached files. `asked`: they all went with an earlier message, so a skill may be meant."""
    text = (text or "").strip()[:MAX_TEXT_CHARS]
    if cfg is None:
        from codec_config import load_config
        cfg = load_config()
    turns, names = _clean_history(history), file_names(files)
    allowed = [] if names and not asked else [n for n in candidate_skills(web) if not (names and n in TEXT_SKILLS)]
    if not any(_URL.search(t) for t in [text] + [m["content"] for m in turns]):
        allowed = [n for n in allowed if n != "web_fetch"]   # nothing to open without an address
    if _URL.search(text):
        # the address is here, not on the clipboard, and web_fetch is the skill that reads it
        allowed = [n for n in allowed if n != "clipboard_url_fetch"]
    try:
        hits = trigger_matches(text, set(allowed)) if allowed else []
    except Exception as e:
        log.warning("auto router: trigger match failed: %s", type(e).__name__)
        hits = []
    if len(hits) == 1 and approval_for(hits[0]) == "none" and not names and not _only_weak(text, hits[0]):   # one clear read-only command: no model call
        return skill_decision(hits[0], text, hits, "trigger")
    # a trigger on a skill that acts, or several triggers: the model chooses, those skills first on its list
    first = hits + [n for n in ("web_fetch",) if n in allowed and n not in hits and _URL.search(text)]
    short = (first + [n for n in shortlist(text, allowed) if n not in first])[:SHORTLIST_SIZE]
    crew_map, native = crews(), native_tools()
    said = f"{text}\n\n[Attached: {', '.join(names)}]" if names else text
    try:
        call = ask_model(said, turns, build_tools(short, crew_map, native), cfg)
    except Exception as e:
        log.warning("auto router: model call failed: %s", type(e).__name__)
        return Decision(kind="answer", label="CODEC", shortlist=short, source="fallback")
    if call is None:
        return Decision(kind="answer", label="CODEC", shortlist=short, source="model")
    return from_call(call, text, short, crew_map, native)


def route_timed(text: str, history: Any = None, web: bool = False, files: Any = None, asked: bool = False) -> tuple:
    t0 = time.monotonic()
    d = route(text, history, web, files=files, asked=asked)
    return d, int((time.monotonic() - t0) * 1000)
