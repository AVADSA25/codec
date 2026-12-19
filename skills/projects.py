"""CODEC Skill: Projects — what the owner's projects are, read from their handover files.

Read only (docs/PROJECT-KNOWLEDGE-DESIGN.md): folders come from config.json `projects`
(`roots`: folders whose sub-folders are projects, `_Group` folders one level deeper,
`_Archive`, hidden folders and git worktrees left out; `boards`: name -> one Markdown file). Files are
only opened for reading, links are skipped, nothing is run. Never over MCP.
"""
SKILL_NAME = "projects"
SKILL_DESCRIPTION = ("List the owner's projects, or tell about one (what it is, what was built, how it runs), "
                     "read from each project's HANDOVER file. Read only.")
SKILL_MCP_EXPOSE = False
SKILL_TRIGGERS = [
    "my projects", "list projects", "list my projects", "show my projects", "what projects",
    "which projects", "tell me about project", "tell me about the project", "about the project",
    "status of project", "status of the project", "project handover",
]

import difflib
import json
import os
import re
import time

MAX_PROJECTS = 200
MAX_LIST = 120
MAX_BYTES = 256 * 1024
DETAIL_LINES = 60
DETAIL_CHARS = 4000

_LIST_WORDS = ("list", "my projects", "what projects", "which projects")
_FILLER = {"tell", "me", "about", "the", "project", "projects", "status", "of", "handover", "my", "what",
           "is", "how", "does", "do", "run", "runs", "codec", "please", "on", "a", "an", "with"}


def _settings():
    try:
        from codec_config_path import config_path
        with open(config_path()) as f:
            p = json.load(f).get("projects") or {}
        roots, boards = p.get("roots"), p.get("boards")
    except (OSError, ValueError, AttributeError, ImportError):
        return [], {}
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
        if n.startswith(".") or os.path.islink(path) or not os.path.isdir(path):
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
        for name, path in _dirs(os.path.realpath(os.path.expanduser(root))):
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
    out += [(k, os.path.expanduser(v)) for k, v in boards.items()]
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
    return "~" + path[len(h):] if path == h or path.startswith(h + os.sep) else path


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


def pick(task, projects):
    """The project the request names: the longest name whose words all appear, else a close match."""
    words = _words(task)
    hits = [(len(_words(n)), n, p) for n, p in projects if _words(n) and
            any(words[i:i + len(_words(n))] == _words(n) for i in range(len(words)))]
    if hits:
        _, n, p = max(hits)
        return n, p
    rest = " ".join(w for w in words if w not in _FILLER)
    if not rest:
        return None
    by_key = {" ".join(_words(n)): (n, p) for n, p in projects}
    close = difflib.get_close_matches(rest, list(by_key), n=1, cutoff=0.6)
    return by_key[close[0]] if close else None


def run(task, app="", ctx=""):
    projects = discover()
    if not projects:
        return "No project folders are set up yet (config.json: projects.roots)."
    chosen = pick(task or "", projects)
    if chosen and not any(w in (task or "").lower() for w in _LIST_WORDS):
        name, path = chosen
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
    rows = []
    for name, path in projects[:MAX_LIST]:
        hf = handover_file(path)
        s = summary(_read(hf), name) if hf else "no handover file"
        rows.append(f"- {name}: {s}" if s else f"- {name}")
    tail = f"\n(and {len(projects) - MAX_LIST} more)" if len(projects) > MAX_LIST else ""
    return f"{len(projects)} projects:\n" + "\n".join(rows) + tail + "\nName one to hear more about it."
