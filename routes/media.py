"""CODEC Media API routes — webcam, screenshot, clipboard.

D5 / SR-46: extracted from codec_dashboard.py. These are simple shell-
adjacent media endpoints (capture / read clipboard / take screenshot).

NOT included here: /api/upload and /api/upload_image. Those involve the
B1 / SR-15 size-cap defense + the B1 / SR-16 fence-marker helper +
permitted-path checks — kept in codec_dashboard.py to keep the security-
hardening review surface tight. Future PR may extract them as a single
upload module.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import subprocess
from datetime import datetime

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

import codec_models
import codec_portable
from routes._shared import _audit_event
from codec_config_path import config_path  # where config.json is (CODEC_CONFIG_PATH in tests)

router = APIRouter()


def _no_webcam():
    return JSONResponse({"error": "The webcam is not available on Windows yet."}, status_code=500)


@router.post("/api/webcam")
async def webcam_capture(request: Request):
    """Save webcam photo and optionally analyze with vision model."""
    if codec_portable.WINDOWS:
        return _no_webcam()
    body = await request.json()
    image_b64 = body.get("image", "")
    analyze = body.get("analyze", False)
    prompt = body.get("prompt", "Describe what you see in this webcam photo.")
    if not image_b64:
        return JSONResponse({"error": "No image data"}, status_code=400)
    try:
        # Save photo
        photo_dir = os.path.expanduser("~/.codec/photos")
        os.makedirs(photo_dir, exist_ok=True)
        filename = f"webcam_{datetime.now().strftime('%Y%m%d_%H%M%S')}.jpg"
        filepath = os.path.join(photo_dir, filename)
        with open(filepath, "wb") as f:
            f.write(base64.b64decode(image_b64))
        result = {"saved": filepath, "filename": filename}
        # Optional vision analysis
        if analyze:
            try:
                import requests as rq
                config = {}
                try:
                    with open(config_path()) as f:
                        config = json.load(f)
                except Exception:
                    pass
                vision_url = config.get("vision_base_url", "http://localhost:8083/v1")
                vision_model = codec_models.resolve("vision", config)
                payload = {
                    "model": vision_model,
                    "messages": [{"role": "user", "content": [
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"}},
                        {"type": "text", "text": prompt}
                    ]}],
                    "max_tokens": 4000, "temperature": 0.7
                }
                # In a thread: on the event loop this froze the whole dashboard while the model answered.
                r = await asyncio.to_thread(rq.post, f"{vision_url}/chat/completions", json=payload,
                                            headers={"Content-Type": "application/json"}, timeout=120)
                result["analysis"] = r.json()["choices"][0]["message"]["content"].strip()
                result["model"] = vision_model
            except Exception as e:
                result["analysis_error"] = str(e)
        _audit_event("webcam_capture", filename=filename, analyze=analyze)
        return result
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@router.get("/api/webcam/stream")
async def webcam_stream():
    """MJPEG stream from the Mac's webcam — for remote viewing from phone/tablet."""
    if codec_portable.WINDOWS:
        return _no_webcam()
    import codec_webcam

    try:
        cam = await asyncio.to_thread(codec_webcam.Camera().start)
    except codec_webcam.WebcamError as e:
        return JSONResponse({"error": str(e)}, status_code=500)

    async def generate():
        try:
            while True:
                try:
                    data = await asyncio.to_thread(cam.read_jpeg, 0.7)
                except codec_webcam.WebcamError:
                    break
                yield (b"--frame\r\n"
                       b"Content-Type: image/jpeg\r\n\r\n" + data + b"\r\n")
                await asyncio.sleep(0.066)  # ~15 fps
        finally:
            await asyncio.to_thread(cam.stop)

    return StreamingResponse(generate(), media_type="multipart/x-mixed-replace; boundary=frame")


@router.get("/api/webcam/snapshot")
async def webcam_snapshot():
    """Capture a single frame from the Mac's webcam and return as JPEG."""
    if codec_portable.WINDOWS:
        return _no_webcam()
    import codec_webcam

    try:
        # 1920x1080 and a settle time: the default 640x480 read soft once scaled up for
        # vision analysis, and the first frames after the camera opens are dark and unfocused.
        data = await asyncio.to_thread(codec_webcam.snapshot_jpeg)
    except codec_webcam.WebcamError as e:
        return JSONResponse({"error": str(e)}, status_code=500)
    b64 = base64.b64encode(data).decode()
    # Save
    photo_dir = os.path.expanduser("~/.codec/photos")
    os.makedirs(photo_dir, exist_ok=True)
    filename = f"webcam_{datetime.now().strftime('%Y%m%d_%H%M%S')}.jpg"
    filepath = os.path.join(photo_dir, filename)
    with open(filepath, "wb") as f:
        f.write(data)
    return {"image": b64, "saved": filepath, "filename": filename}


@router.get("/api/screenshot")
async def screenshot():
    """Take screenshot of Mac Studio and return image."""
    try:
        path = os.path.expanduser("~/.codec/pwa_screenshot.png")
        if codec_portable.WINDOWS:
            import codec_win
            if not await asyncio.to_thread(codec_win.screenshot, path):
                return JSONResponse({"error": "Screenshot failed"}, status_code=500)
        else:
            await asyncio.to_thread(subprocess.run, ["screencapture", "-x", path], timeout=5)
        if os.path.exists(path):
            return FileResponse(path, media_type="image/png")
        return JSONResponse({"error": "Screenshot failed"}, status_code=500)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@router.get("/api/clipboard")
async def get_clipboard():
    """Get Mac Studio clipboard content."""
    if codec_portable.WINDOWS:
        import codec_win
        return {"content": (await asyncio.to_thread(codec_win.clipboard_text))[:2000]}
    try:
        r = await asyncio.to_thread(subprocess.run, ["pbpaste"], capture_output=True, text=True, timeout=3)
        return {"content": r.stdout[:2000]}
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@router.post("/api/clipboard")
async def set_clipboard(request: Request):
    """Set Mac Studio clipboard content."""
    body = await request.json()
    text = body.get("text", "")
    if codec_portable.WINDOWS:
        import codec_win
        if await asyncio.to_thread(codec_win.set_clipboard_text, text):
            return {"status": "copied"}
        return JSONResponse({"error": "The text could not be copied. Try again."}, status_code=500)
    try:
        def _copy():  # one worker call: a cancel between the two lines would leave pbcopy half-fed
            p = subprocess.Popen(["pbcopy"], stdin=subprocess.PIPE)
            p.communicate(text.encode())
        await asyncio.to_thread(_copy)
        return {"status": "copied"}
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)
