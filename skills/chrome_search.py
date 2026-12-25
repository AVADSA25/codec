"""Chrome Search — search Google via AppleScript"""
import subprocess
import urllib.parse

import codec_portable

SKILL_NAME = "chrome_search"
SKILL_DESCRIPTION = "Search Google in Chrome for any query"
SKILL_MCP_EXPOSE = True
SKILL_TRIGGERS = [
    "search google", "google search", "look up", "google for",
    "find online", "search online"
    # B4 / SR-26: "search the web" + "web search" + "search for" removed —
    # these collided with `web_search` (which returns text results, not a
    # browser tab). Users saying "search the web" now route to web_search
    # by default; explicit Chrome-tab searches use "search google".
]

def run(task, app="", ctx=""):
    try:
        task_lower = task.lower()

        # Extract search query by stripping trigger phrases (longest first to avoid partial matches)
        query = task
        triggers_sorted = sorted([
            "search google for", "google search for", "search for", "look up",
            "google for", "search the web for", "web search for", "find online",
            "search online for", "search google", "google search", "search the web",
            "web search", "search online"
        ], key=len, reverse=True)

        for trigger in triggers_sorted:
            if trigger in task_lower:
                idx = task_lower.index(trigger) + len(trigger)
                query = task[idx:].strip()
                break

        if not query or len(query) < 2:
            return "What would you like me to search for?"

        encoded = urllib.parse.quote_plus(query)
        url = f"https://www.google.com/search?q={encoded}"
        import codec_browser_policy  # P-101: same check as every browser skill
        ok, refusal = codec_browser_policy.check_url(url, "chrome_search")
        if not ok:
            return refusal

        if codec_portable.WINDOWS:
            import codec_win
            if codec_win.open_in_own_browser(url) or codec_win.open_url(url):
                return f"Searching Google for: {query}"
            return "The browser could not be opened."

        script = f'''
tell application "Google Chrome"
    activate
    if (count of windows) = 0 then
        make new window
        set URL of active tab of front window to "{url}"
    else
        make new tab at end of tabs of front window with properties {{URL:"{url}"}}
    end if
end tell
'''
        r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=10)
        if r.returncode == 0:
            return f"Searching Google for: {query}"
        else:
            return f"Chrome error: {r.stderr.strip()}"
    except Exception as e:
        return f"Chrome search error: {e}"
