"""What a test checks on Windows in place of a Mac or Unix rule (docs/WINDOWS-PORT-DESIGN.md, sections 6 and 8).

A security test is never only skipped on Windows: it checks the rule that holds there instead.
"""
from __future__ import annotations

import os
import stat

import pytest

import codec_portable

WINDOWS = codec_portable.WINDOWS
windows_only = pytest.mark.skipif(not WINDOWS, reason="a Windows rule")


def not_on_windows(why: str):
    """Marks a test of something Windows does not have. `why` says what stands in for it, or that nothing has to."""
    return pytest.mark.skipif(WINDOWS, reason=why)


def assert_private(path, mode: int = 0o600) -> None:
    """Only the owner can read `path`: exactly `mode` on the Mac and Linux, no right for another account on Windows."""
    if WINDOWS:
        assert not codec_portable.open_to_others(path), f"{path}: {codec_portable._rights(path)}"
    else:
        found = stat.S_IMODE(os.stat(path).st_mode)
        assert found == mode, f"{path} must be {mode:o}, got {found:o}"
