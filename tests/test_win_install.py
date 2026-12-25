"""The Windows installer (install.ps1), the setup questions there and what goes with them.

install.ps1 cannot run on the Mac: here its text is checked and the two pieces of Python in it are run. On Windows its
own PowerShell reads it, and it is started once where it has to stop before it changes anything. The whole installation
runs in the job "install" of .github/workflows/windows.yml.
"""
from __future__ import annotations

import getpass
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from packaging.requirements import Requirement

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import codec_config  # noqa: E402
import codec_portable  # noqa: E402
import codec_setup  # noqa: E402
import codec_win_supervisor  # noqa: E402
import setup_codec  # noqa: E402
from platform_twins import assert_private, windows_only  # noqa: E402

SCRIPT = REPO / "install.ps1"
TEXT = SCRIPT.read_text(encoding="utf-8")
CODE = "\n".join(line.split("   # ")[0] for line in TEXT.splitlines() if not line.lstrip().startswith("#"))
START = r"powershell -ExecutionPolicy Bypass -File .\install.ps1"


# ── install.ps1: what it may load ─────────────────────────────────────────────

@pytest.mark.parametrize("machine, size, digest", [
    ("x86_64", 22404750, "51ce1061f62891598a63d3adefd55d4e6381ac82f2d2dbc7fe352511789831da"),
    ("aarch64", 21431264, "64477f2573a4acc1c61310ea50e5d02320da04c0529a61e1f93bc52325b53fcc"),
])
def test_both_pythons_are_pinned(machine, size, digest):
    entry = re.search(r"Name\s+= 'cpython-3\.12\.16\+20261215-" + machine
                      + r"-pc-windows-msvc-install_only_stripped\.tar\.gz'\s+Size\s+= (\d+)\s+Sha256 = '([0-9a-f]{64})'", CODE)
    assert entry and (int(entry[1]), entry[2]) == (size, digest)


def test_the_archive_is_compared_before_it_is_opened():
    assert "$release = 'https://github.com/astral-sh/python-build-standalone/releases/download/20261215/'" in CODE
    assert ".Replace('+', '%2B')" in CODE
    load, size, digest, refused, unpack, starts, moved = (CODE.index(part) for part in (
        "Invoke-WebRequest", ".Length -ne $build.Size", "-Algorithm SHA256).Hash -ne $build.Sha256",
        "Fail 'The downloaded Python is not", "& $tar -xzf", "(Get-PythonVersion $new) -ne", "Move-Folder $new $pyDir"))
    assert load < size < digest < refused < unpack < starts < moved
    assert "System32\\tar.exe" in CODE and not re.search(r"&\s*tar\b", CODE)


def test_the_real_machine_decides_the_build():
    for source in ("PROCESSOR_ARCHITEW6432", "PROCESSOR_ARCHITECTURE", "RuntimeInformation]::OSArchitecture"):
        assert source in CODE
    assert CODE.index("-contains 'ARM64'") < CODE.index("-contains 'AMD64'")


# ── install.ps1: what it must never do ────────────────────────────────────────

@pytest.mark.parametrize("never", [
    r"RunAs", r"Set-ExecutionPolicy", r"HKLM", r"HKEY_LOCAL_MACHINE", r"Invoke-Expression", r"\biex\b", r"ProgramFiles",
    r"Program Files", r"Set-MpPreference", r"Add-MpPreference", r"--hard", r"\d>", r"\*>", r"&&", r"\|\|", r"\?\?", r"\?\.",
])
def test_words_that_have_no_place_in_it(never):
    assert not re.search(never, CODE, re.I)


def test_it_is_plain_ascii_with_no_tabs():
    raw = SCRIPT.read_bytes()
    assert raw.isascii() and b"\t" not in raw


def test_the_checks_come_before_the_first_change():
    checks = [CODE.index(part) for part in (
        "LanguageMode -ne 'FullLanguage'", "CODEC is not unpacked yet", "::Administrator", "Build -lt 22000",
        "needs a PC with a 64-bit", "is on the network", "Other accounts of this PC can change", "has less than that free", "SmartAppControlState")]
    assert checks == sorted(checks)
    assert checks[-1] < CODE.index("$changing = $true") < CODE.index("Remove-Folder $work")


def test_every_program_is_followed_by_a_look_at_its_exit_code():
    lines = [line.strip() for line in CODE.splitlines() if line.strip()]
    for at, line in enumerate(lines):
        if re.match(r"(& |\$null = & |try \{ & \$tar)", line) and line != "& $step":
            assert any("$LASTEXITCODE" in after for after in lines[at + 1:at + 3]), line


def test_the_packages_are_built_ones_and_only_codecs_own():
    pip = next(line for line in CODE.splitlines() if "-m pip install" in line)
    assert "'--only-binary=:all:'" in pip and "requirements.txt" in pip and "2>" not in pip
    assert CODE.index("$env:PYTHONNOUSERSITE = '1'") < CODE.index("-m pip install")
    # C:\\ProgramData\\pip\\pip.ini is a file every account of the PC can make, and pip obeys it.
    assert CODE.index("$env:PIP_CONFIG_FILE = 'nul'") < CODE.index("-m pip install")
    assert CODE.index("-m pip install") < CODE.index("scripts\\smoke.py") < CODE.index("$done = $true")


def test_an_update_stops_codec_first_and_can_be_taken_back():
    stop, pull, copy, pip = (CODE.index(part) for part in (
        "& $py $sup quit", "pull --ff-only", "codec_preupdate.py", "-m pip install"))
    assert stop < pull < copy < pip
    after = CODE[CODE.index("\nfinally {"):]
    assert "reset --keep $before" in after
    assert "if ($ran -and -not $started)" in after and "& $py $sup start" in after


def test_the_supervisor_knows_every_command_it_is_given():
    known = Path(codec_win_supervisor.__file__).read_text(encoding="utf-8").split("def main(", 1)[1]
    for command in set(re.findall(r"& \$py \$sup (\w+)", CODE)) | {"open"}:
        assert f'"{command}"' in known, command


# ── The two pieces of Python inside install.ps1, run as it runs them ──────────

def _snippet(word: str) -> str:
    return next(code for code in re.findall(r"-I -c '([^']+)'", CODE) if word in code)


def test_the_data_folder_is_made_private_and_an_old_one_keeps_its_rights(tmp_path):
    new, old = tmp_path / "Zoé O'Neil" / ".codec", tmp_path / "old"
    old.mkdir()
    if not codec_portable.WINDOWS:
        old.chmod(0o755)
    before = os.stat(old)
    for folder in (new, old):
        subprocess.run([sys.executable, "-I", "-c", _snippet("makedirs"), str(folder)], check=True, timeout=60)
    assert_private(new, 0o700)
    assert os.stat(old).st_mode == before.st_mode


def test_the_start_menu_picture_is_a_windows_icon(tmp_path):
    icon = tmp_path / "codec.ico"
    source = REPO / "static" / "icons" / "icon-512.png"
    # without -I: a developer's Pillow may sit in the user's own Python folder
    subprocess.run([sys.executable, "-c", _snippet("Image"), str(source), str(icon)], check=True, timeout=60)
    from PIL import Image
    with Image.open(icon) as made:
        assert made.format == "ICO" and made.info["sizes"] == {(256, 256), (48, 48), (32, 32), (16, 16)}


# ── install.ps1 in Windows' own PowerShell ────────────────────────────────────

def _powershell(program: str, *args: str, **more) -> subprocess.CompletedProcess:
    # Started from PowerShell 7, Windows PowerShell would look for its modules in the wrong folders.
    env = {k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"} | more
    return subprocess.run([program, "-NoProfile", "-NonInteractive", *args], env=env, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, errors="replace", timeout=60)


@windows_only
@pytest.mark.parametrize("program", ["powershell.exe", "pwsh.exe"])
def test_powershell_reads_the_script_without_an_error(program):
    if program == "pwsh.exe" and not shutil.which(program):
        pytest.skip("PowerShell 7 is not installed here")
    done = _powershell(program, "-Command",
                       "$e = $null; $null = [System.Management.Automation.Language.Parser]::ParseFile("
                       "$env:CODEC_TEST_SCRIPT, [ref]$null, [ref]$e); $e | ForEach-Object { $_.ToString() }; "
                       "Write-Output \"errors: $($e.Count)\"; exit $e.Count", CODEC_TEST_SCRIPT=str(SCRIPT))
    assert done.returncode == 0 and "errors: 0" in done.stdout, done.stdout + done.stderr


@windows_only
def test_started_outside_codecs_folder_it_says_so_and_changes_nothing(tmp_path):
    alone = tmp_path / "Zoé O'Neil"
    alone.mkdir()
    shutil.copy(SCRIPT, alone)
    done = _powershell("powershell.exe", "-ExecutionPolicy", "Bypass", "-File", str(alone / "install.ps1"), "-Yes")
    assert done.returncode == 1 and "CODEC is not unpacked yet" in done.stdout, done.stdout + done.stderr
    assert [p.name for p in alone.iterdir()] == ["install.ps1"]


# ── setup_codec.py: the questions on Windows ──────────────────────────────────

MAC_WORDS = re.compile(r"\bMac\b|macOS|Keychain|Touch ID|\bbrew\b|pm2|\bF1\d\b|\bsox\b|MLX|Apple|Quick Action|Cloudflare")


class Wizard:
    """setup_codec.main() on Windows with the answers given beforehand. `shown` is every text the user met."""

    def __init__(self, monkeypatch, path, capsys):
        self.path, self.capsys, self.monkeypatch = path, capsys, monkeypatch
        self.keys, self.restarted, self.asked_model, self.running = [], [], 0, []
        self.verdict = {"ok": True, "detail": "ok"}
        monkeypatch.setattr(codec_portable, "WINDOWS", True)
        monkeypatch.setattr(codec_config, "CONFIG_PATH", str(path))
        monkeypatch.setitem(sys.modules, "simple_term_menu", None)   # it cannot be installed there
        monkeypatch.setattr(setup_codec, "clear", lambda: None)
        monkeypatch.setattr(codec_setup, "_store_key", lambda key: self.keys.append(key) or "")
        monkeypatch.setattr(codec_setup, "_license_key", lambda cfg: "")
        monkeypatch.setattr(codec_setup, "discover_local_models", lambda: [])
        monkeypatch.setattr(codec_setup, "verify", self._verify)
        monkeypatch.setattr(codec_win_supervisor, "jlist", lambda: self.running)
        monkeypatch.setattr(codec_win_supervisor, "restart", lambda name: self.restarted.append(name) or True)

    def _verify(self):
        self.asked_model += 1
        return self.verdict

    def run(self, *answers, key="", args=()):
        waiting, prompts = list(answers), []

        def answer(prompt="", _of=waiting):
            prompts.append(prompt)
            return _of.pop(0)

        def hidden(prompt=""):
            prompts.append(prompt)
            return key

        self.monkeypatch.setattr("builtins.input", answer)
        self.monkeypatch.setattr(getpass, "getpass", hidden)
        self.monkeypatch.setattr(sys, "argv", ["setup_codec.py", *args])
        setup_codec.main()
        assert not waiting, "a question was not asked"
        self.shown = self.capsys.readouterr().out + "\n".join(prompts)
        assert not MAC_WORDS.search(self.shown), MAC_WORDS.search(self.shown)
        return json.loads(self.path.read_text(encoding="utf-8"))


@pytest.fixture
def wizard(monkeypatch, tmp_path, capsys):
    return Wizard(monkeypatch, tmp_path / "config.json", capsys)


def test_enter_everywhere_takes_ollama_and_asks_for_a_pin(wizard):
    saved = wizard.run("", "", "", "4321")
    assert (saved["llm_base_url"], saved["llm_model"]) == setup_codec.WINDOWS_MODELS[setup_codec.OLLAMA]
    assert saved["llm_base_url"] == "http://localhost:11434/v1" and "https://ollama.com" in wizard.shown
    assert saved["auth_enabled"] is True and saved["auth_pin_hash"] == hashlib.sha256(b"4321").hexdigest()
    assert "4321" not in wizard.path.read_text() and not any(wizard.keys)
    assert wizard.asked_model == 1 and "http://127.0.0.1:8090" in wizard.shown
    assert_private(wizard.path)


@pytest.mark.parametrize("number, choice", [(n, c) for n, c in enumerate(setup_codec.WINDOWS_MODELS, 1) if c.startswith("Cloud")])
def test_a_providers_key_goes_to_the_protected_store_only(wizard, number, choice):
    key = "sk-made-up-0123456789"
    saved = wizard.run(str(number), "", "2", key=key)
    assert wizard.keys == ["", key], "the slot is empty while the address changes"
    assert (saved["llm_base_url"], saved["llm_model"]) == setup_codec.WINDOWS_MODELS[choice]
    assert key not in wizard.path.read_text() and key not in wizard.shown and "llm_api_key" not in saved
    assert saved["auth_enabled"] is False and saved["auth_pin_hash"] == ""


def test_a_server_of_ones_own_is_asked_for_its_address_and_key(wizard):
    number = list(setup_codec.WINDOWS_MODELS).index(setup_codec.CUSTOM) + 1
    saved = wizard.run(str(number), "https://models.example.org/v1/", "my-model", "2", key="made-up-key")
    assert saved["llm_base_url"] == "https://models.example.org/v1" and saved["llm_model"] == "my-model"
    assert wizard.keys == ["", "made-up-key"] and "made-up-key" not in wizard.path.read_text()


def test_there_is_no_mlx_and_what_windows_lacks_is_written_as_off(wizard):
    assert not any("MLX" in choice or "Apple" in choice for choice in setup_codec.WINDOWS_MODELS)
    saved = wizard.run("", "", "2")
    assert (saved["tts_engine"], saved["stt_engine"], saved["wake_word_enabled"]) == ("kokoro", "whisper_http", False)
    assert "dashboard_host" not in saved and "key_toggle" not in saved
    assert not (wizard.path.parent / "skills").exists()


def test_the_pin_rule_is_the_one_of_the_mac(wizard):
    saved = wizard.run("", "", "1", "123", "abcd", "1234567", "", "123456")
    assert saved["auth_pin_hash"] == hashlib.sha256(b"123456").hexdigest()
    assert wizard.shown.count("PIN must be 4-6 digits") == 4


def test_defaults_ask_nothing_and_leave_the_model_to_the_page(wizard):
    saved = wizard.run(args=["--defaults"])
    assert saved["auth_enabled"] is False and saved["llm_provider"] == "ollama"
    assert wizard.asked_model == 0 and codec_setup.status()["connected"] is False


def test_a_second_run_keeps_every_other_setting(wizard):
    wizard.path.write_text(json.dumps({"telegram": {"chat_id": "42"}, "tts_engine": "kokoro", "auth_session_hours": 8}))
    saved = wizard.run("", "", "2")
    assert saved["telegram"] == {"chat_id": "42"} and saved["tts_engine"] == "kokoro" and saved["auth_session_hours"] == 8


def test_settings_that_cannot_be_read_are_not_replaced(wizard):
    wizard.path.write_text("{broken")
    with pytest.raises(SystemExit) as stopped:
        wizard.run("", "", "2")
    assert stopped.value.code and wizard.path.read_text() == "{broken"


def test_no_answer_from_the_model_is_said_plainly(wizard):
    wizard.verdict = {"ok": False, "detail": "Nothing answers at this address."}
    wizard.run("", "", "2")
    assert "Nothing answers at this address." in wizard.shown and "CODEC asks for the model again on its page." in wizard.shown
    assert "It answered" not in wizard.shown


def test_a_key_that_cannot_be_used_changes_nothing(wizard):
    wizard.path.write_text(json.dumps({"llm_provider_mode": "custom", "llm_base_url": "http://localhost:1234/v1",
                                       "llm_model": "old", "llm_verified_at": "2026-12-24T10:00:00"}))
    saved = wizard.run("3", "", "2", key="schlüssel")
    assert saved["llm_model"] == "old" and wizard.keys == [] and wizard.asked_model == 0
    assert "CODEC keeps the model it had." in wizard.shown


@pytest.mark.parametrize("running, restarted", [([], []), ([{"name": "codec-dashboard"}], ["codec-dashboard"])])
def test_the_page_restarts_only_when_codec_runs(wizard, running, restarted):
    wizard.running = running
    wizard.run("", "", "2")
    assert wizard.restarted == restarted


def test_the_mac_keeps_its_own_questions(monkeypatch):
    class Reached(Exception):
        pass

    def reached():
        raise Reached

    monkeypatch.setattr(codec_portable, "WINDOWS", False)
    monkeypatch.setattr(setup_codec, "main_windows", lambda: pytest.fail("the Windows questions on a Mac"))
    monkeypatch.setattr(setup_codec, "clear", reached)
    with pytest.raises(Reached):
        setup_codec.main()


# ── Requirements, hotkeys, README ─────────────────────────────────────────────

def _needed_on(platform: str) -> set[str]:
    lines = (re.split(r"\s#", line)[0].strip() for line in (REPO / "requirements.txt").read_text(encoding="utf-8").splitlines())
    wanted = [Requirement(line) for line in lines if line and not line.startswith(("#", "-"))]
    return {r.name.lower() for r in wanted if not r.marker or r.marker.evaluate({"sys_platform": platform})}


def test_each_system_gets_its_own_packages():
    windows, mac, linux = _needed_on("win32"), _needed_on("darwin"), _needed_on("linux")
    assert {"tzdata", "pypdfium2"} <= windows and not {"tzdata", "pypdfium2"} & (mac | linux)
    assert "simple-term-menu" in mac & linux and "simple-term-menu" not in windows
    assert not any(name.startswith("pyobjc") for name in windows)


def test_the_keys_of_windows_are_on_every_laptop():
    ask = ("import sys, json, codec_portable; codec_portable.WINDOWS = sys.argv[1] == 'yes'; import codec_hotkeys as h; "
           "print(json.dumps([h.DEFAULTS, h.RESERVED if isinstance(h.RESERVED, dict) else sorted(h.RESERVED), [p['id'] for p in h.presets_payload({})['presets']]]))")
    there, mac = (json.loads(subprocess.run([sys.executable, "-c", ask, w], capture_output=True, text=True, cwd=REPO, check=True).stdout)
                  for w in ("yes", "no"))
    assert there[0] == {"key_toggle": "f6", "key_voice": "f8", "key_text": "f9"} and list(there[1]) == ["f7"] and there[2] == ["laptop"]
    assert mac[0] == {"key_toggle": "f13", "key_voice": "f18", "key_text": "f16"} and list(mac[1]) == ["f5"] and mac[2] == ["extended", "laptop"]


def test_the_readme_and_the_script_name_the_same_start():
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    assert START in readme and START in TEXT
    assert "### Windows (preview)" in readme and "Windows via WSL" not in readme
