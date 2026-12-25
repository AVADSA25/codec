"""CODEC Vibe project routes: files, checkpoints, undo (docs/VIBE-PROJECTS-DESIGN.md).

Thin HTTP layer over codec_vibe_projects. The disk work runs off the event loop.
All routes sit behind the dashboard's normal login; nothing here runs code.
VIBE_PROJECTS_ENABLED=false answers 404 so the page falls back to single-file Vibe.
Attaching an existing folder and detaching it (P-050, docs/VIBE-ATTACH-FOLDER-DESIGN.md) answer 403 to anything not
from this Mac: the owner types the folder's path at this Mac (R-10).
"""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

import codec_vibe_projects as vp
import codec_words

router = APIRouter()


async def _run(fn, *args, **kwargs):
    if not vp.enabled():
        return JSONResponse({"error": "Vibe projects are switched off"}, status_code=404)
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


_BAD_BODY = JSONResponse({"error": "Send a JSON object"}, status_code=400)


def _remote(request: Request) -> bool:
    from routes._shared import _is_remote_request
    return _is_remote_request(request)


@router.post("/api/vibe/projects/attach")
async def attach_folder(request: Request):
    """The owner's typed path, at this Mac only (R-10). Never called by a skill, an agent or a file."""
    if not vp.enabled():
        return JSONResponse({"error": "Vibe projects are switched off"}, status_code=404)
    if _remote(request):
        return JSONResponse({"error": codec_words.here("Attaching a folder works only on this Mac.")}, status_code=403)
    body = await _json(request)
    if body is None:
        return _BAD_BODY
    return await _run(vp.attach_folder, body.get("path"), body.get("folder_notes", False))


@router.post("/api/vibe/projects")
async def create_project(request: Request):
    body = await _json(request)
    if body is None:
        return _BAD_BODY
    return await _run(vp.create_project, body.get("title", ""), body.get("files"))


@router.get("/api/vibe/projects")
async def list_projects(limit: int = 100):
    return await _run(vp.list_projects, limit)


@router.get("/api/vibe/projects/{pid}")
async def project_info(pid: str):
    return await _run(vp.project_info, pid)


@router.delete("/api/vibe/projects/{pid}")
async def delete_project(pid: str, request: Request):
    """A created project goes to the trash; an attached folder is detached (R-18), from this Mac only."""
    if vp.enabled() and _remote(request) and await asyncio.to_thread(vp.is_attached, pid):
        return JSONResponse({"error": codec_words.here("Detaching a folder works only on this Mac.")}, status_code=403)
    return await _run(vp.trash_project, pid)


@router.get("/api/vibe/projects/{pid}/file")
async def read_file(pid: str, path: str = ""):
    return await _run(vp.read_file, pid, path)


@router.put("/api/vibe/projects/{pid}/file")
async def write_file(pid: str, request: Request):
    body = await _json(request)
    if body is None:
        return _BAD_BODY
    return await _run(vp.write_file, pid, body.get("path"), body.get("content"))


@router.post("/api/vibe/projects/{pid}/checkpoint")
async def checkpoint(pid: str, request: Request):
    body = await _json(request) or {}
    rec = await _run(vp.checkpoint_now, pid, str(body.get("label") or "Saved version")[:200])
    if isinstance(rec, JSONResponse):
        return rec
    return {"checkpoint": rec}


@router.post("/api/vibe/projects/{pid}/apply")
async def apply(pid: str, request: Request):
    body = await _json(request)
    if body is None:
        return _BAD_BODY
    return await _run(vp.apply_blocks, pid, body.get("blocks"), str(body.get("label") or "AI change")[:200])


@router.get("/api/vibe/projects/{pid}/checkpoints")
async def checkpoints(pid: str, limit: int = 100):
    return await _run(vp.list_checkpoints, pid, limit)


@router.get("/api/vibe/projects/{pid}/checkpoints/{cid}/changes")
async def checkpoint_changes(pid: str, cid: str):
    """The chips and the Revert link of a reloaded answer come from the checkpoint its row stores (P-077)."""
    return await _run(vp.checkpoint_changes, pid, cid)


@router.post("/api/vibe/projects/{pid}/fork")
async def fork(pid: str, request: Request):
    body = await _json(request)
    if body is None:
        return _BAD_BODY
    return await _run(vp.fork_project, pid, body.get("checkpoint"))


@router.get("/api/vibe/projects/{pid}/unversioned")
async def unversioned(pid: str):
    return await _run(vp.unversioned, pid)


@router.get("/api/vibe/projects/{pid}/diff")
async def diff(pid: str, request: Request):
    q = request.query_params
    return await _run(vp.diff, pid, q.get("from", ""), q.get("to", "working"), q.get("path") or None)


@router.post("/api/vibe/projects/{pid}/restore")
async def restore(pid: str, request: Request):
    body = await _json(request)
    if body is None:
        return _BAD_BODY
    scope = body.get("scope")
    if scope is None:
        return await _run(vp.restore, pid, body.get("checkpoint"))
    if scope != "ai":
        return JSONResponse({"error": 'scope can only be "ai"'}, status_code=400)
    return await _run(vp.restore, pid, body.get("checkpoint"), "ai")


@router.get("/api/vibe/projects/{pid}/restore/preview")
async def restore_preview(pid: str, checkpoint: str = ""):
    """How many files a whole-folder restore of an attached folder would change, and how many of them Vibe's AI did
    not change (R-13). Nothing is written but the record's stat cache."""
    return await _run(vp.restore_preview, pid, checkpoint)


@router.post("/api/vibe/projects/{pid}/undo")
async def undo(pid: str):
    return await _run(vp.undo_last_ai, pid)
