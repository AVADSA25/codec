"""The words that name the computer.

CODEC's texts are written for the Mac. On Windows `here()` says them the Windows way: a page or an answer that
speaks of "this Mac" there is wrong. On the Mac `here()` gives a text back untouched. It is for texts CODEC wrote
itself, never for what the user or a model wrote. docs/WINDOWS-PORT-DESIGN.md
"""
from __future__ import annotations

import re

import codec_portable

# In this order. Whole phrases only, because pages hold code too: `/Mac|iPhone/.test(navigator.platform)` and
# `x-apple.systempreferences:` must come through as they are.
_SWAPS = [(re.compile(pattern), said) for pattern, said in (
    (r"\b(Touch ID or your PIN|your PIN or Touch ID|Touch ID / PIN)\b", "your PIN"),
    (r"\bTouch ID\b", "Windows Hello"),
    (r"\b(the macOS|the|your|macOS) Keychain\b", "Windows' protected storage"),
    (r"\b([Tt]his|[Tt]he|[Yy]our|[Tt]heir|[Aa]) Mac(?: Studio M1 Ultra| Studio)?\b(?! OS X| \()", r"\1 PC"),
    (r"\bThis Mac \(MLX\)", "Local server"),
    (r"\bMac ([Ww]ebcam)\b", r"\1"),
    (r"\bin Finder\b", "in File Explorer"),
    (r"\bOpen System Settings\b", "Open Settings"),
    (r"\bmacOS\b", "Windows"),
)]


def windows(text: str) -> str:
    """`text` with Windows' words."""
    for pattern, said in _SWAPS:
        text = pattern.sub(said, text)
    return text


def here(text: str) -> str:
    """`text` in the words of the computer CODEC runs on."""
    return windows(text) if codec_portable.WINDOWS else text
