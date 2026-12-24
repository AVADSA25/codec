"""Put a Claude Code session on Remote Control, by name, so the owner can reach it from his phone.

"Put the image and video session on remote control" finds that session in the Claude desktop
app, opens it, and asks for Remote Control. Only the Claude app can turn Remote Control on, and
it offers that to a Claude session, not to another program. So this skill leaves a request in
~/.codec/claude_remote.json, and a Claude session that watches for requests (the "keeper",
docs/CLAUDE-REMOTE-DESIGN.md) turns it on. The skill then waits and reports what it can see.

The keeper runs this file:
    python3 skills/claude_remote.py due     sessions to turn on now, one JSON line each
    python3 skills/claude_remote.py start ID ...   open these sessions, so that it can be turned on
    python3 skills/claude_remote.py wait    sleeps until a session is asked for, prints it, ends
"""
SKILL_NAME = "claude_remote"
SKILL_DESCRIPTION = ("Turn on Remote Control for a Claude Code session, by name, so it can be reached "
                     "from the phone. Say: put the <name> session on remote control")
SKILL_TRIGGERS = ["on remote control", "remote control on", "remote control for", "remote control back",
                  "reconnect remote control", "turn on remote control", "enable remote control"]
# The names of the owner's sessions and the request stay on this Mac.
SKILL_MCP_EXPOSE = False

import glob
import json
import os
import re
import subprocess
import sys
import time

HOME = os.path.expanduser("~")
RECORDS = os.path.join(HOME, "Library/Application Support/Claude/claude-code-sessions/*/*/local_*.json")
LIVE = os.path.join(HOME, ".claude/sessions/*.json")
STATE = os.path.join(HOME, ".codec/claude_remote.json")   # {"requests": {id: time}, "watcher": pid}

WAIT_S = 40             # inside the 60 s a voice or chat skill may take
REQUEST_LIFE_S = 86400  # a request nobody served in a day is dropped
KEEP_DAYS = 7           # sessions used in the last week are put back after an app restart
_ID = re.compile(r"local_[0-9a-f-]{36}")
_FILLER = set("a an the my our this that it its please hey can could would you i want need to put "
              "get set turn switch make bring place back again on for with of in session sessions claude "
              "code chat project remote control enable reconnect connect start now and up is so".split())
_WAKE = re.compile(r"^\W*(?:(?:hey|ok|okay)\W+)?codec\b\W*", re.I)   # "hey codec, ..." is not a name
_OFF = re.compile(r"\b(off|disable|disconnect|stop|remove|without)\b")


def _read(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _running():
    """{session id: True when its process has a Remote Control link}, for the running sessions."""
    import codec_portable
    out = {}
    for path in glob.glob(LIVE):
        d = _read(path)
        try:
            codec_portable.probe(int(d["pid"]))
        except (KeyError, TypeError, ValueError, OSError):
            continue
        out[d.get("hostSessionId")] = bool(d.get("bridgeSessionId"))
    return out


def _connected():
    return {sid for sid, linked in _running().items() if linked}


def _sessions():
    """The app's sessions that are not archived, newest first."""
    out = [d for d in map(_read, glob.glob(RECORDS))
           if _ID.fullmatch(str(d.get("sessionId"))) and d.get("title") and not d.get("isArchived")]
    return sorted(out, key=lambda d: d.get("lastActivityAt") or 0, reverse=True)


def _words(text):
    return [w for w in re.findall(r"[^\W_]+", text.lower()) if w not in _FILLER]


def _find(task, sessions):
    """The sessions whose current or earlier title fits best; [] when none fits half the words."""
    said = _words(_WAKE.sub("", task))
    if not said:
        return []

    def fit(title):
        have = _words(title)
        hits = sum(any(w == h or (min(len(w), len(h)) > 3 and (w.startswith(h) or h.startswith(w)))
                       for h in have) for w in said)
        return (hits / len(said), hits / max(len(have), 1))

    scored = []
    for d in sessions:
        now = fit(d["title"])
        old = max((fit(str(t)) for t in d.get("previousTitles") or []), default=(0, 0))
        scored.append((max((now[0], 1, now[1]), (old[0], 0, old[1])), d))
    best = max((s for s, _ in scored), default=(0, 0, 0))
    if best[0] < 0.5:
        return []
    found, titles = [], set()
    for score, d in scored:   # newest first: of several with one title, the newest
        if score == best and d["title"] not in titles:
            titles.add(d["title"])
            found.append(d)
    return found


def _change(mutate):
    import codec_jsonstore
    return codec_jsonstore.read_modify_write(STATE, lambda s: mutate(s if isinstance(s, dict) else {}))


def _request(session_id):
    def add(state):
        state.setdefault("requests", {})[session_id] = time.time()
        return state
    _change(add)


def _open(session_id):
    """Open the session in the app without bringing the app to the front; that starts it."""
    subprocess.run(["open", "-g", "claude://claude.ai/epitaxy/" + session_id],
                   capture_output=True, timeout=10)


def run(task, app="", ctx=""):
    if "remote control" not in task.lower():
        return None
    if _OFF.search(task.lower()):
        return "I can only turn Remote Control on. To turn it off, use the session's own menu in Claude."
    sessions = _sessions()
    if not sessions:
        return "I found no Claude Code sessions on this Mac."
    found = _find(task, sessions)
    if not found:
        names = list(dict.fromkeys(d["title"] for d in sessions if not d.get("scheduledTaskId")))
        return "Which session? The latest are: " + ", ".join(names[:5]) + "."
    if len(found) > 1:
        return "Which one: " + ", or ".join(d["title"] for d in found[:4]) + "?"
    sid, title = found[0]["sessionId"], found[0]["title"]
    if sid in _connected():
        return f"{title} is already on Remote Control."
    _request(sid)
    _open(sid)
    deadline = time.time() + WAIT_S
    while time.time() < deadline:
        time.sleep(1)
        if sid in _connected():
            return f"{title} is on Remote Control. You can open it on your phone."
    return (f"{title} is open on the Mac, but Remote Control is not on yet. I left the request "
            "for the keeper session in Claude; it turns it on at its next check.")


# ── The keeper's side ───────────────────────────────────────────────────

def start(sid):
    """Open a session and wait until its process runs: the app refuses Remote Control before that."""
    if not _ID.fullmatch(sid):
        return False
    if sid not in _running():
        _open(sid)
    deadline = time.time() + WAIT_S
    while sid not in _running():
        if time.time() > deadline:
            return False
        time.sleep(1)
    return True


def due(now=None):
    """Sessions that should be on Remote Control and are not: the open requests, then those the
    owner had it on for and used in the last week (the app puts back only 8 after it restarts).
    Sessions started from the phone and scheduled runs are left out."""
    now = time.time() if now is None else now
    on = _connected()
    asked = {}

    def prune(state):
        asked.clear()
        asked.update({k: t for k, t in (state.get("requests") or {}).items()
                      if k not in on and now - t < REQUEST_LIFE_S})
        state["requests"] = dict(asked)
        return state
    _change(prune)
    out = []
    for d in _sessions():
        sid = d["sessionId"]
        if sid in on:
            continue
        wanted = (d.get("remoteControlUserEnabled") is True and not d.get("remoteControlSpawn")
                  and not d.get("scheduledTaskId")
                  and now - (d.get("lastActivityAt") or 0) / 1000 < KEEP_DAYS * 86400)
        if sid in asked or wanted:
            out.append({"session_id": sid, "title": d["title"], "why": "asked" if sid in asked else "was_on"})
    return sorted(out, key=lambda r: r["why"] != "asked")


def wait(poll_s=2):
    """Print the sessions asked for and return as soon as there is one. A newer waiter takes
    over: the older one returns with nothing."""
    me = os.getpid()

    def claim(state):
        state["watcher"] = me
        return state
    _change(claim)
    def hand_over(ids):   # once each: a refused request would otherwise end every new wait at once
        def mark(state):
            state["handed"] = {i: (state.get("requests") or {}).get(i) for i in ids}
            return state
        _change(mark)

    seen = None
    while True:
        state = _read(STATE)
        if state.get("watcher") != me:
            return []
        requests = state.get("requests") or {}
        if requests != seen:   # due() reads every session record, so only when something changed
            handed = state.get("handed") or {}
            rows = [r for r in due() if r["why"] == "asked"
                    and requests.get(r["session_id"]) != handed.get(r["session_id"])]
            if rows:
                hand_over([r["session_id"] for r in rows])
                return rows
            seen = dict(_read(STATE).get("requests") or {})
        time.sleep(poll_s)


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    if sys.argv[1:2] == ["start"]:
        for sid in sys.argv[2:]:
            print(sid, "running" if start(sid) else "did not start", flush=True)
        sys.exit()
    for r in wait() if sys.argv[1:] == ["wait"] else due():
        print(json.dumps(r))
