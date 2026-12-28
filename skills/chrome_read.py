"""Chrome Read — extract and read current page content via AppleScript"""
import subprocess

import codec_portable

SKILL_NAME = "chrome_read"
SKILL_DESCRIPTION = "Read and extract text content from the current Chrome tab"
SKILL_MCP_EXPOSE = True
SKILL_TRIGGERS = [
    "read this page", "read page", "what's on this page", "whats on this page",
    "read the page", "page content", "extract page", "read website",
    "read this site", "summarize page", "summarize this page", "what does this page say"
]

# One line, to avoid AppleScript escaping issues
_PAGE_TEXT = "(function(){var b=document.body;if(!b)return 'No content found';var c=b.cloneNode(true);var r=c.querySelectorAll('script,style,nav,footer,header,.nav,.footer,.header,.sidebar,.menu,.ad,.ads,.advertisement');for(var i=0;i<r.length;i++)r[i].remove();var t=c.innerText||c.textContent||'';return t.substring(0,8000);})()"


def _read_on_windows():
    import codec_cdp

    async def read():
        page = codec_cdp.ChromeCDP()
        await page.connect()
        try:
            return await page.get_title(), await page.get_url(), await page.evaluate(_PAGE_TEXT)
        finally:
            await page.close()

    if not codec_cdp.is_cdp_available():
        return codec_cdp.NOTHING_OPEN
    got = codec_cdp.run_cdp(read())
    if isinstance(got, str):
        return f"Could not extract page content. Error: {got}"
    title, url, text = got
    return f"**{title}**\n{url}\n\n" + ((text or "").strip()[:5000] or "The page has no text.")


def run(task, app="", ctx=""):
    try:
        if codec_portable.WINDOWS:
            return _read_on_windows()

        # Get page title and URL
        info_script = '''
tell application "Google Chrome"
    set pageTitle to title of active tab of front window
    set pageURL to URL of active tab of front window
    return pageTitle & "|SPLIT|" & pageURL
end tell
'''
        info = subprocess.run(["osascript", "-e", info_script], capture_output=True, text=True, timeout=5)
        title, url = "", ""
        if info.returncode == 0 and "|SPLIT|" in info.stdout:
            parts = info.stdout.strip().split("|SPLIT|")
            title = parts[0]
            url = parts[1] if len(parts) > 1 else ""

        # Extract page text via JavaScript
        js_script = f'''tell application "Google Chrome"
    set pageText to execute active tab of front window javascript "{_PAGE_TEXT}"
    return pageText
end tell'''
        r = subprocess.run(["osascript", "-e", js_script], capture_output=True, text=True, timeout=15)

        if r.returncode == 0 and r.stdout.strip():
            content = r.stdout.strip()[:5000]
            header = f"\U0001f4c4 **{title}**\n{url}\n\n"
            return header + content
        else:
            return f"Could not extract page content. Error: {r.stderr.strip() if r.stderr else 'empty page'}"
    except Exception as e:
        return f"Chrome read error: {e}"
