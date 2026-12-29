"""Read Aloud reads to the end and can be stopped (codec_read_aloud.py). No sound, no speech server."""
from __future__ import annotations

import os

import pytest

import codec_read_aloud as ra
import codec_tts

TEXT = " ".join(f"This is sentence number {i} of a long page." for i in range(400))      # about 17,000 characters


@pytest.fixture
def spoken(tmp_path, monkeypatch):
    monkeypatch.setattr(ra, "STATE_PATH", str(tmp_path / "s" / "read_aloud"))
    said = []

    def speak(url, piece, purpose, kokoro, *, cfg=None, timeout=20):
        said.append(piece)
        return codec_tts.Spoken(audio=b"mp3")

    monkeypatch.setattr(codec_tts, "speak", speak)
    return said


def test_every_word_is_read_in_order(spoken):
    played = []
    assert ra.read(TEXT, {}, play=lambda path, mine: played.append(open(path, "rb").read())) == "done"
    assert " ".join(spoken) == TEXT
    assert len(played) == len(spoken) > 5
    assert len(spoken[0]) <= 400 and max(map(len, spoken)) <= ra.PIECE_CHARS
    assert not os.path.exists(ra.STATE_PATH)


def test_the_same_text_again_stops_it(spoken):
    def play(path, mine):
        assert mine()
        assert ra.read(TEXT, {}, play=None) == "stopped"      # the second click, while the first one reads
        assert not mine()

    assert ra.read(TEXT, {}, play=play) == "stopped"
    assert len(spoken) <= 2


def test_another_text_takes_over(spoken):
    order = []

    def play(path, mine):
        if not order:
            order.append("first")
            assert ra.read("Something else.", {}, play=lambda p, m: order.append("second")) == "done"
            assert not mine()

    assert ra.read(TEXT, {}, play=play) == "stopped"
    assert order == ["first", "second"] and "Something else." in spoken


def test_a_dead_reader_does_not_count(spoken, tmp_path):
    os.makedirs(os.path.dirname(ra.STATE_PATH))
    with open(ra.STATE_PATH, "w") as f:
        f.write("999999999 whatever")
    assert ra.read("Hello.", {}, play=lambda p, m: None) == "done"


def test_no_speech_server(spoken, monkeypatch):
    monkeypatch.setattr(codec_tts, "speak", lambda *a, **k: codec_tts.Spoken())
    assert ra.read("Hello.", {}, play=lambda p, m: pytest.fail("nothing to play")) == "unavailable"
    assert not os.path.exists(ra.STATE_PATH)
