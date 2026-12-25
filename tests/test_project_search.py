"""Project search (docs/PROJECT-SEARCH-DESIGN.md): the local index of project Markdown and notes, and the
`projects` skill's search, ask, read and map. Made-up projects in tmp_path; the model is a fake."""
import importlib.util
import json
import os
import re
import sqlite3
from datetime import date, timedelta
from pathlib import Path

import pytest

import codec_config
import codec_project_index as idx
import codec_words
from codec_jsonstore import lock_fd
from platform_twins import assert_private

_REPO = Path(__file__).resolve().parents[1]


def _load():
    spec = importlib.util.spec_from_file_location("_t_projects", _REPO / "skills" / "projects.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEC_PROJECT_INDEX", str(tmp_path / "state" / "project_index.db"))
    lines = []
    monkeypatch.setattr(idx, "audit_line", lambda event, ms, extra: lines.append((event, extra)))
    return lines


@pytest.fixture
def tree(tmp_path, db, monkeypatch):
    root = tmp_path / "Projects"
    (root / "Alpha" / "docs").mkdir(parents=True)
    (root / "Alpha" / "HANDOVER.md").write_text("# Alpha handover\n\n- **What it is:** A made-up bakery site.\n\n"
                                                "## Ports\n\nThe bakery dashboard listens on port 7311.\n"
                                                + "".join(f"filler line {i}\n" for i in range(900)))
    (root / "Alpha" / "docs" / "oven-schedule.md").write_text("# Oven schedule\n\nSourdough bakes at 05:40.\n")
    (root / "Alpha" / "notes.txt").write_text("sourdough in a text file\n")
    (root / "Alpha" / "node_modules").mkdir()
    (root / "Alpha" / "node_modules" / "pkg.md").write_text("sourdough in node_modules\n")
    (root / "Alpha" / "api-keys.md").write_text("sourdough key list\n")
    (root / "Alpha" / "big.md").write_text("sourdough " * 60000)
    (root / "Beta").mkdir()
    (root / "Beta" / "README.md").write_text("# Beta tracker\n\nTracks parcels. Sourdough is not here.\n")
    (root / "Beta" / "Private").mkdir()
    (root / "Beta" / "Private" / "plan.md").write_text("sourdough private plan\n")
    (root / "Beta-wt").mkdir()
    (root / "Beta-wt" / ".git").write_text("gitdir: elsewhere\n")
    (root / "Beta-wt" / "copy.md").write_text("sourdough in a worktree\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "far.md").write_text("sourdough outside\n")
    (root / "Alpha" / "linked.md").symlink_to(outside / "far.md")
    (root / "Alpha" / "linkdir").symlink_to(outside)
    vault = tmp_path / "Vault"
    (vault / "Projects" / "Alpha").mkdir(parents=True)
    (vault / "Projects" / "Alpha" / "Alpha MOC.md").write_text(
        "---\ntype: moc\n---\n# Alpha\n\nIntro.\n\n## Key facts\n- Owner of the oven rota.\n\n## Other\nMore.\n")
    (vault / "Daily.md").write_text("# Daily\n\nCalled the flour mill about rye.\n")
    (vault / "Resources").mkdir()
    (vault / "Resources" / "vault-map.json").write_text(json.dumps({"projects": [
        {"name": "Alpha", "note": "Projects/Alpha/Alpha MOC.md", "paths": [str(root / "Alpha")],
         "titles": ["Bakery"]}]}))
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"llm_base_url": "http://localhost:8083/v1", "llm_model": "made-up-local",
                               "projects": {"roots": [str(root)], "notes": [str(vault)],
                                            "map": str(vault / "Resources" / "vault-map.json"),
                                            "exclude": ["private"]}}))
    monkeypatch.setattr(codec_config, "CONFIG_PATH", str(cfg))
    monkeypatch.setattr(idx, "ensure_fresh", lambda s, e=(): (idx.refresh(s, e), idx.refreshed_at())[1])
    return root


def _sources(root, tmp_path):
    return [("Alpha", str(root / "Alpha"), "project"), ("Beta", str(root / "Beta"), "project"),
            ("Notes", str(tmp_path / "Vault"), "notes")]


# ── The index ────────────────────────────────────────────────────────────────

def test_chunks_cut_at_headings_outside_code_and_at_size():
    text = "intro\n# One\nalpha\n```\n# not a heading\n```\n## Two\n" + "x" * 3200 + "\n"
    got = idx.chunks(text)
    assert got[0] == ("", "intro")
    assert got[1][0] == "One" and "# not a heading" in got[1][1]
    assert [h for h, _ in got[2:]] == ["Two"] * 3 and max(len(b) for _, b in got) <= idx.CHUNK_CHARS


def test_walk_leaves_out_links_worktrees_secrets_big_and_excluded(tree, tmp_path):
    counts = idx.refresh(_sources(tree, tmp_path), ["Private"])
    files = idx.files_under([str(tmp_path) + os.sep])
    names = sorted(os.path.relpath(p, tmp_path).replace(os.sep, "/") for p in files)
    assert names == ["Projects/Alpha/HANDOVER.md", "Projects/Alpha/docs/oven-schedule.md",
                     "Projects/Beta/README.md", "Vault/Daily.md", "Vault/Projects/Alpha/Alpha MOC.md"]
    assert counts == {"files_seen": 5, "files_read": 5, "files_removed": 0}
    assert_private(idx.index_path())
    projects = {r[1]: r[0] for r in idx.search("rye flour mill")} | {r[1]: r[0] for r in idx.search("oven rota")}
    assert set(projects.values()) == {"Notes", "Alpha"}


def test_refresh_is_incremental(tree, tmp_path, db):
    src, ex = _sources(tree, tmp_path), ["private"]
    idx.refresh(src, ex)
    assert idx.refresh(src, ex) == {"files_seen": 5, "files_read": 0, "files_removed": 0}
    (tree / "Beta" / "README.md").write_text("# Beta tracker\n\nNow counts crates of rye.\n")
    os.utime(tree / "Beta" / "README.md", (1, 1))
    (tree / "Beta" / "new.md").write_text("# New\n\nfresh baguette notes\n")
    (tree / "Alpha" / "docs" / "oven-schedule.md").unlink()
    assert idx.refresh(src, ex) == {"files_seen": 5, "files_read": 2, "files_removed": 1}
    assert [r[1].endswith("README.md") for r in idx.search("crates")] == [True]
    assert idx.search("parcels") == [] and idx.search("sourdough bakes") == []
    assert idx.search("baguette")
    assert [e for e, _ in db] == ["project_index_refreshed"] * 3
    assert all(set(x) == {"files_seen", "files_read", "files_removed"} for _, x in db)


def test_second_refresher_returns_at_once(tree, tmp_path):
    lock = os.path.splitext(idx.index_path())[0] + ".lock"
    os.makedirs(os.path.dirname(lock), exist_ok=True)
    with open(lock, "w") as f:
        lock_fd(f.fileno())
        assert idx.refresh(_sources(tree, tmp_path)) is None
    assert idx.refreshed_at() is None


def test_chunk_dates_come_from_heading_board_entry_file_name_then_last_change():
    old = 1_700_000_000  # 14 or 15 Nov 2023
    got = idx.dated_chunks("/x/HANDOVER.md", old, "**2026-03-02 (10:00) — Oven moved.** It bakes.\n" + "y" * 1600
                           + "\n**2025-01-05 — First bake.**\nrye\n### Detail\nflour\n## 7 Feb 2024 note\nold\n")
    assert [d for _h, _b, d in got] == ["2026-03-02"] * (len(got) - 3) + ["2025-01-05", "2025-01-05", "2024-02-07"]
    assert got[0][0].startswith("2026-03-02 (10:00)") and "It bakes." in got[0][1]
    assert idx.dated_chunks("/x/2026-04-09.md", old, "# Session 10:00\nrye\n")[0][2] == "2026-04-09"
    assert idx.dated_chunks("/x/plan.md", old, "# Plan\nrye\n")[0][2].startswith("2023-11-1")
    assert idx.day_in("on 2026-02-31 or 31 Feb 2026") == "" and idx.day_in("Bake 9 March 2026") == "2026-03-09"


def test_newest_text_and_boards_come_first_and_the_model_sees_the_dates(tmp_path, db, monkeypatch):
    root = tmp_path / "Shop"
    root.mkdir()
    today, old = date.today().isoformat(), (date.today() - timedelta(days=400)).isoformat()
    (root / "oven-design.md").write_text(f"# {old} oven engine\n\nThe oven engine is Kiln. Oven engine: Kiln.\n")
    (root / "HANDOVER.md").write_text(f"**{today} (09:00) — Oven engine is now Hearth.**\n\n**{old} — Oven engine Kiln.**\n")
    src = [("Shop", str(root), "project")]
    idx.refresh(src)
    hits = idx.search("which engine does the oven use")
    assert "Hearth" in hits[0][4] and hits[0][5] == today and len(hits) == 3
    (root / "list.md").write_text(f"# {old} parts\n\nblue hinge\n\n# {today} hinge hinge\n\nhinge hinge red\n")
    idx.refresh(src)
    assert "blue hinge" in idx.search("blue hinge")[0][4]


def test_an_older_index_is_dropped_and_built_again(tree, tmp_path):
    src, ex = _sources(tree, tmp_path), ["private"]
    idx.refresh(src, ex)
    con = sqlite3.connect(idx.index_path())
    con.executescript("DROP TABLE chunks; CREATE VIRTUAL TABLE chunks USING fts5(heading, body); PRAGMA user_version=0;")
    con.close()
    assert idx.refreshed_at() is None
    assert idx.refresh(src, ex)["files_read"] == 5 and idx.search("sourdough bakes")


def test_query_is_never_fts_syntax_and_copies_show_once(tree, tmp_path):
    (tree / "Gamma").mkdir()
    (tree / "Gamma" / "HANDOVER.md").write_text((tree / "Alpha" / "docs" / "oven-schedule.md").read_text())
    idx.refresh(_sources(tree, tmp_path) + [("Gamma", str(tree / "Gamma"), "project")])
    for q in ('sourdough" OR "x', "NEAR(sourdough bakes)", "sourdough*", "^bakes", "AND OR NOT", "(((", ""):
        idx.search(q)
    assert [r[4] for r in idx.search("sourdough bakes")].count("Sourdough bakes at 05:40.") == 1
    scoped = idx.search("sourdough bakes", [str(os.path.realpath(tree / "Gamma")) + os.sep])
    assert [r[0] for r in scoped] == ["Gamma"]


def test_readable_only_markdown_inside_sources(tree, tmp_path):
    src = _sources(tree, tmp_path)
    assert idx.readable(str(tree / "Alpha" / "HANDOVER.md"), src)
    assert idx.readable(str(tmp_path / "Vault" / "Daily.md"), src)
    for bad in (tree / "Alpha" / "notes.txt", tree / "Alpha" / "linked.md", tree / "Alpha" / "api-keys.md",
                tree / "Alpha" / "big.md", tree / "Alpha" / "node_modules" / "pkg.md",
                tree / "Beta-wt" / "copy.md", tmp_path / "outside" / "far.md"):
        assert not idx.readable(str(bad), src + [("Wt", str(tree / "Beta-wt"), "project")]
                                if "Beta-wt" not in str(bad) else src), bad
    assert not idx.readable(str(tree / "Beta" / "Private" / "plan.md"), src, ["private"])


def test_index_module_writes_only_the_index():
    src = (_REPO / "codec_project_index.py").read_text()
    assert not re.search(r"\bopen\([^)]*['\"][wax+]", src)
    for bad in ("os.remove", "os.unlink", "rmtree", "shutil", "subprocess", "os.system", "rename(", ".write("):
        assert bad not in src, bad
    assert sorted(re.findall(r"os\.open\((\w+)", src)) == ["lock", "path"]


# ── The skill ────────────────────────────────────────────────────────────────

def test_search_lists_matches_with_project_file_and_heading(tree, db):
    out = _load().run("search my projects for sourdough")
    assert out.startswith("2 matches:") or out.startswith("1 matches:")
    assert "- Alpha: " in out and "oven-schedule.md > Oven schedule" in out
    assert "worktree" not in out and "node_modules" not in out and "private plan" not in out
    last = [x for e, x in db if e == "project_search"][-1]
    assert last == {"kind": "search", "hits": last["hits"], "chunks": 0, "answered_locally": False}


def test_where_did_i_write_finds_notes_and_scopes_by_map_title(tree):
    sk = _load()
    assert "Daily.md" in sk.run("where did I write about the flour mill")
    out = sk.run("search bakery for port")
    assert "HANDOVER.md > Ports" in out and "Beta" not in out


def test_ask_answers_from_fenced_excerpts_with_the_local_model(tree, db, monkeypatch):
    import codec_llm
    calls = []

    def fake_call(msgs, **kw):
        calls.append((msgs, kw))
        return "The dashboard uses port 7311 [HANDOVER.md]."
    monkeypatch.setattr(codec_llm, "call", fake_call)
    out = _load().run("check in project alpha: which port does the dashboard use?")
    assert out.startswith("The dashboard uses port 7311") and "From: " in out and "HANDOVER.md" in out
    msgs, kw = calls[0]
    assert kw["base_url"] == "http://localhost:8083/v1" and kw["model"] == "made-up-local"
    assert "[DATA " in msgs[1]["content"] and "port 7311" in msgs[1]["content"]
    assert "Not in the files" in msgs[0]["content"] and "newest Date" in msgs[0]["content"]
    assert f"Date: {date.today().isoformat()}" in msgs[1]["content"]
    last = [x for e, x in db if e == "project_search"][-1]
    assert last["kind"] == "ask" and last["answered_locally"] is True and last["chunks"] >= 1


def test_ask_about_a_project_also_reads_shared_files_that_name_it(tree, tmp_path, monkeypatch):
    import codec_llm
    asked = []
    monkeypatch.setattr(codec_llm, "call", lambda msgs, **k: asked.append(msgs[1]["content"]) or "Hearth.")
    (tmp_path / "Vault" / "DECISIONS.md").write_text(
        f"## {date.today().isoformat()} — Alpha moves its dashboard to port 8422\n\nOwner said yes.\n")
    _load().run("check in project alpha: which port does the dashboard use?")
    assert "port 7311" in asked[0] and "port 8422" in asked[0]
    assert "8422" not in _load().run("search project alpha for the dashboard port")


def test_ask_on_cloud_or_remote_model_shows_matches_and_calls_nothing(tree, tmp_path, monkeypatch):
    import codec_cloud_models
    import codec_llm
    monkeypatch.setattr(codec_llm, "call", lambda *a, **k: pytest.fail("no model call"))
    monkeypatch.setattr(codec_cloud_models, "active_entry", lambda cfg=None: {"id": "cloud-x"})
    out = _load().run("ask my projects which port the bakery dashboard uses")
    assert out.startswith("Chat is on a cloud model") and "HANDOVER.md" in out
    monkeypatch.setattr(codec_cloud_models, "active_entry", lambda cfg=None: None)
    cfg = json.loads(Path(codec_config.CONFIG_PATH).read_text())
    cfg["llm_base_url"] = "https://api.example.com/v1"
    Path(codec_config.CONFIG_PATH).write_text(json.dumps(cfg))
    assert _load().run("ask my projects which port the bakery dashboard uses").startswith(codec_words.here("Chat is not on this Mac"))


def test_ask_with_the_local_server_down_shows_matches(tree, monkeypatch):
    import codec_llm

    def down(*a, **k):
        raise codec_llm.LLMError("connection refused")
    monkeypatch.setattr(codec_llm, "call", down)
    out = _load().run("ask my projects which port the bakery dashboard uses")
    assert out.startswith("The local model did not answer") and "HANDOVER.md" in out


def test_read_handover_and_named_file_in_parts(tree):
    sk = _load()
    one = sk.run("read the alpha handover")
    assert re.match(r"~?/.*HANDOVER\.md \(part 1 of (\d+)\)", one) and "port 7311" in one
    total = int(re.search(r"of (\d+)\)", one).group(1))
    assert total >= 3 and "Ask for part 2" in one
    two = sk.run("read the alpha handover part 2")
    assert "(part 2 of" in two and "filler line" in two and "port 7311" not in two
    assert "has" in sk.run(f"read the alpha handover part {total + 5}")
    assert "Sourdough bakes at 05:40." in sk.run("read the oven schedule in project alpha")


def test_read_refuses_outside_sources_and_non_markdown(tree, tmp_path):
    sk = _load()
    for p in (tmp_path / "outside" / "far.md", tree / "Alpha" / "api-keys.md", tmp_path / "config.json"):
        assert "does not read it" in sk.run(f"read {p}")
    assert "Sourdough bakes" in sk.run(f"read {tree / 'Alpha' / 'docs' / 'oven-schedule.md'}")


def test_tell_with_map_reads_key_facts_then_handover(tree):
    out = _load().run("tell me about the bakery")
    assert out.startswith("Alpha: ")
    assert "Owner of the oven rota." in out and "Intro." not in out and "More." not in out
    assert out.index("Owner of the oven rota") < out.index("A made-up bakery site.")


def test_list_and_tell_without_map_unchanged(tree):
    cfg = json.loads(Path(codec_config.CONFIG_PATH).read_text())
    del cfg["projects"]["map"], cfg["projects"]["notes"]
    Path(codec_config.CONFIG_PATH).write_text(json.dumps(cfg))
    sk = _load()
    assert sk.run("list my projects").startswith("2 projects:")
    out = sk.run("tell me about the project alpha")
    assert out.startswith("Alpha: ") and "filler line 60" not in out and "(More in HANDOVER.md.)" in out


def test_first_build_answers_building(tree, monkeypatch):
    monkeypatch.setattr(idx, "ensure_fresh", lambda s, e=(): None)
    assert _load().run("search my projects for sourdough") == _load().BUILDING


def test_empty_query_and_no_setup(tree, tmp_path, monkeypatch):
    assert _load().run("search my projects").startswith("Say what to look for")
    monkeypatch.setattr(codec_config, "CONFIG_PATH", str(tmp_path / "missing.json"))
    assert _load().run("search my projects for x").startswith("No project folders are set up")


def test_audit_lines_carry_no_text_path_or_name(tree, db, monkeypatch):
    import codec_llm
    monkeypatch.setattr(codec_llm, "call", lambda *a, **k: "Port 7311 [HANDOVER.md].")
    sk = _load()
    for t in ("search my projects for sourdough", "ask my projects which port the bakery uses",
              "read the alpha handover", "tell me about the bakery", "list my projects"):
        sk.run(t)
    blob = json.dumps(db)
    for bad in ("sourdough", "Alpha", "alpha", "bakery", "HANDOVER", "/", "7311"):
        assert bad not in blob, bad
    assert [x["kind"] for e, x in db if e == "project_search"] == ["search", "ask", "read", "tell", "list"]


def test_routing_phrases_reach_the_skill():
    from codec_skill_registry import SkillRegistry
    reg = SkillRegistry(str(_REPO / "skills"))
    reg.scan()
    for phrase in ("search my projects for the invoice template", "where did I write about the rye order",
                   "ask my projects which port the dashboard uses", "read the handover of alpha",
                   "check in project alpha what the oven rota is"):
        assert reg.match_all_triggers(phrase)[:1] == ["projects"], phrase


def test_projects_has_a_long_time_limit():
    import codec_dispatch
    assert codec_dispatch.SLOW_SKILL_TIMEOUTS["projects"] == 120
