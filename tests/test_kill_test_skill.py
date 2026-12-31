"""The kill test skill (docs/KILL-TEST-DESIGN.md): each check has a planted case it must catch.

The numbers here are made up on purpose: only made-up numbers have a known right answer."""
from __future__ import annotations

import random
import re
from pathlib import Path

import pytest

import skills.kill_test as kt

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def folder(tmp_path, monkeypatch):
    monkeypatch.setattr(kt, "FOLDER", tmp_path / "kill_tests")
    return tmp_path


def lock(folder, name="claim", compare="without, with", better="up", mark="20%", rows=8, file="n.csv"):
    return kt.run(f"kill test new {name}\nclaim: More bookings\nnumbers: {folder / file}\ncompare: {compare}\n"
                  f"better: {better}\nat least: {mark}\nrows: {rows}", app="CODEC Chat")


def write(folder, old, new, names=("without", "with"), file="n.csv"):
    lines = [f"{names[0]},{v}" for v in old] + [f"{names[1]},{v}" for v in new]
    (folder / file).write_text("group,value\n" + "\n".join(lines) + "\n", encoding="utf-8")


def around(middle, n, seed=1, spread=3):
    r = random.Random(seed)
    return [middle + r.gauss(0, spread) for _ in range(n)]


def test_a_real_gain_survives_and_no_gain_is_killed(folder):
    assert "cannot be changed" in lock(folder)
    write(folder, around(40, 12), around(56, 12, 2))
    out = kt.run("kill test run claim")
    assert out.startswith("SURVIVED") and "locked before the numbers file existed" in out
    lock(folder, "second", file="m.csv")
    write(folder, around(40, 12, 3), around(40, 12, 4), file="m.csv")
    assert kt.run("kill test run second").startswith("KILLED")


def test_a_gain_below_the_mark_is_killed(folder):
    lock(folder)
    write(folder, around(40, 40), around(44, 40, 2))
    assert kt.run("kill test run claim").startswith("KILLED")


def test_down_is_the_good_direction_when_asked(folder):
    lock(folder, better="down")
    write(folder, around(40, 12), around(24, 12, 2))
    out = kt.run("kill test run claim")
    assert out.startswith("SURVIVED") and "Gain: +" in out


def test_steady_growth_is_not_credited_to_the_claim(folder):
    lock(folder, compare="before, after")
    grow = [v + i for i, v in enumerate(around(40, 80, spread=2))]
    write(folder, grow[:40], grow[40:], ("before", "after"))
    assert sum(grow[40:]) > 1.4 * sum(grow[:40]), "the after rows are far higher"
    out = kt.run("kill test run claim")
    assert out.startswith("KILLED") and "season" in out


def test_a_step_on_top_of_growth_survives(folder):
    lock(folder, compare="before, after")
    grow = [v + i / 4 + (20 if i >= 40 else 0) for i, v in enumerate(around(40, 80, spread=2))]
    write(folder, grow[:40], grow[40:], ("before", "after"))
    assert kt.run("kill test run claim").startswith("SURVIVED")


def test_a_gain_that_fades_is_killed(folder):
    lock(folder)
    write(folder, around(40, 30), around(70, 15, 2) + around(40, 15, 3))
    out = kt.run("kill test run claim")
    assert out.startswith("KILLED") and "needed: passed" in out and "in both: failed" in out


def test_a_small_wild_group_counts_as_noise():
    values, second = [40.0, 41.0] * 30 + [10.0, 90.0] * 4, [0] * 60 + [1] * 8
    assert kt._gain(values, second, False)[1] > 12, "8 rows that jump by 40 leave about 15 of noise"


def test_one_giant_row_is_not_a_gain(folder):
    lock(folder)
    write(folder, around(40, 12), around(40, 11, 2) + [400])
    assert kt.run("kill test run claim").startswith("NOT ENOUGH DATA")


def test_not_enough_data_keeps_the_claim_open_and_hides_the_gain(folder):
    lock(folder)
    write(folder, around(40, 5), around(90, 5, 2))
    out = kt.run("kill test run claim")
    assert out.startswith("NOT ENOUGH DATA") and "Gain" not in out
    write(folder, around(40, 10, spread=25), around(90, 10, 2, spread=25))
    out = kt.run("kill test run claim")
    assert out.startswith("NOT ENOUGH DATA") and "Gain" not in out and "rows in each group would do" in out
    write(folder, around(40, 12), around(56, 12, 2))
    assert kt.run("kill test run claim").startswith("SURVIVED")


def test_a_claim_is_locked_and_judged_once(folder):
    lock(folder)
    assert "already locked" in lock(folder, mark="1%")
    write(folder, around(40, 12), around(40, 12, 2))
    first = kt.run("kill test run claim")
    write(folder, around(40, 12), around(90, 12, 2))
    again = kt.run("kill test run claim")
    assert again.startswith(first) and "judged once" in again


def test_the_same_numbers_cannot_judge_a_second_claim(folder):
    lock(folder)
    write(folder, around(40, 12), around(44, 12, 2))
    kt.run("kill test run claim")
    lock(folder, "easier", mark="10%")
    assert "new numbers" in kt.run("kill test run easier")


def test_it_says_when_the_numbers_were_there_first(folder):
    write(folder, around(40, 12), around(56, 12, 2))
    lock(folder)
    assert "already there when the claim was locked" in kt.run("kill test run claim")


@pytest.mark.parametrize("text, says", [
    ("group,value\nwithout,40\nwith,\n", "line 3"),
    ("group,value\nwithout,nan\n", "line 2"),
    ("group,value\nwithout,40\nwith,40,5\n", "line 3"),
    ("group,value\nwithout,40\nmaybe,41\n", '"maybe"'),
    ("day,bookings\n1,40\n", "columns group and value"),
    ("", "columns group and value"),
    ("group,value\n" + "without,0\n" * 8 + "with,4\n" * 8, "above 0"),
])
def test_bad_numbers_are_named_and_nothing_is_judged(folder, text, says):
    lock(folder)
    (folder / "n.csv").write_text(text, encoding="utf-8")
    out = kt.run("kill test run claim")
    assert out.startswith("Nothing was judged") and says in out
    assert "OPEN" in kt.run("kill test list")


def test_before_rows_must_come_first(folder):
    lock(folder, compare="before, after")
    write(folder, around(40, 12), around(56, 12, 2), ("after", "before"))
    assert "date order" in kt.run("kill test run claim")


def test_a_missing_file_and_a_missing_name(folder):
    lock(folder)
    assert "I cannot read" in kt.run("kill test run claim")
    assert "no kill test with that name" in kt.run("kill test run other")


@pytest.mark.parametrize("change", [{"mark": "0%"}, {"mark": "lots"}, {"rows": 3}, {"better": "sideways"},
                                    {"compare": "a, b"}, {"file": "n.xlsx"}])
def test_a_bad_rule_is_not_locked(folder, change):
    assert lock(folder, **change).startswith("Nothing is locked")
    assert not list(folder.glob("kill_tests/*.json"))


def test_a_half_filled_form_is_not_locked(folder):
    out = kt.run("kill test new claim\nclaim: More bookings")
    assert "Missing: numbers, compare, better, at least, rows" in out
    assert "a name" in kt.run("kill test new\nclaim: More bookings")


def test_a_name_cannot_leave_the_folder(folder):
    lock(folder, "../../escape")
    assert not list(folder.rglob("escape*"))


def test_a_model_cannot_lock_or_judge(folder):
    assert "in your own message" in kt.run("kill test new x", app="CODEC Chat (llm-routed)")


def test_any_other_wording_shows_the_form(folder):
    for text in ("kill test", "what is a kill test?", "", None):
        assert "kill test new my-claim" in kt.run(text)


@pytest.mark.parametrize("compare, n, alike", [("without, with", 16, 0), ("without, with", 40, 0),
                                               ("before, after", 26, 0), ("before, after", 26, 0.8)])
def test_luck_alone_seldom_survives(compare, n, alike):
    """Made-up weeks with no gain at all (alike: how much a week resembles the last one)."""
    r, passed, first = random.Random(7), 0, compare.split(", ")
    test = {"compare": compare, "better": "up", "at_least": 20, "rows": 8}
    for _ in range(400):
        rows, last = [], r.gauss(0, 5)
        for i in range(2 * n):
            last = alike * last + r.gauss(0, 5 * (1 - alike ** 2) ** 0.5)
            rows.append((first[i >= n], 40 + last))
        passed += kt._judge(test, rows)[0] == "SURVIVED"
    assert passed <= 0.03 * 400


def test_a_built_in_the_chat_can_reach_and_the_connector_cannot():
    from codec_config import is_dangerous_skill_code
    from routes.chat import CHAT_SKILL_ALLOWLIST
    assert "kill_test" in CHAT_SKILL_ALLOWLIST and kt.SKILL_MCP_EXPOSE is False
    assert is_dangerous_skill_code((REPO / "skills" / "kill_test.py").read_text(encoding="utf-8")) == (False, "")


def test_a_whole_form_typed_in_the_chat_arrives_line_by_line(folder, monkeypatch):
    from codec_dispatch import registry
    from routes import chat
    if not registry.names():
        registry.scan()
    monkeypatch.setattr(registry.load("kill_test"), "FOLDER", folder / "kill_tests")  # the registry's own copy
    form = re.search(r"kill test new.*?rows: \d+", kt.HELP, re.S)[0]
    name, out = chat._try_skill("K" + form[1:])
    assert name == "kill_test" and out.startswith("Locked: my-claim")
    assert chat._try_skill("What is a kill test?")[0] == "kill_test"
    assert "already locked" in chat._try_explicit_skill("kill_test", form.removeprefix("kill test "))[1]


def test_the_example_in_the_help_can_be_locked(folder, monkeypatch):
    form = re.search(r"kill test new.*?rows: \d+", kt.HELP, re.S)[0]
    assert kt.run(form.replace("~/Documents", str(folder))).startswith("Locked: my-claim")
