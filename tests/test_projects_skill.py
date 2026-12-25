"""Project knowledge (docs/PROJECT-KNOWLEDGE-DESIGN.md): the `projects` skill reads, never writes,
and the write policy refuses every AI-driven write inside a project folder. Made-up projects in tmp_path."""
import importlib.util
import json
import os
import re
from pathlib import Path

import pytest

import codec_config
import codec_winpaths
import codec_write_policy

_REPO = Path(__file__).resolve().parents[1]


def _load(name):
    spec = importlib.util.spec_from_file_location(f"_t_{name}", _REPO / "skills" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(autouse=True)
def tmp_is_open(monkeypatch):
    """tmp_path lies in AppData on Windows, which is closed to an AI (tests/test_win_write_guards.py checks that). Here
    another rule is the subject, so it is opened."""
    monkeypatch.setattr(codec_winpaths, "blocked_roots", lambda: [])


@pytest.fixture
def tree(tmp_path, monkeypatch):
    root = tmp_path / "Projects"
    (root / "Alpha").mkdir(parents=True)
    (root / "Alpha" / "HANDOVER.md").write_text("# HANDOVER — Alpha\n\n- **What it is:** A made-up bakery site.\n"
                                                + "".join(f"line {i}\n" for i in range(100)))
    (root / "_Live" / "Beta").mkdir(parents=True)
    (root / "_Live" / "Beta" / "README.md").write_text("# Beta tracker\n\nTracks parcels.\n")
    (root / "_Live" / "codec").mkdir()
    (root / "Codec").mkdir()
    (root / "Codec" / "STATUS-NOW.md").write_text("Docs stub.\n")
    (root / "_Archive" / "Old").mkdir(parents=True)
    (root / ".hidden").mkdir()
    (root / "Gamma").mkdir()
    (root / "Gamma-wt").mkdir()
    (root / "Gamma-wt" / ".git").write_text("gitdir: elsewhere\n")
    (root / "Delta").mkdir()
    (root / "Delta" / "HANDOVER.md").write_text("# Delta — HANDOVER\n\nRuns the made-up stock count.\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "HANDOVER.md").write_text("- **What it is:** secret elsewhere\n")
    (root / "Linked").symlink_to(outside)
    board = tmp_path / "BOARD-NOW.md"
    board.write_text("# Board\n\n- **What it is:** The two-Macs board.\n")
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"projects": {"roots": [str(root)], "boards": {"Macs": str(board)}}}))
    monkeypatch.setattr(codec_config, "CONFIG_PATH", str(cfg))
    return root


def test_list_reads_handovers_and_skips_archive_hidden_and_links(tree):
    out = _load("projects").run("list my projects")
    assert "- Alpha: A made-up bakery site." in out
    assert "- Beta: Beta tracker" in out
    assert "- Gamma: no handover file" in out
    assert "- Macs: The two-Macs board." in out
    assert "- Codec: Docs stub." in out and "- codec (_Live)" in out
    assert "Old" not in out and "hidden" not in out and "Linked" not in out and "secret" not in out
    assert "- Delta: Runs the made-up stock count." in out and "Gamma-wt" not in out
    assert out.startswith("7 projects:")


def test_detail_by_name_close_match_and_caps(tree):
    sk = _load("projects")
    out = sk.run("tell me about the project alpha")
    assert out.startswith("Alpha: ") and "A made-up bakery site." in out
    assert "line 50" in out and "line 70" not in out and "(More in HANDOVER.md.)" in out
    assert sk.run("tell me about the project alfa").startswith("Alpha: ")
    assert sk.run("status of the project codec live").startswith("codec (_Live): ")
    assert "No handover file" in sk.run("tell me about project gamma")


def test_not_set_up(tmp_path, monkeypatch):
    monkeypatch.setattr(codec_config, "CONFIG_PATH", str(tmp_path / "missing.json"))
    assert _load("projects").run("list my projects").startswith("No project folders are set up")


def test_skill_has_no_write_or_run_call():
    src = (_REPO / "skills" / "projects.py").read_text()
    assert not re.search(r"open\([^)]*['\"][wax+]", src)
    for bad in ("os.remove", "os.unlink", "rmtree", "shutil", "subprocess", "os.system", ".write(", "rename("):
        assert bad not in src, bad
    assert "SKILL_MCP_EXPOSE = False" in src


def test_projects_not_on_bridges_and_on_chat_list():
    import codec_bridges
    from routes.chat import CHAT_SKILL_ALLOWLIST
    assert "projects" not in codec_bridges.BRIDGE_SAFE_SKILLS
    assert "projects" in CHAT_SKILL_ALLOWLIST


def test_write_policy_refuses_project_folders(tree, tmp_path, monkeypatch):
    monkeypatch.setattr(codec_write_policy, "ALLOWED_ROOTS", [str(tmp_path)])
    ok, reason = codec_write_policy.check_write(str(tree / "Alpha" / "HANDOVER.md"))
    assert ok is False and "never writes to them" in reason
    assert codec_write_policy.check_write(str(tree / "Alpha" / "new" / "x.md"))[0] is False
    assert codec_write_policy.check_write(str(tree / "alpha" / "x.md").replace(tree.name, tree.name.upper()))[0] is False
    assert codec_write_policy.check_write(str(tmp_path / "notes" / "x.md")) == (True, "")
    link = tmp_path / "notes"
    link.mkdir()
    (link / "into.md").symlink_to(tree / "Alpha" / "HANDOVER.md")
    assert codec_write_policy.check_write(str(link / "into.md"))[0] is False


def test_own_workspace_inside_projects_stays_writable(tree, tmp_path, monkeypatch):
    monkeypatch.setattr(codec_write_policy, "ALLOWED_ROOTS", [str(tmp_path)])
    ws = tree / "_Live" / "codec-workspace"
    ws.mkdir()
    monkeypatch.setattr(codec_write_policy, "OWN_WORKSPACE", str(ws))
    assert codec_write_policy.check_write(str(ws / "vibe" / "a.py")) == (True, "")
    assert codec_write_policy.check_write(str(tree / "_Live" / "codec" / "a.py"))[0] is False


def test_codec_output_folder_inside_projects_stays_writable(tree, tmp_path, monkeypatch):
    monkeypatch.setattr(codec_write_policy, "ALLOWED_ROOTS", [str(tmp_path)])
    out = tree / "_Live" / "codec-out"
    cfg = json.loads(open(codec_config.CONFIG_PATH).read())
    cfg["projects"]["codec_writes"] = [str(out), 7]
    (tmp_path / "config.json").write_text(json.dumps(cfg))
    assert codec_write_policy.check_write(str(out / "run-1" / "report.md")) == (True, "")
    assert codec_write_policy.check_write(str(tree / "Alpha" / "report.md"))[0] is False


def test_no_projects_setting_changes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(codec_config, "CONFIG_PATH", str(tmp_path / "missing.json"))
    monkeypatch.setattr(codec_write_policy, "ALLOWED_ROOTS", [str(tmp_path)])
    assert codec_write_policy.project_roots() == []
    assert codec_write_policy.check_write(str(tmp_path / "Projects" / "x.md")) == (True, "")


def test_file_ops_refuses_write_and_append_in_project_but_reads(tree, monkeypatch):
    fo = _load("file_ops")
    monkeypatch.setattr(fo, "_BLOCKED_ROOTS_REAL", [])
    target = tree / "Alpha" / "new.md"
    for verb in ("write file", "append to file"):
        out = fo.run(f"{verb} '{target}' content: hello")
        assert out == codec_write_policy.PROJECT_REFUSAL
        assert fo.run(f"{verb} '{_REPO / 'docs' / 'x.md'}' content: hello") == codec_write_policy.PROJECT_REFUSAL
    assert not target.exists() and not (_REPO / "docs" / "x.md").exists()
    assert "A made-up bakery site." in fo.run(f"read file '{tree / 'Alpha' / 'HANDOVER.md'}'")
    assert os.path.exists(tree / "Alpha" / "HANDOVER.md")
