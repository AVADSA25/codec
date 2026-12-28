"""CODEC's services on Windows: started at sign-in, kept running, stopped cleanly.

PM2 does this on the Studio and launchd in the Mac app. Windows brings neither, so this small program runs
the list in packaging/windows/services.json, one thread per service:

- A service that ends starts again after its restart_delay, then 1.5x later each time up to 15 s; a run of
  30 s takes it back to the start. After max_restarts runs shorter than a minute it is "errored". These are
  PM2's rules, except that PM2 then gives up for good: here it gets one try every 5 minutes, because nobody
  sits at a command line.
- One that keeps ending with code 0 has nothing to do (Telegram without a token): "stopped", same 5 minutes.
- A stop is Ctrl+C on the service's own hidden console (PM2 sends SIGINT too), then the end of the process
  when it still runs 5 s later.
- All services are in one Windows job, so they end with this program, however it ends. What a service starts
  is not in the job: a browser that CODEC opened stays open.
- Output goes to ~/.codec/logs/<name>.log: at most 10 MB, and the 10 MB before it in <name>.log.1.

Other processes read ~/.codec/supervisor_status.json through `jlist` (`pm2 jlist`'s shape) and ask through
~/.codec/supervisor_commands.json with `restart`, `stop` and `start`. A request holds names from the list,
never a command. docs/WINDOWS-PORT-DESIGN.md

    python codec_win_supervisor.py [run | start | open | quit | status | restart NAME | autostart on|off]
"""
from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback

import codec_jsonstore
import codec_portable

REPO = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~/.codec")
SERVICES = os.path.join(REPO, "packaging", "windows", "services.json")
STATUS, COMMANDS, LOCK = "supervisor_status.json", "supervisor_commands.json", "supervisor.lock"
PORT = 8090             # the dashboard's, as in services.json
RUN_KEY, RUN_NAME = r"Software\Microsoft\Windows\CurrentVersion\Run", "CODEC"

POLL_S = 1.0            # how soon a request is seen
STOP_WAIT_S = 5.0       # Ctrl+C, then this long until the process is ended
STEADY_S = 30.0         # a run this long takes the delay back to its start
SHORT_S = 60.0          # a shorter run counts toward max_restarts
MAX_DELAY_S = 15.0
RETRY_S = 300.0
LOG_MAX = 10 * 1024 * 1024

# Run by a second Python without a console of its own, so this program's console, if it has one, stays as it is.
_CTRL_C = ("import ctypes, sys; k = ctypes.WinDLL('kernel32'); k.SetConsoleCtrlHandler(None, True); "
           "sys.exit(not (k.AttachConsole(int(sys.argv[1])) and k.GenerateConsoleCtrlEvent(0, 0)))")


def _file(name: str) -> str:
    return os.path.join(HOME, name)


def _read(name: str) -> dict | None:
    """A JSON object of HOME, {} when the file is not there, None when it cannot be read."""
    try:
        with open(_file(name), encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


# ── For the rest of CODEC ────────────────────────────────────────────────────

def jlist() -> list:
    """The services as `pm2 jlist` entries. [] when the supervisor does not run."""
    state = _read(STATUS) or {}
    pid, apps = state.get("pid"), state.get("apps")
    if not isinstance(pid, int) or not isinstance(apps, list):
        return []
    started = codec_portable.started_at(pid)
    return apps if started and started == state.get("started") else []


def _app(name: str) -> dict:
    return next((a["pm2_env"] for a in jlist() if a.get("name") == name), {})


def _ask(change) -> None:
    def apply(c):
        c = c if isinstance(c, dict) else {}
        c["stopped"] = [n for n in c.get("stopped") or [] if isinstance(n, str)]
        c["restart"] = c["restart"] if isinstance(c.get("restart"), dict) else {}
        change(c)
        return c
    codec_jsonstore.read_modify_write(_file(COMMANDS), apply)


def _running() -> bool:
    """Does a supervisor hold the lock?"""
    fd = os.open(_file(LOCK), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        codec_jsonstore.lock_fd(fd, blocking=False)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


def _until(done, wait_s: float) -> bool:
    end = time.monotonic() + wait_s
    while not done():
        if time.monotonic() >= end:
            return False
        time.sleep(0.1)
    return True


def restart(name: str, wait_s: float = 30.0) -> bool:
    """Restart one service, or start one that was stopped. True when the new one runs."""
    if not _app(name):
        return False
    token = str(time.time_ns())

    def change(c):
        c["restart"][name] = token
        c["stopped"] = [n for n in c["stopped"] if n != name]
    _ask(change)
    if any(a["name"] == name and a["pid"] == os.getpid() for a in jlist()):
        return True                                  # its own restart: whoever waits for it holds it up
    return _until(lambda: _app(name).get("asked") == token and _app(name).get("status") == "online", wait_s)


def stop(name: str, wait_s: float = 15.0) -> bool:
    """Stop one service until `start` or `restart`, also after the next sign-in."""
    if not _app(name):
        return False
    _ask(lambda c: c["stopped"].append(name) if name not in c["stopped"] else None)
    return _until(lambda: _app(name).get("status") == "stopped", wait_s)


def start(name: str, wait_s: float = 30.0) -> bool:
    return _app(name).get("status") == "online" or restart(name, wait_s)


def log_path(name: str) -> str:
    return os.path.join(HOME, "logs", name + ".log")


def tail(name: str, lines: int = 30) -> str:
    """The last lines a service wrote."""
    with open(log_path(name), "rb") as f:
        f.seek(max(0, f.seek(0, os.SEEK_END) - 400 * lines))
        return "\n".join(f.read().decode("utf-8", "replace").splitlines()[-lines:])


# ── Windows ──────────────────────────────────────────────────────────────────

def _job():
    """A job whose processes end when the last handle to it closes, which is when this program ends."""
    import ctypes
    from ctypes import wintypes

    class Basic(ctypes.Structure):
        _fields_ = [("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64), ("LimitFlags", wintypes.DWORD),
                    ("min_set", ctypes.c_size_t), ("max_set", ctypes.c_size_t), ("active", wintypes.DWORD),
                    ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD), ("scheduling", wintypes.DWORD)]

    class Extended(ctypes.Structure):
        _fields_ = [("basic", Basic), ("io", ctypes.c_uint64 * 6), ("process_memory", ctypes.c_size_t),
                    ("job_memory", ctypes.c_size_t), ("peak_process", ctypes.c_size_t), ("peak_job", ctypes.c_size_t)]

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateJobObjectW.restype = wintypes.HANDLE
    k.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    k.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    job = k.CreateJobObjectW(None, None)
    limits = Extended()
    limits.basic.LimitFlags = 0x2000 | 0x1000        # KILL_ON_JOB_CLOSE | SILENT_BREAKAWAY_OK
    if not job or not k.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
        raise ctypes.WinError(ctypes.get_last_error())

    def add(proc) -> None:
        if not k.AssignProcessToJobObject(job, int(proc._handle)):
            raise ctypes.WinError(ctypes.get_last_error())
    return add


def _python(name: str) -> str:
    """python.exe or pythonw.exe beside the one that runs this."""
    path = os.path.join(os.path.dirname(sys.executable), name)
    return path if codec_portable.WINDOWS and os.path.isfile(path) else sys.executable


def autostart(on: bool) -> None:
    """Start at sign-in, or not. Windows lists it as CODEC under Settings > Apps > Startup."""
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
        if on:
            winreg.SetValueEx(key, RUN_NAME, 0, winreg.REG_SZ, f'"{_python("pythonw.exe")}" "{os.path.abspath(__file__)}"')
            return
        try:
            winreg.DeleteValue(key, RUN_NAME)
        except FileNotFoundError:
            pass


# ── The supervisor ───────────────────────────────────────────────────────────

class _Log:
    """One service's log. A write never raises: a service must not stand still because its log cannot be written."""

    def __init__(self, name: str):
        self.path, self.limit, self.file, self.lock = log_path(name), LOG_MAX, None, threading.Lock()

    def write(self, data: bytes) -> None:
        with self.lock:
            try:
                if self.file and self.file.tell() > self.limit:
                    self.file.close()
                    self.file = None
                    try:
                        os.replace(self.path, self.path + ".1")
                        self.limit = LOG_MAX
                    except OSError:                  # open in another program: go on in the same file for a while
                        self.limit += LOG_MAX // 10
                if not self.file:
                    os.makedirs(os.path.dirname(self.path), exist_ok=True)
                    self.file = open(self.path, "ab", buffering=0)
                self.file.write(data)
            except OSError:
                pass

    def pump(self, pipe) -> None:
        with pipe:
            while data := pipe.read1(65536):
                self.write(data)


class _Service:
    def __init__(self, spec: dict):
        self.name, self.spec, self.log = spec["name"], spec, _Log(spec["name"])
        self.status, self.pid, self.started_ms, self.restarts, self.exit_code, self.asked = "launching", 0, 0, 0, None, None

    def entry(self) -> dict:
        up = self.status == "online"
        return {"name": self.name, "pid": self.pid if up else 0,
                "pm2_env": {"status": self.status, "autorestart": True, "restart_time": self.restarts, "pm_cwd": REPO,
                            "pm_uptime": self.started_ms if up else 0, "exit_code": self.exit_code, "asked": self.asked}}


class Supervisor:
    def __init__(self, specs: list):
        self.services = [_Service(s) for s in specs]
        self.commands = _read(COMMANDS) or {}
        self.quitting = threading.Event()
        self.started = codec_portable.started_at(os.getpid())
        self.log = _Log("supervisor")
        self.saving = threading.Lock()
        self.add_to_job = None
        for s in self.services:                      # requests from before this start are done with
            s.asked = self._restart_token(s)

    def note(self, text: str) -> None:
        self.log.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}\n".encode())

    def _restart_token(self, s):
        tokens = self.commands.get("restart")
        return tokens.get(s.name) if isinstance(tokens, dict) else None

    def _held(self, s) -> bool:
        stopped = self.commands.get("stopped")
        return isinstance(stopped, list) and s.name in stopped

    def _asked(self, s) -> bool:
        """Is there a request for this service that it does not follow yet?"""
        return self.quitting.is_set() or self._held(s) or self._restart_token(s) not in (None, s.asked)

    def _set(self, s, status: str) -> None:
        s.status = status
        try:
            with self.saving:
                codec_jsonstore.atomic_write_json(_file(STATUS), {
                    "pid": os.getpid(), "started": self.started, "apps": [x.entry() for x in self.services]})
        except OSError as e:
            self.note(f"the status file cannot be written: {type(e).__name__}")

    def run(self) -> None:
        if codec_portable.WINDOWS:
            import ctypes
            # Services inherit whether Ctrl+C counts, and a program started in its own group begins without it.
            ctypes.WinDLL("kernel32").SetConsoleCtrlHandler(None, False)
            try:
                self.add_to_job = _job()
            except OSError as e:
                self.note(f"no job object ({type(e).__name__}): services stay when this program is ended by force")
        threads = [threading.Thread(target=self._keep, args=(s,), name=s.name, daemon=True) for s in self.services]
        self.note(f"started, {len(threads)} services")
        for t in threads:
            t.start()
        try:
            while self.commands.get("quit") != self.started:
                time.sleep(POLL_S)
                fresh = _read(COMMANDS)
                if fresh is not None:                # a file in use says nothing about what it holds
                    self.commands = fresh
        finally:
            self.quitting.set()
            for t in threads:
                t.join(STOP_WAIT_S + 10)
            self.note("ended")
            try:
                os.unlink(_file(STATUS))
            except OSError:
                pass

    def _keep(self, s) -> None:
        """Run one service until this program ends, whatever goes wrong here."""
        while not self.quitting.is_set():
            try:
                self._loop(s)
            except Exception as e:
                self.note(f"{s.name}: {type(e).__name__} in the supervisor, going on in {MAX_DELAY_S:.0f} s")
                self.quitting.wait(MAX_DELAY_S)

    def _loop(self, s) -> None:
        first = delay = s.spec["restart_delay"] / 1000
        short = 0
        while not self.quitting.is_set():
            if self._held(s):
                self._set(s, "stopped")
                while self._held(s) and not self.quitting.wait(POLL_S):
                    pass
                continue
            if self._restart_token(s) != s.asked:
                s.asked, delay, short = self._restart_token(s), first, 0
            lived = self._run_once(s)
            if self._asked(s):
                continue
            if lived >= STEADY_S:
                delay = first
            short = short + 1 if lived < SHORT_S else 0
            if s.exit_code != 0:
                s.restarts += 1
            # Code 0 right after the start: it had nothing to do, like the Telegram bridge without a bot.
            if short >= s.spec["max_restarts"] or short and s.exit_code == 0:
                wait = RETRY_S
                self._set(s, "errored" if s.exit_code else "stopped")
            else:
                wait, delay = delay, min(delay * 1.5, max(MAX_DELAY_S, first))
                self._set(s, "waiting restart")
            self.note(f"{s.name} ended with code {s.exit_code} after {lived:.0f} s, next start in {wait:.0f} s")
            end = time.monotonic() + wait
            while not self._asked(s) and (left := end - time.monotonic()) > 0:
                self.quitting.wait(min(POLL_S, left))

    def _run_once(self, s) -> float:
        """Start the service and wait for its end, or end it when that is asked. How long it ran, in seconds."""
        began = time.monotonic()
        # No user site: packages the owner installed for another Python 3.12 would come before CODEC's own.
        # Nor the folders another program's PYTHONPATH or PYTHONHOME names.
        env = {k: v for k, v in os.environ.items() if k.upper() not in ("PYTHONPATH", "PYTHONHOME")}
        env.update({"PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1", "PYTHONNOUSERSITE": "1", **s.spec.get("env", {})})
        try:
            proc = subprocess.Popen(
                [_python("python.exe"), *s.spec["args"]], cwd=REPO, env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as e:
            s.exit_code = -1
            self.note(f"{s.name} cannot start: {type(e).__name__}")
            return 0.0
        if self.add_to_job:
            try:
                self.add_to_job(proc)
            except OSError as e:
                self.note(f"{s.name} is not in the job: {type(e).__name__}")
        s.pid, s.started_ms = proc.pid, int(time.time() * 1000)
        self._set(s, "online")
        self.note(f"{s.name} started, process {proc.pid}")
        pump = threading.Thread(target=s.log.pump, args=(proc.stdout,), name=s.name + "-log", daemon=True)
        pump.start()
        while True:
            try:
                s.exit_code = proc.wait(POLL_S)
                break
            except subprocess.TimeoutExpired:
                if self._asked(s):
                    self._set(s, "stopping")
                    s.exit_code = self._end(s, proc)
                    break
        lived = time.monotonic() - began
        pump.join(2)                                 # a program the service started may still hold the pipe
        return lived

    def _end(self, s, proc) -> int:
        try:
            if codec_portable.WINDOWS:
                subprocess.run([sys.executable, "-I", "-c", _CTRL_C, str(proc.pid)], timeout=STOP_WAIT_S,
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               creationflags=subprocess.DETACHED_PROCESS)
            else:
                proc.send_signal(signal.SIGINT)
        except (OSError, subprocess.SubprocessError) as e:
            self.note(f"{s.name}: Ctrl+C did not go out: {type(e).__name__}")
        try:
            return proc.wait(STOP_WAIT_S)
        except subprocess.TimeoutExpired:
            self.note(f"{s.name} still ran after {STOP_WAIT_S:.0f} s and was ended")
            proc.kill()
            return proc.wait()


def services() -> list:
    with open(SERVICES, encoding="utf-8") as f:
        return json.load(f)["services"]


def _tray() -> None:
    import codec_win
    page = f"http://127.0.0.1:{PORT}"
    codec_win.tray(_file("codec.ico"), [
        ("Open CODEC", open_page),
        ("Voice call", lambda: codec_win.open_app_window(f"{page}/voice")),
        ("Quit CODEC", quit_all)])


def run() -> int:
    """Run the services until `quit`. A second one leaves at once."""
    os.makedirs(HOME, exist_ok=True)
    lock = os.open(_file(LOCK), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        codec_jsonstore.lock_fd(lock, blocking=False)
    except BlockingIOError:
        print("CODEC's services are already running.")
        return 0
    try:
        if codec_portable.WINDOWS:
            threading.Thread(target=_tray, name="codec-tray", daemon=True).start()
        Supervisor(services()).run()
    except KeyboardInterrupt:
        pass
    except Exception:                                # pythonw.exe has nowhere else to say it
        _Log("supervisor").write(traceback.format_exc().encode())
        raise
    finally:
        os.close(lock)
    return 0


def launch(wait_s: float = 20.0) -> bool:
    """Start the supervisor in the background. True when it runs."""
    if not jlist():
        subprocess.Popen([_python("pythonw.exe"), os.path.abspath(__file__)], cwd=REPO, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
                         creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
    return _until(lambda: bool(jlist()), wait_s)


def quit_all(wait_s: float = 30.0) -> bool:
    """End the supervisor and every service. True when none runs any more."""
    if not jlist():
        return True
    state = _read(STATUS) or {}
    _ask(lambda c: c.update(quit=state.get("started")))
    return _until(lambda: not _running(), wait_s)


def _answers() -> bool:
    try:
        socket.create_connection(("127.0.0.1", PORT), 1).close()
        return True
    except OSError:
        return False


def open_page() -> int:
    """The Start menu entry: CODEC's page, with the services started first when they do not run."""
    import codec_win
    if not _answers():
        codec_win.notify("CODEC", "CODEC is starting. Its page opens in a moment.")
    up = launch() and _until(_answers, 90)
    codec_win.open_app_window(f"http://127.0.0.1:{PORT}")   # "localhost" can be ::1, where another account may listen
    return 0 if up else 1


def main(argv: list) -> int:
    action, rest = (argv[0], argv[1:]) if argv else ("run", [])
    if action == "run":
        return run()
    if action == "start":
        return 0 if launch() else 1
    if action == "open":
        return open_page()
    if action == "quit":
        return 0 if quit_all() else 1
    if action == "status":
        for a in jlist():
            print(f"{a['name']:<22}{a['pm2_env']['status']:<18}{a['pid'] or ''}")
        return 0 if jlist() else 1
    if action == "restart" and rest:
        return 0 if restart(rest[0]) else 1
    if action == "autostart" and rest in (["on"], ["off"]):
        autostart(rest == ["on"])
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    if not codec_portable.WINDOWS:                   # a second Telegram bridge beside PM2's would answer twice
        sys.exit("This runs CODEC's services on Windows. On a Mac, PM2 or the CODEC app does.")
    sys.exit(main(sys.argv[1:]))
