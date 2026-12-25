"""The doctor on Windows (codec_doctor, "Check my PC" in Settings > Connectors): same read-only check, other places.

They run on every system: `pc` is a made-up CODEC folder of a PC, and what Windows would answer is written down. A test
marked windows_only asks Windows itself.
"""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import urllib.error
from pathlib import Path
from types import SimpleNamespace

import pytest

import codec_doctor as cd
import codec_portable
import codec_win_supervisor
from platform_twins import windows_only

REPO = Path(__file__).resolve().parent.parent
NOW = 1_800_000_000.0
KEY = "sk-" + "ant-" + "api03-" + "Q7" * 20        # made up, and built here so that no key-shaped text is in the repo
MAC_WORDS = re.compile(r"\bmac\b|macos|keychain|pm2|launchctl|chmod|\bls -|terminal|finder|brew|lsof|/library/", re.I)


@pytest.fixture
def pc(tmp_path, monkeypatch):
    home, repo = tmp_path / "home", tmp_path / "repo"
    (home / ".codec" / "logs").mkdir(parents=True)
    repo.mkdir()
    ns = SimpleNamespace(codec=home / ".codec", repo=repo, home=home, open=set(), services=[], netstat="", ran=[], asked=[],
                         answer="up", paths=cd.Paths(
                             home=str(home), codec_dir=str(home / ".codec"), zshrc=str(home / ".zshrc"),
                             pm2_home=str(home / ".pm2"), app_logs=str(home / ".codec" / "logs"), repo=str(repo),
                             health_dir=str(home / ".codec" / "health"), messages_db=str(home / "none.db")))
    monkeypatch.setattr(codec_portable, "WINDOWS", True)
    monkeypatch.setattr(codec_portable, "open_to_others", lambda path: os.path.basename(path) in ns.open)
    monkeypatch.setattr(codec_win_supervisor, "jlist", lambda: ns.services)
    monkeypatch.setattr(cd, "_run", lambda cmd, timeout=15: ns.ran.append(cmd) or ns.netstat)
    monkeypatch.setattr(cd, "model_answers", lambda base, timeout=3: ns.asked.append(base) or ns.answer)
    ns.write = lambda name, data: ((ns.codec / name).parent.mkdir(exist_ok=True),
                                   (ns.codec / name).write_text(data if isinstance(data, str) else json.dumps(data)))
    ns.check = lambda: {c["id"]: c for c in cd.run(ns.paths, now=NOW)["checks"]}
    ns.service = lambda name, **env: {"name": name, "pid": 7, "pm2_env": {
        "status": "online", "pm_uptime": (NOW - 9000) * 1000, "pm_cwd": str(repo), **env}}
    return ns


def _texts(checks):
    return [text for c in checks.values() for text in (c["title"], c["detail"], c["fix"])]


def test_a_healthy_pc(pc):
    pc.write("config.json", {"llm_base_url": "https://models.example/v1", "llm_api_key": KEY})
    pc.write("logs/codec-dashboard.log", "x")
    pc.services = [pc.service("codec-dashboard")]
    report = cd.run(pc.paths, now=NOW)
    assert {c["id"]: c["status"] for c in report["checks"]} == {
        "config_backups": cd.OK, "mcp_servers": cd.OK, "logs": cd.OK, "listeners": cd.OK, "code_version": cd.NA,
        "health_beats": cd.INFO, "model_server": cd.OK}, "no row for ~/.zshrc and none for the five macOS switches"
    assert report["about"]["windows"] and report["about"]["pm2"] is True and report["permissions_note"] == ""
    assert [t for c in report["checks"] for t in (c["title"], c["detail"], c["fix"]) if MAC_WORDS.search(t)] == []
    assert "running install.ps1" in next(c["detail"] for c in report["checks"] if c["id"] == "code_version")
    assert KEY not in json.dumps(report) and pc.asked == ["https://models.example/v1"]
    assert cd.text_report(report).startswith("CODEC doctor")


def test_every_trouble_says_what_to_do_on_windows(pc):
    pc.write("config.json", {"llm_base_url": "http://localhost:11434/v1"})
    pc.write("backups/config-old.json", {"llm_api_key": KEY})
    pc.write("mcp_servers.json", {"servers": [{"headers": {"Authorization": "Bearer " + "k9" * 12}}]})
    pc.write("logs/codec-dashboard.log", "chat")
    pc.write("health/codec-telegram.json", {"ts": NOW - 86400, "ok": True, "consecutive_errors": 0, "cadence_s": 60,
                                            "stopped": False})
    pc.open = {"config-old.json", "mcp_servers.json", "codec-dashboard.log"}
    pc.netstat = "  TCP    0.0.0.0:8090    0.0.0.0:0    LISTENING    7\n"
    pc.answer = "refused"
    (pc.repo / ".git" / "logs").mkdir(parents=True)
    (pc.repo / ".git" / "logs" / "HEAD").write_text(f"{'0' * 40} {'a1' * 20} A B <a@example.com> {int(NOW) - 60} +0000\tpull\n")
    pc.services = [pc.service("codec-telegram")]
    got = pc.check()
    assert {k: c["status"] for k, c in got.items()} == {
        "config_backups": cd.FAIL, "mcp_servers": cd.FAIL, "logs": cd.WARN, "listeners": cd.WARN, "code_version": cd.WARN,
        "health_beats": cd.FAIL, "model_server": cd.FAIL}
    assert [t for t in _texts(got) if MAC_WORDS.search(t)] == [] and all(c["fix"] for c in got.values())
    assert got["config_backups"]["data"]["readable_by_others"] == 1 and "protected storage of Windows" in got["config_backups"]["detail"]
    assert got["mcp_servers"]["data"] == {"open_to_others": True, "keys": 1} and "Disable inheritance" in got["mcp_servers"]["fix"]
    assert got["logs"]["data"]["app_readable_by_others"] == 1
    assert got["listeners"]["data"]["codec"] == [{"service": "dashboard", "port": 8090}]
    assert got["code_version"]["fix"] == "Choose Stop CODEC in the Start menu, then open CODEC again."
    assert got["health_beats"]["fix"] == ("Choose Stop CODEC in the Start menu, then open CODEC again. If it happens again, read its log in "
                                          "the folder logs inside .codec in your user folder.")
    assert "Ollama" in got["model_server"]["fix"] and got["model_server"]["data"] == {"on_this_pc": True, "answer": "refused"}
    assert KEY not in json.dumps(got) and "k9k9" not in json.dumps(got) and str(pc.home) not in json.dumps(got)


def test_the_quieter_troubles_too(pc):
    (pc.repo / ".git").mkdir()
    pc.write("health/codec-telegram.json", {"ts": NOW - 5, "ok": False, "consecutive_errors": 99, "cadence_s": 60,
                                            "stopped": False})
    got = pc.check()
    assert got["health_beats"]["status"] == cd.WARN and "codec-telegram.log, in the folder logs" in got["health_beats"]["fix"]
    assert got["code_version"]["status"] == cd.INFO                          # git, but not one line of history yet
    (pc.repo / ".git" / "logs").mkdir()
    (pc.repo / ".git" / "logs" / "HEAD").write_text(f"{'0' * 40} {'a1' * 20} A B <a@example.com> {int(NOW)} +0000\tclone\n")
    assert pc.check()["code_version"]["detail"].startswith("CODEC's supervisor is not running")
    assert [t for t in _texts(got) + _texts(pc.check()) if MAC_WORDS.search(t)] == []


def test_files_only_the_owner_can_read_are_fine(pc):
    pc.write("mcp_servers.json", {"servers": []})
    pc.write("logs/codec-dashboard.log", "x")
    (pc.home / ".pm2" / "logs").mkdir(parents=True)
    (pc.home / ".pm2" / "logs" / "other.log").write_text("another program's PM2")
    pc.open = {"other.log"}
    got = pc.check()
    assert got["mcp_servers"]["status"] == got["logs"]["status"] == cd.OK and "the 1 log files" in got["logs"]["detail"]
    assert [t for t in _texts(got) if MAC_WORDS.search(t)] == []
    assert cd.default_paths().app_logs == os.path.join(os.path.expanduser("~"), ".codec", "logs")


def test_a_rights_list_that_cannot_be_read_does_not_end_the_check(pc, monkeypatch):
    def gone(path):
        raise FileNotFoundError(path)
    monkeypatch.setattr(codec_portable, "open_to_others", gone)
    pc.write("logs/codec-dashboard.log", "x")
    pc.write("mcp_servers.json", {"servers": []})
    got = pc.check()
    assert got["logs"]["data"]["app_readable_by_others"] == 0
    assert got["mcp_servers"]["status"] == cd.INFO and got["mcp_servers"]["detail"].startswith("This check could not run")


@pytest.mark.parametrize("base, answer, status, says", [
    ("", "up", cd.WARN, "No model is set up yet"), ("http://127.0.0.1:11434/v1", "up", cd.OK, "answers"),
    ("https://someone:hidden-word@models.example/v1", "timeout", cd.WARN, "gave no answer"),
    ("https://models.example/v1", "error", cd.FAIL, "Nothing answers"), ("http://[broken/v1", "up", cd.INFO, "not a valid address")])
def test_the_model_is_asked_wherever_it_runs(pc, base, answer, status, says):
    pc.write("config.json", {"llm_base_url": base})
    pc.answer = answer
    row = pc.check()["model_server"]
    assert row["status"] == status and says in row["detail"]
    assert "hidden-word" not in json.dumps(row) and "example" not in json.dumps(row)


@pytest.mark.parametrize("windows, base, direct", [
    (True, "http://localhost:11434/v1", True), (True, "https://models.example/v1", False), (False, "https://models.example/v1", True)])
def test_only_a_public_model_address_goes_through_the_proxy_of_the_pc(monkeypatch, windows, base, direct):
    used = []

    def build(*handlers):
        used.append([h.proxies for h in handlers])

        def refuse(url, timeout):
            raise urllib.error.URLError(ConnectionRefusedError())
        return SimpleNamespace(open=refuse)
    monkeypatch.setattr(codec_portable, "WINDOWS", windows)
    monkeypatch.setattr(cd.urllib.request, "build_opener", build)
    assert cd.model_answers(base) == "refused" and used == ([[{}]] if direct else [[]])


NETSTAT = """
Aktive Verbindungen

  Proto  Lokale Adresse         Remoteadresse          Status           PID
  TCP    0.0.0.0:135            0.0.0.0:0              ABH\ufffdREN         1040
  TCP    0.0.0.0:5357           0.0.0.0:0              ABH\ufffdREN         4
  TCP    127.0.0.1:8090         0.0.0.0:0              ABH\ufffdREN         9124
  TCP    127.0.0.1:8090         127.0.0.1:52110        HERGESTELLT     9124
  TCP    192.168.1.20:52111     203.0.113.7:443        HERGESTELLT     9124
  TCP    [::]:8091              [::]:0                 ABH\ufffdREN         9200
  TCP    [::1]:49669            [::]:0                 ABH\ufffdREN         4312
  UDP    0.0.0.0:5353           *:*                                    2768
"""


def test_open_ports_are_read_in_any_language_of_windows(pc):
    pc.netstat = NETSTAT
    assert cd.listeners() == [(1040, "0.0.0.0", 135), (4, "0.0.0.0", 5357), (9124, "127.0.0.1", 8090), (9200, "[::]", 8091),
                              (4312, "[::1]", 49669)]
    assert pc.ran[0][1:] == ["-ano"] and pc.ran[0][0].endswith("netstat.exe"), "Windows' own, not one found on the PATH"
    row = pc.check()["listeners"]
    assert row["data"]["codec"] == [{"service": "MCP server", "port": 8091}]
    assert row["data"]["other_ports"] == [135, 5357], "5357 is Windows' own device search, not a Vibe preview"


def test_a_letter_of_an_old_character_set_does_not_end_the_check(monkeypatch):
    monkeypatch.setattr(codec_portable, "WINDOWS", True)
    out = cd._run([sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'ABH\\xd6REN 7')"])
    assert out and out.startswith("ABH") and out.endswith("REN 7")


def test_without_netstat_the_ports_are_not_guessed(pc):
    pc.netstat = None
    row = pc.check()["listeners"]
    assert row["status"] == cd.INFO and "netstat" in row["detail"]


@windows_only
def test_windows_lists_a_port_this_test_opened():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        assert (os.getpid(), "127.0.0.1", s.getsockname()[1]) in cd.listeners()


def test_services_come_from_the_supervisor(pc):
    pc.services = [pc.service("codec-dashboard"), pc.service("codec-observer", status="stopped"), "not a service"]
    assert [(x["name"], x["status"], x["started"]) for x in cd.pm2_procs(pc.paths)] == [
        ("codec-dashboard", "online", NOW - 9000), ("codec-observer", "stopped", NOW - 9000)]
    pc.services = []
    assert cd.pm2_procs(pc.paths) is None and pc.ran == [], "CODEC is closed: nothing is started to find out"


@pytest.mark.parametrize("text, clean", [
    ("C:\\Users\\Sam Test\\.codec\\x", "~\\.codec\\x"), ("c:/users/sam test/.codec", "~/.codec"),
    ('"C:\\\\Users\\\\Sam Test\\\\.codec"', '"~\\\\.codec"'), ("D:\\Users\\Sam Test\\x", "D:\\Users\\Sam Test\\x"),
    ("say " + KEY, "say <redacted>")])
def test_the_report_never_names_the_home_folder_of_the_pc(monkeypatch, text, clean):
    monkeypatch.setattr(codec_portable, "WINDOWS", True)
    assert cd.scrub({"a": [text]}, "C:\\Users\\Sam Test") == {"a": [clean]}


def test_the_command_line_runs_from_any_folder(tmp_path):
    out = subprocess.run([sys.executable, str(REPO / "tools" / "doctor.py"), "--help"], cwd=tmp_path, capture_output=True,
                         text=True, timeout=60)
    assert out.returncode == 0 and "Read-only check of this" in out.stdout, out.stderr


@windows_only
def test_the_whole_check_on_a_real_pc(tmp_path, monkeypatch):
    """Nothing stands in here but the folder: rights, ports, the list of services and the version are Windows' own."""
    codec = tmp_path / ".codec"
    (codec / "logs").mkdir(parents=True)
    (codec / "logs" / "codec-dashboard.log").write_text("x")
    (codec / "mcp_servers.json").write_text("{}")
    report = cd.run(cd.Paths(home=str(tmp_path), codec_dir=str(codec), zshrc="", pm2_home="", app_logs=str(codec / "logs"),
                             repo=str(REPO), health_dir=str(codec / "health"), messages_db=""))
    assert [c["id"] for c in report["checks"]] == ["config_backups", "mcp_servers", "logs", "listeners", "code_version",
                                                   "health_beats", "model_server"]
    assert [c["detail"] for c in report["checks"] if "could not run" in c["detail"] or "not available" in c["detail"]] == []
    subprocess.run(["icacls", str(codec / "mcp_servers.json"), "/grant", "*S-1-1-0:R"], check=True, capture_output=True)
    assert cd.check_mcp_servers(SimpleNamespace(codec_dir=str(codec)))["status"] == cd.FAIL
    assert cd.microphone_ok() is None and set(cd.automation_states().values()) == {"unknown"}
