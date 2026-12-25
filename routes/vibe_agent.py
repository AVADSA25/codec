"""CODEC Vibe coding agent routes (docs/VIBE-AGENT-DESIGN.md, step 3a).

Thin HTTP layer over codec_vibe_agent. A run is a background thread; the page starts it, then
polls GET .../agent/{run}?since=N (optionally waiting a few seconds for news). Everything sits
behind the dashboard's normal login. Nothing here runs a program. VIBE_AGENT_ENABLED=false or
VIBE_PROJECTS_ENABLED=false answers 404.
"""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

import codec_vibe_agent as va
import codec_vibe_projects as vp
import codec_words

router = APIRouter()

_BAD_BODY = JSONResponse({"error": "Send a JSON object"}, status_code=400)


async def _call(fn, *args, **kwargs):
    if not vp.enabled() or not va.enabled():
        return JSONResponse({"error": "The agent is switched off"}, status_code=404)
    try:
        return await asyncio.to_thread(fn, *args, **kwargs)
    except vp.VibeError as e:
        return JSONResponse({"error": e.message}, status_code=e.status)


async def _json(request: Request):
    try:
        body = await request.json()
    except Exception:
        return None
    return body if isinstance(body, dict) else None


@router.get("/api/vibe/agent/models")
async def models():
    return await _call(va.models_info)


@router.get("/api/vibe/doctor")
async def doctor(request: Request):
    """The Vibe health check (P-065, docs/VIBE-RUNCARD-DESIGN.md): five booleans, nothing else. Read-only, this Mac
    only, and it answers with the agent switched off too."""
    from routes._shared import _is_remote_request
    if _is_remote_request(request):
        return JSONResponse({"error": codec_words.here("The check runs only at this Mac.")}, status_code=403)
    from routes.vibe import VIBE_DB
    return await asyncio.to_thread(va.doctor, VIBE_DB)


@router.get("/api/vibe/agent/live")
async def live():
    """The run going on this Mac, ids only: the page opened from a phone push shows it again (P-070)."""
    return await _call(va.live_run)


@router.post("/api/vibe/projects/{pid}/agent/run")
async def run(pid: str, request: Request):
    body = await _json(request)
    if body is None:
        return _BAD_BODY
    from routes._shared import _is_remote_request
    return await _call(va.start_run, pid, body.get("goal"), model=body.get("model") or "local",
                       confirm_cloud=body.get("confirm_cloud") is True, history=body.get("history"),
                       can_run=not _is_remote_request(request), mode=body.get("mode"), tools=body.get("tools"),
                       temporary=body.get("temporary") is True, cloud_id=body.get("cloud_id"))


@router.get("/api/vibe/projects/{pid}/agent/runs")
async def runs(pid: str):
    return await _call(va.list_runs, pid)


@router.get("/api/vibe/projects/{pid}/agent/left-off")
async def left_off(pid: str):
    """Where you left off (P-077): the last run's own report, read from its log. Before /{run_id} on purpose."""
    return await _call(va.left_off, pid)


async def _mac_only(request: Request):
    from routes._shared import _is_remote_request
    if _is_remote_request(request):
        return JSONResponse({"error": codec_words.here("Commands are approved only at this Mac.")}, status_code=403)
    return None


@router.get("/api/vibe/projects/{pid}/agent/commands")
async def commands(pid: str, request: Request):
    no = await _mac_only(request)
    if no is not None:
        return no
    return await _call(va.commands, pid)


@router.get("/api/vibe/projects/{pid}/agent/rules")
async def rules(pid: str, request: Request):
    """The owner's rules like "git diff *" (P-048, docs/VIBE-ALLOW-RULES-DESIGN.md). Before /{run_id} on purpose."""
    no = await _mac_only(request)
    if no is not None:
        return no
    return await _call(va.command_rules, pid)


@router.post("/api/vibe/projects/{pid}/agent/rules")
async def add_rule(pid: str, request: Request):
    """Only the owner's click at this Mac adds a rule; 400 with the reason when the editor refuses it."""
    no = await _mac_only(request)
    if no is not None:
        return no
    body = await _json(request)
    if body is None:
        return _BAD_BODY
    return await _call(va.add_command_rule, pid, body.get("rule"))


@router.post("/api/vibe/projects/{pid}/agent/rules/forget")
async def forget_rule(pid: str, request: Request):
    no = await _mac_only(request)
    if no is not None:
        return no
    body = await _json(request)
    if body is None:
        return _BAD_BODY
    return await _call(va.forget_command_rule, pid, body.get("rule"))


@router.get("/api/vibe/projects/{pid}/agent/{run_id}")
async def get_run(pid: str, run_id: str, since: int = 0, wait: float = 0.0, replies: int = -1):
    view = await _call(va.get_run, pid, run_id, since, wait)
    if replies >= 0 and isinstance(view, dict):        # the Raw replies switch asks by name (P-069); never by default
        got = await _call(va.run_replies, pid, run_id, replies)
        view["replies"] = got if isinstance(got, list) else []
    return view


@router.post("/api/vibe/projects/{pid}/agent/{run_id}/stop")
async def stop(pid: str, run_id: str):
    return await _call(va.stop_run, pid, run_id)


@router.post("/api/vibe/projects/{pid}/agent/{run_id}/approve")
async def approve(pid: str, run_id: str, request: Request):
    no = await _mac_only(request)
    if no is not None:
        return no
    body = await _json(request)
    if body is None:
        return _BAD_BODY
    return await _call(va.approve_run, pid, run_id, body.get("id"), body.get("decision"), body.get("network") is True)


@router.post("/api/vibe/projects/{pid}/agent/commands/forget")
async def forget(pid: str, request: Request):
    no = await _mac_only(request)
    if no is not None:
        return no
    body = await _json(request)
    if body is None:
        return _BAD_BODY
    return await _call(va.forget, pid, body.get("command"))


@router.post("/api/vibe/projects/{pid}/agent/commands/check")
async def mark_check(pid: str, request: Request):
    """The owner's "Use as check" click (P-045 part 2, docs/VIBE-AGENT-EDIT-CHECKS-DESIGN.md): mark one of the project's
    always-allowed commands as the check that runs at the agent's finish (`on` true), or clear it (`on` false). This Mac
    only, like approve and forget: the only way a command becomes the check."""
    no = await _mac_only(request)
    if no is not None:
        return no
    body = await _json(request)
    if body is None:
        return _BAD_BODY
    return await _call(va.mark_check, pid, body.get("command"), body.get("on"))


@router.post("/api/vibe/projects/{pid}/agent/{run_id}/answer")
async def answer(pid: str, run_id: str, request: Request):
    body = await _json(request)
    if body is None:
        return _BAD_BODY
    text = body.get("text") if isinstance(body.get("text"), str) and body.get("text").strip() else body.get("choice")
    return await _call(va.answer_run, pid, run_id, body.get("id"), text)


@router.post("/api/vibe/projects/{pid}/agent/{run_id}/message")
async def message(pid: str, run_id: str, request: Request):
    """The owner's note to a running agent, read at its next step (P-044). Answerable from anywhere, like /answer."""
    body = await _json(request)
    if body is None:
        return _BAD_BODY
    return await _call(va.message_run, pid, run_id, body.get("text"))


@router.post("/api/vibe/projects/{pid}/agent/{run_id}/continue")
async def continue_(pid: str, run_id: str, request: Request):
    """A new run that goes on with an ended run's turns (P-044). A cloud run needs confirm_cloud true again;
    commands follow this request's origin, as for /run."""
    body = await _json(request)
    if body is None:
        return _BAD_BODY
    from routes._shared import _is_remote_request
    return await _call(va.continue_run, pid, run_id, confirm_cloud=body.get("confirm_cloud") is True,
                       can_run=not _is_remote_request(request))


@router.post("/api/vibe/projects/{pid}/agent/{run_id}/plan")
async def plan(pid: str, run_id: str, request: Request):
    """The owner's choice on a finished plan run (P-047): build it (as written, or his own text in `plan`) or plan
    again with a `note`. The new run is a normal run: a cloud one needs confirm_cloud true, commands follow this
    request's origin, as for /run and /continue."""
    body = await _json(request)
    if body is None:
        return _BAD_BODY
    from routes._shared import _is_remote_request
    return await _call(va.plan_decision, pid, run_id, body.get("decision"), plan=body.get("plan"), note=body.get("note"),
                       model=body.get("model") or "local", confirm_cloud=body.get("confirm_cloud") is True,
                       can_run=not _is_remote_request(request))
