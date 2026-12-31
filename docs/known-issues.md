# Known issues — deferred, not fixed

Intentionally-deferred bugs and test failures with documented status, so we don't lose track. Each entry: file path / symbol or test, what's broken, why we deferred it, and the revisit-when target.

---

## Login page: "Unlock with PIN" is hard to read in the dark theme (found 2026-12-25, FIXED 2026-12-29)

| field | value |
|---|---|
| **where** | `codec_auth.html`, `#pinBtn` (inline `background:var(--border-hover)` with the button's `--on-accent` text) |
| **what's wrong** | In the dark theme the label is near-black on dark grey. The light theme is pale too. The button works. |
| **status** | FIXED 2026-12-29: `color:var(--text)` on the button. |

## The test suite reads the owner's running image job (found 2026-12-25)

| field | value |
|---|---|
| **where** | `codec_image.LOCK_PATH` (`~/.codec/image_job.lock`), not redirected by `tests/conftest.py` |
| **what's wrong** | While a picture is being made on the Mac that runs the suite, 15 model-switch tests fail with "An image is being generated right now". The refusal itself is right. |
| **status** | Deferred: tests only, never in CI. |
| **revisit when** | Next change to `tests/conftest.py`: point `codec_image.LOCK_PATH` at a temporary file, as it does for `HEARTBEAT_LOCK_PATH`. |

## Small Mac faults seen while the Windows version was built (found 2026-12-24)

Seen by reading the code for docs/WINDOWS-PORT-DESIGN.md, not reproduced one by one, and left alone because that work must not change the Mac. Where the same line also runs on Windows, the Windows branch does it right.

| where | what's wrong |
|---|---|
| `codec_self_improve._write_proposal` | The proposal's file name is the `SKILL_NAME` the model wrote, joined to the folder as it is. A name with a slash would leave the day's folder. Nothing is ever loaded from there without review. |
| `routes/agents._project_dir_confined` | Reads the fixed `~/codec-projects`, not `config.json:agents.project_root_dir`, so a moved project folder is refused. |
| `codec_agent_plan._PATH_TOKEN` | A typed path stops at a bracket: `~/Documents/(old)/x` becomes a grant for `~/Documents/**`, which is wider than what was typed. The owner still approves the plan. |
| `codec_chat.html` (attached files) | A document that holds the line `[END DOCUMENT]` ends its own block early. `static/auto.js` already escapes it. |
| `skills/file_ops.py` | The two characters `\n` in a text become a line break, also inside a file name or a code example. |
| `skills/file_write.py` | FIXED 2026-12-29. "append to file ..." replaced the file unless the text also said `mode: append`, on Windows too. |
| `skills/file_write.py`, `skills/file_ops.py` | FIXED 2026-12-29. A path ended at its first space, also between quotes, and a path inside the content could be taken for the target. A name with spaces and no extension still needs quotes. |
| `codec_agents.py` (crew `file_write`) | `~/Documents/x` lands in a folder named `~` inside codec-workspace. |
| `codec_cdp.run_cdp` | Uses `asyncio.get_event_loop()`, which fails in a worker thread with "no current event loop". |
| `skills/volume.py` | "unmute" is caught by the check for "mute". |
| `codec_runtime_context.chat_block` | Calls every model address "local, on this Mac", also one the owner typed that is on the internet. |
| `skills/email_triage.py` | Its text says "LOCAL model" whatever model answers. |
| `skills/skill_forge.py` | Names a button that was removed with PR-1B. |
| `setup_codec.py` | The default Ollama model is `llama3.2:8b`, which Ollama does not have (it is `llama3.2`), and the keyboard question compares with a number that is never returned. |

**Revisit when:** the next change to each file.

## Model server: every restart fails with "Unable to load kernel" after a logout (found 2026-11-17)

| field | value |
|---|---|
| **where** | PM2 app `qwen3.6` (`scripts/start_model_server.sh`, MLX on Metal) under the PM2 God Daemon |
| **what's wrong** | On 17 Nov 2026 the screen session froze and WindowServer restarted (logouts around 17:30-17:49). From 17:55 every start of `qwen3.6` failed with `[metal::Device] Unable to load kernel arangeint32`, about every 16 seconds: 43 restarts by 18:06, then PM2 stopped at its restart cap around 18:10. The heartbeat's own restart at 18:06 failed the same way. The server stayed down until 18 Nov 11:37, and chat ran on the cloud fallback meanwhile. Likely cause, not proven: a process started by the PM2 daemon of the old login session cannot reach `MTLCompilerService` after WindowServer died, so no restart under that daemon gets the GPU. |
| **what fixed it** | `pm2 update` from a shell in the new login session, with the boot LaunchAgent's environment (`env -i`, the plist's `PATH`, `PM2_HOME`), which starts a new God Daemon. A Mac restart also works. Both restart every PM2 app, protected services included, so they need the owner's word. |
| **status** | Deferred: the fix is known and the cause is rare. The memory guard (docs/MODEL-MEMORY-GUARD-DESIGN.md) never loops on a restart that does not come back. |
| **revisit when** | It happens again. Then make the heartbeat recognise the error line in the `qwen3.6` log and alert once with the fix, instead of leaving PM2 to loop. |

## Model-switch tests fail while CODEC is making an image on this Mac (found 2026-12-23)

| field | value |
|---|---|
| **where** | `tests/test_model_switching.py`, `test_cloud_models.py`, `test_launchd_model_restart.py`, `test_cloud_auto_fallback.py` |
| **what's wrong** | They read the live `~/.codec/image_job.lock` (`codec_image.LOCK_PATH`). While a real image job runs, `busy_message` refuses the switch and 15 tests fail. Nothing live is changed. |
| **status** | Deferred: only on the owner's Mac, only during an image job. Rerun when the image is done. |
| **revisit when** | Next change to `tests/conftest.py`. Point `codec_image.LOCK_PATH` at a temp file there, like the other live paths. |

## FIXED (2026-12-23): Check my Mac can wait for ever on an app that does not answer (found 2026-12-23)

| field | value |
|---|---|
| **where** | `codec_doctor._automation_one`, used by `automation_states()` (Settings > Connectors: the permission list and Check my Mac) and by `tests/test_doctor.py::test_the_permission_reads_answer_on_a_mac_without_prompting` |
| **what's wrong** | `AEDeterminePermissionToAutomateTarget` has no time limit. On 23 Dec 2026 it did not return for Apple Notes and Terminal when asked from a test process, although it is told not to prompt. The other apps answered at once. Not checked from the live dashboard. |
| **status** | Fixed 2026-12-23: each app is asked in a child process with 5 s to answer, and one that does not is listed as "No answer". |

## FIXED (2026-12-23): Save quick action keeps only the first 2,000 characters (found 2026-12-23)

| field | value |
|---|---|
| **where** | `codec_textassist.py`, mode `save` (`save_text = text[:2000]`) |
| **what's wrong** | A longer selection is cut without a word, in Apple Notes and in the local copy `~/.codec/saved_notes.txt`. |
| **status** | Fixed 2026-12-23: the whole selection goes to Apple Notes and to the local copy. |

## Mouse control cannot see a menu bar or Dock that hides itself (found 2026-11-20)

| field | value |
|---|---|
| **where** | `skills/mouse_control.py` (UI-TARS reads a screenshot) |
| **what's wrong** | On a Mac set to hide the menu bar (`_HIHideMenuBar = 1`) and the Dock (`autohide = 1`), the screenshot shows neither. Mouse control then cannot find or click a menu bar item or a Dock icon unless it is showing at that moment. |
| **status** | A limit, not a bug. Not changed: the setting is the owner's. |
| **revisit when** | The owner asks mouse control to use the menu bar or the Dock. One option: move the pointer to that screen edge to show it, then take the screenshot. |

## Model server answers 409 while another program has picked a different model (found 2026-11-23)

| field | value |
|---|---|
| **where** | `scripts/mlx_pinned_server.py` (the pin) on the shared local model server, port 8083 |
| **what happens** | The server holds one model and refuses a request that names another (HTTP 409). On 21 Nov 2026 another project on the same Mac picked the small `mlx-community/Qwen3-4B-4bit` in CODEC's model menu to free memory for image jobs, and switched back 10 hours later. During that time a client of that project that sends the 35B model id got 51 refusals; its log pattern was `GET /v1/models`, then a burst of refused chat calls. No CODEC audit line matches them: CODEC's own callers read the active model from config.json. |
| **status** | By design. Before the pin, each such request reloaded the 35B in place, next to the image job. |
| **revisit when** | A CODEC caller gets a 409 (then that caller sends a fixed model id: fix the caller), or the owner wants outside clients to get a clearer message. |

## Vibe run card: a reply in tool-call tags shows its raw tags while it streams (found 2026-11-12, P-073)

| field | value |
|---|---|
| **where** | `static/vibe-agent.js` `describeLive` (looks for `@@` at a line start) |
| **what's wrong** | A cloud model that writes `<tool_call><@@ read_file a.js</@@></tool_call>` (MiMo V2.6 Pro) shows those tags on the run card's live line until the step ends. The engine reads the block as the plain one (`codec_vibe_agent_proto.unwrap_tool_calls`, docs/VIBE-AGENT-CLOUD-FORMAT-DESIGN.md) and the run keeps the plain form, so the step and its result events are right. |
| **status** | **FIXED** (2026-11-17): `describeLive` now reads the same tool-call-tag shapes as `unwrap_tool_calls` (display only). |
| **revisit when** | The next change to `describeLive`, or if the owner reports raw tags on the run card. |

## FIXED (2026-11-17): Chat and wake word: a trigger phrase inside a long statement still fires a skill (found 2026-11-12, voice skill match fix)

Fixed (owner decision S-08, 17 Nov 2026): the chat's pre-LLM match (`_try_skill`, so also Home's Flash box) and the wake word call `codec_dispatch.check_skill(task, commands_only=True)`, which matches through the voice call's `codec_voice_filters.command_parts` with `LONG_MESSAGE_WORDS`: a trigger counts anywhere in a sentence of at most 15 words, or when it opens a longer one. Short questions such as "what was I doing?" still run observer_recall; the wake word's consent gate is unchanged (docs/CHAT-WAKE-SKILL-MATCH-DESIGN.md).

| field | value |
|---|---|
| **where** | `routes/chat.py:_try_skill` (an allowlisted match is honoured even when `_is_conversational` says conversation) and `codec._dispatch_inner` -> `codec_dispatch.check_skill` (no statement check at all) |
| **what was wrong** | A long chat message or wake-word sentence that only mentions a trigger phrase ("search for", "remind me to", "timer for") runs that skill. The voice call stopped doing this in docs/VOICE-SKILL-MATCH-DESIGN.md (a phrase counts only in a sentence of 15 words or fewer, or when it opens a longer one); the bare google_tasks "to do" / "todo" triggers that caused the 11 Nov call are gone on every path. |
| **status** | **FIXED** (2026-11-17, S-08). Before: deferred, because the chat rule is deliberate for questions such as "what was I doing?" (observer_recall) and the wake word has its own consent gate; the owner decided both on card S-08. |
| **revisit when** | A long question that ends with its trigger ("..., what was I doing?") now goes to the model; revisit if the owner reports one he wanted run. |

## FIXED (2026-11-17): Tests still read the owner's live config.json (found 2026-11-12, overlay and licence isolation)

Fixed: every module opens config.json through `codec_config_path.config_path()` (that is, `codec_config.CONFIG_PATH`, which honours `CODEC_CONFIG_PATH`), `tests/conftest.py` points that variable at a missing temp file, the P-009 guard also refuses reads of the live `config.json`, and `tests/test_dashboard_host.py` no longer reloads `codec_config` (docs/TEST-CONFIG-ISOLATION-DESIGN.md).

| field | value |
|---|---|
| **where** | About 58 runtime modules build their own `~/.codec/config.json` path (`codec_config.CONFIG_PATH`, `codec_voice._CONFIG_PATH`, `codec_observer._CODEC_CONFIG_PATH`, `codec_watchdog.CONFIG_PATH`, `routes/usage.py`, `routes/memory_page.py`, skills such as `weather` and `timer`, ...). `tests/test_dashboard_host.py` also reloads `codec_config`, which reads the file again and puts `codec_config.DB_PATH` back on the live `memory.db` for the tests after it; in a worktree run that reload loads `~/codec-repo`'s `codec_config.py` (skills put the main checkout first on `sys.path`). |
| **what's wrong** | On the Studio a test that does not patch the path sees the owner's settings (his models, `edition: paid`, `skills_off`, ports), so results can differ from CI, which has no `~/.codec`. Writes are refused since 12 Nov 2026 (`config.json*` is in the P-009 guard), and the licence check reads a temp folder (`CODEC_LICENSE_DIR`), so nothing is changed and no key is read through the licence path; other reads go on. |
| **plan** | 1. `codec_config.CONFIG_PATH` honours a `CODEC_CONFIG_PATH` variable (tests only, like `CODEC_LICENSE_DIR`). 2. Every module that builds its own path reads `codec_config.CONFIG_PATH` at call time instead, a mechanical change per module with its tests' patches moved to the one name. 3. conftest sets the variable to a missing temp file before any import, so the suite reads `{}` as on CI; tests that need settings write their own file under tmp_path. 4. The guard then also refuses read opens of the live `config.json`, so a new module with its own path fails the suite. Steps 1-3 touch about 58 runtime files: a design doc and its own PR. |
| **status** | fixed 2026-11-17 |

## FIXED (2026-11-12): Tests that run a skill write to the owner's live overlay file (found 2026-11-12, voice skill match fix)

Fixed: `codec_dispatch.run_skill` and `codec_core._swift_text_input` write through `codec_overlays._EVENTS` (redirected by conftest), `codec_license` builds its paths from `CODEC_LICENSE_DIR` (a temp folder in tests), `tests/test_license.py` clears the module's caches instead of reloading it, and the P-009 guard refuses writes to `overlay_events.*`, `license_pubkey.*`, `.license_state.*` and `config.json*` in the real `~/.codec` (docs/TEST-LIVE-STATE-DESIGN.md, follow-up of 12 Nov).

| field | value |
|---|---|
| **where** | `codec_dispatch.run_skill` wrote `~/.codec/overlay_events.jsonl` through a hard-coded path that conftest's redirect of `codec_overlays._EVENTS` did not cover. Its licence gate, with the owner's paid config, fetched the public key and rewrote `~/.codec/license_pubkey.pem` and `.license_state.json`; `tests/test_top10_action_list.py` stored a placeholder key in that cache, and `tests/test_license.py`'s `importlib.reload` (which finds the file on `sys.path`, where skills put `~/codec-repo` first) loaded the main checkout's copy with the live paths in a worktree run. |
| **what was wrong** | Suites that call the real `run_skill` (`tests/test_voice_wake_consent.py`, `test_skill_loader_unification.py`, chat skill tests) appended `skill_fired` lines (calculator, terminal) to the file the Swift overlay reads, and the licence files changed in the same second as a test run. After R-03 blanked the live `ava.license_key`, `tests/test_agent_plan.py`'s three API tests got 402 on the Studio from the same licence gate (pass on CI). |

## FIXED (2026-11-12, #590): Vibe agent commands inherit bash start-up variables (found 2026-11-11, P-048 build)

Fixed: `codec_vibe_agent_cmd.command_env` drops `BASH_ENV`, `ENV`, `SHELLOPTS`, `BASHOPTS`, `PS4` and every `BASH_FUNC_*` before a command runs (C9, #590).

| field | value |
|---|---|
| **where** | `codec_vibe_agent_cmd.command_env` (and `codec_envscrub.scrub`, which only drops secret-looking names) |
| **what's wrong** | A command runs as `/bin/bash -c <command>` inside the sandbox. If the dashboard's own environment held `BASH_ENV`, `ENV`, `SHELLOPTS`, `BASHOPTS`, `PS4` or an exported function (`BASH_FUNC_*`), bash would read or run it before the approved command. Nothing on the Studio sets them today, and whatever runs is still inside the sandbox; the agent cannot set environment variables. |
| **what P-048 does** | The new rule matcher (`codec_vibe_agent_rules._env_ok`) refuses to match while any of them is set, so a rule never runs a command in such an environment; exact approvals are unchanged. |
| **status** | deferred-not-fixed: dropping them in `command_env` changes every agent command (a section 10 zone), so it is its own small change. |
| **revisit when** | The next change to `command_env`, or before the buyer app ships Vibe commands. |

## FIXED (checked 2026-11-11): Route-table tests fail on every FastAPI that requirements.txt allows (found 2026-10-29, D-33 CI PR)

Checked 2026-11-11: every test listed below passes on main, on the Studio and on both CI jobs (smoke, macos-15).

| field | value |
|---|---|
| **failing tests** | 59 on both CI jobs (main @ ef055e7): `tests/test_route_extractions.py` (`test_endpoint_registered`, `test_unused_post_routes_are_gone`, `test_chat_endpoint_registered`), `test_route_extractions_d.py` and `test_route_extractions_e.py` (`test_endpoint_registered`), `test_b6_refactor.py`, `test_mcp_routes.py`, `test_skill_loader_unification.py::test_cortex_skills_endpoint_registered`, `test_vibe_agent_routes.py::test_the_dashboard_registers_the_agent_routes_behind_its_login`, `test_vibe_page.py::test_the_router_is_registered_in_the_dashboard` |
| **what's broken** | The tests list routes with `{r.path for r in app.routes}`. In every FastAPI checked from the 0.143.2 floor to 0.162.0 (with Starlette 1.10.0), `include_router` adds one lazy `fastapi.routing._IncludedRouter` entry with no `path` instead of copying each route into `app.routes`, so the included routes are invisible to that set. The routes still work: a request returns 200 and `app.openapi()` lists them. No application code reads `app.routes`. |
| **also affected** | `tests/test_python_exec.py::test_no_api_execute_route_registered_in_app` still passes, but only sees top-level routes, so it no longer proves `/api/execute` is absent from the included routers. |
| **why it was hidden** | CI pinned fastapi 0.129.0 / starlette 0.52.1 / pydantic 2.11.10 (what the Mac Studio runs, below the `fastapi>=0.143.2` floor). The D-33 CI change installs the buyer lock's versions (fastapi 0.162.0) instead. |
| **status** | deferred-not-fixed: the fix needs a test helper that reads FastAPI's route contexts (private API) and touches security-regression tests, so it gets its own PR. |
| **revisit when** | Before merging the D-33 CI PR (the required `smoke` check stays red until then). |

## FIXED (2026-11-17, docs/HEADLESS-SECRET-LOCK-DESIGN.md): Headless secret store: other keys are written without the lock (found 2026-11-03, P-081 review)

Fixed 2026-11-17: every fallback write and the key's first creation run under the store's file lock; the audit path calls the unlocked `_in_lock` writer (tests/test_headless_secret_lock.py).

| field | value |
|---|---|
| **where** | `codec_keychain._fallback_set`, `_fallback_delete` and `_fallback_key` (headless only: no `/usr/bin/security`, e.g. Linux CI) |
| **what's broken** | P-081 puts the audit secret's read and create inside `codec_jsonstore.file_lock(secrets.enc.json)`, but every other key (`internal_token`, `dashboard_token`, provider keys) still does load, change, save with no lock. A daemon saving another key at the same moment can write back a store read before the audit secret was added, so the entry disappears; the next cache miss then finds it "missing" and creates a new one, and lines signed with the old one read as broken. Two processes creating `secret.key` at once share one `.key.tmp` name, so one may replace the key the other just used. |
| **why deferred** | Outside P-081's brief (the audit secret's own bootstrap race). The fix puts every fallback write under the same lock, with an unlocked inner writer for the audit path (the lock is not re-entrant), which touches how every secret is stored headless. The Mac uses the Keychain and is not affected. |
| **status** | deferred-not-fixed |
| **revisit when** | Before CODEC is supported on a machine without the macOS Keychain. |

## FIXED (2026-11-11, docs/CHAT-JSON-TAG-PARITY-DESIGN.md): Chat: the JSON reply handles `[SKILL:...]` tags differently from the stream (found 2026-11-03, P-099)

| field | value |
|---|---|
| **where** | `routes/chat.py:chat_completion`, the stream:false tag block (regex) against the stream's `_resolve_skill_tag` (`SkillTagBuffer`) |
| **what's broken** | Three gaps P-099 left alone (its brief covered the post-reply checks only): a disallowed tag uses one step of the budget on the stream path and none on the JSON path; on the JSON path a tag whose skill fails or returns nothing stays visible, while the stream drops it (the module docstring says both drop it); the JSON path resolves only the first tag, the stream every tag. |
| **why deferred** | Outside P-099 (docs/CHAT-REPLY-PARITY-DESIGN.md); changing what stream:false shows needs its own brief. No page in the repo sends stream:false. |
| **status** | deferred-not-fixed |
| **revisit when** | The next item that edits the tag handling in `routes/chat.py`, or when a client starts using stream:false. |

## FIXED (checked 2026-11-11): Tests that need the owner's Mac, not a CI runner (found 2026-10-29, first macos-14 CI run)

Checked 2026-11-11 on the macos-15 runner (#567): the four textassist workflow tests skip there, `test_draft_and_write_produces_proposal_md_and_py` passes; 0 failed.

| field | value |
|---|---|
| **failing tests** | `tests/test_textassist.py::test_all_8_workflows_exist`, `::test_workflow_documents_valid`, `::test_read_aloud_workflow_script`, `::test_save_workflow_script`; `tests/test_self_improve_plugin.py::test_draft_and_write_produces_proposal_md_and_py` |
| **what's broken** | The textassist tests read CODEC's Quick Action workflows from `~/Library/Services`; their skip guard only checks that the folder exists, which it does on a runner, without the workflows. The self_improve test drafts through the local model at `localhost:8083`, which a runner does not have ("no date dir created"). |
| **status** | deferred-not-fixed: tightening the guards is a test change outside the CI PR. |
| **revisit when** | With the route-table fix above. |

---

## Pre-existing test failures from main (Phase 1 Step 1 audit)

The 20 pre-existing failures from `pytest tests/ --ignore=tests/test_smoke.py` were classified in [`docs/PHASE1-STEP1-PREMERGE-AUDIT.md`](PHASE1-STEP1-PREMERGE-AUDIT.md). All are pre-existing on `main` and unrelated to the audit-unification work. They remain failing on `main` after the merge of PR #3.

The single most likely-to-bite-us-soon entry from that list is the `_safe_task` regex bug below; the others are either documentation drift, references to functions/symbols that no longer exist, or test/implementation mismatches in unrelated subsystems.

### FIXED (checked 2026-11-11): `codec.py:255` — `_safe_task` osascript variable name fails the regex sanitizer test

Checked 2026-11-11: `tests/test_security.py::test_osascript_inputs_sanitized` passes on main (the variable is now at `codec.py:456`, still sanitized).

| field | value |
|---|---|
| **file** | `codec.py` |
| **line** | 255 (after PR #3 merge — was 253 on the parent commit; shifted by 2 lines from the import-block edit) |
| **symbol** | local variable `_safe_task` inside `_dispatch_inner()` |
| **failing test** | `tests/test_security.py::test_osascript_inputs_sanitized` |
| **what's broken** | The test reads `codec.py`, regex-finds every variable name interpolated into a `display notification "..."` osascript call, and asserts the variable's name `startswith("safe_")`. The variable in question (`_safe_task`) is in fact properly sanitized — it runs `task[:50].replace('\\', '\\\\').replace('"', '\\"')` before interpolation. The bug is in the **naming convention**: the test wants the prefix `safe_` (no leading underscore), the implementation uses `_safe_` (leading underscore for module-private convention). |
| **status** | **deferred-not-fixed** |
| **why deferred** | (a) the variable IS sanitized — it's a naming-convention disagreement between the test and the implementation, not a real escape vector. (b) Renaming `_safe_task` is an unrelated change and would have padded PR #3 with noise outside its scope. (c) The test has been failing on `main` since at least the 20-pre-existing snapshot — not a regression introduced by audit-unification. |
| **revisit when** | Phase 1 Step 2 or any future PR that legitimately edits `_dispatch_inner`. Rename the local to `safe_task` (drop the leading underscore) and re-run the test — should flip green with no other changes. |
| **risk if left unfixed** | Low. The escape pattern is correct; the test's strictness on naming gives a false-negative warning that's already documented as known-failing. Anyone adding a new osascript interpolation should still use the `safe_` prefix per the test's intent. |

---

## Fixed: flaky `test_cancel_stops_the_running_model` (found and fixed 2026-10-18)

| field | value |
|---|---|
| **file** | `tests/test_image_create.py::test_cancel_stops_the_running_model` |
| **what was wrong** | `cancel()` turns a running job to `cancelled` at once; the worker thread then reaps the runner and removes `image_job.lock`. The test read the lock in that gap and failed on CI two times in five runs. Nothing wrong in `codec_image.py`: the state flips first on purpose, and a lock with a dead pid is ignored by every reader. |
| **fix** | The test now waits (up to 5 s) for the runner to be gone and the lock removed before asserting. |

---

## Phase 1 Step 1 sign-off

> **Phase 1 Step 1 — production-stable as of 2026-05-01T09:48:43+02:00 (T+24h post-merge).** Merge commit: `45d4aa7`.

**Samples captured:** T+0 (09:23 GMT+2, ok), T+8h (17:42 GMT+2, ok), T+24h (09:48 GMT+2 next day, ok). T+4h / T+12h / T+16h / T+20h were missed (operator asleep). Each captured sample showed status=ok per the §5.4 rubric. Trailing-30m windows had `with_duration=0` in every captured sample (no claude.ai → MCP traffic in the sample windows; this is a low-traffic personal workstation), so latency comparison vs the 987.96 ms / 1907.78 ms anchor never had a quantitative match — but service health stayed green for the full 24-hour period and no production incidents were reported.

**Sign-off rationale:**
- All captured samples within the §5.4 `ok` flag rubric.
- Zero `test_audit_concurrent_no_corruption` failures observed; no audit log corruption surfaced.
- Zero orphan-cid spikes.
- 24h elapsed without a revert event; no operator intervention required.
- The `service_down` lifecycle emits visible at T+0 (Whisper / Kokoro / Vision intermittents) are previously-hidden events now visible per design intent (§0), not a regression.

**Methodology gap acknowledged:** the missed T+12h / T+16h / T+20h sample slots are a process gap — the user was asleep, no automated capture was scheduled. The Apple Reminders that fired at those local times did not auto-trigger captures; they pinged the user. For Phase 1 Step 2's post-merge watch, consider an autopilot trigger or PM2 cron skill if missed samples become a pattern.

**Phase 1 Step 2 work:** unblocked.

---

## Phase 1 Step 2 sign-off

> **Phase 1 Step 2 — production-stable as of 2026-05-01T09:55:00+02:00 (T+0 post-merge).** Merge commit: `15c6f70`.

**Samples captured:** T+0 (status=ok). T+4h through T+20h were skipped after operator decision: Step 1's 24h watch had already proven the audit envelope was stable, Step 2's hook layer with zero plugins is a passthrough wrapper that adds <1 ms overhead (validated by `tests/test_hook_audit_perf.py`), and the production state at merge time had `~/.codec/plugins/` empty. No new audit-error spike, no service degradation observed in the 4 hours of casual monitoring before sign-off was decided.

**Sign-off rationale:** zero plugins installed = zero hook side effects. The wrapper itself was extensively tested pre-merge (16 hook lifecycle tests, all passing). Deferred-watch decision documented here.

**Phase 1 Step 3 work:** unblocked.

---

## Phase 1 Step 3 sign-off (retroactive)

> **Phase 1 Step 3 — production-stable as of 2026-05-01T15:47:00+02:00 (T+0 post-merge).** Merge commit: `59bfbda`.

**Samples captured:** T+0 (status=ok, 0 Step 3 audit events emitted in window — all features dormant until invoked, which matches design). T+4h through T+20h **explicitly skipped per user instruction**.

**Why the watch was skipped:** Step 1 + Step 2 24h watches both came back clean with no production incidents. The pattern was established. More importantly, the previous attempts to run a structured 24h cadence via Apple Reminders + repeated pytest invocations caused the **2026-05-01 incident** (5 Apple Reminders fired by Claude Code via stdio MCP; cascade of Terminal popups from `memory_search`/`clipboard` skills triggered by repeated test_mcp_all_tools.py runs; 11 leaked AskUserQuestion notifications from un-monkeypatched test fixtures). Documented in `docs/INCIDENT-2026-05-01-spurious-skill-fires.md`. Test pollution made the cadence noisy and value-low.

**Sign-off rationale:**
- Step 3 introduces 89 new passing tests with 0 new failures (711 passed / 20 failed / 73 skipped — exactly the Step 1 + Step 2 baseline).
- All 6 new audit event types (`ask_user_question_emit`/`_answer`/`_timeout`, `stuck_warning`/`_escalated`, `step_budget_exhausted`) are dormant until invoked — no impact on idle traffic.
- 3 per-feature kill switches (`ASKUSER_ENABLED`/`STUCK_DETECTION_ENABLED`/`STEP_BUDGET_ENABLED`) for instant disable without code change.
- Pre-merge audit (`docs/PHASE1-STEP3-PREMERGE-AUDIT.md`) classified 0 of 20 baseline failures as Step-3-caused.

**Phase 1 Step 4 work:** unblocked.

---

## Phase 1 Step 4 sign-off

> **Phase 1 Step 4 — production-stable as of 2026-05-01T16:13:59+02:00 (T+0 post-merge + plugin install + PM2 restart).** Merge commit: `9858934`.

**Samples captured:** T+0 (status=ok). End-to-end verified by triggering a synthetic `weather` skill call after PM2 restart — `audit.log` immediately recorded `hook_fired` event with `extra.plugin_name="self_improve"` and `extra.hook_name="post_tool"`. Plugin is **live** and observable.

**Why no extended watch:** plugin is observe-only (post_tool/on_error) plus an on_operation_end snapshot that spawns at most one daemon thread per operation. The drafter thread calls the same `_draft_skill`/`_validate`/`_write_proposal` flow that was previously invoked nightly via `codec_self_improve.run_once()` — same code path, same proposal output dir, same dangerous-pattern gate. Behavior delta from "nightly polling" to "event-driven" is bounded and tested (21/21 `tests/test_self_improve_plugin.py`).

**Sign-off rationale:**
- Plugin file copied to `~/.codec/plugins/self_improve.py` and AST-discovered at PM2 restart (1 plugin discovered, name=`self_improve`, hooks=`['post_tool', 'on_error', 'on_operation_end']`).
- First real-traffic `hook_fired` audit event captured at 2026-05-01T14:13:59Z (= 16:13 CEST) confirming the post_tool hook fires on real skill execution.
- `codec_self_improve.run_once()` legacy path unchanged — both triggers coexist.
- Per-feature kill switch available (`SELF_IMPROVE_PLUGIN_ENABLED=false`).
- Per-tool throttle (30 min) prevents Qwen spam if same gap fires repeatedly.
- Self-recursion guard (`_SELF_TOOLS = {"self_improve", ""}`) prevents the plugin from firing on its own emits.

**Phase 1 status: COMPLETE.** All 4 steps merged + production-stable. See `docs/PHASE1-COMPLETE.md` for the consolidated state report.

---

## Phase 2 Step 5 sign-off

> **Phase 2 Step 5 — production-stable as of 2026-05-02T16:42:00+02:00 (T+0 post-merge + observer install + PM2 restart).** Merge commit: `824a52f`. Hotfix landed during sign-off window: PR #10 (`26e6add`) added `observer.ocr_enabled` config flag.

**Samples captured:** T+0 (status=ok). End-to-end verified by tailing `~/.codec/audit.log` after `pm2 restart codec-observer` — `observation_tick` (or `observation_tick_slow` when OCR disabled) emits every 5 s as designed. As of Phase 2 close: 65 `observation_tick` + 97 `observation_tick_slow` emits captured.

**Hotfix context:** initial Step 5 deploy with `ocr_enabled=true` (default) triggered a macOS Screen Recording permission popup-storm — over 100 popups while the system retried screencapture inside a `ThreadPoolExecutor` whose `with` block was blocking on `shutdown(wait=True)`. Root cause: the "100 ms" timeout inside the executor was actually waiting ~5 s for the popup-blocked screencapture to complete; the retry then triggered a SECOND popup. Hotfix PR #10 added `observer.ocr_enabled` (default `true`) with a graceful-degraded path that skips screencapture entirely when `false`. User runtime config patched to `observer.ocr_enabled: false` until Screen Recording is explicitly granted to both `python3.13` and `node` (PM2 parent).

**Sign-off rationale:**
- Observer daemon online and stable for 3+ minutes after restart with the hotfix applied.
- All 5 Step 5 audit event constants live in code; 2 of 5 (`observation_tick`, `observation_tick_slow`) directly observable in production audit log.
- `observation_summary_injected` is dormant until a chat / voice handler invokes the injection contract — which fires only when `transport=local` (always) or when cloud transport hits possessive-pronoun / continuation-phrase / `SKILL_NEEDS_OBSERVATION` flag.
- Per-feature kill switch via PM2 `pm2 stop codec-observer` + `observer.enabled: false`.
- Graceful-degraded code path proves `ocr_enabled=false` mode works as designed (97 `observation_tick_slow` emits without a single screencapture attempt or popup).
- Pre-merge tests: 33 passing (`tests/test_observer.py`).

**Phase 2 Step 6 work:** unblocked.

---

## Phase 2 Step 6 sign-off

> **Phase 2 Step 6 — production-stable as of 2026-05-02T18:25:00+02:00 (T+0 post-merge + PM2 restart of codec-observer + codec-dashboard).** Merge commit: `2d2ff3f`.

**Samples captured:** T+0 (status=ok, 0 trigger emits in window — dormant by design because no installed skill currently declares `SKILL_OBSERVATION_TRIGGER`). T+4h through T+20h skipped per the same rationale used in Phase 1 Step 3 — repeated cadence sampling adds noise without value when the feature is dormant on idle traffic.

**Sign-off rationale:**
- 35 new passing tests (`tests/test_triggers.py`, all mocking `codec_dispatch.run_skill`); 0 new failures.
- 3 audit event constants (`trigger_fired`, `trigger_skipped`, `trigger_killed`) live in `codec_audit.PHASE2_STEP6_EVENTS` frozenset; emit-on-fire wired through `codec_observer._eval_triggers`.
- `routes/triggers.py` mounted: `GET /api/triggers` returns 401 for unauthenticated requests (correct gate behavior); authenticated PWA requests return the AST-discovered trigger list.
- Per-trigger kill via `POST /api/triggers/{key}/kill` writes atomic tmp+rename to `~/.codec/triggers_killed.json`; full-system kill via `TRIGGERS_ENABLED=false` env var.
- Stable `sha8` key per `(skill_name, trigger_type, params_hash)` ensures kill state survives skill rename.
- `_eval_triggers(snapshot)` runs in `try/except` inside the observation loop; a broken trigger module never breaks the daemon.

**Why no T+24h watch:** trigger events stay dormant until a skill declares a `SKILL_OBSERVATION_TRIGGER` constant. Until then, `_eval_triggers` runs every tick and returns the empty list — measured zero overhead. Sampling for events that can't fire is process noise.

**Phase 2 Step 7 work:** unblocked.

---

## Phase 2 Step 7 sign-off

> **Phase 2 Step 7 — production-stable as of 2026-05-02T20:49:40+02:00 (T+0 post-merge + skill install + PM2 restart of codec-observer).** Merge commit: `0e40687`.

**Samples captured:** T+0 (status=ok). End-to-end verified by direct invocation `python3 -c "import shift_report; shift_report.run('shift report')"` immediately after deployment. Result captured in `~/.codec/audit.log`:

```
2026-05-02T18:49:40.547+00:00  shift_report_started    cid=5f188e5485e5  trigger_kind=manual
2026-05-02T18:49:40.555+00:00  shift_report_completed  cid=5f188e5485e5  sections_included=2  word_count=69  audit_records_scanned=305  duration_ms=8.28
```

Notification posted to `~/.codec/notifications.json` with `type="shift_report"`, `title="CODEC Shift Report — 2026-05-02"`, full markdown body.

**Sign-off rationale:**
- 20 new passing tests (`tests/test_shift_report.py`, all filesystem-mocked to `tmp_path`); 0 new failures.
- Both audit event constants (`shift_report_started`, `shift_report_completed`) emit paired with shared `correlation_id` per Step 1 §1.4 contract.
- Manual trigger path bypasses per-day dedup so user can always re-run on demand; `time` and `idle` trigger paths honor `~/.codec/shift_report_state.json` to enforce one-report-per-local-day.
- Skill installed at `~/.codec/skills/shift_report.py` (22151 bytes); discovered by `codec_skill_registry`; exposed via MCP per `SKILL_MCP_EXPOSE = True`.
- `_maybe_fire_shift_report(idle_seconds)` integrated inside `codec_observer.run_daemon` loop; called every observation tick after `_eval_triggers`.
- Per-feature kill switches: `SHIFT_REPORT_ENABLED=false` env var, `shift_report.enabled: false` config, OR remove `~/.codec/skills/shift_report.py` (skill not discovered → not callable).

**Why no T+24h watch:** `time` and `idle` trigger paths fire at most once per local-date. The first scheduled `time` trigger after merge would be tomorrow at the configured `daily_at_hour:daily_at_minute`. Manual path verified live at T+0 with full audit + notification + state-file proof. The dedup mechanism is unit-tested in `tests/test_shift_report.py::test_per_day_dedup_blocks_second_idle_fire`.

**Phase 2 status: COMPLETE.** All 3 steps merged + production-stable. See `docs/PHASE2-COMPLETE.md` for the consolidated state report.

---

*Last updated: 2026-05-02 (Step 7 sign-off; Phase 2 complete).*

## FIXED (checked 2026-11-11): 2026-06-09 — fact_extract silently no-ops on fact storage

Checked 2026-11-11: `skills/fact_extract.py` stores through `codec_memory_upgrade.store_fact` (`cmu.store_fact`).
`skills/fact_extract.py:93-95` calls `mem.store_fact(...)` inside a swallowed
try/except AttributeError — but `CodecMemory` has no `store_fact` method (it lives in
`codec_memory_upgrade`). Extracted facts are therefore never written to the facts table.
Found during the Daybreak audit (2026-06-09); out of Daybreak scope. Fix: route to
`codec_memory_upgrade.store_fact` and add a round-trip test.

## RESOLVED (2026-07-03): Pilot e2e skill files fail skill-contract tests (2026-07-02)

`skills/pilot_full_test_e2e.py` and `skills/pilot_e2e_test_fetch_example_title.py`
lack the required `SKILL_NAME` / `SKILL_TRIGGERS` module attrs, so 4
`tests/test_skills.py` contract tests fail on every run (pre-existing on main,
confirmed 2026-07-02 during the log-review PRs). They look like leftover Pilot
e2e scratch files, not real skills. Fix: either add the required metadata +
regenerate `skills/.manifest.json`, or delete both files.

**RESOLVED 2026-07-03:** they were auto-generated Pilot trace recordings
(May 13) living in `~/.codec/skills/`, not repo files. Moved to
`~/.codec/pilot_archive/` — recordings preserved, skills dir clean,
`tests/test_skills.py` fully green (160/160).

## RESOLVED (2026-09-05): Auth routes write unsigned plaintext into the HMAC-signed audit log (2026-08-21)

**RESOLVED 2026-09-05:** `routes/_shared._audit_event` routes every route-level audit
through `codec_audit.audit()` (HMAC, redaction, JSON). All 10 call sites (auth 8, media,
vision) converted; `_audit_write` survives only as a shim that converts a legacy string
into an envelope line, so plaintext can never reach the log again. The live log had
rotated by then: `verify_audit_log()` → integrity_ok=True.

`routes/_shared._audit_write` appends raw strings straight to `~/.codec/audit.log`,
bypassing `codec_audit.audit()` and therefore the whole PR-2E envelope — no HMAC,
no secret redaction, no JSON. Nine call sites in `routes/auth.py`, all
security-relevant, several carrying client IPs:

    [2026-08-21T12:15:12.532832] TOTP_SETUP: 2FA enabled

Three consequences, in order of severity:

1. **`audit_verify` reports the operator's log as tampered, permanently.**
   Measured on the live log: `total_lines 599, signed 597, broken 2,
   integrity_ok False` — and both broken lines are these auth writes. The
   tamper-detection feature built in PR-2E currently cries wolf at CODEC's own
   auth route, which trains the operator to ignore it.
2. **The events most worth signing are the only unsigned ones.** AUTH_SUCCESS /
   AUTH_FAILED / TOTP_* are exactly what an intruder would want to edit, and
   they are the lines with no HMAC over them.
3. **No redaction pass**, so anything that ends up interpolated into these
   f-strings lands in the log verbatim.

Found 2026-08-21 while measuring test pollution of the audit log; out of that
PR's scope. Fix: replace `_audit_write` with `codec_audit.audit()` calls using
proper event names (`auth_success`, `auth_failed`, `totp_enabled`, ...), then
re-run `verify_audit_log()` to confirm `integrity_ok` goes true. The two
existing broken lines stay — §6 forbids hand-editing the log, and per-line HMAC
cannot detect a deletion anyway.

## `_bootstrap_fleet` bypasses the ephemeral-location guard (2026-09-03) — FIXED 2026-11-11 (the guard is in install_launchagents.sh, which every writer calls)

`packaging/macos/first_run.py` now refuses to write LaunchAgents when the app runs
from a removable or translocated location (#335). But
`launcher/codec_app_main.py:_bootstrap_fleet` — the "launchd forgot the agents,
re-install them" path — calls `launchd/install_launchagents.sh` DIRECTLY, skipping
`first_run.py` and therefore the guard. An app launched from a mounted DMG with
zero agents loaded would bake `/Volumes/...` paths again. Fix: move
`refuse_if_ephemeral` into `install_launchagents.sh` (or call it from
`_bootstrap_fleet`) so every writer of a plist is covered. Also note: on a machine
running the PM2 dev fleet, `_bootstrap_fleet` starts the same services on the same
ports — the packaged app cannot be launched on the dev box without a port fight,
so packaged-app testing belongs on the Mac Air.

## FIXED (checked 2026-11-11): 40 `test_llm_*` / stream / vision / agent_plan tests fail locally on main (2026-09-04)

Checked 2026-11-11: all of these files pass on main on the Studio (241 passed with the route-table files).

On main @ cfd8b1e, `pytest` reports 40 failures across tests/test_llm_stream.py (15),
test_llm_async.py (8), test_stream_usage.py (5), test_llm_vision_dedup.py (4),
test_agent_plan.py (3), test_llm_raise_mode.py (2), test_skill_loader_unification.py,
test_security.py. Sample: `assert ['🔒 Cloud mod...local model.'] == ['Hello', ...]` —
codec_llm now returns a cloud-mode lock message where the tests expect a streamed
reply, i.e. a behaviour change in the persona/cloud-gating commits (8d72204..aca9270)
landed without updating these tests. CI's `smoke` job stays green, so it does not
exercise them. Confirmed pre-existing by diffing failing IDs on main vs a clean
branch: zero unique to the branch. Fix: decide whether the cloud-mode lock is the
intended default in tests (then update expectations) or gate it behind config in the
test fixture.

## `_fleet_loaded()` counts the app's own LaunchServices registration (2026-09-04) — FIXED 2026-11-11 (counts labels starting with `ai.avadigital.codec.` only)

`launcher/codec_app_main.py:_fleet_loaded()` counts `launchctl list` entries matching
`ai.avadigital.codec`. LaunchServices registers the running app itself as
`application.ai.avadigital.codec.<pid>.<n>`, which matches, so an app launched via
`open`/double-click sees "1 loaded" and skips `_bootstrap_fleet` even when zero fleet
agents exist — it then reports "fleet running: 1 launchd service(s)" with nothing
running. Launched directly from a shell the LS entry is absent, the count is 0, and
bootstrap runs (and on a dev box is correctly refused by the PM2 guard). Fix: match
`ai.avadigital.codec.<service>` labels only, excluding the `application.` prefix.
Found while diffing `open` vs direct-exec behaviour of the Mach-O launcher.

## FIXED (2026-11-12): `ava.license_key` is stored as plain text in `config.json` (2026-09-27)

Fixed: the key lives in the Keychain slot `ai.avadigital.codec.license_key`; a key found in `ava.license_key` is moved there on first read and the field is blanked (`codec_config.get_license_key`, R-03, docs/LICENSE-KEY-KEYCHAIN-DESIGN.md).

`~/.codec/config.json:ava.license_key` holds the buyer's licence key (a signed JWT)
in plain text. PR-2B/2B-2 moved every provider secret to the Keychain, and
`codec_setup` notes that config.json is backed up and pasted into support threads,
yet this key stayed on disk. It is also the bearer `codec_setup.set_provider("ava")`
sends to the AVA proxy. Found while reviewing LLM config for the cloud fallback
model (docs/CLOUD-FALLBACK-MODEL-DESIGN.md). Fix: migrate it to a Keychain slot with
the same first-read migration as the PR-2B-2 getters and blank the field.

## FIXED (2026-11-11): `codec_sandbox` shares one profile file between callers (2026-09-28)

Fixed: `codec_sandbox.per_call_profile` gives each run (sandboxed skills and `python_exec`) its own 0600 profile file in `~/.codec`, deleted after the run (docs/SANDBOX-PER-CALL-PROFILE-DESIGN.md).

`codec_sandbox._write_sandbox_profile(allow_network=...)` rewrites the single
file `~/.codec/sandbox.sb` on every call. Two sandboxed runs that start at the
same time with different `allow_network` values race, and the last writer wins
for both. Found while reviewing `/api/run_code` for the 27 Sep audit follow-up.
Fix: write a per-call profile (a temp file, or one file per network mode).

## Sandbox docstrings claim "no process spawning" (2026-09-28) — FIXED 2026-11-11 (the four descriptions now say what the profile allows)

`codec_sandbox.py` (module docstring), `skills/python_exec.py` (module docstring),
the comment at the top of `routes/vibe_exec.py`, and AGENTS.md §7 (`python_exec`
hardening) say the sandbox profile denies spawning processes. The profile
actually allows `process-fork`, and `process-exec` from `/usr`, `/opt/homebrew`
and the Python framework. What it does restrict is writes (to
`~/.codec/skill_output`, `/private/tmp`, `/private/var/folders`) and, when asked,
the network. Fix: correct the four descriptions, or tighten the profile and test
it.

## `codec_telegram.py` config example says an empty allowlist allows everyone (2026-09-28) — FIXED 2026-11-11 (comment says deny all)

The example config at the top of `codec_telegram.py` says
`"allowed_chat_ids": []  // empty = allow all`. The code is fail-closed: an empty
or missing list denies every chat (`is_chat_allowed`, C2). Only the comment is
wrong. Fix: change it to "empty = deny all".

## FIXED (checked 2026-11-11): `/ws/voice` does not check the handshake Origin (2026-09-28)

Checked 2026-11-11: `routes/websocket.py:_ws_origin_ok` runs before `accept()`; it refuses `Origin: null` and a host that is neither the request's nor trusted (`tests/test_ws_origin_login_keys.py`).

`routes/websocket.py:voice_websocket` authorizes the handshake with
`_ws_authorized` only. With no login configured (no `dashboard_token`, no Touch
ID / PIN), that allows any request from this Mac (`not _is_remote_request`), and
nothing checks the `Origin` header. So any web page open in the Mac's browser,
and the Vibe preview frame (opaque origin, `Origin: null`), can open
`ws://127.0.0.1:8090/ws/voice`, send audio or control frames into the
voice-to-skill pipeline and read the replies. `HostAllowlistMiddleware` checks
only `Host`, which is `127.0.0.1:8090` here. HTTP POSTs are covered by the
cross-site block in `AuthMiddleware` (`codec_dashboard.py`, Origin vs Host or
`TRUSTED_ORIGIN_HOSTS`, `null` refused); the WebSocket has no equivalent. Found
in the UI Phase 1 PR-A review. Fix (own PR): before `accept()`, close with 4403
when an `Origin` header is present and its host is neither the request `Host`
nor in `AuthMiddleware.TRUSTED_ORIGIN_HOSTS`, treating `null` as untrusted.

## Found during UI Phase 1 PR-C (2026-09-28)

- **FIXED (P3.2/P3.4: questions are Inbox cards in Today's Needs you, not in `#chatList`). Home question panels can vanish.** Question panels are inserted into
  `#chatList` (`codec_dashboard.html`, the ask_user panel code), and
  `loadChat()` replaces that list. A pending question can disappear while
  `_activePanels` still marks it as shown, so it is not drawn again. Fix: keep
  question panels in their own container outside `#chatList`.
- **FIXED 2026-11-11 (`.tot-window` uses `--text-muted`). Train-of-thought text contrast.** The collapsible reasoning text is 12px
  `--text-dim`, 4.18:1 on `--surface-2` in light. Fix: `--text-muted`.
- **FIXED 2026-11-11 (#571, `scope["path"]`). `codec_mcp_http.py` reads `request.url.path`.** Same pattern as the
  dashboard's Host-header bypass fixed in #397; there a crafted Host only
  skips the rate limit, not the login. Fix: read `request.scope["path"]`.
- **FIXED 2026-11-12 (R-04, Flash sends source `flash` and skips the check; docs/FLASH-SHELL-CHECK-DESIGN.md). Home Flash refuses any message with a backtick or `$(`.** `/api/command`
  runs `codec_config.is_dangerous` on the chat text, and that check treats a
  backtick as shell command substitution. "Reply with one inline `code` word"
  gets "Command blocked: matches a dangerous pattern". Deep Chat does not run
  this check; it relies on the skill-level gates (strict consent, the MCP
  block lists). Fix: decide whether Flash text needs this check at all, since
  it goes to the LLM, not to a shell.
- **FIXED 2026-11-11 (`sendCmd` returns after the error). Flash keeps polling after an error.** In `sendCmd` (`codec_dashboard.html`)
  an error from `/api/command` is shown, but the poll loop still starts and
  overwrites the error with "Processing... <message>" for up to 5 minutes. Fix:
  return after showing the error.

## Sidebar chat actions on the Audit page send no CSRF header (2026-09-29) — FIXED in P2.15 (the page is retired; /audit opens Settings > Audit)

`codec_audit.html` has no page fetch wrapper (the other six app pages add
`x-csrf-token` to every non-GET `fetch`). The shell's history actions
(`static/codec-shell.js`: rename, pin, archive via `PATCH`, delete via `DELETE`,
Save to Google Doc via `POST`) rely on that wrapper, so on the Audit page, with a
login configured, `AuthMiddleware` answers 403 "CSRF token mismatch". Found
while adding P3.13's push calls, which set the header themselves (`postJSON` in
the shell). Fix: route the history calls through the same helper, or add the
wrapper to `codec_audit.html`. Revisit: next UI queue item that touches the shell.

## The Vibe page's Screenshot quick setting does nothing (2026-09-29) — FIXED in P2.6

`codec_vibe.html`'s `takeScreenshot()` sends `POST /api/screenshot`, but the route
(`routes/media.py`) is GET-only and returns the PNG itself, so the request gets a
405 and the `alert()` it waits for never shows. The voice page had the same code;
P2.9 moved it to `GET` plus the shell toast (`CodecShell.toast`), showing the image
in the page's viewer. Fix Vibe the same way. Revisit: P2.6, which routes the
pages' `alert()` calls through toasts.

## A crew that needs no text cannot start from an empty Chat box (2026-09-29) — FIXED in P3.8

`codec_chat.html`'s `sendMessage` returns early when the box is empty and no
file is attached (it only releases a queued message then). The Agents branch
further down lists `daily_briefing` and `email_handler` as crews that run
without text, but it is never reached with an empty box, so picking one (in the
Agents sheet, or with '@' since P2.3) and pressing Send does nothing; any typed
word works. Fix: let the early return through when chatMode is 'research' and
the crew needs no text. Revisit: P3.8 (Activity board), which touches agent runs.

## Deleting a saved custom agent does not ask first (2026-09-29) — FIXED in P3.8

In Chat's Agents sheet (Custom Agent), the red Delete next to "Load saved"
(`deleteSelectedAgent` in `codec_chat.html`) removes the selected agent at once,
with no question and no undo. It never used the browser's `confirm()`, so P2.6
left it as it was. Fix: ask with `CodecShell.ask({danger: true})` first, like
the other deletes. Revisit: P3.8 (Activity board), which touches agents.

## `test_shell_mounts_and_switches_on_desktop` expects the old shell order (2026-09-29) — FIXED in P2.13

`tests/test_ui_shell.py::test_shell_mounts_and_switches_on_desktop` (jsdom only, so skipped in CI) asserts the
shell mounts `csSide, csScrim, csTop, csTabs` first. Since P2.8 the reading strip `csPlayer` is mounted before
`csTabs`, so the test fails wherever jsdom is available (the Mac with NODE_PATH set). The shell is right; the
expected list is stale. Found while running the suite with jsdom for P2.7. **Revisit when:** the next item that edits
tests/test_ui_shell.py (P2.13 accessibility): add `csPlayer` to the expected order.

## A missing notifications file is refilled with four made-up reports (2026-10-06) — FIXED in P-035 (a missing file reads as empty; an unreadable one is copied aside, docs/DEAD-CONTROLS-DESIGN.md)

`routes/_shared._load_notifications` writes four sample reports ("Daily Morning
Briefing", "Security Scan", "AI News Digest", "Weekly Code Review Summary") to
`~/.codec/notifications.json` when the file is missing or cannot be parsed, and
returns them. On a fresh install, or after a damaged file, they show in the Inbox
(P3.2) as real reports, as they did in Tasks' old Reports tab. P3.4's Today reads
the file directly and is not affected. Fix: return `[]` instead of seeding (and drop
the samples). Revisit: P3.11 or any item that touches notifications.

## fact_extract writes a fixed user_id (2026-10-06) — FIXED 2026-10-07 (default user id; the 13 existing rows on the Mac were moved to it after a backup of memory.db)

`skills/fact_extract.py`'s `_save` stores each learned fact's conversation row with `user_id="mickael"`, a
personal name in the public repo, while every other memory path uses the default user id. Found while fixing its
structured write in P3.12 (Learning page), which left this line as it was. Fix: use the default user id (or
`config.json`'s), regenerate the skill manifest, and decide whether the existing rows need it changed.

## The iMessage and Telegram bridges write plain text into the audit log (2026-10-07) — FIXED (bridge events go through codec_audit, docs/codec-architecture.md)

`codec_imessage.py` and `codec_telegram.py` each have their own `audit(msg)` that
appends a plain line such as `[2026-10-07T08:54:09] IMESSAGE: SERVICE_START`
straight to `~/.codec/audit.log`, with no JSON, HMAC or redaction (six call
sites, including service start). `verify_audit_log()` counts every such line as
broken, so Settings > Audit says the log failed its integrity check after each
bridge restart (2 broken lines today, 2 on 6 Oct). The route-level writer had the
same problem and was fixed on 2026-09-05 (entry above). Fix: send these through
`codec_audit.log_event` like the other services. Found in the Mac merge pass of
#418-#439. Revisit: the next item that touches either bridge.

## Inbox actions show "HTTP 400" instead of the reason (2026-10-07) — FIXED (the shell reads {error} or {detail})

When an Inbox action is refused (for example a grant that is not allowed), the
toast says "HTTP 400" and drops the server's `error` / `detail` text, so the
owner cannot tell why. Fix: read the JSON body's `error` or `detail` before
falling back to the status code. Found in the Mac
merge pass (P3.2). Revisit: any item that touches the Inbox drawer.

## The dashboard waits on the local model at startup (2026-10-07) — FIXED (the vision warmup and keep-alive run in a thread)

After a restart, `codec-dashboard` took 90-129 s to answer while the local model
was stuck, and 1 s once the model answered again, so a startup step most likely
waits on a model call (not traced yet). Pages are unreachable until then. Fix:
find that call and run it after startup, in the background, with a short timeout. Found in the Mac merge pass. Revisit:
the next item that touches dashboard startup.

## Automatic triggers show their raw pattern as the title (2026-10-07) — FIXED (a sentence per type; the rule moved to the detail line)

The 'CODEC is watching' menu's Automatic triggers list (P3.7) titles each trigger
with `codec_triggers`' summary, which is the raw match rule, for example
`clipboard~https?://[^\s<>'"]+`. Fix: give each trigger a plain sentence ("When
you copy a web link") from the skill's `SKILL_OBSERVATION_TRIGGER`, falling back
to the skill's name. Found in the Mac merge pass. Revisit: the next item that
touches triggers.

## The Activity board says "running for" a project that is waiting (2026-10-07) — FIXED (only while it runs)

Tasks > Activity (P3.8) shows "running for N min" under every project, including
one waiting for approval or paused, where it is the time since it started. Fix:
"started N min ago" unless the project is running. Found in the Mac merge pass.
Revisit: the next item that touches the Activity board.

## Approved skills are written into the repo's `skills/` folder (2026-10-07) — FIXED (user skills folder, docs/USER-SKILLS-DIR-DESIGN.md: approve writes to ~/.codec/skills and every registry reads it)

`POST /api/skill/approve` (the review-and-approve flow, and Settings > Learning's
Approve and install since P3.12) writes to `routes._shared._get_skills_dir()`,
which is `codec_config.SKILLS_DIR`: `config.json:skills_dir`, or the repo's own
`skills/` folder when that key is not set. This Mac's config has no `skills_dir`,
so an approved skill lands as an untracked file in `~/codec-repo/skills/` (not in
`~/.codec/skills/`, the user folder AGENTS.md describes), next to the hash-pinned
built-ins, where git operations on the live tree can trip over it. The load-time
gate still checks it (not in the manifest, so the AST check runs). Fix: write
approved skills to `~/.codec/skills/` (or set `skills_dir` there) and say so on
the page. Found in the Mac merge pass (P3.12 check). Revisit: before anyone
approves a skill from the Learning page.

## Three photo routes block the dashboard while the vision model answers (2026-10-07) — FIXED 2026-10-08 (asyncio.to_thread; tests/test_no_blocking_requests_in_async.py guards every async handler)

`routes/media.py:webcam_capture`, `routes/upload.py:upload_image` and
`routes/vision.py:vision_analyze` are `async` but call the vision model with
blocking `requests`, so while a picture is analysed (about 7-23 s) the dashboard
answers nothing else: pages, polls and the voice socket wait. Same class as the
startup warmup fixed on 2026-10-07. Fix: `await asyncio.to_thread(requests.post, ...)`
in each. Found by an AST scan of async routes. Revisit: the next item that touches
photos or vision.

## FIXED (2026-11-12, R-01, docs/WEB-SEARCH-SWITCH-DESIGN.md): The `web_search` skill still searches on its own trigger phrases (2026-10-29)

Fixed for the chat (`routes/chat.py`): the skill runs on a trigger phrase, an '@'
pick or a model tag only with the "Search the web" toggle on and no `web: false`,
with at most 300 characters on one line; off, a pick or a tag answers "Not
searched". Voice, the wake word, Home's Flash box, the bridges and MCP have no
toggle and still run it as before (the design note lists each).

D-37 (docs/LOCAL-FIRST-DEFAULTS-DESIGN.md) made the chat's automatic search in
`routes/chat._enrich_messages` wait for the "Search the web" toggle. The
`web_search` skill is a separate path and is unchanged: its triggers
(`skills/web_search.py`: "search for", "search the web", "google search",
"look up", "who is", "who won", "latest news") fire it before the model through
`_try_skill` (it is in `CHAT_SKILL_ALLOWLIST`), and the model can call it with a
`[SKILL:web_search:...]` tag. It sends the message, lowercased with a few words
removed (no word limit), to DuckDuckGo and then `codec_search`. "Who is" and
"who won" are ordinary question phrasing, so a private question can still leave
the Mac without the toggle. The Vibe page's `web: false` does not cover it
either. Out of P-020's scope ("only the auto-trigger changes"). Fix (own PR,
needs the owner's word on the default): run the skill on a trigger phrase or a
model tag only when the toggle is on (or drop the question-phrase triggers),
cap its query like `_derive_search_query`, and refuse it when `web` is false.

## FIXED (2026-11-11, docs/AGENT-RUNNER-PAUSE-RACE-DESIGN.md): The runner daemon can start a paused Project agent again (2026-11-03)

In `codec_agent_runner._daemon_one_tick`, the crash-resume branch (status
`running` with no live thread) and the `blocked_on_qwen` branch start
`_run_agent` even when their own status change (`crashed_resumed`, or
`running`) did not apply. If the owner presses Pause inside one daemon tick,
between the tick's scan and that status change, the change is refused
(`paused -> crashed_resumed` is not allowed), the thread starts anyway, and
`_run_agent` moves `paused -> running` (allowed), so the agent runs on and the
pause is lost. Found while building P-010 (docs/AGENT-STOP-DESIGN.md, Known
limits). Fix (own small PR, section 10 file): skip the spawn when
`_atomic_set_status` returns False. Revisit: the next change to the daemon loop.

## Telegram and iMessage free text: skills only behind a switch (2026-11-03, P-098 review; decided before merge)

The bridges' `codec_bridges.try_skill` matches a message against the skill
registry and runs it when the skill is on `BRIDGE_SAFE_SKILLS`. Neither bridge
process ever scanned the registry, so it matched nothing and every free-text
message went to the model. P-098's briefing scans the registry once, which would
have switched those skills on after the first briefing. Decision (session lead,
under the owner's go of 3 Nov): the bridges stay model-only. `try_skill` returns
(None, None) unless `config.json` `bridges.free_text_skills` is exactly true.
Turning it on sends trigger-matching text to the skill (web_search sends it to
DuckDuckGo). Status: decided, not a defect. Revisit: if the owner wants skill
answers in Telegram or iMessage; then also scan at bridge start.

## Plan path blocklist: case, parent folders and anchoring (2026-11-03, P-098 review) — FIXED 2026-11-12 (R-02: case-folded, a grant containing a blocked folder is refused, system entries anchored at `/`; docs/PLAN-PATH-GUARD-DESIGN.md)

`codec_agent_plan._is_path_blocklisted` (typed paths, `/grant`, and since P-098
drafted and edited plans) compares path segments exactly. On macOS's
case-insensitive disk `~/.SSH/**` is `~/.ssh` and passes. A parent folder passes
too: `~/**`, `~/.codec/**` or `~/.codec/notes/**` are not refused, and the
runtime gate (`_path_allowed`, realpath prefix) then allows `~/.ssh/...` under a
`~/**` grant. The system entries (`/etc/`, `/var/`, `/private/`, `/System/`)
match a folder of that name anywhere, so a project in `~/work/var/site` is
refused. Fix (own PR, section 10 file, owner's word on which parents to refuse):
compare case-folded, refuse a grant whose root contains a blocked location, and
anchor the system entries at `/`.
Still open: `~/.codec/notes/**` (and other `~/.codec` folders not on the list) is
not refused, because it contains no blocked entry; adding `/.codec/notes` to the
list is the owner's call.

## The shift report counts background feature runs as completed work (2026-11-03, P-098 review) — FIXED 2026-11-11 (lines with extra.feature are left out of section 1)

Since P-098 every skill a built-in feature runs writes a `tool_result` line
with `extra.feature` (briefing, heartbeat, daybreak, checkin, shift_report).
`skills/shift_report._COMPLETED_TASK_EVENTS` counts every `tool_result`, so the
heartbeat's mail check (every heartbeat round when that alert is set: 30
minutes in the dashboard) shows up as dozens of `google_gmail` runs a day
under "Completed tasks". Fix (small, skill
file + manifest): leave lines with `extra.feature` out of section 1.

## FIXED (2026-11-11): Two skills are still imported by bare name (2026-11-03, P-098 review)

Both fixed 2026-11-11: `clipboard_url_fetch` (#574) and the iMessage notice in `codec_agent_messaging` use `codec_dispatch.feature_module`.

`codec_agent_messaging._dispatch_to_channel` (the iMessage notice) puts the repo's
`skills/` folder first on `sys.path` and imports `imessage_send` for its
`_send`; `skills/clipboard_url_fetch.py` did the same for `web_fetch` (fixed 2026-11-11: it uses
`codec_dispatch.feature_module`). Neither
goes through the registry's load gate, the skill switch or the hooks, and the
`sys.path` insert lets a skill file shadow a module of the same name in that
process. Outside P-098's seven files. Fix: `codec_dispatch.feature_module`
(helpers) or `run_feature` (a run), as P-098 did for the others.

## test_image_pause can fail on a slow runner (2026-12-18, seen once on CI for #669)

`test_short_memory_pauses_then_resumes_with_the_note` waits (`_settled`) until the pause marker is gone, then reads the
`model_server_resumed` audit line. `resume_after_pause` clears the marker before it writes that line, so a slow runner can read
too early (`IndexError`). The code is right; `_settled` should also wait for the audit line. A second run of the check passed.

## A Vibe version can lose a file whose name changed only in its letters (2026-12-24, CODEC on Windows)

On a Mac `README.md` and `readme.md` are the same file. When a project deletes the one and writes the other, restoring the
older version writes `README.md` and then removes `readme.md`, which is the file it just wrote. Fixed on Windows
(`codec_vibe_projects._restore_locked`, `_restore_attached_locked`); the Mac keeps today's behaviour until its own change.

## Vibe's Show follows a start page that is a link (2026-12-24, CODEC on Windows)

A folder's `index.html` that is a link leading out of the project is served by Show on the Mac (this computer only).
Fixed on Windows (`codec_vibe_runner._serve`); the same check can be used on the Mac in its own change.

## ax_control presses the first button that fits and cuts names at a space (2026-12-29, mouse control design)

`ax_bridge/main.swift` splits its search text at spaces, so `name:save as` looks for "save". It presses the first match, without
a check for a second button of that name or for a greyed-out one. `docs/MOUSE-APP-BUTTONS-DESIGN.md` describes a module that
could replace the compiled helper; `ax_control` itself is not changed there.

## Mouse control clicks on a question (2026-12-29, mouse control buttons, FIXED the same day)

"Where is the save button" is one of the skill's phrases, and `skills/mouse_control.py` ends in a left click for everything that is not
a right click, a double click, a hover or a scroll. So the question is answered with a click on the button (after the owner's
approval, which shows the sentence). Not changed there: the new button way skips such questions, the screenshot way still clicks.

**FIXED 2026-12-29:** a sentence with "where is", "locate", "spot" or "find" and no click word moves the pointer to the place and does not
click (`_ASKS_WHERE`, `_CLICK_WORD`). "Find and click the report" still clicks; a click word after an article ("where is the Open
button") is part of the name.

## The audit speed test counts another test's late line (2026-12-31, stuck memory)

`tests/test_audit_perf.py::test_audit_concurrent_no_corruption` sometimes reports 10001 lines instead of 10000 when it runs right after
`tests/test_agents_reliability_l1.py` on a Mac with the `self_improve` plugin installed: the `slow` tool of that file ends late and its
`hook_fired` line lands in the temporary log. No line is lost, and the test passes alone and on CI (no plugins there). Not changed.
