"""A public model address of the owner's own (docs/WINDOWS-PORT-DESIGN.md, stage 1).

The first Windows laptop has no model of its own: chat goes to a public OpenAI-compatible address with
a key, or to Ollama. The addresses here are made-up names that all lead to one small server on
127.0.0.1, so requests and httpx are the real ones and nothing leaves the computer. Keys are made up.
"""
from __future__ import annotations

import asyncio
import json
import logging
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
import requests

import codec_cloud_models
import codec_config
import codec_dpapi
import codec_keychain
import codec_llm
import codec_portable
import codec_setup
import codec_vision
import codec_win
from platform_twins import WINDOWS, windows_only
from test_thinking_payload import env  # noqa: F401  (the harness that runs the real /api/chat)

KEY = "sk-made-up-one"
OTHER_KEY = "sk-made-up-two"
ASK = [{"role": "user", "content": "hello"}]
MAC_WORDS = ("Mac", "Keychain", "Touch ID")
_REAL_POST = requests.post


def _choices(body, text="READY"):
    if body.get("stream"):
        return 200, "data: " + json.dumps({"choices": [{"delta": {"content": text}}]}) + "\n\ndata: [DONE]\n\n"
    return 200, json.dumps({"choices": [{"message": {"content": text}}]})


@pytest.fixture
def net(monkeypatch):
    """`answer(request)` gives (status, body) or (status, body, headers); `got` holds every request."""
    st = SimpleNamespace(got=[], answer=lambda r: _choices(r.body))

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            r = SimpleNamespace(host=self.headers["Host"].split(":")[0], path=self.path, raw=raw,
                                body=json.loads(raw), auth=self.headers.get("Authorization"))
            st.got.append(r)
            status, text, *more = st.answer(r)
            self.send_response(status)
            for k, v in (more[0] if more else {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(text.encode())

        def log_message(self, *a):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, args=(0.02,), daemon=True).start()
    st.port = httpd.server_address[1]
    st.url = lambda host: f"http://{host}:{st.port}/v1"

    real = socket.getaddrinfo

    def lookup(host, *a, **k):
        name = host.decode() if isinstance(host, bytes) else host
        made_up = isinstance(name, str) and name.endswith((".example", ".aliyuncs.com", "openrouter.ai", ".local"))
        return real("127.0.0.1" if made_up else host, *a, **k)
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    for name in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    yield st
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A config.json of this test's own; the key store is the suite's temporary one."""
    path = tmp_path / "config.json"
    path.write_text("{}")
    monkeypatch.setattr(codec_config, "CONFIG_PATH", str(path))
    monkeypatch.setattr(codec_config, "cfg", {})
    monkeypatch.setattr(codec_llm, "_key_read_for", "")

    def forget():
        codec_config._invalidate_secret_cache("llm_api_key")
        codec_keychain._NEGATIVE_CACHE.clear()

    def write(**cfg):
        path.write_text(json.dumps(cfg))

    def key(value):
        assert codec_keychain.keychain_set("llm_api_key", value)
        forget()

    forget()
    yield SimpleNamespace(path=path, write=write, key=key, read=lambda: json.loads(path.read_text()))
    codec_keychain.keychain_set("llm_api_key", "")
    forget()


@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr(codec_portable, "WINDOWS", True)
    if not WINDOWS:                    # Linux has no Keychain and no DPAPI: the temporary store holds the made-up key as it is
        monkeypatch.setattr(codec_dpapi, "protect", lambda data, name: data)
        monkeypatch.setattr(codec_dpapi, "unprotect", lambda blob, name: blob)


def _ask(way, url, **kw):
    """One question through each of codec_llm's four functions, without a key."""
    kw = {"base_url": url, "model": "test-model", "timeout": 10, **kw}
    if way == "call":
        return codec_llm.call(ASK, **kw)
    if way == "stream":
        return "".join(codec_llm.stream(ASK, **kw))
    if way == "acall":
        return asyncio.run(codec_llm.acall(ASK, **kw))

    async def _all():
        return "".join([t async for t in codec_llm.astream(ASK, **kw)])
    return asyncio.run(_all())


WAYS = ("call", "stream", "acall", "astream")


# ── 1. The stored key: to the configured address, and to no other ────────────

@pytest.mark.parametrize("way", WAYS)
def test_stored_key_goes_to_the_configured_address_only(way, net, home):
    home.key(KEY)
    home.write(llm_base_url=net.url("model.example") + "/")
    assert _ask(way, net.url("model.example")) == "READY"
    assert net.got[-1].auth == f"Bearer {KEY}"

    for other in ("other.example", "127.0.0.1", "box.local"):
        assert _ask(way, net.url(other)) == "READY"
        assert net.got[-1].host == other and net.got[-1].auth is None, other


@pytest.mark.parametrize("way", WAYS)
def test_a_local_address_gets_no_stored_key_even_when_it_is_the_chat_address(way, net, home):
    home.key(KEY)
    home.write(llm_base_url=net.url("127.0.0.1"))
    assert _ask(way, net.url("127.0.0.1")) == "READY"
    assert net.got[-1].auth is None


def test_a_registered_cloud_model_never_gets_the_chat_key(net, home, monkeypatch):
    url = net.url("model.example")
    home.key(KEY)
    home.write(llm_base_url=url, extra_models=[{"id": "test-model", "base_url": url}])
    assert codec_llm._own_key(url, "test-model") == ""

    home.write(llm_base_url=url)
    assert codec_llm._own_key(url, "test-model") == KEY, "control: the same address, not registered"

    def broken(*a):
        raise RuntimeError("no registry")
    monkeypatch.setattr(codec_cloud_models, "_entry_for_url", broken)
    assert codec_llm._own_key(url, "test-model") == "", "in doubt, no key"


def test_a_key_kept_from_the_old_address_is_not_sent_to_the_new_one(net, home):
    """codec_config keeps a key for 30 s; another process changed the address and the key meanwhile."""
    home.key(KEY)
    home.write(llm_base_url=net.url("old.example"))
    _ask("call", net.url("old.example"))
    assert net.got[-1].auth == f"Bearer {KEY}"

    codec_keychain.keychain_set("llm_api_key", OTHER_KEY)      # what the other process stored
    home.write(llm_base_url=net.url("new.example"))
    _ask("call", net.url("new.example"))
    assert net.got[-1].auth == f"Bearer {OTHER_KEY}"


def test_a_key_entered_after_this_process_found_none_is_used_at_once(net, home):
    """The agent runner starts before the owner has typed a key, and the dashboard stores it."""
    codec_keychain.keychain_delete("llm_api_key")
    assert codec_config.get_llm_api_key() == ""                 # at start: "none", remembered
    missed = codec_keychain._NEGATIVE_CACHE["llm_api_key"]
    codec_keychain.keychain_set("llm_api_key", KEY)             # in the other process, so here
    codec_keychain._NEGATIVE_CACHE["llm_api_key"] = missed      # the memory of "none" stays
    home.write(llm_base_url=net.url("model.example"))
    _ask("call", net.url("model.example"))
    assert net.got[-1].auth == f"Bearer {KEY}"


@pytest.mark.parametrize("way", WAYS)
def test_a_redirect_does_not_carry_the_key_away(way, net, home):
    home.key(KEY)
    home.write(llm_base_url=net.url("model.example"))
    net.answer = lambda r: ((307, "", {"Location": net.url("other.example") + "/chat/completions"})
                            if r.host == "model.example" else _choices(r.body))
    _ask(way, net.url("model.example"))
    assert net.got[0].auth == f"Bearer {KEY}"
    assert [r.auth for r in net.got if r.host != "model.example"] in ([], [None])


def test_the_library_drops_the_key_from_https_to_http():
    strip = requests.Session().should_strip_auth
    assert strip("https://model.example/v1", "http://model.example/v1")
    assert strip("https://model.example/v1", "https://other.example/v1")


@pytest.mark.parametrize("way, key", [(w, k) for w in WAYS for k in (KEY, KEY + "\nsecond line")
                                      if (w, k) != ("astream", KEY + "\nsecond line")])    # it raises as before
def test_the_key_is_never_logged(way, key, net, home, caplog):
    net.answer = lambda r: (401, json.dumps({"error": f"bad key: {KEY}"}))
    home.write(llm_base_url=net.url("model.example"))
    with caplog.at_level(logging.DEBUG):
        _ask(way, net.url("model.example"), api_key=key)
        if way in ("call", "acall"):
            with pytest.raises(codec_llm.LLMError) as e:
                _ask(way, net.url("model.example"), api_key=key, raise_on_error=True)
            assert KEY not in str(e.value)
    ours = [r.getMessage() for r in caplog.records if r.name.startswith("codec")]
    assert not [m for m in ours if KEY in m]


# ── 2. What a public address is sent ─────────────────────────────────────────

@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("host", ["127.0.0.1", "box.local"])
def test_an_address_of_this_network_gets_the_same_bytes_as_before(way, host, net, home):
    extra = {"top_p": 0.9, "frequency_penalty": 1.1}
    _ask(way, net.url(host), extra_kwargs=extra)
    _, before = codec_llm._build_request(ASK, model="test-model", api_key="", max_tokens=500, temperature=0.7,
                                         enable_thinking=False, extra_kwargs=extra,
                                         stream=way in ("stream", "astream"))
    assert net.got[-1].body == before and list(net.got[-1].body) == list(before)
    assert before["chat_template_kwargs"]["enable_thinking"] is False, "control: the local server's own field"


@pytest.mark.parametrize("way", WAYS)
def test_a_public_address_gets_no_field_of_the_local_server(way, net, home):
    streamed = way in ("stream", "astream")
    _ask(way, net.url("model.example"))
    assert not {"chat_template_kwargs", "enable_thinking", "reasoning"} & set(net.got[-1].body)

    _ask(way, net.url("dashscope-intl.aliyuncs.com"))
    assert net.got[-1].body["enable_thinking"] is False
    _ask(way, net.url("dashscope-intl.aliyuncs.com"), enable_thinking=True)
    assert net.got[-1].body["enable_thinking"] is streamed, "Alibaba thinks only in a streamed reply"

    _ask(way, net.url("openrouter.ai"))
    assert net.got[-1].body["reasoning"] == {"effort": "none"}
    assert not [r for r in net.got if "chat_template_kwargs" in r.body]


def test_a_thinking_plan_of_the_local_model_stays_home(net, home):
    import codec_thinking
    plan = codec_thinking.plan("chat", "lmstudio-community/Qwen4-35B-A3B-MLX-4bit", {}, on_cloud=False,
                               answer_tokens=100)
    assert plan is not None
    assert codec_llm.call(ASK, base_url=net.url("model.example"), model="m", thinking=plan) == "READY"
    assert "".join(codec_llm.stream(ASK, base_url=net.url("model.example"), model="m", thinking=plan)) == "READY"
    assert len(net.got) == 2 and not [k for r in net.got for k in r.body if "budget" in k]


@pytest.mark.parametrize("way", WAYS)
def test_a_refused_field_is_left_out_and_the_question_asked_again(way, net, home):
    def picky(r):
        for field in ("stream_options", "frequency_penalty"):
            if field in r.body:
                return 400, json.dumps({"error": {"message": f"Unknown name \"{field}\""}})
        return _choices(r.body)
    net.answer = picky
    extra = {"top_p": 0.9, "frequency_penalty": 1.1}
    kw = {"extra_kwargs": extra, **({"usage_sentinel": False} if way == "stream" else {})}
    assert _ask(way, net.url("model.example"), **kw) == "READY"
    last = net.got[-1].body
    assert last["top_p"] == 0.9 and last["max_tokens"] == 500, "only the refused fields go"

    net.got.clear()
    assert _ask(way, net.url("127.0.0.1"), **kw) == "", "a local address is asked once, as before"
    assert len(net.got) == 1


@pytest.mark.parametrize("way", WAYS)
def test_an_address_that_names_no_field_gets_the_plainest_question(way, net, home):
    net.answer = lambda r: (_choices(r.body) if set(r.body) <= {"model", "messages", "stream"}
                            else (422, "unprocessable"))
    assert _ask(way, net.url("model.example")) == "READY"
    net.got.clear()
    net.answer = lambda r: (400, "no")
    assert _ask(way, net.url("model.example")) == ""
    assert len(net.got) == 2, "and then it stops"


def test_a_refusal_inside_a_200_is_read_as_one(net, home):
    """AVA's proxy answers 200 to every streamed request, with the provider's refusal as JSON."""
    net.answer = lambda r: ((200, json.dumps({"error": {"message": "unknown field top_p"}}, indent=1))
                            if "top_p" in r.body else _choices(r.body))
    assert _ask("stream", net.url("model.example"), extra_kwargs={"top_p": 0.9}) == "READY"
    assert len(net.got) == 2


# ── 3. The connect screen's test ─────────────────────────────────────────────

def _custom(home, url, **more):
    home.write(llm_provider_mode="custom", llm_base_url=url, llm_model="test-model", **more)


def test_the_test_sends_the_request_a_chat_sends(env, net, home):  # noqa: F811
    env.monkeypatch.setattr(requests, "post", _REAL_POST)
    env.monkeypatch.setattr(codec_config, "CONFIG_PATH", str(home.path))
    env.state.extras = {"sampling": {"repetition_penalty": 1.2}}
    _custom(home, net.url("model.example"), llm_kwargs={"top_k": 40})
    assert env.post({}).text == "READY"
    chat = net.got[-1].body
    net.got.clear()
    r = codec_setup.verify()
    assert r["ok"] is True, r
    test = net.got[-1].body
    assert {k: v for k, v in test.items() if k != "messages"} == {k: v for k, v in chat.items() if k != "messages"}
    assert test["stream"] is True and test["frequency_penalty"] == 1.1 and test["top_k"] == 40


def test_a_strict_public_address_takes_the_first_question(env, net, home):  # noqa: F811
    """No field it does not know, no answer limit above its own: nothing has to be asked twice."""
    known = {"model", "messages", "max_tokens", "temperature", "top_p", "frequency_penalty", "stream",
             "stream_options"}
    env.monkeypatch.setattr(requests, "post", _REAL_POST)
    env.monkeypatch.setattr(codec_config, "CONFIG_PATH", str(home.path))
    _custom(home, net.url("model.example"))
    for streamed in (True, False):
        assert env.post({}, stream=streamed).text == "READY"
    assert codec_setup.verify()["ok"] is True
    assert len(net.got) == 3
    assert not [r.body for r in net.got if set(r.body) - known or r.body["max_tokens"] > 8192]

    _custom(home, net.url("model.example"), chat={"max_tokens": 20000})
    assert codec_setup.verify()["ok"] is True
    assert net.got[-1].body["max_tokens"] == 20000, "the owner's own limit is sent"


def test_green_needs_a_streamed_answer(net, home):
    _custom(home, net.url("model.example"))
    r = codec_setup.verify()
    assert r["ok"] is True and r["reply"] == "READY" and set(r) == {"ok", "model", "base_url", "detail", "reply"}
    assert home.read()["llm_verified_at"]

    _custom(home, net.url("model.example"))
    net.answer = lambda r: (400, "no")      # passes a small test question, refuses what chat sends
    r = codec_setup.verify()
    assert r["ok"] is False and "refused" in r["detail"]
    net.answer = lambda r: _choices({})     # answers, but does not stream
    assert codec_setup.verify()["ok"] is False
    net.answer = lambda r: (200, "data: [DONE]\n\n")
    assert codec_setup.verify()["ok"] is False
    assert "llm_verified_at" not in home.read()


def test_a_model_that_thinks_first_counts_as_an_answer(net, home):
    _custom(home, net.url("model.example"))
    net.answer = lambda r: (200, "data: " + json.dumps(
        {"choices": [{"delta": {"reasoning_content": "Let me see"}}]}) + "\n\n")
    assert codec_setup.verify()["ok"] is True


def test_a_line_codec_wrote_itself_is_not_an_answer(net, home, monkeypatch):
    _custom(home, net.url("model.example"))
    monkeypatch.setattr(codec_llm, "_preflight", lambda *a: ("Spend cap reached.", None))
    r = codec_setup.verify()
    assert r["ok"] is False and r["detail"] == "Spend cap reached."


def test_a_connection_changed_during_the_test_is_not_marked(net, home):
    _custom(home, net.url("model.example"))

    def changed(r):
        home.write(llm_provider_mode="custom", llm_base_url="https://new.example/v1", llm_model="other")
        return _choices(r.body)
    net.answer = changed
    r = codec_setup.verify()
    assert r["ok"] is False and "changed while" in r["detail"]
    assert home.read()["llm_base_url"] == "https://new.example/v1" and "llm_verified_at" not in home.read()


def test_the_page_stays_alive_while_the_model_is_asked(monkeypatch):
    """verify() can take 45 s and status() probes a port: neither runs on the event loop."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import routes.setup

    def off_the_loop(result):
        def _run():
            with pytest.raises(RuntimeError):
                asyncio.get_running_loop()
            return result
        return _run
    monkeypatch.setattr(codec_setup, "verify", off_the_loop({"ok": False, "detail": "no"}))
    monkeypatch.setattr(codec_setup, "status", off_the_loop({"connected": False}))
    app = FastAPI()
    app.include_router(routes.setup.router)
    client = TestClient(app)
    assert client.get("/api/setup/status").json() == {"connected": False}
    assert client.post("/api/setup/verify").status_code == 409


# ── 4. An old key and a new address ──────────────────────────────────────────

def test_a_new_address_does_not_inherit_the_old_key(home, monkeypatch):
    assert codec_setup.set_provider("custom", base_url="https://old.example/v1", model="m", api_key=f" {KEY}\n")["ok"]
    assert codec_config.get_llm_api_key() == KEY

    r = codec_setup.set_provider("custom", base_url=" https://old.example/v1/ ", model="m2")
    assert r == {"ok": True, "provider": "custom", "model": "m2", "base_url": "https://old.example/v1"}
    assert codec_config.get_llm_api_key() == KEY, "the same address without typing the key keeps it"

    monkeypatch.setitem(codec_config.cfg, "llm_api_key", "sk-from-an-old-file")
    assert codec_setup.set_provider("custom", base_url="https://new.example/v1", model="m")["ok"]
    assert codec_setup.get_key() == "" and codec_config.get_llm_api_key() == ""

    assert codec_setup.set_provider("custom", base_url="https://third.example/v1", model="m", api_key=OTHER_KEY)["ok"]
    assert codec_config.get_llm_api_key() == OTHER_KEY


def test_a_key_that_cannot_be_sent_is_not_stored(home):
    for bad in (KEY + "\nmore", "\u201c" + KEY + "\u201d"):
        r = codec_setup.set_provider("custom", base_url="https://model.example/v1", model="m", api_key=bad)
        assert r["ok"] is False and "cannot be sent" in r["error"] and KEY not in r["error"]
    assert codec_setup.get_key() == "" and home.read() == {}


def test_the_licence_key_stays_with_ava(home):
    home.write(ava={"license_key": "made-up-licence", "proxy_url": "https://proxy.example"})
    home.key("made-up-licence")
    cfg = home.read()
    home.write(**cfg, llm_provider_mode="ava", llm_base_url="https://proxy.example/v1", llm_model="m")
    assert codec_setup.set_provider("custom", base_url="https://new.example/v1", model="m")["ok"]
    assert codec_setup.get_key() == ""


@pytest.mark.parametrize("new", [
    {"mode": "custom", "base_url": "https://new.example/v1", "model": "m", "api_key": OTHER_KEY}, {"mode": "ava"}])
def test_a_save_that_fails_leaves_no_key_for_the_old_address(home, monkeypatch, new):
    home.write(llm_provider_mode="custom", llm_base_url="https://old.example/v1", llm_model="m",
               ava={"license_key": "made-up-licence"})
    home.key(KEY)

    def full(cfg):
        raise OSError("disk full")
    monkeypatch.setattr(codec_setup, "_save_config", full)
    with pytest.raises(OSError):
        codec_setup.set_provider(new.pop("mode"), **new)
    assert home.read()["llm_base_url"] == "https://old.example/v1" and codec_setup.get_key() == ""


def test_damaged_settings_are_not_saved_over(home):
    home.path.write_bytes(b'\xef\xbb\xbf{"auth_enabled": tru')
    r = codec_setup.set_provider("custom", base_url="https://new.example/v1", model="m", api_key=KEY)
    assert r["ok"] is False and "nothing was saved" in r["error"] and codec_setup.get_key() == ""
    assert home.path.read_bytes() == b'\xef\xbb\xbf{"auth_enabled": tru'


def test_a_key_that_cannot_be_removed_stops_the_change(home, monkeypatch):
    home.write(llm_provider_mode="custom", llm_base_url="https://old.example/v1", llm_model="m")
    before = home.path.read_bytes()
    monkeypatch.setattr(codec_keychain, "keychain_set", lambda *a: False)
    r = codec_setup.set_provider("custom", base_url="https://new.example/v1", model="m")
    assert r["ok"] is False and "nothing was changed" in r["error"]
    assert home.path.read_bytes() == before


# ── 5. Plain errors ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("status, body, says", [
    (401, '{"error": "nope"}', "wants an API key"),
    (404, '{"error": {"message": "The model `test-model` does not exist"}}', 'does not know the model "test-model"'),
    (400, '{"error": {"message": "test-model is not a valid model ID"}}', 'does not know the model "test-model"'),
    (400, '{"detail": "model \'test-model\' is not offered here"}', 'does not know the model "test-model"'),
    (402, '{"error": {"message": "Insufficient credits"}}', "It said: Insufficient credits"),
    (429, "{}", "Wait a moment"),
    (503, "<html>busy</html>", "server error (503)"),
])
def test_what_a_refusal_says(status, body, says, net, home):
    _custom(home, net.url("model.example"))
    net.answer = lambda r: (status, body)
    r = codec_setup.verify()
    assert r["ok"] is False and says in r["detail"] and "<html>" not in r["detail"], r


def test_a_wrong_key_is_named_and_never_shown(net, home):
    _custom(home, net.url("model.example"))
    home.key(KEY)
    net.answer = lambda r: (401, json.dumps({"error": f"bad key {KEY}"}))
    r = codec_setup.verify()
    assert "key was rejected" in r["detail"] and KEY not in json.dumps(r)
    net.answer = lambda r: (400, json.dumps({"error": f"cannot use {KEY}"}))
    r = codec_setup.verify()
    assert "<key>" in r["detail"] and KEY not in json.dumps(r)

    home.key(KEY + "\nmore")
    r = codec_setup.verify()
    assert "cannot be sent" in r["detail"] and KEY not in json.dumps(r)


def test_an_address_without_v1_or_https(net, home):
    _custom(home, f"http://model.example:{net.port}")
    net.answer = lambda r: (404, "404 page not found")
    assert codec_setup.verify()["detail"].endswith(f"try http://model.example:{net.port}/v1.")
    _custom(home, "model.example/v1")
    assert "must start with https://" in codec_setup.verify()["detail"]


def _explain(why, url="http://localhost:11434/v1"):
    return codec_setup._explain(why, "custom", url, "qwen3:4b", False, 45)


def test_ollama_and_a_computer_without_internet():
    refused = {"exception": requests.exceptions.ConnectionError("[WinError 10061] refused")}
    late = {"exception": requests.exceptions.ReadTimeout()}
    assert _explain(refused) == "Ollama is not running on this computer. Start it, then try again."
    assert 'Run "ollama pull qwen3:4b" first' in _explain(
        {"status": 404, "text": '{"error":{"message":"model \\"qwen3:4b\\" not found, try pulling it first"}}'})
    assert "while the model loads" in _explain(late)
    assert "Start the program that serves the model" in _explain(refused, "http://127.0.0.1:1234/v1")
    assert "internet connection" in _explain(refused, "https://model.example/v1")
    assert "internet connection" in _explain(late, "https://model.example/v1")


# ── 6. The connect screen on Windows ─────────────────────────────────────────

def test_a_pc_that_is_too_small_says_so_and_nothing_is_saved_or_downloaded(windows, home, monkeypatch):
    def no(*a, **k):
        raise AssertionError("not on Windows")
    monkeypatch.setattr(codec_setup, "_local_server_listening", no)
    monkeypatch.setattr(codec_win, "memory", lambda: (4 * 1024 ** 3, 8 * 1024 ** 3))
    home.write(llm_provider_mode="local", llm_base_url=codec_setup.LOCAL_BASE_URL, llm_model="m",
               llm_verified_at="2026-01-01T00:00:00Z")
    before = home.path.read_bytes()

    s = codec_setup.status()
    assert s["local_available"] is False and s["connected"] is False
    page = s["local_reason"] + " Choose AVA cloud or your own endpoint."     # what codec_dashboard.html shows
    assert page.startswith("A model of its own needs a PC with 16 GB of memory, and this one has 8 GB.")

    answers = [codec_setup.set_provider("local"), codec_setup.start_download(fetch=no), codec_setup.verify()]
    for r in answers:
        assert r["ok"] is False
        assert (r.get("error") or r["detail"]).endswith("Use your own model address or Ollama.")
    assert home.path.read_bytes() == before
    assert not [w for w in MAC_WORDS if w in json.dumps([page, *answers])]


def test_windows_texts_hold_no_mac_words(windows, home, monkeypatch):
    monkeypatch.setattr(codec_keychain, "keychain_set", lambda *a: False)
    texts = [codec_setup._store_key(KEY),
             codec_setup.set_provider("custom", base_url="https://new.example/v1", model="m")["error"]]
    entry = {"id": "made-up", "label": "Made up", "base_url": "https://cloud.example/v1", "key_slot": "made_up",
             "price_in_per_m": 1, "price_out_per_m": 1, "monthly_cap_usd": 5}
    monkeypatch.setattr(codec_cloud_models, "spent_usd", lambda *a: 5.0)
    texts.append(codec_cloud_models.block_message(entry))
    monkeypatch.setattr(codec_cloud_models, "spent_usd", lambda *a: 0.0)
    monkeypatch.setattr(codec_cloud_models, "get_key", lambda *a: "")
    texts.append(codec_cloud_models.block_message(entry))
    assert "monthly spend cap reached" in texts[2] and "no API key" in texts[3], texts
    assert not [t for t in texts if [w for w in (*MAC_WORDS, "local model") if w in t]]


# ── 7. Pictures on Windows ───────────────────────────────────────────────────

def _look(way, **kw):
    if way == "sync":
        return codec_vision.describe_sync("QUJD", "what is on this picture?", timeout=10, **kw)
    return asyncio.run(codec_vision.describe_async("QUJD", "what is on this picture?", timeout=10, **kw))


@pytest.mark.parametrize("way", ["sync", "async"])
def test_a_picture_goes_to_the_chat_address(way, windows, net, home):
    home.key(KEY)
    home.write(llm_base_url=net.url("model.example"), llm_model="sees-pictures")
    assert _look(way) == "READY"
    r = net.got[-1]
    assert r.auth == f"Bearer {KEY}" and r.body["model"] == "sees-pictures" and b"QUJD" in r.raw

    home.write(llm_base_url=net.url("model.example"), llm_model="m", vision_base_url=net.url("pictures.example"),
               vision_model="v")
    assert _look(way) == "READY"
    r = net.got[-1]
    assert r.host == "pictures.example" and r.auth is None and r.body["model"] == "v"


@pytest.mark.parametrize("way", ["sync", "async"])
def test_a_model_that_reads_no_pictures_gives_the_known_failure(way, windows, net, home, caplog):
    home.write(llm_base_url=net.url("model.example"), llm_model="text-only")
    net.answer = lambda r: (400, "no image_url here: what is on this picture? QUJD")
    with caplog.at_level(logging.DEBUG):
        assert _look(way) == ""
    ours = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("codec"))
    assert "Picture not read" in ours and "QUJD" not in ours and "on this picture" not in ours


@pytest.mark.parametrize("way", ["sync", "async"])
def test_a_chat_model_on_this_computer_is_asked_only_by_name(way, windows, net, home):
    for cfg in ({}, {"llm_base_url": codec_setup.LOCAL_BASE_URL, "llm_model": "m", "vision_model": "v"},
                {"vision_base_url": codec_setup.LOCAL_BASE_URL},
                {"llm_base_url": net.url("127.0.0.1"), "llm_model": "m"}):
        home.write(**cfg)
        assert _look(way) == "" and net.got == [], cfg
    home.write(llm_base_url=net.url("127.0.0.1"), llm_model="m", vision_model="v")
    assert _look(way) == "READY" and net.got[-1].body["model"] == "v"


@windows_only
def test_the_address_entered_while_codec_runs_is_the_one_every_service_asks(tmp_path, monkeypatch):
    """The planner and the runner import it inside a function; at import it would be the one from before setup."""
    path = tmp_path / "config.json"
    monkeypatch.setattr(codec_config, "CONFIG_PATH", str(path))
    from codec_config import QWEN_BASE_URL
    assert QWEN_BASE_URL == "http://localhost:11434/v1"
    path.write_text('{"llm_base_url": "https://model.example/v1", "llm_model": "a-model"}', encoding="utf-8")
    from codec_config import QWEN_BASE_URL, QWEN_MODEL
    assert (QWEN_BASE_URL, QWEN_MODEL) == ("https://model.example/v1", "a-model")
    with pytest.raises(AttributeError):
        codec_config.NOT_THERE
