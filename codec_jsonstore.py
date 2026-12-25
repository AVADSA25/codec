"""Cross-process-safe JSON persistence for ~/.codec/*.json (PR-4C, C-3/C-4).

Two primitives shared by the multi-daemon JSON writers (notifications.json,
pending_questions.json, …) which previously each rolled their own write and used
only per-process `threading.Lock`s:

- `atomic_write_json(path, data)` — durable atomic write: a unique same-dir tmp,
  `flush` + `os.fsync`, `os.replace`, `chmod 0600`. A reader never observes a
  half-written file (fixes the notifications.json corruption → fake-sample reseed,
  C-3).
- `file_lock(path)` — a context manager taking an exclusive lock (`lock_fd`) on a
  dedicated `<path>.lock` sidecar (NOT the data file, whose inode is swapped by
  the atomic replace). Hold it across a whole read→modify→write so two PROCESSES
  can't interleave and lose each other's append (fixes the pending_questions.json
  lost-question race, C-4). Per-open-fd + non-reentrant (like a `threading.Lock`).
- `lock_fd(fd)` / `unlock_fd(fd)` — the lock itself, for modules that keep a lock file
  open: `fcntl.flock` on macOS and Linux, one locked byte on Windows.
"""
from __future__ import annotations

import builtins
import errno
import io
import json
import os
import tempfile
import time
from contextlib import contextmanager
from typing import Any, Iterator

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
    import msvcrt
    import socket

# Windows locks bytes of a file and refuses reads of them, so lock_fd takes one byte far past
# the end: the file stays readable while it is locked.
_LOCK_BYTE = 1 << 30
_LOCK_POLL_S = 0.05
_REPLACE_WAIT_S = 2.0
_READ_WAIT_S = 1.0


def _windows_lock(fd: int, mode: int) -> None:
    at = os.lseek(fd, 0, os.SEEK_CUR)
    os.lseek(fd, _LOCK_BYTE, os.SEEK_SET)
    try:
        msvcrt.locking(fd, mode, 1)
    finally:
        os.lseek(fd, at, os.SEEK_SET)


def lock_fd(fd: int, blocking: bool = True) -> None:
    """Take the exclusive lock on the open file `fd`, held until `unlock_fd` or the file is closed.
    With blocking=False raises BlockingIOError while another open file holds it."""
    if fcntl:
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        return
    while True:
        try:
            return _windows_lock(fd, msvcrt.LK_NBLCK)
        except OSError as e:
            if e.errno not in (errno.EACCES, errno.EDEADLK):
                raise
        if not blocking:
            raise BlockingIOError(errno.EWOULDBLOCK, "locked by another open file")
        time.sleep(_LOCK_POLL_S)


def unlock_fd(fd: int) -> None:
    if fcntl:
        fcntl.flock(fd, fcntl.LOCK_UN)
    else:
        _windows_lock(fd, msvcrt.LK_UNLCK)


if fcntl is None:
    # Windows refuses to replace a file another process has open, even for a read that lasts a
    # millisecond, and refuses to read a file that is just being replaced. Every CODEC process
    # imports this module, so both retries live here once instead of at each of those calls. The
    # read matters most: about ninety places take "cannot be read" for "not there yet", and some
    # of them then write their empty default over the file.
    _os_replace = os.replace
    _io_open = io.open

    def _replace_with_retry(src, dst, **kwargs):
        end = time.monotonic() + _REPLACE_WAIT_S
        while True:
            try:
                return _os_replace(src, dst, **kwargs)
            except PermissionError:
                if time.monotonic() >= end or os.path.isdir(dst):
                    raise
                time.sleep(0.02)

    def _open_with_retry(file, mode="r", *args, **kwargs):
        end = time.monotonic() + _READ_WAIT_S
        while True:
            try:
                return _io_open(file, mode, *args, **kwargs)
            except PermissionError:
                if set(mode) & set("wax+") or time.monotonic() >= end or os.path.isdir(file):
                    raise
                time.sleep(0.02)

    os.replace = _replace_with_retry
    builtins.open = io.open = _open_with_retry

    # "localhost" is ::1 first on Windows, and a port nobody listens on there takes two seconds to say so. Ollama
    # and CODEC's own servers listen on 127.0.0.1 only, and every request to a model opens a new connection.
    _getaddrinfo = socket.getaddrinfo

    def _ipv4_first(host, *args, **kwargs):
        found = _getaddrinfo(host, *args, **kwargs)
        if host in ("localhost", b"localhost"):
            found.sort(key=lambda a: a[0] != socket.AF_INET)
        return found

    socket.getaddrinfo = _ipv4_first


def atomic_write_json(
    path: Any,
    data: Any,
    *,
    default: Any = None,
    sort_keys: bool = False,
    indent: Any = 2,
) -> None:
    """Atomically write `data` as JSON to `path` (tmp + fsync + replace, 0600).

    `default` is the json.dump fallback serializer (pass `str` for datetime/Path
    values — Fix #9 Phase 0, so this primitive subsumes the hand-rolled
    `default=str` helpers). `sort_keys` forces deterministic key ordering for
    callers that need stable diffs/hashes. Both default to the prior behavior.
    `indent=None` writes compact JSON, byte for byte what a plain
    `json.dump(data, f)` wrote (P-082: the auth sessions and E2E key files).
    """
    path = str(path)
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=indent, default=default, sort_keys=sort_keys)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


@contextmanager
def file_lock(path: Any) -> Iterator[None]:
    """Exclusive cross-process lock on `<path>.lock` for the duration of the
    block. Use around a read-modify-write of `path` so concurrent daemons
    serialize instead of clobbering each other.

    A7 / SR-11: the `open()` is now inside the try-block, paired with a
    finally close. Previously, if a path issue caused open() to succeed but
    something raised between open() and the body's try-block, the lock-
    sidecar file handle leaked in LOCK_EX state until GC.
    """
    path = str(path)
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    lock_file = None
    try:
        lock_file = open(path + ".lock", "w")
        lock_fd(lock_file.fileno())
        yield
    finally:
        if lock_file is not None:
            try:
                unlock_fd(lock_file.fileno())
            except Exception:
                pass
            try:
                lock_file.close()
            except Exception:
                pass


_MISSING = object()


def merge_changes(current: Any, base: Any, new: Any) -> Any:
    """`current` with only what changed from `base` to `new` applied (P-083).

    For a writer that loads a state file, works for a long time, then saves: run
    it inside `read_modify_write` with `base` = the state it loaded and `new` =
    the state it ends with. Keys it removed are removed, keys it added or changed
    are written, every other key keeps the value in the file now (a concurrent
    writer's update), and dicts on both sides are merged key by key. A file that is
    not a JSON object is replaced by `new`. Pure."""
    if not isinstance(new, dict) or not isinstance(base, dict) or not isinstance(current, dict):
        return new
    out = dict(current)
    for key in base.keys() - new.keys():
        out.pop(key, None)
    for key, value in new.items():
        old = base.get(key, _MISSING)
        if isinstance(value, dict) and isinstance(old, dict) and isinstance(out.get(key), dict):
            out[key] = merge_changes(out[key], old, value)
        elif old is _MISSING or old != value:
            out[key] = value
    return out


def read_modify_write(
    path: Any,
    mutate_fn,
    *,
    default_factory=dict,
    default: Any = None,
    sort_keys: bool = False,
) -> Any:
    """Lock + read + mutate + atomic-write `path` as one cross-process-safe unit.

    Holds `file_lock(path)` across the whole read-modify-write so concurrent
    daemons can't lose each other's update (Fix #9 — standardizes the pattern so
    a future RMW site can't forget the lock). `mutate_fn(data)` receives the
    current parsed JSON (or `default_factory()` if the file is missing/corrupt)
    and returns the new value to persist. Returns the persisted value.
    `default`/`sort_keys` are forwarded to `atomic_write_json`.
    """
    path = str(path)
    with file_lock(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError, OSError) as e:
            if fcntl is None and isinstance(e, PermissionError):
                raise       # the file is there and in use: the default would replace what it holds
            data = default_factory()
        new_data = mutate_fn(data)
        atomic_write_json(path, new_data, default=default, sort_keys=sort_keys)
        return new_data
