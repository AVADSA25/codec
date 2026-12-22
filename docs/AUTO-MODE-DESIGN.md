# Auto mode: one chat box, CODEC picks the tool

Images, Vibe, files, photos and ten more skills: docs/AUTO-EVERYTHING-DESIGN.md (22 Dec 2026).

Owner request, 19 Dec 2026: the phone web app (installed from Chrome, no App Store, no Telegram) gets two
modes. **Menu** is the current UI (Today, Chat, Voice, Vibe, Tasks: skills, crews, Projects). **Auto** is
one chat box: the owner just talks to CODEC, and a router picks a skill, a crew, a Project or a plain answer,
from a shortlist of tools, with an approval card in the conversation before anything with a side effect runs.

## What exists already

- **Installable app** (P2.14): `/manifest.json` (standalone, 192/512/maskable icons, shortcuts), `/sw.js`
  (static shell, "Mac not reachable" page), Install in quick settings. The pages link the manifest with
  `crossorigin="use-credentials"`, so Chrome fetches it with the Cloudflare Access cookie.
- **Reached from outside**: `codec.avadigital.ai` -> Cloudflare Access login -> tunnel (the Mac dials out,
  no open port) -> dashboard on 127.0.0.1 -> CODEC login (PIN, HttpOnly session cookie, CSRF cookie, host
  allowlist). Code execution and Touch ID stay Mac-only. Auto mode changes none of this.
- **Routing parts**: the chat allowlist and '@' picker (`routes.palette.pickable_skills`), trigger matching
  (`codec_dispatch.check_skill(commands_only=True)`), the strict consent gate for destructive skills
  (`codec_consent.chat_consent_ok` -> `codec_ask_user.ask`), crews (`/api/agents/run`, `/api/agents/status`),
  Projects (`POST /api/agents`, plan approval), native tool calls (`codec_llm.stream(tools=...)`, 12/12 on
  Qwen 4), the shell's question card (`CodecShell.questionCard`) and Inbox poller.

## What is new

### 1. The router: `codec_auto_router.py`

`route(text, history, web) -> Decision` with `kind` (`answer` | `skill` | `crew` | `project`), `name`,
`label`, `task`, `approval` (`none` | `confirm` | `strict`), `shortlist`, `source` (`trigger` | `model` |
`fallback`).

1. **Candidates**: the skills the '@' picker lists (`pickable_skills()`: the chat allowlist, switched-off
   skills already removed), minus `web_search` and `chrome_search` when the Web switch is off (R-01, S-07),
   minus `create_skill`; the crews in `CREW_REGISTRY`; "start a Project".
2. **Trigger first**: a whole-command trigger match (`check_skill(text, commands_only=True)`, the rule the
   chat and wake word use, S-08) on exactly one candidate that only reads is the decision; no model call.
   A trigger on a skill that acts, or on several skills, puts those skills first on the model's list instead
   (the first live run had two wrong picks from the shortcut: "find the file called invoice-..." matched
   `delegate`'s trigger "invoice").
3. **Shortlist**: otherwise each candidate skill is scored on the words of the request against its whole
   trigger phrases (x3), its name (x2), the words of its triggers and its description (x1); the best 8 with
   a score above 0 go to the model.
4. **One model call**: the local model only (`codec_cloud_models.local_only`: a chat switched to the cloud
   does not move the router), native tools: one per shortlisted skill (`{task}`), `run_crew` (`{crew, topic}`,
   crew names as an enum), `start_project` (`{title, description}`). Thinking off (new `codec_thinking` use
   `auto_route`: budget 0, 400 answer tokens). The system prompt says: call one tool when the request needs
   one, otherwise answer with the single word ANSWER. The last 6 turns go along, each cut to 1,000
   characters; the request is cut to 2,000.
5. **Checks**: a tool name outside the shortlist, a crew outside the registry, bad arguments or no tool call
   -> `answer`. Model down, timeout (45 s) or any error -> `answer` with `source: fallback`.
6. **Approval** (decided on the server, never by the model):
   - `none`: skills that only read or compute (calculator, weather, time, translate, memory search, health
     and backup status, Chrome read/extract, and the like; a fixed list in the module). `web_search` is
     `none` because the Web switch is the owner's consent.
   - `strict`: skills `codec_consent` treats as destructive or as needing local consent (terminal, file
     writes, process and PM2 control, Chrome fill/click, ...). The existing gate asks; the page shows that
     question in the conversation.
   - `confirm`: everything else (any skill not on the read-only list, including skills added later), every
     crew and every Project.

### 2. The API: `POST /api/auto/route` (`routes/auto.py`)

Body `{text, history, web}`; answers the Decision as JSON. It runs nothing. One audit line `auto_routed`
per call: kind, name, approval, source, shortlist size, milliseconds. Never the request text or the task.
Kill switch: `AUTO_MODE_ENABLED=false` or `config.json:auto_mode.enabled=false` -> 404 for the route and the
page, and the shell hides the mode switch.

### 3. Running a decision: existing endpoints only, from the page

| kind | approval card | then |
|---|---|---|
| answer | none | `POST /api/chat` `{messages, stream: true, tools: false, web}`: CODEC's normal answer (persona, memory), with no skill hijack, since the router already decided no tool |
| skill | `confirm`: "Run *notes*: save a note: call Khun X at 3pm?" Run / Cancel | `POST /api/chat` `{skill: name, stream: false}`: the '@' pick path (allowlist, hooks, audit, time limit, strict consent gate) |
| skill | `strict`: no card of its own | same call; the gate's question appears inline (questions asked after the run started, from the shell's Inbox poller, drawn with `CodecShell.questionCard`) |
| crew | "Run crew *deep_research* on *X*?" Run / Cancel | `POST /api/agents/run`, then `GET /api/agents/status/{job}` every 3 s, progress lines and the result inline |
| project | "Start a Project: *title*?" Start / Cancel | `POST /api/agents`, then `GET /api/agents/{id}` until the plan is ready; goals, checkpoints and permissions inline with Approve / Reject (`/approve`, `/reject`), then a link to Tasks |

Why two steps: the model only proposes. Nothing with a side effect runs until the owner's own click sends
the second request, so a wrong pick costs a Cancel, never a wrong action.

Under every reply one line names what answered: "Answered by CODEC", "via weather", "via crew
deep_research", "Project drafted".

### 4. The page: `/auto` (`codec_auto.html`, `static/auto.js`)

- Phone first (360 to 412 px): conversation, one composer (text, mic dictation through the shell, Web
  switch), send. No tab bar in Auto mode; the top bar has a **Menu** button.
- The conversation lives in the page's sessionStorage (a reload keeps it; nothing new is stored on the Mac
  beyond what `/api/chat` and the skills already store).
- Weak hotel Wi-Fi: the route call is tried again once after 2 s; on failure the text stays in the box with
  "Not sent. Try again".
- All model and skill text goes in with `textContent` or the shell's Markdown renderer, never raw HTML.

### 5. The two modes

- `localStorage` key `codec-mode` (`menu` default, `auto`), per device.
- Quick settings gets a **Mode** row (Menu | Auto) on every page; picking Auto opens `/auto`, picking Menu
  opens `/`.
- The installed app starts at `/` as today; when the mode is Auto and the app was just launched (standalone,
  Today page, no hash, no referrer) the shell goes on to `/auto`.
- Sidebar, drawer and Cmd+K list **Auto** as a page. Manifest shortcut **Auto** -> `/auto`.

## Not in this change

- No change to Cloudflare Access, the tunnel, ports, PIN, TOTP or the PWA install path.
- No cloud model for the router. No change to `/api/chat`, the consent gate, crews or Project mode.
- No push for crew results (agents only, as today).

## Tests

- Router: trigger first, shortlist scoring, tool-call parsing, unknown names, model error fallback,
  approval classes (a new skill defaults to `confirm`), Web switch off removes the search skills, history
  and request caps, local model only (a fake `codec_llm.stream`, no live port).
- Route: 404 when switched off, decision JSON, one `auto_routed` audit line with no text in it.
- Page and shell: the nav entry, the Mode row, the manifest shortcut, `/auto` served with the general CSP,
  the page script never assigns model text to `innerHTML`, the static stamp is current.
- `tools/auto_route_eval.py` with 60 made-up requests (`tests/fixtures/auto_route_cases.json`), run by hand
  on the local model. Bar: 90% right kind and tool, and no proposal of a skill that acts, a crew or a Project
  where an answer or a read-only skill was wanted. On Qwen 4 35B-A3B (19 Dec 2026): first run 53/60 with 2
  such picks; after the trigger rule above and trigger words in the score, 58/60 with none, median 1.1 s.

## Rollback

`AUTO_MODE_ENABLED=false` (or the config switch) turns it off without a deploy. Reverting the PR removes
the page, the route and the shell row; Menu mode is the current UI and is not changed by this work.
