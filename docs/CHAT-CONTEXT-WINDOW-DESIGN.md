# Chat context window per model, and automatic compacting with a handover

Status: built. Owner's word, 31 Dec 2026: "yes build it as written, and fix the vibe limit too". Where the code differs
from the first text, the section "As built" says so.

## What

1. **The owner chooses how much of a chat the model gets**, per model, in the chat page's model menu and in Settings.
2. **When a chat gets full, CODEC compacts it by itself:** the model writes a handover, the chat carries on from
   that handover, and every old message stays on the page and in the history.

## Why

`CHAT_PROMPT_TOKEN_BUDGET = 12000` (P-034, 3 Nov 2026) was set for the old engine, which read the whole chat again
on every message at about 850 tokens a second. Splash with Qwen4 keeps the part it has already read, so that reason
is gone. The number was never looked at again.

Measured on the Studio, 31 Dec 2026, Splash on port 8083, made-up fact near the start, asked for at the end:

| Chat length (tokens) | First read | Next message starts after | Fact found |
|---|---|---|---|
| 2,972 | 2.5 s | 0.1 s | yes |
| 11,921 | 9.1 s | 0.1 s | yes |
| 31,441 | 25.1 s | 0.1 s | yes |
| 62,997 | 52.2 s | 0.1 s | yes |
| 118,998 | 100.5 s | 0.2 s | yes |

Engine memory went to 31.4 GB at the largest size, from 29.2 GB before the test.

Through CODEC's own `/api/chat`, the same private 40,000-token chat: with 12,000 the model did not know the first
message (40 messages left out); with 80,000 it did, and the second message started after 3.4 s.

**Limits that stay real**

- The model file takes 1,048,576 tokens. The engine is started with `--max-context 128K`. Its own memory plan
  (`GET /status`) says about 670,000 tokens fit under the present `--max-memory 32G`, so 1M does not fit there.
- The first read costs time: about 1,200 tokens a second. 256K would be about 3.5 minutes and 1M about
  14 minutes (calculated from the table, not measured). It is paid when a long chat or a big file is new to the
  engine: after a restart, after a model switch, and probably after the 15-minute sleep (to be measured in the build).
- A cloud model charges for the whole chat on every message.

**Already done on the owner's Mac (setting only):** `chat_prompt_token_budget` = 80000. 80,000 estimated tokens plus
the 32,000 thinking ceiling stay under 131,072. Way back: remove the key.

## 1. Window per model

- New key `config.json:chat_context` = `{"<model id>": tokens}`. No entry means Auto. `_prompt_token_budget(config)`
  becomes `_prompt_token_budget(config, model)` and reads, in this order: the entry for the model in use, the old
  `chat_prompt_token_budget`, Auto.
- **The model's own limit** (new helper `codec_models.context_limit(model_id)`):
  - local: `max_model_len` from the engine's `GET /v1/models`, kept until the model changes;
  - cloud: a new `context_tokens` field on the `extra_models` entry. Muse Ember 1.1 is 1,048,576 according to
    Meta's documentation. For MiMo V2.6 Pro no figure was found, so its choices stop at 128K until one is filled in;
  - unknown: 12,000 as today.
- **Auto:** local = the limit minus 32,000 for thinking, minus 15 % because the count is an estimate (128K gives about
  80,000). Cloud = 32,000, because it is billed. The small Windows model keeps its own number.
- **Never over the limit:** a stored number above the model's limit is lowered when it is read, so switching to a
  smaller model cannot break a chat. The answer and thinking room is taken off first.
- **Choices shown:** Auto, 12K, 32K, 64K, 80K, 128K, 256K, 512K, 1M, only those the model in use can take. A local
  choice shows the first-read time; a cloud choice shows the price of one full message, from the entry's prices. The
  monthly cap keeps working.
- **Where:** the chat page's model menu, and Settings, in the block that holds the chat model. Written through `PUT /api/config`
  with a rule (whole number, 2,000 to 1,048,576).
- **Meter:** a small ring in the composer, "48K of 80K", from the server's own token count when it sends one, else
  the estimate. On a phone only the ring shows, a tap gives the numbers.

## 2. Automatic compacting

**When.** After a reply, when the chat sent is at 80 % of the window or more. Settings: on or off, and 60 to 90 %. Also by
hand: "Compact now" in the plus menu, and `/compact`. It waits during a voice call, as the notes do now.

**How.** The same messages go to the same model once more with "write the handover" at the end. The engine still holds the
chat, so this starts at once. Tried on the Studio with a made-up 26,701-token chat: written in 10 s, 206 tokens, and
a fresh chat that had only the handover answered 8 questions of 8, a changed date included. The
instructions of that trial are the starting text: what the user wants, decisions, facts exactly as written, rules the
user gave, still open, next step. At most 1,000 words. Thinking off.

**What is sent afterwards.** System prompt, the handover, the last three turns word for word, then the new messages. A
second compact writes a new handover from the old one plus what came after it.

**Restart inside the same chat, not a second chat.** The page shows a line "Compacted at 14:32" with the handover under it
(open, copy, edit). Everything above stays readable and searchable. "Start a new chat from this handover" is one
button next to it. A second chat made automatically would split one conversation in two in the history, on the phone too.

**Where the handover is stored.** One row in `qchat_messages` with `role` = `user` and `source` = `handover` (the column
exists, voice turns use it), in the chat's own database (`~/.codec/qchat.db`). A new role would be refused by the model's
template if older code ever sent it. Deleting the chat deletes it, export includes it. No new table or column. `_current_messages` returns
it; `chatHist` on the page sends only from the newest handover on. A temporary (private) chat keeps it in the page's memory only.

**It is data, not orders.** The handover goes in as a user message with a heading like the P-038 notes, and what came
from files or web pages in the chat is described there as content, never as a rule. Nothing from it goes to memory facts.

**If it fails** (model busy, empty answer, cut off, longer than a quarter of the window): nothing changes, the chat goes on
with today's fit and notes, and the next reply tries again, at most three times per chat and window. The chat is never
blocked and nothing is deleted. An answer that lands while a new message is being answered is applied after that one.

**The P-034 fit and the P-038 notes stay** as the safety net for one very big file or a failed handover.

## What changes in the code

| File | Change |
|---|---|
| `routes/chat.py` | window per model, 80 % check in `_post_reply_checks`, `handover` frame, `POST /api/chat/compact` |
| `codec_chat_compact.py` (new) | instructions, the one call, checks on the result |
| `codec_models.py` | `context_limit(model_id)` |
| `routes/config.py` | rules for `chat_context` and `chat_compact` |
| `routes/qchat.py` | save, return and export the `source` = `handover` row |
| `codec_chat.html`, `codec_dashboard.html` | menu, ring, compact line, Settings |
| `AGENTS.md`, `docs/codec-architecture.md` | the prompt budget paragraph, one audit event `chat_compacted` (counts only) |

Every other reader of `qchat_messages` (`routes/chat.py` earlier conversations, `skills/memory_search.py`, voice context
rows, versions) skips rows with that source. Regenerate or edit above a handover drops it with the rest of the tail.

## Not in this change

- **Engine above 128K:** `scripts/start_model_server.sh` is a protected zone and needs a model restart. Proposal for
  later: 256K, measured first.
- **Voice call** keeps its last 20 turns.

## The Vibe agent

The coding agent had the same kind of old limit: `vibe_agent.max_context_tokens`, 10,000. Raising the number alone
would have changed little, because every result older than the newest six was shortened whatever the limit was. That
also changed the middle of the prompt at every step, so the engine read thousands of tokens again each time.

- **Default for a run on this Mac:** 50,000, when the local engine states how much it takes (the sign the chat's Auto
  goes by, too). Another engine (mlx-vlm) and every cloud run keep 10,000: a cloud run pays for the whole prompt at
  every step. The owner's own number always wins, up to 80,000 in Settings > Vibe, and it is lowered to what the engine
  can take. A project's `agent` block can still only lower it.
- **From 20,000 up, every result stays in full until the limit is reached.** Then the oldest are shortened in one go,
  down to 60 % of the limit, and stay shortened. So the prompt only grows at its end between two such moments, and the
  engine reads only what is new. Below 20,000 nothing changed.
- `local_context`, `run_settings(pid, llm)` and `_messages` in `codec_vibe_agent.py`.

Measured on the Studio with Qwen4 on Splash (31 Dec 2026), a made-up project: read 14 notes one by one, then write a
table with 42 facts from them. Both limits: right at the first try, 17 steps. Old limit 134 s, new limit 47 s. The engine
read about 97,000 tokens again in the old run and about 30,000 in the new one. The 12 standard tasks
(`tools/vibe_agent_eval.py --bar`) with the new limit: 12 of 12 at the first try.

## As built

- "Auto" can be chosen by name: `chat_context: {"<model id>": "auto"}` wins over an old `chat_prompt_token_budget`.
- The switch and the percentage are `chat_compact.enabled` and `chat_compact.at_percent`.
- The estimate counts digits and Chinese, Japanese and Korean signs one by one: they cost about one token each, and
  four characters per token was far too low for them.
- The page part is its own file, `static/chat-compact.js`. The stream sends `{"context": {used, window, due}}` after each
  reply, and the page then asks for the handover with `POST /api/chat/compact`. Several devices or an older page
  therefore never compact a chat behind the owner's back.
- "Start a new chat from this handover" saves the handover together with the first message of the new chat, so an
  unused click leaves no empty chat behind.
- The ring shows after the first reply, also when an old chat is opened: the number comes from the server with a reply.
- The handover is asked in the chat's own thinking mode, with a thinking budget of 0. Qwen4's template writes the mode in
  the first line of the prompt, so another mode made the engine read the whole chat again (20,290 tokens: 14.5 s before
  the first word; now 0.3 s). Splash only; any other engine and the cloud get thinking off as before.
- Only the newest handover can be edited (`PUT /api/qchat/session/{id}/handover`): the older ones are no longer sent.

## Tests

Window: entry, old key, Auto, unknown model, smaller model after a switch, cloud price. Compact: threshold, off switch,
voice call, private chat writes nothing, failed or empty answer changes nothing, second compact, a message
sent meanwhile, reload on a second device, regenerate and edit above the line, export, delete. Page tests in Node at
360 px and on a computer, console clean. Existing `test_chat_prompt_budget.py` and `test_chat_summary.py` stay green.
Live on 31 Dec 2026, through `/api/chat` with a window of 24,000 and made-up facts: two compactions in one chat, 17 s and
13 s, and 8 of 8 questions right afterwards. Not measured: the first read after the model has slept.

## Way back

`config.json:chat_compact.enabled` = false stops compacting at once. Without `chat_context` the old key rules. Older code
shows the handover as a normal message of the owner and sends it with the chat: nothing breaks and nothing is lost.
