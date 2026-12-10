"""What /api/chat sends to the model server, per model and per kind of request
(docs/QWEN4-LIMITS-DESIGN.md, tests section).

Every model the thinking plan does not apply to (Qwen3.6, a cloud entry, a no_think
model, the kill switch) must send byte for byte what main sent before the plan
existed. `tests/fixtures/thinking_payload_main.json` was recorded from main @ 8fcfdbb
with this same harness (CODEC_THINKING_FIXTURE_WRITE=1); the payloads are compared
as serialized JSON (key order included), the messages by role and by whether the
Think scaffold ends the system prompt, so a system prompt rewrite does not break
the pin.

The model server is a fake `requests.post` (no socket opened); every ~/.codec read
is a fake or in tmp_path.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import codec_chat_pipeline
import codec_dashboard  # noqa: F401  (the chat's system prompt is imported from it per request)
import routes.chat as chat

QWEN4 = "lmstudio-community/Qwen4-35B-A3B-MLX-4bit"
QWEN36 = "mlx-community/Qwen3.6-35B-A3B-4bit"
FIXTURE = Path(__file__).parent / "fixtures" / "thinking_payload_main.json"
REASONING = ["Compare the decimals: ", "9.11 vs 9.90. ", "9.90 is larger."]
ANSWER = ["No. ", "9.9 is bigger than 9.11."]


def _sse(delta):
    return "data: " + json.dumps({"choices": [{"delta": delta}]})


@pytest.fixture
def env(tmp_path, monkeypatch):
    import codec_cloud_models
    import codec_config
    import codec_daybreak
    import codec_models
    import codec_observer
    import codec_standing_rules
    import codec_usage
    import requests
    import routes.prompts as prompts

    st = SimpleNamespace(payloads=[], reasoning=list(REASONING), answer=list(ANSWER),
                         extras={}, cloud=False, replies=None)
    cfg_path = tmp_path / "config.json"

    def set_config(**cfg):
        cfg_path.write_text(json.dumps({"llm_base_url": "http://localhost:8083/v1", **cfg}))
    set_config(llm_model=QWEN4)
    monkeypatch.setattr(codec_config, "CONFIG_PATH", str(cfg_path))
    monkeypatch.setattr(codec_models, "ensure_llm_available", lambda *a, **k: None)
    monkeypatch.setattr(codec_models, "model_extras", lambda *a, **k: dict(st.extras))
    monkeypatch.setattr(codec_cloud_models, "active_entry",
                        lambda *a, **k: ({"id": QWEN4} if st.cloud else None))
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
    monkeypatch.delenv("THINKING_PLAN_ENABLED", raising=False)

    class FakeResp:
        status_code = 200
        text = ""

        def __init__(self, reasoning, answer):
            self.reasoning, self.answer = reasoning, answer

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
        if st.replies:   # one (reasoning, answer) pair per call, in order
            reasoning, answer = st.replies.pop(0)
            return FakeResp(reasoning, answer)
        return FakeResp(st.reasoning, st.answer)
    monkeypatch.setattr(requests, "post", fake_post)

    app = FastAPI()
    app.include_router(chat.router)
    client = TestClient(app)

    def post(body, stream=True):
        st.payloads.clear()
        req = {"messages": [{"role": "user", "content": "Is 9.11 bigger than 9.9?"}],
               "stream": stream, "web": False, **body}
        r = client.post("/api/chat", json=req)
        assert r.status_code == 200, r.text
        if stream:
            frames = [json.loads(ln[6:]) for ln in r.text.splitlines()
                      if ln.startswith("data: ") and ln != "data: [DONE]"]
            assert not any("error" in f for f in frames), frames
            text = "".join(f["token"] for f in frames if "token" in f)
        else:
            text = r.json()["response"]
        return SimpleNamespace(text=text, payloads=list(st.payloads))

    return SimpleNamespace(post=post, set_config=set_config, state=st, monkeypatch=monkeypatch)


def _record(payloads):
    """What the pin compares: each payload but its messages, serialized in order,
    plus the message roles and whether the Think scaffold ends the system prompt."""
    out = []
    for p in payloads:
        msgs = p["messages"]
        out.append({
            "payload": json.dumps({k: v for k, v in p.items() if k != "messages"}),
            "roles": [m["role"] for m in msgs],
            "scaffold": bool(msgs and msgs[0]["role"] == "system"
                             and msgs[0]["content"].endswith(chat._REASON_SCAFFOLD)),
        })
    return out


# Models the plan does not apply to: they must send what main sent.
MODELS = {
    "qwen36": dict(config=dict(llm_model=QWEN36)),
    "qwen36_llm_kwargs": dict(config=dict(llm_model=QWEN36, llm_kwargs={"top_k": 40, "top_p": 0.5})),
    "qwen36_model_sampling": dict(config=dict(llm_model=QWEN36), extras={"sampling": {"repetition_penalty": 1.2}}),
    "qwen4_cloud": dict(config=dict(llm_model=QWEN4), cloud=True),
    "qwen4_no_think": dict(config=dict(llm_model=QWEN4), extras={"no_think": True}),
    "qwen4_kill_config": dict(config=dict(llm_model=QWEN4, thinking={"enabled": False})),
    "qwen4_kill_env": dict(config=dict(llm_model=QWEN4), env="false"),
}
BODIES = {
    "no_thinking_field": {},
    "page_plain": {"thinking": False, "show_thoughts": False, "reason_scaffold": False},
    "page_think": {"thinking": False, "show_thoughts": False, "reason_scaffold": True},
    "page_thoughts": {"thinking": False, "show_thoughts": True, "reason_scaffold": False},
}
CASES = [(m, b, s) for m in MODELS for b in BODIES for s in (True, False)]


def _run(env, model, body, stream):
    spec = MODELS[model]
    env.set_config(**spec["config"])
    env.state.extras = dict(spec.get("extras", {}))
    env.state.cloud = spec.get("cloud", False)
    if spec.get("env"):
        env.monkeypatch.setenv("THINKING_PLAN_ENABLED", spec["env"])
    else:
        env.monkeypatch.delenv("THINKING_PLAN_ENABLED", raising=False)
    return env.post(BODIES[body], stream=stream)


def _key(model, body, stream):
    return f"{model}/{body}/{'stream' if stream else 'json'}"


def test_write_main_fixture(env):
    """Records the fixture; runs only with CODEC_THINKING_FIXTURE_WRITE=1 (on main)."""
    if os.environ.get("CODEC_THINKING_FIXTURE_WRITE") != "1":
        pytest.skip("fixture is written only on main, by hand")
    data = {_key(m, b, s): _record(_run(env, m, b, s).payloads) for m, b, s in CASES}
    FIXTURE.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")


@pytest.mark.parametrize("model,body,stream", CASES, ids=[_key(*c) for c in CASES])
def test_models_outside_the_plan_send_what_main_sent(env, model, body, stream):
    want = json.loads(FIXTURE.read_text())[_key(model, body, stream)]
    assert _record(_run(env, model, body, stream).payloads) == want


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("body", [{}, {"thinking": True}])
def test_qwen4_caller_without_a_budget_now_gets_the_chat_budget(env, stream, body):
    """A client that sends no thinking field (a script, curl) used to get thinking with
    no budget at all; it now gets the chat use's budget."""
    env.set_config(llm_model=QWEN4)
    p = env.post(body, stream=stream).payloads[0]
    assert p["chat_template_kwargs"] == {"enable_thinking": True}
    assert p["thinking_budget"] == 4000 and p["max_tokens"] == 4000 + 28000
    assert p["stream"] is True, "stream:false is streamed internally so the loop check runs"


def test_qwen4_chat_settings_are_read_per_request(env):
    env.set_config(llm_model=QWEN4, chat={"max_tokens": 9000},
                   thinking={"uses": {"chat": {"budget": 0}}})
    p = env.post({}).payloads[0]
    assert p["chat_template_kwargs"] == {"enable_thinking": False} and "thinking_budget" not in p
    assert p["max_tokens"] == 9000
    assert (p["temperature"], p["top_p"], p["presence_penalty"]) == (0.7, 0.8, 1.5), "answer sampling"
    env.set_config(llm_model=QWEN4, thinking={"uses": {"chat": {"budget": 2500, "answer_tokens": 5000}}})
    p = env.post({}).payloads[0]
    assert (p["thinking_budget"], p["max_tokens"]) == (2500, 7500)
