"""The program that runs CODEC's services on Windows (codec_win_supervisor.py). Its rules are the same on
every system, so most of this runs everywhere, with small programs in a temp folder. What only Windows has
(the job, Ctrl+C on a hidden console, the sign-in entry) runs there."""
from __future__ import annotations

import ctypes
import json
import os
import shlex
import shutil
import subprocess
import sys
import textwrap
import threading
import time

import pytest

import codec_portable
import codec_supervisor
import codec_win_supervisor as ws

REPO = ws.REPO
windows_only = pytest.mark.skipif(not codec_portable.WINDOWS, reason="Windows' own calls")


def _wait(done, seconds=20):
    end = time.monotonic() + seconds
    while not (got := done()):
        assert time.monotonic() < end, "nothing happened in time"
        time.sleep(0.05)
    return got


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(ws, "HOME", str(tmp_path))
    for name, value in (("POLL_S", 0.05), ("RETRY_S", 0.4), ("MAX_DELAY_S", 0.2)):
        monkeypatch.setattr(ws, name, value)
    return tmp_path


@pytest.fixture
def fleet(home):
    """fleet(name="python text", ...) runs these programs as services and gives the supervisor back."""
    running = []

    def begin(max_restarts=3, **programs):
        specs = [{"name": n, "args": ["-c", textwrap.dedent(code)], "restart_delay": 50, "max_restarts": max_restarts}
                 for n, code in programs.items()]
        sup = ws.Supervisor(specs)
        thread = threading.Thread(target=sup.run, daemon=True)
        thread.start()
        running.append((sup, thread))
        _wait(ws.jlist)
        return sup
    yield begin
    for sup, thread in running:
        sup.commands = {**sup.commands, "quit": sup.started}
        sup.quitting.set()
        ws._ask(lambda c: c.update(quit=sup.started))
        thread.join(20)
        assert not thread.is_alive()
    if codec_portable.WINDOWS and running:           # run() lets Ctrl+C count; one sent by another test must not end this process
        ctypes.WinDLL("kernel32").SetConsoleCtrlHandler(None, True)


def _env(name):
    return ws._app(name)


OWN_PROGRAM = {"whisper-stt": ["scripts/win_stt_server.py"], "kokoro-82m": ["scripts/win_tts_server.py"],
               "qwen3.6": ["scripts/win_llm_server.py"]}   # the Mac's need MLX
SLEEPER = "import time\nprint('up', flush=True)\ntime.sleep(600)\n"


def test_the_list_is_the_one_pm2_runs():
    node = shutil.which("node")
    if not node:
        pytest.skip("node reads ecosystem.config.js")
    out = subprocess.run([node, "-e", "console.log(JSON.stringify(require(process.argv[1]).apps))",
                          os.path.join(REPO, "ecosystem.config.js")], capture_output=True, text=True, check=True, timeout=60).stdout
    pm2 = {a["name"]: a for a in json.loads(out)}
    with open(ws.SERVICES, encoding="utf-8") as f:
        ours = json.load(f)
    named = [s["name"] for s in ours["services"]] + list(ours["never"])
    assert sorted(named) == sorted(pm2), "an app of ecosystem.config.js is missing in packaging/windows/services.json"
    for s in ours["services"]:
        app = pm2[s["name"]]
        args = shlex.split(app.get("args") or "")
        if app["script"] == "bash" and args:                  # bash -c 'python3 codec_telegram.py'
            args = shlex.split(args[1])[1:]
        args = OWN_PROGRAM.get(s["name"], args)
        assert s["args"] == args, s["name"]
        assert s.get("env", {}) == (app.get("env") or {}), s["name"]
        assert (s["restart_delay"], s["max_restarts"]) == (app["restart_delay"], app["max_restarts"]), s["name"]
        assert app["autorestart"] is True
        script = next(a for a in args if a.endswith(".py")) if "-m" not in args else "codec_dashboard.py"
        assert os.path.isfile(os.path.join(REPO, script))


def test_a_service_runs_and_its_output_is_kept(fleet, home):
    fleet(one=SLEEPER)
    env = _wait(lambda: _env("one") if _env("one").get("status") == "online" else None)
    assert env["autorestart"] is True and env["restart_time"] == 0 and env["pm_cwd"] == REPO
    assert abs(env["pm_uptime"] - time.time() * 1000) < 60_000
    _wait(lambda: "up" in ws.tail("one") if os.path.exists(ws.log_path("one")) else False)
    assert ws.jlist()[0]["pid"] > 0


def test_another_programs_python_folders_do_not_reach_a_service(fleet, home, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", str(home / "theirs"))
    monkeypatch.setenv("CODEC_TEST_KEPT", "yes")
    fleet(one="import os\nprint(os.environ.get('PYTHONPATH'), os.environ.get('CODEC_TEST_KEPT'), flush=True)\n" + SLEEPER)
    _wait(lambda: "None yes" in ws.tail("one") if os.path.exists(ws.log_path("one")) else False)


def test_a_service_that_dies_comes_back(fleet, home):
    fleet(one=SLEEPER)
    pid = _wait(lambda: ws.jlist() and ws.jlist()[0]["pid"])
    if codec_portable.WINDOWS:
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], check=True, capture_output=True)
    else:
        os.kill(pid, 9)
    again = _wait(lambda: ws.jlist()[0]["pid"] not in (0, pid) and ws.jlist()[0])
    assert again["pm2_env"]["restart_time"] == 1


def test_one_that_keeps_failing_is_errored_then_tried_now_and_then(fleet, home):
    fleet(bad="raise SystemExit(3)", good=SLEEPER)
    env = _wait(lambda: _env("bad") if _env("bad").get("status") == "errored" else None)
    assert env["exit_code"] == 3 and env["restart_time"] >= 3
    _wait(lambda: _env("bad")["restart_time"] > env["restart_time"])          # it is not given up for good
    assert _env("good")["status"] == "online" and _env("good")["restart_time"] == 0


def test_one_that_has_nothing_to_do_is_stopped_not_errored(fleet, home):
    fleet(idle="print('no token')")
    env = _wait(lambda: _env("idle") if _env("idle").get("status") == "stopped" else None)
    assert env["exit_code"] == 0 and env["restart_time"] == 0                 # so no restart storm is reported
    assert ws.tail("idle").count("no token") == 1                             # not tried again at once


def test_the_delay_grows_and_a_long_run_takes_it_back(home, monkeypatch):
    sup = ws.Supervisor([{"name": "s", "args": [], "restart_delay": 100, "max_restarts": 99}])
    waits, runs = [], iter([1, 1, 1, 1, 40, 1])
    monkeypatch.setattr(sup, "note", lambda text: waits.append(text))
    monkeypatch.setattr(ws, "MAX_DELAY_S", 0.3)
    delays = []

    def once(s):
        s.exit_code = 1
        try:
            return next(runs)
        except StopIteration:
            sup.quitting.set()
            return 1
    monkeypatch.setattr(sup, "_run_once", once)
    clock = [0.0]
    monkeypatch.setattr(ws.time, "monotonic", lambda: clock[0])

    def wait(seconds):
        clock[0] += seconds
        delays.append(seconds)
        return False
    monkeypatch.setattr(sup.quitting, "wait", wait)
    monkeypatch.setattr(ws, "POLL_S", 99)
    sup._loop(sup.services[0])
    assert [round(d, 3) for d in delays] == [0.1, 0.15, 0.225, 0.3, 0.1, 0.15]


def test_restart_stop_and_start(fleet, home):
    fleet(one=SLEEPER, two=SLEEPER)
    first = _wait(lambda: all(a["pid"] for a in ws.jlist()) and {a["name"]: a["pid"] for a in ws.jlist()})
    assert ws.restart("one", 20)
    now = {a["name"]: a["pid"] for a in ws.jlist()}
    assert now["one"] not in (0, first["one"]) and now["two"] == first["two"]
    assert _env("one")["restart_time"] == 0                                   # asked for, so not a crash
    assert ws.stop("one", 20) and _env("one")["status"] == "stopped" and _env("one")["pm_uptime"] == 0
    assert ws._read(ws.COMMANDS)["stopped"] == ["one"]                        # stays stopped after a new sign-in
    assert ws.start("one", 20) and ws._read(ws.COMMANDS)["stopped"] == []
    assert not ws.restart("notepad") and not ws.stop("notepad")


def test_a_service_can_ask_for_its_own_restart(fleet, home):
    """Cortex restarts codec-dashboard from inside codec-dashboard: waiting for the end would hold it up."""
    said = home / "said"
    fleet(one=f"""
        import os, sys, time
        sys.path.insert(0, {REPO!r})
        import codec_win_supervisor as w
        w.HOME = {str(home)!r}
        if not os.path.exists({str(said)!r}):
            while os.getpid() not in [a["pid"] for a in w.jlist()]:
                time.sleep(0.05)
            began = time.monotonic()
            done = w.restart("one")
            with open({str(said)!r}, "w") as f:
                f.write(f"{{done}} {{time.monotonic() - began < 3}} {{os.getpid()}}")
        time.sleep(600)
        """)
    done, quick, first = _wait(lambda: said.exists() and said.read_text().split())
    _wait(lambda: ws.jlist()[0]["pid"] not in (0, int(first)))
    assert (done, quick) == ("True", "True")


def test_a_request_can_only_name_a_known_service(fleet, home):
    sup = fleet(one=SLEEPER)
    pid = _wait(lambda: ws.jlist() and ws.jlist()[0]["pid"])
    (home / ws.COMMANDS).write_text(json.dumps({
        "stopped": ["../../x", 5, None], "restart": {"calc.exe": "1", "one": None}, "args": ["-c", "print(1)"], "services": [
            {"name": "evil", "args": ["-c", "print(1)"], "restart_delay": 1, "max_restarts": 1}]}), encoding="utf-8")
    _wait(lambda: sup.commands.get("args"))
    time.sleep(0.3)
    assert [a["name"] for a in ws.jlist()] == ["one"] and ws.jlist()[0]["pid"] == pid
    for text in ("[]", "{", '{"stopped": "one", "restart": ["one"]}'):        # a damaged file changes nothing
        (home / ws.COMMANDS).write_text(text, encoding="utf-8")
        time.sleep(0.2)
    assert ws.jlist()[0]["pid"] == pid


def test_a_stop_lets_the_service_clean_up(fleet, home):
    marker = home / "cleaned"
    fleet(one=f"""
        import sys, time
        sys.path.insert(0, {REPO!r})
        import codec_lifecycle
        codec_lifecycle.install_handlers(lambda: open({str(marker)!r}, "w").close(), name="one")
        print("ready", flush=True)
        time.sleep(600)
        """)
    _wait(lambda: os.path.exists(ws.log_path("one")) and "ready" in ws.tail("one"))
    began = time.monotonic()
    assert ws.stop("one", 20)
    assert marker.exists() and time.monotonic() - began < 4, "it was ended by force instead of asked"


def test_one_that_does_not_listen_is_ended(fleet, home, monkeypatch):
    monkeypatch.setattr(ws, "STOP_WAIT_S", 1.0)
    fleet(deaf="""
        import signal, time
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        print("ready", flush=True)
        while True:
            time.sleep(1)
        """)
    _wait(lambda: os.path.exists(ws.log_path("deaf")) and "ready" in ws.tail("deaf"))
    assert ws.stop("deaf", 20)
    assert "was ended" in ws.tail("supervisor")


def test_the_log_is_capped(home, monkeypatch):
    monkeypatch.setattr(ws, "LOG_MAX", 1000)
    log = ws._Log("s")
    for i in range(100):
        log.write(f"line {i:04d} {'x' * 40}\n".encode())
    sizes = [os.path.getsize(ws.log_path("s")), os.path.getsize(ws.log_path("s") + ".1")]
    assert max(sizes) <= 1100 and "line 0099" in ws.tail("s")

    def refuse(*a, **k):
        raise PermissionError(13, "in use")
    monkeypatch.setattr(ws.os, "replace", refuse)                             # somebody has it open: nothing is lost
    for i in range(100, 160):
        log.write(f"line {i:04d} {'x' * 40}\n".encode())
    text = open(ws.log_path("s"), encoding="utf-8").read()
    assert all(f"line {i:04d}" in text for i in range(100, 160))
    log.file.close()


def test_the_list_is_empty_when_the_supervisor_is_gone(home):
    assert ws.jlist() == [] and ws.quit_all() and not ws.restart("one")
    apps = [{"name": "one", "pid": 1, "pm2_env": {"status": "online"}}]
    mine = codec_portable.started_at(os.getpid())
    for state in ({"pid": os.getpid(), "started": "another time", "apps": apps}, {"pid": 2 ** 22 + 1, "started": mine, "apps": apps},
                  {"pid": "x", "started": mine, "apps": apps}, {"pid": os.getpid(), "started": mine, "apps": None}):
        (home / ws.STATUS).write_text(json.dumps(state), encoding="utf-8")
        assert ws.jlist() == [], state
    (home / ws.STATUS).write_text(json.dumps({"pid": os.getpid(), "started": mine, "apps": apps}), encoding="utf-8")
    assert ws.jlist() == apps


def _own_process(home, services):
    """The real program in a process of its own, with these services."""
    (home / "services.json").write_text(json.dumps({"services": services}), encoding="utf-8")
    code = (f"import sys; sys.path.insert(0, {REPO!r}); import codec_win_supervisor as w; w.HOME = {str(home)!r}; "
            f"w.SERVICES = {str(home / 'services.json')!r}; sys.exit(w.main([]))")
    return subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def test_one_at_a_time_and_quit_ends_everything(home):
    spec = [{"name": "one", "args": ["-c", SLEEPER], "restart_delay": 50, "max_restarts": 3}]
    first = _own_process(home, spec)
    try:
        pid = _wait(lambda: ws.jlist() and ws.jlist()[0]["pid"])
        second = _own_process(home, spec)
        out, _ = second.communicate(timeout=30)
        assert second.returncode == 0 and "already running" in out and ws.jlist()[0]["pid"] == pid
        assert ws.quit_all() and ws.jlist() == []
        assert first.wait(20) == 0
        with pytest.raises(ProcessLookupError):
            codec_portable.probe(pid)
    finally:
        first.kill()
        first.wait(10)
        first.stdout.close()


@windows_only
def test_services_end_with_the_supervisor_but_not_what_they_started(home):
    """Ended by force in Task Manager: no service may go on alone, a browser that CODEC opened may."""
    code = ("import subprocess, sys, time\n"
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "print('child', p.pid, flush=True)\ntime.sleep(600)\n")
    sup = _own_process(home, [{"name": "one", "args": ["-c", code], "restart_delay": 50, "max_restarts": 3}])
    child = None
    try:
        pid = _wait(lambda: ws.jlist() and ws.jlist()[0]["pid"])
        child = int(_wait(lambda: os.path.exists(ws.log_path("one")) and ws.tail("one")).split()[1])
        sup.kill()
        sup.wait(10)

        def gone():
            try:
                codec_portable.probe(pid)
            except ProcessLookupError:
                return True
            return False
        _wait(gone, 10)
        codec_portable.probe(child)
    finally:
        sup.kill()
        sup.stdout.close()
        if child:
            subprocess.run(["taskkill", "/F", "/PID", str(child)], capture_output=True)


def test_a_supervisor_that_cannot_start_says_why(home, monkeypatch):
    monkeypatch.setattr(ws, "SERVICES", str(home / "nothing.json"))
    with pytest.raises(FileNotFoundError):
        ws.main([])
    assert "nothing.json" in ws.tail("supervisor")


@pytest.mark.skipif(codec_portable.WINDOWS, reason="there it is meant to run")
def test_it_does_not_start_on_a_mac_by_hand():
    r = subprocess.run([sys.executable, os.path.join(REPO, "codec_win_supervisor.py"), "status"], capture_output=True, text=True)
    assert r.returncode == 1 and "on Windows" in r.stderr


@windows_only
def test_the_sign_in_entry(monkeypatch):
    import winreg
    key = rf"Software\CODEC-test-{os.getpid()}"
    monkeypatch.setattr(ws, "RUN_KEY", key)
    try:
        ws.autostart(True)
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
            command = winreg.QueryValueEx(k, ws.RUN_NAME)[0]
        assert "pythonw.exe" in command and command.endswith('codec_win_supervisor.py"') and command.count('"') == 4
        ws.autostart(False)
        ws.autostart(False)                                                   # twice is fine
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k, pytest.raises(FileNotFoundError):
            winreg.QueryValueEx(k, ws.RUN_NAME)
    finally:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)


def test_which_supervisor_runs_the_services(monkeypatch):
    monkeypatch.setattr(codec_portable, "WINDOWS", True)
    assert codec_supervisor.kind({}) == "windows"
    assert codec_supervisor.kind({"supervisor": "pm2"}) == "pm2"              # config.json still decides
    assert codec_supervisor.logs_hint("codec-telegram", "windows") == r"its log ~\.codec\logs\codec-telegram.log"
    monkeypatch.setattr(codec_portable, "WINDOWS", False)
    assert codec_supervisor.kind({}) == "pm2"
