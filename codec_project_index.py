"""Project index (docs/PROJECT-SEARCH-DESIGN.md): a local SQLite FTS5 copy of the owner's project Markdown.

Read only towards the projects: their files are opened for reading only, links are not followed, and the
only files this module writes are the index itself (~/.codec/project_index.db, 0600; CODEC_PROJECT_INDEX
overrides it, which the tests use) and its lock. The index can be deleted at any time and is rebuilt on use,
in a daemon thread, at most every STALE_S seconds; there is no timer and no service.
"""
import hashlib
import logging
import os
import re
import sqlite3
import threading
import time
from datetime import date

import codec_portable
import codec_winpaths
from codec_jsonstore import lock_fd

MAX_FILE_BYTES = 512 * 1024
MAX_FILES = 20000
MAX_CHUNKS_PER_FILE = 9999
CHUNK_CHARS = 1500
STALE_S = 600
SKIP_DIRS = frozenset({"node_modules", ".git", "venv", ".venv", "__pycache__", "dist", "build", "_archive",
                       "graphify-out"})
_SECRET_RE = re.compile(r"^(\.env|credentials)|secret|token|key|\.pem$", re.I)
_HEADING_RE = re.compile(r"^#{1,6}\s+(.*\S)")
_DATED_LINE_RE = re.compile(r"^\*\*20\d\d-\d\d-\d\d\b")  # a handover board's entry: "**2026-01-31 (10:00) ..."
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_DATE_RE = re.compile(r"\b(20\d\d)-(\d\d)-(\d\d)\b|\b(\d{1,2}) (" + "|".join(_MONTHS) + r")[a-z]* (20\d\d)\b", re.I)
_BOARD_RE = re.compile(r"^handover.*\.md$|-now\.md$|^decisions\.md$|\bmoc\.md$", re.I)
# Order of matches: word fit, up to doubled for today's text (half of that gone after 60 days), times BOARD for
# handover boards, times 1 + 2/n^2 for a chunk holding all n words (a lot for a two-word search, little for a long
# question). Measured on 24 questions with known answers; only the POOL best word fits are weighed.
RECENT, HALF_LIFE_DAYS, BOARD, POOL = 1.0, 60, 1.5, 200
_STOP = frozenset({"search", "find", "project", "projects", "note", "notes", "vault", "write", "wrote", "written",
                   "file", "files", "codec", "ask", "check", "look", "please"})
VERSION = 2  # raise it when chunks() or the tables change: the index is then dropped and built again
_SCHEMA = """
CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY, path TEXT UNIQUE, project TEXT, size INTEGER,
                                 mtime REAL, sha TEXT);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks USING fts5(heading, body, path UNINDEXED, project UNINDEXED,
                                                     sha UNINDEXED, day UNINDEXED, tokenize='porter unicode61');
"""
_thread = None
_thread_lock = threading.Lock()


def index_path():
    return os.environ.get("CODEC_PROJECT_INDEX", "").strip() or os.path.expanduser("~/.codec/project_index.db")


def _lock_path():
    return os.path.splitext(index_path())[0] + ".lock"


def audit_line(event, ms, extra):
    """One metadata-only audit line: counts, kinds and times, never a path, a name or any text."""
    try:
        from codec_audit import audit
        audit(event=event, source="codec-project-index", duration_ms=round(ms, 1), extra=extra)
    except Exception:
        pass


# ── Which files are read ─────────────────────────────────────────────────────

def _left_out(name, exclude):
    low = name.lower()
    return low.startswith(".") or low in SKIP_DIRS or low in exclude


def _md_name_ok(name, exclude):
    return name.lower().endswith(".md") and not _left_out(name, exclude) and not _SECRET_RE.search(name)


def _notes_project(rel):
    parts = rel.split(os.sep)
    return parts[1] if len(parts) >= 3 and parts[0].lower() == "projects" else "Notes"


def walk(sources, exclude=()):
    """(real path, project) of each Markdown file the index reads. `sources` is [(project, path, kind)], kind
    "notes" for a notes folder (project taken from Projects/<Name>/). A file reached twice keeps its first."""
    ex = {e.lower() for e in exclude if isinstance(e, str)}
    seen = set()
    for project, src, kind in sources:
        top = os.path.realpath(codec_winpaths.expand(src))
        if os.path.isfile(top):
            if top not in seen and _md_name_ok(os.path.basename(top), ex):
                seen.add(top)
                yield top, project
            continue
        for folder, dirs, names in os.walk(top):
            dirs[:] = sorted(d for d in dirs if not _left_out(d, ex) and not codec_portable.is_link(os.path.join(folder, d))
                             and not os.path.isfile(os.path.join(folder, d, ".git")))
            for n in sorted(names):
                path = os.path.join(folder, n)
                if path in seen or not _md_name_ok(n, ex) or os.path.islink(path):
                    continue
                seen.add(path)
                yield path, (_notes_project(os.path.relpath(path, top)) if kind == "notes" else project)


def readable(path, sources, exclude=()):
    """True when `path` is a Markdown file the index would read: inside a source, nothing hidden, excluded,
    secret-looking or a git worktree on the way, at most MAX_FILE_BYTES."""
    ex = {e.lower() for e in exclude if isinstance(e, str)}
    real = os.path.realpath(codec_winpaths.expand(path))
    try:
        if not os.path.isfile(real) or os.path.getsize(real) > MAX_FILE_BYTES:
            return False
    except OSError:
        return False
    for _p, src, _k in sources:
        top = os.path.realpath(codec_winpaths.expand(src))
        if real == top:
            return _md_name_ok(os.path.basename(real), ex)
        if real.startswith(top + os.sep):
            parts = real[len(top) + 1:].split(os.sep)
            folder = top
            for d in parts[:-1]:
                folder = os.path.join(folder, d)
                if _left_out(d, ex) or os.path.isfile(os.path.join(folder, ".git")):
                    break
            else:
                if _md_name_ok(parts[-1], ex):
                    return True
    return False


def chunks(text):
    """[(heading, body)]: cut at each heading outside code blocks, and at about CHUNK_CHARS characters."""
    out, head, buf, size, fenced = [], "", [], 0, False

    def flush():
        body = "\n".join(buf).strip()
        if body:
            out.append((head, body))

    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
        m = None if fenced else _HEADING_RE.match(line)
        dated = not fenced and _DATED_LINE_RE.match(line)
        if m or dated or (buf and size + len(line) > CHUNK_CHARS):
            flush()
            buf, size = [], 0
            if m:
                head = m.group(1)[:200]
                continue
            if dated:
                head = line.strip("* ")[:200]
        while len(line) > CHUNK_CHARS:
            out.append((head, line[:CHUNK_CHARS]))
            line = line[CHUNK_CHARS:]
        buf.append(line)
        size += len(line) + 1
    flush()
    return out[:MAX_CHUNKS_PER_FILE]


def day_in(text):
    """The first real date in `text` as "YYYY-MM-DD" (2026-01-31 or 31 Jan 2026), or ""."""
    for y, m, d, d2, name, y2 in _DATE_RE.findall(text):
        try:
            return (date(int(y), int(m), int(d)) if y else
                    date(int(y2), _MONTHS.index(name[:3].lower()) + 1, int(d2))).isoformat()
        except ValueError:
            continue
    return ""


def dated_chunks(path, mtime, text):
    """[(heading, body, day)]: the date in the heading, else of the dated heading above it, else in the file
    name, else the file's last change."""
    day = day_in(os.path.basename(path)) or date.fromtimestamp(mtime).isoformat()
    out = []
    for head, body in chunks(text):
        day = day_in(head) or day
        out.append((head, body, day))
    return out


# ── The index file ───────────────────────────────────────────────────────────

def _connect(create=False):
    path = index_path()
    if not os.path.exists(path):
        if not create:
            return None
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
    con = sqlite3.connect(path, timeout=10)
    con.execute("PRAGMA journal_mode=WAL")
    if con.execute("PRAGMA user_version").fetchone()[0] != VERSION:
        con.executescript("BEGIN IMMEDIATE; DROP TABLE IF EXISTS chunks; DROP TABLE IF EXISTS files; "
                          f"DROP TABLE IF EXISTS meta; {_SCHEMA} PRAGMA user_version={VERSION}; COMMIT;")
    return con


def _sha(text):
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def refreshed_at():
    """Time of the last finished refresh, or None when the index was never built."""
    try:
        con = _connect()
        if con is None:
            return None
        try:
            row = con.execute("SELECT v FROM meta WHERE k='refreshed_at'").fetchone()
        finally:
            con.close()
        return float(row[0]) if row else None
    except (sqlite3.Error, ValueError):
        return None


def refresh(sources, exclude=()):
    """One refresh pass. None at once when another process or thread holds the lock, else the counts."""
    lock = _lock_path()
    os.makedirs(os.path.dirname(lock), mode=0o700, exist_ok=True)
    fd = os.open(lock, os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        try:
            lock_fd(fd, blocking=False)
        except OSError:
            return None
        return _refresh_locked(sources, exclude)
    finally:
        os.close(fd)


def _refresh_locked(sources, exclude):
    t0 = time.monotonic()
    con = _connect(create=True)
    read, gone, seen = 0, [], set()
    try:
        known = {p: (i, s, m, pr) for i, p, pr, s, m in con.execute("SELECT id, path, project, size, mtime FROM files")}
        for path, project in walk(sources, exclude):
            if len(seen) >= MAX_FILES:
                break
            try:
                st = os.stat(path)
            except OSError:
                continue
            if st.st_size > MAX_FILE_BYTES:
                continue
            seen.add(path)
            old = known.get(path)
            if old and old[1:] == (st.st_size, st.st_mtime, project):
                continue
            try:
                with open(path, "rb") as f:
                    text = f.read(MAX_FILE_BYTES).decode("utf-8", "replace")
            except OSError:
                seen.discard(path)
                continue
            if old:
                fid = old[0]
                con.execute("DELETE FROM chunks WHERE rowid BETWEEN ? AND ?", (fid * 10000, fid * 10000 + 9999))
                con.execute("UPDATE files SET project=?, size=?, mtime=?, sha=? WHERE id=?",
                            (project, st.st_size, st.st_mtime, _sha(text), fid))
            else:
                fid = con.execute("INSERT INTO files(path, project, size, mtime, sha) VALUES(?,?,?,?,?)",
                                  (path, project, st.st_size, st.st_mtime, _sha(text))).lastrowid
            con.executemany("INSERT INTO chunks(rowid, heading, body, path, project, sha, day) VALUES(?,?,?,?,?,?,?)",
                            [(fid * 10000 + i, h, b, path, project, _sha(h + "\n" + b), day)
                             for i, (h, b, day) in enumerate(dated_chunks(path, st.st_mtime, text))])
            read += 1
            if read % 200 == 0:
                con.commit()
        gone = [(p, v[0]) for p, v in known.items() if p not in seen]
        for _p, fid in gone:
            con.execute("DELETE FROM chunks WHERE rowid BETWEEN ? AND ?", (fid * 10000, fid * 10000 + 9999))
            con.execute("DELETE FROM files WHERE id=?", (fid,))
        con.execute("INSERT OR REPLACE INTO meta VALUES('refreshed_at', ?)", (str(time.time()),))
        con.commit()
    finally:
        con.close()
    counts = {"files_seen": len(seen), "files_read": read, "files_removed": len(gone)}
    audit_line("project_index_refreshed", (time.monotonic() - t0) * 1000, counts)
    return counts


def _refresh_quietly(sources, exclude):
    try:
        refresh(sources, exclude)
    except Exception as e:
        logging.getLogger("codec_project_index").warning("index not refreshed, answers use the old one: %s", type(e).__name__)


def ensure_fresh(sources, exclude=()):
    """Start a background refresh when the index is older than STALE_S. Returns refreshed_at() as it was."""
    global _thread
    at = refreshed_at()
    if at is not None and time.time() - at <= STALE_S:
        return at
    with _thread_lock:
        if _thread is None or not _thread.is_alive():
            _thread = threading.Thread(target=_refresh_quietly, args=(list(sources), tuple(exclude)),
                                       name="project-index", daemon=True)
            _thread.start()
    return at


# ── Search ───────────────────────────────────────────────────────────────────

def terms(query):
    """The query's content words, each quoted, so nothing in a query is FTS5 syntax."""
    from codec_memory import _COMMON_WORDS, _sanitize_fts_query
    out = []
    for w in re.findall(r"\w+", _sanitize_fts_query(query or "").lower()):
        if w not in _COMMON_WORDS and w not in _STOP and w not in out:
            out.append(w)
    return [f'"{w}"' for w in out[:12]]


def _weight(path, day):
    try:
        age = max(0, (date.today() - date.fromisoformat(day)).days)
    except (TypeError, ValueError):
        age = 3650
    return (1 + RECENT * 0.5 ** (age / HALF_LIFE_DAYS)) * (BOARD if _BOARD_RE.search(os.path.basename(path)) else 1)


def search(query, prefixes=None, limit=6):
    """[(project, path, heading, snippet, body, day)], best first, identical chunks once. `prefixes` (real
    paths, folders ending in os.sep) limits the search to one project."""
    words = terms(query)
    con = _connect() if words else None
    if con is None:
        return []
    where, args = "", []
    if prefixes:
        where = " AND (" + " OR ".join("substr(path, 1, ?) = ?" for _ in prefixes) + ")"
        for p in prefixes:
            args += [len(p), p]
    try:
        rows = con.execute("SELECT project, path, heading, snippet(chunks, 1, '', '', '...', 16), body, day, sha, "
                           "bm25(chunks, 4.0, 1.0) * CASE WHEN rowid IN (SELECT rowid FROM chunks WHERE chunks MATCH ?) "
                           f"THEN ? ELSE 1 END AS fit FROM chunks WHERE chunks MATCH ?{where} ORDER BY fit LIMIT ?",
                           [" AND ".join(words), 1 + 2 / len(words) ** 2, " OR ".join(words), *args, POOL]).fetchall()
    except sqlite3.Error:
        return []
    finally:
        con.close()
    best = {}
    for r in sorted(rows, key=lambda r: r[7] * _weight(r[1], r[5])):  # BM25 in SQLite: lower is better
        best.setdefault(r[6], r[:6])
    return list(best.values())[:limit]


def files_under(prefixes):
    """Real paths of indexed files under `prefixes`, sorted."""
    con = _connect()
    if con is None:
        return []
    try:
        rows = [r[0] for r in con.execute("SELECT path FROM files ORDER BY path")]
    finally:
        con.close()
    return [p for p in rows if any(p == x or p.startswith(x) for x in prefixes)]
