"""Pretty-print and validate JSON"""
SKILL_NAME = "json_formatter"
SKILL_TRIGGERS = ["format json", "pretty print json", "validate json", "prettify json"]
SKILL_DESCRIPTION = "Pretty-print and validate JSON text from clipboard"
SKILL_MCP_EXPOSE = True

import json
import subprocess

import codec_portable

def run(task, app="", ctx=""):
    try:
        if codec_portable.WINDOWS:
            import codec_win
            clip = codec_win.clipboard_text().strip()
        else:
            clip = subprocess.run(["pbpaste"], capture_output=True, text=True).stdout.strip()
        if not clip:
            return "Clipboard is empty. Copy some JSON first."
        parsed = json.loads(clip)
        pretty = json.dumps(parsed, indent=2)
        if codec_portable.WINDOWS:
            if not codec_win.set_clipboard_text(pretty):
                return "JSON is valid, but the formatted text could not be put on the clipboard. Try again."
        else:
            subprocess.run(["pbcopy"], input=pretty.encode(), check=True)
        return f"JSON is valid. Formatted and copied to clipboard ({len(pretty)} chars)."
    except json.JSONDecodeError as e:
        return f"Invalid JSON: {e}"
