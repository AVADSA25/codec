# Project knowledge: CODEC can read the owner's projects, and never rewrite them

Owner request, 19 Dec 2026: give CODEC read-only knowledge of all the owner's projects (names, what is behind
each, what was built, how it runs). CODEC must never be able to rewrite any project.

## What

### 1. Where the projects are: `config.json:projects`

```json
"projects": {
  "roots": ["~/Documents/Projects"],
  "boards": {"Macs": "~/MACS-NOW.md"},
  "codec_writes": ["~/Documents/Projects/codec-outputs"]
}
```

- `roots`: folders whose sub-folders are projects. A sub-folder whose name starts with `_` is a group (its
  own sub-folders are projects), except one named `_Archive`, which is left out. Hidden folders and git
  worktrees (a `.git` file, not a folder: a working copy of another project) are left out.
- `boards`: optional extra name -> one Markdown file (a project whose board lives elsewhere).
- `codec_writes`: optional folders inside the roots that are CODEC's own output (Project-mode and crew run
  folders the owner granted). They stay writable; everything else inside the roots does not.
- Nothing in the repo names a real folder: no setting, no projects, no protection. Personal paths stay in the
  owner's own `config.json`.

### 2. Reading: the `projects` skill (`skills/projects.py`)

- "list my projects" / "what projects do I have": one line per project, the name and what it is (the
  "What it is" line of its handover, else its first plain line), sorted by name; at most 120.
- "tell me about project X" / "status of the X project" / "how does X run": the project whose name best
  matches, then the top of its handover (60 lines, at most 4,000 characters), the folder and the date of its
  last change.
- The handover is the first of `HANDOVER.md`, `HANDOVER*.md`, `*-NOW.md`, `README.md` in the project folder.
- Read only: files are opened for reading, nothing is written, nothing is run, at most 200 projects and
  256 KB per file are read. Linked folders and linked files are skipped.
- Duplicate names get their group in brackets ("codec (_Live)"). A name is found by its words in the request,
  else by a close match (voice typos).
- `SKILL_MCP_EXPOSE = False`: project and client names never go to claude.ai through CODEC. It is added to
  the chat's skill list (`CHAT_SKILL_ALLOWLIST`) and answers in the chat, voice and wake word. It is not on
  `BRIDGE_SAFE_SKILLS`, so the Telegram and iMessage bridges never run it.
- Limit: once the answer is in a chat, later turns resend it to the chat model, as with every skill; that
  model is local unless the owner switched the chat to a cloud model.

### 3. Never rewriting: `codec_write_policy`

`check_write` (used by the `file_write` skill, the chat's save-file route and the crew `file_write` tool)
refuses any path whose real path is inside a project root, with two exceptions: CODEC's own workspace
(`~/codec-workspace`, real path), where Vibe projects and the crew shell write, and the `codec_writes` folders. The `file_ops` skill, which
had its own list and did not use `check_write`, now asks the same project check before a write or an append
(its reads are unchanged). Narrowing only: nothing that was refused before is allowed now.

Added 22 Dec 2026: the folder CODEC runs from is refused always, before any setting is read. Until then it was
protected only when `projects.roots` covered it, so an install in Documents without that setting could have
overwritten its own code. The refusals (project roots, the vault's `_system`, CODEC's own folder, and the blocked
folders of `file_ops`) also ignore letter case now: a Mac opens `~/documents/claude/x` and `~/Documents/Claude/x`
as the same file, and the comparison did not.

What this does not cover, and why:
- The `terminal` skill runs any command after the owner types the literal confirmation word (strict consent);
  that is the owner's own act, as today.
- A Vibe folder the owner attaches by hand at this Mac is written by its agent, inside its sandbox profile;
  attaching is the owner's own click (R-17), unchanged.

## Not in this change

- No index file, no background scan, no new service: the skill reads the folders when asked.
- No search inside project files beyond the handover. No write path of any kind.

## Tests

- Skill: list and detail on a temp tree (groups, `_Archive` left out, hidden left out, board files, handover
  order, duplicate names, close match, caps, linked folders skipped), no config -> a short "not set up"
  answer, the skill module has no write call (`open(...,'w'/'a')`, `os.remove`, `shutil`, `subprocess`).
- Write policy: a path inside a root is refused, the workspace inside a root is allowed, a symlink into a root
  is refused, no `projects` setting changes nothing; `file_ops` write and append refused inside a root, read
  allowed.
- `skills/.manifest.json` regenerated for the two skill files.

## Rollback

Remove `projects` from `config.json`: the skill answers "not set up" and the write check is exactly as
before. Reverting the PR removes both.
