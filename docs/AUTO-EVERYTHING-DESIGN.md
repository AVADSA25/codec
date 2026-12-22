# Auto reaches everything, and Claude can start CODEC's long jobs

Status: approved by the owner on 22 Dec 2026. Part 1 is built (see 1.5 for what differs). Part 2 comes as its own PR.

Owner's question (22 Dec 2026): where do we stand with one mode where every CODEC function is reachable, and with
giving Claude full access to what CODEC can do? Two parts, two PRs. Part 1 stands on its own.

## Where it stands today

| | Auto page (docs/AUTO-MODE-DESIGN.md) | Claude, through the CODEC connector |
|---|---|---|
| Skills (94) | 65 | 75 offered: 54 at once, 16 after the owner's Allow, 5 always refused |
| 12 crews | yes, after a card | no |
| Projects | yes, plan approved in the chat | no |
| Create image | no | no |
| Vibe coding agent | no | no |
| Files and photos | no | not needed (Claude has its own) |
| Live voice call | no | not needed |

## Part 1: the Auto page (PR 1)

### 1.1 Two new decisions for the router

`codec_auto_router.py` gets two more native tools next to `run_crew` and `start_project`:

- `create_image {prompt}`: offered only when `codec_image.unavailable_reason()` is empty. Decision `kind: "image"`.
- `build_app {title, goal}`: "write or change code: a page, a small app, a script". Offered only when Vibe projects
  and the Vibe agent are on. Decision `kind: "vibe"`.

Both are `approval: "confirm"`, set in the module, never by the model. The page runs them with existing endpoints:

| kind | card | then |
|---|---|---|
| image | "Create this image?" with the prompt, and "about 2 minutes, chat waits meanwhile" | `POST /api/image/jobs`, `GET /api/image/jobs/{id}` every 2 s, the picture inline, Cancel |
| vibe | "Build this in Vibe?" with the goal | `POST /api/vibe/projects`, `POST .../agent/run`, progress from `GET .../agent/{run}`, the final report, and a link "Open in Vibe" (`/vibe?project=<id>`) |

Vibe keeps its own rules: the local model, a new project folder each time, a checkpoint before and after every change,
one run at a time (a second one answers "busy"). A run started from the phone gets no commands, as today.

### 1.2 Files and photos

One attach button in the composer (`<input type="file" multiple>`; on the phone it offers camera, photos and files).
At most 5 files, 50 MB each, read by the existing `/api/upload` and `/api/upload_image`, whose text is already fenced
as data.

- The router gets the typed words and the file names, never the contents. With a file attached it may choose an
  answer, a crew, a Project, an image or Vibe, but no skill: a skill takes one short line and would miss the file.
- An answer, crew, Project or Vibe goal gets the file's text added. An image gets the photo itself as a reference.
- Files stay with the conversation until removed or New chat, so a second question about the same menu works. Their
  text lives in the page's memory only, never in `sessionStorage`; after a reload the page says to attach them again.

### 1.3 Live call

A phone button in the top row opens `/voice?auto=1`, which exists and starts the call. No routing.

### 1.4 Ten more skills

New set `AUTO_EXTRA_SKILLS` in `routes/palette.py`. Auto may route to them and the explicit pick path
(`_try_explicit_skill`) may run them. The chat's own allowlist does not change, so no chat phrase, `[SKILL:]` tag or
wake word reaches them in a new way.

| How | Skills |
|---|---|
| At once (they only read) | `active_window`, `audit_verify`, `notification_reader`; `web_fetch` only with the Web switch on |
| Run card | `email_triage`, `memory_save`, `memory_entities`, `tts_say` |
| Existing strict question | `file_write`, `imessage_send` |

The strict question shows only the first 200 characters of a request today. For a message or a file that hides what
is sent, so `codec_consent.chat_consent_ok` shows up to 1,500 characters and says how many more there are.

**Stay out, 19 skills:** `python_exec`, `create_skill`, `skill_forge`, `self_improve`, `plugin_approve` (they create
or trust code); `mouse_control` (slow, and blind from a phone); `model_switch` and `compare` (Settings and Compare
pages; Compare can cost money); six `cookbook_*` (Cookbook page); `mcp_connect` ('@' in Chat); `ask_user`, `stuck`,
`auto_memorize`, `fact_extract` (CODEC's own helpers). The router's system prompt names these pages, so a request for
one gets "that is under Settings > Models" instead of silence.

After part 1, Auto reaches 75 of 94 skills, all 12 crews, Projects, Vibe, images, files, photos and the live call.
What is left out is left out on purpose.

### 1.5 As built

- The page for a closed function is a third new tool, `show_page {page}` (Settings > Language model, Compare models,
  Skills, '@' in Chat): the model names one of four pages, the code holds the addresses. Decision `kind: "page"`.
- Attached files go into a Vibe project as its files, not into the goal, which holds at most 4,000 characters.
- A photo is read by the vision model at the first question that needs its text; an image job gets the photo only.
- File limit 36 MB: `/api/upload` takes 50 MB of base64, which is 37 MB of file.
- A file that already went with a message no longer keeps the skills away (`asked: true`), or the weather would stop
  working until the owner removes the file. Skills that work on a text (`translate`, `json_formatter`) still stay out.
- A path inside an attached file is not a path the owner typed: `codec_agent_plan.extract_user_paths` skips the file
  blocks, so a document cannot add a folder to a Project's permissions. The plan card lists every permission (it
  stopped at 12 before).
- `web_fetch` is offered only when the message or the conversation holds an http(s) address.
- When the model promises something in words but calls no tool, the router asks it once more; after 400 characters of
  text it stops reading, because that is an answer.

## Part 2: Claude (PR 2)

### 2.1 What changes from the plan told to the owner

The plan was "Claude gets Auto as one tool". It stays one tool, but **without the router**: Claude already picks well
among 75 skills, and a second, smaller model guessing again adds mistakes and time. So the new tool covers exactly
what Claude cannot reach today, and Claude names the job itself. The skills stay the direct tools they are, with the
same gates. Both together reach what Auto reaches, minus what is closed on purpose.

### 2.2 The tool: `codec_job`

`codec_job(action, request="", name="", job="")` in `codec_mcp.py`, registered only when switched on (2.5).

| action | What it does | The owner's OK |
|---|---|---|
| `crew` | runs one of the 12 crews (`name`) on `request`; "custom" agents are refused | Allow, each time |
| `image` | creates one picture from `request`, no reference photo | Allow, each time |
| `vibe` | builds `request` in a new Vibe project | Allow, each time |
| `project` | drafts a Project plan; drafting uses the local model and changes nothing | the plan itself: Approve or Reject, as today |
| `status` | state, last progress line and result of `job` | none |

A start answers at once with a job id and "waiting for the owner's Allow", so the call does not hang. Claude asks
again with `status`. Today's Allow holds the call for 120 seconds; both real requests (3 Dec) ended that way.

### 2.3 Where it runs

The tool only passes the request on, over 127.0.0.1 with the internal token (as the scheduler does for crews), to a
new `routes/claude_jobs.py` in the dashboard, where crews, images and Vibe already run:

- `POST /api/claude/jobs {action, request, name}`: checks it, stores the job, asks the owner through
  `codec_ask_user.ask` (strict: the Allow button or the word "allow", nothing else) in a background thread, 10 minutes.
  On Allow it calls the same functions as the pages. On Decline, no answer or an error nothing starts.
- `GET /api/claude/jobs/{id}`: only jobs created here. Claude cannot read the owner's own crews, images or projects.

Jobs live in memory. After a dashboard restart an open question is void and `status` says "unknown, start it again".

### 2.4 Rules

A web page or a mail that Claude reads could tell Claude to use this tool. The owner's Allow is the protection, so:

1. The card shows who asks ("Claude"), the job and the **whole** request. A request over 1,500 characters is refused,
   never cut. Control, zero-width and direction-changing characters are removed first.
2. At most 3 jobs waiting or running at a time and 20 starts a day.
3. Vibe runs from Claude never get commands: the request carries a tools list without `run_check`. This must be set
   explicitly, because a call from the connector's process looks like one from this Mac. A test pins it.
4. Local models only; never `confirm_cloud`. Crews search the web as they do from the page.
5. A Project from Claude has "Claude: " in front of its title and gets no permission of its own. The plan lists what
   it may touch, and that is what the owner approves.
6. **Results go to Claude, so they leave the Mac.** The card says so in one line. A crew that reads mail or the
   calendar returns what it wrote about them. A result is cut at 20,000 characters. For an image or a Vibe project
   Claude gets the name and a link, not the picture or the code.
7. Nothing closed opens: `terminal`, `python_exec`, process control, `create_skill`, `plugin_approve`, `file_ops`,
   `imessage_send`, `projects`, `web_sites` and the rest stay as they are. The lists in `codec_config.py` do not change.
8. No tool answers a question, approves a plan or changes a setting.

### 2.5 Switches, audit

- `config.json: claude_jobs.enabled`, **off by default**; `CLAUDE_JOBS_ENABLED=false` wins over it. Off: the tool is
  not registered and the routes answer 404. `tests/conftest.py` keeps it off.
- Audit event `claude_job`, one line per state (`asked`, `allowed`, `declined`, `expired`, `started`, `ended`), with
  the action, the job id and character counts. Never the request or the result.
- `AUTO_MODE_ENABLED=false` still turns the whole Auto page off.

## What the owner has to do

- Turn on phone notifications (Settings > Notifications). No phone is subscribed today, so an Allow request is seen
  only when a CODEC page is open. Without this step part 2 is of little use away from the Mac.
- After the merge: a restart of `codec-dashboard` (parts 1 and 2) and `codec-mcp-http` (part 2), both on his word,
  then a refresh of the connector's tool list in Claude.

## Tests

- Router: the two new tools appear only when available; both ask first; with a file no skill is offered and no file
  text reaches the router; an extra skill gets the right approval class; the 19 closed ones are never candidates.
- `tools/auto_route_eval.py`: 24 new made-up requests (images, code, files, the ten skills). Bar on the local model:
  90% right, and nothing that acts proposed where an answer or a read was wanted. The 60 old cases must not get worse
  (58 of 60 today).
- Page (Node): cards, attach and remove, reload with files, image and Vibe polling, no model text through `innerHTML`.
  Then a browser check at 360 and 412 px with the console read.
- `codec_job`: absent when off; every start asks; Decline, silence, an error and "don't allow" start nothing; the card
  holds the whole request; over 1,500 characters refused; hidden characters removed; caps; "custom" refused; no
  `run_check`; no cloud; `status` refuses foreign ids; audit lines without text.
- By hand, on made-up requests: one image, one crew and one Vibe page from Claude, allowed on the phone.

## Migration and rollback

No stored data changes; no new file under `~/.codec`. Part 2 off by its switch, part 1 by reverting its PR. The two
PRs do not depend on each other.

## Left out

Pictures sent back to Claude, reference photos from Claude, continuing or stopping a job from Claude, streaming
progress, "always allow", and changing the 120-second wait of the 16 existing Allow skills. Each can follow if missed.
