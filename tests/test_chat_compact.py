"""A long chat goes on from a handover (codec_chat_compact, docs/CHAT-CONTEXT-WINDOW-DESIGN.md).

The model is a fake that records what it was sent. The chat is made up; one window of 4,000
estimated tokens keeps it small."""
from __future__ import annotations

import copy
import json

import pytest

import codec_chat_compact as cc
import codec_chat_summary
import routes.chat as chat
import routes.qchat as qchat
from test_chat_prompt_budget import api  # noqa: F401  (POST /api/chat in process)

WINDOW = 4000
LLM = {"base_url": "http://localhost:8083/v1", "model": "m", "api_key": ""}


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    cc.clear()
    monkeypatch.setattr(codec_chat_summary, "voice_session_open", lambda: False)


def talk(turns: int, size: int = 700) -> list:
    out = []
    for i in range(turns):
        out += [{"role": "user", "content": f"Question {i}: " + "word " * (size // 5)},
                {"role": "assistant", "content": f"Answer {i}: " + "word " * (size // 5)}]
    return out


def finish(history: list, reply: str = "Fine.", config=None, **kw) -> cc.Turn:
    turn = cc.Turn(history, WINDOW, config or {}, estimate=chat.estimate_prompt_tokens, **kw)
    turn.sent = [{"role": "system", "content": "SYSTEM"}] + history
    turn.finish(reply)
    return turn


def write(history: list, monkeypatch, answer="1. What the user wants: tiles.", window=WINDOW):
    seen = []

    def complete(messages, llm, max_tokens, whole=False, extra=None):
        seen.append((copy.deepcopy(messages), max_tokens, whole))
        return answer

    monkeypatch.setattr(codec_chat_summary, "_complete", complete)
    out = cc.write(history, window, LLM, fit=chat._fit_prompt_budget, estimate=chat.estimate_prompt_tokens)
    return out, seen



@pytest.mark.parametrize("thinking", [True, False])
def test_the_handover_keeps_the_chats_thinking_mode_with_no_thinking(thinking, monkeypatch):
    """Another mode changes the prompt's first line on Qwen4, and the engine reads the whole chat again."""
    import codec_llm
    asked, history = {}, talk(3) + [{"role": "user", "content": "Go on"}]
    monkeypatch.setattr(codec_chat_summary, "voice_session_open", lambda: False)
    monkeypatch.setattr(codec_llm, "stream", lambda messages, **kw: asked.update(kw) or iter(["1. Tiles."]))
    turn = cc.Turn(history, WINDOW, {}, estimate=chat.estimate_prompt_tokens)
    turn.sent, turn.thinking = history, thinking
    turn.finish("Fine.")
    out = cc.write(history + [{"role": "assistant", "content": "Fine."}], WINDOW, LLM,
                   fit=chat._fit_prompt_budget, estimate=chat.estimate_prompt_tokens)
    assert out["ok"] is True and asked["enable_thinking"] is thinking
    assert asked["extra_kwargs"] == ({"thinking_token_budget": 0} if thinking else None)


# ── When it is time ──────────────────────────────────────────────────────────

def test_due_at_four_fifths_of_the_window_and_not_before():
    small, big = talk(5) + [{"role": "user", "content": "And now?"}], talk(9) + [{"role": "user", "content": "And now?"}]
    assert finish(small).frame["due"] is False
    frame = finish(big).frame
    assert frame["due"] is True and frame["window"] == WINDOW and frame["used"] >= WINDOW * 0.8


def test_the_servers_own_count_wins_when_it_is_higher():
    turn = cc.Turn(talk(6) + [{"role": "user", "content": "Go on"}], WINDOW, {}, estimate=chat.estimate_prompt_tokens)
    turn.sent, turn.prompt_tokens = turn.chat, 3900
    turn.finish("Fine.")
    assert turn.frame["used"] >= 3900 and turn.frame["due"] is True


@pytest.mark.parametrize("config, due", [({"chat_compact": {"enabled": False}}, False), ({"chat_compact": {"at_percent": 60}}, True),
                                         ({"chat_compact": {"at_percent": 90}}, False), ({"chat_compact": "odd"}, False)])
def test_the_settings_decide(config, due):
    history = talk(7) + [{"role": "user", "content": "And now?"}]       # about 73 % of the window
    assert finish(history, config=config).frame["due"] is due


def test_not_for_a_persona_model_nor_during_a_call_nor_without_a_window(monkeypatch):
    history = talk(12) + [{"role": "user", "content": "And now?"}]
    assert finish(history).frame["due"] is True
    assert finish(history, persona=True).frame["due"] is False
    turn = cc.Turn(history, 0, {}, estimate=chat.estimate_prompt_tokens)
    turn.finish("Fine.")
    assert turn.frame["due"] is False
    monkeypatch.setattr(codec_chat_summary, "voice_session_open", lambda: True)
    assert finish(history).frame["due"] is False


def test_one_huge_message_is_not_a_reason_to_compact():
    """The last turn is always kept word for word, so a handover would free nothing."""
    assert finish([{"role": "user", "content": "word " * 3000}]).frame["due"] is False


# ── The handover ─────────────────────────────────────────────────────────────

def test_it_goes_on_from_the_prompt_the_engine_has_just_read(monkeypatch):
    history = talk(9) + [{"role": "user", "content": "And now?"}]
    turn = finish(history, "Blue tiles, 41.80 euros.")
    out, seen = write(history + [{"role": "assistant", "content": "Blue tiles, 41.80 euros."}], monkeypatch)
    (sent, _, whole), = seen
    assert sent[:-2] == turn.sent and sent[-2]["content"] == "Blue tiles, 41.80 euros."
    assert "Write the handover" in sent[-1]["content"] and whole is True, "a cut-off handover counts as none"
    assert out["ok"] and cc.is_handover_message({"role": "user", "content": out["content"]})
    assert "What the user wants: tiles." in out["content"] and out["tokens"] < WINDOW // 4


def test_a_chat_it_does_not_remember_is_fitted_to_the_window(monkeypatch):
    out, seen = write(talk(30), monkeypatch)
    assert out["ok"] and chat.estimate_prompt_tokens(seen[0][0]) <= WINDOW


@pytest.mark.parametrize("answer, reason", [("", "failed"), ("[SKILL:web_search:tiles]", "failed"), ("word " * 2000, "long")])
def test_a_bad_answer_changes_nothing(monkeypatch, answer, reason):
    out, _ = write(talk(9), monkeypatch, answer)
    assert out == {"ok": False, "reason": reason}


def test_it_waits_for_a_call_and_for_something_to_replace(monkeypatch):
    assert write(talk(1), monkeypatch)[0]["reason"] == "short"
    assert write([], monkeypatch)[0]["reason"] == "short"
    assert write(talk(3)[:-1], monkeypatch)[0]["reason"] == "short", "a chat that waits for an answer"
    monkeypatch.setattr(codec_chat_summary, "voice_session_open", lambda: True)
    out, seen = write(talk(9), monkeypatch)
    assert out["reason"] == "voice" and not seen


def test_a_second_handover_is_told_to_carry_the_first_over(monkeypatch):
    first = {"role": "user", "content": cc.handover_message("Decisions: the blue door.")}
    out, seen = write([first] + talk(9), monkeypatch)
    sent = seen[0][0]
    assert out["ok"] and any("the blue door" in m["content"] for m in sent), "the first one is in what the model reads"
    assert "earlier handover, carry over everything in it that still holds" in sent[-1]["content"]


# ── The prompt afterwards ────────────────────────────────────────────────────

def test_the_handover_is_never_left_out_of_a_prompt():
    first = {"role": "user", "content": cc.handover_message("Decisions: the blue door.")}
    messages = [{"role": "system", "content": "SYSTEM"}, first] + talk(30) + [{"role": "user", "content": "Which door?"}]
    sent, trim = chat._fit_prompt_budget(messages, WINDOW)
    assert sent[1] == first and trim["dropped"] > 0 and chat.estimate_prompt_tokens(sent) <= WINDOW
    notes = {"role": "system", "content": codec_chat_summary.NOTES_START + ")\nnotes"}
    kept = notes if codec_chat_summary.is_notes_message(notes) else {"role": "user", "content": notes["content"]}
    sent, _ = chat._fit_prompt_budget([messages[0], first, kept] + messages[2:], WINDOW)
    assert sent[1] == first and sent[2] == kept


def test_notes_on_left_out_turns_never_cover_the_handover():
    first = {"role": "user", "content": cc.handover_message("Decisions: the blue door.")}
    messages = [{"role": "system", "content": "S"}, first] + talk(3) + [{"role": "user", "content": "Which door?"}]
    start, _ = codec_chat_summary._bounds(messages)
    assert start == 2


def test_a_new_file_makes_room_when_the_model_could_not_take_it_all():
    doc = "\n\n[DOCUMENT: big.txt]\n" + "word " * 3500 + "\n[END DOCUMENT]"
    messages = [{"role": "system", "content": "S"}] + talk(4) + [{"role": "user", "content": "Read this" + doc}]
    loose, _ = chat._fit_prompt_budget(copy.deepcopy(messages), WINDOW)
    tight, _ = chat._fit_prompt_budget(copy.deepcopy(messages), WINDOW, most=6000)
    assert chat.estimate_prompt_tokens(loose) > 6000 >= chat.estimate_prompt_tokens(tight)


# ── The routes ───────────────────────────────────────────────────────────────

def test_the_chat_says_how_full_it_is_on_both_paths(api):  # noqa: F811
    history = talk(9) + [{"role": "user", "content": "And now?"}]
    for stream in (True, False):
        turn = api(history, stream=stream, chat_prompt_token_budget=WINDOW)
        (frame,) = [f["context"] for f in turn.frames if "context" in f]
        assert frame["window"] == WINDOW and frame["due"] is True and frame["used"] >= WINDOW * 0.8


def test_numbers_and_chinese_count_for_more():
    est = chat.estimate_prompt_tokens
    assert est([{"content": "1" * 350}]) == 354 and est([{"content": "x" * 350}]) == 104
    assert est([{"content": "厨" * 170}]) == 104


@pytest.fixture
def routes_client(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import codec_config
    import codec_models
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"llm_base_url": "http://localhost:8083/v1", "llm_model": "m", "chat_prompt_token_budget": WINDOW}))
    monkeypatch.setattr(codec_config, "CONFIG_PATH", str(cfg))
    monkeypatch.setattr(codec_config, "get_llm_api_key", lambda: "")
    monkeypatch.setattr(codec_models, "context_limit", lambda *a, **k: None)
    monkeypatch.setattr(qchat, "QCHAT_DB", str(tmp_path / "qchat.db"))
    monkeypatch.setattr(qchat, "_qchat_conn", None)
    events = []
    monkeypatch.setattr(chat, "log_event", lambda *a, **k: events.append((a, k)))
    app = FastAPI()
    app.include_router(chat.router)
    app.include_router(qchat.router)
    client = TestClient(app)
    client.cfg, client.events = cfg, events
    yield client
    if qchat._qchat_conn is not None:
        qchat._qchat_conn.close()
    monkeypatch.setattr(qchat, "_qchat_conn", None)


def test_the_compact_route(routes_client, monkeypatch):
    monkeypatch.setattr(codec_chat_summary, "_complete", lambda *a, **k: "Decisions: the blue door.")
    r = routes_client.post("/api/chat/compact", json={"messages": talk(9), "auto": True}).json()
    assert r["ok"] and "the blue door" in r["content"] and r["window"] == WINDOW
    (args, kw), = routes_client.events
    assert args[0] == "chat_compacted" and "blue door" not in json.dumps([args, kw]), "counts only in the audit"
    assert routes_client.post("/api/chat/compact", json={}).status_code == 400
    routes_client.cfg.write_text(json.dumps({"chat_compact": {"enabled": False}}))
    assert routes_client.post("/api/chat/compact", json={"messages": talk(9), "auto": True}).json() == {"ok": False, "reason": "off"}
    assert routes_client.post("/api/chat/compact", json={"messages": talk(9)}).json()["ok"], "by hand it still works"


def test_the_context_route(routes_client):
    d = routes_client.get("/api/chat/context").json()
    assert d["window"] == WINDOW and d["compact"] == {"enabled": True, "at_percent": 80} and d["choices"]


# ── The row in the chat ──────────────────────────────────────────────────────

def test_the_row_is_saved_shown_exported_edited_and_not_searched(routes_client):
    row = {"role": "user", "content": cc.handover_message("Decisions: the zebra door."), "source": "handover"}
    save = lambda **b: routes_client.post("/api/qchat/save", json={"session_id": "s1", "title": "Doors", **b})  # noqa: E731
    save(messages=[{"role": "user", "content": "Hi", "source": "voice"}, {"role": "assistant", "content": "Hello", "source": "handover"}, row])
    got = routes_client.get("/api/qchat/session/s1").json()
    assert [m.get("source") for m in got] == [None, None, "handover"], "the page may name no other source"
    assert "**Handover written by CODEC**" in routes_client.get("/api/qchat/session/s1/export").text
    assert routes_client.get("/api/qchat/search?q=zebra").json() == []
    assert qchat.voice_context_rows("s1") == [("user", "Hi"), ("assistant", "Hello")]
    edit = lambda sid, c: routes_client.put(f"/api/qchat/session/{sid}/handover", json={"content": c})  # noqa: E731
    assert edit("s1", cc.handover_message("Decisions: the red door.")).json() == {"ok": True}
    assert "the red door" in routes_client.get("/api/qchat/session/s1").json()[2]["content"]
    assert edit("s1", " ").status_code == 400 and edit("nope", "x").status_code == 404
    save(messages=[], discard_from=1)
    assert len(routes_client.get("/api/qchat/session/s1").json()) == 1, "editing above the line drops it with the rest"
    assert edit("s1", "x").status_code == 404
