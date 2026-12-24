"""The words that name the computer (codec_words.py)."""
from __future__ import annotations

import pytest

import codec_portable
import codec_words


@pytest.mark.parametrize("mac, windows", [
    ("Running code works only on this Mac.", "Running code works only on this PC."),
    ("This Mac has 16 GB of memory.", "This PC has 16 GB of memory."),
    ("Checking this Mac's memory...", "Checking this PC's memory..."),
    ("You are running on a Mac Studio M1 Ultra.", "You are running on a PC."),
    ("The key could not be saved in the macOS Keychain. Unlock this Mac and try again.",
     "The key could not be saved in Windows' protected storage. Unlock this PC and try again."),
    ("Ask for Touch ID or your PIN before the dashboard opens.", "Ask for your PIN before the dashboard opens."),
    ("the fingerprint on your phone, or Touch ID in Chrome at the Mac", "the fingerprint on your phone, or Windows Hello in Chrome at the PC"),
    ("Capturing from Mac webcam...", "Capturing from webcam..."), ("Opened in Finder.", "Opened in File Explorer."),
    ("macOS voice", "Windows voice"),
])
def test_a_text_for_the_mac_in_windows_words(mac, windows):
    assert codec_words.windows(mac) == windows


@pytest.mark.parametrize("code", [
    "var MOD = /Mac|iPhone|iPad/.test(navigator.platform || '') ? 'Cmd' : 'Ctrl';", "/^x-apple\\.systempreferences:/.test(p.url)",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36", "opts: [['macos_say', 'x']]", "isMac && theMac",
    "act: 'outside_mac'", "Machine learning on the machine",
])
def test_code_inside_a_page_is_left_alone(code):
    assert codec_words.windows(code) == code


def test_the_mac_keeps_its_words(monkeypatch):
    text = "Touch ID works only on this Mac."
    monkeypatch.setattr(codec_portable, "WINDOWS", False)
    assert codec_words.here(text) is text
    monkeypatch.setattr(codec_portable, "WINDOWS", True)
    assert codec_words.here(text) == "Windows Hello works only on this PC."
