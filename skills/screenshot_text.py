"""Take a screenshot and extract text via vision model"""
SKILL_NAME = "screenshot_text"
SKILL_TRIGGERS = ["read my screen", "read screen", "ocr", "text on screen", "what does it say", "screen text", "whats on my screen", "what is on my screen"]
SKILL_DESCRIPTION = "Screenshot the screen and extract text using vision"
SKILL_MCP_EXPOSE = True

import os
import subprocess
import tempfile
import base64
import requests

import codec_models
import codec_portable
import codec_service_watchdog

_QUESTION = "Describe everything visible on this screen. What apps are open? What text is visible? Be concise but complete."


def _read_on_windows():
    import codec_vision
    import codec_win
    with tempfile.TemporaryDirectory() as folder:
        picture = os.path.join(folder, "screen.png")
        if not codec_win.screenshot(picture):
            return "The screen could not be read. It cannot be read while the PC is locked."
        with open(picture, "rb") as f:
            seen = codec_vision.describe_sync(base64.b64encode(f.read()).decode(), _QUESTION, max_tokens=4000)
    return seen or "The connected model cannot look at pictures. Choose one that can in Settings, under Vision."


def run(task, app="", ctx=""):
    if codec_portable.WINDOWS:
        return _read_on_windows()
    down = codec_service_watchdog.ensure_up("llm")
    if down:
        return down
    try:
        tmp = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
        subprocess.run(["screencapture", "-x", tmp.name], timeout=5)
        with open(tmp.name, "rb") as f:
            b64 = base64.b64encode(f.read()).decode()
        r = requests.post("http://localhost:8083/v1/chat/completions", json={
            # The model the server holds: it refuses any other name.
            "model": codec_models.vision_model(codec_models._load_config(), "http://localhost:8083/v1",
                                               codec_models.default_for("vision")),
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                {"type": "text", "text": _QUESTION}
            ]}],
            "max_tokens": 4000
        }, timeout=30)
        return r.json()["choices"][0]["message"]["content"]
    except Exception as e:
        return f"Screen read failed: {e}"
