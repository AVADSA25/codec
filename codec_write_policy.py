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
"""
import json
import os
import unicodedata

from codec_config_path import config_path

ALLOWED_ROOTS = [
    "~/Documents", "~/Desktop", "~/Downloads", "~/Projects",
    "~/codec-workspace", "/tmp",
]
REFUSED_INSIDE = ["~/Documents/Claude/Obsidian/_system"]
REFUSED_SUFFIXES = (".sh", ".mjs", ".command", ".plist")

ALLOWED_TEXT = "Documents, Desktop, Downloads, Projects, codec-workspace and /tmp"

OWN_WORKSPACE = "~/codec-workspace"
OWN_FOLDER = os.path.dirname(os.path.realpath(__file__))
PROJECT_REFUSAL = ("Blocked path: this is inside your projects folder or CODEC's own folder. "
                   "CODEC reads them but never writes to them.")


def _real(p):
    return os.path.realpath(os.path.expanduser(p))


def _under(path, root):
    return path == root or path.startswith(root + os.sep)


def near(path, root):
    """_under with letter case and Unicode form ignored. For refusals only, never to allow a path."""
    def fold(p):
        return unicodedata.normalize("NFC", p).casefold()
    return _under(fold(path), fold(root))


def _projects_setting(key):
    """Real paths listed in config.json `projects.<key>`; [] when unset or unreadable."""
    try:
        with open(config_path()) as f:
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


def check_write(path):
    """Return (True, "") when an AI-driven write to `path` is allowed,
    else (False, reason). Symlinks are resolved first."""
    if not path:
        return False, "Empty path."
    real = _real(path)
    if not any(_under(real, _real(r)) for r in ALLOWED_ROOTS):
        return False, f"Writes are allowed only in {ALLOWED_TEXT} (got: {real})."
    for r in REFUSED_INSIDE:
        if near(real, _real(r)):
            return False, f"Blocked path: {_real(r)} holds scripts this Mac runs."
    if in_project(real):
        return False, PROJECT_REFUSAL
    if real.lower().endswith(REFUSED_SUFFIXES):
        return False, ("Blocked file type: scripts and launch files "
                       f"({', '.join(REFUSED_SUFFIXES)}) are not written by CODEC.")
    return True, ""
