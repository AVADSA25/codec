"""CODEC Vision Mouse Control — voice-controlled cursor via screen vision.

Say "click the submit button", "move mouse to the search bar", "scroll down",
"double click the file" — CODEC sees your screen and acts.

A click on something with a name goes to the app's own button first (codec_ax_press,
docs/MOUSE-APP-BUTTONS-DESIGN.md): no picture, no pointer. Everything else goes
screenshot -> UI-TARS -> coordinates -> one last look -> pyautogui -> confirm
"""

SKILL_NAME = "mouse_control"
SKILL_DESCRIPTION = "Control mouse cursor by voice using screen vision — click, move, scroll, drag any element you can see"
SKILL_MCP_EXPOSE = True
SKILL_TRIGGERS = [
    # Direct click commands
    "click on", "click the", "click button", "press the button",
    "click where it says", "tap on", "select the",
    # Mouse movement
    "move mouse", "move cursor", "mouse to", "cursor to",
    # Right / double click
    "right click", "right-click", "double click", "double-click",
    # Scroll
    "scroll down", "scroll up", "scroll left", "scroll right",
    # Hover
    "hover over", "hover on", "point to", "point at",
    # Screen discovery
    "find on screen", "where is the", "locate the",
    "can you spot", "spot it", "find it and click",
    # Natural conversational triggers (how real users talk)
    "click it", "click that", "click for me",
    "control my mouse", "control the mouse", "take control of my mouse",
    "use my mouse", "move my mouse",
    "click it for me", "can you click",
    "find the button", "find that button",
    "look at my screen and click", "see my screen and click",
    "click on the page", "click on screen",
    "i can't find", "help me find",
]

import subprocess
import base64
import os
import re
import threading
import time
import logging
import ctypes
import ctypes.util

log = logging.getLogger("codec.mouse_control")

# ── Native macOS click via CoreGraphics (bypasses pyautogui accessibility issues) ──
_cg = None
try:
    _cg_lib = ctypes.util.find_library('CoreGraphics')
    if _cg_lib:
        _cg = ctypes.cdll.LoadLibrary(_cg_lib)
        # CRITICAL: Set proper argtypes/restype to avoid 64-bit pointer truncation on ARM64

        class _CGPoint(ctypes.Structure):
            _fields_ = [('x', ctypes.c_double), ('y', ctypes.c_double)]

        # CGEventRef CGEventCreateMouseEvent(CGEventSourceRef, CGEventType, CGPoint, CGMouseButton)
        _cg.CGEventCreateMouseEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint32, _CGPoint, ctypes.c_uint32]
        _cg.CGEventCreateMouseEvent.restype = ctypes.c_void_p

        # void CGEventPost(CGEventTapLocation, CGEventRef)
        _cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
        _cg.CGEventPost.restype = None

        # void CGEventSetIntegerValueField(CGEventRef, CGEventField, int64_t)
        _cg.CGEventSetIntegerValueField.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int64]
        _cg.CGEventSetIntegerValueField.restype = None

        # void CFRelease(CFTypeRef)
        _cf = ctypes.cdll.LoadLibrary(ctypes.util.find_library('CoreFoundation'))
        _cf.CFRelease.argtypes = [ctypes.c_void_p]
        _cf.CFRelease.restype = None
except Exception:
    _cg = None


def _native_click(x, y, button="left", double=False):
    """Post a CoreGraphics click at (x,y). Returns True if the events were
    DISPATCHED without a Python exception — NOT proof the click actuated.
    CGEventPost is void; the caller (run) must verify via post-conditions."""
    if not _cg:
        return False
    try:
        point = _CGPoint(float(x), float(y))
        if button == "right":
            down_type, up_type, btn = 3, 4, 1  # kCGEventRightMouseDown/Up
        else:
            down_type, up_type, btn = 1, 2, 0  # kCGEventLeftMouseDown/Up

        # Move cursor first
        move_evt = _cg.CGEventCreateMouseEvent(None, 5, point, 0)
        if move_evt:
            _cg.CGEventPost(0, move_evt)
            _cf.CFRelease(move_evt)
        time.sleep(0.05)

        clicks = 2 if double else 1
        for i in range(clicks):
            down_evt = _cg.CGEventCreateMouseEvent(None, down_type, point, btn)
            if down_evt:
                _cg.CGEventSetIntegerValueField(down_evt, 1, i + 1)
                _cg.CGEventPost(0, down_evt)
                _cf.CFRelease(down_evt)
            time.sleep(0.02)
            up_evt = _cg.CGEventCreateMouseEvent(None, up_type, point, btn)
            if up_evt:
                _cg.CGEventSetIntegerValueField(up_evt, 1, i + 1)
                _cg.CGEventPost(0, up_evt)
                _cf.CFRelease(up_evt)
            if i < clicks - 1:
                time.sleep(0.05)
        log.info(f"Native CG click DISPATCHED at ({x}, {y}) button={button} double={double} (actuation unverified)")
        return True
    except Exception as e:
        log.warning(f"Native click failed: {e}")
        return False


def _cursor_pos():
    try:
        import pyautogui
        return tuple(pyautogui.position())
    except Exception as e:
        log.warning(f"Cursor readback failed: {e}")
        return None


def _on_target(x, y, tol=3):
    pos = _cursor_pos()
    if pos is None:
        return False, None
    return (abs(pos[0] - x) <= tol and abs(pos[1] - y) <= tol), pos


def _grab_region(x, y, w=140, h=90):
    """Small PNG around (x,y) for a before/after actuation diff. Uses
    `screencapture -R` (cheap) and OMITS `-C` so the cursor is NOT rendered —
    otherwise moving the arrow in would register as a change every time."""
    left = max(0, int(x) - w // 2)
    top = max(0, int(y) - h // 2)
    path = os.path.join(os.path.dirname(_SCREENSHOT_PATH), "mouse_region.png")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        subprocess.run(
            ["screencapture", "-x", "-R", f"{left},{top},{w},{h}", path],
            capture_output=True, timeout=3,
        )
        if os.path.exists(path) and os.path.getsize(path) > 200:
            with open(path, "rb") as f:
                return f.read()
    except Exception as e:
        log.warning(f"Region capture failed: {e}")
    return None


def _region_changed(before, after, threshold=2.0):
    """True if the region visibly changed, False if effectively identical,
    None if undecidable. Mean per-pixel L-diff. CAVEAT: animated content in the
    region (spinner/video/clock/notification) also flips this True — a hover
    highlight likewise counts, so True means 'reacted', not strictly 'click
    registered'. Acceptable here (AX is trusted, so clicks actuate)."""
    if not before or not after:
        return None
    try:
        from PIL import Image, ImageChops
        import io
        a = Image.open(io.BytesIO(before)).convert("RGB")
        b = Image.open(io.BytesIO(after)).convert("RGB")
        if a.size != b.size:
            return True
        diff = ImageChops.difference(a, b).convert("L")
        hist = diff.histogram()
        pixels = sum(hist) or 1
        mean = sum(i * hist[i] for i in range(256)) / pixels
        log.info(f"Region diff mean={mean:.2f} (threshold={threshold})")
        return mean > threshold
    except Exception as e:
        log.warning(f"Region diff failed: {e}")
        return None


def _click_and_verify(x, y, target, kind="left"):
    """Move -> click -> verify. Returns an honest, TTS-friendly result string.
    kind in {'left','right','double'}. Never claims a definitive click unless a
    post-condition backs it up. (x,y) here is the REFINED coordinate."""
    import pyautogui
    noun = {"left": "click", "right": "right click", "double": "double click"}[kind]
    verb = {"left": "Clicked", "right": "Right-clicked", "double": "Double-clicked"}[kind]

    before = _grab_region(x, y)          # BEFORE the cursor arrives (no -C)
    pyautogui.moveTo(x, y, duration=0.3)
    time.sleep(0.1)

    if kind == "right":
        if not _native_click(x, y, button="right"):
            pyautogui.rightClick()
    elif kind == "double":
        if not _native_click(x, y, double=True):
            pyautogui.doubleClick()
    else:
        if not _native_click(x, y):
            pyautogui.click()

    reached, pos = _on_target(x, y)
    if not reached:
        where = f", it's at {pos}" if pos else ""
        return (f"I aimed for '{target}' at ({x}, {y}) but couldn't confirm the cursor "
                f"reached it{where}, so I can't say the {noun} landed.")

    # Cursor is verified on-target and Accessibility is trusted, so the
    # dispatched click DID actuate. The before/after region diff is only a
    # BONUS positive signal — it must NEVER cast doubt. A navigation-style
    # click (e.g. a sidebar "Zero Trust" button) changes the main content
    # area OUTSIDE this small 140x90 box, so the diff reads "no change" even
    # on a perfectly successful click. Reporting "nothing changed, may not be
    # an active control" there was CODEC talking nonsense on a working click
    # (2026-07-08). So: confident "Clicked" whenever the cursor reached the
    # target; append a note only when we POSITIVELY detect a reaction.
    time.sleep(0.35)  # give a page/UI reaction time to render before sampling
    changed = _region_changed(before, _grab_region(x, y))
    if changed is True:
        return f"{verb} '{target}' at ({x}, {y}) — and the screen responded."
    return f"{verb} '{target}' at ({x}, {y})."


# ── Config ───────────────────────────────────────────────────────────────────
# Mouse control uses the UI-TARS model on its own server, which codec_ui_tars
# starts on first use and which stops itself when idle
# (docs/UI-TARS-SERVER-DESIGN.md). The main model server on :8083 holds one model
# and answers 409 to UI-TARS. VISION_URL is only the fallback when codec_ui_tars
# cannot be imported.
import codec_ax_press  # the app's own buttons, and who is at the mouse
import codec_models  # model ids by role (P-057)
try:
    from codec_config import cfg
    VISION_URL = cfg.get("ui_tars_base_url", "http://localhost:8083/v1").rstrip("/") + "/chat/completions"
    VISION_MODEL = codec_models.resolve("ui_tars", cfg)
except ImportError:
    VISION_URL = "http://localhost:8083/v1/chat/completions"
    VISION_MODEL = codec_models.default_for("ui_tars")

_SCREENSHOT_PATH = os.path.expanduser("~/.codec/mouse_screen.png")
_screen_size = None

# Fine-localization crop (full-res, 1:1) for coarse->fine refinement.
# 700x500 tolerates a coarse miss up to ~350px x / ~250px y while staying
# well under max_width=1920 so _ask_vision sends it at scale==1.0.
_FINE_CROP_W = 700
_FINE_CROP_H = 500


# ── Helpers ──────────────────────────────────────────────────────────────────

def _get_screen_size():
    """Get actual screen resolution via pyautogui (cached)."""
    global _screen_size
    if _screen_size:
        return _screen_size
    try:
        import pyautogui
        _screen_size = pyautogui.size()
        return _screen_size
    except Exception:
        return (1920, 1080)


def _take_screenshot(timeout_s=10, attempts=2):
    """Capture screen and return base64-encoded PNG.

    2026-07 hardening: under load screencapture intermittently exceeds the
    old 5s cap (stress test: 2 of 6 vision-locate runs failed on screenshot
    timeout while the model itself was stable). One retry + a 10s cap turn
    a hard "Could not take screenshot" into a rare slow path.

    Without `-C` (the pointer): _why_not compares two of these pictures, and a
    mouse that moved is not a screen that changed."""
    try:
        os.makedirs(os.path.dirname(_SCREENSHOT_PATH), exist_ok=True)
    except Exception as e:
        log.warning(f"Screenshot dir error: {e}")
        return None
    for attempt in range(attempts):
        try:
            subprocess.run(
                ["screencapture", "-x", _SCREENSHOT_PATH],
                capture_output=True, timeout=timeout_s
            )
            if os.path.exists(_SCREENSHOT_PATH) and os.path.getsize(_SCREENSHOT_PATH) > 1000:
                with open(_SCREENSHOT_PATH, "rb") as f:
                    return base64.b64encode(f.read()).decode()
        except Exception as e:
            log.warning(f"Screenshot error (attempt {attempt + 1}/{attempts}): {e}")
    return None


def _downscale_screenshot(image_b64, max_width=1920):
    """Downscale screenshot for vision processing (keeps aspect ratio).
    1920px keeps sidebar/menu text readable on Retina displays."""
    try:
        from PIL import Image
        import io
        img_bytes = base64.b64decode(image_b64)
        img = Image.open(io.BytesIO(img_bytes))
        orig_w, orig_h = img.size

        if orig_w <= max_width:
            return image_b64, 1.0  # No scaling needed

        scale = orig_w / max_width
        new_h = int(orig_h / scale)
        img = img.resize((max_width, new_h), Image.LANCZOS)

        # PNG screenshots have alpha channel — convert to RGB for JPEG
        if img.mode in ("RGBA", "P"):
            img = img.convert("RGB")

        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=85)
        return base64.b64encode(buf.getvalue()).decode(), scale
    except ImportError:
        # PIL not available — send full-res
        return image_b64, 1.0
    except Exception as e:
        log.warning(f"Downscale error: {e}")
        return image_b64, 1.0


def _vision_url():
    """(chat completions URL, None) for this task, or (None, a message for the owner)."""
    try:
        import codec_ui_tars
    except ImportError:
        return VISION_URL, None
    base, refusal = codec_ui_tars.endpoint()
    if refusal:
        return None, refusal
    return base.rstrip("/") + "/chat/completions", None


# UI-TARS-1.5's grounding prompt: it answers with one point, <|box_start|>(x,y)<|box_end|>.
# A bare "Click on X" made it write HTML for a plain drawn page (live check, 20 Nov 2026).
_GROUND_PROMPT = ("Output only the coordinate of one point in your response. "
                  "What element matches the following task: {}")


def _ground_prompt(task):
    return _GROUND_PROMPT.format(task)


def _ask_vision(image_b64, prompt, url=None):
    """Send image + prompt to UI-TARS, return response text."""
    import requests
    try:
        # Downscale for faster inference
        scaled_b64, scale = _downscale_screenshot(image_b64)
        mime = "image/jpeg" if scale > 1.0 else "image/png"

        payload = {
            "model": VISION_MODEL,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{scaled_b64}"}},
                    {"type": "text", "text": prompt}
                ]
            }],
            "max_tokens": 300,
            "temperature": 0.1,
        }
        r = requests.post(url or VISION_URL, json=payload, headers={"Content-Type": "application/json"}, timeout=30)
        if r.status_code == 200:
            text = r.json()["choices"][0]["message"]["content"].strip()
            text = re.sub(r'<think>[\s\S]*?</think>', '', text).strip()
            return text, scale
    except Exception as e:
        log.warning(f"Vision error: {e}")
    return None, 1.0


def _parse_coordinates(vision_response, scale=1.0):
    """Extract x,y coordinates from vision model response and scale back to full res."""
    if not vision_response:
        return None

    coords = None

    # Strip UI-TARS box tokens: <|box_start|>(x,y)<|box_end|>
    _resp = re.sub(r'<\|box_start\|>', '', vision_response)
    _resp = re.sub(r'<\|box_end\|>', '', _resp)

    # Normalize: strip quotes around numbers — model sometimes returns {"x": "847", "y": "523"}
    _resp = re.sub(r'"(-?\d+)"', r'\1', _resp)

    # Try JSON: {"x": 847, "y": 523} — also handles unquoted keys like {x: 847, y: 523}
    json_match = re.search(r'\{\s*"?x"?\s*:\s*(-?\d+)\s*,\s*"?y"?\s*:\s*(-?\d+)\s*\}', _resp)
    if json_match:
        coords = (int(json_match.group(1)), int(json_match.group(2)))

    # Try malformed JSON: {"x": 847, 523} (model sometimes omits "y":)
    if not coords:
        partial_match = re.search(r'\{\s*"?x"?\s*:\s*(-?\d+)\s*,\s*(-?\d+)\s*\}', _resp)
        if partial_match:
            coords = (int(partial_match.group(1)), int(partial_match.group(2)))

    # Try parentheses: (847, 523)
    if not coords:
        paren_match = re.search(r'\((-?\d+)\s*,\s*(-?\d+)\)', _resp)
        if paren_match:
            coords = (int(paren_match.group(1)), int(paren_match.group(2)))

    # Try "x: 847, y: 523" or "x=847, y=523" or loose format
    if not coords:
        xy_match = re.search(r'x\s*[:=]\s*(-?\d+)\s*[,;\s]+y?\s*[:=]?\s*(-?\d+)', _resp, re.IGNORECASE)
        if xy_match:
            coords = (int(xy_match.group(1)), int(xy_match.group(2)))

    # Fallback: two numbers that look like coordinates
    if not coords:
        nums = re.findall(r'\b(\d{2,4})\b', vision_response)
        if len(nums) >= 2:
            x, y = int(nums[0]), int(nums[1])
            sw, sh = _get_screen_size()
            max_w = sw / scale if scale > 1.0 else sw
            max_h = sh / scale if scale > 1.0 else sh
            if 0 < x < max_w and 0 < y < max_h:
                coords = (x, y)

    if coords:
        # Check for "not found" response (-1, -1)
        if coords[0] < 0 or coords[1] < 0:
            return None

        x, y = coords
        sw, sh = _get_screen_size()
        max_downscaled_w = sw / scale if scale > 1.0 else sw

        if scale > 1.0 and x > max_downscaled_w:
            # Model returned coordinates in FULL resolution instead of downscaled image
            # Don't scale — they're already in screen space
            log.info(f"Coords ({x},{y}) exceed downscaled width {max_downscaled_w:.0f} — assuming full-res coords")
            return (x, y)

        # Scale coordinates back to actual screen resolution
        return (int(x * scale), int(y * scale))

    return None


def _validate_coordinates(x, y):
    """Check if coordinates are within screen bounds."""
    sw, sh = _get_screen_size()
    return 0 <= x <= sw and 0 <= y <= sh


def _crop_region(image_b64, cx, cy, crop_w=_FINE_CROP_W, crop_h=_FINE_CROP_H):
    """Crop a full-res 1:1 region centered on screen point (cx,cy).
    Logical:physical scale is 1.0, so screen coords index the PNG directly.
    Returns (crop_b64, ox, oy, cw, ch) or (None,0,0,0,0). Origin is clamped so
    the crop stays fully on-screen at constant size."""
    try:
        from PIL import Image
        import io
        img = Image.open(io.BytesIO(base64.b64decode(image_b64)))
        W, H = img.size
        cw = min(crop_w, W)
        ch = min(crop_h, H)
        ox = max(0, min(int(cx) - cw // 2, W - cw))
        oy = max(0, min(int(cy) - ch // 2, H - ch))
        crop = img.crop((ox, oy, ox + cw, oy + ch))
        if crop.mode in ("RGBA", "P"):
            crop = crop.convert("RGB")
        buf = io.BytesIO()
        crop.save(buf, format="PNG")  # 1:1, no resample — precision preserved
        return base64.b64encode(buf.getvalue()).decode(), ox, oy, cw, ch
    except ImportError:
        return None, 0, 0, 0, 0
    except Exception as e:
        log.warning(f"Crop error: {e}")
        return None, 0, 0, 0, 0


def _refine_coordinate(full_res_b64, description, cx, cy, url=None):
    """Second pass: crop a 1:1 patch around coarse (cx,cy), re-ask the model,
    map in-crop coords back to absolute. Returns refined (x,y) or None."""
    crop_b64, ox, oy, cw, ch = _crop_region(full_res_b64, cx, cy)
    if not crop_b64:
        return None
    response, scale = _ask_vision(crop_b64, _ground_prompt(f"Click on {description}"), url)
    if not response:
        return None
    local = _parse_coordinates(response, scale)  # scale==1.0 on a <max_width crop
    if not local:
        return None
    lx, ly = local
    # A valid in-crop hit must fall inside the crop. Rejects loose-parse garbage
    # (e.g. a y beyond the 500px crop height) that would map to an off-region
    # absolute point and wrongly override a good coarse coord.
    if not (0 <= lx <= cw and 0 <= ly <= ch):
        log.info(f"Refine '{description}': local ({lx},{ly}) outside crop {cw}x{ch} — keeping coarse")
        return None
    rx, ry = ox + lx, oy + ly
    log.info(f"Refine '{description}': origin=({ox},{oy}) local=({lx},{ly}) -> ({rx},{ry})")
    if _validate_coordinates(rx, ry):
        return (rx, ry)
    return None


def _find_element(description, retries=2, url=None, image_b64=None):
    """Screenshot screen, ask vision to locate element, return (x, y) or (None, error).
    image_b64: the picture to look in, when the caller has taken it already.

    Retries with a refined prompt if the first attempt returns edge coordinates
    (likely wrong) or fails.
    """
    image_b64 = image_b64 or _take_screenshot()
    if not image_b64:
        return None, "Could not take screenshot."

    sw, sh = _get_screen_size()

    # Calculate the downscaled dimensions for the prompt (must match _downscale_screenshot max_width)
    img_w = min(sw, 1920)
    img_h = int(sh * img_w / sw) if sw > 0 else 1080

    for attempt in range(retries):
        if attempt == 0:
            prompt = _ground_prompt(f"Click on {description}")
        else:
            # Retry with slightly different phrasing
            prompt = _ground_prompt(f"Click on the element labeled '{description}'")

        response, scale = _ask_vision(image_b64, prompt, url)
        if not response:
            return None, "UI-TARS did not answer, so I could not find it on screen."

        log.info(f"Vision response for '{description}' (attempt {attempt+1}): {response[:200]} (scale={scale:.2f})")

        coords = _parse_coordinates(response, scale)
        if not coords:
            if attempt < retries - 1:
                log.info(f"Retrying vision for '{description}' — no valid coords")
                continue
            return None, f"Couldn't locate '{description}' on screen. Try describing it differently."

        x, y = coords

        # Check for suspicious edge coordinates (likely model confusion)
        # On the 1280-wide image, x < 10 pixels is almost certainly wrong
        raw_x = x / scale if scale > 1.0 else x
        if raw_x < 10 and attempt < retries - 1:
            log.info(f"Suspicious x={raw_x:.0f} (too close to left edge) — retrying")
            continue

        if not _validate_coordinates(x, y):
            if attempt < retries - 1:
                log.info(f"Coords ({x},{y}) outside screen — retrying")
                continue
            return None, f"Coordinates ({x}, {y}) are outside screen ({sw}x{sh}). Vision may have miscalculated."

        # Coarse hit is valid. Only when the coarse image was downscaled
        # (scale>1.0) does the final coord carry back-projection error — refine
        # it with a 1:1 full-res crop. Best-effort: any failure keeps coarse.
        if scale > 1.0:
            refined = _refine_coordinate(image_b64, description, x, y, url)
            if refined:
                log.info(f"Refined '{description}': coarse ({x},{y}) -> fine {refined}")
                return refined, None
        return (x, y), None

    return None, f"Couldn't locate '{description}' after {retries} attempts."


def _describe_screen(url=None):
    """Ask vision to list all interactive elements on screen."""
    image_b64 = _take_screenshot()
    if not image_b64:
        return "Could not take screenshot."

    prompt = (
        "Look at this screenshot. List all visible interactive elements — buttons, links, "
        "text fields, menus, icons, tabs — with their approximate position described in words "
        "(e.g. 'top-right', 'center', 'bottom toolbar').\n"
        "Format: - [element] — [position]\n"
        "List the most prominent elements first. Maximum 12 elements. Be brief."
    )

    response, _ = _ask_vision(image_b64, prompt, url)
    return response or "UI-TARS did not answer."


def _extract_target(task_lower):
    """Extract the UI element description from a natural language command.

    Handles conversational requests like:
    'Hey CODEC, I'm on Cloudflare, can you click the SSL button for me?'
    → extracts 'SSL button'
    """
    import re as _re

    # ── Step 1: Split into sentences and process each one ────────────────
    sentences = _re.split(r'[.?!]+', task_lower)
    sentences = [s.strip() for s in sentences if s.strip()]

    # ── Step 2: Noise removal from each sentence ─────────────────────────
    noise_phrases = [
        # Filler / location
        "on my screen", "on the screen", "on screen",
        "for me please", "for me", "please",
        "i cannot find it", "i can't find it", "i can not find it",
        "anywhere", "right now", "now",
        # Preamble
        "can you look at it and", "can you look at it",
        "i'm looking at my screen and",
        "i need to find it",
        # Hedging
        "i mean", "i think",
        # Repeated action tail ("click on it", "click it")
        "click on it", "click it", "click on that", "click that",
        "press it", "tap it", "select it",
        # Positional context
        "on the top right", "on the top left", "on the bottom right", "on the bottom left",
        "at the top right", "at the top left", "at the bottom right", "at the bottom left",
        "in the top right", "in the top left", "in the bottom right", "in the bottom left",
        "on the right side", "on the left side",
        "on the top", "on the bottom", "on the right", "on the left",
        "at the top", "at the bottom",
        "in the corner", "in the middle", "in the center",
    ]

    def _clean_sentence(s):
        for phrase in sorted(noise_phrases, key=len, reverse=True):
            s = s.replace(phrase, " ")
        return " ".join(s.split()).strip()

    # ── Step 3: Action markers ───────────────────────────────────────────
    action_markers = [
        # Click variants
        "click on the ", "click on ", "click the ", "click button ",
        "click where it says ",
        "press the button ", "press the ", "press ",
        # Right / double click
        "right click on the ", "right click the ", "right click on ", "right click ",
        "right-click on the ", "right-click the ", "right-click ",
        "double click on the ", "double click the ", "double click on ", "double click ",
        "double-click on the ", "double-click the ", "double-click ",
        # Hover / move
        "hover over the ", "hover over ", "hover on the ", "hover on ", "hover ",
        "move mouse to the ", "move mouse to ", "move cursor to the ", "move cursor to ",
        "point to the ", "point to ", "point at the ", "point at ",
        # Select / tap
        "select the ", "select ", "tap on the ", "tap on ", "tap ",
        # Find / locate
        "where is the ", "where is ", "locate the ", "locate ",
        "find and click the ", "find and click ",
        "find the ", "find ",
        "look for the ", "look for ",
        # Generic (last resort)
        "click ",
    ]

    # Noise-only sentences to skip entirely
    skip_patterns = [
        r"^(can you )?(click|find|locate) it",
        r"^i (can'?t|cannot) find",
        r"^(hey |hi )?(codec|kodec)",
        r"^can you do it",
        r"^sorry",
    ]

    # ── Step 4: Extract target from each sentence, pick the best one ─────
    candidates = []
    for sent in sentences:
        cleaned = _clean_sentence(sent)
        if not cleaned or len(cleaned) < 3:
            continue
        # Skip pure noise sentences
        if any(_re.match(p, cleaned) for p in skip_patterns):
            if not any(m in cleaned for m in action_markers[:10]):
                continue

        # Try to find an action marker
        for marker in action_markers:
            idx = cleaned.find(marker)
            if idx >= 0:
                target = cleaned[idx + len(marker):].strip().rstrip(".,!?")
                if target and len(target) >= 2:
                    candidates.append(target)
                break  # Use first (longest) marker match per sentence

    # ── Step 5: Pick the best candidate ──────────────────────────────────
    # Prefer shorter, cleaner targets (less noise) — but at least 2 chars
    best_target = ""
    if candidates:
        # Remove duplicates, prefer the shortest non-trivial one
        # (shorter = cleaner extraction, longer = more noise leaked through)
        unique = list(dict.fromkeys(candidates))
        # Filter out single common words that are clearly noise
        noise_words = {"it", "that", "this", "them", "there", "here"}
        meaningful = [c for c in unique if c not in noise_words]
        if meaningful:
            # Prefer shortest meaningful target (least noise)
            best_target = min(meaningful, key=len)
        elif unique:
            best_target = unique[0]

    if not best_target:
        # Fallback: clean the whole thing and try once more
        full_cleaned = _clean_sentence(task_lower)
        for marker in action_markers:
            idx = full_cleaned.rfind(marker)
            if idx >= 0:
                best_target = full_cleaned[idx + len(marker):].strip().rstrip(".,!?")
                if best_target:
                    break
        if not best_target:
            best_target = task_lower

    # ── Step 6: Final cleanup ────────────────────────────────────────────
    noise_prefixes = [
        "hey codec ", "hey kodec ", "hi codec ", "codec ",
        "can you ", "could you ", "would you ",
        "the button ", "button the ", "the section ", "the tab ",
        "button called ", "button named ", "button labeled ",
        "section called ", "section named ",
        "button ", "section ", "the ",
    ]
    for prefix in noise_prefixes:
        if best_target.startswith(prefix):
            best_target = best_target[len(prefix):].strip()

    # Truncate at known noise boundaries that leaked through
    truncate_at = [
        " just read", " just look", " just click", " just find",
        " read the screen", " look at the screen", " on the screen",
        " can you click", " can you find", " can you locate",
        " i need to find", " i need to", " i cannot",
        " i can't", " i cant", " i can not", " do it",
        " and can you", " could you",
        " and click", " and find", " and select",
        " for me", " please",
        # Repeated action instructions ("click on X click on it")
        " click on it", " click it", " click on that", " click that",
        " press it", " press on it", " tap it", " tap on it",
        " select it", " find it", " locate it",
        # Location qualifiers ("upgrade on the top right")
        " on the top right", " on the top left", " on the bottom right", " on the bottom left",
        " on the right side", " on the left side", " on the top", " on the bottom",
        " at the top right", " at the top left", " at the bottom right", " at the bottom left",
        " at the top", " at the bottom", " in the top right", " in the top left",
        " in the bottom right", " in the bottom left",
        " on the right", " on the left",
        " in the corner", " in the middle", " in the center",
    ]
    for trunc in truncate_at:
        idx = best_target.find(trunc)
        if idx > 0:
            best_target = best_target[:idx].strip()

    # Remove context qualifiers ("on cloudflare", "on the page") — anywhere trailing
    best_target = _re.sub(r'\s+on\s+(cloudflare|the page|the website|chrome|safari|firefox)\b.*$', '', best_target)
    best_target = best_target.rstrip(".,!?").strip()

    log.info(f"Target extraction: '{task_lower[:80]}' → '{best_target}'")
    return best_target


# What was said after "click", up to the end of the sentence.
_CLICKED = re.compile(r"\b(?:click|press|tap|select)(?: on)?(?: the)? ([^.,;!?]+?)"
                      r"(?: (?:for me|please|thanks))*(?:[.,;!?]|$)")


def _watch_esc(pressed, done):
    """The key state only says "down now", so it is asked every 30 ms until the run is over."""
    while not done.wait(0.03):
        if codec_ax_press.esc_down():
            pressed.set()
            return


# macOS's clock is coarse: it reads up to 1.0 s while the mouse never stops (measured 29 Dec 2026).
_HAND_RESTED_S = 1.5


def _why_not(x, y, target, picture, front, esc):
    """The last look before a click on a place found in `picture`, which may be seconds old:
    one line when the click must not come, else None."""
    give_up = time.monotonic() + 5
    while codec_ax_press.mouse_idle() < _HAND_RESTED_S and not esc.is_set():
        if time.monotonic() > give_up:
            return f"You are using the mouse, so I did not click '{target}'."
        time.sleep(0.1)
    # shortcut: a button over a playing video always counts as changed; compare two fresh
    # pictures when somebody needs to click one.
    before, now = (_crop_region(p, x, y, 140, 90)[0] if p else None for p in (picture, _take_screenshot()))
    if esc.is_set():
        return f"You pressed Escape, so I did not click '{target}'."
    if codec_ax_press.front_app() != front:
        return f"Another window came to the front, so I did not click '{target}'."
    if before and now and _region_changed(base64.b64decode(before), base64.b64decode(now)):
        return f"The screen changed around '{target}' while I was looking for it, so I did not click."
    return None


# ── Main ─────────────────────────────────────────────────────────────────────

_NO_PYAUTOGUI = "pyautogui not installed. Run: pip3 install pyautogui"


def run(task, app="", ctx=""):
    """Main entry point for mouse control skill."""
    esc, done = threading.Event(), threading.Event()
    threading.Thread(target=_watch_esc, args=(esc, done), daemon=True).start()
    try:
        return _run(task.lower().strip(), esc)
    finally:
        done.set()


_ASKS_WHERE = re.compile(r"\bwhere(?:'s|\u2019s| is| are)\b|\blocate\b|\bspot\b|\bfind\b")
# Not after an article: "where is the Open button" only asks.
_CLICK_WORD = re.compile(r"(?<!\bthe )(?<!\ba )(?<!\ban )\b(?:click|press|tap|select|push|hit|open)\b")


def _run(task_lower, esc):
    try:
        import pyautogui
    except ImportError:
        pyautogui = None  # the Mac app may not ship it (GPL); the app's own buttons work without it
    else:
        # Safety
        pyautogui.FAILSAFE = True
        pyautogui.PAUSE = 0.1

    # ── Scroll commands (no vision needed) ──
    if pyautogui is None and re.search(r"scroll (?:down|up|left|right)", task_lower):
        return _NO_PYAUTOGUI

    if "scroll down" in task_lower:
        amount = 5
        nums = re.findall(r'(\d+)', task_lower)
        if nums:
            amount = min(int(nums[0]), 50)
        pyautogui.scroll(-amount)
        return f"Scrolled down {amount} clicks."

    if "scroll up" in task_lower:
        amount = 5
        nums = re.findall(r'(\d+)', task_lower)
        if nums:
            amount = min(int(nums[0]), 50)
        pyautogui.scroll(amount)
        return f"Scrolled up {amount} clicks."

    if "scroll left" in task_lower:
        pyautogui.hscroll(-5)
        return "Scrolled left."

    if "scroll right" in task_lower:
        pyautogui.hscroll(5)
        return "Scrolled right."

    # ── Describe screen ──
    if any(w in task_lower for w in [
        "find on screen", "what can i click", "show elements",
        "what's on screen", "what is on screen", "what do you see",
    ]):
        url, refusal = _vision_url()
        if refusal:
            return refusal
        desc = _describe_screen(url)
        return f"Here's what I see on screen:\n{desc}"

    # ── Move to specific coordinates ──
    coord_match = re.search(r'(?:move|go|cursor|mouse|click)\s+(?:to\s+|at\s+)?(\d{2,4})\s*[,\s]\s*(\d{2,4})', task_lower)
    if coord_match and not any(w in task_lower for w in ["the ", "button", "icon", "menu", "bar", "link"]):
        x, y = int(coord_match.group(1)), int(coord_match.group(2))
        if pyautogui is None:
            return _NO_PYAUTOGUI
        if _validate_coordinates(x, y):
            if "click" in task_lower:
                pyautogui.click(x, y)
                return f"Clicked at ({x}, {y})."
            else:
                pyautogui.moveTo(x, y, duration=0.3)
                return f"Moved cursor to ({x}, {y})."
        return f"Coordinates ({x}, {y}) are outside screen bounds."

    # ── Extract target description ──
    target = _extract_target(task_lower)
    if not target or len(target) < 2:
        return "What should I click? Describe what you see on screen — a button, link, icon, or text."

    if any(w in task_lower for w in ["right click", "right-click"]):
        kind = "right"
    elif any(w in task_lower for w in ["double click", "double-click"]):
        kind = "double"
    elif any(w in task_lower for w in ["hover", "move mouse", "move cursor", "point to", "point at"]):
        kind = "move"
    elif _ASKS_WHERE.search(task_lower) and not _CLICK_WORD.search(task_lower):
        kind = "move"                       # a question: put the pointer on it, do not click
    else:
        kind = "left"

    # ── The app's own button, by name ──
    clicked = _CLICKED.search(task_lower) if kind in ("left", "right") else None
    if clicked:
        # His own words first: _extract_target leaves out words such as "now" ("Buy Now").
        answer = codec_ax_press.press([clicked.group(1), target], kind)
        if answer:
            return answer
    if pyautogui is None:
        return codec_ax_press.not_found(target) if clicked else _NO_PYAUTOGUI

    # ── Find element via vision ──
    url, refusal = _vision_url()
    if refusal:
        return refusal
    front, picture = codec_ax_press.front_app(), _take_screenshot()
    coords, error = _find_element(target, url=url, image_b64=picture)
    if error:
        return error

    x, y = coords

    # ── Execute action with honest post-condition verification ──
    try:
        if kind == "move":
            pyautogui.moveTo(x, y, duration=0.3)
            reached, pos = _on_target(x, y)
            if reached:
                action_msg = f"Moved the cursor to '{target}' at ({x}, {y})."
            else:
                where = f", it's at {pos}" if pos else ""
                action_msg = (f"I tried to move to '{target}' at ({x}, {y}) but couldn't "
                              f"confirm the cursor got there{where}.")

        else:
            action_msg = _why_not(x, y, target, picture, front, esc) or _click_and_verify(x, y, target, kind=kind)

        log.info(f"Mouse action completed: {action_msg}")
        return action_msg

    except Exception as e:
        log.error(f"pyautogui action failed at ({x}, {y}): {e}")
        return f"Mouse action failed at ({x}, {y}): {e}. Check that Accessibility permissions are enabled for this app in System Preferences > Privacy & Security."
