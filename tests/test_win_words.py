"""Windows: the dashboard's pages, scripts, prompts and answers (docs/WINDOWS-PORT-DESIGN.md, sections 3 to 7).

These tests only tell CODEC which system it runs on, so all of them run on the Mac and on Windows. Nothing here starts a
service, reads or writes ~/.codec, or reaches the network.
"""
from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.routing import Mount

# All here, not inside a test: some skills put another copy of CODEC (~/codec-repo) first on the search path.
import codec_agents
import codec_ask_user
import codec_audit
import codec_auto_router
import codec_backup
import codec_claim_check
import codec_config
import codec_consent
import codec_core
import codec_crews
import codec_dashboard as dash
import codec_daybreak
import codec_dispatch
import codec_email_triage
import codec_identity
import codec_keychain
import codec_llm
import codec_marketplace
import codec_mcp
import codec_mcp_consent
import codec_model_guard
import codec_models
import codec_observer
import codec_outside_live
import codec_passkeys
import codec_portable
import codec_push
import codec_runtime_context
import codec_slash_commands
import codec_standing_rules
import codec_tts
import codec_vision
import codec_voice
import codec_win
import codec_win_supervisor
import codec_winpaths
import codec_words
import routes._shared as shared
import routes.chat as chat
from codec_skill_registry import NOT_ON_WINDOWS, SkillRegistry
from codec_version import __version__
from routes import auth, claude_jobs, compare, outside, palette, prompts, push, vision
from routes import config as config_routes
from test_chat_event_loop import Hold, _problems, _run
from test_chat_event_loop import env as loop_env  # noqa: F401  (the chat and /api/status on one event loop)
from test_chat_reply_parity import env  # noqa: F401  (a chat whose model is a stand-in)

REPO = Path(__file__).resolve().parent.parent
MAC_WORDS = re.compile(r"\b[Mm]acs?\b|macOS|Keychain|Touch ID|AppleScript|iMessage|\bpm2\b")
PAGES = {"/": "dashboard", "/chat": "chat", "/vibe": "vibe", "/tasks": "tasks", "/cortex": "cortex",
         "/voice": "voice", "/auto": "auto", "/auth": "auth"}


@pytest.fixture(autouse=True)
def no_audit_line(monkeypatch):
    """A line is signed with a key from this system's own store, which a test that plays another system cannot open."""
    monkeypatch.setattr(codec_audit, "_write", lambda *a, **k: None)


def _play(monkeypatch, windows: bool) -> None:
    monkeypatch.setattr(codec_portable, "WINDOWS", windows)


@pytest.fixture
def on_windows(monkeypatch):
    _play(monkeypatch, True)


@pytest.fixture
def on_mac(monkeypatch):
    _play(monkeypatch, False)


@pytest.fixture
def client(monkeypatch):
    """The whole dashboard, no login set, asked from this computer. Not used as a context: that starts the services."""
    monkeypatch.setattr(codec_config, "get_dashboard_token", lambda: "")
    monkeypatch.setattr(dash, "AUTH_ENABLED", False)
    monkeypatch.setattr(shared, "AUTH_ENABLED", False)
    return TestClient(dash.app, client=("127.0.0.1", 5000))


@pytest.fixture
def no_request(monkeypatch):
    """Nobody asks a server for anything."""
    import httpx
    import requests

    def refuse(*a, **k):
        pytest.fail("a request was made")
    for lib, name in ((requests, "get"), (requests, "post"), (httpx, "AsyncClient"), (codec_llm, "call")):
        monkeypatch.setattr(lib, name, refuse)


# ── pages ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("path", PAGES)
def test_a_page_is_its_file_on_the_mac_and_speaks_windows_there(client, monkeypatch, path):
    source = (REPO / f"codec_{PAGES[path]}.html").read_text(encoding="utf-8")
    _play(monkeypatch, False)
    mac = client.get(path)
    assert mac.status_code == 200 and mac.text == source
    _play(monkeypatch, True)
    here = client.get(path)
    assert here.status_code == 200 and here.text == codec_words.page(source) != source
    assert '<html data-os="windows"' in here.text
    for name in ("content-security-policy", "cache-control", "content-type"):
        assert here.headers[name] == mac.headers[name]


def test_the_live_view_page_too(monkeypatch):
    monkeypatch.setattr(outside.codec_outside, "enabled", lambda: True)
    monkeypatch.setattr(outside, "_owner_refusal", lambda request: None)
    source = (REPO / "static" / "outside-live.html").read_text(encoding="utf-8")
    for windows in (False, True):
        _play(monkeypatch, windows)
        sent = asyncio.run(outside.owner_live_page("a" * 32, None)).body.decode("utf-8")
        assert sent == (codec_words.page(source) if windows else source)
        assert ('data-os="windows"' in sent) is windows


# ── scripts ──────────────────────────────────────────────────────────────────

def test_a_script_of_ours_speaks_windows_there_and_is_cached_by_what_was_sent(client, monkeypatch):
    url, file = "/static/codec-shell.js", REPO / "static" / "codec-shell.js"
    _play(monkeypatch, False)
    mac = client.get(url)
    assert mac.content == file.read_bytes()
    _play(monkeypatch, True)
    here = client.get(url)
    source = file.read_text(encoding="utf-8")
    assert here.text == codec_words.windows(source) != source
    for name in ("content-type", "cache-control", "last-modified", "x-content-type-options"):
        assert here.headers[name] == mac.headers[name]
    assert int(here.headers["content-length"]) == len(here.content)
    assert client.get(url, headers={"If-None-Match": here.headers["etag"]}).status_code == 304
    assert client.get(url, headers={"If-None-Match": mac.headers["etag"]}).content == here.content


def test_only_our_own_scripts_are_reworded(on_windows, tmp_path):
    text, names = "// on this Mac\n", ("a.js", "vendor/a.js", "a.css", "a.svg")
    for name in names:
        file = tmp_path / "static" / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8", newline="\n")
    app = TestClient(Starlette(routes=[Mount("/static", dash._StaticAssets(directory=tmp_path / "static"))]))
    assert [app.get(f"/static/{n}").text for n in names] == ["// on this PC\n", text, text, text]


def test_a_changed_script_is_read_again(on_windows, tmp_path):
    file = tmp_path / "a.js"
    file.write_text("one on this Mac", encoding="utf-8")
    assert dash._script_for_windows(str(file), 1) == b"one on this PC"
    file.write_text("two on this Mac", encoding="utf-8")
    assert dash._script_for_windows(str(file), 1) == b"one on this PC"
    assert dash._script_for_windows(str(file), 2) == b"two on this PC"


@pytest.mark.parametrize("path", [
    "%5C%5Cserver%5Cshare%5Cx.js", "%5C%5C%3F%5CC:%5Cx.js", "C:/x.js", "D:x.js", "codec-shell.js:hidden.js", "con.js",
    "vendor/nul.js", "CODEC-~1.JS"])
def test_a_false_path_is_refused_before_the_disk_is_asked(client, on_windows, monkeypatch, path):
    """A path on another computer would make this PC sign in to it, and /static has no login."""
    asked = []
    monkeypatch.setattr(dash._StaticAssets, "lookup_path", lambda self, p: asked.append(p) or ("", None))
    assert client.get("/static/" + path).status_code == 404 and asked == []


def test_every_file_in_static_can_be_served_there():
    names = [str(f.relative_to(REPO / "static")) for f in (REPO / "static").rglob("*")
             if f.suffix.lower() in dash._StaticAssets.TYPES]
    assert len(names) > 50
    for name in names:      # the server asks with backslashes
        assert not codec_winpaths.problem(name.replace("/", "\\")) and ":" not in name, name


# ── start-up ─────────────────────────────────────────────────────────────────

def _started(monkeypatch, windows: bool) -> set:
    """What the start-up hook starts, by name. None of it runs."""
    _play(monkeypatch, windows)
    started = []

    async def idle(*a, **k):
        pass
    for name in ("_bg_scheduler", "_bg_heartbeat", "_bg_watcher", "_warmup_vision", "_vision_keepalive",
                 "_bg_session_cleanup", "_bg_llm_fallback"):
        monkeypatch.setattr(dash, name, idle)
    monkeypatch.setattr(codec_model_guard, "run_loop", idle)
    monkeypatch.setattr(codec_tts, "unload_loop", idle)
    monkeypatch.setattr(codec_tts, "idle_minutes", lambda cfg: 0)
    monkeypatch.setattr(codec_tts, "warm_up", lambda: started.append("voice warm-up"))
    monkeypatch.setattr(codec_models, "start_pause_recovery", lambda: started.append("pause recovery"))
    monkeypatch.setattr(codec_dispatch, "load_skills", lambda: started.append("skills"))
    monkeypatch.setattr(dash, "_bg_tasks", {})

    async def main():
        await dash._start_background_services()
        await asyncio.gather(*dash._bg_tasks.values())
    asyncio.run(main())
    for thread in threading.enumerate():
        if thread.name == "tts-clone-warmup":
            thread.join(10)
    return {*started, *dash._bg_tasks}


def test_windows_starts_nothing_that_needs_a_model_server_of_codecs_own(monkeypatch):
    mac = _started(monkeypatch, False)
    assert mac == {"scheduler", "heartbeat", "model_guard", "watcher", "vision_warmup", "vision_keepalive",
                   "session_cleanup", "llm_fallback", "voice_unload", "pause recovery", "voice warm-up", "skills"}
    assert mac - _started(monkeypatch, True) == {
        "vision_warmup", "vision_keepalive", "voice_unload", "pause recovery", "voice warm-up"}


def test_the_start_is_refused_there_too_without_a_login(on_windows):
    ok, why = dash._check_dashboard_start_safety("0.0.0.0", "", False)
    assert not ok and "(your PIN)" in why and not MAC_WORDS.search(why)
    assert dash._check_dashboard_start_safety("127.0.0.1", "", False) == (True, "")


def test_without_a_login_only_this_computer_gets_in(client, monkeypatch):
    for windows, computer in ((False, "Mac"), (True, "PC")):
        _play(monkeypatch, windows)
        r = client.get("/api/config", headers={"cf-connecting-ip": "203.0.113.7"})
        assert r.status_code == 403
        assert r.json() == {"error": f"Remote access needs a PIN or dashboard token. Set one in CODEC on this {computer}."}


# ── what the model is told ───────────────────────────────────────────────────

OUR_PROMPTS = [codec_identity.CODEC_CHAT_PROMPT, dash.CHAT_SYSTEM_PROMPT, codec_voice.VoicePipeline._THINK_ROLE]


def test_the_mac_reads_its_prompts_as_they_are(on_mac):
    for prompt in OUR_PROMPTS:
        assert codec_identity.for_this_computer(prompt) is prompt


def test_the_model_knows_it_is_windows(on_windows):
    for prompt in OUR_PROMPTS:
        said = codec_identity.for_this_computer(prompt)
        assert "the user's Windows PC" in said and not MAC_WORDS.search(said)
        for example in ("pm2_control", *NOT_ON_WINDOWS):
            assert f"[SKILL:{example}:" not in said
        assert "run a command" not in said
    assert "[SKILL:weather:" in codec_identity.for_this_computer(dash.CHAT_SYSTEM_PROMPT)


def _chat_prompt(monkeypatch, overrides: dict) -> str:
    monkeypatch.setattr(prompts, "_load_prompt_overrides", lambda: overrides)
    monkeypatch.setattr(codec_standing_rules, "prompt_block", lambda **k: "")
    monkeypatch.setattr(codec_daybreak, "get_working_context", lambda: "")
    monkeypatch.setattr(codec_observer, "maybe_inject_observation_summary", lambda **k: ("", "skip"))
    monkeypatch.setattr(codec_models, "model_extras", lambda *a, **k: {})
    monkeypatch.setattr(chat, "_identity_block", lambda meta, temporary: "")
    budget = SimpleNamespace(warn_now=lambda: False, consume=lambda kind: True, at_limit=lambda: False)
    return chat._build_chat_system_prompt({}, budget, False, "hello", temporary=True)


def test_the_chat_gets_windows_words_and_the_owners_own_prompt_as_written(monkeypatch):
    _play(monkeypatch, True)
    assert "the user's Windows PC" in _chat_prompt(monkeypatch, {})
    mine = "You help me on this Mac and on my macOS laptop."
    assert mine in _chat_prompt(monkeypatch, {"chat": mine})
    _play(monkeypatch, False)
    assert "the user's Mac" in _chat_prompt(monkeypatch, {})


def test_settings_shows_the_prompt_that_is_sent(monkeypatch):
    monkeypatch.setattr(prompts, "_load_prompt_overrides", lambda: {})
    _play(monkeypatch, True)
    shown = prompts._get_all_prompts()
    for name in ("identity_base", "voice", "chat"):
        assert not MAC_WORDS.search(shown[name]["default"]), name
    _play(monkeypatch, False)
    assert prompts._get_all_prompts()["chat"]["default"] == dash.CHAT_SYSTEM_PROMPT.strip()


def test_autos_router_is_told_too_and_what_the_owner_wrote_stays(monkeypatch):
    asked = []
    monkeypatch.setattr(codec_auto_router, "_llm_target", lambda cfg: ("http://127.0.0.1:9/v1", "m", ""))
    monkeypatch.setattr(codec_auto_router, "_llm_stream", lambda messages, **k: asked.append(messages) or iter(["ANSWER"]))
    history = [{"role": "user", "content": "I like this Mac"}]
    for windows in (False, True):
        _play(monkeypatch, windows)
        assert codec_auto_router.ask_model("sell this Mac", history, [], {}) is None
    mac, here = asked
    assert mac[0]["content"] == codec_auto_router.SYSTEM_PROMPT and "on this Mac" in mac[0]["content"]
    assert "on this PC" in here[0]["content"] and not MAC_WORDS.search(here[0]["content"])
    assert here[1:] == mac[1:] == history + [{"role": "user", "content": "sell this Mac"}]


def _flash(monkeypatch, windows: bool) -> dict:
    """What Home's Flash box sends to the model for one message."""
    _play(monkeypatch, windows)
    db, sent = sqlite3.connect(":memory:"), {}
    db.execute("CREATE TABLE conversations (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, timestamp TEXT, "
               "role TEXT, content TEXT, user_id TEXT DEFAULT 'default')")
    monkeypatch.setattr(dash, "get_db", lambda: db)
    monkeypatch.setattr(dash, "_try_skill", lambda task: (None, None))
    monkeypatch.setattr(codec_config, "get_llm_api_key", lambda: "")
    monkeypatch.setattr(codec_llm, "call", lambda messages, **k: sent.update(k, messages=messages) or "hello")

    async def body():
        return {"command": "clean this Mac", "source": "flash"}

    async def main():
        await dash.send_command(SimpleNamespace(json=body))
        await asyncio.gather(*(asyncio.all_tasks() - {asyncio.current_task()}))
    asyncio.run(main())
    rows = db.execute("SELECT role, content FROM conversations ORDER BY id").fetchall()
    assert rows == [("user", "clean this Mac"), ("assistant", "hello")]
    return sent


def test_flash_is_told_and_asks_ollama_when_no_address_is_set(monkeypatch):
    mac, here = _flash(monkeypatch, False), _flash(monkeypatch, True)
    assert "running on the user's Mac." in mac["messages"][0]["content"]
    assert "running on the user's Windows PC." in here["messages"][0]["content"]
    assert mac["messages"][1:] == here["messages"][1:] == [{"role": "user", "content": "clean this Mac"}]
    assert (mac["base_url"], here["base_url"]) == ("http://localhost:8083/v1", "http://localhost:11434/v1")


def test_a_calls_prompts_name_a_pc_and_keep_about_me(on_windows, monkeypatch):
    monkeypatch.setattr(codec_runtime_context, "gather",
                        lambda **k: {"about_me": "I repair this Mac for a living.", "facts": []})
    monkeypatch.setattr(codec_runtime_context, "_HARDWARE", "")        # ioreg and sysctl are not there
    said = codec_voice._build_system_prompt()
    assert "running on this PC." in said and "I repair this Mac for a living." in said
    assert not MAC_WORDS.search(said.replace("I repair this Mac for a living.", ""))
    made = {}

    class Agent:
        def __init__(self, **k):
            made.update(k)

        async def run(self, *a, **k):
            return "done"
    monkeypatch.setattr(codec_agents, "Agent", Agent)
    call = SimpleNamespace(_THINK_ROLE=codec_voice.VoicePipeline._THINK_ROLE, _think_tools=lambda: [], messages=[],
                           interrupted=threading.Event())
    assert asyncio.run(codec_voice.VoicePipeline.dispatch_think_agent(call, "hello")) == "done"
    assert "the user's Windows PC" in made["role"]


def test_a_crew_and_a_session_name_the_system(monkeypatch):
    monkeypatch.setattr(codec_crews, "get_all_tools", lambda: [])
    monkeypatch.setattr(codec_runtime_context, "_HARDWARE", "")
    for windows, system, computer in ((False, "macOS", "this Mac"), (True, "Windows", "this PC")):
        _play(monkeypatch, windows)
        research = codec_crews.social_media_crew(topic="codec on my Mac").tasks[0]
        assert "about: codec on my Mac\n" in research and f"command layer for {system} " in research
        script = codec_core.build_session_script("", "s1")
        assert f"with FULL access to {computer}." in script
        compile(script, "session", "exec")


# ── skills that are not there ────────────────────────────────────────────────

@pytest.mark.parametrize("windows, own_skill", [(True, False), (True, True), (False, False)])
def test_a_tag_for_a_skill_that_is_not_there_asks_the_owner_nothing(monkeypatch, windows, own_skill):
    _play(monkeypatch, windows)
    asked, ran = [], []
    monkeypatch.setattr(codec_dispatch, "registry", SimpleNamespace(
        get_meta=lambda name: {"SKILL_NAME": name} if own_skill else None, names=lambda: []))
    monkeypatch.setattr(codec_consent, "chat_consent_ok", lambda name, query, **k: asked.append(name) or True)
    monkeypatch.setattr(codec_dispatch, "run_skill", lambda skill, query, app="": ran.append(skill["name"]) or "done")
    name, said = chat._try_skill_by_name("terminal", "ls")
    if windows and not own_skill:
        assert (asked, ran) == ([], [])
        assert (name, said) == ("terminal", "The skill 'terminal' is turned off. It is not available on Windows yet.")
        assert codec_claim_check.result_backs_claim(said) is False, "the model may not say that it ran"
    else:
        assert (asked, ran, said) == (["terminal"], ["terminal"], "done")


def test_every_name_the_chat_and_auto_offer_is_a_skill_or_is_left_out(monkeypatch, tmp_path):
    """The lists in the code name Mac skills too; what is offered comes from the registry."""
    monkeypatch.setattr(shared, "_AGENTS_DIR", str(tmp_path))
    monkeypatch.setattr(palette, "_mcp_servers", lambda: [])
    for windows, heading, other in ((False, "Mac", "PC"), (True, "PC", "Mac")):
        _play(monkeypatch, windows)
        registry = SkillRegistry(str(REPO / "skills"))
        registry.scan()
        monkeypatch.setattr(codec_dispatch, "registry", registry)
        offered = palette.mentions()["skills"]
        assert heading in {s["group"] for s in offered} and other not in {s["group"] for s in offered}
        names = {s["name"] for s in offered} | set(codec_auto_router.candidate_skills(web=True))
        assert names <= set(registry.names())
        assert bool(names & set(NOT_ON_WINDOWS)) is not windows
        tools = codec_auto_router.build_tools(sorted(names), codec_auto_router.crews(), codec_auto_router.native_tools())
        assert not (windows and MAC_WORDS.search(json.dumps(tools)))


# ── pictures ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("answer", ["", "A red bicycle."])
def test_a_picture_gets_an_answer_or_one_plain_sentence(client, on_windows, monkeypatch, no_request, answer):
    asked = []
    monkeypatch.setattr(codec_vision, "describe_sync", lambda b64, prompt, **k: asked.append((b64, prompt)) or answer)
    monkeypatch.setattr(codec_vision, "_vision_config", lambda: ("local", "", "https://models.example.com/v1", "sees-1"))
    in_chat = chat._chat_vision_response({"images": ["QUJD"]}, [{"role": "user", "content": "what is this?"}])
    alone = client.post("/api/vision", json={"image": "QUJD", "prompt": "what is this?"})
    assert asked == [("QUJD", "what is this?")] * 2
    if answer:
        assert in_chat == alone.json() == {"response": answer, "model": "sees-1"}
    else:
        assert in_chat.status_code == alone.status_code == 502
        assert json.loads(in_chat.body) == alone.json() == {"error": vision.PICTURE_NOT_READ}


def test_a_picture_that_takes_long_does_not_stop_the_pages(loop_env, on_windows, monkeypatch):  # noqa: F811
    hold = Hold(result="A red cat.")
    monkeypatch.setattr(codec_vision, "describe_sync", hold)
    monkeypatch.setattr(codec_win_supervisor, "jlist", lambda: [])
    TestClient(loop_env.app).get("/api/status")     # the first answer also loads what it needs
    loop_thread, status, took, reply = _run(loop_env.app, hold, {
        "messages": [{"role": "user", "content": "what is this"}], "images": ["aGVsbG8="], "stream": False, "tools": False})
    assert _problems(loop_thread, hold, status, took) == []
    assert reply.status_code == 200 and reply.json()["response"] == "A red cat." and loop_env.model_calls == []


# ── a chat without a model ───────────────────────────────────────────────────

def test_a_dead_model_address_says_what_to_check(env, on_windows, monkeypatch):  # noqa: F811
    asked = []

    def dies(before):
        def stream(messages, **k):
            asked.append(k["base_url"])
            yield from before
            yield codec_llm.STREAM_ERROR
        return stream
    Path(codec_config.CONFIG_PATH).write_text("{}", encoding="utf-8")
    monkeypatch.setattr(codec_llm, "stream", dies([]))
    said = env.post(True).text
    assert said.startswith("*The model did not answer. Check that Ollama is running, or that the model address and key "
                           "in Settings are right, then try again.*")
    assert asked == ["http://localhost:11434/v1"], "no address saved: Ollama's own"
    monkeypatch.setattr(codec_llm, "stream", dies(["Half an ans"]))
    said += env.post(True).text
    assert "Half an ans\n\n*Warning: reply interrupted — the model stopped answering. Check that Ollama" in said
    assert "local model" not in said and not MAC_WORDS.search(said)


# ── settings ─────────────────────────────────────────────────────────────────

def test_settings_show_what_is_true_there_and_what_was_saved_wins(monkeypatch, tmp_path):
    file = tmp_path / "config.json"
    monkeypatch.setattr(config_routes, "config_path", lambda: str(file))

    def shown(windows):
        _play(monkeypatch, windows)
        return asyncio.run(config_routes.get_config())
    mac, here = shown(False), shown(True)
    assert {s: list(v) for s, v in here.items()} == {s: list(v) for s, v in mac.items()}, "the page's shape"
    assert mac["llm"]["llm_provider"] == "mlx" and mac["tts"]["tts_engine"] == "kokoro"
    assert (here["llm"]["llm_provider"], here["llm"]["llm_base_url"]) == ("ollama", "http://localhost:11434/v1")
    assert (here["tts"]["tts_engine"], here["stt"]["stt_engine"]) == ("disabled", "disabled")
    assert here["wake"]["wake_word_enabled"] is False
    assert not re.search(r":808[345]|mlx|kokoro|whisper", json.dumps(here))
    file.write_text(json.dumps({"llm_provider": "openai", "llm_base_url": "https://models.example.com/v1",
                                "vision_base_url": "https://sees.example.com/v1"}), encoding="utf-8")
    here = shown(True)
    assert here["llm"]["llm_base_url"] == "https://models.example.com/v1" and here["llm"]["llm_provider"] == "openai"
    assert here["vision"]["vision_base_url"] == "https://sees.example.com/v1"


# ── speech ───────────────────────────────────────────────────────────────────

def test_the_voices_are_the_files_on_this_pc(client, on_windows, monkeypatch, tmp_path):
    import codec_win_speech
    monkeypatch.setattr(codec_win_speech, "VOICES", str(tmp_path))
    for name in ("am_adam.bin", "bf_emma.bin", "af_bella.bin.part"):
        (tmp_path / name).write_bytes(b"v")
    voices = client.get("/api/tts/voices").json()["voices"]
    assert [(v["id"], v["label"]) for v in voices] == [
        ("am_adam", "Adam, American English, male"), ("bf_emma", "Emma, British English, female")]


def test_the_wake_words_helpers_start_no_program(on_windows, monkeypatch, no_request, tmp_path):
    for name in ("run", "Popen"):
        monkeypatch.setattr(codec_core.subprocess, name, lambda *a, **k: pytest.fail("a program was started"))
    monkeypatch.setattr(codec_core, "TTS_ENGINE", "kokoro")
    monkeypatch.setattr(codec_core, "SESSION_ALIVE", str(tmp_path / "alive"))
    monkeypatch.setattr(codec_core, "TASK_QUEUE_FILE", str(tmp_path / "queue"))
    said = threading.Event()
    monkeypatch.setattr(codec_win, "speak", lambda text: said.set() or True)
    codec_core.speak_text("hello")
    assert said.wait(5)
    codec_core.close_session()


def test_the_connector_server_waits_for_no_speech_server(on_windows, monkeypatch, tmp_path):
    monkeypatch.setenv("CODEC_MCP_TRANSPORT", "http")   # loading the server sets it: put back after this test
    monkeypatch.syspath_prepend(str(REPO))
    import codec_mcp_http
    asked, served = [], []

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url):
            asked.append(url)
            return SimpleNamespace(status_code=200)
    for name in ("_load_skill_tools_into", "_register_memory_tools"):
        monkeypatch.setattr(codec_mcp, name, lambda m: None)
    monkeypatch.setattr(codec_mcp_http, "PersistentOAuthProvider", lambda **k: None)
    monkeypatch.setattr(codec_mcp_http, "_OAUTH_CHECK_CACHE", {"ts": 0.0, "value": None})
    monkeypatch.setattr(codec_mcp_http.uvicorn, "run", lambda app, **k: served.append(app))
    monkeypatch.setattr(codec_keychain, "get_oauth_state", lambda: "{}")
    monkeypatch.setattr(codec_config, "DB_PATH", str(tmp_path / "memory.db"))
    monkeypatch.setattr(codec_config, "QWEN_BASE_URL", "https://models.example.com/v1")
    codec_mcp_http.main()
    monkeypatch.setattr("httpx.AsyncClient", lambda **k: Client())
    r = TestClient(served[0]).get("/health")
    assert r.status_code == 200 and r.json()["checks"]["kokoro_tts"] == "not on Windows"
    assert asked == ["https://models.example.com/health"]


def test_a_call_still_needs_the_login_first(client, on_windows, monkeypatch):
    from starlette.websockets import WebSocketDisconnect
    for headers, code in (({"cf-connecting-ip": "203.0.113.7"}, 4401), ({"origin": "https://evil.example"}, 4403)):
        with pytest.raises(WebSocketDisconnect) as refused:
            with client.websocket_connect("/ws/voice", headers=headers) as call:
                call.receive_json()
        assert refused.value.code == code


# ── sign-in ──────────────────────────────────────────────────────────────────

def test_the_login_is_the_pin(client, on_windows, monkeypatch):
    monkeypatch.setattr(auth, "AUTH_PIN_HASH", "")
    monkeypatch.setattr(auth, "AUTH_TOUCHID_REMOTE", True)
    monkeypatch.setattr(auth, "_is_auth_compiled", lambda: True)
    monkeypatch.setattr(auth.subprocess, "run", lambda *a, **k: pytest.fail("a program was started"))
    offered = client.get("/api/auth/check").json()
    assert offered["available"] is offered["touchid_available"] is False
    assert offered["reason"] == "No PIN is set. Run CODEC's setup again and choose one."
    for headers in ({}, {"cf-connecting-ip": "203.0.113.7"}):
        r = client.post("/api/auth/verify", headers=headers)
        assert r.status_code == 403 and r.json() == {"error": "Use your PIN to sign in."}
    monkeypatch.setattr(auth, "AUTH_PIN_HASH", "set")
    offered = client.get("/api/auth/check").json()
    assert offered["available"] is offered["pin_available"] is True and "reason" not in offered


@pytest.mark.parametrize("picked, answer", [
    ("C:/Users/you/Projects", {"ok": True, "path": "C:\\Users\\you\\Projects"}), ("", {"ok": False, "cancelled": True})])
def test_the_folder_button_opens_the_picker_of_windows(client, on_windows, monkeypatch, picked, answer):
    monkeypatch.setattr(asyncio, "create_subprocess_exec", lambda *a, **k: pytest.fail("the Mac's picker was started"))
    monkeypatch.setattr(codec_win, "ask_folder", lambda *a: picked)
    assert client.post("/api/pick-folder").json() == answer


# ── one sentence each that names the computer ────────────────────────────────

def _asked_over_mcp(monkeypatch) -> str:
    asked = []
    monkeypatch.setattr(codec_ask_user, "ask", lambda question, **k: asked.append(question) or "Decline")
    assert codec_consent.mcp_http_consent_ok("clipboard", "read my Mac notes") is False
    return asked[0]


def _no_passkey(monkeypatch) -> str:
    with pytest.raises(codec_passkeys.PasskeyError) as refused:
        codec_passkeys.rp_for("http", "127.0.0.1:8090")
    return str(refused.value)


def _no_live_link(monkeypatch) -> str:
    monkeypatch.setattr(codec_outside_live, "_open_record", lambda hid: {"state": "open"})
    monkeypatch.setattr(codec_outside_live, "_origin", lambda rec: "http://127.0.0.1:9")
    monkeypatch.setattr(codec_outside_live.codec_outside, "link_token", lambda rec, which: "")
    with pytest.raises(codec_outside_live.LiveGone) as gone:
        asyncio.run(codec_outside_live.at_mac("a" * 32))
    return str(gone.value)


def _connection_form(monkeypatch) -> str:
    app = {"client_name": "Notes for my Mac", "redirect_uri": "https://claude.ai/back"}
    return codec_mcp_consent._form("r1", app).body.decode("utf-8")


def _outside_refusal(monkeypatch) -> str:
    monkeypatch.setattr(outside.codec_outside, "enabled", lambda: True)
    refusal, caller = outside._caller_gate(SimpleNamespace(headers={"x-forwarded-for": "203.0.113.7"}, client=None))
    assert caller is None
    return refusal.body.decode("utf-8")


def _push_is_off(monkeypatch) -> str:
    monkeypatch.setattr(codec_push, "enabled", lambda: False)
    return push.push_test().body.decode("utf-8")


def _login_setting(monkeypatch) -> str:
    asked = SimpleNamespace(headers={"cf-connecting-ip": "203.0.113.7"}, client=None)
    return config_routes._login_key_refusal(asked, {"auth_enabled": False}, {"auth_enabled": True}).body.decode("utf-8")


def _claude_card(monkeypatch) -> str:
    return claude_jobs.card({"action": "crew", "name": "deep_research", "request": "Compare my Mac with a laptop"})


def _compare_label(monkeypatch) -> str:
    return compare.local_endpoint({"llm_base_url": "http://localhost:11434/v1", "llm_model": "small-1"})["label"]


@pytest.mark.parametrize("said_by", [_asked_over_mcp, _no_passkey, _no_live_link, _connection_form, _outside_refusal,
                                     _push_is_off, _login_setting, _claude_card, _compare_label],
                         ids=lambda f: f.__name__.strip("_"))
def test_an_answer_names_the_computer_and_nothing_else_changes(monkeypatch, said_by):
    """What the owner, a program or a model wrote ("my Mac" in these) stays as it is."""
    _play(monkeypatch, False)
    mac = said_by(monkeypatch)
    assert re.search(r"\b(this|the) Mac\b", mac)
    _play(monkeypatch, True)
    assert said_by(monkeypatch) == mac.replace("this Mac", "this PC").replace("at the Mac", "at the PC")


def test_a_push_names_the_computer(monkeypatch):
    for windows in (False, True):
        _play(monkeypatch, windows)
        for kind, (_switch, title, body, url, _ttl, _urgency) in codec_push.KINDS.items():
            said = codec_push.payload(kind)
            assert said == {"kind": kind, "title": title, "url": url,
                            "body": body.replace("your Mac", "your PC") if windows else body}
            assert not (windows and MAC_WORDS.search(title + said["body"]))


def test_compare_names_the_owners_own_address(on_windows):
    cfg = {"llm_base_url": "https://models.example.com/v1", "llm_model": "org/big-2"}
    assert compare.local_endpoint(cfg)["label"] == "big 2 (models.example.com)"


def test_auto_compare_and_mail_ask_where_the_chat_asks_when_no_address_is_set(monkeypatch):
    asked, mail = [], [{"sender": "a@example.com", "subject": "Hello", "snippet": "hi"}]
    monkeypatch.setattr(codec_email_triage, "_load_cfg", lambda: {})
    monkeypatch.setattr(codec_llm, "call", lambda messages, **k: asked.append(k["base_url"]) or "[]")
    here = "http://localhost:11434/v1" if sys.platform == "win32" else "http://localhost:8083/v1"
    assert codec_auto_router._llm_target({})[0] == compare.local_endpoint({})["base_url"] == here
    for windows, address in ((False, "http://localhost:8083/v1"), (True, "http://localhost:11434/v1")):
        _play(monkeypatch, windows)
        assert codec_email_triage.classify(mail)[0]["category"] == "unclassified" and asked.pop() == address


# ── answers that are another sentence there ──────────────────────────────────

def test_a_skill_that_hangs_blames_no_mac_prompt(on_windows):
    said = codec_dispatch.timeout_message("google_calendar", 60)
    assert said == "google calendar timed out after 60 seconds. Try again in a moment."


def test_the_audit_check_says_why_it_could_not_check(monkeypatch, tmp_path):
    monkeypatch.setattr(codec_keychain, "get_audit_hmac_secret", lambda: None)
    log = tmp_path / "audit.log"
    log.write_text('{"event": "x"}\n', encoding="utf-8")
    for windows, said in ((False, "Keychain unavailable"), (True, "protected storage of Windows")):
        _play(monkeypatch, windows)
        found = codec_audit.verify_audit_log(log)
        assert found["integrity_ok"] is False and said in found["error"]
        assert not (windows and MAC_WORDS.search(found["error"]))


def test_a_backup_goes_in_place_with_the_retry_windows_needs(monkeypatch, tmp_path):
    """Loading codec_jsonstore is what gives os.replace its retry there; a backup script may not have loaded it."""
    monkeypatch.setattr(codec_backup, "CODEC_HOME", str(tmp_path))
    monkeypatch.setitem(sys.modules, "codec_jsonstore", None)
    _play(monkeypatch, False)
    assert codec_backup._ensure_dir() == tmp_path / "backups"
    _play(monkeypatch, True)
    with pytest.raises(ImportError):
        codec_backup._ensure_dir()


def test_the_backup_report_says_how_to_restore(monkeypatch, tmp_path):
    monkeypatch.setattr(codec_backup, "CODEC_HOME", str(tmp_path))
    _play(monkeypatch, False)
    mac = codec_backup.status_report().splitlines()
    assert "on this Mac's disk" in mac[0] and mac[-1].startswith("Restore on this Mac: python3 tools/codec_restore.py")
    _play(monkeypatch, True)
    here = codec_backup.status_report().splitlines()
    assert here[1:-1] == mac[1:-1] and "on this PC's disk" in here[0]
    assert "~/.codec/python/python.exe tools/codec_restore.py list" in here[-1]
    assert not MAC_WORDS.search("\n".join(here))


def test_an_added_skill_says_how_to_restart(monkeypatch):
    _play(monkeypatch, False)
    assert codec_marketplace._restart() == "pm2 restart ava-autopilot"
    _play(monkeypatch, True)
    assert codec_marketplace._restart() == "choose Stop CODEC in the Start menu, then open CODEC again"
    monkeypatch.setattr(codec_win_supervisor, "quit_all", lambda: True)
    assert codec_win_supervisor.main(["quit"]) == 0     # what the entry runs: closing the page alone stops nothing
    installer = (REPO / "install.ps1").read_text(encoding="utf-8")
    assert "'Stop CODEC.lnk'" in installer and """'"' + $sup + '" quit'""" in installer


def test_claude_is_told_what_computer_this_is(monkeypatch):
    for name in ("_load_skill_tools_into", "_register_memory_tools"):
        monkeypatch.setattr(codec_mcp, name, lambda m: None)
    monkeypatch.setattr(codec_config, "claude_jobs_enabled", lambda: True)
    for windows, computer, line in (
            (False, "Mac", "Voice-controlled computer agent with 50+ skills"),
            (True, "PC", "CODEC, a computer agent on the owner's Windows PC: its skills are the tools")):
        _play(monkeypatch, windows)
        jobs = []
        codec_mcp._register_job_tool(SimpleNamespace(tool=lambda: jobs.append))
        assert jobs[0].__doc__.startswith(f"Start a long job on the owner's {computer}, or look at one you started.")
        assert codec_mcp.build_mcp().instructions == line


# ── slash commands ───────────────────────────────────────────────────────────

def test_version_and_status_speak_of_what_is_there(monkeypatch):
    import requests
    asked = []
    monkeypatch.setattr(requests, "get", lambda url, **k: asked.append(url) or SimpleNamespace(status_code=200))
    monkeypatch.setattr(codec_slash_commands, "_git_short_sha", lambda folder: "abc1234")
    monkeypatch.setattr(codec_slash_commands, "_load_config", lambda: {"llm_base_url": "https://models.example.com/v1/"})
    _play(monkeypatch, False)
    mac = codec_slash_commands._cmd_version([]) + codec_slash_commands._cmd_status([])
    assert "abc1234" in mac and "macOS" in mac and "Whisper STT" in mac
    assert asked[:3] == [f"http://localhost:{port}/v1/models" for port in (8083, 8084, 8085)]
    _play(monkeypatch, True)
    asked.clear()
    here = codec_slash_commands._cmd_version([]) + codec_slash_commands._cmd_status([])
    assert __version__ in here and "Windows" in here and "Chat model" in here and not MAC_WORDS.search(here)
    assert asked[0] == "https://models.example.com/v1/models" and not any(":808" in url for url in asked)
