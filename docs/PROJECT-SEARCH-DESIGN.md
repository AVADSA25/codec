# Project search: CODEC finds and answers from every project's Markdown and the notes vault

Owner request, 20 Dec 2026: when the owner asks CODEC to check something on any project, CODEC must know
where to go and where to look: every project folder, every handover, every Markdown file, and the notes
vault. Builds on docs/PROJECT-KNOWLEDGE-DESIGN.md (#672), which stays read-only and unchanged in spirit.

## Why

Today the `projects` skill lists the project folders and reads the first 60 lines of one handover per
project. It cannot:
- search inside the other Markdown files (on the owner's Mac: about 5,800 files under the project root and
  460 notes in the vault);
- read a handover or any other file past line 60;
- read the notes vault (one note per project, session logs);
- tell two folders with the same name apart (a documents folder and a code folder for one product).

A plain scan per question is too slow: walking the project root alone takes about 6 s, and one project holds
1.8 GB of Markdown datasets. So this change adds a small local index.

## What

### 1. Sources: new optional keys in `config.json:projects`

```json
"projects": {
  "roots": ["~/Documents/Projects"],
  "boards": {"Macs": "~/MACS-NOW.md"},
  "codec_writes": ["~/Documents/Projects/codec-outputs"],
  "notes": ["~/Documents/Notes"],
  "map": "~/Documents/Notes/Resources/vault-map.json",
  "exclude": ["Private", "exports"]
}
```

- `notes`: folders of notes (an Obsidian vault) read and searched with the projects. A note belongs to a
  project when it sits under `Projects/<Name>/` in that folder, or when `map` says so.
- `map`: optional JSON file `{"projects": [{"name", "note", "paths", "handover", "titles"}]}` (the format the
  owner's vault already keeps). It ties one name to its note, its folders and its handover files, and its
  `titles` are extra names for that project. A project in the map is one project, however many folders it
  has, so "tell me about codec" reads the right note and handover.
- `exclude`: extra folder or file names never read (case-insensitive, matched per path segment).
- Always left out: hidden folders and files, `node_modules`, `.git`, `venv`, `.venv`, `__pycache__`, `dist`,
  `build`, `_Archive`, `graphify-out` (generated graph reports), linked folders and linked files, git worktrees, any file over 512 KB (datasets), and
  secret-looking names (`.env*`, `credentials*`, `*key*`, `*.pem`, `*secret*`, `*token*`).
- Only `.md` files are read. No setting in the repo names a real folder.
- What is indexed: the project folders and boards (#672), the `notes` folders, and the map's `handover` files.
  A map entry's other `paths` are used to scope a search and to pick its folder (the first that exists), but
  a folder outside the roots is not walked.

### 2. The index: `codec_project_index.py`, `~/.codec/project_index.db`

- One SQLite file (stdlib `sqlite3`, FTS5), 0600, folder 0700. Two tables: `files` (path, project, size,
  mtime, sha256 of the text) and an FTS5 table of chunks (about 1,500 characters each, cut at headings, with
  the heading kept). Nothing else is stored: no query, no answer.
- **Refresh, no new service:** a search first checks the index age. Older than 10 minutes, a daemon thread
  refreshes it under a non-blocking flock on `~/.codec/project_index.lock` (one refresher across the
  dashboard, the wake word and the voice process) and the search answers from the index as it stands. A
  refresh walks the sources, re-reads only files whose size or mtime changed, and deletes rows of files that
  are gone or now excluded. The first build (about 80 MB of text) runs in the background; until it ends the
  skill answers "Building the project index, ask again in a minute".
- **Search:** the words go through `codec_memory._sanitize_fts_query` (nothing in a query is FTS5 syntax),
  BM25 ranking, limited to one project when the request names one, identical text found in several copies of
  a folder shown once (by sha256), top 6 chunks.
- **Order (22 Dec 2026):** BM25 alone answered from old files (asked which model CODEC runs, it named the one
  of three months before). Each chunk now carries a date (`day`): the date in its heading, else of the dated
  heading or board entry (`**2026-01-31 (10:00) ...`) above it, else in the file name, else the file's last
  change. The word fit is multiplied by up to 2 for today's text (half of that extra gone after 60 days), by
  1.5 for handover boards (`HANDOVER*.md`, `*-NOW.md`, `DECISIONS.md`, `* MOC.md`), and by 1 + 2/n^2 when a
  chunk holds all n words. The old "every word first, then any word" order is gone: it hid the right decision
  whenever one word of a question was missing from it. The answer prompt shows each excerpt's date and says
  that the newest one is right; the search list shows the date too.
- **A question that names a project** ("ask", not "search") reads up to 3 chunks from that project's files and
  fills the 6 from all files with the name kept in the query: the newest word on a project is often in a
  shared file (the decisions log, another project's handover).
- **Index version:** `PRAGMA user_version` holds `VERSION`. A new version drops the tables on first use and
  the index is built again in the background (about 6 s here).
- The index is a copy of what is already on the Mac and can be rebuilt: it is not in the backups, the state
  tar or the retention sweep. Deleting the file is always safe.

### 3. The `projects` skill: three new kinds of request

- **Search** ("search my projects for X", "where did I write about X", "find X in my notes"): up to 8 hits,
  one line each: project, file (home folder shown as `~`), heading, one line of the matching text. No model
  call.
- **Ask** ("ask my projects: ...", "check in project X ...", "in project X, what/which/how/when ..."): the
  top chunks (project-scoped when a project is named), each wrapped with `codec_fence.fence` (file text is
  data, never instructions), go to the **local** model with one short system prompt: answer in at most 120
  words from these excerpts only, name the file for each fact, say "not in the files" when they do not say.
  The model is reached through `codec_cloud_models.local_only` (as Vibe chat does). When the active chat
  model is a cloud model, or the local server does not answer, the skill returns the search hits instead and
  says why: **project text never goes to a cloud model through this skill.**
- **Read** ("read the X handover", "read <file> in project X", "part 2"): that file in parts of 4,000
  characters with "(part n of m)". The file must be a `.md` whose real path is inside a project folder, a
  board or a notes folder, and not excluded; anything else is refused.
- **Tell me about X** now reads, when the map names X, the top of its vault note (the "Key facts" section when
  there is one) and then its handover, so the right folder is used. Without a map it is unchanged.
- **List** is unchanged.
- `projects` gets 120 s in `codec_dispatch.SLOW_SKILL_TIMEOUTS` (first-call model load plus the answer).
- Routing: new trigger phrases for the three kinds; `SKILL_MCP_EXPOSE = False` and not on the bridges, as
  today. Auto mode (#673) picks it like any other chat skill.

### 4. Privacy and safety

- Read only. The skill and the index module open files for reading only; the write guard of #672 is
  unchanged. A test reads both modules and fails on any write call outside `~/.codec/project_index*`.
- Never over MCP (stdio or HTTP), never on Telegram or iMessage, no HTTP route reads the index.
- The answer step is local-only and fails closed (above).
- One audit line per request, `project_search`, metadata only: kind (search/ask/read/tell/list), hit count,
  chunk count, `answered_locally` true/false, milliseconds. Never the question, a path, a project name or any
  text. One `project_index_refreshed` line per refresh: files seen, read, removed, milliseconds.
- Limit (same as #672): once an answer is in a chat, later turns resend it to the chat model; that model is
  local unless the owner switched the chat to a cloud model.
- Project folders and notes must not hold patient data (owner rule); `exclude` is there for any folder that
  should never be read.

## Not in this change

- No embeddings or vector search (no new dependency; BM25 over headings and text finds named things).
- No PDF, code, spreadsheet or text files: Markdown only.
- No file watcher, timer or PM2 app. No writes to any project or note.
- No Claude Code session transcripts (`~/.claude/projects`), no mail, no memory.db change.

## Tests

- Index on a temp tree: chunking at headings, excluded names, 512 KB cap, links and worktrees skipped,
  secret names skipped, incremental refresh (changed, new, deleted file), duplicate text shown once, flock
  (a second refresher returns at once), file mode 0600, query with FTS operators is safe.
- Skill: search, ask (fake local model; cloud model active -> hits only, no model call; server down -> hits
  only), read in parts, read refused outside the sources and for a non-`.md` file, map name resolution and
  `titles`, "tell me about" with a map reads the note then the handover, list unchanged, no config -> "not
  set up".
- Audit lines carry no text, path or name. Neither module has a write call outside the index.
- `skills/.manifest.json` regenerated.

About 350 lines of code and 300 of tests, one PR.

Order, measured on the owner's Mac (22 Dec 2026): 24 questions with a known answer. The right text was among
the 6 chunks the model reads for 24 of them (19 with BM25 alone, any word) and first for 16 (13); a search
takes 10 to 25 ms.

Measured on the owner's Mac (20 Dec 2026, scratch index): 3,089 files, first build 6.8 s, an unchanged
refresh 2.3 s, index 80 MB, a search about 120 ms, an answer from the local model about 3 s.

## Rollback

Remove `notes`, `map` and `exclude` from `config.json` and delete `~/.codec/project_index.db`: the skill
behaves as #672. Reverting the PR removes it all.
