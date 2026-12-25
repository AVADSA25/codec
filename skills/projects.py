"""CODEC Skill: Projects — what the owner's projects are, read from their handover files and notes.

Read only (docs/PROJECT-KNOWLEDGE-DESIGN.md, docs/PROJECT-SEARCH-DESIGN.md): folders come from config.json
`projects` (`roots`: folders whose sub-folders are projects, `_Group` folders one level deeper, `_Archive`,
hidden folders and git worktrees left out; `boards`: name -> one Markdown file; `notes`: notes folders;
`map`: the vault map tying a name to its note, folders and handovers; `exclude`: names never read). Search,
ask and read go through the local index (codec_project_index). An answer is written only by the local
model; with chat on a cloud model the skill shows the matches instead. Files are only opened for reading,
links are skipped, nothing is run. Never over MCP, never on the bridges.
"""
SKILL_NAME = "projects"
SKILL_DESCRIPTION = ("List the owner's projects, tell about one, search every project's Markdown files and "
                     "notes, answer a question from them, or read one file in parts. Read only.")
SKILL_MCP_EXPOSE = False
SKILL_TRIGGERS = [
    "my projects", "list projects", "list my projects", "show my projects", "what projects",
    "which projects", "tell me about project", "tell me about the project", "about the project",
    "status of project", "status of the project", "project handover",
    "search my projects", "search the projects", "search projects", "search my vault", "search the vault",
    "find in my projects", "in my projects", "from my projects", "in the vault", "where did i write",
    "where did we write", "ask my projects", "check in project", "check the project", "read the handover",
    "read handover", "read the project",
]

import difflib
import json
import os
import re
import time

import codec_portable
import codec_project_index as idx
import codec_winpaths
import codec_words

MAX_PROJECTS = 200
MAX_LIST = 120
MAX_BYTES = 256 * 1024
DETAIL_LINES = 60
DETAIL_CHARS = 4000
PART_CHARS = 4000
SEARCH_HITS = 8
ASK_CHUNKS = 6
ANSWER_TOKENS = 600
BUILDING = "Building the project index for the first time; ask again in a minute."

_LIST_WORDS = ("list", "my projects", "what projects", "which projects")
_FILLER = {"tell", "me", "about", "the", "project", "projects", "status", "of", "handover", "my", "what",
           "is", "how", "does", "do", "run", "runs", "codec", "please", "on", "a", "an", "with"}


def _config():
    try:
        from codec_config_path import config_path
        with open(config_path()) as f:
            cfg = json.load(f)
        return cfg if isinstance(cfg, dict) else {}
    except (OSError, ValueError, ImportError):
        return {}


def _projects_cfg(cfg=None):
    p = (cfg if cfg is not None else _config()).get("projects")
    return p if isinstance(p, dict) else {}


def _strs(v):
    return [x for x in v if isinstance(x, str) and x.strip()] if isinstance(v, list) else []


def _settings():
    p = _projects_cfg()
    roots, boards = p.get("roots"), p.get("boards")
    roots = [r for r in roots if isinstance(r, str) and r.strip()] if isinstance(roots, list) else []
    boards = {k: v for k, v in boards.items() if isinstance(k, str) and isinstance(v, str)} \
        if isinstance(boards, dict) else {}
    return roots, boards


def _dirs(folder):
    try:
        names = sorted(os.listdir(folder), key=str.lower)
    except OSError:
        return []
    out = []
    for n in names:
        path = os.path.join(folder, n)
        if n.startswith(".") or codec_portable.is_link(path) or not os.path.isdir(path):
            continue
        if os.path.isfile(os.path.join(path, ".git")):  # a git worktree: a working copy, not a project
            continue
        out.append((n, path))
    return out


def discover():
    """[(display name, folder or board file)], sorted by name."""
    roots, boards = _settings()
    found = []
    for root in roots:
        for name, path in _dirs(os.path.realpath(codec_winpaths.expand(root))):
            if name.startswith("_"):
                if name.lower() != "_archive":
                    found += [(sub, sp, name) for sub, sp in _dirs(path)]
            else:
                found.append((name, path, ""))
            if len(found) >= MAX_PROJECTS:
                break
    found = found[:MAX_PROJECTS]
    seen = {}
    for name, _p, _g in found:
        seen[name.lower()] = seen.get(name.lower(), 0) + 1
    out = [(f"{n} ({g})" if g and seen[n.lower()] > 1 else n, p) for n, p, g in found]
    out += [(k, codec_winpaths.expand(v)) for k, v in boards.items()]
    return sorted(out, key=lambda x: x[0].lower())


def handover_file(folder):
    if os.path.isfile(folder):
        return folder
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return None
    files = [n for n in names
             if os.path.isfile(os.path.join(folder, n)) and not os.path.islink(os.path.join(folder, n))]
    picks = (lambda n: n == "HANDOVER.md",
             lambda n: n.upper().startswith("HANDOVER") and n.lower().endswith(".md"),
             lambda n: n.upper().endswith("-NOW.MD"),
             lambda n: n.upper() == "README.MD")
    for pick in picks:
        for n in files:
            if pick(n):
                return os.path.join(folder, n)
    return None


def _read(path):
    try:
        with open(path, "rb") as f:
            return f.read(MAX_BYTES).decode("utf-8", "replace")
    except OSError:
        return ""


def _plain(line):
    return re.sub(r"[*_`#>]+", "", line).strip(" -:\t")


def summary(text, name=""):
    """One line: the 'What it is' line, else the first heading with content, else the first plain line."""
    lines = text.splitlines()
    for ln in lines:
        m = re.match(r"^[\s>*-]*\**what it is\**\s*:?\**\s*:?\s*(.+)$", ln, re.I)
        if m and _plain(m.group(1)):
            return _plain(m.group(1))[:160]
    for ln in lines:
        if ln.startswith("#"):
            t = re.sub(r"\bhandover(\s+document)?\b", "", _plain(ln), flags=re.I).strip(" -—–:")
            if t and t.lower() not in ("handover", name.lower()):
                return t[:160]
            break
    for ln in lines:
        t = _plain(ln)
        if t and not ln.startswith("#"):
            return t[:160]
    return ""


def _home(path):
    h = os.path.expanduser("~")
    short = "~" + path[len(h):] if path == h or path.startswith(h + os.sep) else path
    return short.replace("\\", "/") if codec_portable.WINDOWS else short


def _last_change(path):
    try:
        if os.path.isfile(path):
            return os.path.getmtime(path)
        return max([os.path.getmtime(path)] +
                   [os.path.getmtime(os.path.join(path, n)) for n in os.listdir(path)[:500]
                    if not os.path.islink(os.path.join(path, n))])
    except OSError:
        return None


def _words(s):
    return re.findall(r"[a-z0-9]+", s.lower())


def pick(task, projects, close=True):
    """The project the request names: the longest name whose words all appear, else (close) a close match."""
    words = _words(task)
    hits = [(len(_words(n)), n, p) for n, p in projects if _words(n) and
            any(words[i:i + len(_words(n))] == _words(n) for i in range(len(words)))]
    if hits:
        _, n, p = max(hits)
        return n, p
    if not close:
        return None
    rest = " ".join(w for w in words if w not in _FILLER)
    if not rest:
        return None
    by_key = {" ".join(_words(n)): (n, p) for n, p in projects}
    close = difflib.get_close_matches(rest, list(by_key), n=1, cutoff=0.6)
    return by_key[close[0]] if close else None


# ── Notes, the vault map and the index (docs/PROJECT-SEARCH-DESIGN.md) ────────

_READ_RE = re.compile(r"^\W*(?:please\s+)?(?:read|open)\b|\bpart\s+\d+\b", re.I)
_SEARCH_RE = re.compile(r"\b(?:search|find|look\s+up|where\s+did\s+(?:i|we))\b", re.I)
_ASK_RE = re.compile(r"\b(?:ask\s+my\s+projects|check\s+(?:in\s+)?(?:the\s+)?project)\b", re.I)
_TELL_RE = re.compile(r"\b(?:tell\s+me\s+about|status\s+of|about\s+the\s+project|project\s+handover)\b", re.I)
_PATH_RE = re.compile(r"(~?/\S+)")
# a folder name there often has a space in it, so up to the ".md" of the only files that are read
_WINDOWS_PATH_RE = re.compile(r"((?:~|\b[a-z]:|(?<![^\s\"'`(]))[\\/](?=\S)(?:.*?\.md(?![\\/\w]|[.:][\w:])|\S*))", re.I)
_READ_FILLER = {"read", "open", "please", "the", "a", "my", "me", "in", "of", "from", "project", "projects", "file",
                "part", "show", "codec", "note", "notes", "vault"}
_SYSTEM = ("Answer the owner's question from the project file excerpts below and nothing else. Use at most 120 "
           "words. After each fact, name the file it came from in brackets. When excerpts disagree, the newest Date "
           "is right: answer from it and name that date. If the excerpts do not answer the question, reply exactly: "
           "Not in the files.")


def _map(p, notes):
    """[{name, titles, note, paths, handover}] from the vault map file, or []."""
    path = p.get("map")
    if not isinstance(path, str) or not path.strip():
        return []
    try:
        with open(codec_winpaths.expand(path)) as f:
            raw = json.load(f).get("projects")
    except (OSError, ValueError, AttributeError):
        return []
    out = []
    for e in raw if isinstance(raw, list) else []:
        if not isinstance(e, dict) or not isinstance(e.get("name"), str) or not e["name"].strip():
            continue
        note = e.get("note") if isinstance(e.get("note"), str) else ""
        found = ""
        if note:
            tries = [note] if note.startswith("~") or os.path.isabs(note) else [os.path.join(n, note) for n in notes]
            found = next((codec_winpaths.expand(t) for t in tries if os.path.isfile(codec_winpaths.expand(t))), "")
        out.append({"name": e["name"], "titles": _strs(e.get("titles")), "note": found,
                    "paths": [os.path.realpath(codec_winpaths.expand(x)) for x in _strs(e.get("paths"))],
                    "handover": [codec_winpaths.expand(x) for x in _strs(e.get("handover"))]})
    return out


def _sources(notes, projects, mapping):
    src = [(n, path, "project") for n, path in projects]
    src += [("Notes", n, "notes") for n in notes]
    src += [(e["name"], h, "board") for e in mapping for h in e["handover"] if os.path.isfile(h)]
    return src


def _cands(projects, mapping):
    return ([(t, ("map", i)) for i, e in enumerate(mapping) for t in [e["name"]] + e["titles"]]
            + [(n, ("dir", path)) for n, path in projects])


def _resolve(choice, projects, mapping):
    """(display name, folder or board file, map entry or None) for a pick() over _cands()."""
    name, (kind, val) = choice
    if kind == "map":
        e = mapping[val]
        return e["name"], next((x for x in e["paths"] if os.path.isdir(x)), None), e
    return name, val, next((m for m in mapping if os.path.realpath(val) in m["paths"]), None)


def _prefixes(folder, entry):
    out = []
    for x in ([folder] if folder else []) + (entry["paths"] + entry["handover"] if entry else []):
        r = os.path.realpath(os.path.expanduser(x))
        out.append(r + os.sep if os.path.isdir(r) else r)
    if entry and entry["note"]:
        out.append(os.path.realpath(os.path.dirname(entry["note"])) + os.sep)
    return list(dict.fromkeys(out))


def _handover(folder, entry):
    for h in entry["handover"] if entry else []:
        if os.path.isfile(h):
            return h
    for x in ([folder] if folder else []) + (entry["paths"] if entry else []):
        hf = handover_file(x) if os.path.exists(x) else None
        if hf:
            return hf
    return None


def _key_facts(text):
    if text.startswith("---\n") and "\n---" in text[4:]:
        text = text[text.index("\n---", 4) + 4:]
    m = re.search(r"^##\s+Key facts\b[^\n]*$(.*?)(?=^##\s|\Z)", text, re.M | re.S | re.I)
    body = m.group(1) if m else "\n".join(text.strip().splitlines()[:DETAIL_LINES])
    return body.strip()[:DETAIL_CHARS // 2]


def _hit_line(h):
    project, path, heading, snip, _body, day = h
    return (f"- {project}: {_home(path)}" + (f" > {heading}" if heading else "") + (f" ({day})" if day else "")
            + f"\n  {' '.join(snip.split())[:200]}")


def _parts(text):
    out = []
    while text:
        cut = len(text) if len(text) <= PART_CHARS else (text.rfind("\n", PART_CHARS // 2, PART_CHARS) + 1
                                                          or PART_CHARS)
        out.append(text[:cut])
        text = text[cut:]
    return out or [""]


def _match_file(rest, files):
    def stem(p):
        return _words(os.path.splitext(os.path.basename(p))[0])
    full = [p for p in files if all(w in stem(p) for w in rest)]
    if full:
        return min(full, key=lambda p: (len(stem(p)), p))
    keys = {}
    for p in files:
        keys.setdefault(" ".join(stem(p)), p)
    close = difflib.get_close_matches(" ".join(rest), list(keys), n=1, cutoff=0.6)
    return keys[close[0]] if close else None


def _answer(task, hits, cfg):
    """(why the matches are shown instead, answer). Only the model on this Mac writes an answer."""
    import codec_cloud_models as ccm
    if ccm.active_entry(cfg) is not None:
        return codec_words.here("Chat is on a cloud model, so the project files stay on this Mac. The matches:"), ""
    base = cfg.get("llm_base_url") or ccm.DEFAULT_LOCAL_BASE_URL
    if not ccm.is_local_url(base):
        return codec_words.here("Chat is not on this Mac's model, so the project files stay here. The matches:"), ""
    model = cfg.get("llm_model") or ""
    if not model:
        import codec_models
        model = codec_models.DEFAULT_MODEL
    import codec_fence
    import codec_llm
    excerpts = "\n\n".join(codec_fence.fence(f"File: {_home(path)}\nDate: {day}\nSection: {head}\n{body}",
                                              "Project file excerpt") for _p, path, head, _s, body, day in hits)
    msgs = [{"role": "system", "content": _SYSTEM}, {"role": "user", "content": f"Question: {task}\n\n{excerpts}"}]
    plan = None
    try:
        import codec_thinking
        plan = codec_thinking.plan("chat_fast", model, cfg, answer_tokens=ANSWER_TOKENS)
    except Exception:
        pass
    try:
        text = codec_llm.call(msgs, base_url=base, model=model, max_tokens=ANSWER_TOKENS, temperature=0.2,
                              timeout=90, raise_on_error=True, thinking=plan)
    except Exception:
        return "The local model did not answer. The matches:", ""
    text = (text or "").strip()
    return ("", text) if text else ("The local model gave no answer. The matches:", "")


def _find(task, projects, mapping, sources, exclude, ask, cfg):
    meta = {"kind": "ask" if ask else "search", "hits": 0, "chunks": 0, "answered_locally": False}
    if idx.ensure_fresh(sources, exclude) is None:
        return BUILDING, meta
    choice = pick(task, _cands(projects, mapping), close=False)
    drop = set(_words(choice[0])) if choice else set()
    query = " ".join(w for w in _words(task) if w not in drop)
    if not idx.terms(query):
        return "Say what to look for, for example: search my projects for the invoice template.", meta
    limit, note, hits = ASK_CHUNKS if ask else SEARCH_HITS, "", []
    if choice:
        name, folder, entry = _resolve(choice, projects, mapping)
        hits = idx.search(query, _prefixes(folder, entry), limit)
        note = "" if hits else f"Nothing in {name}; matches in the other projects:\n"
        if ask:  # the newest word on a project is often in a shared file (decisions, another handover)
            merged = {}
            for h in hits[:limit // 2] + idx.search(task, None, limit) + hits[limit // 2:]:
                merged.setdefault((h[1], h[4]), h)
            hits = list(merged.values())[:limit]
    hits = hits or idx.search(query, None, limit)
    meta["hits"] = len(hits)
    if not hits:
        return "Nothing in the project files matches that.", meta
    listing = (note if hits else "") + "\n".join(_hit_line(h) for h in hits)
    if not ask:
        return f"{len(hits)} matches:\n{listing}", meta
    why, answer = _answer(task, hits, cfg)
    if why:
        return f"{why}\n{listing}", meta
    meta.update(chunks=len(hits), answered_locally=True)
    return answer + "\n\nFrom: " + ", ".join(dict.fromkeys(_home(h[1]) for h in hits)), meta


def _read_file(task, projects, mapping, sources, exclude):
    meta = {"kind": "read", "hits": 0, "chunks": 0, "answered_locally": False}
    m = re.search(r"\bpart\s+(\d+)\b", task, re.I)
    part = max(1, int(m.group(1))) if m else 1
    explicit = (_WINDOWS_PATH_RE if codec_portable.WINDOWS else _PATH_RE).search(task)
    if explicit:
        path = explicit.group(1)
    else:
        choice = pick(task, _cands(projects, mapping))
        if not choice:
            return "Name the project, for example: read the alpha handover.", meta
        name, folder, entry = _resolve(choice, projects, mapping)
        rest = [w for w in _words(task) if w not in set(_words(choice[0])) | _READ_FILLER and not w.isdigit()]
        if not rest or "handover" in rest:
            path = _handover(folder, entry)
            if not path:
                return f"{name}: no handover file.", meta
        else:
            if idx.ensure_fresh(sources, exclude) is None:
                return BUILDING, meta
            path = _match_file(rest, idx.files_under(_prefixes(folder, entry)))
            if not path:
                return f"No file like that in {name}.", meta
    # a typed network path is refused as text: a look at it would sign in to that computer
    if (explicit and codec_portable.WINDOWS and codec_winpaths.problem(path)) or not idx.readable(path, sources, exclude):
        return "That is not a Markdown file in your projects or notes, so CODEC does not read it.", meta
    real = os.path.realpath(codec_winpaths.expand(path))
    try:
        with open(real, "rb") as f:
            text = f.read(idx.MAX_FILE_BYTES).decode("utf-8", "replace")
    except OSError:
        return "That file could not be read.", meta
    parts = _parts(text)
    if part > len(parts):
        return f"{_home(real)} has {len(parts)} part{'s' if len(parts) > 1 else ''}.", meta
    meta["hits"] = 1
    more = f"\n\n(Ask for part {part + 1} of this file for more.)" if part < len(parts) else ""
    return f"{_home(real)} (part {part} of {len(parts)}):\n\n{parts[part - 1].rstrip()}{more}", meta


def _tell(name, path, entry):
    if entry is None:
        hf = handover_file(path)
        when = _last_change(path)
        head = f"{name}: {_home(path)}" + (f", last change {time.strftime('%Y-%m-%d', time.localtime(when))}"
                                           if when else "") + "."
        if not hf:
            return head + "\nNo handover file in this folder."
        lines = _read(hf).splitlines()
        body = "\n".join(lines[:DETAIL_LINES])[:DETAIL_CHARS].rstrip()
        more = "\n(More in " + os.path.basename(hf) + ".)" if len(lines) > DETAIL_LINES or len(body) >= DETAIL_CHARS else ""
        return f"{head}\n\n{body}{more}"
    parts = []
    if entry["note"]:
        parts.append(f"From {os.path.basename(entry['note'])}:\n{_key_facts(_read(entry['note']))}")
    hf = _handover(path, entry)
    if hf:
        lines = _read(hf).splitlines()
        parts.append(f"From {_home(hf)}:\n" + "\n".join(lines[:DETAIL_LINES]).rstrip())
    head = f"{entry['name']}: {_home(path)}." if path else f"{entry['name']}."
    body = "\n\n".join(parts)[:DETAIL_CHARS].rstrip() or "No note or handover file found."
    return f"{head}\n\n{body}"


def _run(task):
    cfg = _config()
    p = _projects_cfg(cfg)
    projects = discover()
    notes = _strs(p.get("notes"))
    meta = {"kind": "none", "hits": 0, "chunks": 0, "answered_locally": False}
    if not projects and not notes:
        return "No project folders are set up yet (config.json: projects.roots).", meta
    mapping = _map(p, notes)
    exclude = _strs(p.get("exclude"))
    sources = _sources(notes, projects, mapping)
    low = task.lower()
    listing = any(w in low for w in _LIST_WORDS)
    if _READ_RE.search(task):
        return _read_file(task, projects, mapping, sources, exclude)
    if _SEARCH_RE.search(task) or _ASK_RE.search(task) or ("?" in task and not _TELL_RE.search(task) and not listing):
        return _find(task, projects, mapping, sources, exclude, not _SEARCH_RE.search(task), cfg)
    chosen = pick(task, _cands(projects, mapping))
    if chosen and not listing:
        meta["kind"] = "tell"
        return _tell(*_resolve(chosen, projects, mapping)), meta
    meta["kind"] = "list"
    if not projects:
        return "No project folders are set up yet (config.json: projects.roots).", meta
    rows = []
    for name, path in projects[:MAX_LIST]:
        hf = handover_file(path)
        s = summary(_read(hf), name) if hf else "no handover file"
        rows.append(f"- {name}: {s}" if s else f"- {name}")
    tail = f"\n(and {len(projects) - MAX_LIST} more)" if len(projects) > MAX_LIST else ""
    return f"{len(projects)} projects:\n" + "\n".join(rows) + tail + "\nName one to hear more about it.", meta


def run(task, app="", ctx=""):
    t0 = time.monotonic()
    out, meta = _run(task or "")
    idx.audit_line("project_search", (time.monotonic() - t0) * 1000, meta)
    return out
