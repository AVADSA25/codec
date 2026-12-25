"""The words that name the computer (codec_words.py)."""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

import codec_portable
import codec_words

REPO = Path(__file__).resolve().parent.parent
PAGES = sorted(REPO.glob("codec_*.html")) + [REPO / "static" / "outside-live.html"]
SCRIPTS = sorted((REPO / "static").glob("*.js"))


@pytest.mark.parametrize("mac, windows", [
    ("Running code works only on this Mac.", "Running code works only on this PC."),
    ("This Mac has 16 GB of memory.", "This PC has 16 GB of memory."),
    ("Push is switched off on this Mac (PUSH_ENABLED=false).", "Push is switched off on this PC (PUSH_ENABLED=false)."),
    ("This Mac (MLX)", "Local server"),
    ("Checking this Mac's memory...", "Checking this PC's memory..."),
    ("You are running on a Mac Studio M1 Ultra.", "You are running on a PC."),
    ("The key could not be saved in the macOS Keychain. Unlock this Mac and try again.",
     "The key could not be saved in the protected storage of Windows. Unlock this PC and try again."),
    ("Ask for Touch ID or your PIN before the dashboard opens.", "Ask for your PIN before the dashboard opens."),
    ("the fingerprint on your phone, or Touch ID in Chrome at the Mac", "the fingerprint on your phone, or Windows Hello in Chrome at the PC"),
    ("Capturing from Mac webcam...", "Capturing from webcam..."), ("Opened in Finder.", "Opened in File Explorer."),
    ("macOS voice", "Windows voice"), ("Check my Mac", "Check my PC"), ("CODEC: Mac not reachable", "CODEC: PC not reachable"),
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


def test_a_windows_page_says_so_in_its_html_tag(monkeypatch):
    html = '<!DOCTYPE html>\n<html lang="en"><p>Only on this Mac.</p><script>if (code === "<html") go();</script>'
    monkeypatch.setattr(codec_portable, "WINDOWS", False)
    assert codec_words.page(html) is html
    monkeypatch.setattr(codec_portable, "WINDOWS", True)
    assert codec_words.page(html) == ('<!DOCTYPE html>\n<html data-os="windows" lang="en"><p>Only on this PC.</p>'
                                      '<script>if (code === "<html") go();</script>')


def test_nothing_said_instead_can_end_a_string_or_open_a_tag():
    for _pattern, said in codec_words._SWAPS:
        assert not set(said.replace(r"\1", "")) & set("'\"`\\<>&"), said


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_every_script_still_reads_as_javascript_in_windows_words(tmp_path):
    changed = 0
    for source in PAGES + SCRIPTS:
        text = source.read_text(encoding="utf-8")
        parts = [text] if source.suffix == ".js" else re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", text, re.S)
        for i, script in enumerate(parts):
            said = codec_words.windows(script)
            if said == script:
                continue
            changed += 1
            f = tmp_path / f"{source.stem}-{i}.js"
            f.write_text(said, encoding="utf-8")
            done = subprocess.run([shutil.which("node"), "--check", str(f)], capture_output=True, text=True, encoding="utf-8")
            assert done.returncode == 0, f"{source.name}, script {i}: {done.stderr[:400]}"
    assert changed > 5
