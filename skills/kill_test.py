"""CODEC Skill: kill test. Judge a claim by numbers, with the rule locked before the numbers are read.

"kill test new" locks a claim, "kill test run" judges it once: survived, killed or not enough data.
The method and why each check is there: docs/KILL-TEST-DESIGN.md."""
import csv
import datetime
import hashlib
import json
import math
import re
from pathlib import Path

SKILL_NAME = "kill_test"
SKILL_DESCRIPTION = ("Try to kill a claim with numbers: the pass mark is locked before the numbers are read, then the "
                     "claim is judged once: survived, killed or not enough data")
SKILL_TRIGGERS = ["kill test"]
SKILL_MCP_EXPOSE = False  # reads files by path

FOLDER = Path.home() / ".codec" / "kill_tests"
SURE = 2.5  # the pass mark must be this many times the noise, or the numbers cannot answer
FIELDS = ("claim", "numbers", "compare", "better", "at least", "rows")
TIMED = {"before, after": True, "without, with": False}

HELP = """A kill test tries to prove your claim wrong. Lock the claim first, collect the numbers after:

kill test new my-claim
claim: one sentence that can be wrong
numbers: ~/Documents/my-claim.csv
compare: without, with
better: up
at least: 20%
rows: 8

- numbers: a CSV file with the columns group and value, one row per day, week or customer.
- compare: "without, with" when the new thing was on for some rows and off for others, best chosen by coin flip. \
"before, after" when it started one day and stayed; rows in date order. It needs far more rows.
- better: up or down. at least: the smallest gain worth having. rows: the least you want in each group, 8 or more.

Then: kill test run my-claim"""


def _tests():
    return {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in sorted(FOLDER.glob("*.json"))}


def _now():
    return datetime.datetime.now().strftime("%d %B %Y, %H:%M")


def _new(name, text):
    given = {}
    for line in text.splitlines():
        key, _, value = line.partition(":")
        if value.strip():
            given[key.strip().lower()] = value.strip()
    missing = [f for f in FIELDS if f not in given]
    if not name or missing:
        return f"Nothing is locked. Missing: {', '.join(missing if name else ['a name'] + missing)}.\n\n{HELP}"
    compare = ", ".join(g.strip().lower() for g in given["compare"].split(","))
    mark = re.fullmatch(r"(\d+(?:\.\d+)?)\s*%", given["at least"])
    wrong = []
    if compare not in TIMED:
        wrong.append('compare must be "without, with" or "before, after"')
    if given["better"].lower() not in ("up", "down"):
        wrong.append("better must be up or down")
    if not mark or not float(mark[1]):
        wrong.append("at least must be a percentage above 0, for example 20%")
    if not re.fullmatch(r"[0-9]{1,6}", given["rows"]) or int(given["rows"]) < 8:
        wrong.append("rows must be a whole number, 8 or more")
    if not given["numbers"].lower().endswith(".csv"):
        wrong.append("numbers must be a .csv file")
    if wrong:
        return f"Nothing is locked: {'; '.join(wrong)}."
    path = Path(given["numbers"]).expanduser()
    test = {"claim": given["claim"], "numbers": str(path), "compare": compare, "better": given["better"].lower(),
            "at_least": float(mark[1]), "rows": int(given["rows"]), "locked": _now(), "numbers_existed": path.exists()}
    FOLDER.mkdir(parents=True, exist_ok=True)
    try:
        with open(FOLDER / f"{name}.json", "x", encoding="utf-8") as f:
            json.dump(test, f, indent=1)
    except FileExistsError:
        return f"{name} is already locked and cannot be changed. For another claim, use another name."
    return (f"Locked: {name}. {given['claim']}\nPass mark: {test['better']} by at least {test['at_least']:g}%, "
            f"{test['rows']} rows or more in each group ({compare}). It cannot be changed any more.\n"
            f"Numbers go in {path}, columns group and value. Then: kill test run {name}")


def _read(path):
    """The rows as (group, value), or a ValueError that says which line is wrong."""
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    if not rows or not {"group", "value"} <= set(rows[0]):
        raise ValueError("the file needs the columns group and value, and at least one row")
    out = []
    for n, row in enumerate(rows, 2):
        if None in row:  # "40,5" would be read as 40
            raise ValueError(f"line {n} has more columns than the first line (write 40.5, not 40,5)")
        try:
            value = float(row["value"])
        except (TypeError, ValueError):
            value = math.nan
        if not math.isfinite(value):
            raise ValueError(f"line {n} has no number in the column value")
        out.append(((row["group"] or "").strip().lower(), value))
    return out


def _gain(values, second, timed):
    """How much higher the second group is, and the noise of that figure (standard error).
    timed: a straight line over time is taken out first, so steady growth is not credited to the claim."""
    n = len(values)
    middle = (n - 1) / 2

    def rest(column):
        mean = sum(column) / n
        slope = sum((i - middle) * c for i, c in enumerate(column)) * 12 / (n ** 3 - n) if timed else 0
        return [c - mean - slope * (i - middle) for i, c in enumerate(column)]

    y, d = rest(values), rest(second)
    size = sum(x * x for x in d)
    gain = sum(a * b for a, b in zip(d, y)) / size
    left = [a - gain * b for a, b in zip(y, d)]
    free = n - 2 - timed
    plain = sum(e * e for e in left) / free / size
    # The plain figure is too small when the smaller group jumps around more than the other one.
    uneven = sum((b * e) ** 2 for b, e in zip(d, left)) * n / free / size ** 2
    return gain, math.sqrt(max(plain, uneven))


def _judge(test, rows):
    """(verdict, reasons). Until the numbers are enough, the reasons say nothing about the gain."""
    first, last = test["compare"].split(", ")
    timed = TIMED[test["compare"]]
    strange = sorted({g for g, _ in rows} - {first, last})
    if strange:
        raise ValueError(f'the column group may only hold {first} and {last}, not "{strange[0]}"')
    second = [int(g == last) for g, _ in rows]
    if timed and second != sorted(second):
        raise ValueError("the rows must be in date order: every before row first, then every after row")
    sign = 1 if test["better"] == "up" else -1
    values = [sign * v for _, v in rows]
    old = [v for v, s in zip(values, second) if not s]
    new = [v for v, s in zip(values, second) if s]
    if min(len(old), len(new)) < test["rows"]:
        return "NOT ENOUGH DATA", [f"{first}: {len(old)} rows, {last}: {len(new)} rows. {test['rows']} are needed in each."]
    base = sum(old) / len(old)
    if base * sign <= 0:
        raise ValueError(f"the average of {first} must be above 0, or a percentage means nothing")
    scale = 100 / abs(base)
    gain, noise = (x * scale for x in _gain(values, second, timed))
    mark = test["at_least"]
    if noise * SURE > mark:
        need = math.ceil(min(len(old), len(new)) * (noise * SURE / mark) ** 2)
        least = math.ceil(noise * SURE)
        return "NOT ENOUGH DATA", [
            f"These numbers jump around too much: they can only show a gain of {least}% or more, and your mark is {mark:g}%.",
            f"About {need} rows in each group would do. Or lock a new claim with a mark of {least}% or more."]
    half = len(new) // 2
    parts = [(sum(p) / len(p) - base) * scale for p in (new[:half], new[half:])]
    big, lasting = gain >= mark, min(parts) >= mark / 2
    return "SURVIVED" if big and lasting else "KILLED", [
        f"Gain: {gain:+.1f}%, give or take {2 * noise:.1f}. At least {mark:g}% was needed: {'passed' if big else 'failed'}.",
        f"Does it last: {parts[0]:+.1f}% in the first half of the {last} rows, {parts[1]:+.1f}% in the second. "
        f"At least {mark / 2:g}% was needed in both: {'passed' if lasting else 'failed'}.",
        f"Rows: {len(old)} {first}, {len(new)} {last}."]


def _run(name):
    tests = _tests()
    if name not in tests:
        return f"There is no kill test with that name.\n\n{_list(tests)}"
    test = tests[name]
    if "answer" in test:
        return f"{test['answer']}\n\nJudged on {test['judged']}. A claim is judged once."
    path = Path(test["numbers"])
    try:
        rows = _read(path)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        verdict, reasons = _judge(test, rows)
    except (OSError, UnicodeDecodeError, csv.Error):
        return f"I cannot read {path}. Nothing was judged."
    except ValueError as e:
        return f"Nothing was judged: {e}."
    if verdict == "NOT ENOUGH DATA":
        return "\n- ".join([f"{verdict}: {test['claim']}", *reasons]) + "\n\nThe claim stays open. Add rows and run it again."
    used = [n for n, t in tests.items() if t.get("digest") == digest]
    if used:
        return f"These numbers already judged {used[0]}. A new claim needs new numbers."
    seen = ("The numbers file was already there when the claim was locked, so I cannot tell whether the mark was "
            "chosen after a look." if test["numbers_existed"] else "The claim was locked before the numbers file existed.")
    open_door = ("the season, and anything else that changed at the same time" if TIMED[test["compare"]]
                 else "a difference that was there from the start, unless chance decided which rows got it")
    test["answer"] = "\n- ".join([f"{verdict}: {test['claim']}", *reasons, seen, f"Not ruled out: {open_door}."])
    test.update(verdict=verdict, digest=digest, judged=_now())
    tmp = FOLDER / f"{name}.tmp"
    tmp.write_text(json.dumps(test, indent=1), encoding="utf-8")
    tmp.replace(FOLDER / f"{name}.json")
    return test["answer"]


def _list(tests):
    if not tests:
        return "No kill tests yet."
    return "Kill tests:\n" + "\n".join(f"- {n}: {t.get('verdict', 'OPEN')}. {t['claim']}" for n, t in tests.items())


def run(task, app="", ctx=""):
    if "llm-routed" in (app or "").lower():
        return "I only lock or judge a claim when you ask me directly, in your own message."
    text = re.sub(r"^.*?\bkill test\b", "", task or "", count=1, flags=re.I | re.S)  # picked with '@', the words are not there
    word, name, rest = re.match(r"[\s:,]*(?:(new|run|list)\b)?[ \t:,]*([\w-]*)[^\n]*(.*)", text, re.I | re.S).groups()
    word, name = (word or "").lower(), name.lower()
    if word == "new":
        return _new(name, rest)
    if word == "run":
        return _run(name)
    return f"{_list(_tests())}\n\n{HELP}"
