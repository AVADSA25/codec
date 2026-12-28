# Qwen4: Deep Research model and Think mode — design

Status: approved by the owner, 10 Dec 2026 ("this should be our default model now").
Items 2 and 3 of the "Proposed changes" in docs/QWEN4-SWITCH-DESIGN.md (kept outside the
repo for now). Item 1 (Vibe agent native tools) and item 4 (the switch) are separate.

## What and why

The Studio's model server is pinned: it answers 409 to a request naming any model other
than the one it loaded. Its model is now `lmstudio-community/Qwen4-35B-A3B-MLX-4bit`.

1. **Deep Research** sent `codec_models.RESEARCH_MODELS["35b"]` (the Qwen3.6 id) whatever
   the server held, so on Qwen4 every Deep Research call got 409.
2. **Think mode** appended `_REASON_SCAFFOLD` to the system prompt. On Qwen4, measured on
   the eight trick questions: scaffold about 6/8 (format mostly ignored), the model's own
   thinking (`enable_thinking: true`) 8/8. Without a budget it spent 2,500 tokens
   thinking and gave no answer, so a budget is required.

## Changes

### Deep Research (`codec_models`, `codec_agents`)
- `codec_models.RESEARCH_35B_MODELS`: the 35B builds Deep Research may run on, Qwen3.6
  (`mlx-community/Qwen3.6-35B-A3B-4bit`) and Qwen4 (the lmstudio id above).
- `codec_models.research_model(key, cfg)`: for `"35b"`, the model the local server holds
  (`local_server_model(cfg)`, i.e. `llm_model`, or `llm_local_restore` while chat is on a
  cloud model) when it is in that list, else `RESEARCH_MODELS["35b"]` as before. Other
  keys: `RESEARCH_MODELS[key]`, so `"27b"` is unchanged.
- `codec_agents.resolve_deep_research_model(requested, cfg=None)`: the 35B choice (no
  request, `"35b"`, an allowed 35B id, or anything not allowed) goes through
  `research_model("35b")`; `"27b"` and the 27B id are unchanged. `RESEARCH_MODELS`,
  `DEEP_RESEARCH_MODELS` and `DEEP_RESEARCH_DEFAULT` keep their values (the fallback).
- The Chat page's research picker (`codec_chat.html`, `researchModelSelect`) sent the
  Qwen3.6 hub id; it now sends the keys `35b` / `27b`. An older page that still sends the
  Qwen3.6 id gets the same answer through the resolver. Other Deep Research callers
  (`/api/deep_research` with no model, the scheduler, voice) send no model and get the
  35B choice.

### Think mode (`routes/chat.py`)
- When the page asks for Think mode (`reason_scaffold`), no persona model is active, chat
  is on the local server (not a cloud entry) and the chat model id contains `Qwen4`
  (case-insensitive) and does not declare `no_think`: no scaffold; the request carries
  `chat_template_kwargs.enable_thinking: true` and a top-level `thinking_budget` (the
  field mlx-vlm 0.8.4's server reads).
- Budget: `config.json:think.thinking_budget`, default 1500, clamped to 256-8000; a value
  that is not a number gives 1500.
- Stream path: `codec_llm.stream(inline_reasoning=True)` turns the server's `reasoning`
  deltas into synthetic `<think>` blocks; `SkillTagBuffer` already keeps them out of the
  answer. The route sends them to the page as tokens in the scaffold's shape,
  `<thinking>\n` reasoning `\n</thinking>\n### FINAL ANSWER:\n` answer, which the Chat
  page's `parseScaffold` already reads (train of thought + answer). No page change. The
  reasoning is not part of the visible text the claim check reads. An open block is
  closed when the stream ends, so a warning or the empty-reply note shows as the answer.
- Non-stream path: unchanged handling, as for any thinking model: `codec_llm.call`
  returns the content (`<think>` stripped), the reasoning is not returned.
- Every other model, and Qwen4 outside Think mode: byte for byte as before (the scaffold,
  `enable_thinking` from the request, no `thinking_budget`).

## Tests
- `tests/test_model_resolve.py`: `research_model` and `resolve_deep_research_model` on
  Qwen3.6, Qwen4, another model, the cloud case and `"27b"`.
- `tests/test_chat_native_think.py`: the payload sent (fake `requests.post`, no server),
  the SSE text the page receives, the scaffold kept byte for byte for another model, the
  non-stream path, the budget clamp, the cloud and `no_think` cases.

## Rollback
Revert the PR. No config or stored data changes; `think.thinking_budget` is only read.

## Update, 28 Dec 2026: what broke again, and the rule now

Deep Research had failed since the switch to Splash. Five separate faults:

1. **Model id.** `RESEARCH_35B_MODELS` was a list of ids, and every model switch needed a new entry. The list is gone:
   `research_model` names the model the local server holds when it is a hub id whose name says 27B or more. Both keys
   ("35b", "27b") follow it, and the page offers one choice, because the server holds one model.
2. **Tool calls.** Asked for `TOOL:` / `INPUT:` text, Qwen 4 does not stop after one call: it writes every call,
   then made-up results and a report from them. For a native-thinking model `Agent.run` now sends the tools as function
   schemas (`Agent._native_reply`), one call per reply, with earlier calls in the same format. This covers every crew
   and custom agent. Other models get the text format as before.
3. **Same tool name twice** (built-in `web_fetch` and the skill): Splash answers 400. The first of a name is sent.
4. **A failed step was hidden.** A failed researcher handed "LLM error: ..." to the writer, which invented a report,
   and the page said "Complete!". The crew now stops there and the page shows the error.
5. **No web search.** With no Serper credits and DuckDuckGo's "are you human" page (HTTP 202), search looked like
   "no results". `codec_search.outage` says why in one sentence, and Deep Research and Competitor Analysis stop before
   writing anything.
