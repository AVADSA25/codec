"""Pre-built browser automation routines via CDP"""
import sys
import os

import codec_portable
sys.path.insert(0, os.path.expanduser("~/codec-repo"))

SKILL_NAME = "chrome_automate"
SKILL_TRIGGERS = ["morning tabs", "open work tabs", "research mode", "close everything",
                  "open my tabs", "browser routine", "work mode", "focus mode tabs"]
SKILL_DESCRIPTION = "Run pre-built browser automation routines: morning tabs, work mode, research mode"
SKILL_MCP_EXPOSE = True

WORK_TABS = [
    "https://mail.google.com",
    "https://calendar.google.com",
    "https://drive.google.com",
    "https://slack.com",
]

RESEARCH_TABS = [
    "https://scholar.google.com",
    "https://www.semanticscholar.org",
    "https://news.ycombinator.com",
]

def run(task: str, context: str = "") -> str:
    import subprocess

    task_lower = task.lower()

    if "morning" in task_lower or "work tab" in task_lower or "work mode" in task_lower:
        urls = WORK_TABS
        label = "morning work"
    elif "research" in task_lower:
        urls = RESEARCH_TABS
        label = "research"
    elif "close" in task_lower or "focus" in task_lower:
        if codec_portable.WINDOWS:
            import codec_cdp
            try:
                for tab in codec_cdp.pages():
                    codec_cdp.close_page(tab)
            except ConnectionError as e:
                return str(e)
            except Exception as e:
                return f"Could not close the tabs: {e}"
            return "Closed all tabs in CODEC's browser window"
        # Close all tabs via AppleScript
        try:  # P-087: an unanswered macOS prompt must not hold the caller
            subprocess.run(["osascript", "-e", 'tell application "Google Chrome" to close every tab of every window'],
                          capture_output=True, timeout=10)
        except subprocess.TimeoutExpired:
            return ("Could not close the tabs: macOS did not answer within 10 seconds. "
                    "If a permission prompt is open, answer it and try again.")
        return "Closed all Chrome tabs"
    else:
        return "Try: 'morning tabs', 'work mode', 'research mode', or 'close everything'"

    # Open tabs via AppleScript (doesn't require CDP)
    import codec_applescript
    import codec_browser_policy  # P-101
    if codec_portable.WINDOWS:
        import codec_win
        for url in urls:
            ok, refusal = codec_browser_policy.check_url(url, "chrome_automate")
            if not ok:
                return refusal
        if not codec_win.open_in_own_browser(*urls):
            return "The browser could not be opened."
        return f"Opened {len(urls)} {label} tabs: {', '.join(u.split('/')[2] for u in urls)}"
    for n, url in enumerate(urls):
        ok, refusal = codec_browser_policy.check_url(url, "chrome_automate")
        if not ok:
            return refusal
        try:  # P-087: an unanswered macOS prompt must not hold the caller
            subprocess.run(
                ["osascript", "-e", f'tell application "Google Chrome" to open location "{codec_applescript.escape(url)}"'],
                capture_output=True, timeout=10
            )
        except subprocess.TimeoutExpired:
            return (f"Stopped after {n} of {len(urls)} tabs: macOS did not answer within 10 seconds. "
                    "If a permission prompt is open, answer it and try again.")

    return f"Opened {len(urls)} {label} tabs: {', '.join(u.split('/')[2] for u in urls)}"
