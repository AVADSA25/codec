"""CODEC Skill: Web sites — use the browser lane (Gate) on the sites it knows (docs/GATE-HANDSHAKE-DESIGN.md).

Runs Gate's command line with a fixed argv and no shell: `gate sites`, and
`gate run <site>.<action> --params <json> --as codec [--approval <id>]`. Site and action names come only
from Gate's own site list. A write comes back pending approval: the card is in the Inbox, the owner
approves it with his passkey, and "continue the website action" runs the same write again with the
approval id. CODEC never approves its own write. Never over MCP (Claude has Gate's own tools) and
never from the bridges.
"""
SKILL_NAME = "web_sites"
SKILL_DESCRIPTION = ("Use the websites the browser lane (Gate) knows: list them and their actions, run a "
                     "site's read action (for example new rentals on pisos), or start a write that waits for "
                     "the owner's approval in the Inbox.")
SKILL_MCP_EXPOSE = False
SKILL_TRIGGERS = [
    "web sites", "websites", "what sites", "which sites", "list sites", "sites you can use",
    "browser lane", "gate sites", "continue the website action", "website action",
]

import json
import os
import re
import subprocess

RUN_TIMEOUT_S = 110        # below its 120 s in codec_dispatch.SLOW_SKILL_TIMEOUTS
SITES_TIMEOUT_S = 20
MAX_DATA = 3000
_SITE = re.compile(r"[a-z0-9][a-z0-9-]{0,40}")
_ACTION = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,27}")
_APPROVAL = re.compile(r"[0-9a-f]{32}")
_CONTINUE = ("continue", "go ahead", "approved it", "i approved", "run it again")
_PENDING = []              # newest last: (approval id, site, action, params); this process only


def _cli() -> str:
    try:
        import codec_outside
        path = codec_outside.caller_settings("gate").get("cli", "")
    except Exception:
        path = "~/gate/bin/gate"
    return os.path.expanduser(path or "~/gate/bin/gate")


def _gate(argv, timeout):
    """Gate's JSON answer for one fixed argv, or a dict with ok False and a reason."""
    cli = _cli()
    if not (os.path.isfile(cli) and os.access(cli, os.X_OK)):
        return {"ok": False, "status": "error", "reason": "Gate is not installed on this Mac"}
    try:
        from codec_envscrub import scrub
        env = scrub(os.environ)
    except Exception:
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.path.expanduser("~")}
    try:
        out = subprocess.run([cli] + list(argv), capture_output=True, text=True, timeout=timeout, env=env,
                             stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return {"ok": False, "status": "error", "reason": "Gate took too long"}
    except OSError:
        return {"ok": False, "status": "error", "reason": "Gate could not be started"}
    try:
        got = json.loads(out.stdout)
    except ValueError:
        return {"ok": False, "status": "error", "reason": "Gate gave no answer"}
    return got if isinstance(got, dict) else {"ok": False, "status": "error", "reason": "Gate gave no answer"}


def _sites():
    got = _gate(["sites"], SITES_TIMEOUT_S)
    sites = got.get("sites") if got.get("ok") else None
    out = []
    for s in sites if isinstance(sites, list) else []:
        name = s.get("site") if isinstance(s, dict) else None
        if isinstance(name, str) and _SITE.fullmatch(name):
            acts = s.get("actions") if isinstance(s.get("actions"), dict) else {}
            out.append(dict(s, actions={a: str(v) for a, v in acts.items() if isinstance(a, str) and _ACTION.fullmatch(a)}))
    return out, got.get("reason")


def _kind(desc):
    return "write" if desc.startswith("write") else "read"


def _words(action):
    return re.sub(r"([a-z])([A-Z])", r"\1 \2", action).replace("_", " ").lower()


def _listing(sites):
    if not sites:
        return "Gate knows no websites yet."
    lines = ["Websites I can use through Gate:"]
    for s in sites:
        acts = ", ".join(f"{a} ({_kind(d)}{', blocked' if '(blocked)' in d else ''})" for a, d in s["actions"].items())
        state = "" if s.get("enabled") else " [switched off]"
        per_day = s.get("runsPerDay")
        left = f", {max(0, int(per_day) - int(s.get('runsToday') or 0))} runs left today" \
            if isinstance(per_day, int) and isinstance(s.get("runsToday"), int) else ""
        lines.append(f"- {s['site']}{state}: {acts or 'no actions'}{left}")
    return "\n".join(lines)


def _params(task):
    """The first JSON object in the request, else {}."""
    start = task.find("{")
    while start != -1:
        try:
            got, _end = json.JSONDecoder().raw_decode(task[start:])
            if isinstance(got, dict):
                return got
        except ValueError:
            pass
        start = task.find("{", start + 1)
    return {}


def _report(site, action, params, got):
    status = got.get("status")
    if status == "ok" or got.get("ok") is True:
        data = json.dumps(got.get("data"), ensure_ascii=False)
        if len(data) > MAX_DATA:
            data = data[:MAX_DATA] + " ..."
        try:
            import codec_fence
            data = codec_fence.fence(data, f"What {site} returned")
        except Exception:
            pass
        return f"{site}.{action} ran.\n{data}"
    if status == "pending_approval":
        approval = got.get("approval") if isinstance(got.get("approval"), dict) else {}
        aid = approval.get("id")
        if isinstance(aid, str) and _APPROVAL.fullmatch(aid):
            _PENDING.append((aid, site, action, params))
            del _PENDING[:-20]
        return (f"{site}.{action} is a write, so it waits for you. The approval card is in your Inbox "
                f"(check {str(approval.get('check') or '')[:8]}). Approve it with your passkey, then say "
                f"\"continue the website action\".")
    reason = str(got.get("reason") or got.get("code") or status or "no reason given")[:300]
    if status == "wall":
        return f"{site} stopped at a {got.get('wall') or 'wall'}: {reason}. If a handoff card is in your Inbox, clear it there."
    return f"Gate did not run {site}.{action}: {reason}"


def _run(site, action, params, approval=None):
    argv = ["run", f"{site}.{action}", "--params", json.dumps(params, ensure_ascii=False), "--as", "codec"]
    if approval:
        argv += ["--approval", approval]
    return _report(site, action, params, _gate(argv, RUN_TIMEOUT_S))


def run(task, app="", ctx=""):
    text = str(task or "")
    low = text.lower()
    if _PENDING and any(w in low for w in _CONTINUE):
        aid, site, action, params = _PENDING.pop()
        return _run(site, action, params, approval=aid)
    sites, reason = _sites()
    if not sites:
        return f"Gate gave no site list: {reason}" if reason else "Gate knows no websites yet."
    site = next((s for s in sites if re.search(rf"(?<![\w-]){re.escape(s['site'])}(?![\w-])", low)), None)
    if site is None:
        return _listing(sites)
    actions = site["actions"]
    named = [a for a in actions if a.lower() in low or _words(a) in low]
    reads = [a for a, d in actions.items() if _kind(d) == "read" and "(blocked)" not in d]
    action = max(named, key=len) if named else (reads[0] if len(reads) == 1 else None)
    if action is None:
        return f"Which action on {site['site']}? " + _listing([site]).split("\n", 1)[1][2:]
    if "(blocked)" in actions[action]:
        return f"{site['site']}.{action} is blocked in Gate's rules for this site."
    return _run(site["site"], action, _params(text))
