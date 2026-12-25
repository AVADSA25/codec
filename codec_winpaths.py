"""Paths on Windows: what a path text can hide, and the folders CODEC stays out of there.

Every guard in CODEC compares names, and Windows opens one file under many of them: `SECRET~1.ENV`,
`secret.env.`, `secret.env::$DATA`, `\\\\?\\C:\\...`. So a text that can name something else than it says is
refused by `problem()` before any guard reads it, and the guards then compare with `under()`, which
knows both slashes and ignores letter case. Standard library only.

`problem`, `under` and `blocked_roots` work on text alone, so the Mac's tests run them too. `expand` and
`known_folder` are plain `~` on the Mac. docs/WINDOWS-PORT-DESIGN.md, section 6.
"""
from __future__ import annotations

import ntpath
import os
import re
import unicodedata

import codec_portable

# A text with one of these names a device, whatever folder or extension it is given ("nul.txt", "x\\CON").
_DEVICE = re.compile(r"(?:con|prn|aux|nul|clock\$|conin\$|conout\$|com[0-9¹²³]|lpt[0-9¹²³])\s*(?:\..*)?\Z", re.I | re.S)
# `CREDEN~1.JSO`: the short name Windows gives a long one. It would pass a check on the long name.
_SHORT_NAME = re.compile(r"(?=[^.]{2,8}(?:\.|\Z))[^.]*~\d+(?:\.[^.]{0,3})?\Z")

# What Windows runs when it is opened with a double click, or lets into the system from there.
RUNS_WHEN_OPENED = (
    ".exe", ".com", ".scr", ".pif", ".cpl", ".bat", ".cmd", ".ps1", ".psm1", ".psd1", ".ps1xml", ".psc1",
    ".vbs", ".vbe", ".js", ".jse", ".ws", ".wsf", ".wsc", ".wsh", ".sct", ".hta", ".msh", ".msi", ".msp", ".mst",
    ".msix", ".msixbundle", ".appx", ".appxbundle", ".appinstaller", ".application", ".appref-ms", ".gadget",
    ".lnk", ".url", ".website", ".scf", ".library-ms", ".search-ms", ".settingcontent-ms", ".diagcab", ".msc",
    ".reg", ".inf", ".dll", ".ocx", ".sys", ".drv", ".jar", ".jnlp", ".chm", ".hlp", ".xll", ".theme", ".themepack",
    ".iso", ".img", ".vhd", ".vhdx", ".rdp", "desktop.ini",
    ".wsb", ".searchconnector-ms", ".appcontent-ms", ".osdx", ".vsto", ".xbap", ".udl", ".pbk", ".diagpkg", ".diagcfg",
    ".msu", ".ppkg", ".deskthemepack", ".shb", ".shs", ".slk", ".iqy", ".oqy", ".rqy", ".dqy", ".odc",
)

_FOLDER_IDS = {
    "Documents": "FDD39AD0-238F-46AF-ADB4-6C85480369C7", "Desktop": "B4BFCC3A-DB2C-424C-B029-7FE99A87C641",
    "Downloads": "374DE290-123F-4565-9164-39C4925E467B",
    "Startup": "B97D20BB-F46A-4C97-BA10-5E3608430854", "Common Startup": "82A5EA35-D9CD-47C5-9629-E15D2F714E6E",
}


def problem(path, *, glob: bool = False) -> str:
    """Why this path text is refused on Windows, or "" when it says what it means. `glob` lets a
    permission pattern keep its `*`, `?` and `[`. Text only: links and folders are the caller's check."""
    text = os.fspath(path)
    if not text.strip():
        return "The path is empty."
    if any(ord(c) < 32 for c in text):
        return "The path holds a control character."
    if text[:2].replace("/", "\\") == "\\\\":
        return "Network and device paths are not used."
    drive, rest = (text[:2], text[2:]) if text[1:2] == ":" else ("", text)
    if drive and not (drive[0].isascii() and drive[0].isalpha() and rest[:1] in ("\\", "/")):
        return "The path needs a slash after the drive letter, like C:\\Users."
    if ":" in rest:
        return "A colon in a file name opens a hidden part of a file."
    if set(rest) & set('<>"|' if glob else '<>"|?*'):
        return "Windows does not allow one of these characters in a name."
    for part in re.split(r"[\\/]", rest):
        if part in ("", ".", ".."):
            continue
        if part[-1] in ". ":
            return f"Windows drops the last character of {part!r}, so the name means another file."
        if _DEVICE.match(part):
            return f"{part!r} is a device on Windows, not a file."
        if _SHORT_NAME.match(part):
            return f"{part!r} is a short name for another file. Use the full name."
    return ""


def fold(path) -> str:
    """A path in the one form two spellings of it share: backslashes, no letter case, no `.` or `..`."""
    text = os.fspath(path)
    if text[:4] == "\\\\?\\" and text[5:6] == ":":
        text = text[4:]
    return unicodedata.normalize("NFC", ntpath.normpath(text)).casefold()


def under(path, root) -> bool:
    """Is `path` the folder `root` or inside it? Resolve links first (os.path.realpath). For refusals only:
    a folder can be set to tell letter case apart, so never allow a path because this says yes."""
    p, r = fold(path), fold(root)
    return p == r or p.startswith(r.rstrip("\\") + "\\")


def blocked_roots(env=None) -> list:
    """The folders Windows, its programs and the user's other programs keep their files in: the system,
    the programs, every browser profile and saved sign-in, and what starts at sign-in."""
    env = os.environ if env is None else env
    system = env.get("SystemDrive") or "C:"
    home = env.get("USERPROFILE") or ntpath.join(system + "\\", "Users", "Default")
    roots = [env.get("SystemRoot") or system + "\\Windows"]
    for name, usual in (("ProgramFiles", "Program Files"), ("ProgramFiles(x86)", "Program Files (x86)"),
                        ("ProgramW6432", "Program Files"), ("ProgramData", "ProgramData")):
        roots.append(env.get(name) or f"{system}\\{usual}")
    roots += [env.get("APPDATA") or home + "\\AppData\\Roaming", env.get("LOCALAPPDATA") or home + "\\AppData\\Local",
              home + "\\AppData"]
    roots += [f"{system}\\{name}" for name in ("$Recycle.Bin", "System Volume Information", "Recovery", "Boot", "EFI",
                                                 "Windows.old")]
    if codec_portable.WINDOWS and env is os.environ:
        roots += [known_folder("Startup"), known_folder("Common Startup")]
    return list(dict.fromkeys(roots))


def known_folder(name: str) -> str:
    """Where this account's Documents, Desktop, Downloads, Startup or Common Startup folder is.
    Windows can keep Documents and Desktop inside OneDrive, so it is asked; on the Mac it is `~/<name>`."""
    if codec_portable.WINDOWS:
        import ctypes
        import uuid
        from ctypes import wintypes
        try:
            shell, ole = ctypes.WinDLL("shell32"), ctypes.WinDLL("ole32")
            ole.CoTaskMemFree.argtypes = [ctypes.c_void_p]
            shell.SHGetKnownFolderPath.argtypes = [ctypes.c_char_p, wintypes.DWORD, wintypes.HANDLE,
                                                   ctypes.POINTER(ctypes.c_void_p)]
            found = ctypes.c_void_p()
            # 0x4000: the folder need not exist yet
            if shell.SHGetKnownFolderPath(uuid.UUID(_FOLDER_IDS[name]).bytes_le, 0x4000, None, ctypes.byref(found)) == 0:
                try:
                    return ctypes.wstring_at(found.value)
                finally:
                    ole.CoTaskMemFree(found)
        except OSError:
            pass
    return os.path.join(os.path.expanduser("~"), name)


def expand(path) -> str:
    """os.path.expanduser, and on Windows `~/Documents`, `~/Desktop` and `~/Downloads` are the real ones,
    wherever Windows keeps them."""
    text = os.fspath(path)
    if codec_portable.WINDOWS:
        parts = re.split(r"[\\/]+", text, maxsplit=2)
        if parts[0] == "~" and len(parts) > 1 and parts[1].lower() in ("documents", "desktop", "downloads"):
            return os.path.join(known_folder(parts[1].capitalize()), *parts[2:])
    return os.path.expanduser(text)
