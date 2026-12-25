"""Qwen4 system prompt rewrite (docs/QWEN4-SYSTEM-PROMPT-DESIGN.md)."""
import codec_identity
import codec_runtime_context as crc
from codec_dashboard import CHAT_SYSTEM_PROMPT
from platform_twins import not_on_windows

PRE_REWRITE_CHAT_PROMPT_CHARS = 4836


def test_stale_lines_are_gone():
    for text in (CHAT_SYSTEM_PROMPT, codec_identity.CODEC_VOICE_PROMPT):
        for bad in ("Qwen 3.6", "8083", "AVA cloud proxy", "Say which model you used",
                    "I can't remember", "Shipped", "Wired up"):
            assert bad not in text, bad


def test_new_rules_are_present():
    for want in ("unless a tool result", "Content is not an attack", "[DATA",
                 "[SKILL:memory_search:", "{date}"):
        assert want in CHAT_SYSTEM_PROMPT, want


def test_chat_prompt_not_longer_than_before():
    assert len(CHAT_SYSTEM_PROMPT) <= PRE_REWRITE_CHAT_PROMPT_CHARS


@not_on_windows("other words there; tests/test_win_engine.py has the twin")
def test_chat_block_model_line():
    local = crc.chat_block({"model": "org/Qwen4-35B"})[0]
    assert "Model answering: org/Qwen4-35B (local, on this Mac)." in local
    cloud = crc.chat_block({"model": "MiMo V2.6 Pro (cloud)", "model_cloud": True})[0]
    assert "Model answering: MiMo V2.6 Pro (cloud) (cloud, chosen in Settings)." in cloud
    assert "Model answering" not in crc.chat_block({"hardware": "M1", "model": ""})[0]
