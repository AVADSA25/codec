"""Auto mode routes (docs/AUTO-MODE-DESIGN.md, docs/AUTO-EVERYTHING-DESIGN.md): the /auto page and
POST /api/auto/route {text, history, web, files, asked}. `files` holds names only: the page never sends their text
here. `asked`: they all went with an earlier message already.

The route only decides (codec_auto_router); it runs nothing. The page runs the decision through the
existing endpoints, and asks the owner first for anything with a side effect. AUTO_MODE_ENABLED=false or
config.json auto_mode.enabled=false answers 404 for both.
"""
from __future__ import annotations

import asyncio
import os

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse

import codec_words
from routes._shared import _NO_CACHE

router = APIRouter()

_PAGE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "codec_auto.html")
MAX_BODY_BYTES = 64_000


def enabled() -> bool:
    if os.environ.get("AUTO_MODE_ENABLED", "true").strip().lower() in ("false", "0", "no", "off"):
        return False
    try:
        from codec_config import load_config
        block = load_config().get("auto_mode")
    except Exception:
        return True
    return not (isinstance(block, dict) and block.get("enabled") is False)


def _off() -> JSONResponse:
    return JSONResponse({"error": "Auto mode is switched off"}, status_code=404)


@router.get("/auto", response_class=HTMLResponse)
async def auto_page():
    if not await asyncio.to_thread(enabled):
        return HTMLResponse("<h1>Auto mode is switched off</h1>", status_code=404, headers=_NO_CACHE)
    with open(_PAGE) as f:
        return HTMLResponse(codec_words.page(f.read()), headers=_NO_CACHE)


@router.post("/api/auto/route")
async def auto_route(request: Request):
    if not await asyncio.to_thread(enabled):
        return _off()
    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        return JSONResponse({"error": "That message is too long"}, status_code=413)
    try:
        import json
        body = json.loads(raw or b"{}")
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return JSONResponse({"error": "Send a JSON object"}, status_code=400)
    text = body.get("text")
    if not isinstance(text, str) or not text.strip():
        return JSONResponse({"error": "Type a message first"}, status_code=400)
    web = body.get("web") is True
    import codec_auto_router as router_mod
    files = body.get("files")
    decision, ms = await asyncio.to_thread(router_mod.route_timed, text, body.get("history"), web, files,
                                           body.get("asked") is True)
    try:
        from codec_audit import audit
        # Metadata only: never the message, the task or a file name.
        audit(decision.name or decision.kind, event="auto_routed", source="codec-auto", duration_ms=ms,
              task_len=len(text), transport="chat",
              extra={"kind": decision.kind, "approval": decision.approval, "route_source": decision.source,
                     "shortlist": len(decision.shortlist), "web": web, "files": len(router_mod.file_names(files))})
    except Exception:
        pass
    out = decision.to_dict()
    out["ms"] = ms
    return out
