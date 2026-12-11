# Qwen4: thinking budgets, answer limits, loop check and sampling — design

Status: proposed, 11 Dec 2026. The owner approved writing it ("Yes go"); nothing is built.
Every number marked **set from benchmark** is a starting value to replace with the figures
in the benchmark report (REPORT.md, due 11 Dec). Related: docs/QWEN4-RESEARCH-THINK-DESIGN.md
(#651, Think mode's budget), the Vibe agent native tools PR (#653), and
docs/QWEN4-SYSTEM-PROMPT-DESIGN.md (the prompt that goes with these limits).

## What and why

The Studio's model server (PM2 `qwen3.6`, port 8083, mlx-vlm 0.8.4, pinned) now holds
`lmstudio-community/Qwen4-35B-A3B-MLX-4bit`. Qwen4 thinks before it answers when asked to,
and its thinking has no end of its own:

- "who are you, really?" with the owner's persona prompt thought for 15 minutes and 32,000
  tokens and never answered. With a budget of 200 it still answers.
- Decode speed is 37-43 tokens/s, so every 1,000 thinking tokens is about 25 s of waiting.
- The model card's sampling differs between thinking (temperature 1.0, top_p 0.95, top_k 20,
  presence penalty 0) and answering directly (temperature 0.7, top_p 0.8, presence penalty
  1.5). CODEC sends its own values per caller, between 0.1 and 0.7.

The owner's words: "I don't want to limit the number of tokens Qwen4 can use, but I know we
need to put a limit". So the limits below are generous where a person is not waiting
(Project agents, overnight jobs), smaller where one is (chat, voice), and every one is a
setting, not a constant.

## What the code does today (read from main @ 8fcfdbb and the installed mlx-vlm)

- `codec_llm._build_request` sends `chat_template_kwargs.enable_thinking: false` unless the
  caller passes `enable_thinking=True`. Qwen4's template turns that into "Reasoning effort
  is set to off". With the field missing the template uses `high`.
- Thinking is on today only in three places:
  1. Chat Think mode on a local Qwen4 (#651): `thinking_budget` from
     `config.json:think.thinking_budget`, default 1500, clamped 256-8000.
  2. `/api/chat` callers that do not send `thinking`: the route defaults it to `True` and
     sends **no budget**. The Chat page and the Vibe page send `thinking: false`; any other
     client (a script, curl) gets unbudgeted thinking, which is the shape of the runaway above.
  3. Crew agents with `Agent.thinking=True`. No crew sets it today.
- The server enforces a budget itself (`mlx_vlm.utils.ThinkingBudgetCriteria`): it counts
  tokens inside the thinking block and, past the budget, forces `\n</think>` so the model
  goes on to the answer. A request without `thinking_budget` takes the server default
  (`MLX_VLM_THINKING_BUDGET` env / `--thinking-budget`), which is unset on the Studio, so
  there is no limit at all.
- `max_tokens` caps everything the model generates, thinking included (the comment at
  `routes/chat.py` `_chat_cfg` says the same). A budget of 16,000 with `max_tokens` 4,000
  leaves no answer.
- `codec_llm.extract_content` falls back to the `reasoning` field when `content` is empty.
  With thinking on, a reply that ran out of `max_tokens` inside its thinking comes back as
  if the reasoning were the answer.
- The template also reads `reasoning_effort` (`xhigh`, `high`, `low`, `off`) from
  `chat_template_kwargs`. The server ignores a top-level `reasoning_effort`. Whether passing
  it inside `chat_template_kwargs` shortens the thinking is not measured: added to the
  benchmark list below, not used by this design.
- Non-stream calls (`codec_llm.call` / `acall`) wait for the whole reply under one
  `requests` timeout: 60 s in the Project planner and runner, 15-300 s elsewhere. At about
  40 tokens/s, 60 s is about 2,400 tokens; a 16,000-token budget needs about 7 minutes.
- The answer-side loop cut exists (`routes/chat.py` `_degenerate_tail` on the stream every
  40 deltas, `_cut_repetition` on stream:false, P-099). Nothing watches the reasoning.

## Changes

### 1. One place decides: `codec_thinking.py` (new, standard library only)

`codec_thinking.plan(use, model, cfg, on_cloud=False) -> Plan | None`

- Returns `None`, and the caller sends exactly what it sends today, when: the model is not a
  native-thinking model, the call goes to a cloud entry (an unknown field can make a cloud
  API answer 400), the model declares `no_think`, or the kill switch is on.
- Native-thinking model: `codec_models.native_thinking(model)`, true when the id contains
  `qwen4` (case-insensitive, the #651 rule, moved here from `routes/chat.py`) or the
  `extra_models` entry says `"native_thinking": true`.
- Otherwise `Plan(enable_thinking, thinking_budget, max_tokens, sampling, deadline_s,
  loop_check)` built from the use's row in `config.json:thinking.uses` (defaults below).
  `max_tokens` sent = budget + answer tokens. A budget of 0 means thinking off for that use
  (`enable_thinking: false`, no `thinking_budget`), answer tokens unchanged.
- Read at call time (`codec_config.load_config()` in the caller, the route's own `config`
  in `routes/chat.py`); no restart.

`codec_llm.call` / `acall` / `stream` / `astream` take one new optional `thinking: Plan`.
Given a Plan they apply its fields over the caller's `max_tokens`, `temperature`,
`enable_thinking` and sampling extras, add `thinking_budget` at the top level of the
payload, run the loop check (section 4) and the no-answer rule (section 5). Without one
(every caller until it is wired, every other model) the payload is byte for byte as today.

### 2. Budgets per use

| Use key | Who | Thinking budget | Answer tokens | Sampling |
|---|---|---|---|---|
| `chat_fast` | Deep Chat with Think off (the page sends `thinking: false`); owner, 11 Dec 2026: "plain chat stay fast" | 0 (off) | 28,000 | answer |
| `chat` | `/api/chat` callers that do not send `thinking` (bridges, scripts); Home Flash box | about 4,000 (set from benchmark) | 28,000 (today's `chat.max_tokens`) | thinking |
| `think` | Deep Chat with Think on | 16,000 (set from benchmark) | 28,000 | thinking |
| `vibe_chat` | Vibe chat | 4,000 (set from benchmark) | 28,000 | thinking |
| `voice` | voice call reply, wake word reply | small, about 300 (set from benchmark) | 2,000 call / 400 wake word, as today | thinking |
| `voice_flash` | voice call in Flash mode, voice Think-mode agent steps | 0 (off) | as today | answer |
| `crew` | crew agents, Deep Research steps | 8,000 (set from benchmark) | 4,000 (today) | thinking |
| `project` | Project planner and runner | 16,000 (set from benchmark) | 4,000 (today) | thinking |
| `overnight` | scheduled jobs (`codec_scheduler`) | 32,000 (set from benchmark) | 4,000 (today) | thinking |
| `vibe_agent` | Vibe coding agent steps | 0 until the eval below says otherwise | `max_reply_tokens` (3,000) | answer |
| `exact` | one-shot extraction, classification, rewrite, summaries | 0 (off) | as today | the caller's own |

Why these: a person waits on `chat`, `voice` and `vibe_chat`, so their budgets are the
time they will wait (4,000 tokens is up to about 100 s; 300 is up to about 8 s before the
first word, and the benchmark decides whether voice keeps it). `think` is the owner asking
for depth. `project` and `overnight` run with nobody waiting, which is where the owner's
"don't limit" fits: up to the ceiling. `exact` uses answer in a fixed format the caller
parses; thinking there only adds time. The Vibe agent passed the eval with thinking off
(12/12 with native tools); thinking on is a new eval run (`tools/vibe_agent_eval.py --bar
--baseline`), not a default.

### 3. Every call site that sends to the local model

Today = `max_tokens`, temperature, thinking as sent on main. "Use" = the row above.

| Path | Call site | Today | Use |
|---|---|---|---|
| Chat, stream | `routes/chat.py` `codec_llm.stream(_common)` | 28,000, 0.7, off from the page; on with no budget for API callers | `chat` (Think on: `think`) |
| Chat, stream:false | `routes/chat.py` `codec_llm.call(_common)` | same as the stream | `chat` / `think` |
| Home Flash box | `codec_dashboard.py` `/api/command` `codec_llm.call` | 300, 0.7, off | `chat` with answer 300 |
| Voice call | `codec_voice.py` `_stream_qwen` (`astream`) | 2,000 (Flash 400), 0.7, off | `voice` (Flash: `voice_flash`) |
| Voice call, long result summary | `codec_voice.py` `_stream_qwen(summary_msgs)` | 1,000, 0.7, off | `exact` |
| Voice call, Think mode | `codec_voice.py` `Agent(...)` (crew Agent) | 4,000, 0.7, off | `voice_flash` (a person is listening) |
| Wake word | `codec.py` `_dispatch_inner` `codec_llm.call` | 400, 0.7, off | `voice` |
| Terminal sessions | `codec_session.py` `qwen_call` / `qwen_stream` | 500, 0.5, off | `exact` |
| Deep Research, crews | `codec_agents.py` `Agent.run` `acall` | 4,000, 0.7, `self.thinking` (off) | `crew` |
| Deep Research query elevation | `codec_agents.py` `_elevate_query` `acall` | 800, 0.3, off | `exact` |
| Project planner | `codec_agent_plan.py` `_qwen_chat` | 4,000, 0.2, off, 60 s | `project` |
| Project runner | `codec_agent_runner.py` `_qwen_chat` (next action) | 2,000-4,000, 0.2, off, 60 s | `project` |
| Project runner health ping | `codec_agent_runner.py` `_qwen_chat("ping", max_tokens=1)` | 1 | `exact` |
| Scheduled jobs | `codec_scheduler.py` `codec_llm.call` | 4,000, 0.4, off, 300 s | `overnight` |
| Vibe chat | `codec_vibe_chat.py` `_llm_stream` / `_llm_call` | 28,000, 0.7, off | `vibe_chat` |
| Vibe agent step | `codec_vibe_agent.py` `_stream` | 3,000, 0.2, off | `vibe_agent` |
| Vibe agent compaction note | `codec_vibe_agent.py` summary call | 400, off | `exact` |
| Chat notes on left-out turns (P-038) | `codec_chat_summary.py` `_complete` | words x 2 + 64, 0.2, off | `exact` |
| Observer summaries | `codec_observer.py` | no model call (built from metadata) | none |
| Shift report | `skills/shift_report.py` | no model call | none |
| Chat classifier (Project suggestion) | `codec_chat_pipeline.py` `_qwen_chat_classify` | 300, 0.1, off, 15 s | `exact` |
| Context compaction | `codec_compaction.py` | 200, 0.1, off, 15 s | `exact` |
| Telegram / iMessage replies | `codec_bridges.py` `codec_llm.call` | 1,500, 0.7, off | `chat` with answer 1,500 |
| Morning briefing | `codec_briefing.py` | 400, 0.5, off | `exact` |
| Check-in | `codec_checkin.py` | 300, 0.2, off | `exact` |
| Text assist | `codec_textassist.py` | 4,000, 0.3, off | `exact` |
| Dictation clean-up | `codec_dictate.py` | 300, 0.3, off, 15 s | `exact` |
| Draft hotkey | `codec_watcher.py` | 500, 0.6, off | `exact` |
| Email triage | `codec_email_triage.py` | 2,000, 0.1, off | `exact` |
| Skill proposals | `codec_self_improve.py` | 4,000, 0.3, off | `exact` |
| Skills: translate, fact_extract, create_skill, skill_forge | `skills/*.py` `codec_llm.call` | 300-1,200, 0.1-0.3, off | `exact` |
| Model compare | `codec_compare.py` | 1,024, off | `exact` (a fair comparison sends the same to every model) |
| Cloud model check | `codec_cloud_models.py` | 8, 0 | not local; unchanged |
| Vision (image questions) | `codec_vision.py`, `codec_watcher.py`, bridges, `codec_dashboard.py` | own payloads, off | unchanged (out of scope) |
| Wake-word session scripts | `codec_core.py` `build_session_script` (generated code) | own payload | unchanged; generated scripts are a separate change |
| Skill description script | `scripts/regen_skill_descriptions.py` | dev tool | `exact` |

`exact` with thinking off is what every one of those sends today, so wiring them changes
nothing for them except the answer sampling where a row says so. The first PR wires only
`chat`, `think`, `vibe_chat` and the `/api/chat` default; the rest follow once the
benchmark has set the numbers.

### 4. Runaway-thinking loop check

Where: inside `codec_llm` on the reasoning deltas, for any request with a Plan whose
`loop_check` is on (all thinking uses). `call` / `acall` with thinking on stream the reply
internally (the `_StreamedReply` collector already exists for cloud routes) so the check
runs on non-stream callers too, and their wait becomes a total deadline (section 6) instead
of one socket timeout.

Signals, checked every 200 reasoning tokens on the last 2,400 characters / 2,000 words:
- **Repeat:** the `_degenerate_tail` rule (the last 64 characters occur 5 or more times in
  the last 2,400). The function moves from `routes/chat.py` to `codec_thinking` and the
  route imports it, so the answer-side cut is unchanged.
- **No progress:** after at least 3,000 reasoning tokens, the share of distinct 6-word
  sequences in the last 2,000 words falls under 0.35 (set from benchmark). This catches a
  model that rephrases the same doubt ("wait, let me reconsider") without exact repeats.

When either fires:
1. Close the stream (stop reading and close the HTTP response). Whether mlx-vlm stops
   generating when the client closes is on the benchmark list; the budget bounds it if not.
2. Second call, same messages, thinking off, answer sampling, `max_tokens` = the use's
   answer tokens, plus one final system note:
   `[NOTES SO FAR — your own reasoning, cut because it was going in circles]` + the
   reasoning up to the point the loop began, at most 6,000 characters, cut on a sentence +
   `[END NOTES]` + "Answer the user now from these notes. If they do not settle it, say what
   you are unsure of." An excerpt, not a model-written summary: it costs no extra call, and
   at ~770 tokens/s of prompt reading the second call starts within seconds. If the
   benchmark shows answers from the excerpt are worse, a summary call replaces it.
3. Chat shows it as one line at the end of the train of thought ("Thinking went in circles;
   answering from what it had.") inside the existing reasoning block, so the page needs no
   new frame type.
4. One audit line (section 9).

`_cut_repetition` and the stream's answer-side cut stay as they are.

### 5. No answer after thinking

With a Plan and thinking on, `extract_content`'s fallback to `reasoning` is skipped: an
empty `content` means no answer, never the reasoning. The same second call as section 4
runs (reason `no_answer`), once. If it is empty too, the caller's existing empty-reply
handling runs (the chat's empty-reply note, the runner's `LLMError`).

### 6. Time limits

A thinking request may take budget + answer tokens at the slowest measured speed. Deadline
= prompt tokens / 500 + (budget + answer tokens) / `thinking.decode_tps_floor` (30, set
from benchmark), never shorter than the caller's own timeout. Streams keep their per-read
timeout and get this deadline on top. The Project planner and runner's fixed 60 s
(`QWEN_TIMEOUT`) is replaced by this deadline only when a Plan is in force. The chat's
`chat.llm_timeout_s` (300) is a per-read timeout on a stream that keeps sending, so it is
unchanged; the benchmark checks a full `think` turn through the Cloudflare tunnel from the
phone.

The memory guard is not changed: a 44,000-token generation grows the KV cache, and the
benchmark records `footprint` of the server at the largest total so the guard's lines can
be checked against it.

### 7. Sampling per mode

Profiles in `config.json:thinking.sampling`, card values as defaults:
- `thinking`: temperature 1.0, top_p 0.95, top_k 20, presence_penalty 0.
- `answer`: temperature 0.7, top_p 0.8, top_k 20, presence_penalty 1.5 (the card's
  non-thinking top_k to be read again from the card when this is built).
- `exact`: the caller's own temperature; no top_p, top_k or presence_penalty sent (a
  presence penalty of 1.5 would push a JSON reply away from repeating its own keys).

One request has one sampling set, so a thinking request answers with the `thinking`
profile too, as the card intends. The chat's current `top_p 0.9, frequency_penalty 1.1`
are replaced by the profile on Qwen4 only. A model's own `extra_models[].sampling` is
applied last and still wins. mlx-vlm 0.8.4 reads `top_k` and `presence_penalty` (checked in
its request schema).

Planner and runner ask for JSON at 0.2 today; under `project` they think at 1.0. The
planner's retry on a parse failure stays; the benchmark counts parse failures at 1.0.

### 8. Server backstop and the #651 clamp

- `MLX_VLM_THINKING_BUDGET=32000` in the `qwen3.6` PM2 app's environment. mlx-vlm reads it
  per request as the default for any request that sends no budget, so a caller that turns
  thinking on and forgets the budget stops at the ceiling instead of never. Careful zone
  (§10, model server): set through the PM2 API script, never `pm2 restart --update-env`
  from a Claude shell; the restart is the owner's word.
- #651's clamp: `_THINK_BUDGET_MAX` 8,000 becomes the shared ceiling 32,000.
  `think.thinking_budget` is still read, as the fallback when `thinking.uses.think.budget`
  is not set, so a value the owner already saved keeps working.

### 9. Settings, clamps, kill switch, audit

```json
"thinking": {
  "enabled": true,
  "loop_check": true,
  "decode_tps_floor": 30,
  "uses": {
    "chat":      {"budget": 4000,  "answer_tokens": 28000},
    "think":     {"budget": 16000, "answer_tokens": 28000},
    "voice":     {"budget": 300},
    "project":   {"budget": 16000},
    "overnight": {"budget": 32000}
  },
  "sampling": {
    "thinking": {"temperature": 1.0, "top_p": 0.95, "top_k": 20, "presence_penalty": 0},
    "answer":   {"temperature": 0.7, "top_p": 0.8,  "top_k": 20, "presence_penalty": 1.5}
  }
}
```

Missing keys take the defaults in the table of section 2. Clamps, applied on every read:
budget 0 or 256-32,000; answer tokens 64-32,000; temperature 0-2; top_p 0.05-1; top_k
0-200; presence_penalty -2 to 2; `decode_tps_floor` 5-200; the no-progress ratio 0.1-0.9.
A value that is not a number takes the default (the #651 rule).

Kill switch: `config.json:thinking.enabled=false` or env `THINKING_PLAN_ENABLED=false`
makes `plan()` return `None` everywhere: every path sends what main sends today, Think mode
included (#651's own budget path, with the raised ceiling).

Audit (metadata only, never reasoning or answer text; source `codec-thinking`, level
warning, the caller's correlation id):
- `thinking_loop_cut`: `use`, `signal` (`repeat` or `stall`), `reasoning_tokens`, `budget`.
- `thinking_no_answer`: `use`, `reasoning_tokens`, `budget`, `max_tokens`, `recovered`
  (whether the second call answered).

Fields go in docs/codec-architecture.md's event table in the same PR (§9: audit schema
changes get their own commit).

## Benchmark list (what REPORT.md must give before the numbers are set)

1. Thinking tokens actually used per question type (chat, trick questions, code, planning)
   at budgets 1,000 / 4,000 / 16,000, and answer quality at each.
2. Decode speed during long thinking and `footprint` at the largest total (44,000).
3. Whether closing the client connection stops generation on mlx-vlm 0.8.4.
4. Effect of `chat_template_kwargs.reasoning_effort: "low"` on thinking length and quality.
5. Voice: time to first word at budget 300 vs 0.
6. Loop check: false cuts on 50 real reasoning traces (must be 0), and cuts on the
   runaway case.
7. Project planner and runner JSON parse failures at temperature 1.0 with thinking on.

## Tests

- `tests/test_thinking_plan.py`: `plan()` per use; clamps and bad values; budget 0 = off;
  `None` for Qwen3.6, a cloud entry, `no_think` and the kill switch; `think.thinking_budget`
  fallback and the 32,000 ceiling.
- `tests/test_thinking_payload.py`: through a fake `requests.post` (no server; conftest
  blocks 8083), every wired call site sends the payload of its row on Qwen4, and on Qwen3.6
  the same payload as main byte for byte (parametrized over the call sites).
- `tests/test_thinking_loop.py`: a looping reasoning stream is cut and the second call
  carries thinking off and the notes block; a paraphrase-stall stream is cut; a long
  varied reasoning stream (positive control) is not cut; empty content after thinking never
  returns the reasoning and triggers one second call.
- `tests/test_chat_native_think.py` updated for the new ceiling and the `chat` default; the
  `/api/chat` default-thinking case now carries a budget.
- Audit round trip for both new events (§9 rule).
- Live (by hand, not CI): the benchmark list; then `tools/vibe_agent_eval.py --bar` on
  Qwen4 to show the agent is unchanged (its use stays off).

## Rollback

Revert the PR(s). `config.json:thinking` is then ignored, and `think.thinking_budget` is
read as before (clamp back to 8,000). Remove `MLX_VLM_THINKING_BUDGET` from the PM2 env
(the owner's restart). No stored data changes. Faster than a revert:
`thinking.enabled=false`, read on the next request.

## Order of work

1. PR 1: `codec_thinking`, the `codec_llm` Plan parameter with loop check and no-answer
   rule, the `chat`, `think`, `vibe_chat` rows, the `/api/chat` default, the #651 ceiling.
2. Owner: `MLX_VLM_THINKING_BUDGET` in the PM2 env and the restart.
3. PR 2, after REPORT.md: the numbers, then `voice`, `crew`, `project`, `overnight` and the
   `exact` sampling rows.
