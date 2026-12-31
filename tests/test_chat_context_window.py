"""How much of a chat goes to each model (codec_chat_window, docs/CHAT-CONTEXT-WINDOW-DESIGN.md).

Made-up models: a local one whose engine states 131,072 tokens in GET /v1/models, a cloud one
with `context_tokens` on its entry, and models nobody states a limit for."""
from __future__ import annotations

import io
import json
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import codec_chat_window as cw
import codec_models
import routes.config as rc

LOCAL, CLOUD, PLAIN = "acme/local-35b", "acme/cloud-1m", "acme/cloud-unknown"


def config(**extra):
    return {"llm_base_url": "http://localhost:8083/v1", "llm_model": LOCAL, "extra_models": [
        {"id": CLOUD, "label": "Cloud", "base_url": "https://api.example.com/v1", "context_tokens": 1_048_576,
         "price_in_per_m": 0.5, "price_out_per_m": 1.0},
        {"id": PLAIN, "label": "Plain", "base_url": "https://api.example.org/v1"}], **extra}


@pytest.fixture(autouse=True)
def engine(monkeypatch):
    """The engine's /v1/models: `state` holds what it says and counts the questions."""
    state = {"limit": 131_072, "asked": 0}
    monkeypatch.setattr(codec_models, "_context_seen", {})

    def opened(url, timeout=None):
        assert url == "http://localhost:8083/v1/models" and timeout
        state["asked"] += 1
        if state["limit"] is None:
            raise OSError("down")
        return io.BytesIO(json.dumps({"data": [{"id": LOCAL, "max_model_len": state["limit"]}]}).encode())

    monkeypatch.setattr(codec_models.urllib.request, "urlopen", opened)
    monkeypatch.setattr(cw.codec_portable, "WINDOWS", False)
    return state


def test_auto_is_what_the_local_engine_can_take_less_thinking_room(engine):
    assert cw.window(config(), LOCAL) == 80_000
    assert cw.window(config(), LOCAL) == 80_000 and engine["asked"] == 1, "the engine is asked once, then remembered"


def test_auto_without_a_stated_limit_and_for_the_cloud(engine):
    engine["limit"] = None
    assert cw.window(config(), LOCAL) == 12_000, "an engine that says nothing keeps the old number"
    assert cw.window(config(), CLOUD) == 32_000, "every token of a cloud message is billed"
    assert cw.window(config(), PLAIN) == 32_000
    assert cw.window(None, "x") == cw.window({}, "x") == 12_000


def test_an_engine_that_was_down_is_asked_again_and_a_known_limit_stands(engine, monkeypatch):
    now = [time.monotonic()]
    monkeypatch.setattr(codec_models.time, "monotonic", lambda: now[0])
    engine["limit"] = None
    assert cw.window(config(), LOCAL) == 12_000 and cw.window(config(), LOCAL) == 12_000 and engine["asked"] == 1
    engine["limit"] = 131_072
    now[0] += 31
    assert cw.window(config(), LOCAL) == 80_000
    engine["limit"] = None
    now[0] += 601
    assert cw.window(config(), LOCAL) == 80_000, "a model that sleeps or loads keeps its number"


@pytest.mark.parametrize("stored, model, want", [
    ({"chat_context": {LOCAL: 64_000}}, LOCAL, 64_000),
    ({"chat_context": {LOCAL: 64_000}, "chat_prompt_token_budget": 9_000}, LOCAL, 64_000),
    ({"chat_context": {LOCAL: 64_000}, "chat_prompt_token_budget": 9_000}, CLOUD, 9_000),
    ({"chat_context": {LOCAL: "auto"}, "chat_prompt_token_budget": 9_000}, LOCAL, 80_000),
    ({"chat_context": {LOCAL: 1_000_000}}, LOCAL, 84_211),            # more than the model can take
    ({"chat_context": {CLOUD: 512_000}}, CLOUD, 512_000),
    ({"chat_context": {PLAIN: 300_000}}, PLAIN, 300_000),             # no stated limit: his number stands
    ({"chat_context": {LOCAL: "lots"}}, LOCAL, 80_000),
    ({"chat_context": ["odd"]}, LOCAL, 80_000),
    ({"chat_context": {LOCAL: 0}}, LOCAL, 0),
    ({"chat_prompt_token_budget": 0}, LOCAL, 0)])
def test_the_order_choice_then_old_number_then_auto(stored, model, want):
    assert cw.window(config(**stored), model) == want


def test_a_smaller_model_after_a_switch_lowers_the_number_when_read(engine):
    cfg = config(chat_context={LOCAL: 80_000})
    engine["limit"] = 32_768
    assert cw.window(cfg, LOCAL) == int((32_768 - 8_192) * 0.85)


def test_the_choices_and_what_each_costs():
    local = cw.describe(config(), LOCAL)
    assert [c["tokens"] for c in local["choices"]] == [12_000, 32_000, 64_000, 80_000]
    assert local["choices"][-1] == {"tokens": 80_000, "first_read_s": 67}
    assert (local["window"], local["auto"], local["choice"], local["cloud"]) == (80_000, 80_000, None, False)
    cloud = cw.describe(config(chat_context={CLOUD: 64_000}), CLOUD)
    assert [c["tokens"] for c in cloud["choices"]] == [12_000, 32_000, 64_000, 80_000, 128_000, 256_000, 512_000, 864_000]
    assert cloud["choices"][1] == {"tokens": 32_000, "usd": 0.016} and cloud["choice"] == 64_000
    assert [c["tokens"] for c in cw.describe(config(), PLAIN)["choices"]][-1] == 128_000


def test_unknown_local_model_offers_little(engine):
    engine["limit"] = None
    assert [c["tokens"] for c in cw.describe(config(), LOCAL)["choices"]] == [12_000, 32_000]


def test_windows_own_model_keeps_its_number(monkeypatch):
    import codec_win_llm
    monkeypatch.setattr(cw.codec_portable, "WINDOWS", True)
    cfg = config(llm_base_url=codec_models.DEFAULT_BASE_URL)
    assert cw.window(cfg, LOCAL) == codec_win_llm.PROMPT_TOKENS


@pytest.fixture
def settings(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config()))
    monkeypatch.setattr(rc, "config_path", lambda: str(path))
    app = FastAPI()
    app.include_router(rc.router)
    return TestClient(app), path


def test_the_settings_route_saves_one_model_and_checks_the_number(settings):
    client, path = settings
    ok = client.put("/api/config", json={"chat_context": {LOCAL: 64_000}})
    assert ok.status_code == 200 and json.loads(path.read_text())["chat_context"] == {LOCAL: 64_000}
    client.put("/api/config", json={"chat_context": {CLOUD: "auto"}})
    assert json.loads(path.read_text())["chat_context"] == {LOCAL: 64_000, CLOUD: "auto"}, "the other model stays"
    for bad in (1_999, 1_048_577, 0, True, 64_000.5, "80000", None):
        assert client.put("/api/config", json={"chat_context": {LOCAL: bad}}).status_code == 422, bad
    for bad in ({"enabled": 1}, {"at_percent": 59}, {"at_percent": 91}):
        assert client.put("/api/config", json={"chat_compact": bad}).status_code == 422, bad
    assert client.put("/api/config", json={"chat_compact": {"enabled": False, "at_percent": 70}}).status_code == 200
    assert client.get("/api/config").json()["chat_compact"] == {"enabled": False, "at_percent": 70}
