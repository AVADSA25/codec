"""Generate secure random passwords"""
SKILL_NAME = "password_generator"
SKILL_TRIGGERS = ["generate password", "new password", "random password", "secure password"]
SKILL_DESCRIPTION = "Generate secure random passwords"
SKILL_MCP_EXPOSE = True

import string
import secrets

import codec_portable

def run(task, app="", ctx=""):
    length = 16
    for w in task.split():
        try:
            n = int(w)
            if 4 <= n <= 128:
                length = n
                break
        except Exception:
            pass
    chars = string.ascii_letters + string.digits + "!@#$%&*"
    password = ''.join(secrets.choice(chars) for _ in range(length))
    if codec_portable.WINDOWS:
        import codec_win
        if not codec_win.set_clipboard_text(password, private=True):
            return "The new password could not be put on the clipboard, so it is not used. Try again."
        return f"Password generated ({length} chars) and copied to clipboard."
    import subprocess
    subprocess.run(["pbcopy"], input=password.encode(), check=True)
    return f"Password generated ({length} chars) and copied to clipboard."
