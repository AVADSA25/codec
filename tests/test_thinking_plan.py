"""codec_thinking.plan(): budgets per use, settings and clamps, the kill switch, and
the models it never applies to (docs/QWEN4-LIMITS-DESIGN.md)."""
from __future__ import annotations

import pytest

import codec_models
import codec_thinking as ct

QWEN4 = "lmstudio-community/Qwen4-35B-A3B-MLX-4bit"
QWEN36 = "mlx-community/Qwen3.6-35B-A3B-4bit"


@pytest.fixture(autouse=True)
def _no_env(monkeypatch):
    monkeypatch.delenv("THINKING_PLAN_ENABLED", raising=False)


def _plan(use="chat", model=QWEN4, cfg=None, **kw):
    return ct.plan(use, model, cfg if cfg is not None else {}, **kw)


@pytest.mark.parametrize("use", sorted(ct.USES))
def test_every_use_takes_its_row(use):
    row = ct.USES[use]
    p = _plan(use)
    assert p.use == use and p.thinking_budget == row["budget"]
    assert p.enable_thinking is (row["budget"] > 0) and p.loop_check is (row["budget"] > 0)
    assert p.answer_tokens == row["answer_tokens"]
    if row["answer_tokens"] is not None:
        assert p.max_tokens == row["budget"] + row["answer_tokens"]
    if row["sampling"] == "exact":
        assert p.temperature is None and p.sampling == {} and p.max_tokens is None
    elif row["budget"] > 0:
        assert p.temperature == 1.0 and p.sampling == {"top_p": 0.95, "top_k": 20, "presence_penalty": 0}
    else:
        assert p.temperature == 0.7 and p.sampling == {"top_p": 0.8, "top_k": 20, "presence_penalty": 1.5}


def test_numbers_are_in_one_block_and_the_ceiling_is_32000():
    assert ct.CEILING == 32000 and max(r["budget"] for r in ct.USES.values()) <= ct.CEILING
    assert _plan("overnight", cfg={"thinking": {"uses": {"overnight": {"budget": 10 ** 6}}}}).thinking_budget == 32000


@pytest.mark.parametrize("value,want", [
    (0, 0), (-5, 0), (1, 256), (255, 256), (5000, 5000), (99999, 32000), ("3000", 3000),
    ("lots", 4000), (None, 4000), (True, 4000), (float("nan"), 4000)])
def test_budget_clamps_and_bad_values(value, want):
    p = _plan(cfg={"thinking": {"uses": {"chat": {"budget": value}}}})
    assert p.thinking_budget == want
    assert p.enable_thinking is (want > 0)
    if want == 0:   # thinking off: answer sampling, no loop check, answer tokens unchanged
        assert p.temperature == 0.7 and not p.loop_check and p.max_tokens == 28000


def test_answer_tokens_caller_default_setting_and_clamps():
    assert _plan(answer_tokens=9000).answer_tokens == 9000
    assert _plan(answer_tokens=9000, cfg={"thinking": {"uses": {"chat": {"answer_tokens": 500}}}}).answer_tokens == 500
    assert _plan(cfg={"thinking": {"uses": {"chat": {"answer_tokens": 1}}}}).answer_tokens == 64
    assert _plan(cfg={"thinking": {"uses": {"chat": {"answer_tokens": 10 ** 6}}}}).answer_tokens == 32000
    assert _plan(cfg={"thinking": {"uses": {"chat": {"answer_tokens": "x"}}}}).answer_tokens == 28000
    assert _plan("exact", answer_tokens=300).max_tokens == 300


def test_think_reads_651_setting_as_fallback():
    assert _plan("think").thinking_budget == 16000
    assert _plan("think", cfg={"think": {"thinking_budget": 3000}}).thinking_budget == 3000
    assert _plan("think", cfg={"think": {"thinking_budget": 99999}}).thinking_budget == 32000
    both = {"think": {"thinking_budget": 3000}, "thinking": {"uses": {"think": {"budget": 7000}}}}
    assert _plan("think", cfg=both).thinking_budget == 7000
    assert _plan("chat", cfg={"think": {"thinking_budget": 3000}}).thinking_budget == 4000


def test_sampling_settings_are_clamped_and_model_sampling_wins(monkeypatch):
    cfg = {"thinking": {"sampling": {"thinking": {"temperature": 9, "top_p": 0, "top_k": 999,
                                                  "presence_penalty": "x"}}}}
    p = _plan(cfg=cfg)
    assert p.temperature == 2.0 and p.sampling == {"top_p": 0.05, "top_k": 200, "presence_penalty": 0}
    monkeypatch.setattr(codec_models, "model_extras",
                        lambda *a, **k: {"sampling": {"top_p": 0.5, "repetition_penalty": 1.2}})
    p = _plan()
    assert p.sampling["top_p"] == 0.5 and p.sampling["repetition_penalty"] == 1.2
    assert p.answer_sampling["top_p"] == 0.5
    assert _plan("exact").sampling == {"top_p": 0.5, "repetition_penalty": 1.2}


def test_other_numbers_are_clamped():
    p = _plan(cfg={"thinking": {"decode_tps_floor": 1, "stall_ratio": 5}})
    assert p.decode_tps_floor == 5 and p.stall_ratio == 0.9
    p = _plan(cfg={"thinking": {"decode_tps_floor": "fast", "stall_ratio": None}})
    assert p.decode_tps_floor == 30 and p.stall_ratio == 0.35
    assert not _plan(cfg={"thinking": {"loop_check": False}}).loop_check


def test_none_for_models_the_plan_does_not_apply_to(monkeypatch):
    assert _plan(model=QWEN36) is None
    assert _plan(model=None) is None and _plan(model="") is None
    assert _plan(on_cloud=True) is None
    assert ct.plan("no_such_use", QWEN4, {}) is None
    monkeypatch.setattr(codec_models, "model_extras", lambda *a, **k: {"no_think": True})
    assert _plan() is None


def test_kill_switch_config_and_env(monkeypatch):
    assert _plan(cfg={"thinking": {"enabled": False}}) is None
    assert _plan(cfg={"thinking": {"enabled": "no"}}) is not None, "only false turns it off"
    for off in ("false", "0", "OFF"):
        monkeypatch.setenv("THINKING_PLAN_ENABLED", off)
        assert _plan() is None
    monkeypatch.setenv("THINKING_PLAN_ENABLED", "true")
    assert _plan() is not None


def test_native_thinking_rule():
    assert codec_models.native_thinking(QWEN4, {})
    assert codec_models.native_thinking("org/qwen4-mini", {})
    assert not codec_models.native_thinking(QWEN36, {})
    assert not codec_models.native_thinking(None, {})
    cfg = {"extra_models": [{"id": "org/other", "native_thinking": True},
                            {"id": "org/third", "native_thinking": "yes"}]}
    assert codec_models.native_thinking("org/other", cfg)
    assert not codec_models.native_thinking("org/third", cfg)
    assert _plan(model="org/other", cfg=cfg).thinking_budget == 4000


def test_apply_and_second_call_and_deadline():
    p = _plan(answer_tokens=1000)
    payload = {"model": QWEN4, "max_tokens": 5, "temperature": 0.1,
               "chat_template_kwargs": {"enable_thinking": False, "x": 1}, "thinking_budget": 9}
    p.apply(payload)
    assert payload == {"model": QWEN4, "max_tokens": 5000, "temperature": 1.0,
                       "chat_template_kwargs": {"enable_thinking": True, "x": 1},
                       "top_p": 0.95, "top_k": 20, "presence_penalty": 0, "thinking_budget": 4000}
    s = p.second()
    assert not s.enable_thinking and s.thinking_budget == 0 and not s.loop_check
    assert s.max_tokens == 1000 and s.temperature == 0.7 and s.sampling["presence_penalty"] == 1.5
    payload = {"chat_template_kwargs": {"enable_thinking": True}, "thinking_budget": 9}
    s.apply(payload)
    assert "thinking_budget" not in payload and payload["chat_template_kwargs"] == {"enable_thinking": False}
    msgs = [{"role": "user", "content": "x" * 2000}]   # 500 tokens: 1 s to read
    assert p.deadline_s(msgs, 10) == pytest.approx(1 + 5000 / 30)
    assert p.deadline_s(msgs, 600) == 600, "never shorter than the caller's timeout"


def test_chat_fast_answers_without_thinking():
    p = _plan("chat_fast")
    assert p.enable_thinking is False and p.thinking_budget == 0 and p.loop_check is False
    assert p.temperature == 0.7 and p.sampling["presence_penalty"] == 1.5
