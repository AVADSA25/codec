"""Model ids by role: codec_models.resolve / default_for (P-057).

docs/MODEL-RESOLVE-DESIGN.md. codec_models is the one place holding default
model ids; every other Python file names a role. Config is read only from
tmp_path (codec_config.CONFIG_PATH patched) or passed in, never the real
~/.codec and never a fake HOME.
"""
from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import codec_config
import codec_models  # noqa: E402
from platform_twins import not_on_windows  # noqa: E402

KEYS = {"chat": "llm_model", "agent": "llm_model", "plan": "llm_model", "voice": "voice_model",
        "vision": "vision_model", "ui_tars": "ui_tars_model", "stt": "stt_model", "tts": "tts_model"}
ROLES = list(KEYS) + ["research"]
HUB_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*")

# Lines outside codec_models.py and tests/ allowed to hold an mlx-community/ id, by exact text.
ALLOWED = {
    # The setup wizard's prompts and the values it writes; it imports nothing from CODEC.
    ("setup_codec.py", 'config["llm_model"] = ask_text("Model name", "mlx-community/Qwen3.6-35B-A3B-4bit")'),
    ("setup_codec.py", 'config["tts_model"] = "mlx-community/Kokoro-82M-bf16"'),
    ("setup_codec.py", 'config["stt_model"] = ask_text("Whisper model", "mlx-community/whisper-large-v3-turbo")'),
}


def _scan(paths, root=REPO):
    """(path, stripped line) for every line holding an mlx-community/ id."""
    hits = []
    for rel in paths:
        text = (root / rel).read_text(encoding="utf-8", errors="replace")
        hits += [(rel, line.strip()) for line in text.splitlines() if "mlx-community/" in line]
    return hits


def _tracked_python():
    try:
        out = subprocess.run(["git", "-C", str(REPO), "ls-files", "*.py"],
                             capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        pytest.skip("git is not available")
    if out.returncode != 0 or not out.stdout.strip():
        pytest.skip("not a git checkout")
    return [p for p in out.stdout.split()
            if not p.startswith("tests/") and p != "codec_models.py" and (REPO / p).is_file()]


@pytest.fixture
def config_file(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    monkeypatch.setattr(codec_config, "CONFIG_PATH", str(path))

    def write(**cfg):
        path.write_text(json.dumps(cfg))
        return cfg
    return write


# ── The contract ─────────────────────────────────────────────────────────────

def test_every_role_has_a_hub_id_default_and_resolves_to_it_with_no_config():
    for role in ROLES:
        default = codec_models.default_for(role)
        assert HUB_ID.fullmatch(default) and not default.startswith("/"), role
        assert codec_models.resolve(role, {}) == default, role
    assert codec_models.default_for("chat") == codec_models.DEFAULT_MODEL
    assert codec_models.default_for("research") == codec_models.RESEARCH_MODELS["35b"]


@pytest.mark.parametrize("role", list(KEYS))
def test_each_role_reads_its_key_byte_for_byte(role):
    odd = " mlx-community/Some-Model_v2.1 "          # never stripped, never rewritten
    assert codec_models.resolve(role, {KEYS[role]: odd}) == odd
    for empty in ("", None, 5, ["x/y"]):
        assert codec_models.resolve(role, {"llm_model": None, KEYS[role]: empty}) == codec_models.default_for(role)


def test_roles_read_only_their_own_key():
    cfg = {"llm_model": "org/chat", "vision_model": "org/eyes", "stt_model": "org/ears",
           "tts_model": "org/mouth", "ui_tars_model": "org/hands"}
    got = {r: codec_models.resolve(r, cfg) for r in ROLES}
    assert got == {"chat": "org/chat", "agent": "org/chat", "plan": "org/chat", "voice": "org/chat",
                   "vision": "org/eyes", "ui_tars": "org/hands", "stt": "org/ears", "tts": "org/mouth",
                   "research": codec_models.default_for("research")}


def test_unknown_role_raises():
    with pytest.raises(ValueError):
        codec_models.resolve("chatt", {})
    with pytest.raises(ValueError):
        codec_models.default_for("")


def test_resolve_reads_config_path_when_no_cfg_is_given(config_file):
    config_file(llm_model="org/from-file", stt_model="org/stt-file")
    assert codec_models.resolve("chat") == "org/from-file"
    assert codec_models.resolve("stt") == "org/stt-file"
    assert codec_models.resolve("tts") == codec_models.default_for("tts")


def test_voice_rule_pinned_then_the_model_the_local_server_holds():
    assert codec_models.resolve("voice", {"voice_model": "org/pinned", "llm_model": "org/a"}) == "org/pinned"
    assert codec_models.resolve("voice", {"llm_model": "org/a"}) == "org/a"
    on_cloud = {"llm_model": "cloud-x", "llm_base_url": "https://api.example.com/v1",
                "extra_models": [{"id": "cloud-x", "base_url": "https://api.example.com/v1"}],
                "llm_local_restore": {"llm_model": "org/local", "llm_base_url": "http://localhost:8083/v1"}}
    assert codec_models.resolve("voice", on_cloud) == "org/local", "voice never names a cloud id"
    assert codec_models.resolve("chat", on_cloud) == "cloud-x", "chat follows the picker"


def test_defaults_are_the_manifest_ids_of_their_kind():
    models = json.loads((REPO / "packaging/macos/models.json").read_text())["models"]
    kinds = {m["repo"]: (m["kind"], m["tier"]) for m in models}
    assert kinds[codec_models.default_for("chat")] == ("llm", "bundled")
    assert kinds[codec_models.default_for("stt")][0] == "stt"
    assert kinds[codec_models.default_for("vision")][0] == "vision"
    assert kinds[codec_models.default_for("research")][0] == "llm"
    assert codec_models.TEXT_ONLY_MODELS == {codec_models.DEFAULT_MODEL}


# ── Only codec_models holds ids ──────────────────────────────────────────────

def test_only_codec_models_holds_ids_outside_the_allowlist():
    hits = set(_scan(_tracked_python()))
    assert hits - ALLOWED == set(), "name a role (codec_models.resolve / default_for) instead"
    assert ALLOWED - hits == set(), "an allowlisted line is gone: drop it from ALLOWED"


def test_scan_finds_a_planted_literal(tmp_path):
    (tmp_path / "planted.py").write_text('MODEL = "mlx-community/Planted-1B"\nOTHER = 1\n')
    assert _scan(["planted.py"], root=tmp_path) == [("planted.py", 'MODEL = "mlx-community/Planted-1B"')]


# ── Call sites name their role ───────────────────────────────────────────────

def test_shared_data_points_at_codec_models():
    import codec_agents
    import codec_setup
    import codec_vision
    from routes import transcribe, tts
    assert codec_agents.DEEP_RESEARCH_MODELS == codec_models.RESEARCH_MODELS
    assert codec_agents.DEEP_RESEARCH_DEFAULT == codec_models.default_for("research")
    assert codec_setup.BUNDLED_LOCAL_MODEL == codec_models.DEFAULT_MODEL
    assert codec_vision._TEXT_ONLY_MODELS is codec_models.TEXT_ONLY_MODELS
    assert transcribe.DEFAULT_MODEL == codec_models.default_for("stt")
    assert tts._DEFAULT_MODEL == codec_models.default_for("tts")


QWEN36 = "mlx-community/Qwen3.6-35B-A3B-4bit"
QWEN4 = "lmstudio-community/Qwen4-35B-A3B-MLX-4bit"
QWEN4_SPLASH = "unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_M"
Q27 = "mlx-community/Qwen3.8-27B-4bit"


@not_on_windows("crews use the model of the settings there; tests/test_win_service_callers.py checks that")
def test_research_runs_on_the_strong_model_the_server_holds():
    """The server holds one model and refuses every other id, so both keys name that
    one, a model CODEC has never heard of included. Small models, local fine-tunes
    and names without a size do not count."""
    assert codec_models.RESEARCH_MODELS == {"35b": QWEN36, "27b": Q27}
    for held in (QWEN36, QWEN4, QWEN4_SPLASH, Q27, "org/Qwen9-40B-GGUF:Q4_K_M"):
        for key in ("35b", "27b"):
            assert codec_models.research_model(key, {"llm_model": held}) == held, (key, held)
    for weak in ("org/voice-finetune", "org/Qwen3-8B-4bit", "org/Qwen3.5-4b", "/Users/x/SLM/model-voice-35b"):
        assert codec_models.research_model("35b", {"llm_model": weak}) == QWEN36, weak
        assert codec_models.research_model("27b", {"llm_model": weak}) == Q27, weak
    on_cloud = {"llm_model": "cloud-x", "llm_base_url": "https://api.example.com/v1",
                "extra_models": [{"id": "cloud-x", "base_url": "https://api.example.com/v1"}],
                "llm_local_restore": {"llm_model": QWEN4, "llm_base_url": "http://localhost:8083/v1"}}
    assert codec_models.research_model("35b", on_cloud) == QWEN4, "the local server's model, not the cloud id"
    with pytest.raises(KeyError):
        codec_models.research_model("8b", {})


def test_research_model_reads_config_path_when_no_cfg_is_given(config_file):
    config_file(llm_model=QWEN4)
    assert codec_models.research_model("35b") == QWEN4


@not_on_windows("crews use the model of the settings there; tests/test_win_service_callers.py checks that")
def test_deep_research_resolver_never_names_a_35b_the_server_does_not_hold(monkeypatch):
    import codec_agents
    on4 = {"llm_model": QWEN4}
    for req in (None, "", "35b", " 35B ", QWEN36, QWEN4, "org/voice-finetune", 7):
        assert codec_agents.resolve_deep_research_model(req, on4) == QWEN4, req
    # Splash holds the GGUF build under its own id and answers 404 to any other (28 Dec 2026)
    on_splash = {"llm_model": QWEN4_SPLASH}
    for req in (None, "35b", QWEN36, QWEN4, QWEN4_SPLASH, "org/voice-finetune"):
        assert codec_agents.resolve_deep_research_model(req, on_splash) == QWEN4_SPLASH, req
    on36 = {"llm_model": QWEN36}
    for req in (None, "35b", QWEN4, "org/voice-finetune"):
        assert codec_agents.resolve_deep_research_model(req, on36) == QWEN36, req
    for req in ("27b", Q27):
        assert codec_agents.resolve_deep_research_model(req, on4) == QWEN4, req
        assert codec_agents.resolve_deep_research_model(req, {"llm_model": "org/small-4b"}) == Q27, req
    monkeypatch.setattr(codec_agents, "_cfg", lambda: on4)
    assert codec_agents.resolve_deep_research_model(None) == QWEN4, "reads the crews' config by default"


def test_the_chat_page_research_picker_sends_keys_not_hub_ids():
    page = (REPO / "codec_chat.html").read_text(encoding="utf-8")
    picker = page.split('id="researchModelSelect"', 1)[1].split("</select>", 1)[0]
    assert re.findall(r'<option value="([^"]+)"', picker) == ["35b"]
    assert not HUB_ID.search(picker), "the page names a key; codec_models picks the id"


def test_crews_name_the_agent_role(monkeypatch):
    import codec_agents
    monkeypatch.setattr(codec_agents, "_cfg", lambda: {})
    assert codec_agents._qwen_model() == codec_models.DEFAULT_MODEL
    monkeypatch.setattr(codec_agents, "_cfg", lambda: {"llm_model": "org/crew"})
    assert codec_agents._qwen_model() == "org/crew"


def test_the_project_runner_and_planner_name_their_roles(config_file):
    """E-14: the runner and planner held their own model literal; they now ask
    codec_models per call (runner "agent", planner "plan"), so a switch is followed."""
    import codec_agent_plan
    import codec_agent_runner
    config_file()
    assert codec_agent_runner._qwen_model() == codec_models.default_for("agent")
    assert codec_agent_plan._qwen_model() == codec_models.default_for("plan")
    config_file(llm_model="org/switched")
    assert codec_agent_runner._qwen_model() == "org/switched"
    assert codec_agent_plan._qwen_model() == "org/switched"


def _skill(name):
    spec = importlib.util.spec_from_file_location(f"_p057_{name}", REPO / "skills" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@not_on_windows("no model server of CODEC's there; tests/test_win_skills.py has the twin")
def test_translate_names_the_model_the_local_server_holds(config_file, monkeypatch):
    import codec_llm
    sent = []
    monkeypatch.setattr(codec_llm, "call", lambda msgs, **kw: sent.append(kw["model"]) or "bonjour")
    mod = _skill("translate")
    config_file(llm_model="org/local-chat")
    assert mod.run("translate hello to french") == "hello -> bonjour"
    config_file(llm_model="cloud-x", llm_base_url="https://api.example.com/v1",
                extra_models=[{"id": "cloud-x", "base_url": "https://api.example.com/v1"}],
                llm_local_restore={"llm_model": "org/restore", "llm_base_url": "http://localhost:8083/v1"})
    mod.run("translate hello to french")
    assert sent == ["org/local-chat", "org/restore"]


@not_on_windows("the Mac's screencapture and model server; Windows: tests/test_win_skills.py")
def test_screenshot_text_names_the_model_the_server_holds(monkeypatch, tmp_path):
    import functools
    import tempfile

    import requests
    mod = _skill("screenshot_text")
    monkeypatch.setattr(tempfile, "NamedTemporaryFile", functools.partial(tempfile.NamedTemporaryFile, dir=tmp_path))
    sent = []

    class _R:
        def json(self):
            return {"choices": [{"message": {"content": "a screen"}}]}
    monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: None)
    monkeypatch.setattr(requests, "post", lambda url, json=None, **k: sent.append(json["model"]) or _R())
    monkeypatch.setattr(codec_models, "_load_config", lambda: {"llm_model": "org/local-chat"})
    assert mod.run("read my screen") == "a screen"
    assert sent == ["org/local-chat"]
