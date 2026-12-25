"""Long jobs Claude starts over MCP (docs/AUTO-EVERYTHING-DESIGN.md, part 2): a crew, an image, a Vibe build, a Project.

The MCP tool `codec_job` (codec_mcp) only passes the request on to these two routes, with the internal token. A web
page or a mail Claude reads could tell it to use the tool, so the owner's Allow is the protection: a crew, an image and
a Vibe build start only after the Allow button (or the bare word "allow") on a card that shows the whole request. A
Project is drafted at once, and the owner's approval of the plan is its Allow, as for his own Projects.

Off by default (codec_config.claude_jobs_enabled); both routes answer 404 then. Jobs live in memory: after a dashboard
restart an open question is void and the job is unknown.
"""
from __future__ import annotations

import logging
import re
import secrets
import threading
import time
import unicodedata

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

import codec_words
from codec_config import claude_jobs_enabled

log = logging.getLogger("routes.claude_jobs")
router = APIRouter()

ACTIONS = ("crew", "image", "vibe", "project")
MAX_REQUEST_CHARS = 1500        # with CODEC's own lines it stays under the 2,000 characters the Inbox shows
MAX_RESULT_CHARS = 20_000
MAX_ACTIVE = 3                  # waiting for Allow, or running
MAX_PER_DAY = 20
ALLOW_S = 600
KEEP = 60                       # jobs remembered; the oldest go first
POLL_S = 2.0
ALLOW, DECLINE = "Allow", "Decline"
ACTIVE = ("waiting", "starting", "running")

_JOBS: dict[str, dict] = {}
_LOCK = threading.Lock()
_DAY = {"date": "", "count": 0}

# Characters that show as nothing but are not in Unicode's format class: fillers and variation selectors.
_BLANK = re.compile("[͏ᅟᅠ឴឵᠋-᠏⠀ㅤﾠ︀-️\U000e0100-\U000e01ef]")


class JobError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


def clean(text: str) -> str:
    """The request as the card can show it: no control, zero-width, direction-changing or blank characters."""
    text = re.sub("\r\n|[\r  ]", "\n", text).replace("\t", " ")
    text = "".join(c for c in _BLANK.sub("", text)
                   if c == "\n" or unicodedata.category(c) not in ("Cc", "Cf", "Cn", "Co", "Cs"))
    return re.sub(r"\n\s*\n\s*\n", "\n\n", text).strip()


def _audit(job: dict, state: str) -> None:
    """One line per state: the action, the id and counts. Never the request or the result."""
    try:
        from codec_audit import log_event
        end = job["state"] if state == "ended" else ""
        bad = state in ("declined", "expired") or end in ("failed", "stopped")
        log_event("claude_job", "codec-claude-jobs", f"claude job {state}",
                  extra={"state": state, "action": job["action"], "name": job["name"], "job": job["id"],
                         "chars": len(job["request"]), "end": end},
                  outcome="warning" if bad else "ok", level="warning" if bad else "info")
    except Exception:
        pass


def _crews() -> dict:
    from codec_agents import CREW_REGISTRY
    return CREW_REGISTRY


def _check(action, request, name) -> tuple[str, str, str]:
    """(action, request, name), or JobError with what Claude has to change. Nothing is asked before this passes."""
    if action not in ACTIONS:
        raise JobError(400, "The action is one of: " + ", ".join(ACTIONS) + ", status.")
    if not isinstance(request, str) or not isinstance(name, str):
        raise JobError(400, "request and name are text.")
    text = clean(request)
    if len(text) > MAX_REQUEST_CHARS:
        raise JobError(400, f"The request has {len(text)} characters. The owner must see all of it: "
                            f"at most {MAX_REQUEST_CHARS}.")
    if action == "crew":
        from routes import agents
        if name not in _crews():
            raise JobError(400, "Unknown crew. The crews: " + ", ".join(sorted(_crews())) + ".")
        if agents.crews_blocked():
            raise JobError(402, agents.crews_blocked())
        import codec_cloud_models
        if codec_cloud_models.active_entry() is not None:
            raise JobError(409, "CODEC's chat runs on a cloud model now. Claude's jobs use the local model only.")
        if not _crews()[name]["args"]:
            return action, "", name         # this crew takes no request: show none, use none
    if not text:
        raise JobError(400, "Write the request.")
    if action == "image":
        import codec_image
        why = codec_image.unavailable_reason()
        if why:
            raise JobError(409, why)
    if action == "vibe":
        import codec_vibe_agent as va
        import codec_vibe_projects as vp
        if not (vp.enabled() and va.enabled()):
            raise JobError(409, "Vibe is switched off.")
    return action, text, name if action == "crew" else ""


def card(job: dict) -> str:
    """CODEC's own lines first, so nothing in the request can pass for them or push them out of sight."""
    if job["action"] == "crew":
        what = f"run the crew {job['name']} ({_crews()[job['name']]['description']})"
        back = codec_words.here("What the crew writes goes back to Claude, so it leaves this Mac.")
    elif job["action"] == "image":
        what, back = "create one image", "Claude gets its name and a link, not the picture."
    else:
        what = "build something in a new Vibe project, without running commands"
        back = "Claude gets its name and a link, not the code."
    return f"Claude wants to {what}.\n{back}\nClaude's whole request:\n\n{job['request'] or '(none)'}"


def _allowed(job: dict) -> str:
    """allowed | declined | expired. Only the Allow button or the bare word counts; any error is a no."""
    began = time.monotonic()
    try:
        import codec_ask_user
        answer = codec_ask_user.ask(card(job), options=[ALLOW, DECLINE], timeout=ALLOW_S, destructive=True,
                                    destructive_verb="allow", agent="Claude", asked_from="mcp")
    except Exception as e:
        log.warning("claude job: the question failed: %s", type(e).__name__)
        return "declined"
    if isinstance(answer, str) and answer.strip().lower() == ALLOW.lower():
        return "allowed"
    return "expired" if time.monotonic() - began >= ALLOW_S - 2 else "declined"


def _title(text: str) -> str:
    return " ".join(text.split())[:60]


def _start(job: dict) -> None:
    """Start the job with the functions the pages use. Local model only, and no commands in Vibe."""
    action, text = job["action"], job["request"]
    if action == "crew":
        from routes import agents
        args = _crews()[job["name"]]["args"]
        job["ref"] = agents.start_crew(job["name"], {a: text if i == 0 else "" for i, a in enumerate(args)})
    elif action == "image":
        import codec_image
        job["ref"] = codec_image.submit(prompt=text, count=1)["id"]
    elif action == "vibe":
        import codec_vibe_agent as va
        import codec_vibe_agent_proto as proto
        import codec_vibe_projects as vp
        if va.live_run()["run"]:
            raise JobError(409, "Vibe is busy with another build.")
        job["project"] = vp.create_project(_title(text))["id"]
        # The tools list is explicit: a call from this Mac's MCP server must never bring commands along.
        job["ref"] = va.start_run(job["project"], text, model="local", confirm_cloud=False, can_run=False,
                                  tools=[t for t in proto.TOOLS if t != "run_check"])["run"]
    else:
        from routes import agents
        job["ref"] = agents.create_agent(agents.CreateAgentBody(title="Claude: " + _title(text),
                                                                description=text))["agent_id"]


def _look(job: dict) -> dict:
    """How a started job stands now: state (running | done | failed | stopped), and what Claude may see of it."""
    action, ref = job["action"], job["ref"]
    if action == "crew":
        from routes._shared import _agent_jobs
        run = _agent_jobs.get(ref) or {}
        last = (run.get("progress") or [""])[-1]
        if isinstance(last, dict):
            last = last.get("message") or last.get("text") or last.get("status") or ""
        state = {"running": "running", "complete": "done", "cancelled": "stopped"}.get(run.get("status"), "failed")
        out = {"state": state, "last": str(last)[:200]}
        if state == "done":
            text = str(run.get("result") or "")
            out["result"] = text[:MAX_RESULT_CHARS]
            if len(text) > MAX_RESULT_CHARS:
                out["last"] = f"The result is cut: {MAX_RESULT_CHARS} of {len(text)} characters."
        elif state == "failed":
            out["last"] = str(run.get("error") or "The crew did not finish.")[:300]
        return out
    if action == "image":
        import codec_image
        img = codec_image.get(ref) or {}
        state = {"queued": "running", "running": "running", "done": "done",
                 "cancelled": "stopped"}.get(img.get("state"), "failed")
        out = {"state": state, "last": str(img.get("error") or img.get("stage") or "")[:300]}
        if state == "done" and img.get("results"):
            out["link"] = img["results"][0]
        return out
    if action == "vibe":
        import codec_vibe_agent as va
        run = va.get_run(job["project"], ref)
        state = {"running": "running", "waiting": "running", "done": "done", "stopped": "stopped"}.get(run["status"], "failed")
        last = "It waits for the owner's answer in Vibe." if run["status"] == "waiting" else f"Step {run.get('step', 0)}"
        return {"state": state, "last": last, "link": "/vibe?project=" + job["project"]}
    import codec_agent_plan
    status = (codec_agent_plan.load_manifest(ref) or {}).get("status", "unknown")
    said = {"draft_pending": "CODEC writes the plan. It may ask the owner a question first.",
            "awaiting_approval": "The plan waits for the owner's Approve in CODEC.",
            "plan_failed": "CODEC could not write a plan."}.get(status, status.replace("_", " "))
    # Written is done: the plan may wait for days, and must not hold one of the three places meanwhile.
    state = "running" if status == "draft_pending" else "failed" if status in ("plan_failed", "unknown") else "done"
    return {"state": state, "last": said, "link": "/tasks"}


def _run(job: dict) -> None:
    """The job's own thread: ask, start, follow to the end."""
    try:
        if job["action"] != "project":
            answer = _allowed(job)
            if answer != "allowed":
                job["state"] = answer
                _audit(job, answer)
                return
            job["state"] = "starting"
            _audit(job, "allowed")
        _start(job)
        job["state"] = "running"
        _audit(job, "started")
        while job["state"] == "running":
            time.sleep(POLL_S)
            job["state"] = _look(job)["state"]
    except Exception as e:
        log.warning("claude job %s failed: %s", job["action"], type(e).__name__)
        job["error"] = str(getattr(e, "message", "") or getattr(e, "detail", "") or f"It could not start ({type(e).__name__}).")[:300]
        job["state"] = "failed"
    _audit(job, "ended")


def submit(action, request="", name="") -> dict:
    action, text, name = _check(action, request, name)
    job = {"id": "job_" + secrets.token_hex(6), "action": action, "name": name, "request": text,
           "state": "starting" if action == "project" else "waiting", "ref": None, "project": None, "error": ""}
    with _LOCK:
        today = time.strftime("%Y-%m-%d")
        if _DAY["date"] != today:
            _DAY.update(date=today, count=0)
        if sum(j["state"] in ACTIVE for j in _JOBS.values()) >= MAX_ACTIVE:
            raise JobError(429, f"{MAX_ACTIVE} jobs from Claude wait or run already. Try again when one has ended.")
        if _DAY["count"] >= MAX_PER_DAY:
            raise JobError(429, f"Claude started {MAX_PER_DAY} jobs today. That is the limit for one day.")
        _DAY["count"] += 1
        for old in [i for i, j in _JOBS.items() if j["state"] not in ACTIVE][:max(0, len(_JOBS) - KEEP + 1)]:
            del _JOBS[old]
        _JOBS[job["id"]] = job
    _audit(job, "asked")
    threading.Thread(target=_run, args=(job,), daemon=True, name=job["id"]).start()
    return view(job["id"])


def view(job_id) -> dict:
    """A job started here, or JobError 404: the owner's own crews, images, builds and Projects are never found."""
    with _LOCK:
        job = _JOBS.get(job_id) if isinstance(job_id, str) else None
    if job is None:
        raise JobError(404, "Unknown job. CODEC may have restarted since: start it again.")
    out = {"id": job["id"], "action": job["action"], "name": job["name"], "state": job["state"], "last": job["error"]}
    if job["state"] == "waiting":
        out["last"] = f"Nothing has started. The owner has {ALLOW_S // 60} minutes to press Allow in CODEC."
    elif job["state"] in ("declined", "expired"):
        out["last"] = "The owner did not allow it. Nothing was started. Do not ask again unless the owner tells you to."
    elif job["ref"] and not job["error"]:
        try:
            out.update(_look(job))
        except Exception:                       # the owner deleted it since, for example a Vibe project
            out["last"] = "CODEC cannot find it any more."
    return out


async def _answer(fn, *args):
    import asyncio
    if not await asyncio.to_thread(claude_jobs_enabled):
        return JSONResponse({"error": "Jobs from Claude are switched off in CODEC."}, status_code=404)
    try:
        return {"job": await asyncio.to_thread(fn, *args)}
    except JobError as e:
        return JSONResponse({"error": e.message}, status_code=e.status)


@router.post("/api/claude/jobs")
async def start_job(request: Request):
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return JSONResponse({"error": "Send a JSON object"}, status_code=400)
    return await _answer(submit, body.get("action"), body.get("request") or "", body.get("name") or "")


@router.get("/api/claude/jobs/{job_id}")
async def get_job(job_id: str):
    return await _answer(view, job_id)
