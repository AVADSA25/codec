"""CODEC Skill: File Write — save content to a file anywhere on the Mac.

Purpose-built for remote callers (claude.ai over HTTP MCP). Writes only —
no read, no delete, no list. Every write is logged to ~/.codec/file_write.log
so you can audit what the remote Claude has been saving.

Usage patterns the skill understands (pass in the `task` string):

    save this to ~/Documents/notes/plan.md
    ```
    # Plan
    - step 1
    - step 2
    ```

    write file ~/Desktop/scratch.txt content: hello world

    path: ~/Projects/foo/bar.md
    mode: append
    content:
    ---
    new entry
    ---

The skill accepts `mode: write` (default, overwrites) or `mode: append`.
"""
SKILL_NAME = "file_write"
SKILL_DESCRIPTION = (
    "Save text content to a file anywhere on the Mac (creates parent dirs). "
    "Input: a task string that includes the destination path and the content "
    "to write. Example: \"save to ~/Documents/plan.md\\n```\\n# Plan\\n- ...\\n```\". "
    "Supports mode: write (default, overwrites) or mode: append. "
    "Blocks system paths (/System, /etc, /usr, /Library) and credential files "
    "(.ssh, .env, id_rsa, keychain, etc.). Every write is audited."
)
SKILL_MCP_EXPOSE = True
SKILL_TRIGGERS = [
    "save to file", "save this to", "write to file", "write file",
    "create file", "save file", "store in file", "export to",
    "dump to", "put in file", "append to file",
]

import os
import re
import json
from datetime import datetime

import codec_portable
import codec_winpaths
import codec_write_policy

# ── Configurable limits ──
_MAX_WRITE_BYTES = 500_000   # 500 KB per call — plenty for notes, code, docs
_AUDIT_LOG = os.path.expanduser("~/.codec/file_write.log")

# ── Path safety ──
# System directory roots that are ALWAYS blocked. These are compared after
# the candidate path has been realpath-resolved, so symlinks can't slip
# through. The blocklist itself is also realpath-resolved at module load,
# which on macOS turns `/etc` into `/private/etc`, `/bin` into `/usr/bin`,
# etc. — so the comparison works regardless of which alias the caller uses.
# `/private` is deliberately NOT in this list: macOS realpaths /tmp into
# /private/tmp, and /tmp is a legitimate write target. The specific
# /private/etc and /private/var subdirs are still blocked via the
# realpath-resolved entries below.
_BLOCKED_SYSTEM_ROOTS = [
    "/System", "/Library", "/usr", "/bin", "/sbin", "/etc",
    "/var", "/dev", "/Volumes",
]

# Sensitive directories UNDER $HOME. The filename-pattern check below only sees
# the basename, so it misses a write INTO these dirs (e.g. ~/.ssh/authorized_keys
# — an SSH-key injection — has basename "authorized_keys", which matches nothing).
# Block the whole subtree of each. Especially important now file_write is exposed
# to remote (claude.ai) callers over MCP. (~/.config is intentionally NOT here —
# too broad; legit apps write there.)
_BLOCKED_HOME_SUBDIRS = [
    ".ssh", ".aws", ".gnupg", ".kube", ".gcloud", ".docker", ".azure",
    ".config/gcloud", ".config/gh", ".password-store",
]

# Security-sensitive CODEC directories. Per audit finding D-4, the
# file_write skill must NEVER write into these — they govern skill loading,
# plugin lifecycle hooks, agent permission grants, audit-log integrity,
# OAuth tokens, and the API-key-bearing config file. Compare with realpath
# in case ~/.codec is a symlink to a non-default location.
def _codec_blocked_roots() -> list[str]:
    """Compute the CODEC-internal paths file_write must never touch.
    Resolved at module load — if ~/.codec moves, restart the dashboard."""
    codec_home = os.path.realpath(os.path.expanduser("~/.codec"))
    # The whole ~/.codec tree is off-limits to file_write. CODEC's own
    # state (skills, plugins, oauth_state.json, config.json, audit.log,
    # memory.db, agents/, notifications.json, ...) all live here. Users
    # who legitimately need to edit a config file have other tools.
    out = [codec_home]
    # Built-in skills directory inside the repo — hash-pinned in
    # .manifest.json (PR-1A) but defense in depth.
    skills_repo = os.path.realpath(os.path.dirname(os.path.abspath(__file__)))
    out.append(skills_repo)
    return out


# Realpath-resolved blocklist. Built once at module load.
def _build_blocked_roots() -> list[str]:
    roots: list[str] = []
    # On Windows /etc would be C:\etc, an ordinary folder. check_write knows the system folders there.
    for p in [] if codec_portable.WINDOWS else _BLOCKED_SYSTEM_ROOTS:
        try:
            roots.append(os.path.realpath(p))
        except Exception:
            roots.append(p)
    roots.extend(_codec_blocked_roots())
    # Sensitive dirs under $HOME (block the whole subtree).
    home = os.path.expanduser("~")
    for sub in _BLOCKED_HOME_SUBDIRS:
        try:
            roots.append(os.path.realpath(os.path.join(home, sub)))
        except Exception:
            roots.append(os.path.join(home, sub))
    return roots


_BLOCKED_ROOTS_REAL = _build_blocked_roots()

# Public alias kept for any external introspection or test that references
# the old name. Same values as _BLOCKED_ROOTS_REAL.
_BLOCKED_ROOTS = _BLOCKED_ROOTS_REAL

# Any filename (case-insensitive substring) in this list is blocked.
_BLOCKED_FILENAME_PATTERNS = [
    ".ssh", ".gnupg", ".env", "credentials", "secrets", "secret",
    ".aws", ".gcloud", ".kube", "id_rsa", "id_ed25519", "id_dsa",
    ".netrc", ".npmrc", ".pypirc", "keychain", "password", "token",
    "api_key", "apikey", "private_key", "authorized_keys",
    # Shell-init files: writing one = arbitrary code execution on next shell.
    ".zshrc", ".zshenv", ".zprofile", ".zlogin", ".bashrc", ".bash_profile",
    ".bash_login", ".profile", "crontab",
]
# Block extensions that could be executable shells / trust-sensitive.
_BLOCKED_EXTS = [".pem", ".key", ".p12", ".pfx", ".keystore"]

def _is_safe_target(path: str):
    """Return (True, "") if safe to write; (False, reason) otherwise.

    Resolves symlinks via realpath so a symlink into a blocked root can't
    slip through. Blocked roots include the macOS system tree plus all of
    `~/.codec/` and `<repo>/skills/` (closes audit finding D-4).
    """
    if not path:
        return False, "Empty path."
    refused = codec_write_policy.typed_problem(path)
    if refused:
        return False, refused
    expanded = codec_winpaths.expand(path)
    # re-audit N4: realpath the FULL path so a symlinked FINAL component is
    # resolved too. The old parent-only realpath (realpath(parent) + raw
    # basename) let ~/Documents/x.md -> a symlink into ~/.codec / ~/.zshrc slip
    # past the blocklist, and open() then followed it (write-through). realpath
    # handles a not-yet-existing file: it resolves the existing path prefix and
    # appends the remaining (new) components literally.
    try:
        real_path = os.path.realpath(expanded)
    except Exception:
        real_path = expanded

    # Filename + extension checks apply globally, regardless of directory.
    base_lower = os.path.basename(real_path).lower()
    for pat in _BLOCKED_FILENAME_PATTERNS:
        if pat in base_lower:
            return False, f"Blocked filename pattern: {pat!r}"
    for ext in _BLOCKED_EXTS:
        if base_lower.endswith(ext):
            return False, f"Blocked extension: {ext}"

    # Blocked root check (system tree + ~/.codec/ + <repo>/skills/).
    for blocked in _BLOCKED_ROOTS_REAL:
        if real_path == blocked or real_path.startswith(blocked + os.sep) \
                or codec_portable.WINDOWS and codec_write_policy.near(real_path, blocked):
            return False, f"Blocked path: {blocked}"

    # P-006: only the allowed write folders (Documents, Desktop, Downloads,
    # Projects, codec-workspace, /tmp), and no scripts or launch files there.
    # The blocklist above stays as a second check.
    return codec_write_policy.check_write(real_path)


# ── Parsing ──

_PATH_HINTS = [
    r'(?:^|\s)(?:path|file|to|into|at|destination|dest)\s*[:=]\s*["\']?([^"\'\n]+?)["\']?(?:\s|$)',
    r'save\s+(?:this\s+|that\s+|it\s+)?(?:to\s+|into\s+|at\s+)["\']?([^"\'\n]+?)["\']?(?:\s|$)',
    r'write\s+(?:this\s+|to\s+|into\s+)?["\']?(~?[/\w][\w./\s_-]*?\.[\w]{1,8})["\']?',
    r'(["\'])(~?/[^"\'\n]+)\1',
    r'(~?/[\w./_-]+\.[\w]{1,8})',
]

_MODE_RE = re.compile(r'(?:^|\s)mode\s*[:=]\s*(write|append|overwrite)\b', re.I)


# Where the instruction ends and the text to save begins (the same marks _extract_content reads).
_HEAD_END = re.compile(r"```|(?:content|body|data|text):|\n---\n", re.I)
_APPEND_WORDS = re.compile(r"\bappend\b|\badd\s+(?:(?:this|it|that|these)\s+)?to\b", re.I)


def _extract_path(task: str):
    """Best-effort path extraction from a natural-language instruction."""
    if codec_portable.WINDOWS:
        return codec_write_policy.path_in(task)
    named = codec_write_policy.named_file(_HEAD_END.split(task, maxsplit=1)[0])
    if named:
        return os.path.expanduser(named)
    for pat in _PATH_HINTS:
        m = re.search(pat, task, re.IGNORECASE | re.MULTILINE)
        if m:
            # Last group is always the captured path
            groups = [g for g in m.groups() if g]
            if groups:
                candidate = groups[-1].strip().rstrip(".,;:")
                if candidate and ("/" in candidate or candidate.startswith("~")):
                    return os.path.expanduser(candidate)
    return None


def _extract_content(task: str):
    """Pull the content out. Preference order:
    1) Triple-backtick fenced block (optionally with language tag)
    2) After an explicit 'content:' / 'body:' / 'data:' / 'text:' marker
    3) After a markdown '---' separator
    """
    # 1) ```[lang]\n ... \n```
    fence = re.search(r'```[\w+-]*\s*\n?(.*?)\n?```', task, re.DOTALL)
    if fence:
        return fence.group(1).rstrip("\n")

    # 2) explicit marker — take everything after it (trailing newline trimmed)
    for kw in ("content:", "body:", "data:", "text:"):
        idx = task.lower().find(kw)
        if idx >= 0:
            after = task[idx + len(kw):].lstrip("\n").rstrip()
            # strip a leading space
            if after.startswith(" "):
                after = after[1:]
            if after:
                return after

    # 3) --- separator (take everything AFTER the last ---)
    if "\n---\n" in task:
        return task.rsplit("\n---\n", 1)[-1].rstrip()

    return None


def _extract_mode(task: str) -> str:
    head = _HEAD_END.split(task, maxsplit=1)[0]
    m = _MODE_RE.search(head)
    if not m and _APPEND_WORDS.search(re.sub(r"[\"'][^\"'\n]*[\"']|\S*[/\\]\S*", " ", head)):   # not a word of the path
        return "append"
    m = m or _MODE_RE.search(task)
    if not m:
        return "write"
    val = m.group(1).lower()
    if val in ("write", "overwrite"):
        return "write"
    if val == "append":
        return "append"
    return "write"


# ── Audit log ──

def _audit_write(path: str, size: int, mode: str, transport: str):
    """Append one JSON line per successful write."""
    try:
        os.makedirs(os.path.dirname(_AUDIT_LOG), exist_ok=True)
        entry = {
            "ts": datetime.utcnow().isoformat() + "Z",
            "path": path,
            "size": size,
            "mode": mode,
            "transport": transport,
        }
        with open(_AUDIT_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except Exception:
        # Never fail a write because of audit-log problems.
        pass


# ── Entry point ──

def run(task: str, context: str = "") -> str:
    if not isinstance(task, str) or not task.strip():
        return "file_write: empty task. Example: \"save to ~/notes.txt content: hello\""

    path = _extract_path(task)
    if not path:
        return (
            "file_write: couldn't find a destination path in the task. "
            "Try: 'save to ~/Documents/foo.md\\n```\\n<your text>\\n```' "
            "or 'path: ~/Desktop/x.txt\\ncontent: hi'"
        )

    content = _extract_content(task)
    if content is None:
        return (
            f"file_write: resolved path '{path}' but found no content. "
            "Put the content in a triple-backtick block, or after 'content:'."
        )

    size = len(content.encode("utf-8"))
    if size > _MAX_WRITE_BYTES:
        return (
            f"file_write: content too large ({size:,} bytes > "
            f"{_MAX_WRITE_BYTES:,} cap). Split into smaller chunks or raise "
            "_MAX_WRITE_BYTES in skills/file_write.py."
        )

    safe, reason = _is_safe_target(path)
    if not safe:
        # Forensic emit: an MCP client (or local caller) just tried to write
        # to a sensitive path. Per audit D-4 closure, refusals are audited
        # so the operator can grep for `event=file_write_blocked` in
        # ~/.codec/audit.log and see what was attempted.
        try:
            from codec_audit import log_event
            expanded = codec_winpaths.expand(path)
            try:  # a path refused by its text is not looked up: that would sign in on a network server
                real_path = path if codec_write_policy.typed_problem(path) else os.path.realpath(expanded)
            except Exception:
                real_path = expanded
            log_event(
                "file_write_blocked",
                source="codec-skill-file-write",
                message=f"file_write refused {path}: {reason}",
                level="warning",
                outcome="error",
                extra={
                    "target_path": real_path,
                    "requested_path": path,
                    "reason": reason,
                },
            )
        except Exception:
            # Audit failure must not mask the refusal.
            pass
        return f"file_write: refused — {reason}"

    mode_label = _extract_mode(task)
    fmode = "a" if mode_label == "append" else "w"

    # re-audit N4: write to the realpath-resolved target (the same path
    # _is_safe_target validated) so a symlinked final component can't redirect
    # the write between check and open, and the write lands on the validated
    # file rather than following the symlink.
    target = os.path.realpath(codec_winpaths.expand(path))

    # Ensure parent dir exists.
    parent = os.path.dirname(target)
    if parent and not os.path.exists(parent):
        try:
            os.makedirs(parent, exist_ok=True)
        except Exception as e:
            return f"file_write: cannot create directory {parent}: {e}"

    try:
        with open(target, fmode, encoding="utf-8", newline="") as f:
            f.write(content)
    except PermissionError as e:
        return f"file_write: permission denied for {path}: {e}"
    except OSError as e:
        return f"file_write: OS error writing {path}: {e}"
    except Exception as e:
        return f"file_write: unexpected error writing {path}: {type(e).__name__}: {e}"

    transport = os.environ.get("CODEC_MCP_TRANSPORT", "stdio")
    _audit_write(path, size, mode_label, transport)

    verb = "Appended to" if mode_label == "append" else "Saved"
    return f"{verb} {path} ({size:,} bytes)."
