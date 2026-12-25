"""Chrome Open — open URLs and new tabs via AppleScript"""
import subprocess

import codec_portable

SKILL_NAME = "chrome_open"
SKILL_DESCRIPTION = "Open URLs and websites in Google Chrome"
SKILL_MCP_EXPOSE = True
SKILL_TRIGGERS = [
    "open chrome", "open url", "open website", "open page", "go to", "browse to",
    "navigate to", "open tab", "new tab", "open youtube",
    "open gmail", "open github"
    # B4 / SR-26: "open google" removed — was hijacking "open google docs"
    # away from the google_docs skill (chrome_open intercepted on the
    # shorter substring before google_docs's specific trigger could win).
]

# Common shortcuts
SHORTCUTS = {
    "gmail": "https://mail.google.com",
    "calendar": "https://calendar.google.com",
    "drive": "https://drive.google.com",
    "youtube": "https://youtube.com",
    "github": "https://github.com",
    "reddit": "https://reddit.com",
    "twitter": "https://twitter.com",
    "x": "https://x.com",
    "google": "https://google.com",
    "docs": "https://docs.google.com",
    "sheets": "https://sheets.google.com",
    "slack": "https://app.slack.com",
    "notion": "https://notion.so",
    "linkedin": "https://linkedin.com",
    "news": "https://news.google.com",
    "maps": "https://maps.google.com",
}

def _open_on_windows(url):
    """Open a web address in CODEC's browser window, else in the user's browser. Where it opened, "" when it did not."""
    import codec_win
    if codec_win.open_in_own_browser(url):
        return "CODEC's browser window"
    return "your browser" if codec_win.open_url(url) else ""


def run(task, app="", ctx=""):
    try:
        task_lower = task.lower()

        # Extract URL or site name
        url = ""

        # Check for direct URLs
        for word in task.split():
            if word.startswith("http://") or word.startswith("https://"):
                url = word
                break
            if "." in word and len(word) > 4 and " " not in word:
                url = "https://" + word
                break

        # Check shortcuts
        if not url:
            for name, shortcut_url in SHORTCUTS.items():
                if name in task_lower:
                    url = shortcut_url
                    break

        # No URL/shortcut resolved. Only open a blank tab when the user
        # explicitly asked for one — a trigger substring inside a longer
        # sentence ("...you go to paradise or hell...") is not a request to
        # open Chrome. Returning None lets dispatch fall through to the LLM
        # (run_skill treats None as "can't handle").
        if not url:
            explicit = ("new tab", "open tab", "open chrome", "open a tab")
            if not any(t in task_lower for t in explicit):
                return None
            if codec_portable.WINDOWS:
                where = _open_on_windows("https://www.google.com")
                return f"Opened a new tab in {where}." if where else "The browser could not be opened."
            script = 'tell application "Google Chrome" to activate'
            subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=5)
            script2 = 'tell application "Google Chrome" to make new tab at end of tabs of front window'
            subprocess.run(["osascript", "-e", script2], capture_output=True, text=True, timeout=5)
            return "Opened a new Chrome tab."

        # Sanitize URL — strip characters that could escape AppleScript strings
        safe_url = url.replace('"', '').replace('\\', '').replace("'", '')
        if not safe_url.startswith(('http://', 'https://', 'file://')):
            safe_url = 'https://' + safe_url

        # P-101: http(s) only, public addresses unless browser_policy allows.
        import codec_browser_policy
        ok, refusal = codec_browser_policy.check_url(safe_url, "chrome_open")
        if not ok:
            return refusal

        if codec_portable.WINDOWS:
            where = _open_on_windows(safe_url)
            return f"Opened {safe_url} in {where}." if where else "The browser could not be opened."

        # Use `open -a` for safety — no AppleScript string interpolation
        r = subprocess.run(
            ["open", "-a", "Google Chrome", safe_url],
            capture_output=True, text=True, timeout=10
        )
        if r.returncode == 0:
            return f"Opened {safe_url} in Chrome."
        else:
            return f"Chrome error: {r.stderr.strip()}"
    except Exception as e:
        return f"Chrome open error: {e}"
