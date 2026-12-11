"""Think mode on Qwen4: the model's own thinking with a budget, no scaffold
(docs/QWEN4-RESEARCH-THINK-DESIGN.md), with the budgets of the thinking plan
(docs/QWEN4-LIMITS-DESIGN.md: "think" with Think on, "chat_fast" when the page
sends thinking=false, "chat" otherwise).

The model server is a fake `requests.post` (no socket opened); every ~/.codec read
is a fake or in tmp_path.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import codec_chat_pipeline
import codec_dashboard  # noqa: F401  (the chat's system prompt is imported from it per request)
import routes.chat as chat

QWEN4 = "lmstudio-community/Qwen4-35B-A3B-MLX-4bit"
QWEN36 = "mlx-community/Qwen3.6-35B-A3B-4bit"
ASK = "Is 9.11 bigger than 9.9?"
REASONING = ["Compare the decimals: ", "9.11 vs 9.90. ", "9.90 is larger."]
ANSWER = ["No. ", "9.9 is bigger than 9.11."]


def _sse(delta):
    return "data: " + json.dumps({"choices": [{"delta": delta}]})


@pytest.fixture
def env(tmp_path, monkeypatch):
    import codec_config
    import codec_daybreak
    import codec_models
    import codec_observer
    import codec_standing_rules
    import codec_usage
    import requests
    import routes.prompts as prompts

    st = SimpleNamespace(payloads=[], reasoning=list(REASONING), answer=list(ANSWER), extras={},
                         replies=None)
    cfg_path = tmp_path / "config.json"

    def set_config(**cfg):
        cfg_path.write_text(json.dumps({"llm_base_url": "http://localhost:8083/v1", **cfg}))
    set_config(llm_model=QWEN4)
    monkeypatch.setattr(codec_config, "CONFIG_PATH", str(cfg_path))
    monkeypatch.setattr(codec_models, "ensure_llm_available", lambda *a, **k: None)
    monkeypatch.setattr(codec_models, "model_extras", lambda *a, **k: dict(st.extras))
    monkeypatch.setattr(codec_config, "get_llm_api_key", lambda: "")
    monkeypatch.setattr(codec_standing_rules, "prompt_block", lambda **k: "")
    monkeypatch.setattr(codec_daybreak, "get_working_context", lambda: "")
    monkeypatch.setattr(codec_observer, "maybe_inject_observation_summary", lambda **k: ("", "skip"))
    monkeypatch.setattr(codec_usage, "record_reply", lambda *a, **k: None)
    monkeypatch.setattr(prompts, "_load_prompt_overrides", lambda: {})
    monkeypatch.setattr(chat, "_identity_block", lambda meta, temporary: "")
    monkeypatch.setattr(chat, "_recall_memory", lambda messages, meta=None, temporary=False: [])
    monkeypatch.setattr(chat, "_try_skill", lambda text, temporary=False, search=True: (None, None))
    monkeypatch.setattr(chat, "_should_escalate_to_project", lambda text, session_id: {"escalate": False})
    monkeypatch.setattr(codec_chat_pipeline, "_qwen_chat_classify", lambda *a, **k: "")
    monkeypatch.setattr(chat, "log_event", lambda *a, **k: None)

    class FakeResp:
        status_code = 200
        text = ""

        def __init__(self, payload):
            self.payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def iter_lines(self):
            for r in self.reasoning:
                yield _sse({"reasoning": r}).encode()
            for a in self.answer:
                yield _sse({"content": a}).encode()
            yield b"data: [DONE]"

        def json(self):
            msg = {"content": "".join(self.answer)}
            if self.reasoning:
                msg["reasoning"] = "".join(self.reasoning)
            return {"choices": [{"message": msg}]}

    def fake_post(url, json=None, **kw):
        assert url == "http://localhost:8083/v1/chat/completions", url
        st.payloads.append(json)
        resp = FakeResp(json)
        resp.reasoning, resp.answer = st.replies.pop(0) if st.replies else (st.reasoning, st.answer)
        return resp
    monkeypatch.setattr(requests, "post", fake_post)

    app = FastAPI()
    app.include_router(chat.router)
    client = TestClient(app)

    def post(stream=True, think=True, calls=1, thinking=False):
        st.payloads.clear()
        body = {"messages": [{"role": "user", "content": ASK}], "stream": stream,
                "show_thoughts": False, "reason_scaffold": think, "web": False}
        if thinking is not None:   # None: the caller does not say (not the page)
            body["thinking"] = thinking
        r = client.post("/api/chat", json=body)
        assert r.status_code == 200, r.text
        assert len(st.payloads) == calls, f"{calls} model call(s)"
        if stream:
            frames = [json.loads(ln[6:]) for ln in r.text.splitlines()
                      if ln.startswith("data: ") and ln != "data: [DONE]"]
            assert not any("error" in f or "think" in f for f in frames), frames
            text = "".join(f["token"] for f in frames if "token" in f)
        else:
            text = r.json()["response"]
        return SimpleNamespace(text=text, payload=st.payloads[0], payloads=list(st.payloads))

    return SimpleNamespace(post=post, set_config=set_config, state=st)


def _system(payload):
    return payload["messages"][0]["content"]


def test_qwen4_think_sends_native_thinking_with_a_budget_and_no_scaffold(env):
    out = env.post()
    p = out.payload
    assert p["model"] == QWEN4
    assert p["chat_template_kwargs"] == {"enable_thinking": True}
    assert p["thinking_budget"] == 16000
    assert p["max_tokens"] == 16000 + 28000, "the budget plus chat.max_tokens"
    # The card's thinking sampling replaces top_p 0.9 / frequency_penalty 1.1.
    assert (p["temperature"], p["top_p"], p["top_k"], p["presence_penalty"]) == (1.0, 0.95, 20, 0)
    assert "frequency_penalty" not in p
    assert "OUTPUT FORMAT" not in _system(p) and not _system(p).endswith(chat._REASON_SCAFFOLD)
    # The page receives the scaffold's shape, which its parseScaffold already reads.
    assert out.text == ("<thinking>\n" + "".join(REASONING) + "\n</thinking>\n### FINAL ANSWER:\n"
                        + "".join(ANSWER))


def test_other_models_keep_the_scaffold_byte_for_byte(env):
    env.set_config(llm_model=QWEN36)
    out = env.post()
    p = out.payload
    assert _system(p).endswith(chat._REASON_SCAFFOLD)
    assert p["chat_template_kwargs"] == {"enable_thinking": False}
    assert "thinking_budget" not in p
    assert out.text == "".join(ANSWER), "reasoning deltas are not shown without show_thoughts, as before"


def test_qwen4_with_think_off_on_the_page_answers_without_thinking(env):
    # Owner, 11 Dec 2026: plain chat stays fast; the page sends thinking=false.
    out = env.post(think=False)
    assert out.payload["chat_template_kwargs"] == {"enable_thinking": False}
    assert "thinking_budget" not in out.payload
    assert out.payload["max_tokens"] == 28000
    assert out.payload["temperature"] == 0.7 and out.payload["presence_penalty"] == 1.5
    assert chat._REASON_SCAFFOLD not in _system(out.payload)


def test_qwen4_caller_that_does_not_say_thinks_with_the_chat_budget(env):
    out = env.post(think=False, thinking=None)
    assert out.payload["chat_template_kwargs"] == {"enable_thinking": True}
    assert out.payload["thinking_budget"] == 4000
    assert out.payload["max_tokens"] == 4000 + 28000
    assert chat._REASON_SCAFFOLD not in _system(out.payload)
    assert out.text == "".join(ANSWER), "reasoning is not shown without show_thoughts"


def test_kill_switch_keeps_the_651_path(env, monkeypatch):
    env.set_config(llm_model=QWEN4, thinking={"enabled": False})
    p = env.post().payload
    assert p["thinking_budget"] == 1500 and p["max_tokens"] == 28000
    assert (p["temperature"], p["top_p"], p["frequency_penalty"]) == (0.7, 0.9, 1.1)
    plain = env.post(think=False).payload
    assert plain["chat_template_kwargs"] == {"enable_thinking": False} and "thinking_budget" not in plain


def test_budget_comes_from_config_and_is_clamped(env):
    # think.thinking_budget (#651's setting) is still read when thinking.uses.think.budget is not set.
    for value, want in ((3000, 3000), (99999, 32000), (10, 256), ("2000", 2000), ("lots", 16000), (True, 16000)):
        env.set_config(llm_model=QWEN4, think={"thinking_budget": value})
        assert env.post().payload["thinking_budget"] == want, value
    env.set_config(llm_model=QWEN4, think={"thinking_budget": 3000},
                   thinking={"uses": {"think": {"budget": 9000}}})
    assert env.post().payload["thinking_budget"] == 9000
    # The kill-switch path's own clamp, with the shared 32,000 ceiling.
    assert chat._think_budget({}) == 1500
    assert chat._think_budget({"think": "high"}) == 1500
    assert chat._think_budget({"think": {"thinking_budget": 99999}}) == 32000


def test_reasoning_with_no_answer_asks_again_and_never_shows_the_reasoning_as_the_answer(env):
    env.state.replies = [(REASONING, []), ([], [])]
    out = env.post(calls=2)
    head = "<thinking>\n" + "".join(REASONING) + "\n</thinking>\n### FINAL ANSWER:\n"
    assert out.text.startswith(head)
    assert "empty reply" in out.text[len(head):], "the second call was empty too"
    second = out.payloads[1]
    assert second["chat_template_kwargs"] == {"enable_thinking": False}
    assert "thinking_budget" not in second and second["max_tokens"] == 28000
    assert "".join(REASONING) in _system(second) and "[END NOTES]" in _system(second)


@pytest.mark.parametrize("stream", [True, False])
def test_an_empty_answer_after_thinking_is_recovered_by_the_second_call(env, stream):
    env.state.replies = [(REASONING, []), ([], ANSWER)]
    out = env.post(stream=stream, calls=2)
    if stream:
        assert out.text == ("<thinking>\n" + "".join(REASONING) + "\n</thinking>\n### FINAL ANSWER:\n"
                            + "".join(ANSWER))
    else:
        assert out.text == "".join(ANSWER), "the reasoning is never returned as the answer"


def test_an_answer_with_no_reasoning_is_sent_as_is(env):
    env.state.reasoning = []
    assert env.post().text == "".join(ANSWER)


def test_non_stream_qwen4_sends_the_budget_and_returns_the_answer(env):
    out = env.post(stream=False)
    assert out.payload["chat_template_kwargs"] == {"enable_thinking": True}
    assert out.payload["thinking_budget"] == 16000
    assert chat._REASON_SCAFFOLD not in _system(out.payload)
    assert out.text == "".join(ANSWER)


def test_no_think_and_cloud_keep_the_scaffold(env):
    env.state.extras = {"no_think": True}
    p = env.post().payload
    assert _system(p).endswith(chat._REASON_SCAFFOLD) and "thinking_budget" not in p
    assert chat._native_think_budget(QWEN4, {}, on_cloud=True) is None
    assert chat._native_think_budget(None, {}, on_cloud=False) is None
    env.state.extras = {}
    assert chat._native_think_budget("org/qwen4-something", {}, on_cloud=False) == 1500
