"""The model that runs on a Windows PC itself (docs/WINDOWS-PORT-DESIGN.md, stage 2). No download, no model, no server."""
import hashlib
import io
import json
import re
import sys
import time
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
import codec_config  # noqa: E402
import codec_models  # noqa: E402
import codec_portable  # noqa: E402
import codec_setup  # noqa: E402
import codec_vision  # noqa: E402
import codec_win  # noqa: E402
import codec_win_llm as llm  # noqa: E402
import codec_win_speech as speech  # noqa: E402
import codec_win_supervisor  # noqa: E402
import win_llm_server as server  # noqa: E402

GB = 1024 ** 3


@pytest.fixture
def pc(tmp_path, monkeypatch):
    """A PC with 16 GB and Microsoft's C++ files, a config.json and a model folder of its own."""
    path = tmp_path / "config.json"
    path.write_text("{}")
    monkeypatch.setattr(codec_config, "CONFIG_PATH", str(path))
    monkeypatch.setattr(codec_portable, "WINDOWS", True)
    monkeypatch.setattr(codec_win, "memory", lambda: (6 * GB, 16 * GB - 300 * 1024 ** 2))
    monkeypatch.setattr(speech, "runtime_missing", lambda: "")
    monkeypatch.setattr(llm, "FOLDER", str(tmp_path / "llm"))
    listed = json.loads(Path(llm.LIST).read_text(encoding="utf-8"))
    for e in listed["files"]:
        e["size"] = min(e["size"], 2000)             # Windows writes every byte of a large empty file
    small = tmp_path / "llm.json"
    small.write_text(json.dumps(listed), encoding="utf-8")
    monkeypatch.setattr(llm, "LIST", str(small))
    monkeypatch.setattr(codec_setup, "_store_key", lambda key: "")
    monkeypatch.setattr(codec_setup, "_DL", {"state": "idle"})
    monkeypatch.setattr(codec_models, "restart_for_switch", lambda: (False, "test"))
    return path


def _put_files():
    for e in llm.files():
        target = Path(speech.target(e, llm.FOLDER))
        if "unpack" in e:
            target.mkdir(parents=True)
            (target / "llama-server.exe").write_bytes(b"x")
        else:
            target.write_bytes(bytes(e["size"]))


def test_every_file_is_pinned_to_one_published_version(monkeypatch):
    listed = json.loads(Path(llm.LIST).read_text(encoding="utf-8"))["files"]
    for e in listed:
        assert re.fullmatch(r"[0-9a-f]{64}", e["sha256"]) and e["size"] > 1000, e
        assert re.match(r"https://huggingface\.co/Qwen/[\w.-]+/resolve/[0-9a-f]{40}/|"
                        r"https://github\.com/ggml-org/llama\.cpp/releases/download/b\d+/", e["url"]), e["url"]
    for machine in ("x64", "arm64"):
        monkeypatch.setattr(speech, "machine", lambda m=machine: m)
        assert [("cpu-" + machine in e["url"]) for e in llm.files() if "unpack" in e] == [True] and len(llm.files()) == 3


class _Web:
    """requests.get that loses the connection after `cut` bytes, once."""
    def __init__(self, body, cut):
        self.body, self.cut, self.asked = body, cut, []

    def get(self, url, headers=None, **k):
        start = int((headers or {}).get("Range", "bytes=0-")[6:-1])
        self.asked.append(start)
        self.status_code, self.rest = (206 if start else 200), self.body[start:]
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def raise_for_status(self):
        pass

    def iter_content(self, size):
        if self.cut:
            yield self.rest[:self.cut]
            self.cut = 0
            raise ConnectionResetError("lost")
        yield self.rest


def test_a_download_that_was_cut_goes_on_and_a_damaged_rest_is_thrown_away(tmp_path):
    body = b"0123456789" * 50
    entry = {"url": "https://example.com/x", "size": len(body), "sha256": hashlib.sha256(body).hexdigest(), "to": "m.gguf"}
    web = _Web(body, 120)
    with pytest.raises(ConnectionResetError):
        speech.get(entry, web, folder=str(tmp_path), go_on=True)
    assert [p.name for p in tmp_path.iterdir()] == ["m.gguf.part"]
    speech.get(entry, web, folder=str(tmp_path), go_on=True)
    assert web.asked == [0, 120] and (tmp_path / "m.gguf").read_bytes() == body

    (tmp_path / "m.gguf").unlink()
    (tmp_path / "m.gguf.part").write_bytes(b"X" * 120)
    with pytest.raises(ValueError):
        speech.get(entry, web, folder=str(tmp_path), go_on=True)
    assert list(tmp_path.iterdir()) == []


def test_only_the_server_comes_out_of_the_archive(tmp_path):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name in ("llama-server.exe", "llama-server-impl.dll", "llama-common.dll", "llama.dll", "mtmd.dll", "ggml.dll",
                     "ggml-base.dll", "ggml-cpu-haswell.dll", "libomp.dll", "llama-cli.exe", "ggml-rpc.dll", "rpc-server.exe"):
            z.writestr(name, name)
    body = out.getvalue()
    entry = {"url": "https://example.com/x", "size": len(body), "sha256": hashlib.sha256(body).hexdigest(), "unpack": "program"}
    speech.get(entry, _Web(body, 0), folder=str(tmp_path), keep=llm._KEEP)
    assert sorted(p.name for p in (tmp_path / "program").iterdir()) == [
        "ggml-base.dll", "ggml-cpu-haswell.dll", "ggml.dll", "libomp.dll", "llama-common.dll", "llama-server-impl.dll",
        "llama-server.exe", "llama.dll", "mtmd.dll"]


def test_the_server_is_for_this_pc_only():
    said = llm.command()
    assert said[said.index("--host") + 1] == "127.0.0.1" and said[said.index("--cors-origins") + 1] == "localhost"
    assert not {"--tools", "--agent", "--ui-mcp-proxy", "--props", "--api-key"} & set(said)
    assert "/" not in said[said.index("-m") + 1] and said[said.index("--alias") + 1] == llm.MODEL_ID


def test_the_connect_screen_offers_downloads_and_chooses_it(pc, monkeypatch):
    s = codec_setup.status()
    assert s["local_available"] and s["local_models"] == [] and "slow" in s["local_note"] and s["download_bytes"] == llm.size()
    refused = codec_setup.set_provider("local")
    assert refused["ok"] is False and "not downloaded yet" in refused["error"] and pc.read_text() == "{}"

    monkeypatch.setattr(llm, "fetch", _put_files)
    assert codec_setup.start_download()["ok"]
    for _ in range(100):
        if codec_setup.download_status()["state"] != "running":
            break
        time.sleep(0.05)
    assert codec_setup.download_status()["state"] == "done", codec_setup.download_status()
    assert [m["id"] for m in codec_setup.status()["local_models"]] == [llm.MODEL_ID]

    assert codec_setup.set_provider("local", model="somebody/else")["ok"]
    saved = json.loads(pc.read_text())
    assert (saved["llm_base_url"], saved["llm_model"]) == (codec_setup.LOCAL_BASE_URL, llm.MODEL_ID)
    monkeypatch.setattr(llm, "start", lambda: False)
    assert "did not start" in codec_setup.verify()["detail"]
    assert codec_vision._own_address() == (codec_setup.LOCAL_BASE_URL, llm.MODEL_ID), "it sees pictures itself"
    assert codec_models.discover_local()[0]["id"] == llm.MODEL_ID


@pytest.mark.parametrize("cfg, runs", [
    ({}, False), ({"llm_base_url": "http://localhost:11434/v1"}, False),
    ({"llm_base_url": "http://127.0.0.1:8083/v1"}, True), ({"llm_base_url": "http://localhost:8083/v1"}, True),
    ({"llm_base_url": "https://cloud.example/v1", "llm_local_restore": {"llm_base_url": "http://127.0.0.1:8083/v1"}}, True)])
def test_the_service_runs_only_when_the_model_was_chosen(pc, monkeypatch, capsys, cfg, runs):
    started = []

    class Proc:
        pid = 7

        def __init__(self, command, **k):
            started.append((command, k["cwd"]))

        def wait(self):
            return 3

        def kill(self):
            pass
    monkeypatch.setattr(server.subprocess, "Popen", Proc)
    monkeypatch.setattr(codec_win_supervisor, "_job", lambda: lambda proc: None)
    pc.write_text(json.dumps(cfg))
    assert server.main() == 0 and started == [], "nothing is downloaded"
    _put_files()
    assert server.main() == (1 if runs else 0) and bool(started) is runs
    if runs:
        assert started == [(llm.command(), llm.FOLDER)] and "ended with code 3" in capsys.readouterr().out
        monkeypatch.setattr(codec_win, "memory", lambda: (4 * GB, 8 * GB))
        assert server.main() == 0 and len(started) == 1


def test_the_chat_sends_less_to_the_small_model_unless_the_owner_set_a_number(pc, monkeypatch):
    from routes.chat import CHAT_PROMPT_TOKEN_BUDGET, _prompt_token_budget
    own = {"llm_base_url": "http://127.0.0.1:8083/v1"}
    assert _prompt_token_budget(own) == llm.PROMPT_TOKENS
    assert _prompt_token_budget({**own, "chat_prompt_token_budget": 9000}) == 9000
    assert _prompt_token_budget({"llm_base_url": "https://cloud.example/v1"}) == CHAT_PROMPT_TOKEN_BUDGET
    monkeypatch.setattr(codec_portable, "WINDOWS", False)
    assert _prompt_token_budget(own) == CHAT_PROMPT_TOKEN_BUDGET
