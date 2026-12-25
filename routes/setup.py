"""First-run connection endpoints — see codec_setup for the why.

Thin wrappers on purpose: validation, provider choice and the verification call
all live in codec_setup so the installer, the app and the tests exercise one
implementation rather than three.
"""
from __future__ import annotations

import asyncio

from fastapi import APIRouter
from fastapi.responses import JSONResponse

import codec_setup

router = APIRouter()


@router.get("/api/setup/status")
async def setup_status():
    """Is a brain connected? Drives the first-run screen."""
    return await asyncio.to_thread(codec_setup.status)   # it probes a port


@router.post("/api/setup/provider")
async def set_provider(body: dict):
    """Record a provider choice. Deliberately does NOT mark it connected —
    only /api/setup/verify can, after a real request succeeds."""
    b = body or {}
    mode = str(b.get("provider") or b.get("mode") or "")
    result = codec_setup.set_provider(
        mode,
        model=str(b.get("model") or ""),
        base_url=str(b.get("base_url") or ""),
        api_key=str(b.get("api_key") or ""),
    )
    return JSONResponse(result, status_code=200 if result.get("ok") else 400)


@router.post("/api/setup/verify")
async def verify():
    """Ask the configured endpoint a real question and report what happened."""
    result = await asyncio.to_thread(codec_setup.verify)   # up to 45 s
    return JSONResponse(result, status_code=200 if result.get("ok") else 409)


@router.get("/api/setup/local_models")
async def local_models():
    return {"models": codec_setup.discover_local_models(),
            "bundled": codec_setup.BUNDLED_LOCAL_MODEL}


@router.post("/api/setup/download_local")
async def download_local():
    """Fetch the bundled local model into ~/.codec/models, in the background."""
    result = codec_setup.start_download()
    return JSONResponse(result, status_code=200 if result.get("ok") else 409)


@router.get("/api/setup/download_status")
async def download_status():
    return codec_setup.download_status()
