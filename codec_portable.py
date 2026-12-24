"""The operating system calls that differ on Windows, in one place (docs/WINDOWS-PORT-DESIGN.md).

On macOS and Linux every function here makes the very call its caller made before, so nothing changes
there. Stdlib only, imports nothing from CODEC.

- `probe(pid)`: `os.kill(pid, 0)`. On Windows signal 0 is Ctrl+C and any other number ends the process,
  so there it asks the system, and raises the same errors.
- `started_at(pid)`: when a process started, as text. Windows gives a process number to a new process
  soon after the old one ends, so a stored number is only good together with this.
- `is_link(path)`: `os.path.islink`, and on Windows a junction too. A junction is a folder link that any
  user can make and that islink does not see.
- `open_nofollow(path, flags, mode)`: `os.open` with O_NOFOLLOW, which Windows does not have.
- `time_text(when, fmt)`: `strftime` with "%-d" (no leading zero), which Windows spells "%#d".
"""
from __future__ import annotations

import errno
import os
import stat
import sys

WINDOWS = sys.platform == "win32"
NONBLOCK = getattr(os, "O_NONBLOCK", 0)     # a read of a pipe someone put there must not wait for a writer

_QUERY_AND_WAIT = 0x1000 | 0x00100000       # PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE
_ACCESS_DENIED = 5
_WAIT_TIMEOUT = 258                         # the process has not ended


def _kernel32():
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.OpenProcess.restype = wintypes.HANDLE
    k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k.WaitForSingleObject.restype = wintypes.DWORD
    k.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    k.GetProcessTimes.restype = wintypes.BOOL
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    return k


def _windows_process(pid: int) -> str:
    """The start time of a running process. Raises what os.kill(pid, 0) raises elsewhere."""
    import ctypes
    from ctypes import wintypes
    if not 0 < pid < 1 << 32:
        raise ProcessLookupError(errno.ESRCH, "No such process")
    k = _kernel32()
    handle = k.OpenProcess(_QUERY_AND_WAIT, False, pid)
    if not handle:
        if ctypes.get_last_error() == _ACCESS_DENIED:
            raise PermissionError(errno.EPERM, "Operation not permitted")
        raise ProcessLookupError(errno.ESRCH, "No such process")
    try:
        # An ended process can still be opened while somebody holds it, a parent for example.
        if k.WaitForSingleObject(handle, 0) != _WAIT_TIMEOUT:
            raise ProcessLookupError(errno.ESRCH, "No such process")
        times = [wintypes.FILETIME() for _ in range(4)]
        if not k.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            return ""
        return str(times[0].dwHighDateTime << 32 | times[0].dwLowDateTime)
    finally:
        k.CloseHandle(handle)


def probe(pid: int) -> None:
    """Return when the process runs. ProcessLookupError when it does not, PermissionError when it does
    and belongs to somebody else."""
    if WINDOWS:
        _windows_process(int(pid))
    else:
        os.kill(pid, 0)


def started_at(pid: int) -> str:
    """When the process started, as text to compare, or "" when that cannot be read."""
    if WINDOWS:
        try:
            return _windows_process(int(pid))
        except (OSError, ValueError):
            return ""
    import subprocess
    try:
        out = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
        return out.stdout.strip()
    except Exception:
        return ""


def is_link(path) -> bool:
    """True for a symbolic link, and on Windows for a junction."""
    if os.path.islink(path):
        return True
    if not WINDOWS:
        return False
    try:
        return os.lstat(path).st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
    except (OSError, ValueError):
        return False


def open_nofollow(path, flags: int, mode: int = 0o777) -> int:
    """`os.open`, refused with ELOOP when the last part of `path` is a link."""
    if not WINDOWS:
        return os.open(path, flags | os.O_NOFOLLOW, mode)
    if is_link(path):
        raise OSError(errno.ELOOP, os.strerror(errno.ELOOP), os.fspath(path))
    # A link can still be put there between that look and the open. So nothing is emptied by the open
    # itself, and what was opened must be what the path names afterwards, link or not.
    fd = os.open(path, (flags & ~os.O_TRUNC) | os.O_BINARY | os.O_NOINHERIT, mode)
    try:
        if is_link(path) or not os.path.samestat(os.lstat(path), os.fstat(fd)):
            raise OSError(errno.ELOOP, os.strerror(errno.ELOOP), os.fspath(path))
        if flags & os.O_TRUNC:
            os.ftruncate(fd, 0)
    except BaseException:
        os.close(fd)
        raise
    return fd


def time_text(when, fmt: str) -> str:
    return when.strftime(fmt.replace("%-", "%#") if WINDOWS else fmt)
