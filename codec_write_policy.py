"""CODEC write policy: the folders an AI-driven file write may touch (P-006).

Owner decision D-17 (29 Oct 2026): "file writes only in Documents, Desktop,
Downloads, Projects, codec-workspace and /tmp". Used by the file_write skill,
the chat "save file" route (routes/upload.py) and the crew file_write tool
(codec_agents.py). Each caller keeps its own blocklist as a second check.

Everything outside ALLOWED_ROOTS is refused: the repo, ~/.claude (hooks),
~/Library/LaunchAgents, ~/.cloudflared, ~/.codec, dotfiles such as ~/.gitconfig.
Inside the allowed roots, files that something on this Mac runs by itself are
refused too: the Obsidian vault's _system folder (launchd runs scripts from
there) and any target ending in .sh, .mjs, .command or .plist.

The owner's projects (config.json `projects.roots`, docs/PROJECT-KNOWLEDGE-DESIGN.md) are
read by the `projects` skill and never written: a target inside one is refused, except
CODEC's own workspace (~/codec-workspace), which may sit inside a projects folder.

The folder CODEC runs from is refused always, whatever the settings say. Every refusal ignores
letter case: a Mac opens ~/documents/x and ~/Documents/x as the same file.

On Windows one file has many names, so the text of a path is judged first (`typed_problem`) and only then looked up.
The folders are the real Documents, Desktop and Downloads (OneDrive may hold them), ~/Projects and ~/codec-workspace;
there is no shared /tmp. What Windows runs on a double click is refused next to the types above, and so are CODEC's own
state, keys, the system and other programs' files (`blocked_place`), whatever link leads there.
docs/WINDOWS-PORT-DESIGN.md, section 6.
"""
import json
import os
import re
import unicodedata

import codec_portable
import codec_winpaths
import codec_words
from codec_config_path import config_path

ALLOWED_ROOTS = [
    "~/Documents", "~/Desktop", "~/Downloads", "~/Projects",
    "~/codec-workspace", "/tmp",
]
REFUSED_INSIDE = ["~/Documents/Claude/Obsidian/_system"]
REFUSED_SUFFIXES = (".sh", ".mjs", ".command", ".plist")

ALLOWED_TEXT = "Documents, Desktop, Downloads, Projects, codec-workspace and /tmp"

# Windows only. PowerShell runs the profiles and loads the modules it finds in these folders by itself.
WINDOWS_REFUSED_INSIDE = ["~/Documents/WindowsPowerShell", "~/Documents/PowerShell"]
WINDOWS_ALLOWED_TEXT = "Documents, Desktop, Downloads, Projects and codec-workspace"
# Keys and sign-ins that a link may have moved out of the home folder; in it, blocked_place has every name with a dot.
_WINDOWS_SECRET = ("~/.codec", "~/.ssh", "~/.aws", "~/.gnupg", "~/.kube", "~/.gcloud", "~/.docker", "~/.azure",
                   "~/.config", "~/.password-store", "~/_netrc")
# Next to codec_winpaths.RUNS_WHEN_OPENED: files that a program Windows starts for them, or one that finds them in
# Documents or beside itself, acts on.
_WINDOWS_ACTED_ON = (
    ".wsb", ".searchconnector-ms", ".appcontent-ms", ".osdx", ".vsto", ".exe.config", ".exe.manifest", ".exe.local",
    ".xbap", ".udl", ".pbk", ".diagpkg", ".diagcfg", ".msu", ".ppkg", ".deskthemepack", ".shb", ".shs",
    ".slk", ".iqy", ".oqy", ".rqy", ".dqy", ".odc", ".pyw", ".pyz", ".pyzw", ".ahk", ".rprofile", ".renviron",
    ".rdata",
)

OWN_WORKSPACE = "~/codec-workspace"
OWN_FOLDER = os.path.dirname(os.path.realpath(__file__))
PROJECT_REFUSAL = ("Blocked path: this is inside your projects folder or CODEC's own folder. "
                   "CODEC reads them but never writes to them.")


def _real(p):
    path = codec_winpaths.expand(p)
    if not codec_portable.WINDOWS:
        return os.path.realpath(path)
    try:  # a network share is not looked up: a server that is off takes a minute to say so
        return path if path[:2].replace("/", "\\") == "\\\\" else os.path.realpath(path)
    except OSError:  # a locked drive: with this prefix nothing in there is allowed, and what is blocked stays blocked
        return "\\\\?\\" + path


def _under(path, root):
    return path == root or path.startswith(root + os.sep)


def near(path, root):
    """_under with letter case and Unicode form ignored. For refusals only, never to allow a path."""
    if codec_portable.WINDOWS:  # upper() first: a dotless i or a long s becomes the plain letter it can pass for
        return codec_winpaths.under(path.upper(), root.upper())

    def fold(p):
        return unicodedata.normalize("NFC", p).casefold()
    return _under(fold(path), fold(root))


def typed_problem(path, *, folder=False):
    """Windows: why a path a user or a model typed is refused by its text alone, or "". Always "" on the Mac. Every guard
    asks this before it looks the path up: looking up a network path already signs in on that server. `folder`: the
    path may end in a slash."""
    if not codec_portable.WINDOWS:
        return ""
    text = os.fspath(path)
    why = codec_winpaths.problem(text)
    if not why and text[0] in "\\/":
        why = "The path needs a drive letter, like C:\\Users."
    if not why and not folder and re.search(r"(?:\A|[\\/])\.{0,2}\Z", text):
        why = "The path ends in a slash or in dots, so it names a folder and not a file."
    if not why and re.search(r"%[A-Za-z_][^%\\/]*%", text):
        why = "CODEC does not fill in names between percent signs. Use the full path, or one that starts with ~."
    return f"Blocked path: {why}" if why else ""


def blocked_place(real):
    """Windows: the place `real` (links resolved) lies in that CODEC neither reads nor writes, or "": the system and other
    programs' files, keys, sign-ins, CODEC's own state, every other name in the home folder that starts with a dot, and a link
    nobody can say the end of. Always "" on the Mac, where each caller has its own list."""
    if codec_portable.WINDOWS:
        link = real
        # realpath leaves a link it cannot follow, like one to a server that is off. A share itself is not looked at.
        while link[:2] != "\\\\" and link != os.path.dirname(link):
            if codec_portable.is_link(link):
                return link
            link = os.path.dirname(link)
        for root in (*_WINDOWS_SECRET, *codec_winpaths.blocked_roots()):
            if near(real, _real(root)):
                return _real(root)
        home = _real("~")
        if near(real, home):
            name = codec_winpaths.fold(real)[len(codec_winpaths.fold(home)):].lstrip("\\").split("\\")[0]
            if name.startswith("."):
                return os.path.join(home, name)
    return ""


def in_home(real):
    """Windows: is `real` (links resolved) in the user's folder, or in their Documents, Desktop or Downloads where Windows
    keeps those? This one allows, so it compares exactly."""
    return any(_under(real, _real(r)) for r in ("~", "~/Documents", "~/Desktop", "~/Downloads"))


def _allowed_roots(also):
    """ALLOWED_ROOTS and `also`. On Windows without /tmp, which is a folder of whatever drive CODEC runs on there, and
    without a folder somebody moved to the home folder or above it: it would open everything in there."""
    if not codec_portable.WINDOWS:
        return [*ALLOWED_ROOTS, *also]
    home = _real("~")
    return [r for r in (*ALLOWED_ROOTS, *also) if r != "/tmp" and not near(home, _real(r))]


def _projects_setting(key):
    """Real paths listed in config.json `projects.<key>`; [] when unset or unreadable."""
    try:
        with open(config_path(), encoding="utf-8") as f:
            items = (json.load(f).get("projects") or {}).get(key)
    except (OSError, ValueError, AttributeError):
        return []
    if not isinstance(items, list):
        return []
    return [_real(r) for r in items if isinstance(r, str) and r.strip()]


def project_roots():
    """Real paths of config.json `projects.roots`: the owner's project folders."""
    return _projects_setting("roots")


def in_project(path):
    """True when `path` (symlinks resolved) is inside the folder CODEC runs from, or inside a project root and
    neither CODEC's own workspace nor one of its own output folders (config.json `projects.codec_writes`)."""
    real = _real(path)
    if near(real, OWN_FOLDER):
        return True
    if any(_under(real, w) for w in [_real(OWN_WORKSPACE)] + _projects_setting("codec_writes")):
        return False
    return any(near(real, r) for r in project_roots())


def check_write(path, also=()):
    """Return (True, "") when an AI-driven write to `path` is allowed,
    else (False, reason). Symlinks are resolved first. `also`: more allowed folders."""
    if not path:
        return False, "Empty path."
    refused = typed_problem(path)
    if refused:
        return False, refused
    real = _real(path)
    if not any(_under(real, _real(r)) for r in _allowed_roots(also)):
        if codec_portable.WINDOWS:
            places = WINDOWS_ALLOWED_TEXT + "".join(f", and in {r}" for r in also)
            return False, (f"Writes are allowed only in {places} (got: {real}). Start the path with ~, "
                           "like ~/Documents/note.txt: Windows may keep these folders in OneDrive.")
        return False, f"Writes are allowed only in {ALLOWED_TEXT} (got: {real})."
    for r in REFUSED_INSIDE + (WINDOWS_REFUSED_INSIDE if codec_portable.WINDOWS else []):
        if near(real, _real(r)):
            return False, f"Blocked path: {_real(r)} holds " + codec_words.here("scripts this Mac runs.")
    if in_project(real):
        return False, PROJECT_REFUSAL
    if codec_portable.WINDOWS:
        return _check_windows(real)
    if real.lower().endswith(REFUSED_SUFFIXES):
        return False, ("Blocked file type: scripts and launch files "
                       f"({', '.join(REFUSED_SUFFIXES)}) are not written by CODEC.")
    return True, ""


def _check_windows(real):
    """The end of check_write on Windows. An allowed folder can itself be a link, so where it really is counts too."""
    refused = typed_problem(real)
    place = blocked_place(real)
    if refused or place:
        return False, refused or f"Blocked path: {place}"
    name = codec_winpaths.fold(real.upper())
    if re.search(r"\\\.(?:git|vibe)(?:\\|\Z)", name):  # Git runs hooks by itself; .vibe has the commands the owner allowed
        return False, "Blocked path: CODEC writes nothing into .git and .vibe folders."
    if re.search(r"\.\{[0-9a-f-]{36}\}", name):
        return False, "Blocked file type: a program's id in braces makes Windows open the name with that program."
    for ending in REFUSED_SUFFIXES + codec_winpaths.RUNS_WHEN_OPENED + _WINDOWS_ACTED_ON:
        if name.endswith(ending):
            return False, f"Blocked file type: scripts, programs and launch files ({ending}) are not written by CODEC."
    return True, ""


# How a path in a request can start on Windows. The refused ways (a network name, no drive, %NAME%) are in here too: they
# have to be found to be refused, not passed over for another path in the same text.
_START = r"(?:(?:[A-Za-z]:|~\w*|%[^%\s\\/]+%)[\\/]|[\\/](?=\S))"
# One more character of a path without quotes. It may hold spaces, up to the end of a sentence or the start of a path.
_MORE = r"(?:(?![.,;:!?]\s|\s(?:~|[A-Za-z]:)[\\/])[^\"\n])"
_END = r"(?=[\"'`.,;:!?)\]}]*(?:\s|\Z))"
_QUOTED = rf"(?P<q>[\"'`])(?P<quoted>{_START}[^\n]{{0,400}}?)(?P=q){_END}"
_WITH_ENDING = rf"(?P<file>{_START}{_MORE}{{0,400}}?\.(?=\w*[a-z])\w{{2,8}}){_END}"
_PLAIN = rf"(?P<plain>{_START}(?:(?:(?![\\/]){_MORE})+[\\/])*[^\s\"\\/]*)"
# What stands before the file to write, the surest first. Without it the first path in the request counts.
_BEFORE_A_TARGET = (
    r"\b(?:path|file|to|into|at|destination|dest)\s*[:=]\s*",
    r"\b(?:save|write|append|add|export|dump|store|put|create)\b[^\n]{0,80}?"
    r"\b(?:to|into|in|at|as|file)\s+(?:(?:the\s+)?file\s+)?",
)
_LONGEST_REQUEST = 20000


# A quoted path, or one from its first slash to its extension; it may hold spaces ("~/Documents/My Notes/plan.md").
_NAMED_FILE = re.compile(r"""(["'])(~?/[^"'\n]+)\1|(?<![^\s:=(])(~?/(?:(?!\s~?/)[^"'`\n])*?\.[A-Za-z]\w{0,7})(?=[\s,;:)]|\.?$|\.\s)""", re.M)


def named_file(text):
    """The Mac: the file a request names, as typed, with its spaces; None when there is no such name."""
    m = _NAMED_FILE.search(text)
    return (m[2] or m[3]) if m else None


def path_in(task, *, folder=False, writing=True):
    """Windows: the path a request names, expanded, or None. The file skills find it here. `writing`: what comes after
    "content:" and the like is left out, so a page somebody else wrote cannot choose the place. A path typed_problem
    refuses comes back as typed: the caller refuses it and keeps the record."""
    text = re.sub(r"\\n(?=\\n|\s|```|---|\Z|(?:mode|content|path|text|body|data)\s*[:=])", "\n", task)  # a model's \n
    if writing:
        text = re.sub(r"(?s)```.*?(?:```|\Z)", "\n", text)
        text = re.split(r"(?im)(?:content|with|text|body|data):|^---\s*$", text)[0]
    shapes = "|".join((_QUOTED, _PLAIN) if folder else (_QUOTED, _WITH_ENDING, _PLAIN))
    for lead in (*(_BEFORE_A_TARGET if writing else ()), r"(?<![\w:/\\])"):
        m = re.search(f"{lead}(?:{shapes})", text[:_LONGEST_REQUEST], re.I)
        if m and m.end() < _LONGEST_REQUEST:
            parts = m.groupdict()
            found = parts["quoted"] or parts.get("file") or parts["plain"].rstrip(".,;:!?)'`]}")
            return found if typed_problem(found, folder=True) else codec_winpaths.expand(found).replace("/", "\\")
    return None
