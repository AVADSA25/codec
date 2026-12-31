# Kill test

A skill that tries to prove a claim wrong with numbers. It answers **survived**, **killed** or **not enough data**.

## Why
Any set of numbers can be read as good news after the fact. The kill test takes that choice away: the claim, the smallest gain worth having and the number of rows are locked first, the numbers are read after, and a claim is judged once.

## Use
In chat, `kill test new <name>` with six lines (claim, numbers, compare, better, at least, rows) locks a claim. `kill test run <name>` judges it. `kill test` alone lists the claims and shows the form. The numbers are a CSV file with the columns `group` and `value`.

- **without, with**: the new thing was on for some rows and off for others. Let chance decide which: it is the only design that rules out most other explanations.
- **before, after**: it started one day and stayed. Growth over time is taken out as a straight line, so it needs far more rows, and the season is not ruled out.

## Checks, in order
1. **Rows.** Fewer than the locked number in either group: not enough data.
2. **Noise.** The mark must be at least 2.5 times the noise of the gain, otherwise the numbers could not show it: not enough data, with an estimate of the rows needed and the smallest mark these numbers could answer. Up to here the answer never says what the gain looks like, so waiting for more rows is not a second look.
3. **Same numbers.** A file that already judged a claim cannot judge another one.
4. **Size.** The gain must reach the mark. With check 2 this also means at least 2.5 times the noise.
5. **It lasts.** The first and the second half of the new rows must each show at least half the mark.

Noise is the larger of the ordinary standard error and one that allows for unequal spread.

The answer also says whether the numbers file existed before the claim was locked, and what the design cannot rule out.

## Limits
- A true gain exactly as large as the mark survives only about half the time. The mark is the smallest gain worth having, not the gain hoped for.
- Growth that bends, and a season, are not taken out.
- The two-halves check uses plain averages. In a shrinking business it can kill a real gain.
- Weeks that resemble the week before make the noise look smaller than it is. Tried on made-up numbers with no gain (12 to 60 rows a group, up to 0.8 alike): at most 1 in 100 claims survived.
- It trusts the numbers it is given.

## Safety
Local only (`SKILL_MCP_EXPOSE = False`). It reads one CSV file the owner names and writes one JSON file per claim to `~/.codec/kill_tests/`. A model-written skill tag cannot lock or judge a claim. No value of the file is shown in an error, only the line number (and an unknown group name).

## Tests
`tests/test_kill_test_skill.py`. Every check has a planted case it must catch. With no gain at all, at most 3 in 100 made-up claims may survive.
