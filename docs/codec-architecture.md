# CODEC architecture reference

Structure, schemas and event tables, split out of CLAUDE.md so that file holds only
what changes how an agent behaves. Read this when a task needs it — it is not loaded
by default.

## 2. Repo map

```
codec.py                     Main process: keyboard listener, wake word, dispatch, safety
codec_core.py                Shared core: skill loader, DB init, build_session_script, TTS helper
codec_dashboard.py           HTTP server (3,439 lines): /api/chat, /api/agents, notifications
codec_dashboard.html         PWA frontend
codec_voice.py               WebSocket voice loop, _CREW_TRIGGERS, voice-to-crew dispatch
codec_dictate.py             CODEC Dictate: F5 live-typing + draft refinement (one of the 9 products)
codec_agents.py              Agent + Crew runtime (1,468 lines, see §3)
codec_skill_registry.py      Skill discovery + lazy loading via AST parse
codec_dispatch.py            Skill trigger matching for voice/wake-word path
codec_memory.py              SQLite + FTS5 + public API
codec_memory_upgrade.py      Facts table, CCF compression, tiered retrieval
codec_compaction.py          Context compaction — summarize old turns when window fills
codec_daybreak.py            Daybreak: morning kickoff briefing + working-threads live memory (threads = temporal facts; docs/DAYBREAK-DESIGN.md)
codec_audit.py               Structured audit log (see §6)
codec_audit_analyzer.py      Audit summary skill (audit_report)
codec_hooks.py               Plugin lifecycle hooks (Phase 1 Step 2 — see §3)
codec_scheduler.py           Cron-style scheduler + notification bridge (see §6) — runs as background service inside codec-dashboard, NOT as its own PM2 process
codec_heartbeat.py           Background service health checks + alerts
codec_autopilot.py           Ambient triggers (sunset, time-of-day, etc.) — own PM2 process
codec_self_improve.py        Nightly skill-proposal drafter
codec_marketplace.py         Skill install/search/publish
codec_mcp.py                 MCP tool registration (stdio transport)
codec_mcp_http.py            MCP HTTP transport with OAuth 2.1
codec_oauth_provider.py      Token persistence (30d access / 90d refresh)
codec_slash_commands.py      Chat meta-controls (/help, /skills, /version, /cost, etc.)
codec_identity.py            System prompts (operating principles + chat persona + voice rules)
codec_session.py             Session lifecycle
codec_sandbox.py             Sandboxed file/shell wrappers
codec_config.py              Config + dangerous-pattern detection + _HTTP_BLOCKED
codec_ava_client.py          AVA cloud proxy client (Gemini/Claude/GPT routing for paid users)
codec_imessage.py            iMessage outbound bridge (thin adapter over codec_bridges)
codec_telegram.py            Telegram outbound bridge (thin adapter over codec_bridges)
codec_bridges.py             Shared outbound-bridge core (A-19): load_dispatch/try_skill, call_llm(channel,…), save_to_memory(channel,…). The "add a channel" surface; process_message stays per-bridge
whisper_server.py            Local STT server
routes/agents.py             /api/agents/* endpoints (custom agents, crew launcher)
routes/_shared.py            notifications.json read/write helpers

skills/                      71 built-in skill modules
~/.codec/                    User config + state (see §7)
docs/                        API.md, MCP_HTTP_SETUP.md, CONTEXT_REPORT.md, design docs
```

Other engine modules (`codec_overlays`, `codec_metrics`, `codec_logging`, `codec_gdocs`, `codec_google_auth`, `codec_cdp`, `codec_llm_proxy`, `codec_retry`, `codec_alerts`, `codec_search`, `codec_textassist`, `codec_watcher`, `codec_watchdog`, `codec_jsonstore` — the canonical cross-process JSON persistence: `atomic_write_json` + `file_lock` (flock), used by the multi-daemon `~/.codec/*.json` writers per PR-4C; `codec_lifecycle` — the canonical graceful-shutdown helper: `install_handlers(cleanup_fn, name)` registers SIGTERM/SIGINT/atexit so PM2 restarts don't force-kill daemons mid-work, used by `codec_autopilot`/`codec_observer`/`codec_agent_runner`/`codec_imessage`/`codec_telegram` per PR-4A-2/H-1) are internal helpers — read them when you need them, but they're not part of the navigation surface for an agent making structural changes. (Keyboard handling — wake word, F13 toggle, F18 voice, double-tap — lives **inline in `codec.py`** in the `codec` PM2 process; the old standalone `codec_keyboard.py` was deleted as a dead duplicate per A-8.)

**Canonical LLM + vision helpers (PR-3E, A-11/A-12).** `codec_vision.py` is the SINGLE source for screen-vision (`describe_sync` / `describe_async`, Gemini-flash → local-Qwen-VL fallback, config read live from `codec_config`) — used by `codec.py`, `codec_voice`, `codec_session`. `codec_llm.py` is the canonical chat/completions caller (`call()` + `strip_think`/`extract_content` — headers, Bearer auth, `enable_thinking`, `<think>` strip, `choices/reasoning` parse, retry+backoff, never-raises). NOTE: `codec_llm_proxy.py` is a priority *queue* (semaphore), NOT an HTTP caller — don't confuse the two. A-12 is migrating the ~45 inline `chat/completions` sites onto `codec_llm` in phased tranches. Done: `codec_llm.call()` (non-stream; + `raise_on_error=True` raising `codec_llm.LLMError` for fail-loud callers) + `stream()` (sync SSE generator, yields raw deltas + an optional `KEEPALIVE` sentinel via `keepalive=True`, never-raises) + async `acall()` (mirrors `call()`, injected httpx client) + `astream()` (mirrors `stream()` + keepalive, but **propagates** exceptions so callers like voice can speak failures); migrated sites = codec.py voice-reply, `codec_session.qwen_call` + `qwen_stream`, `codec_compaction`, `codec_dictate`, `codec_textassist`, the regen script, `codec_agent_plan`/`codec_agent_runner` `_qwen_chat` (adapter maps `LLMError` → their public `QwenUnavailableError`), the `codec_telegram`/`codec_imessage` `call_llm` text sites (default never-raise → `None`-contract preserved; their vision sites are A-11/codec_vision, not migrated here), **the whole dashboard** (the 3 non-stream sites + the chat-handler stream via `codec_llm.stream(keepalive=True)` → `codec_chat_stream.SkillTagBuffer` + non-stream fallback via `call(raise_on_error=True)`), and the **async/queue-coupled** sites `codec_voice._stream_qwen` (`astream`, queue CRITICAL) + `codec_agents.Agent.run` & research-refiner (`acall`, queue MEDIUM). The queue (`codec_llm_proxy`) always stays at the call site — `codec_llm` never owns the semaphore. **A-12 is complete** — also migrated: `codec_self_improve._draft_skill`, `codec_watcher.handle_draft`, and the `translate`/`fact_extract`/`create_skill`/`skill_forge` skills. Every `chat/completions` *text* call site in the repo now routes through `codec_llm`; the only inline LLM POSTs left are vision (handled by `codec_vision` / pending A-11 cleanup, e.g. dashboard + bridge + `skills/screenshot_text` vision sites).

### Core types
- `Tool` (`codec_agents.py:93-110`): `name`, `description`, `fn: Callable[[str], str]` — string in, string out, blocking
- `Agent` (`codec_agents.py:317-358`): `name`, `role` (system-prompt persona), `tools`, `max_tool_calls=5`, `thinking`, `verbose`. The agent loop is ReAct-lite at `codec_agents.py:325-495`, using a text protocol: `TOOL: <name>\nINPUT: <text>` to call a tool, `FINAL: <answer>` to terminate. (PR-3D-a / A-7: the loop body delegates to extracted helpers — `Agent._parse_action` (pure protocol parse), `Agent._validate_tool_call` (pure tool-name/input guards), `Agent._execute_tool_with_hooks` (the `copy_context`+`run_with_hooks`+veto executor). Stuck detection runs inline after the `tool_result` audit.)
- `Crew` (`codec_agents.py:512-573`): `agents`, `tasks`, `mode` (`sequential` | `parallel`), `max_steps=8`, `allowed_tools` (hard tool allowlist enforced at construction)

### Single source of truth: CREW_REGISTRY
**`codec_agents.py:1361-1374`** is canonical for built-in crews. Any new built-in crew gets registered there. Currently 12 crews: `deep_research`, `daily_briefing`, `trip_planner`, `competitor_analysis`, `email_handler`, `social_media`, `code_review`, `data_analysis`, `content_writer`, `meeting_summarizer`, `invoice_generator`, `project_manager`.

Public entry point: `run_crew(crew_name, callback=None, **kwargs)` at `codec_agents.py:1380-1395`.

### Schema
See `codec_memory.py:30-105` for live schema. Tables: `sessions`, `voice_chats`, `conversations`, `corrections`, `agent_goals`, `facts`, plus FTS5 virtual table `conversations_fts` kept in sync via triggers.

### Public API
```python
save(session_id, role, content, user_id="default") -> int
search(query, limit=10, user_id=None) -> list[dict]
search_recent(days=7, limit=50, user_id=None) -> list[dict]
get_context(query, n=5, user_id=None) -> str
get_sessions(limit=20, user_id=None) -> list[dict]
cleanup(retention_days=90) -> dict
rebuild_fts() -> int
close() -> None
```

### Injection points
| File:line | What gets injected |
|---|---|
| `codec._build_voice_system_prompt(task)` | Voice-mode prompt suffix (boot ctx + facts + memory) — extracted from `_dispatch_inner` in PR-3D-b/A-5 |
| `codec_dashboard.py:1827-1862` | Chat handler before LLM call |
| `codec_dashboard.py:1851-1886` | Same handler, separate channel |
| `codec_voice.py:288-320` | VAD speech-start preload |

`[MEMORY]` and `[RECENT MEMORY]` markers are explicitly stripped from agent output by `codec_identity.py`. Agents must not echo raw markers.

### Audit log (`codec_audit.audit()`)
File: `~/.codec/audit.log`, newline-delimited JSON, daily rotation, 30-day retention. Append is thread-safe via `threading.Lock` AND cross-process-safe via `fcntl.flock(LOCK_EX)` on the `audit.log.lock` sidecar (PR-4E/H-3) — the whole rotate-or-write critical section is serialized across all 11 PM2 daemons, so concurrent writes/rotation can't corrupt, split, or interleave entries.

**Schema status: UNIFIED (schema:1) — Phase 1 Step 1 implemented on the `phase1-step1-audit-unification` branch (HEAD 05f9b80).** The unified envelope is:

```jsonc
{
  "ts":          "2026-04-30T08:14:23.451+00:00",  // ISO8601 UTC, ms
  "schema":      1,                                  // schema version
  "event":       "tool_call|tool_result|crew_start|crew_complete|...",
  "source":      "codec-mcp-http|codec-heartbeat|codec-scheduler|...",
  "outcome":     "ok|error|timeout|validation|denied|warning",
  "tool":        "weather",
  "task_len":    42,
  "context_len": 128,
  "duration_ms": 120.5,
  "transport":   "stdio|http|local|voice|chat|crew|scheduler|heartbeat|dispatch|session",
  "agent":       "Writer | null",
  "level":       "debug|info|warning|error",
  "message":     "free-text, ≤ 500 chars",
  "error_type":  "TimeoutError | null",
  "error":       "short string ≤ 500 chars",
  "client_id":   "claude-ai | null",
  "extra":       { "correlation_id": "a3f7b2c8e409", "...": "..." }
}
```

`event=` is a **REQUIRED** kwarg on `audit()` — calling without it raises `TypeError` (per design Q4). `correlation_id` is **REQUIRED** for any operation that emits ≥2 audit lines (paired tool_call/tool_result, crew lifecycle, voice session, schedule run, OAuth chain — see design §1.4 for the full list). It rides under `extra.correlation_id` as a 12-char lowercase-hex string from `secrets.token_hex(6)`.

Pre-Phase-1 entries stay readable: `codec_audit_analyzer.py` already used `.get()` for every field, so legacy records (no `schema`, no `event`, naïve `ts`) bucket cleanly alongside unified ones. Migration plan: leave-as-is, age-out via the 30-day rotation. See `docs/PHASE1-STEP1-DESIGN.md` for the full contract.

### Phase 1 Step 3 audit events (askuser + stuck + step budget)
Six new event names exported from `codec_audit.py` as module constants. All `outcome="warning"`, `level="warning"` (operational signals, not failures); all inherit `correlation_id` from the wrapping operation per §1.4.

| Event | Source | extra fields |
|---|---|---|
| `ask_user_question_emit` | `codec-ask-user` | `pending_question_id`, `question_preview`, `options`, `timeout_seconds`, `agent`, `crew_id`, `asked_from`, `consent_strict`, `destructive_verb` |
| `ask_user_question_answer` | `codec-ask-user` | `pending_question_id`, `answered_via` (pwa\|voice\|dialog), `answer_len`, `elapsed_seconds` |
| `ask_user_question_timeout` | `codec-ask-user` | `pending_question_id`, `elapsed_seconds`, `timeout_seconds`, `reason` (`deadline`\|`ambiguous_consent`), `consent_rejection_count` (only on `ambiguous_consent`) |
| `stuck_warning` | `codec-agents` | `tool` (top-level), `repeat_count`, `agent` (in message line) |
| `stuck_escalated` | `codec-agents` | `tool` (top-level), `repeat_count`, `agent`, `action` (`ask_user`\|`abort`\|`warn_only`) |
| `step_budget_exhausted` | `codec-dashboard` | `budget_type` (`chat_turn`), `limit`, `actual`, `kind`, `correlation_id` |

The constants are also exposed as frozensets for analyzer / introspection: `ASKUSER_EVENTS`, `STUCK_EVENTS`, `STEP3_EVENTS`. `audit_report.py` ingests them as additive event types — no schema bump.

### Phase 2 Step 5 audit events (continuous observation)
Four new event names exported from `codec_audit.py` for the Continuous Observation Loop. All inherit `correlation_id` per §1.4 (the inject event reuses the wrapping chat/voice op's cid; the tick events generate per-poll cids).

| Event | Source | level | extra fields |
|---|---|---|---|
| `observation_tick` | `codec-observer` | info | METADATA-ONLY: `active_app`, `active_title_len`, `ocr_chars`, `ocr_skipped`, `clipboard_changed`, `clipboard_kind`, `recent_files_count`, `idle_seconds`, `cadence_used_s`, `buffer_depth`, `poll_duration_ms`, `collector_ms` (2026-07: per-collector durations `{idle, window, clipboard, ocr, files}` — attributes slow polls to a specific collector; durations only, still metadata) |
| `observation_tick_slow` | `codec-observer` | warning | Same as `observation_tick` — emitted instead when `poll_duration_ms > poll_slow_threshold_ms` (default 150ms). Q5.5 flag for visibility, no behavior change. |
| `observation_summary_injected` | `codec-observer` | info | `tokens_used`, `injection_reason` (`always_local`\|`possessive_match`\|`continuation_match`\|`skill_flag`), `buffer_entries_summarized`. `transport` is top-level (reserved). |
| `observer_buffer_inspected` | `codec-dashboard` | info | `client_ip`, `buffer_entries_returned`. Q5.6 PWA `?debug=1` audit. |

`PHASE2_STEP5_EVENTS` frozenset exposed for analyzer breakdown. `observation_tick` is METADATA-ONLY by design — no titles, no OCR text, no clipboard content, no file paths leak to `~/.codec/audit.log`.

### Cloud fallback model events (2026-09)
One event name, emitted by `codec_cloud_models.record()` when a reply pushes a registered cloud model's spend for the month past its `monthly_cap_usd` (once per crossing; later calls are refused before any request is sent). Ledger: `~/.codec/cloud_spend.json`. Switches to and from a cloud model reuse the existing `model_switched` event. Design: `docs/CLOUD-FALLBACK-MODEL-DESIGN.md`.

| Event | Source | level | extra fields |
|---|---|---|---|
| `cloud_spend_cap_reached` | `codec-cloud-models` | warning | `model`, `month` (`YYYY-MM`), `spent_usd`, `cap_usd` |

### Model swap events (2026-11, P-013)
Emitted by `codec_models.note_swap` (outcome and level `warning`, existing envelope) at the start of a voice call that names another model than the local server reports in `GET /health`; the server is about to unload the model it holds. Design: `docs/VOICE-VISION-LOADED-MODEL-DESIGN.md`.

| Event | Source | level | extra fields |
|---|---|---|---|
| `model_swap` | `codec-models` | warning | `caller` (`voice`), `requested` (the id sent, from config), `loaded` (the `/health` value, only when it is a plain hub id), `correlation_id` (the voice session) |

### Thinking limit events (2026-12, docs/QWEN4-LIMITS-DESIGN.md)
Emitted by `codec_thinking` (source `codec-thinking`, level and outcome `warning`, existing envelope, the caller's correlation id when one is set) when `codec_llm.stream` / `call` with a thinking plan needs a second call. Metadata only: never reasoning or answer text.

| Event | Source | level | extra fields |
|---|---|---|---|
| `thinking_loop_cut` | `codec-thinking` | warning | `use` (`chat`, `think`, ...), `signal` (`repeat`\|`stall`), `reasoning_tokens` (reasoning deltas read before the cut), `budget` (the thinking budget sent) |
| `thinking_no_answer` | `codec-thinking` | warning | `use`, `reasoning_tokens`, `budget`, `max_tokens` (sent: budget + answer tokens), `recovered` (bool: the second call, thinking off, answered) |

### Model download events (2026-11, P-039)
Emitted by `codec_cookbook.offer.start_download` (outcome `ok`, existing envelope) when Settings > Language model starts downloading an offered model into the Hugging Face cache. A switch to it afterwards reuses `model_switched`. Design: `docs/MODEL-FIT-OFFER-DESIGN.md`.

| Event | Source | level | extra fields |
|---|---|---|---|
| `model_download_started` | `codec-cookbook` | info | `model` (catalog id), `repo` (hub id), `size_gb` |

### Model server restart on launchd (2026-11, P-039 part 2)
Emitted by `codec_models.restart_launchd` once per attempt to restart the model LaunchAgent during a model switch on a buyer Mac (existing envelope; outcome `ok`, `warning` for a refusal, `error` for a failure). Metadata only: no model id, path or command output. The switch keeps its `model_switched` line. Design: `docs/LAUNCHD-MODEL-RESTART-DESIGN.md`.

| Event | Source | level | extra fields |
|---|---|---|---|
| `model_server_restarted` | `codec-models` | info (warning unless `ok`) | `supervisor` (`launchd`), `label` (empty when none was accepted), `result` (`ok`\|`refused`\|`failed`), `reason` (`not_model_label`\|`no_service_list`\|`not_loaded`\|`kickstart_failed`\|`no_new_process`\|`not_ready`\|empty), `seconds` |

### Create image events (2026-09)
One event name, emitted by `codec_image` when an image job ends. Metadata only: the prompt text is never recorded. Design: `docs/CHAT-CREATE-IMAGE-DESIGN.md`.

| Event | Source | level | extra fields |
|---|---|---|---|
| `image_generated` | `codec-image` | info (warning on failure) | `size`, `steps`, `count`, `refs` (number), `results` (number), `seconds`, `state` (`done`\|`failed`\|`refused`\|`cancelled`), `paused` (bool: the job paused the local model), `peak_gb` (the runner's highest `memory` reading, or null); `outcome` is `ok` / `error` / `denied` / `warning` |

### Image job pause events (2026-12)
A Create-image job short of memory pauses the PM2 model server and starts it again (docs/IMAGE-JOB-MEMORY-DESIGN.md). Figures and reason codes only: no prompt, path or model id.

| Event | Source | level | extra fields |
|---|---|---|---|
| `model_server_paused` | `codec-models` | info (warning when the stop failed) | `job` (job id), `free_gb_before`, `free_gb_after`, `stop_s`, `supervisor` |
| `model_server_slept` | `codec-models` | info (warning when the model did not unload) | `job` (job id), `status` (`unloaded`, `not_loaded`, `busy`, `loading`, `unsupported`, `unreachable`, `error`), `sleep_s` |
| `model_server_resumed` | `codec-models` | info (warning when `failed`) | `result` (`ok`\|`failed`\|`skipped`: chat was switched to a cloud model during the pause, nothing started), `reason` (`job_end`\|`startup_recovery`), `paused_s`, `start_s` |
| `image_pause_held` | `codec-image` | info | `reason` (`voice_call`\|`vibe_run`\|`agent_run`\|`switch_busy`), `waited_s`; one line per hold |

### Vibe project events (2026-10)

Emitted by `codec_vibe_projects` (docs/VIBE-PROJECTS-DESIGN.md), source `codec-vibe`, level info. Ids and counts only: never a label, a file name or any code.

| Event | extra fields |
|---|---|
| `vibe_checkpoint` | `project`, `checkpoint`, `kind` (`start`\|`before`\|`ai`\|`restore`\|`before_restore`\|`manual`), `files`, `files_changed`, `lines_added`, `lines_removed` |
| `vibe_apply` | `project`, `checkpoint`, `files_changed`, `lines_added`, `lines_removed` |
| `vibe_restore` | `project`, `restored_to`, `checkpoint`, `saved_before` |
| `vibe_project_trash` | `project` |
| `vibe_project_attach` | `project`, `files` (the folder's tracked files, a count), `folder_notes` (bool); never the folder's path (P-050, docs/VIBE-ATTACH-FOLDER-DESIGN.md) |
| `vibe_project_detach` | `project`, `checkpoints`, `runs` (counts in the record moved to the trash); never the folder's path (P-050) |
| `vibe_project_fork` | `project` (the copy), `from`, `checkpoint`, `files` (P-077, docs/VIBE-V4-DESIGN.md) |
| `vibe_session_trash` | `messages`, `reason` (`owner`\|`retention`); from `routes/vibe.py`, after the chat's trash file is written (P-077) |
| `vibe_retention_sweep` | `days`, `sessions`, `messages`, `skipped`; from `routes/vibe.py`, one line per sweep, never while `vibe.retention_days` is 0 (P-077) |
| `vibe_project_run` | `project`, `kind` (`serve`\|`run`), `port`, `command_chars` (a length, never the command) |
| `vibe_project_stop` | `project`, `kind`, `reason` (`user`\|`replaced`\|`idle`\|`reaped`\|`exit`\|`test`), `seconds`, `exit_code` (null for a file server) |

### Vibe agent events (2026-10)

Emitted by `codec_vibe_agent` (docs/VIBE-AGENT-DESIGN.md), source `codec-vibe`, level info. Counts, tool names and statuses only: never the goal, a path, a file's text or a model reply. Every line of one run carries the run id as `correlation_id`. Plugin hooks around its tools (P-067) add `codec_hooks`' own lines (`hook_fired`, `tool_vetoed` with an empty `task_preview`, `hook_error`, `plugin_hook_timeout`) with transport `vibe`, tool names `vibe:<tool>` and the same `correlation_id`.

| Event | extra fields |
|---|---|
| `vibe_agent_start` | `project`, `run`, `model` (`local`\|`cloud`), `goal_chars` |
| `vibe_agent_step` | `project`, `run`, `n` (step number), `tool_name`, `ok`, `ms`; `sub` on a delegate helper's step (its own number), `calls` on a step of several read blocks (`tool_name` `reads`), P-072 |
| `vibe_agent_blocked` | `project`, `run`, `n`, `reason` (`path`\|`secret`: a safety rule refused the step; `plugin`: a plugin's `pre_tool` vetoed it, P-067; `mode`: the run's mode or tools list does not offer that tool, P-047, or a delegate helper wrote a tool outside its fixed read-only set, with `sub`, P-072) |
| `vibe_agent_end` | `project`, `run`, `status` (`done`\|`stopped`\|`limit`\|`failed`), `steps` (a delegate helper's steps included, P-072), `seconds`, `prompt_tokens`, `completion_tokens`, `model` |
| `vibe_agent_compact` | `project`, `run`, `n`, `turns` (steps folded), `chars` (the note's length, 0 when the call gave none), `ok`, and when `ok`: `before`, `after` (estimated prompt tokens; `after` null when it still did not fit). Only with `vibe_agent.compact` on (P-049) |
| `vibe_agent_command` | `project`, `run`, `n`, `decision` (`once`\|`always`\|`stored`\|`rule`\|`declined`\|`refused`\|`check`; `rule`: one of the owner's rules let it run, P-048; `check`: the project's marked check ran at a finish, P-045 part 2), `program` (the first word if it is plain ASCII, else empty; never the command), `network` (the web was allowed), `exit_code` (null when stopped, timed out or not run), `ms` |
| `vibe_agent_allow` | `project`, `action` (`allow`\|`forget`\|`allow_rule`\|`forget_rule`\|`check`\|`uncheck`: `check`/`uncheck` the owner marked or cleared the project's check, P-045 part 2; never the command or rule text), `network` (always false for a rule) |

### Chat compacting (2026-12, docs/CHAT-CONTEXT-WINDOW-DESIGN.md)

| Event | extra fields |
|---|---|
| `chat_compacted` | `auto` (bool), `reason` (empty, or `voice`, `short`, `failed`, `long`), `messages` (turns read), `window`, `tokens` (the handover's length), `seconds`; outcome `warning` when nothing was written (source `codec-dashboard`; never any text of the chat) |

### Vibe chat events (2026-10, P-042)

Emitted by `codec_vibe_chat` (docs/VIBE-CHAT-ROUTE-DESIGN.md), source `codec-vibe`, level info, once per accepted `POST /api/vibe/chat`, before the model is called. Counts and booleans only: never a message, a file name, a path, the working folder or any code.

| Event | extra fields |
|---|---|
| `vibe_chat_sent` | `route` (`own`), `messages` (turns sent), `files` (file blocks in the latest user turn, plus 1 for a `[CURRENT CODE]` block), `chars` (everything sent to the model, system prompt included), `project` (bool), `stream` (bool), `model` (`local`\|`cloud`), `workdir` (a working folder was set) |

### Vibe playbook events (2026-11, P-071)

Emitted by `codec_vibe_playbooks` (docs/VIBE-PLAYBOOKS-DESIGN.md), source `codec-vibe`, level info, when the owner allows a playbook at this Mac or takes that back. Never the playbook's name or text.

| Event | extra fields |
|---|---|
| `vibe_playbook_approved` | `source` (`shipped`\|`owner`), `sha8` (last 8 hex of the approved file's SHA-256) |
| `vibe_playbook_revoked` | `source`, `sha8` (of the approval removed) |

### Browser URL policy events (2026-10, P-101)

Emitted by `codec_browser_policy.check_url`, source `codec-browser-policy`, level warning. Never the URL.

| Event | extra fields |
|---|---|
| `browser_url_blocked` | `reason` (`scheme`\|`deny_list`\|`non_public`), `skill` (`chrome_open`\|`chrome_search`\|`chrome_automate`\|`codec_cdp`) |

### Local consent events (2026-10, P-080)

Emitted by `codec_consent.local_consent_ok`, source `codec-consent`. Never the request text.

| Event | extra fields |
|---|---|
| `local_consent_decision` | `asked_from` (`wake`\|`voice`\|`crew`), `decision` (`allowed`\|`refused`), `task_chars`; top-level `tool` is the skill, or `shell_execute` for a flagged crew / custom-agent shell command (P-030, `asked_from` `crew`) |

### Session command approval events (2026-11, P-060)

Emitted by `codec_session` (docs/SESSION-PHONE-APPROVALS-DESIGN.md), source `codec-session`. A Terminal session asks for a command's approval through `codec_ask_user` (`asked_from` `session`, options Allow / Deny, strict) beside its Mac dialog; a Mac click is recorded on the same question with `answered_via` `dialog`. Only the exact Allow label approves. Never the command text.

| Event | extra fields |
|---|---|
| `session_approval_decision` | `decision` (`allowed`\|`denied`), `decided_by` (`phone`\|`mac`\|`both`\|`none`), `reason` (`allow`\|`deny`\|`reply`\|`closed`\|`timeout`), `phone` (`asked`\|`disabled`\|`error`), `dangerous`, `cmd_hash`, `pending_question_id` |

### Outside approvals, handoffs and passkeys (2026-12, docs/GATE-HANDSHAKE-DESIGN.md)

Emitted by `codec_outside` and `codec_outside_live` (source `codec-outside`) and `codec_passkeys` (source `codec-passkeys`, level warning). Ids are cut to their first 8 hex (`approval`, `handoff`) or 16 characters (`credential`). Never the sentence, the params, a link, a token, a key, a frame, a mail subject or text.

| Event | extra fields |
|---|---|
| `outside_caller_added` | `caller` |
| `outside_caller_removed` | `caller` |
| `outside_approval_requested` | `caller`, `approval`, `check` (first 8 hex of the digest), `site`, `action` |
| `outside_approval_approved` | `approval`, `credential` (the passkey that signed) |
| `outside_approval_declined` | `approval` |
| `outside_approval_used` | `caller`, `approval` |
| `outside_approval_refused` | `caller` (none for the owner's tap), `approval`, `step` (`request`\|`use`\|`approve`\|`passkey`), `code` (`pending`\|`denied`\|`expired`\|`used`\|`mismatch`\|`unknown`\|`rate`\|`refused`\|`invalid`\|`unavailable`, or a passkey code: `no_passkey`\|`unknown_key`\|`challenge`\|`origin`\|`rp_id`\|`uv`\|`signature`\|`sign_count`); level warning, outcome denied |
| `outside_handoff_opened` | `caller`, `handoff`, `site`, `wall` (`captcha`\|`challenge`\|`login`), `live` (bool: the notice carried live-view links) |
| `outside_handoff_closed` | `handoff`, `how` (`mac`\|`done`\|`abandon`\|`gone`) |
| `outside_live_opened` | `handoff` (the phone link was traded for the live view's cookie) |
| `outside_mail_sent` | `caller`, `subject_chars`, `text_chars` |
| `passkey_added` | `credential`, `rp_id`, `alg` (-7 or -257) |
| `passkey_removed` | `credential` |

Passkey logins (docs/PASSKEY-LOGIN-DESIGN.md) use the existing `auth_success` and `auth_failed` events with `method` `passkey`: `credential` (first 16 characters) on success, the reason code in `error` on a refusal (at most 30 refusal lines an hour), and `ip`.

### Crew shell and custom-agent tool events (2026-10, P-030 parts 2-4)

Emitted by `codec_agents` (docs/CREW-SHELL-SANDBOX-DESIGN.md), source `codec-agents`, transport `crew`. Lengths, counts and reasons only: never the command text or a dropped tool name. An owner approval or refusal of a flagged command is the `local_consent_decision` line above; a refusal by the tool itself is `shell_blocked`. A command that runs gets no extra line: the agent's existing `tool_call` / `tool_result` lines cover it (`tool_call` still keeps the first 200 characters of every tool's input, the shell command included: an open follow-up, see the design doc).

| Event | extra fields |
|---|---|
| `shell_blocked` | `reason` (`empty`\|`no_sandbox`: no `/usr/bin/sandbox-exec`, so nothing runs\|`consent_gate_off`: a flagged command with `CONSENT_GATE_ENABLED=false`\|`too_long_to_show`: a flagged command longer than the 200 characters the approval card shows\|`sandbox_setup_failed`), `cmd_chars`; top-level `tool` `shell_execute`, `outcome` `denied`. Before P-030 this line carried `cmd` (the first 200 characters); it no longer does |
| `custom_agent_tools_dropped` | `agent_id`, `dropped`, `kept` (counts): a saved custom agent named tools CODEC does not know; they are left out when it loads (`/api/agents/custom/list`, the '@' picker). Once per agent and dropped set per process; the saved file is not changed |

### Untrusted memory-write events (2026-11, P-021)

Emitted by `codec_fence.memory_origin` (docs/UNTRUSTED-TEXT-FENCE-DESIGN.md), source `codec-fence`, when a memory write is stored with origin `untrusted`. Level warning on a scan hit, info for a plain MCP-origin write. Pattern names and a count only: never the text.

| Event | extra fields |
|---|---|
| `memory_write_untrusted` | `skill` (`memory_save`\|`fact_extract`\|`thread_note`\|`memory_history`), `reason` (`mcp`\|`scan`\|`mcp+scan`), `patterns` (names of the scan patterns that matched), `chars` |
| `memory_write_flagged` | `skill`, `patterns`, `chars` (P-037, level warning): an owner-origin write the scan flagged; it is kept `owner`, so the scan alone never keeps the owner's own words out of the prompts (docs/MEMORY-PROVENANCE-DESIGN.md) |

### Notes events (2026-10)

Emitted by `codec_notes` (docs/NOTES-DESIGN.md), source `codec-notes`, level info. Ids, sizes and the source only: never a title or any note text.

| Event | extra fields |
|---|---|
| `note_saved` | `id`, `source` (`chat`\|`manual`), `chars` |
| `note_updated` | `id`, `source`, `chars` |
| `note_deleted` | `id`, `source`, `chars` (the note moves to `.trash/`) |

### Local-first events (2026-10, D-37)

Emitted by `routes/chat._enrich_messages` (docs/LOCAL-FIRST-DEFAULTS-DESIGN.md), source `codec-dashboard`, level info (warning when the search raised). One line per web search, which runs only with the "Search the web" toggle. Lengths only: never the query or the message.

| Event | extra fields |
|---|---|
| `web_search_sent` | `query_words` (at most 12), `query_chars`, `message_chars`, `results`, `temporary` |

### Backup and retention events (2026-10, P-018, D-38)

Emitted by `codec_backup` (source `codec-backup`) and `tools/codec_restore.py` (source `codec-restore`); docs/BACKUP-RETENTION-DESIGN.md. File names, item names and counts only: never content.

| Event | Level | extra fields |
|---|---|---|
| `backup_check_failed` | warning | `prefix` (`memory`, `qchat`, `vibe`, `state`, ...), `reason` (the quick_check answer or an exception name): the new copy was thrown away, the older ones kept, one owner alert |
| `retention_cleanup` | info | `kind` (`chats` \| `clipboard` \| `photos`), `deleted`, `days` (only when something was deleted) |
| `backup_restored` | info | `backup` (file name), `mode` (`folder` \| `live`), `items`, `files`, `ok`, or `decision: refused` when the owner did not answer 'restore' |

### Project search events (2026-12, docs/PROJECT-SEARCH-DESIGN.md)

Emitted by `codec_project_index.audit_line` (source `codec-project-index`). Never a question, a path, a project name or any file text.

| Event | Level | Fields |
|---|---|---|
| `project_search` | info | `duration_ms`; extra `kind` (`search` \| `ask` \| `read` \| `tell` \| `list` \| `none`), `hits`, `chunks` (excerpts sent to the local model), `answered_locally` |
| `project_index_refreshed` | info | `duration_ms`; extra `files_seen`, `files_read`, `files_removed` |

### Claude's long jobs (2026-12, docs/AUTO-EVERYTHING-DESIGN.md part 2)
| Event | Level | Fields |
|---|---|---|
| `claude_job` | info; warning when `declined`, `expired`, or ended without a result | one line per state of a job Claude asked for with the MCP tool `codec_job` (source `codec-claude-jobs`): `state` (`asked` \| `allowed` \| `declined` \| `expired` \| `started` \| `ended`), `action` (`crew` \| `image` \| `vibe` \| `project`), `name` (the crew), `job`, `chars` (the request's length), `end` (`done` \| `failed` \| `stopped`, on `ended` only). Never the request, the result or an error's text. The tool call itself is one `tool_result` line like every MCP tool |

### Skill time limit events (2026-11, P-087)

Emitted by `codec_dispatch.note_timeout` (source `codec-dispatch`, outcome `timeout`, `error_type` `SkillTimeout`); docs/SKILL-TIMEOUTS-DESIGN.md. Never the request text.

| Event | Level | Fields |
|---|---|---|
| `skill_timeout` | warning | top level `tool` (the skill), `transport` (`chat` \| `voice` \| `dispatch` for the wake word), `duration_ms`; extra `limit_s`, `via` (`chat` \| `voice` \| `wake`), `correlation_id`: a chat, voice or wake-word skill run passed its limit and the caller stopped waiting |

### Built-in feature skill runs (2026-11, P-098)

`codec_dispatch.run_feature` (docs/PROJECT-MODE-GATE-DESIGN.md) writes one `tool_result` line per skill a built-in feature ran, in place of `wake_dispatch`: source `codec-dispatch`, level info, top level `tool` and `duration_ms`; extra `feature` (`briefing` \| `heartbeat` \| `daybreak` \| `checkin` \| `shift_report`), `result_len`, `correlation_id` (shared with the run's `hook_fired` lines). Never the task or the result.

### Voice events (2026-10)

Emitted by `codec_tts` (docs/CODEC-VOICE-02-DESIGN.md), source `codec-tts`, level warning. The reason and the purpose only: never the text. At most one line per reason per minute.

| Event | extra fields |
|---|---|
| `tts_fallback` | `purpose` (`speak` or `live`), `reason` (an exception name such as `ConnectionError`, `ConnectError` or `Timeout`, `timeout`, `empty`, `http_<status>`, `not_audio`, or `breaker_open` when two live failures in a row turned the clone off for the rest of a call): voice 02 failed and the Kokoro request was used instead |

Voice call inside a chat (2026-11, docs/VOICE-IN-CHAT-AND-VIBE-PANES-DESIGN.md): emitted by `codec_voice`, source `codec-voice`, level info, the call's correlation_id. Counts only: never a line, a title or the chat id.

| Event | extra fields |
|---|---|
| `voice_chat_linked` | `rows` (chat lines read into the call's system prompt), `chars` (their characters), `resumed` (bool): a call started from a chat (`?chat=` on `/ws/voice`) |
| `voice_chat_written` | `rows` (user and assistant turns added to the chat, `qchat_messages.source = 'voice'`): written when the socket closes, only when at least one row was added |

### Web Push events (2026-09, UI P3.13)

Emitted by `codec_push` (docs/P3.13-DESIGN.md). Metadata only: never an endpoint, a key or any notification text.

| Event | Source | Level | Extra fields |
|---|---|---|---|
| `push_subscribed` | `codec-push` | info | `label` (e.g. `iPhone Safari`), `devices` (count after the change) |
| `push_unsubscribed` | `codec-push` | info | `devices` |
| `push_sent` | `codec-push` | info (warning when a device failed) | `kind`, `devices`, `ok`, `failed`, `removed` |

### Proactive check-in events (2026-09, UI P3.5)

Emitted by `codec_checkin.run_checkin` inside the heartbeat cycle (docs/P3.5-DESIGN.md). Metadata only: never the
snapshot, the model's answer or the card text.

| Event | Source | Level | Extra fields |
|---|---|---|---|
| `checkin_run` | `codec-heartbeat` | info (warning on error) | `result` (`hit` \| `no_reply` \| `dropped` \| `skipped` \| `error`), `reason` (`away`, `image job`, `daily cap`, `pattern off`, an exception name), `hits_today`, `pattern` (on a hit or drop) |

### Memory page events (2026-09, UI P2.4)

Emitted by `routes/memory_page.py` for every change made on Settings > Memory (docs/P2.4-DESIGN.md). Metadata
only: never a fact's value, a rule's text or the About me text.

| Event | Source | Level | Extra fields |
|---|---|---|---|
| `memory_changed` | `codec-dashboard` | info | `action` (`fact_edited` \| `fact_forgotten` \| `fact_promoted` \| `rule_added` \| `rule_removed` \| `rules_cleared` \| `about_saved` \| `fact_extract_switched` \| `nightly_switched` \| `retention_set`), then per action: `key`, `value_len`, `origin` (the promoted fact's old origin), `rows`, `rule_id`, `text_len`, `rules` (count), `on`, `chats_days` / `clipboard_days` / `photos_days` |
| `skill_switched` | `codec-dashboard` | info | `tool` (the skill), `on` (UI P3.6: the Skills page's switch; `config.json:skills_off`) |
| `observer_paused` | `codec-dashboard` | info | `until` (local, to the minute; UI P3.7, the header's eye) |
| `observer_resumed` | `codec-dashboard` | info | — |
| `google_reconnect_started` | `codec-dashboard` | info | — (UI P3.9: Settings > Connectors ran `reauth_google.py` on the Mac) |
| `mcp_client_revoke_requested` | `codec-dashboard` | info | `client_id`; `tokens` (how many ids the request lists) |
| `mcp_client_revoked` | `codec-oauth-provider` | info | `client_id`; `tokens_removed` (applied by `codec-mcp-http` before a token check) |
| `bridge_test_sent` | `codec-dashboard` | info | `bridge` (`telegram` \| `imessage`), `sent`; never the recipient |
| `auto_fallback_set` | `codec-dashboard` | info | `value` (the registered cloud entry, or null for off; UI P3.11, Settings > Usage) |
| `compare_run` | `codec-dashboard` | info | `target` (Model B's id), `kind` (`local` \| `cloud`), `ok` (per leg); never the question or the answers (UI P3.10) |

### Watchdog events (2026-07 log review)
One event name, emitted by the heartbeat's PM2 restart-storm detector (`codec_heartbeat.check_pm2_restart_storms`). Fires when an `autorestart:true` PM2 process burned ≥5 restarts since the previous heartbeat (~20 min) — the signature of a crash loop hiding behind PM2 status "online" (incident: `ava-litellm` restarted 34,207× over 3 weeks unnoticed). Cron-style jobs (`autorestart:false`) are excluded; a persisting storm re-alerts at most every 6h. State: `~/.codec/pm2_restart_state.json`. Related (no new event): `codec_alerts` supports read-only `alerts.extra_services` probes in `~/.codec/config.json` (`http(s)://` or `tcp://host:port`) with the same consecutive-failure alerting as built-ins but NEVER auto-restart. Boot grace (P-059, docs/BOOT-GRACE-DESIGN.md, no new event): the heartbeat's first tick comes 120 s after start, and a built-in whose PM2 app started under 5 min ago (`codec_models.pm2_app_loading` on the heartbeat's one `pm2 jlist`) is not counted, restarted, alerted or logged as `service_down`.

| Event | Source | level | extra fields |
|---|---|---|---|
| `pm2_restart_storm` | `codec-heartbeat` | warning | `process`, `delta` (restarts since last heartbeat), `total_restarts` |

No audit event for health beats (P-017, docs/HEALTH-BEATS-DESIGN.md): codec-imessage, codec-telegram and codec-autopilot write `~/.codec/health/<name>.json` once a round through `codec_health.beat` (0600; ts, ok, error count, exception class name, cadence, stopped); the observer's beat is its newest `observation_tick` audit line. `codec_heartbeat.check_health_beats` alerts (`alert_once` keys `silent:<name>`, `failing:<name>`) when a beat is older than 3x its cadence (at least 15 min) or 20 rounds in a row failed.

### Model server memory guard (18 Nov 2026, docs/MODEL-MEMORY-GUARD-DESIGN.md)
`codec_model_guard.tick` runs once a minute in codec-dashboard and reads the model server's footprint; state in `~/.codec/model_guard.json` (0600, figures only), shown as `model_guard` in `GET /api/status`.

| Event | Source | level | extra fields |
|---|---|---|---|
| `model_memory_high` | `codec-model-guard` | warning | `footprint_gb`, `model_gb`, `ram_gb`, `swap_pct`, `ratio`, `line` (`alert`\|`restart`\|`urgent`); once per higher line until the footprint is back under the alert line |
| `model_guard_restart` | `codec-model-guard` | info (warning when failed) | `result` (`ok`\|`failed`), `supervisor` (`pm2`\|`launchd`), `before_gb`, `after_gb`, `seconds`, `waited_s` |
| `model_guard_held` | `codec-model-guard` | warning | `reason` (`voice_call`\|`vibe_run`\|`starting`\|`budget`\|`restart_off`\|`restart_failed`\|`cloud_active`), `footprint_gb`; once per hold |

No audit event for the heartbeat guard or the memory check (P-083, docs/LOOP-OWNER-DESIGN.md): a heartbeat skipped because another one holds `~/.codec/heartbeat.lock` or started under 15 min ago logs one line; `codec_heartbeat.memory_check` writes swap, free percentage and the model server's footprint to `~/.codec/memory_check.json` (0600) and alerts (`alert_once` key `mem_pressure`) after two ticks in a row with swap above 80% or the footprint above 1.5x the model (`config.json:memory_alert`). The same file holds `dead_programs`, `stuck_gb` and `stuck` (`memory_stuck` alert after two readings), and the check sends `model_waiting` while the model launcher waits for room (`~/.codec/model_waiting.json`); docs/MEMORY-STUCK-DESIGN.md.

### Service watchdog (17 Dec 2026, docs/SERVICE-WATCHDOG-DESIGN.md)
One event per restart attempt by `codec_service_watchdog.restart`, from the daemon or from a skill. Names and ports only.

| Event | Source | level | extra fields |
|---|---|---|---|
| `service_watchdog_restart` | `codec-service-watchdog` | warning | `app`, `port`, `why` (`down`\|`hung`), `result` (`restarted`\|`failed`) |

### UI-TARS server on demand (20 Nov 2026, docs/UI-TARS-SERVER-DESIGN.md)
`codec_ui_tars.endpoint` starts UI-TARS's own server on 127.0.0.1:8087 when mouse control needs it; `scripts/ui_tars_server.py` stops it after `ui_tars.idle_seconds` without a request. State in `~/.codec/ui_tars_server.json` (0600: pid, port, model, start time), log in `~/.codec/logs/ui_tars_server.log` (0600). The stop is written only to that log.

| Event | Source | level | extra fields |
|---|---|---|---|
| `ui_tars_server_started` | `codec-ui-tars` | info | `model`, `port`, `load_s` |
| `ui_tars_server_refused` | `codec-ui-tars` | warning | `reason` (`not_installed`\|`image_job`\|`low_memory`\|`port_taken`\|`load_failed`) |

### Bridge events (2026-10, iMessage and Telegram)
`codec_imessage.audit` and `codec_telegram.audit` emit through `codec_audit.log_event` (JSON, HMAC, redaction). Before 7 Oct 2026 they appended plain-text lines with the first 100 characters of each message, which `verify_audit_log()` counted as broken. Never the message text.

| Event | Source | level | extra fields |
|---|---|---|---|
| `bridge_service_start` / `bridge_service_stop` | `codec-imessage`, `codec-telegram` | info | `bridge` |
| `bridge_message_received` | same | info | `bridge`, `sender` (iMessage) or `chat` + `user` (Telegram), `length` |
| `bridge_reply_sent` | same | info | `bridge`, `to` (iMessage) or `chat` (Telegram), `length` |
| `bridge_photo_received` | `codec-telegram` | info | `bridge`, `chat`, `user` |

No audit event for a refused Messages database (P-058, docs/IMESSAGE-PERMISSION-BACKOFF-DESIGN.md): `codec-imessage` logs it once, then at most every 5 minutes, polls every 5 minutes after 10 failed reads, posts one Inbox entry through `routes._shared._save_notification` naming the interpreter that needs Full Disk Access, and keeps `~/.codec/imessage_health.json` (0600: state, times, failure count, interpreter path; no message text), from which Settings > Connectors shows "needs permission".

### Phase 2 Step 6 audit events (Trigger System)
Four event names. `trigger_evaluated` fires only when a pattern matches (pre-cooldown, pre-consent — silent on no-match to avoid audit spam). `trigger_fired` is the actual dispatch. `trigger_blocked` fires for any non-firing reason except `killed` (silent). `trigger_muted` fires when an otherwise-eligible match is suppressed by the runtime mute config (`~/.codec/triggers.json` — see `docs/PHASE2-STEP6-TRIGGER-MUTE.md`). All inherit the wrapping observer poll's `correlation_id`.

| Event | Source | level | extra fields |
|---|---|---|---|
| `trigger_evaluated` | `codec-triggers` | info | `trigger_key`, `skill_name`, `trigger_type`, `match_summary` |
| `trigger_fired` | `codec-triggers` | info | `trigger_key`, `skill_name`, `trigger_type`, `dispatch_correlation_id` |
| `trigger_blocked` | `codec-triggers` | warning | `trigger_key`, `skill_name`, `trigger_type`, `block_reason` (`cooldown` \| `user_skipped` \| `confirmation_timeout` \| `ambiguous_consent`). NOTE: `killed` reason is intentionally NOT emitted to keep audit clean. |
| `trigger_muted` | `codec-triggers` | warning | `trigger_key`, `skill_name`, `trigger_type`, `mute_source` (`muted_skills` \| `muted_until`), `muted_until` (only when source=`muted_until`) |

`PHASE2_STEP6_EVENTS` frozenset exposed.

### Phase 2 Step 7 audit events (Shift Report)
Two new event names. Both `level="info"` (operational). `shift_report_started` opens the assembly operation, `shift_report_completed` closes it with summary stats. Both share a single `correlation_id` (multi-emit op per Step 1 §1.4 — the wrapping operation envelope).

| Event | Source | level | extra fields |
|---|---|---|---|
| `shift_report_started` | `codec-shift-report` | info | `trigger_kind` (`time` \| `idle` \| `manual`) |
| `shift_report_completed` | `codec-shift-report` | info | `trigger_kind`, `sections_included` (0-5), `word_count`, `audit_records_scanned`, `notifications_scanned`, `observer_summaries_used`. `duration_ms` is top-level. |

`PHASE2_STEP7_EVENTS` frozenset exposed.

#### Phase 3 Step 8 events — agent planning lifecycle

Six event names. All `level="info"` except `_rejected` (warning). Each is a single-emit operation; the `_drafted → _approved` (or `_drafted → _rejected`) sequence shares no implicit correlation_id since they're independent user-driven transitions (each gets a fresh cid generated at emit time).

| Event | Source | level | extra fields |
|---|---|---|---|
| `agent_plan_drafted` | `codec-agent-plan` | info | `agent_id`, `checkpoint_count`, `estimated_duration_minutes`, `skills_count`, `domains_count` |
| `agent_plan_approved` | `codec-agent-plan` | info | `agent_id`, `plan_hash` (sha256 hex), `checkpoint_count`, `skills_count`, `domains_count` |
| `agent_plan_rejected` | `codec-agent-plan` | warning | `agent_id`, `reason` (truncated to 200 chars) |
| `agent_plan_revised` | `codec-agent-plan` | info | `agent_id`, `checkpoint_count` |
| `agent_global_grant_added` | `codec-agent-plan` | info | `kind` (`network_domains` \| `read_paths` \| `write_paths` \| `skills`), `value` |
| `agent_global_grant_removed` | `codec-agent-plan` | info | `kind`, `value` |

`PHASE3_STEP8_EVENTS` frozenset exposed.

#### Phase 3 Step 9 events — agent runtime lifecycle

Eight event names. `agent_started` opens the per-agent operation envelope; subsequent events all share that single correlation_id (multi-emit op per Step 1 §1.4). `agent_blocked_on_permission` and `agent_paused` are warning level; `agent_aborted` is error or warning depending on cause; the rest are info.

| Event | Source | level | extra fields |
|---|---|---|---|
| `agent_started` | `codec-agent-runner` | info | `agent_id`, `checkpoint_count`, `starting_at` (resume idx) |
| `agent_checkpoint_started` | `codec-agent-runner` | info | `agent_id`, `checkpoint_id`, `checkpoint_idx` |
| `agent_checkpoint_completed` | `codec-agent-runner` | info | `agent_id`, `checkpoint_id`, `checkpoint_idx`, `steps_used` |
| `agent_paused` | `codec-agent-runner` | warning | `agent_id`, `checkpoint_id`, `reason` |
| `agent_resumed` | `codec-agent-runner` | info | `agent_id`, `recovery` (true=PM2-restart) |
| `agent_blocked_on_permission` | `codec-agent-runner` | warning | `agent_id`, `checkpoint_id`, `reason`, `needed` |
| `agent_completed` | `codec-agent-runner` | info | `agent_id`, `total_steps` |
| `agent_aborted` | `codec-agent-runner` | error\|warning | `agent_id`, `reason` |

`PHASE3_STEP9_EVENTS` frozenset exposed.

#### Phase 3 Step 10 events — agent ↔ user messaging

Three event names, all info-level. `agent_message_sent` and `agent_message_received` thread the per-agent `correlation_id` from `_run_agent`'s envelope when called from there; `agent_auto_escalated_from_chat` is independent (chat-handler invocation, no agent yet).

| Event | Source | level | extra fields |
|---|---|---|---|
| `agent_message_sent` | `codec-agent-messaging` | info | `agent_id`, `type` (one of `agent_update` \| `agent_blocked` \| `agent_question` \| `agent_done` \| `agent_aborted` \| `user_reply`), `batched` (bool) |
| `agent_message_received` | `codec-agent-messaging` | info | `agent_id`, `body_len` |
| `agent_auto_escalated_from_chat` | `codec-dashboard` | info | `session_id`, `estimated_checkpoints`, `verdict`, `silenced` (bool, true if subsequent No) |

`PHASE3_STEP10_EVENTS` frozenset exposed.

#### Voice modes event (flash / default / think — docs/VOICE-MODES-DESIGN.md)

| Event | Source | level | extra fields |
|---|---|---|---|
| `voice_mode_changed` | `codec-voice` | info | `mode` (`flash` \| `default` \| `think`), `via` (`voice` \| `ui`) |

Single-emit, fresh or session cid. Think-mode tool calls need no new events — they route through the skill `Tool` wrappers → `run_with_hooks` → existing `tool_call`/`tool_result` envelope.

#### Daybreak events (morning kickoff + working threads — docs/DAYBREAK-DESIGN.md)

Three event names, all info-level, single-emit with fresh cid. `DAYBREAK_EVENTS` frozenset exposed. Thread text never enters audit lines (keys/lengths only).

| Event | Source | level | extra fields |
|---|---|---|---|
| `daybreak_completed` | `codec-daybreak` | info | `sections_included` (0-4), `skipped_sources` (list), `open_threads_count`, `word_count`; `duration_ms` top-level |
| `daybreak_thread_saved` | `codec-daybreak` | info | `kind` (`working_on` \| `waiting_on` \| `priority` \| `follow_up`), `key`, `superseded` (bool), `text_len` |
| `daybreak_thread_closed` | `codec-daybreak` | info | `key`, `rows_expired` |

### Notifications (`~/.codec/notifications.json`)
Four sources can produce notifications: scheduler (crew completion), heartbeat (threshold alert), autopilot (ambient trigger), and Phase 1 Step 3's AskUserQuestion (`type="question"`). All write through `routes/_shared.py:51-127` except AskUserQuestion which writes via `codec_ask_user._write_question_notification`.

Schema:
```json
{
  "id": "notif_<hex>",
  "type": "task_report|alert|status|question",
  "title": "...",
  "body": "markdown",
  "status": "success|warning|error",
  "created": "ISO8601",
  "read": false,
  "schedule_id": "sched_<id> | null",
  "doc_url": "https://... | null",
  "pending_question_id": "q_<8hex> | null",
  "options": ["..."] | null,
  "agent": "Writer | null",
  "deadline": "ISO8601 | null",
  "consent_strict": false
}
```

`type="question"` adds `pending_question_id`, `options`, `agent`, `deadline`, `consent_strict`. The PWA renders an inline answer panel when these fields are present (see `codec_dashboard.html` AskUserQuestion panel). Reply path: `POST /api/agents/answer/{pending_question_id}` (defined in `routes/agents.py`).

A missing file reads as an empty list and no read creates it (no sample reports since P-035); a file that does not parse, or is not a list, is copied to `notifications.json.corrupt-<its mtime>` and read as empty. Mark-read and read-all hold `_notif_lock` and `codec_jsonstore.file_lock`, like every writer.

API endpoints in `codec_dashboard.py`: `GET /api/notifications`, `GET /api/notifications/count`, `POST /api/notifications/read-all`, `POST /api/notifications/{id}/read`, `DELETE /api/notifications/{id}`. Frontend polls `/api/notifications/count` every ~30s, and the inline AskUserQuestion panel polls `/api/agents/pending_questions` every 8s.

### Pending questions (`~/.codec/pending_questions.json`)
Canonical state file for AskUserQuestion. Atomic write via tmp+rename. Schema:
```json
{
  "schema": 1,
  "pending_questions": [
    {
      "id": "q_<8hex>",
      "operation_id": "<correlation_id>",
      "correlation_id": "<12hex>",
      "agent": "Writer | null",
      "crew_id": "deep_research | null",
      "question": "...",
      "options": ["yes","no"] | null,
      "asked_at": "ISO8601",
      "deadline": "ISO8601",
      "timeout_seconds": 600,
      "status": "pending|answered|timed_out",
      "answered_at": "ISO8601 | null",
      "answered_via": "pwa|voice|dialog | null",
      "answer": "...",
      "asked_from": "chat|voice|crew|mcp|session",
      "consent_strict": false,
      "destructive_verb": "delete | null",
      "timeout_reason": "deadline|ambiguous_consent | null"
    }
  ]
}
```

### MCP HTTP transport blocklist
`codec_config._HTTP_BLOCKED`: `python_exec`, `terminal`, `process_manager`, `pm2_control`, `ax_control`. These skills are NEVER exposed over HTTP MCP. They remain available locally (voice, chat) and over stdio MCP only.

`codec_config._HTTP_ONLY_BLOCKED`: `standing_rules`, `create_skill` — also never reachable over HTTP MCP, but kept out of `_HTTP_BLOCKED` so stdio MCP and local chat are unchanged (`_HTTP_BLOCKED` membership marks a skill destructive on every path).

`codec_config._HTTP_CONSENT_REQUIRED`: `delegate`, `scheduler`, `chrome_fill`, `chrome_click_cdp`, `mouse_control`, `clipboard`, `screenshot_text`, `memory_save`, `thread_note` (the last two since 12 Nov 2026, board card E-01), plus the `chrome_*` tools except `chrome_scroll` — reachable over HTTP MCP only after the owner approves each call in the PWA (`codec_consent.mcp_http_consent_ok` → `codec_ask_user` strict consent, 120s timeout). Stdio unchanged.

### Config schema versioning (A-15)
- `~/.codec/config.json` carries a `config_version` stamp; `codec_config.CONFIG_SCHEMA_VERSION` is the current generation (currently **1**).
- `codec_config.load_config()` runs an ordered migration ladder (`_CONFIG_MIGRATIONS`) on first load after an upgrade, writing back **only** when the file exists AND a migration changed something (idempotent, atomic 0600). It never creates a config file just to stamp a version, and never overwrites an unparseable one.
- **Writing config.json (P-054, docs/CONFIG-WRITER-DESIGN.md):** `codec_config.update_config(mutate_fn, path=None)` is the locked read-modify-write (`codec_jsonstore.read_modify_write` on the `config.json.lock` sidecar). A file that exists but is unreadable, not a JSON object or empty raises `ConfigUnreadable` and is left byte for byte; a missing file starts from `{}`. Settings (`/api/config`, `/api/config/raw`), heartbeat and the TOTP routes use it; Settings, heartbeat and TOTP enable answer 409 on that refusal, TOTP confirm and disable keep their 500 "Failed to ... config" answer. New writers should use it too.
- **When you add/rename/restructure a config key in a way old configs can't satisfy via `.get(k, default)`**: bump `CONFIG_SCHEMA_VERSION`, append a `_migrate_vN_to_vN+1(cfg) -> cfg` step to `_CONFIG_MIGRATIONS`, and add a round-trip test. Purely additive keys with safe defaults need **no** migration (that's why v0→v1 only stamps the version).
