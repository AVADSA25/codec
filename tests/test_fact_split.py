"""A saved fact is cut at the word "is", never at the letters inside another word (fixed 29 Dec 2026)."""
from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "skills"))

import codec_fence  # noqa: E402
import memory_history  # noqa: E402
import memory_save  # noqa: E402

CASES = [
    ("the established date is 2019", "the established date", "2019"),
    ("existing client = Acme", "existing client", "Acme"),
    ("our wrist size is medium", "our wrist size", "medium"),
    ("my favourite colours are blue and green", None, None),          # "are" only in memory_save
    ("city=Porto", "city", "Porto"),
    ("the rule is: tea at five", "the rule", "tea at five"),
]


@pytest.fixture
def stored(monkeypatch):
    rows = []
    monkeypatch.setattr(memory_history, "store_fact", lambda k, v, source: rows.append((k, v)) or 1)
    monkeypatch.setitem(sys.modules, "codec_memory_upgrade", types.SimpleNamespace(
        store_fact=lambda k, v, source: rows.append((k, v))))
    monkeypatch.setitem(sys.modules, "codec_memory", types.SimpleNamespace(
        CodecMemory=lambda: types.SimpleNamespace(save=lambda *a, **k: 1)))
    monkeypatch.setattr(codec_fence, "memory_origin", lambda *a, **k: codec_fence.OWNER)
    return rows


@pytest.mark.parametrize("said, key, value", [c for c in CASES if c[1]])
def test_set_fact(stored, said, key, value):
    memory_history.run(f"set fact {said}")
    assert stored == [(key, value)]


@pytest.mark.parametrize("said, key, value", [c for c in CASES if c[1]] + [("my colours are blue", "my colours", "blue")])
def test_remember_that(stored, said, key, value):
    memory_save.run(f"remember that {said}")
    assert stored == [(key, value)]


def test_a_note_without_the_word_is_no_fact(stored):
    memory_save.run("remember that this list exists since Christmas")
    assert stored == []
