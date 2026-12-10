"""The runaway-thinking loop check, the no-answer second call and their audit lines
(docs/QWEN4-LIMITS-DESIGN.md sections 4, 5 and 9), through codec_llm.stream / call
with a fake `requests.post` (no socket opened)."""
from __future__ import annotations

import json
import random
from types import SimpleNamespace

import pytest

import codec_audit
import codec_llm
import codec_thinking as ct

QWEN4 = "lmstudio-community/Qwen4-35B-A3B-MLX-4bit"
URL = "http://localhost:8083/v1"
MSGS = [{"role": "system", "content": "You are CODEC."}, {"role": "user", "content": "Why?"}]
INTRO = [f"Step {i}: the user asks why; consider cause number {i}. " for i in range(60)]
LOOP = ["Wait, let me reconsider whether the premise even holds here. "] * 400
ANSWER = ["Because ", "of the cause."]


def _varied(n, seed=7):
    rng = random.Random(seed)
    words = [f"{rng.choice('abcdefghijklmnop')}{rng.randrange(10 ** 6)}" for _ in range(n)]
    return [w + " " for w in words]


def _stall(n, seed=3):
    # Two words in random order: few distinct 6-word sequences, no exact 64-character repeat.
    rng = random.Random(seed)
    return [rng.choice(("hmm", "maybe")) + " " for _ in range(n)]


def _sse(delta):
    return ("data: " + json.dumps({"choices": [{"delta": delta}]})).encode()


@pytest.fixture
def fake(monkeypatch):
    import requests
    st = SimpleNamespace(payloads=[], replies=[], read=[], audit=[])

    class Resp:
        status_code = 200
        text = ""

        def __init__(self, reasoning, answer):
            self.reasoning, self.answer = reasoning, answer

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def iter_lines(self):
            n = 0
            for r in self.reasoning:
                n += 1
                st.read[-1] = n
                yield _sse({"reasoning": r})
            for a in self.answer:
                yield _sse({"content": a})
            yield b"data: [DONE]"

    def post(url, json=None, **kw):
        assert url == URL + "/chat/completions"
        st.payloads.append(json)
        st.read.append(0)
        reasoning, answer = st.replies.pop(0)
        return Resp(reasoning, answer)

    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(codec_audit, "log_event",
                        lambda event, source, message="", extra=None, **kw:
                        st.audit.append(dict(event=event, source=source, extra=extra, **kw)))
    monkeypatch.delenv("THINKING_PLAN_ENABLED", raising=False)
    return st


def _plan(use="chat", cfg=None):
    return ct.plan(use, QWEN4, cfg or {}, answer_tokens=1000)


def _run(plan, **kw):
    out = list(codec_llm.stream(MSGS, base_url=URL, model=QWEN4, max_tokens=28000,
                                thinking=plan, **kw))
    return "".join(x for x in out if isinstance(x, str)), out


def test_looping_reasoning_is_cut_and_answered_with_thinking_off_from_notes(fake):
    fake.replies = [(INTRO + LOOP, []), ([], ANSWER)]
    text, _ = _run(_plan())
    assert text == "".join(ANSWER)
    assert len(fake.payloads) == 2
    assert fake.read[0] < len(INTRO + LOOP), "the first stream was closed early"
    first, second = fake.payloads
    assert first["chat_template_kwargs"] == {"enable_thinking": True} and first["thinking_budget"] == 4000
    assert second["chat_template_kwargs"] == {"enable_thinking": False}
    assert "thinking_budget" not in second and second["max_tokens"] == 1000
    assert (second["temperature"], second["top_p"], second["presence_penalty"]) == (0.7, 0.8, 1.5)
    system = second["messages"][0]["content"]
    assert system.startswith("You are CODEC.") and "cut because it was going in circles" in system
    assert "consider cause number 59" in system and "[END NOTES]" in system
    assert system.count("Wait, let me reconsider") < 5, "the notes stop where the loop began"
    assert [m["role"] for m in second["messages"]] == ["system", "user"]
    (line,) = fake.audit
    assert line["event"] == "thinking_loop_cut" and line["source"] == "codec-thinking"
    assert line["level"] == "warning"
    assert line["extra"]["signal"] == "repeat" and line["extra"]["use"] == "chat"
    assert line["extra"]["budget"] == 4000 and 0 < line["extra"]["reasoning_tokens"] < len(INTRO + LOOP)


def test_a_cut_says_so_at_the_end_of_the_shown_reasoning(fake):
    fake.replies = [(INTRO + LOOP, []), ([], ANSWER)]
    text, _ = _run(_plan(), inline_reasoning=True)
    reasoning, answer = text.split("</think>")
    assert reasoning.startswith("<think>") and reasoning.endswith(ct.LOOP_LINE)
    assert answer == "".join(ANSWER)


def test_paraphrase_stall_is_cut(fake):
    fake.replies = [(INTRO + _stall(4000), []), ([], ANSWER)]
    text, _ = _run(_plan())
    assert text == "".join(ANSWER) and len(fake.payloads) == 2
    assert fake.audit[0]["extra"]["signal"] == "stall"
    assert ct.STALL_MIN_TOKENS <= fake.audit[0]["extra"]["reasoning_tokens"] < 4000 + len(INTRO)


def test_long_varied_reasoning_is_not_cut(fake):
    """Positive control: 6,000 varied reasoning tokens, then the answer, one call."""
    fake.replies = [(_varied(6000), ANSWER)]
    text, _ = _run(_plan())
    assert text == "".join(ANSWER) and len(fake.payloads) == 1 and fake.audit == []


def test_loop_check_off_by_setting(fake):
    fake.replies = [(INTRO + LOOP, ANSWER)]
    text, _ = _run(_plan(cfg={"thinking": {"loop_check": False}}))
    assert text == "".join(ANSWER) and len(fake.payloads) == 1


@pytest.mark.parametrize("recovered", [True, False])
def test_no_answer_after_thinking_gets_one_second_call(fake, recovered):
    fake.replies = [(INTRO, []), ([], ANSWER if recovered else [])]
    text, items = _run(_plan(), error_sentinel=True)
    assert text == ("".join(ANSWER) if recovered else "")
    assert len(fake.payloads) == 2
    assert "ended before you answered" in fake.payloads[1]["messages"][0]["content"]
    (line,) = fake.audit
    assert line["event"] == "thinking_no_answer"
    assert line["extra"] == {"use": "chat", "reasoning_tokens": len(INTRO), "budget": 4000,
                             "max_tokens": 5000, "recovered": recovered}


def test_finish_length_inside_thinking_is_held_for_the_second_call(fake, monkeypatch):
    import requests
    real = requests.post

    def post(url, json=None, **kw):
        resp = real(url, json=json, **kw)
        lines = resp.iter_lines

        def iter_lines():
            for ln in lines():
                if ln == b"data: [DONE]" and len(fake.payloads) == 1:
                    yield ("data: " + json_mod.dumps({"choices": [{"delta": {}, "finish_reason": "length"}]})).encode()
                yield ln
        resp.iter_lines = iter_lines
        return resp
    json_mod = json
    monkeypatch.setattr(requests, "post", post)
    fake.replies = [(INTRO, []), ([], ANSWER)]
    _, items = _run(_plan(), error_sentinel=True)
    assert codec_llm.FINISH_LENGTH not in items, "the second call answered"


def test_call_with_a_plan_returns_the_answer_never_the_reasoning(fake):
    fake.replies = [(INTRO, ANSWER)]
    usage = {}
    assert codec_llm.call(MSGS, base_url=URL, model=QWEN4, thinking=_plan(), usage_out=usage) == "".join(ANSWER)
    assert fake.payloads[0]["stream"] is True and fake.payloads[0]["thinking_budget"] == 4000
    fake.replies = [(INTRO, []), ([], [])]
    assert codec_llm.call(MSGS, base_url=URL, model=QWEN4, thinking=_plan()) == ""
    fake.replies = [(INTRO, []), ([], [])]
    with pytest.raises(codec_llm.LLMError):
        codec_llm.call(MSGS, base_url=URL, model=QWEN4, thinking=_plan(), raise_on_error=True)
    fake.replies = [(INTRO + LOOP, []), ([], ANSWER)]
    assert codec_llm.call(MSGS, base_url=URL, model=QWEN4, thinking=_plan()) == "".join(ANSWER)


def test_call_with_a_plan_stops_at_its_deadline(fake, monkeypatch):
    clock = iter(range(0, 10 ** 6, 100))
    monkeypatch.setattr(codec_llm.time, "monotonic", lambda: next(clock))
    fake.replies = [(INTRO, ANSWER)]
    with pytest.raises(codec_llm.LLMError, match="no complete reply"):
        codec_llm.call(MSGS, base_url=URL, model=QWEN4, thinking=_plan(), timeout=1,
                       raise_on_error=True)


def test_a_cloud_route_ignores_the_plan(fake, monkeypatch):
    route = SimpleNamespace(model="cloud-model", api_key="k", blocked=None, first_reply_s=30,
                            kwargs=lambda extra: extra, shape=lambda payload, stream: None,
                            record=lambda *a, **k: None)
    monkeypatch.setattr(codec_llm, "_preflight", lambda base_url, model: (None, route))
    fake.replies = [(INTRO, ANSWER)]
    text, _ = _run(_plan())
    p = fake.payloads[0]
    assert text == "".join(ANSWER)
    assert p["chat_template_kwargs"] == {"enable_thinking": False} and "thinking_budget" not in p
    assert p["max_tokens"] == 28000 and p["temperature"] == 0.7


def test_audit_lines_round_trip_metadata_only(tmp_path, monkeypatch):
    monkeypatch.setattr(codec_audit, "_AUDIT_LOG", tmp_path / "audit.log")
    w = ct.Watch(_plan())
    for d in INTRO + LOOP:
        if w.reasoning(d):
            break
    ct.audit_loop_cut(w)
    ct.audit_no_answer(w, recovered=False)
    lines = [json.loads(x) for x in (tmp_path / "audit.log").read_text().splitlines()]
    assert [x["event"] for x in lines] == ["thinking_loop_cut", "thinking_no_answer"]
    for x in lines:
        assert x["source"] == "codec-thinking" and x["level"] == "warning" and x["outcome"] == "warning"
        assert "reconsider" not in json.dumps(x) and "cause number" not in json.dumps(x)
    assert {k: lines[0]["extra"][k] for k in ("use", "signal", "budget")} == \
        {"use": "chat", "signal": "repeat", "budget": 4000}
    assert set(lines[1]["extra"]) >= {"use", "reasoning_tokens", "budget", "max_tokens", "recovered"}


def test_notes_excerpts_are_bounded_and_cut_on_a_sentence():
    w = ct.Watch(_plan())
    long = [f"Sentence {i} about the problem. " for i in range(600)]
    for d in long:
        w.reasoning(d)
    notes = w.notes()
    assert len(notes) <= ct.NOTES_MAX_CHARS and notes.startswith("Sentence ")
    assert notes.endswith("Sentence 599 about the problem.")
    assert ct.with_notes([{"role": "user", "content": "q"}], "n", "loop")[0]["role"] == "system"
    assert "Answer the user now, directly." in ct.with_notes(MSGS, " ", "no_answer")[0]["content"]
