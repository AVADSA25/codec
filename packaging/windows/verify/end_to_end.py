"""CODEC on Windows from end to end (stage 1 of docs/WINDOWS-PORT-DESIGN.md).

Runs on a GitHub test machine as a normal user, after install.ps1 (.github/workflows/windows.yml, job "install"):

    ~\\.codec\\python\\python.exe packaging\\windows\\verify\\end_to_end.py --test-machine

It connects a model, chats, saves a fact and a note, waits for a schedule, lets a Project write a file, ends services
and looks whether they come back, stops CODEC and starts it the way Windows does at sign-in. "--again", after a second install,
only looks whether all of it is still there. Never run it on a computer somebody uses: it changes CODEC's settings and
memory. One line per step; exit code 1 when a step failed.

The model is a stand-in in this file. It behaves like a strict public address: a name that is not this computer, an own
key, no unknown field, at most 8,192 tokens an answer. "--model" adds a chat with a real model server.
"""
import argparse
import http.server
import json
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime, timedelta

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
sys.path.insert(0, ROOT)

import codec_portable  # noqa: E402
import codec_win  # noqa: E402
import codec_win_supervisor as supervisor  # noqa: E402

PAGE, CLAUDE = "http://127.0.0.1:8090", "http://127.0.0.1:8091"
HOME = os.path.expanduser("~")
STATE = os.path.join(HOME, ".codec")
MODEL_HOST = "model.codec.test"          # the workflow points this name at 127.0.0.1: "not this computer" for CODEC
MODEL = "stand-in-model"
KEPT = os.path.join(HOME, "e2e-kept.json")   # what "--again" looks for, from whatever folder it is started
ANSWER = "This is the answer of the stand-in model."
FIELDS = {"model", "messages", "max_tokens", "temperature", "top_p", "frequency_penalty", "presence_penalty", "stream",
          "stream_options", "stop", "tools", "tool_choice", "response_format", "seed", "n", "user"}
PAGES = ("/", "/chat", "/vibe", "/auto", "/tasks", "/cortex", "/audit", "/auth", "/voice")
_no_proxy = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def ask(method, path, body=None, timeout=90, base=PAGE):
    """(status, answer): JSON when it is JSON, text when not."""
    request = urllib.request.Request(base + path, None if body is None else json.dumps(body).encode(),
                                     {"Content-Type": "application/json"}, method=method)
    try:
        with _no_proxy.open(request, timeout=timeout) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    text = raw.decode("utf-8", "replace")
    try:
        return status, json.loads(text)
    except ValueError:
        return status, text


def good(method, path, body=None, **more):
    status, answer = ask(method, path, body, **more)
    assert status == 200, f"{method} {path} answered {status}: {str(answer)[:400]}"
    return answer


def until(what, check, seconds, every=1.0):
    """The first true answer of `check`; an AssertionError that names `what` when none came."""
    end, last = time.monotonic() + seconds, None
    while time.monotonic() < end:
        try:
            last = check()
            if last:
                return last
        except (OSError, AssertionError, LookupError, TypeError) as e:     # also an answer of another shape
            last = e
        time.sleep(every)
    raise AssertionError(f"{what}: not after {seconds} s (last: {str(last)[:400]})")


# -- the stand-in model ------------------------------------------------------------------------------------------------

class StandIn:
    def __init__(self, port=0, key=""):
        self.key = key or "codecE2Ekey" + secrets.token_hex(12)          # no shape the audit log would hide
        self.folder, self.slow, self.refused, self.seen = "", 0.0, [], 0
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def send(self, status, body):
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def refuse(self, status, message):
                outer.refused.append(message)
                self.send(status, {"error": {"message": message, "type": "invalid_request_error"}})

            def do_GET(self):
                if self.headers.get("Authorization") != f"Bearer {outer.key}":
                    return self.refuse(401, "Incorrect API key provided")
                self.send(200, {"object": "list", "data": [{"id": MODEL, "object": "model"}]})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                outer.seen += 1
                if self.headers.get("Authorization") != f"Bearer {outer.key}":
                    return self.refuse(401, "Incorrect API key provided")
                if body.get("model") != MODEL:
                    return self.refuse(404, f"The model `{body.get('model')}` does not exist")
                unknown = sorted(set(body) - FIELDS)
                if unknown:
                    return self.refuse(400, f"Unrecognized request argument supplied: {', '.join(unknown)}")
                if (body.get("max_tokens") or 1) > 8192:
                    return self.refuse(400, "Range of max_tokens should be [1, 8192]")
                text = outer.answer(body["messages"])
                usage = {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20}
                if not body.get("stream"):
                    return self.send(200, {"model": MODEL, "usage": usage, "choices": [
                        {"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}]})
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                for i in range(0, len(text), 9):
                    self.event({"choices": [{"index": 0, "delta": {"content": text[i:i + 9]}}]})
                self.event({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
                if (body.get("stream_options") or {}).get("include_usage"):
                    self.event({"choices": [], "usage": usage})
                self.wfile.write(b"data: [DONE]\n\n")
                self.close_connection = True

            def event(self, d):
                self.wfile.write(b"data: " + json.dumps({"model": MODEL, **d}).encode() + b"\n\n")
                self.wfile.flush()

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.port = self.server.server_address[1]
        self.url = f"http://{MODEL_HOST}:{self.port}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def answer(self, messages):
        text = [m["content"] if isinstance(m.get("content"), str) else "" for m in messages]
        system = "\n".join(t for m, t in zip(messages, text) if m["role"] == "system")
        last = text[-1]
        if "single word: READY" in last:
            return "READY"
        if "You are CODEC's plan generator" in system:
            self.folder = re.search(r"^Project folder: (.+?)\s*$", last, re.M).group(1)
            return json.dumps({
                "goals": ["Write one greeting"], "estimated_duration_minutes": 1, "assumptions": [],
                "checkpoints": [{"title": "Write the greeting", "description": "Write greeting.txt in the folder",
                                 "skills_needed": ["file_ops"], "expected_output": "greeting.txt", "step_budget": 5}],
                "permission_manifest": {"read_paths": [], "write_paths": [self.folder + "/**"], "network_domains": [],
                                        "skills": ["file_ops"], "destructive_ops": []}})
        if "You are CODEC's autonomous agent runtime" in system:
            time.sleep(self.slow)
            if "Written to" in last:
                return json.dumps({"kind": "checkpoint_done"})
            path = os.path.join(self.folder, "greeting.txt")
            return json.dumps({"kind": "skill_call", "skill": "file_ops", "is_destructive": False,
                               "task": f"write file '{path}' content: Good morning from the test",
                               "network_call": False, "network_domain": "", "touches_path": True, "path": path,
                               "reads_path": False, "read_path": ""})
        if "test colour" in last:
            return "The test colour is teal." if "teal" in system else "I do not know the test colour."
        return ANSWER


# -- small helpers -----------------------------------------------------------------------------------------------------

def chat(text, **more):
    return good("POST", "/api/chat", {"messages": [{"role": "user", "content": text}], "session_id": "e2e",
                                      "stream": False, **more}, timeout=320)


def stream(text, **more):
    """The words of a streamed answer, and every other kind of frame that came."""
    body = {"messages": [{"role": "user", "content": text}], "session_id": "e2e", "stream": True, **more}
    request = urllib.request.Request(PAGE + "/api/chat", json.dumps(body).encode(), {"Content-Type": "application/json"})
    words, frames = "", []
    with _no_proxy.open(request, timeout=320) as r:
        for line in r:
            if not line.startswith(b"data: "):
                continue
            if line.strip() == b"data: [DONE]":
                return words, frames
            frame = json.loads(line[6:])
            words += frame.get("token", "")
            frames.append(frame)
    raise AssertionError(f"the stream ended without [DONE]: {words[:200]!r} {frames[-3:]}")


def services():
    return {a["name"]: a for a in supervisor.jlist()}


def ready():
    return ask("GET", "/health", timeout=5)[0] == 200


def closed(port):
    with socket.socket() as s:
        s.settimeout(3)
        return s.connect_ex(("127.0.0.1", port)) != 0


def status_of(agent):
    return good("GET", f"/api/agents/{agent}")["manifest"]["status"]


def draft_and_approve(title):
    made = good("POST", "/api/agents", {"title": title, "description": "Write one short greeting into a text file."})
    agent = made["agent_id"]
    until("the plan", lambda: status_of(agent) in ("awaiting_approval", "plan_failed"), 120)
    detail = good("GET", f"/api/agents/{agent}")
    assert detail["manifest"]["status"] == "awaiting_approval", detail["manifest"]
    good("POST", f"/api/agents/{agent}/approve", {})
    return agent, made["project_dir"]


def finished(agent, folder):
    try:
        until("the Project", lambda: status_of(agent) in ("completed", "aborted", "blocked_on_permission", "failed"), 180)
    except AssertionError:
        pass                                 # the lines below say what it was doing instead
    detail = good("GET", f"/api/agents/{agent}")
    said = [m.get("title") or m.get("body") for m in good("GET", f"/api/agents/{agent}/messages").get("messages", [])]
    assert detail["manifest"]["status"] == "completed", (detail["manifest"], said)
    with open(os.path.join(folder, "greeting.txt"), encoding="utf-8") as f:
        assert "Good morning from the test" in f.read()
    return f"{detail['manifest']['status']}, {said}"


def faults(lines):
    """Each error in a service's log, as the lines that belong to it. Left out: the web server is closing, a page still
    waits for its answer, and h11 says that this connection is closed."""
    found, closing, end = [], False, 0
    for i, line in enumerate(lines):
        if i < end:
            continue
        if line.startswith("INFO:     Shutting down"):
            closing = True
        elif line.startswith("INFO:     Started server process"):
            closing = False
        elif line.startswith("Traceback (most recent call last)"):
            end = 1 + next((j for j in range(i + 1, len(lines)) if lines[j] and not lines[j].startswith((" ", "\t"))),
                           len(lines) - 1)
            if not (closing and lines[end - 1].startswith("h11._util.LocalProtocolError")
                    and lines[end - 1].endswith("state=CLOSED")):
                found.append(lines[i:end])
        elif re.search(r"UnicodeEncodeError|WinError|No module named|not recognized as", line):
            found.append([line])
    return found


# -- the steps ---------------------------------------------------------------------------------------------------------

class Check:
    def __init__(self, options):
        self.options, self.kept = options, {}
        if options.again:
            with open(KEPT) as f:
                self.kept = json.load(f)
        self.model = StandIn(self.kept.get("port", 0), self.kept.get("key", ""))

    def services_run(self):
        until("CODEC's page", ready, 120)
        always = ("codec-dashboard", "codec-mcp-http", "codec-agent-runner", "codec-autopilot", "codec-observer")
        until("the services", lambda: all(services()[n]["pm2_env"]["status"] == "online" for n in always), 60)
        until("the Telegram bridge without a bot to end by itself",
              lambda: services()["codec-telegram"]["pm2_env"]["status"] == "stopped", 60)
        # "missing" and 503 until a Claude app has signed in for the first time, as on a new Mac.
        health = until("the connector for Claude", lambda: ask("GET", "/health", base=CLAUDE)[1]["checks"], 60)
        assert health["memory_db"] == "ok" and health["oauth_state"] in ("ok", "missing"), health
        return ", ".join(f"{n} {a['pid']}" for n, a in services().items())

    def pages_load(self):
        files = set()
        for page in PAGES:
            status, html = ask("GET", page)
            assert status == 200 and isinstance(html, str), (page, status)
            assert 'data-os="windows"' in html, f"{page} does not know it runs on Windows"
            files.update(re.findall(r'(?:src|href)="(/static/[^"]+)"', html))
        for name in sorted(files):
            assert ask("GET", name)[0] == 200, name
        return f"{len(PAGES)} pages, {len(files)} files"

    def pages_run_in_a_browser(self):
        edge = codec_win.program("msedge.exe")
        assert edge, "no browser found"
        bad, seen = [], 0
        for page in ("/", "/chat", "/tasks", "/auto"):
            done = subprocess.run(
                [edge, "--headless=new", "--disable-gpu", "--no-first-run", "--enable-logging=stderr", "--v=0",
                 "--virtual-time-budget=8000", f"--user-data-dir={os.path.join(HOME, 'e2e-browser')}", "--dump-dom",
                 f"{PAGE}{page}"], capture_output=True, timeout=120, stdin=subprocess.DEVNULL)
            seen += len(done.stdout)
            bad += [f"{page} {line.strip()[:300]}" for line in done.stderr.decode("utf-8", "replace").splitlines()
                    if "CONSOLE" in line and re.search(r"Uncaught|Refused to|SyntaxError|TypeError", line)]
        assert seen > 20000, f"the browser showed only {seen} characters"
        assert not bad, bad
        return f"{seen} characters, no script error"

    def nothing_is_connected_yet(self):
        now = good("GET", "/api/setup/status")
        assert not now["connected"] and not now["local_models"], now
        return now["local_reason"] or now["local_note"]

    def connect(self):
        choice = {"provider": "custom", "model": MODEL, "base_url": self.model.url}
        good("POST", "/api/setup/provider", {**choice, "api_key": "a wrong key"})
        status, answer = ask("POST", "/api/setup/verify", {})
        assert status == 409 and "key" in answer["detail"].lower(), (status, answer)
        good("POST", "/api/setup/provider", {**choice, "api_key": self.model.key})
        self.model.refused.clear()
        good("POST", "/api/setup/verify", {})
        assert good("GET", "/api/setup/status")["connected"]
        return "a wrong key was refused: " + answer["detail"]

    def chat_works(self):
        plain = chat("Hello there")
        assert ANSWER in plain["response"], plain
        words, frames = stream("Hello again")
        assert ANSWER in words, (words, frames)
        assert not self.model.refused, self.model.refused
        return f"{self.model.seen} questions reached the model"

    def skills_answer(self):
        said = {}
        for text, wanted in (("calculate 17 times 3", "51"), ("what time is it", str(datetime.now().year)[:2]),
                             ("what's my battery", ""), ("system info", "")):
            answer = chat(text)
            said[answer.get("skill")] = answer["response"][:160]
            assert wanted in answer["response"], answer
        return said

    def speaks_and_hears(self):
        """CODEC says a sentence and writes down what it heard."""
        end = time.monotonic() + 90
        while True:
            try:
                if ask("GET", "/health", base="http://127.0.0.1:8085")[0] == ask("GET", "/health", base="http://127.0.0.1:8084")[0] == 200:
                    break
            except OSError:
                pass
            assert time.monotonic() < end, "a speech server does not answer"
            time.sleep(1)
        request = urllib.request.Request("http://127.0.0.1:8085/v1/audio/speech", json.dumps(
            {"input": "The kitchen opens at seven tomorrow morning.", "response_format": "wav"}).encode(), {"Content-Type": "application/json"})
        began = time.monotonic()
        with _no_proxy.open(request, timeout=60) as r:
            sound = r.read()
        spoken = time.monotonic() - began
        form = (b'--codec\r\nContent-Disposition: form-data; name="file"; filename="a.wav"\r\nContent-Type: audio/wav\r\n\r\n'
                + sound + b"\r\n--codec--\r\n")
        request = urllib.request.Request("http://127.0.0.1:8084/v1/audio/transcriptions", form,
                                         {"Content-Type": "multipart/form-data; boundary=codec"})
        began = time.monotonic()
        with _no_proxy.open(request, timeout=60) as r:
            heard = json.loads(r.read())["text"]
        assert "kitchen" in heard.lower() and "morning" in heard.lower(), heard
        return f"{heard.strip()} (spoken in {spoken:.1f} s, heard in {time.monotonic() - began:.1f} s)"

    def memory_remembers(self):
        saved = chat("remember that the test colour is teal", skill="memory_save")
        facts = good("GET", "/api/memory/facts")["facts"]
        assert any("teal" in str(f) for f in facts), (saved, facts)
        said = chat("What is the test colour?")["response"]
        assert "teal" in said, said
        return saved["response"]

    def notes_stay(self):
        note = good("POST", "/api/notes", {"title": "E2E", "body": "A note with an accent: café", "source": "manual"})
        found = good("GET", "/api/notes?q=caf%C3%A9")
        assert "café" in json.dumps(found, ensure_ascii=False), (note, found)
        return "saved and found"

    def schedule_is_made(self):
        at = datetime.now() + timedelta(minutes=2, seconds=30)
        self.at = at.strftime("%H:%M")
        job = good("POST", "/api/schedules", {"kind": "prompt", "prompt": "Say good morning", "label": "E2E morning",
                                              "when": f"every day at {self.at}", "deliver": ["notification"],
                                              "enabled": True})["schedule"]
        assert (job["next_run"] or "").endswith(self.at), job
        self.kept["schedule"] = job["id"]
        good("POST", f"/api/schedules/{job['id']}/run", {})
        ran = until("the run", lambda: [r for r in good("GET", f"/api/schedules/history?schedule_id={job['id']}")
                                        if r["status"] == "success"], 90)
        assert ANSWER in ran[0]["output"], ran[0]
        return f"by hand: {ran[0]['status']}; next at {self.at}"

    def schedule_runs_on_time(self):
        ran = until("the run on time", lambda: [
            r for r in good("GET", f"/api/schedules/history?schedule_id={self.kept['schedule']}") if not r.get("manual")], 240)
        assert ran[0]["status"] == "success", ran[0]
        return f"asked for {self.at}, ran {ran[0]['timestamp']}"

    def project_writes_its_file(self):
        agent, folder = draft_and_approve("E2E greeting")
        self.kept["project"] = agent
        return f"{finished(agent, folder)} in {folder}"

    def project_goes_on_after_its_service_ended(self):
        self.model.slow = 12.0
        agent, folder = draft_and_approve("E2E interrupted greeting")
        until("the Project to start", lambda: status_of(agent) == "running", 60, every=0.3)
        old = self.end("codec-agent-runner")
        self.model.slow = 0.0
        return f"process {old} ended, {finished(agent, folder)}"

    def end(self, name):
        old = services()[name]["pid"]
        os.kill(old, signal.SIGTERM)          # on Windows this ends the process at once, as Task Manager does
        until(f"{name} to come back", lambda: services()[name]["pm2_env"]["status"] == "online"
              and services()[name]["pid"] not in (0, None, old), 60)
        return old

    def dashboard_comes_back(self):
        old = self.end("codec-dashboard")
        until("CODEC's page", ready, 60)
        return f"{old}, now {services()['codec-dashboard']['pid']}"

    def real_model_answers(self):
        good("POST", "/api/setup/provider", {"provider": "custom", "model": self.options.model_name,
                                             "base_url": self.options.model, "api_key": ""})
        started = time.monotonic()
        good("POST", "/api/setup/verify", {}, timeout=120)
        words, _ = stream("Answer with one short sentence: what is the capital of France?", thinking=False)
        took = time.monotonic() - started
        assert "paris" in words.lower(), words
        self.back_to_the_stand_in()
        return f"{took:.0f} s: {words.strip()[:200]}"

    def own_model_answers(self):
        """The model of the PC itself: its real download (3 GB), its server, a chat and a picture."""
        now = good("GET", "/api/setup/status")
        assert now["local_available"], now["local_reason"]
        began = time.monotonic()
        good("POST", "/api/setup/download_local", {})
        state = until("the download", lambda: (d := good("GET", "/api/setup/download_status"))["state"] != "running" and d, 900, 3)
        assert state["state"] == "done", state
        loaded = time.monotonic()
        good("POST", "/api/setup/provider", {"provider": "local"})
        proof = good("POST", "/api/setup/verify", {}, timeout=300)
        assert proof["ok"], proof
        ready = time.monotonic()
        words, _ = stream("Answer with one short sentence: what is the capital of France?", thinking=False)
        answered = time.monotonic()
        assert "paris" in words.lower(), words
        import base64
        import io

        import codec_vision
        from PIL import Image
        out = io.BytesIO()
        Image.new("RGB", (1280, 800), (220, 20, 20)).save(out, "PNG")
        seen = codec_vision.describe_sync(base64.b64encode(out.getvalue()).decode(), "Which colour fills this picture? One word.",
                                          max_tokens=20)
        assert "red" in seen.lower(), seen
        said = (f"downloaded in {loaded - began:.0f} s, started in {ready - loaded:.0f} s, chat {answered - ready:.0f} s, "
                f"picture {time.monotonic() - answered:.0f} s: {words.strip()[:120]}")
        self.back_to_the_stand_in()
        return said

    def back_to_the_stand_in(self):
        # Its key was for another address, so it has to be typed again.
        good("POST", "/api/setup/provider", {"provider": "custom", "model": MODEL, "base_url": self.model.url,
                                             "api_key": self.model.key})
        good("POST", "/api/setup/verify", {})

    def stops_and_starts_like_a_sign_in(self):
        import winreg
        pids = [a["pid"] for a in services().values() if a["pid"]]
        assert supervisor.quit_all(60), "CODEC did not stop"
        left = []
        for pid in pids:
            try:
                codec_portable.probe(pid)
                left.append(pid)
            except (ProcessLookupError, PermissionError):
                pass
        assert not left and closed(8090) and closed(8091), f"still there: {left}"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, supervisor.RUN_KEY) as key:
            command = winreg.QueryValueEx(key, supervisor.RUN_NAME)[0]
        subprocess.Popen(command, cwd=HOME, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, creationflags=subprocess.DETACHED_PROCESS)
        until("CODEC's page", ready, 120)
        return command

    def everything_is_still_there(self):
        assert good("GET", "/api/setup/status")["connected"]
        assert any("teal" in str(f) for f in good("GET", "/api/memory/facts")["facts"])
        assert "café" in json.dumps(good("GET", "/api/notes?limit=50"), ensure_ascii=False)
        assert self.kept["schedule"] in json.dumps(good("GET", "/api/schedules"))
        assert status_of(self.kept["project"]) == "completed"
        assert ANSWER in chat("Still there?")["response"]          # the key is readable again
        return "model, fact, note, schedule, Project, chat"

    def key_is_not_in_any_file(self):
        found, read = [], 0
        for folder, names, files in os.walk(STATE):
            names[:] = [n for n in names if n != "python"]
            for name in files:
                path = os.path.join(folder, name)
                try:
                    with open(path, "rb") as f:
                        raw = f.read()
                except OSError:
                    continue
                read += 1
                if self.model.key.encode() in raw or self.model.key.encode("utf-16-le") in raw:
                    found.append(path)
        assert read > 10 and not found, (read, found)
        return f"{read} files"

    def files_are_private(self):
        open_ = [p for p in (STATE, os.path.join(STATE, "config.json"), os.path.join(STATE, "memory.db"),
                             os.path.join(STATE, "audit.log"), os.path.join(STATE, "logs"))
                 if codec_portable.open_to_others(p)]
        assert not open_, open_
        return "only this user, SYSTEM and the administrators"

    def logs_are_clean(self):
        bad = []
        for name in services():
            try:
                with open(supervisor.log_path(name), encoding="utf-8", errors="replace") as f:
                    lines = f.read().splitlines()
            except FileNotFoundError:
                continue
            bad += ["\n      ".join([f"{name}: {error[-1][:300]}", *error[-40:-1]]) for error in faults(lines)]
        bad = sorted(set(bad))
        assert not bad, "\n      ".join(["", *bad])
        return "no error in any service log"


STEPS = ("services_run", "pages_load", "nothing_is_connected_yet", "connect", "chat_works", "skills_answer", "speaks_and_hears",
         "memory_remembers", "notes_stay", "schedule_is_made", "project_writes_its_file",
         "project_goes_on_after_its_service_ended", "schedule_runs_on_time", "dashboard_comes_back",
         "pages_run_in_a_browser", "real_model_answers", "own_model_answers", "stops_and_starts_like_a_sign_in",
         "everything_is_still_there", "key_is_not_in_any_file", "files_are_private", "logs_are_clean")


AGAIN = ("services_run", "everything_is_still_there", "files_are_private", "logs_are_clean")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--test-machine", action="store_true", help="this computer is thrown away afterwards")
    parser.add_argument("--model", default="", help="address of a real model server, ends in /v1")
    parser.add_argument("--model-name", default="")
    parser.add_argument("--again", action="store_true", help="after a second install: is everything still there?")
    options = parser.parse_args()
    if not codec_portable.WINDOWS or not options.test_machine:
        sys.exit("This changes CODEC's settings and memory and ends its services: for a Windows test machine only.")
    sys.stdout.reconfigure(encoding="utf-8")
    check, failed = Check(options), []
    for name in AGAIN if options.again else STEPS:
        if name == "real_model_answers" and not options.model:
            continue
        started = time.monotonic()
        try:
            detail, mark = getattr(check, name)(), "ok    "
        except Exception as e:
            detail, mark = f"{type(e).__name__}: {e}", "FAILED"
            failed.append(name)
            if not isinstance(e, AssertionError):
                traceback.print_exc(file=sys.stdout)
        print(f"{mark} {name:<42}{time.monotonic() - started:6.1f} s  {detail}", flush=True)
        if failed == ["services_run"]:
            break
    with open(KEPT, "w") as f:
        json.dump({**check.kept, "port": check.model.port, "key": check.model.key}, f)
    if check.model.refused:
        print("The model refused:", sorted(set(check.model.refused)))
    if failed:
        for name, a in services().items():
            print(f"\n== {name}: {a['pm2_env']}")
            try:
                print(supervisor.tail(name, 40))
            except FileNotFoundError:
                print("no log")
        try:
            with open(os.path.join(STATE, "logs", "supervisor.log"), encoding="utf-8", errors="replace") as f:
                print("\n== supervisor\n" + f.read()[-3000:])
        except FileNotFoundError:
            pass
    print(f"\n{len(failed)} failed" + (": " + ", ".join(failed) if failed else ""))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
