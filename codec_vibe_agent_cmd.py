"""Vibe coding agent, step 3c: run one approved command inside a macOS sandbox (docs/VIBE-AGENT-DESIGN.md, section 7).

The agent never starts a command by itself: the owner approves the exact text first (codec_vibe_agent.py).
This module only runs it, and runs it with the least it needs:

  reads    the system, the usual toolchains in the home folder, and this project; nothing else in the
           home folder, no other project, no keys, no CODEC state, not the project's own .vibe folder
  writes   this project (never .vibe, nor .git's hooks and config) and one temporary folder made for the command
  network  none; or, when the owner ticked it, web ports and name lookups only, never this Mac
  apps     no Apple Events, no clipboard, no keychain service, no screen, no camera, no microphone
  limits   a time limit (the whole process group is stopped), no input, a size limit on files it writes,
           and the output kept as its first 4 KB and last 12 KB; CODEC itself (never the command) may copy
           the first 1 MB of it to a file of the run (P-043, docs/VIBE-AGENT-SPILL-DESIGN.md)

The sandbox is `sandbox-exec` with a profile written for each command. Nothing runs outside it:
where it is not available, `available()` is false and the agent is not offered `run_check`.
"""
from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass

try:
    import resource
except ImportError:  # Windows has no process limits of this kind
    resource = None

import codec_envscrub
import codec_portable

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
DEFAULT_TIMEOUT = 60
MAX_TIMEOUT = 300
HEAD_BYTES = 4 * 1024
TAIL_BYTES = 12 * 1024
SPILL_BYTES = 1024 * 1024       # the most one kept output file holds, its end line included (P-043)
_SPILL_ROOM = 256               # left free at the end of a full file for that end line
MAX_COMMAND_CHARS = 500
STOP_GRACE_SECONDS = 2.0
_EXTRA_PATH = ("/opt/homebrew/bin", "/usr/local/bin")
# Variables that make a shell run extra code before the command (a startup file,
# options, a trace prompt, exported functions). An agent command never inherits them.
_SHELL_HOOK_VARS = ("BASH_ENV", "ENV", "SHELLOPTS", "BASHOPTS", "PS4")
# Toolchains that live in the home folder: readable, so node, python, ruby and the like start from there.
# Of ~/.local only the parts interpreters need (owner decision D-23, docs/VIBE-SANDBOX-NARROW-DESIGN.md):
# the bin folder, Python's user packages, pipx's venvs (old and new home) and uv's Pythons and tools.
# The rest of ~/.local/share and ~/.local/state (app logins, keys, uv's saved credentials) stays closed.
TOOLCHAINS = (".nvm", ".pyenv", ".volta", ".bun", ".deno", ".cargo", ".rustup",
              ".local/bin", ".local/lib",
              ".local/pipx/venvs", ".local/pipx/shared", ".local/pipx/py",
              ".local/share/pipx/venvs", ".local/share/pipx/shared", ".local/share/pipx/py",
              ".local/share/uv/python", ".local/share/uv/tools",
              ".rbenv", ".asdf", "Library/Python", "go")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_DENIED_HINT = re.compile(r"operation not permitted|not permitted|permission denied", re.I)


# A few lines of perl around the command: they stop its whole process group after the time limit even if
# CODEC itself is gone (a restart, a crash). macOS has no `timeout` command. Exit codes pass through.
_WATCHDOG = ('my $t = shift; my $pid = fork(); if (!$pid) { exec @ARGV; exit 127 } '
             '$SIG{ALRM} = sub { kill "-KILL", $$ }; alarm $t; waitpid($pid, 0); '
             'exit($? & 127 ? 128 + ($? & 127) : $? >> 8);')
BACKSTOP_SECONDS = 5            # the watchdog fires this long after the limit CODEC enforces itself


def argv(profile_file: str, command: str, seconds: float) -> list[str]:
    """The watchdog runs outside the sandbox (a sandboxed process may signal only itself) and starts the sandboxed shell."""
    return ["/usr/bin/perl", "-e", _WATCHDOG, str(int(seconds) + BACKSTOP_SECONDS),
            SANDBOX_EXEC, "-f", profile_file, "/bin/bash", "-c", command]


class Refused(Exception):
    """The command is not one the agent may ask the owner about."""


def available() -> bool:
    return sys.platform == "darwin" and os.path.exists(SANDBOX_EXEC)


def check_command(command) -> str:
    """The same checks as step 2b's play button: text, one line, not obviously dangerous."""
    import codec_vibe_runner as vr
    try:
        return vr._check_command(command)
    except Exception as e:                      # VibeError carries the reason in .message
        raise Refused(getattr(e, "message", str(e))) from None


def _q(path: str) -> str:
    return '"' + str(path).replace("\\", "\\\\").replace('"', '\\"') + '"'


_RX_META = set(".^$*+?()[]{}|\\")


def _rx(path: str) -> str:
    """A real path as regex text that matches only itself."""
    return "".join("\\" + c if c in _RX_META else c for c in path)


def _ci(word: str) -> str:
    """A name as regex text that matches it in any letter case (APFS is case-insensitive)."""
    return "".join(f"[{c.upper()}{c.lower()}]" if c.isalpha() else ("[.]" if c == "." else _rx(c)) for c in word)


def _attached_rules(project: str) -> str:
    """The lines an attached folder adds (owner decision R-17, docs/VIBE-ATTACH-FOLDER-DESIGN.md). They only take
    rights away: no write to a .git entry at any depth, to a git config or hooks folder at any depth (nested repos,
    submodules under .git/modules, worktrees), no reading of a secret-looking file's content, and (owner decision
    S-05, 17 Nov 2026) no write to a .env* file or into the D-23 names (.vscode, .idea, ...) at any depth."""
    if any(c in project for c in '"\\\n\r') or not project.startswith("/"):
        raise Refused("The attached folder's path has characters the sandbox cannot use, so no command was run.")
    import codec_vibe_projects as vp
    at = "^" + _rx(project.rstrip("/")) + "/(.+/)?"
    git = at + _ci(".git")
    writes = [git + "$",
              git + "/(.+/)?" + _ci("config") + "$",
              git + "/(.+/)?" + _ci("config.worktree") + "$",
              git + "/(.+/)?" + _ci("hooks") + "$",
              git + "/(.+/)?" + _ci("hooks") + "/",
              at + _ci(".env") + "[^/]*$"]                      # no write to a .env* file at any depth (S-05)
    for name in sorted(vp._AGENT_BLOCKED_SEGMENTS):             # nor into the D-23 names at any depth (S-05)
        writes += [at + _ci(name) + "$", at + _ci(name) + "/"]
    reads = ([at + _ci(pre) + "[^/]*$" for pre in vp._BLOCKED_NAME_PREFIXES]
             + [at + "[^/]*" + _ci(ext) + "$" for ext in vp._BLOCKED_EXTS])
    return (";; an attached folder: no write to a .git entry, a git config or a hooks folder, a .env* file or a D-23 name at any depth (R-17, S-05)\n"
            "(deny file-write*\n" + "\n".join(f'    (regex #"{r}")' for r in writes) + ")\n"
            ";; nor reading what is in a secret-looking file of it (.env, keys, credentials; R-14)\n"
            "(deny file-read-data\n" + "\n".join(f'    (regex #"{r}")' for r in reads) + ")\n")


def profile(project: str, vibe_root: str, home: str, temp: str, network: bool, *, attached: bool = False) -> str:
    """The sandbox profile for one command. Paths are real paths. attached: the project is a folder the owner
    attached (P-050); its extra refusals are added. Without it the text is exactly what it was before."""
    chains = "\n".join(f"    (subpath {_q(os.path.join(home, t))})" for t in TOOLCHAINS)
    net = ('(allow network-outbound (literal "/private/var/run/mDNSResponder") (remote udp "*:53") (remote tcp "*:53") '
           '(remote ip "*:80") (remote ip "*:443"))\n(deny network-outbound (remote ip "localhost:*"))'
           if network else "(deny network*)")
    return f'''(version 1)
(deny default)
(import "bsd.sb")

;; reads: the system and the toolchains, this project; not the rest of the home folder, other projects, keys or CODEC state
(allow file-read*)
(deny file-read* (subpath {_q(home)}))
(deny file-read* (subpath {_q(vibe_root)}))
(allow file-read*
{chains}
    (subpath {_q(project)})
    (subpath {_q(temp)}))
(deny file-read*
    (subpath {_q(os.path.join(home, ".ssh"))}) (subpath {_q(os.path.join(home, ".aws"))}) (subpath {_q(os.path.join(home, ".gnupg"))})
    (subpath {_q(os.path.join(home, ".config/gh"))}) (subpath {_q(os.path.join(home, ".codec"))})
    (subpath "/Library/Keychains") (subpath {_q(os.path.join(project, ".vibe"))}))
(allow file-read-metadata (subpath {_q(home)}))

;; writes: this project (never its .vibe folder) and this command's own temporary folder
(allow file-write*
    (subpath {_q(project)})
    (subpath {_q(temp)})
    (literal "/dev/null") (literal "/dev/tty") (regex #"^/dev/ttys[0-9]+$") (literal "/dev/dtracehelper"))
(deny file-write* (subpath {_q(os.path.join(project, ".vibe"))}))
;; nor the parts of its git folder that run code later or send git elsewhere: the hooks and the config, and the
;; .git entry itself, so it cannot be created, renamed away or swapped for a prepared one (D-23)
(deny file-write*
    (literal {_q(os.path.join(project, ".git"))})
    (literal {_q(os.path.join(project, ".git", "config"))})
    (subpath {_q(os.path.join(project, ".git", "hooks"))}))
{_attached_rules(project) if attached else ""}
;; programs it may start, and the few system services a runtime asks for
(allow process-exec*)
(allow process-fork)
(allow signal (target self))
(allow sysctl-read)
(allow file-ioctl)
(allow mach-lookup
    (global-name "com.apple.system.logger")
    (global-name "com.apple.system.notification_center")
    (global-name "com.apple.system.opendirectoryd.libinfo")
    (global-name "com.apple.system.opendirectoryd.membership")
    (global-name "com.apple.cfprefsd.daemon")
    (global-name "com.apple.cfprefsd.agent")
    (global-name "com.apple.trustd")
    (global-name "com.apple.trustd.agent")
    (global-name "com.apple.SystemConfiguration.configd")
    (global-name "com.apple.SystemConfiguration.DNSConfiguration"))
(allow ipc-posix-shm*)
(allow iokit-open (iokit-registry-entry-class "IOSurfaceRootUserClient"))

;; never: other apps, the clipboard, the keychain service, the screen, the camera, the microphone
(deny mach-lookup
    (global-name "com.apple.coreservices.appleevents")
    (global-name "com.apple.pasteboard.1")
    (global-name "com.apple.SecurityServer")
    (global-name "com.apple.securityd")
    (global-name "com.apple.screencapture.interactive")
    (global-name "com.apple.windowserver.active")
    (global-name "com.apple.CoreServices.coreservicesd")
    (global-name "com.apple.lsd.mapdb")
    (global-name-prefix "com.apple.tccd")
    (global-name-prefix "com.apple.accessibility"))
(deny device-camera)
(deny device-microphone)

;; network
{net}
'''


def command_env(temp: str) -> dict:
    """The environment of a command: secret-looking variables removed, tools told to stay quiet and local."""
    env = codec_envscrub.scrub(os.environ)       # the shared rule (P-084)
    env.setdefault("LC_ALL", "C.UTF-8")
    env.pop("SSH_AUTH_SOCK", None)
    for name in [k for k in env if k in _SHELL_HOOK_VARS or k.startswith("BASH_FUNC_")]:
        env.pop(name, None)
    path = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    for extra in _EXTRA_PATH:
        if extra not in path:
            path.append(extra)
    env.update(PATH=os.pathsep.join(path), TMPDIR=temp, CI="1", BROWSER="none",
               GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0",
               npm_config_cache=os.path.join(temp, "npm-cache"), npm_config_update_notifier="false",
               npm_config_fund="false", npm_config_audit="false", PIP_DISABLE_PIP_VERSION_CHECK="1")
    return env


def _limits() -> None:          # runs in the child between fork and exec: no imports, no locks
    try:
        resource.setrlimit(resource.RLIMIT_FSIZE, (256 * 1024 ** 2, 256 * 1024 ** 2))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except (ValueError, OSError):
        pass


@dataclass
class Result:
    exit_code: int | None       # None when it was stopped or timed out
    output: str
    seconds: float
    timed_out: bool = False
    stopped: bool = False
    cut_bytes: int = 0          # how much of the output was left out
    denied: bool = False        # the sandbox said "not permitted" somewhere in the output
    spilled: bool = False       # the spill file holds the output (its first SPILL_BYTES), complete and closed


def clean(data: bytes) -> str:
    """Output bytes as the model reads them: UTF-8, colour codes removed, Windows line ends made plain."""
    return _ANSI.sub("", data.decode("utf-8", errors="replace")).replace("\r\n", "\n")


def _open_spill(path):
    """The engine's own file for the whole output (0600, never through a link), or None when there is none."""
    if not path:
        return None
    try:
        fd = codec_portable.open_nofollow(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    except OSError:
        return None
    return os.fdopen(fd, "wb")


class _Collector:
    """Keeps the first HEAD_BYTES and the last TAIL_BYTES of what a process prints, and counts the rest.

    With a spill file (P-043) it also copies what it reads into that file as it comes, up to SPILL_BYTES in all; past
    that it only counts, and close_spill() ends the file with a line that says how much there was. A file that cannot
    be written is given up, never the reading: the pipe must keep draining or the command would block."""

    def __init__(self, spill=None):
        self.head = bytearray()
        self.tail = bytearray()
        self.total = 0
        self._spill = spill
        self._saved = 0
        self._spill_ok = spill is not None
        self._lock = threading.Lock()       # the reader thread adds while the runner closes and reads

    def add(self, chunk: bytes) -> None:
        with self._lock:
            self.total += len(chunk)
            if self._spill is not None:
                self._copy(chunk)
            room = HEAD_BYTES - len(self.head)
            if room > 0:
                self.head += chunk[:room]
                chunk = chunk[room:]
            if chunk:
                self.tail += chunk
                if len(self.tail) > TAIL_BYTES:
                    del self.tail[:len(self.tail) - TAIL_BYTES]

    def _copy(self, chunk: bytes) -> None:
        part = chunk[:max(0, SPILL_BYTES - _SPILL_ROOM - self._saved)]
        if not part:
            return
        try:
            self._spill.write(part)
            self._saved += len(part)
        except (OSError, ValueError):
            self._give_up()

    def _give_up(self) -> None:
        self._spill_ok = False
        try:
            self._spill.close()
        except (OSError, ValueError):
            pass
        self._spill = None

    def close_spill(self) -> bool:
        """Finish the spill file. True when it holds the output (up to the cap, then the end line). Safe to call twice."""
        with self._lock:
            if self._spill is None:
                return self._spill_ok
            try:
                if self.total > self._saved:
                    self._spill.write((f"\n... (the command printed {self.total} bytes in all; this file keeps the first "
                                       f"{self._saved}, and the end of the output is in the result) ...\n").encode())
                self._spill.close()
            except (OSError, ValueError):
                self._spill_ok = False
            self._spill = None
            return self._spill_ok

    def text(self) -> tuple[str, int]:
        with self._lock:
            cut = max(0, self.total - len(self.head) - len(self.tail))
            body = bytes(self.head) + (f"\n... ({cut} bytes left out) ...\n".encode() if cut else b"") + bytes(self.tail)
        return clean(body), cut


def _stop_group(proc: subprocess.Popen) -> None:
    for sig, wait in ((signal.SIGTERM, STOP_GRACE_SECONDS), (signal.SIGKILL, 2.0)):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            proc.wait(timeout=wait)
            return
        except subprocess.TimeoutExpired:
            continue


def run(project, vibe_root, command: str, *, network: bool = False, timeout: float = DEFAULT_TIMEOUT,
        stop_event: threading.Event | None = None, spill=None, attached: bool = False) -> Result:
    """Run one command in the sandbox, in the project folder. Never raises for what the command does.

    `spill` is a path CODEC chose for a copy of the output (P-043); this process writes it, never the command.
    `attached`: the project is an attached folder (P-050), so the profile adds its refusals (R-17)."""
    if not available():
        raise Refused("The sandbox is not available on this computer, so no command was run.")
    timeout = max(1.0, min(float(timeout), MAX_TIMEOUT))
    proj = os.path.realpath(str(project))
    root = os.path.realpath(str(vibe_root))
    home = os.path.realpath(os.path.expanduser("~"))
    temp = os.path.realpath(tempfile.mkdtemp(prefix="vibe-agent-"))
    prof_file = None
    box = None
    t0 = time.monotonic()
    try:
        fd, prof_file = tempfile.mkstemp(prefix="vibe-agent-", suffix=".sb", dir=temp)
        with os.fdopen(fd, "w") as f:
            f.write(profile(proj, root, home, temp, bool(network), attached=True) if attached
                    else profile(proj, root, home, temp, bool(network)))
        proc = subprocess.Popen(argv(prof_file, command, timeout), cwd=proj, env=command_env(temp),
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                start_new_session=True, preexec_fn=_limits)
        box = _Collector(_open_spill(spill))

        def pump():
            try:
                while True:
                    chunk = os.read(proc.stdout.fileno(), 65536)
                    if not chunk:
                        break
                    box.add(chunk)
            except (OSError, ValueError):
                pass

        reader = threading.Thread(target=pump, daemon=True)
        reader.start()
        timed_out = stopped = False
        while proc.poll() is None:
            if stop_event is not None and stop_event.is_set():
                stopped = True
                break
            if time.monotonic() - t0 > timeout:
                timed_out = True
                break
            time.sleep(0.05)
        if timed_out or stopped:
            _stop_group(proc)
        else:
            try:
                os.killpg(proc.pid, signal.SIGKILL)     # what the command left behind
            except (ProcessLookupError, PermissionError):
                pass
        reader.join(timeout=2)
        try:
            proc.stdout.close()
        except Exception:
            pass
        spilled = box.close_spill()
        text, cut = box.text()
        return Result(None if (timed_out or stopped) else proc.returncode, text, round(time.monotonic() - t0, 1), timed_out, stopped, cut,
                      bool(_DENIED_HINT.search(text)), spilled)
    finally:
        if box is not None:
            box.close_spill()
        shutil.rmtree(temp, ignore_errors=True)
