"""Scroll web pages via CDP"""
import sys
import os

import codec_portable
sys.path.insert(0, os.path.expanduser("~/codec-repo"))

SKILL_NAME = "chrome_scroll"
SKILL_TRIGGERS = ["scroll down", "scroll up", "scroll to bottom", "scroll to top",
                  "page down", "page up", "go to bottom of page", "go to top of page"]
SKILL_DESCRIPTION = "Scroll web pages up, down, or to specific positions via CDP"
SKILL_MCP_EXPOSE = True

def run(task: str, context: str = "") -> str:
    from codec_cdp import NOTHING_OPEN, is_cdp_available, run_cdp, ChromeCDP

    if not is_cdp_available():
        if codec_portable.WINDOWS:
            return NOTHING_OPEN
        # Fallback: AppleScript scroll
        import subprocess
        direction = "down" if "down" in task.lower() or "bottom" in task.lower() else "up"
        try:  # P-087: an unanswered macOS prompt must not hold the caller
            subprocess.run(["osascript", "-e", 'tell application "Google Chrome" to activate'],
                          capture_output=True, timeout=10)
            subprocess.run(["osascript", "-e", f'tell application "System Events" to key code {121 if direction == "down" else 116}'],
                          capture_output=True, timeout=10)
        except subprocess.TimeoutExpired:
            return ("Could not scroll: macOS did not answer within 10 seconds. "
                    "If a permission prompt is open, answer it and try again.")
        return f"Scrolled {direction} (AppleScript fallback)"

    task_lower = task.lower()

    async def _scroll():
        cdp = ChromeCDP()
        await cdp.connect()
        try:
            if "bottom" in task_lower or "end" in task_lower:
                await cdp.scroll("bottom")
                return "Scrolled to bottom of page"
            elif "top" in task_lower or "start" in task_lower:
                await cdp.scroll("top")
                return "Scrolled to top of page"
            elif "up" in task_lower:
                await cdp.scroll("up", 500)
                return "Scrolled up"
            else:
                await cdp.scroll("down", 500)
                return "Scrolled down"
        finally:
            await cdp.close()

    return run_cdp(_scroll())
