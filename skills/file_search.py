"""Find files on your Mac by name or content"""
SKILL_NAME = "file_search"
SKILL_TRIGGERS = [
    "find file", "search file", "locate file", "where is file",
    "find document", "search for file", "find files named",
    "search for files",
    # B4 / SR-26: added local-filesystem variants that previously routed
    # to google_drive's "my files" trigger.
    "my files", "list my files", "show my files",
    "my documents", "list my documents",
    "recent files", "recent documents",
]
SKILL_DESCRIPTION = "Search for files by name or content"
SKILL_MCP_EXPOSE = True

import os
import shlex
import subprocess
import re
import collections
import fnmatch
import stat
import time

import codec_applescript
import codec_portable
import codec_terminal_text

_HEADER = "\n\033[38;2;232;113;26m━━━ CODEC FILE SEARCH ━━━\033[0m\n\n"
_FOOTER = "\n\n"


def _is_remote_transport() -> bool:
    """True when invoked from remote MCP (claude.ai); False for local
    dashboard/voice. Local users get the Terminal popup + voice-sized
    return; remote callers get the FULL list inline so the LLM has the
    actual file paths as context."""
    return os.environ.get("CODEC_MCP_TRANSPORT", "stdio").lower() == "http"


def _extract_query(task: str) -> str:
    """Strip command phrases and filler, preserving the actual filename/pattern."""
    q = task.strip()
    # Strip leading command phrases with word boundaries (longer first)
    PREFIXES = [
        "search for files named", "search for files called",
        "find files named", "find files called",
        "find a file named", "find a file called",
        "search for file", "search for files",
        "search file", "find file", "locate file",
        "where is the file", "where is file",
        "find document", "find documents",
        "search for", "find", "search", "locate",
    ]
    low = q.lower()
    for p in PREFIXES:
        # word-boundary match at start only
        if re.match(r'^\s*' + re.escape(p) + r'\b', low):
            q = q[len(p):].strip()
            low = q.lower()
            break
    # Strip quotes and trailing punctuation
    q = q.strip('"\'').rstrip("?.,!").strip()
    # Strip trailing "please"/"on my mac"/etc
    tails = ["on my mac", "on the mac", "please", "for me"]
    if codec_portable.WINDOWS:
        tails += ["on my pc", "on this pc", "on my computer", "on this computer", "on my laptop"]
    for tail in tails:
        if q.lower().endswith(tail):
            q = q[: -len(tail)].strip()
    return q


def _show_in_terminal(text):
    """Open a Terminal window listing the result. The request and the found
    paths go in a private file that Terminal prints with cat (S-01): the
    AppleScript and the shell command hold only the quoted file and folder
    paths."""
    try:
        folder, path = codec_terminal_text.write_private(text, _HEADER, _FOOTER)
    except OSError:
        return
    qfile = codec_applescript.escape(shlex.quote(path))
    qdir = codec_applescript.escape(shlex.quote(folder))
    try:
        subprocess.Popen([
            "osascript", "-e",
            f"""tell application "Terminal"
                activate
                do script "cat {qfile}; rm -f {qfile}; rmdir {qdir}"
            end tell"""
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        codec_terminal_text.remove(folder)


def _left_out(path):
    """What the search on Windows does not show or enter: hidden, or a link (a junction can lead anywhere, also back up)."""
    if os.path.basename(path).startswith(".") or codec_portable.is_link(path):
        return True
    try:
        return bool(getattr(os.lstat(path), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_HIDDEN)
    except OSError:
        return True


def _search_windows(query, seconds=5):
    """(up to 12 paths of files and folders whose name holds `query`, whether the time ran out). The user's own
    folders, the near ones first, so a deep Documents does not keep Desktop from being looked at."""
    import codec_winpaths
    pattern = "*" + query.lower().replace("[", "[[]") + "*"
    queue = collections.deque(codec_winpaths.known_folder(n) for n in ("Documents", "Desktop", "Downloads"))
    queue.append(os.path.join(os.path.expanduser("~"), "Projects"))
    found, end = [], time.monotonic() + seconds
    while queue:
        if time.monotonic() > end:
            return found, True
        folder, folders, files = next(os.walk(queue.popleft()), ("", [], []))
        folders = [d for d in folders if not _left_out(os.path.join(folder, d))]
        for name in folders + files:
            path = os.path.join(folder, name)
            if fnmatch.fnmatchcase(name.lower(), pattern) and path not in found and not _left_out(path):
                found.append(path)
                if len(found) == 12:
                    return found, False
        queue.extend(os.path.join(folder, d) for d in folders)
    return found, False


def run(task, app="", ctx=""):
    query = _extract_query(task)
    if not query or len(query) < 2:
        return "What file should I search for? (e.g. 'find file CLAUDE.md')"
    try:
        if codec_portable.WINDOWS:
            files, cut = _search_windows(query)
            note = "\nThe search stopped after 5 seconds, before it had looked everywhere." if cut else ""
            if not files:
                return f"No files found matching '{query}' in Documents, Desktop, Downloads and Projects.{note}"
            # In backticks: the chat page would read a backslash before a dot or an underscore as Markdown.
            return f"Found {len(files)} files matching '{query}':\n" + "\n".join(f"`{f}`" for f in files) + note
        r = subprocess.run(["mdfind", "-name", query],
                           capture_output=True, text=True, timeout=10)
        files = [f for f in r.stdout.strip().split("\n") if f][:12]
        if not files:
            return f"No files found matching '{query}'."
        header = f"Found {len(files)} files matching '{query}':"
        body = "\n".join(files)
        result = f"{header}\n{body}"
        if _is_remote_transport():
            # claude.ai / MCP: return ALL file paths inline as context.
            # No Terminal popup (the human user isn't here).
            return result
        # Local path: open in Terminal for copy-paste, return short summary.
        _show_in_terminal(result)
        return f"Found {len(files)} files — opened in Terminal.\n" + "\n".join(files[:5])
    except subprocess.TimeoutExpired:
        return f"Search timed out for '{query}'."
    except Exception as e:
        return f"Search failed: {e}"
