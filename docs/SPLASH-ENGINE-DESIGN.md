# Splash as the local model engine (Studio only)

Status: approved by the owner on 16 Dec 2026 and built. Not switched on: that is a config entry plus a restart, after
the checks below.

## Why
On the M1 Ultra, Splash M1 1.8.2 (`paperniuk/splash`, Apache-2.0, unofficial fork for M1/M2) serves Qwen4-35B-A3B
at 134-150 tok/s on code and 72 on prose (mlx-vlm: 32-35 and 33), in 25.3 GB instead of 31. On 380 items at
temperature 0.6 it scored 336 against 339 on mlx-vlm (won 17, lost 20, p 0.74) and 339 for the full-precision model.
The owner picked `unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_M`.

## What changes
Same PM2 app (`qwen3.6`), same port (8083), same launcher. Only an `extra_models` entry with `"engine": "splash"` is
affected. Every other local model and the buyer app stay on mlx-vlm and send what they sent before.

1. `scripts/start_model_server.sh` starts `/opt/homebrew/bin/splash-m1` (env `CODEC_SPLASH_BIN` overrides) for such an
   entry. `--max-cache-disk 0` keeps conversations off the disk; `--idle-release` follows `MODEL_IDLE_UNLOAD_MIN`
   (unset or 0: off). `--default-reasoning-effort none`: pictures, the bridges and some skills do not say whether to
   think, and mlx-vlm then answers directly where Splash would think first. If Splash is missing the start fails. There is no fallback to mlx-vlm: it cannot serve this id,
   and a failed load makes the model switch go back to the previous model.
2. `codec_thinking.budget_key`: the thinking limit goes out as `thinking_token_budget`. Checked live: Splash accepts
   `thinking_budget` and silently ignores it (400 of 400 tokens spent thinking), and stops at 40 with its own field.
3. `codec_models.sleep_local_model` calls `POST /v1/memory/release` and retries for up to 30 s while Splash is busy,
   which is how long `/codec/sleep` waits.
4. `codec_models.health_model` reads `/status` (`weights.released`), because Splash's `/health` names no model. The
   page's warm-up then skips a loaded model.
5. `codec_heartbeat.footprint_bytes` adds the direct children of the PM2 process, for the memory check and the memory
   guard. Splash's engine is a child process; the parent alone reads about 0.3 GB, so the guard would never act.

No pin wrapper is needed: Splash answers 404 to any model it does not serve (checked live).

## Switching on
1. Start Splash once without `--offline` and without `--language-only`, so it installs the vision projector.
2. `config.json`: add `{"id": "unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_M", "label": "Qwen4 35B (Splash)",
   "engine": "splash", "size_gb": 23.7}` to `extra_models`, and remove `vision_model`, so pictures follow the active
   model. A fixed `vision_model` would get 404 from Splash.
3. Restart `codec-dashboard` (owner), then pick the model in CODEC.

## Checks before the switch
- [ ] 324 unseen items against the live server (running).
- [ ] Pictures: 5 images on the spare port, then the memory again. All tests so far ran text only.
- [ ] Streamed replies with tool calls, Vibe's 12 agent tasks (`tools/vibe_agent_eval.py --bar`) and a voice call.
- [ ] The footprint drops after a release, and ending the PM2 app leaves no engine process behind.

## Tests
`tests/test_splash_engine.py`. The payloads of every other model stay pinned by `tests/test_thinking_payload.py`.

## Risks
Unofficial fork with one main developer: the version stays fixed and mlx-vlm stays installed. Long thinking runs had
an open issue (143); the thinking limit and the repeat check stay on.

## Rollback
Pick the mlx Qwen4 in the model picker: config plus a restart, as for any model today.
