"""CODEC Skill: File Operations — read, write, append, list files safely."""
SKILL_NAME = "file_ops"
SKILL_DESCRIPTION = "Read, write, append, or list files and directories"
SKILL_MCP_EXPOSE = True
SKILL_TRIGGERS = [
    "read file", "write file", "create file", "append to file",
    "list files", "list directory", "show file", "cat file",
    "save to file", "write to", "read from", "open file",
    "file contents", "show me the file",
]

import os
import re

import codec_portable
import codec_winpaths
import codec_write_policy

# ── Safety: restricted paths (D-20 closure, PR-2H) ──
# Mirrors PR-1C's file_write blocking. The pre-PR-2H blocklist used
# `path.startswith(bp)` on a realpath but OMITTED the ~/.codec/ tree, so a
# write to ~/.codec/skills/x.py succeeded → D-1 RCE on restart. PR-2H blocks
# the WHOLE ~/.codec/ tree + the repo's built-in skills/ dir, realpath-resolved
# at module load so symlink-into-blocked-root traversal can't slip through.
#
# `/private` is deliberately handled via realpath: macOS realpaths /tmp →
# /private/tmp, so we must NOT blanket-block /private (that would break the
# legitimate /tmp scratch space). Instead /tmp and $HOME are realpath-resolved
# and treated as the allowable scope sanity-check.
_BLOCKED_SYSTEM_ROOTS = [
    "/System", "/Library", "/usr", "/bin", "/sbin", "/etc",
    "/var", "/dev", "/Volumes",
]
_BLOCKED_NAMES = [
    ".ssh", ".gnupg", ".env", "credentials", "secrets",
    ".aws", ".gcloud", ".kube", "id_rsa", "id_ed25519",
    ".netrc", ".npmrc", ".pypirc", "keychain",
]
_WINDOWS_BLOCKED_NAMES = ["_netrc", ".ppk", "ntuser.dat"]
_MAX_READ = 10000    # chars
_MAX_WRITE = 50000   # chars


def _build_blocked_roots():
    """Realpath-resolved blocklist built once at module load. Covers the
    macOS system tree + the entire ~/.codec/ state dir + the repo skills/
    dir (hash-pinned in PR-1A; defense in depth here)."""
    roots = []
    # On Windows /dev would be C:\dev, an ordinary folder. codec_write_policy.blocked_place knows the system folders there.
    for p in [] if codec_portable.WINDOWS else _BLOCKED_SYSTEM_ROOTS:
        try:
            roots.append(os.path.realpath(p))
        except Exception:
            roots.append(p)
    # The whole ~/.codec/ tree — skills, plugins, oauth_state.json, config.json,
    # audit.log, memory.db, plugins.allowlist, agents/, agent_global_grants.json.
    try:
        roots.append(os.path.realpath(os.path.expanduser("~/.codec")))
    except Exception:
        pass
    # The repo's built-in skills/ dir (this file lives in it).
    try:
        roots.append(os.path.realpath(os.path.dirname(os.path.abspath(__file__))))
    except Exception:
        pass
    return roots


_BLOCKED_ROOTS_REAL = _build_blocked_roots()
# Public alias for back-compat / introspection.
_BLOCKED_PATHS = _BLOCKED_ROOTS_REAL


def _emit_blocked(target_path, requested_path, reason):
    """Audit emit for D-20 refusals — forensic visibility for any MCP-client
    attempt at a sensitive path. Fire-and-forget."""
    try:
        from codec_audit import log_event
        log_event(
            "file_ops_blocked",
            source="codec-skill-file-ops",
            message=f"file_ops refused: {reason}",
            level="warning",
            outcome="error",
            extra={"target_path": str(target_path)[:300],
                   "requested_path": str(requested_path)[:300],
                   "reason": reason},
        )
    except Exception:
        pass


def _is_safe_path(path, folder=False):
    """Reject system paths, the ~/.codec/ tree, repo skills/, and sensitive
    credential filenames. Realpath-resolves the candidate (and its parent,
    for not-yet-existing files) so symlink redirection is caught.
    Emits `file_ops_blocked` on refusal."""
    requested = path
    refused = codec_write_policy.typed_problem(path, folder=folder)
    if refused:
        _emit_blocked(path, requested, refused)
        return False, refused
    expanded = codec_winpaths.expand(path)
    # re-audit N10: realpath the FULL path so a symlinked FINAL component
    # resolves to its (blocked) target. The old parent-only realpath let a
    # symlinked basename (x.json -> ~/.codec/oauth_state.json) slip past the
    # blocklist and open() then read/wrote through it. realpath handles a
    # not-yet-existing file (resolves the existing prefix, appends the rest).
    try:
        real = os.path.realpath(expanded)
    except Exception:
        if codec_portable.WINDOWS:
            _emit_blocked(expanded, requested, "Windows cannot say where this path leads")
            return False, "Blocked path: Windows cannot say where this path leads."
        real = expanded
    refused = codec_write_policy.typed_problem(real, folder=True)
    if refused:  # Windows: a link or a drive letter that leads to a network share
        _emit_blocked(real, requested, refused)
        return False, refused

    place = codec_write_policy.blocked_place(real)
    for bp in _BLOCKED_ROOTS_REAL + ([place] if place else []):
        if codec_write_policy.near(real, bp):  # ~/.CODEC is ~/.codec on a Mac
            reason = f"system/CODEC path ({bp})"
            _emit_blocked(real, requested, reason)
            return False, f"Blocked: {reason}"
    base = os.path.basename(real)
    for bn in _BLOCKED_NAMES + (_WINDOWS_BLOCKED_NAMES if codec_portable.WINDOWS else []):
        if bn in base.lower():
            reason = f"sensitive file ({bn})"
            _emit_blocked(real, requested, reason)
            return False, f"Blocked: {reason}"
    return True, ""


def _parse_action(task):
    """Parse the user's intent: read, write, append, list."""
    t = task.lower().strip()
    # Detect action
    if any(w in t for w in [
        "list files", "list dir", "ls ", "list folder", "show folder",
        # Extended list triggers so agents can use natural language:
        "find all", "find files", "locate files", "enumerate files",
        "get all files", "list all", "show all files", "all files in",
        "all .md", "all md files",
    ]):
        return "list", t
    if any(w in t for w in ["write file", "create file", "save to file", "write to"]):
        return "write", t
    if any(w in t for w in ["append to file", "append to", "add to file"]):
        return "append", t
    # Default: read
    return "read", t


def _extract_path(text):
    """Pull a file path from the text."""
    if codec_portable.WINDOWS:
        action = _parse_action(text)[0]
        return codec_write_policy.path_in(text, folder=action == "list", writing=action in ("write", "append"))
    # Try quoted path first
    m = re.search(r'["\']([^"\']+)["\']', text)
    if m:
        return os.path.expanduser(m.group(1))
    # A name with spaces: as the target of a write, or when that file is there to read
    action = _parse_action(text)[0]
    head = re.split(r"```|(?:content|with|text|body|data):", text, maxsplit=1, flags=re.I)[0]
    named = codec_write_policy.named_file(head) if action != "list" else None
    if named and (action != "read" or os.path.isfile(os.path.expanduser(named))):
        return os.path.expanduser(named)
    # Try ~/... or /... or ./...
    m = re.search(r'(~?/[\w./_-]+)', text)
    if m:
        return os.path.expanduser(m.group(1))
    return None


def _extract_content(text):
    """Extract content to write — everything after 'content:' or 'with:' or between triple-backticks."""
    # Triple backtick block
    m = re.search(r'```(.*?)```', text, re.DOTALL)
    if m:
        return m.group(1).strip()
    # After "content:" or "with:" or "text:"
    for keyword in ["content:", "with:", "text:", "body:", "data:"]:
        idx = text.lower().find(keyword)
        if idx >= 0:
            return text[idx + len(keyword):].strip()
    return None


def run(task, app="", ctx=""):
    action, text = _parse_action(task)
    path = _extract_path(task)

    if action == "list":
        dirpath = path or os.path.expanduser("~")
        safe, reason = _is_safe_path(dirpath, folder=True)
        if not safe:
            return reason
        if not os.path.isdir(dirpath):
            return f"Not a directory: {dirpath}"
        try:
            entries = sorted(os.listdir(dirpath))[:50]
            dirs = [e + "/" for e in entries if os.path.isdir(os.path.join(dirpath, e))]
            files = [e for e in entries if os.path.isfile(os.path.join(dirpath, e))]
            result = f"Directory: {dirpath}\n"
            if dirs:
                result += f"Subdirectories ({len(dirs)}): " + ", ".join(dirs[:20]) + "\n"
            if files:
                # Include full absolute paths so callers can read each file directly
                full_paths = [os.path.join(dirpath, f) for f in files[:30]]
                result += f"Files ({len(files)}):\n" + "\n".join(full_paths)
            return result.strip() or "Empty directory"
        except PermissionError:
            return f"Permission denied: {dirpath}"

    if not path:
        return "Please specify a file path (e.g., ~/Documents/notes.txt)"

    safe, reason = _is_safe_path(path)
    if not safe:
        return reason

    # re-audit N4/N10: operate on the realpath-resolved target (the same path
    # _is_safe_path validated) so a symlinked final component can't redirect the
    # read/write between check and open.
    target = os.path.realpath(codec_winpaths.expand(path))

    if action == "read":
        if not os.path.exists(target):
            return f"File not found: {path}"
        if not os.path.isfile(target):
            return f"Not a file: {path}"
        try:
            size = os.path.getsize(target)
            if size > 1_000_000:
                return f"File too large ({size:,} bytes). Max 1 MB for safety."
            with open(target, "r", encoding="utf-8", errors="replace") as f:
                content = f.read(_MAX_READ)
            truncated = " (truncated)" if len(content) >= _MAX_READ else ""
            return f"File: {path} ({size:,} bytes){truncated}\n\n{content}"
        except Exception as e:
            return f"Error reading {path}: {e}"

    if action in ("write", "append"):
        if codec_write_policy.in_project(target):
            _emit_blocked(target, path, "inside a project folder or CODEC's own folder")
            return codec_write_policy.PROJECT_REFUSAL
        if codec_portable.WINDOWS:  # only where every AI write goes, and in the folder Project mode works in
            from codec_agent_plan import _project_root
            ok, reason = codec_write_policy.check_write(target, also=[str(_project_root())])
            if not ok:
                _emit_blocked(target, path, reason)
                return reason
        content = _extract_content(task)
        if not content:
            if codec_portable.WINDOWS:
                return "No content provided. Use: write file '~/Documents/note.txt' content: your text here"
            return "No content provided. Use: write file '/path' content: your text here"
        # Convert literal \n escape sequences to real newlines.
        # LLMs sometimes write the two-character sequence backslash-n instead of
        # an actual newline character. Normalise both forms.
        if codec_portable.WINDOWS:  # but not the ones in C:\Program Files\nodejs: a small letter follows there
            folder = r"\\(?!n(?![a-z]))(?:[^\s\\.]+(?: [^\s\\.]+)+(?=\\)|[^\s\\]*)"
            kept = rf"(?:(?<!\w)|(?<=\\n))(?:[A-Za-z]:|~)(?:{folder})+"
            content = re.sub(rf"({kept})|\\n", lambda m: m[1] or "\n", content)
        elif '\\n' in content:
            content = content.replace('\\n', '\n')
        if len(content) > _MAX_WRITE:
            return f"Content too large ({len(content):,} chars). Max {_MAX_WRITE:,}."
        # Ensure parent directory exists
        parent = os.path.dirname(target)
        if parent and not os.path.exists(parent):
            try:
                os.makedirs(parent, exist_ok=True)
            except Exception as e:
                return f"Cannot create directory {parent}: {e}"
        try:
            mode = "a" if action == "append" else "w"
            with open(target, mode, encoding="utf-8", newline="") as f:
                f.write(content)
            verb = "Appended to" if action == "append" else "Written to"
            return f"{verb} {path} ({len(content)} chars)"
        except Exception as e:
            return f"Error writing {path}: {e}"

    return "Unknown file operation. Try: read file, write file, list files"
